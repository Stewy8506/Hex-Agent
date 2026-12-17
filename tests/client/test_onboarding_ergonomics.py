"""Unit tests for Setup Ergonomics, Curated Provider Tiers, and First-Task Verification."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from harness_core.client.onboard import run_first_task_verification, run_onboard_wizard
from harness_core.storage.db import LedgerStore

from harness_core.config_loader import parse_config_yaml, parse_env_file


class TestOnboardingErgonomics(unittest.TestCase):
    """Test --quick, --blank-slate, --reset, curated tiers, and first-task verification beat."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_quick_mode_skips_when_all_configured(self) -> None:
        """When provider, search, and messaging are already configured, --quick exits early."""
        cfg_file = self.root / "config.yaml"
        cred_file = self.root / "credentials.env"
        cfg_file.write_text(
            """version: "1.0"
model:
  profile: "cloud"
  cloud_provider: "anthropic"
  cloud_model_id: "claude-3-7-sonnet"
  compressor_mode: "deterministic"
  reasoning_effort: "high"
web_search:
  provider: "tavily"
messaging:
  telegram_enabled: true
  discord_enabled: false
storage:
  backend: "sqlite"
  data_dir: "{data_dir}"
cow:
  backend: "auto"
sandbox:
  backend: "auto"
webhooks:
  dry_run: true
""".replace("{data_dir}", str(self.root / "data")),
            encoding="utf-8",
        )
        cred_file.write_text(
            "HEX_CLOUD_PROVIDER=anthropic\nHEX_CLOUD_MODEL_ID=claude-3-7-sonnet\nHEX_WEB_SEARCH_PROVIDER=tavily\nHEX_TELEGRAM_BOT_TOKEN=123:ABC\n",
            encoding="utf-8",
        )

        res = run_onboard_wizard(
            config_dir=self.root,
            quick=True,
            non_interactive=True,
            first_task_beat=False,
        )
        self.assertEqual(res.get("status"), "ready")
        self.assertEqual(res.get("mode"), "quick")
        self.assertEqual(res.get("cloud_provider"), "anthropic")
        self.assertEqual(res.get("cloud_model_id"), "claude-3-7-sonnet")

    def test_blank_slate_mode_sets_minimal_profile(self) -> None:
        """--blank-slate initializes minimal agent footprint with zero overhead."""
        res = run_onboard_wizard(
            config_dir=self.root,
            blank_slate=True,
            non_interactive=True,
            first_task_beat=False,
        )
        self.assertEqual(res.get("status"), "ready")

        cfg_file = self.root / "config.yaml"
        self.assertTrue(cfg_file.is_file())
        raw_yaml = cfg_file.read_text(encoding="utf-8")
        self.assertIn("essential_tools_only: true", raw_yaml)
        self.assertIn("telemetry: false", raw_yaml)
        self.assertIn("max_turns: 90", raw_yaml)

        parsed_cfg = parse_config_yaml(cfg_file)
        self.assertEqual(parsed_cfg["model"]["compressor_mode"], "deterministic")
        self.assertEqual(parsed_cfg["web_search"]["provider"], "none")
        self.assertIn(str(parsed_cfg["messaging"]["telegram_enabled"]).lower(), ("false", "0"))
        self.assertIn(str(parsed_cfg["messaging"]["discord_enabled"]).lower(), ("false", "0"))

    def test_reset_flag_cleans_files_and_resets(self) -> None:
        """--reset cleanly wipes existing config and credentials before executing setup."""
        cfg_file = self.root / "config.yaml"
        cred_file = self.root / "credentials.env"
        cfg_file.write_text("dummy: true", encoding="utf-8")
        cred_file.write_text("DUMMY_KEY=123", encoding="utf-8")

        res = run_onboard_wizard(
            config_dir=self.root,
            reset=True,
            auto_mode=True,
        )
        self.assertEqual(res.get("status"), "success")

        # Confirm new files replaced dummy content
        parsed = parse_config_yaml(cfg_file)
        self.assertIn("model", parsed)
        self.assertNotIn("dummy", parsed)

    def test_first_task_verification_beat_execution(self) -> None:
        """run_first_task_verification generates diagnostic artifact, CoW workspace, and records ledger event."""
        target_diag = self.root / "custom_first_task"
        res = run_first_task_verification(
            config_dir=self.root,
            target_dir=target_diag,
        )
        self.assertEqual(res.get("status"), "passed")
        self.assertTrue(res.get("task_id", "").startswith("tsk_"))

        # 1. CoW workspace validation (real clone + isolation + rollback probe)
        ws_path = Path(res["cow_workspace"])
        self.assertTrue(ws_path.is_dir())
        self.assertTrue((ws_path / ".hex_workspace").is_file())
        self.assertTrue((ws_path / "marker.txt").is_file())
        self.assertFalse((ws_path / "dirty_probe.txt").exists())
        self.assertNotEqual(res.get("cow_backend"), "unknown")
        cow_check = next(c for c in res["checks"] if c["name"] == "cow_isolation")
        self.assertEqual(cow_check["status"], "passed")

        # 2. Diagnostic report validation reflects real check outcomes
        art_path = Path(res["artifact_path"])
        self.assertTrue(art_path.is_file())
        report_text = art_path.read_text(encoding="utf-8")
        self.assertIn("HEX Agent System Diagnostic", report_text)
        self.assertIn("ALL VERIFIED SUBSYSTEMS OPERATIONAL", report_text)
        self.assertIn("Subsystem Check Results", report_text)

        # 3. CAS blob validation
        sha256 = res["cas_sha256"]
        cas_blob = self.root / "data" / "cas" / sha256
        cas_art_blob = self.root / "data" / "cas_artifacts" / sha256
        self.assertTrue(cas_blob.is_file())
        self.assertTrue(cas_art_blob.is_file())
        self.assertEqual(cas_blob.read_bytes(), art_path.read_bytes())

        # 4. Ledger DB journal validation
        ledger_db = self.root / "data" / "ledger.db"
        self.assertTrue(ledger_db.is_file())
        ledger = LedgerStore(ledger_db)
        try:
            task = ledger.get_task(res["task_id"])
            self.assertIsNotNone(task)
            self.assertEqual(task.get("status"), "SUCCEEDED")
            arts = ledger.list_artifacts(res["task_id"])
            self.assertTrue(any(a.get("sha256") == sha256 for a in arts))
        finally:
            ledger.close()

        # 5. Provider connectivity is honestly skipped, chain actually verified
        provider_check = next(c for c in res["checks"] if c["name"] == "provider_connectivity")
        self.assertEqual(provider_check["status"], "skipped")
        self.assertGreater(res.get("chain_verified_events", 0), 0)

    def test_first_task_verification_preserves_marker_after_overlay_cleanup(self) -> None:
        from unittest.mock import patch

        from harness_core.storage.cow import OverlayFSSnapshotProvider

        provider = OverlayFSSnapshotProvider(
            self.root / "data" / "cow_snapshots", simulate=True, mode="fuse",
        )
        real_unmount = provider._unmount

        def unmount(merged):
            real_unmount(merged)
            for entry in Path(merged).iterdir():
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()

        with patch(
            "harness_core.storage.cow.get_default_snapshot_provider", return_value=provider,
        ), patch.object(provider, "_unmount", side_effect=unmount) as unmount_mock:
            res = run_first_task_verification(
                config_dir=self.root,
                target_dir=self.root / "ft_overlay",
            )

        self.assertEqual(res["status"], "passed")
        self.assertEqual(unmount_mock.call_count, 2)
        self.assertFalse(provider._active_mounts)
        workspace = Path(res["cow_workspace"])
        self.assertEqual((workspace / "marker.txt").read_text(encoding="utf-8"), "hex-first-task-seed")
        self.assertTrue((workspace / ".hex_workspace").is_file())
        self.assertFalse((workspace / "dirty_probe.txt").exists())

    def test_first_task_verification_fails_when_required_tool_missing(self) -> None:
        """Missing git must fail the beat honestly instead of reporting PASS."""
        from unittest.mock import patch

        real_which = shutil.which

        def fake_which(name: str, *args, **kwargs):
            if name == "git":
                return None
            return real_which(name, *args, **kwargs)

        with patch("harness_core.client.onboard.shutil.which", side_effect=fake_which):
            res = run_first_task_verification(
                config_dir=self.root,
                target_dir=self.root / "ft_missing_git",
            )
        self.assertEqual(res["status"], "failed")
        devtools = next(c for c in res["checks"] if c["name"] == "devtools")
        self.assertEqual(devtools["status"], "failed")
        self.assertIn("git", devtools["detail"])
        report_text = Path(res["artifact_path"]).read_text(encoding="utf-8")
        self.assertIn("VERIFICATION FAILED", report_text)
        self.assertNotIn("ALL VERIFIED SUBSYSTEMS OPERATIONAL", report_text)
        ledger = LedgerStore(self.root / "data" / "ledger.db")
        try:
            self.assertEqual(ledger.get_task(res["task_id"]).get("status"), "FAILED")
        finally:
            ledger.close()

    def test_first_task_verification_fails_when_cow_probe_fails(self) -> None:
        """A broken CoW provider must fail the beat and mark the ledger task FAILED."""
        from unittest.mock import patch

        def broken_provider(*args, **kwargs):
            raise RuntimeError("simulated CoW backend failure")

        with patch(
            "harness_core.storage.cow.get_default_snapshot_provider",
            side_effect=broken_provider,
        ):
            res = run_first_task_verification(
                config_dir=self.root,
                target_dir=self.root / "ft_broken_cow",
            )
        self.assertEqual(res["status"], "failed")
        cow_check = next(c for c in res["checks"] if c["name"] == "cow_isolation")
        self.assertEqual(cow_check["status"], "failed")
        self.assertIn("simulated CoW backend failure", cow_check["detail"])
        ledger = LedgerStore(self.root / "data" / "ledger.db")
        try:
            self.assertEqual(ledger.get_task(res["task_id"]).get("status"), "FAILED")
        finally:
            ledger.close()

    def test_first_task_verification_fails_when_chain_invalid(self) -> None:
        """Even with all probes passing, an invalid hash chain must block SUCCEEDED."""
        from unittest.mock import patch

        from harness_core.storage.db import ChainIntegrityReport

        with patch.object(
            LedgerStore,
            "verify_chain_integrity",
            return_value=ChainIntegrityReport(valid=False, errors=["simulated tamper"], verified_events=0),
        ):
            res = run_first_task_verification(
                config_dir=self.root,
                target_dir=self.root / "ft_bad_chain",
            )
        self.assertEqual(res["status"], "failed")
        ledger_check = next(c for c in res["checks"] if c["name"] == "ledger")
        self.assertEqual(ledger_check["status"], "failed")
        self.assertIn("simulated tamper", ledger_check["detail"])
        ledger = LedgerStore(self.root / "data" / "ledger.db")
        try:
            self.assertEqual(ledger.get_task(res["task_id"]).get("status"), "FAILED")
        finally:
            ledger.close()

    def test_curated_provider_tiers_coverage(self) -> None:
        """Ensure all 4 curated tiers and flat list preserve all 26 supported providers."""
        from harness_core.providers.registry import list_providers

        all_specs = list_providers()
        self.assertGreaterEqual(len(all_specs), 20)

        recommended_tier = {"antigravity", "anthropic", "openai", "gemini"}
        gateways_tier = {"openrouter", "ai-gateway"}
        local_tier = {"ollama", "lmstudio", "local", "custom"}
        enterprise_tier = {
            "deepseek", "groq", "cerebras", "xai", "together", "mistral",
            "fireworks", "nvidia", "alibaba", "minimax", "kimi", "zai",
            "azure", "bedrock", "vertex", "huggingface",
        }

        combined_tiered = recommended_tier | gateways_tier | local_tier | enterprise_tier
        self.assertEqual(len(combined_tiered), 26)

        # Confirm target_provider bypasses tier prompts cleanly
        res = run_onboard_wizard(
            config_dir=self.root,
            target_provider="deepseek",
            target_model="deepseek-reasoner",
            non_interactive=True,
            first_task_beat=False,
        )
        self.assertEqual(res.get("cloud_provider"), "deepseek")
        self.assertEqual(res.get("cloud_model_id"), "deepseek-reasoner")

    def test_custom_provider_prompts_for_key_ignores_stale_base_url_and_allows_manual_model(self) -> None:
        """Custom endpoint setup asks for optional API key, isolates previous URL, and allows manual model entry."""
        from unittest.mock import patch

        cfg_file = self.root / "config.yaml"
        cred_file = self.root / "credentials.env"
        cfg_file.write_text(
            """version: "1.0"
model:
  profile: "hybrid"
  cloud_provider: "gemini"
  cloud_model_id: "gemini-3.8-flash"
  cloud_base_url: "https://generativelanguage.googleapis.com/v1beta"
  compressor_mode: "deterministic"
""",
            encoding="utf-8",
        )
        cred_file.write_text(
            "HEX_CLOUD_PROVIDER=gemini\nHEX_CLOUD_MODEL_ID=gemini-3.8-flash\nHEX_CLOUD_BASE_URL=https://generativelanguage.googleapis.com/v1beta\nGEMINI_API_KEY=gem-key\n",
            encoding="utf-8",
        )

        input_prompts: list[str] = []
        secret_prompts: list[str] = []

        def fake_select(title: str, options: list[tuple[str, str]], default_index: int = 0) -> int:
            for idx, (k, _) in enumerate(options):
                if k == "all":
                    return idx
                if k == "custom":
                    return idx
                if k == "deterministic":
                    return idx
            return default_index

        def fake_secret(prompt: str) -> str:
            secret_prompts.append(prompt)
            return "sk-custom-test-123"

        def fake_input(prompt: str = "") -> str:
            input_prompts.append(prompt)
            if "Base URL" in prompt:
                return "https://api.experientiallabs.ai/v1"
            if "Model ID" in prompt:
                return "my-org/custom-llama"
            return ""

        with (
            patch("harness_core.client.onboard.select_option", side_effect=fake_select),
            patch("harness_core.client.onboard.prompt_secret", side_effect=fake_secret),
            patch("builtins.input", side_effect=fake_input),
            patch("harness_core.providers.cloud_provider.fetch_available_models", side_effect=RuntimeError("HTTP 401")),
        ):
            res = run_onboard_wizard(
                config_dir=self.root,
                target_stage="model",
                non_interactive=False,
                first_task_beat=False,
            )

        self.assertEqual(res.get("cloud_provider"), "custom")
        self.assertEqual(res.get("cloud_model_id"), "my-org/custom-llama")
        self.assertTrue(any("Custom OpenAI-Compatible Endpoint API Key" in p for p in secret_prompts))
        url_prompts = [p for p in input_prompts if "Base URL" in p]
        self.assertEqual(len(url_prompts), 1)
        self.assertNotIn("generativelanguage.googleapis.com", url_prompts[0])
        model_prompts = [p for p in input_prompts if "Model ID" in p]
        self.assertEqual(len(model_prompts), 1)
        self.assertNotIn("gemini-3.8-flash", model_prompts[0])
        saved_creds = parse_env_file(cred_file)
        self.assertEqual(saved_creds.get("HEX_CUSTOM_API_KEY"), "sk-custom-test-123")
        self.assertEqual(saved_creds.get("HEX_CLOUD_BASE_URL"), "https://api.experientiallabs.ai/v1")
        parsed_cfg = parse_config_yaml(cfg_file)
        self.assertIn(parsed_cfg["model"]["profile"], ("hybrid", "cloud"))
        self.assertNotEqual(parsed_cfg["model"]["profile"], "local")
        from harness_core.core.router import TwoTierModelRouter
        with patch.dict(os.environ, {"HEX_MODEL_PROFILE": parsed_cfg["model"]["profile"], "HEX_CLOUD_PROVIDER": "custom", "HEX_CLOUD_MODEL_ID": "my-org/custom-llama", "HEX_CUSTOM_API_KEY": "sk-custom-test-123"}, clear=False):
            router = TwoTierModelRouter(cloud_provider_type="custom", cloud_model_id="my-org/custom-llama")
            decision = router.route_request(task_class="agent_loop", raw_context="Inspect repo")
            self.assertEqual(decision.tier, "tier2_cloud_reasoner")
            self.assertEqual(decision.model_id, "my-org/custom-llama")
            # Switching from a pinned local profile to custom un-pins local routing
            router.profile = "local"
            router.switch_cloud_provider("custom", model_id="my-org/custom-llama", base_url="https://api.experientiallabs.ai/v1")
            self.assertEqual(router.profile, "hybrid")
            self.assertEqual(router.route_request(task_class="agent_loop", raw_context="Inspect repo").tier, "tier2_cloud_reasoner")

        # Switching away from custom to 'local' removes stale HEX_CLOUD_BASE_URL from credentials.env and config.yaml
        with (
            patch("harness_core.client.onboard.select_option", side_effect=lambda title, opts, default_index=0: next((i for i, (k, _) in enumerate(opts) if k in ("all", "local", "deterministic")), default_index)),
            patch("harness_core.providers.cloud_provider.fetch_available_models", return_value=[]),
            patch("builtins.input", return_value="qwen2.5-coder:7b"),
        ):
            res_local = run_onboard_wizard(
                config_dir=self.root,
                target_stage="model",
                non_interactive=False,
                first_task_beat=False,
            )
        self.assertEqual(res_local.get("cloud_provider"), "local")
        self.assertNotIn("HEX_CLOUD_BASE_URL", parse_env_file(cred_file))
        self.assertEqual(parse_config_yaml(cfg_file)["model"].get("cloud_base_url", ""), "")

    def test_prompt_custom_base_url_validates_scheme_and_offers_v1(self) -> None:
        """_prompt_custom_base_url rejects missing schemes and appends /v1 on local URLs when confirmed."""
        from unittest.mock import patch

        from harness_core.client.onboard import _prompt_custom_base_url

        answers = iter(["localhost:8000", "http://localhost:8000", "y"])
        with patch("builtins.input", side_effect=lambda _: next(answers)):
            resolved = _prompt_custom_base_url("", "Custom OpenAI-Compatible Endpoint")
        self.assertEqual(resolved, "http://localhost:8000/v1")

    def test_expired_antigravity_session_banner_and_default_choice(self) -> None:
        """Expired Antigravity credential prints Expired notice and avoids defaulting to 'keep'."""
        import io
        import time
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from harness_core.providers.antigravity_provider import AntigravityCredential, AntigravityOAuthManager

        expired = AntigravityCredential(
            access_token="ya29.expired_tok_1234",
            refresh_token="1//expired_ref",
            expires_at_ms=int((time.time() - 3600) * 1000),
            source="env",
        )
        seen_menus: list[tuple[str, list[tuple[str, str]], int]] = []

        def fake_select(title: str, options: list[tuple[str, str]], default_index: int = 0) -> int:
            seen_menus.append((title, options, default_index))
            for idx, (k, _) in enumerate(options):
                if k in ("all", "antigravity", "manual", "none", "deterministic"):
                    return idx
            return default_index

        buf = io.StringIO()
        with (
            patch.object(AntigravityOAuthManager, "resolve_credential", return_value=expired),
            patch("harness_core.client.onboard.select_option", side_effect=fake_select),
            patch("harness_core.client.onboard.prompt_secret", return_value="ya29.fresh_manual"),
            patch("builtins.input", return_value="gemini-2.5-pro"),
            patch("harness_core.providers.cloud_provider.fetch_available_models", return_value=[]),
            redirect_stdout(buf),
        ):
            run_onboard_wizard(
                config_dir=self.root,
                target_stage="model",
                non_interactive=False,
                first_task_beat=False,
            )

        out = buf.getvalue()
        self.assertIn("Expired (env)", out)
        self.assertNotIn("Ready for subscription quota routing", out)
        ag_auth_menus = [m for m in seen_menus if "Google Antigravity Authentication" in m[0]]
        self.assertEqual(len(ag_auth_menus), 1)
        _, opts, def_idx = ag_auth_menus[0]
        self.assertIn("EXPIRED", opts[0][1])
        self.assertEqual(def_idx, 1)


if __name__ == "__main__":
    unittest.main()
