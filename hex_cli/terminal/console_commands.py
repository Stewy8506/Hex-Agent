"""Interactive slash-command mixin for HexConsole."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from harness_core.capabilities.voice import clean_text_for_speech
from harness_core.client.command_catalog import render_help
from harness_core.client.terminal.ansi import (
    ANSI_BLUE,
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_MAGENTA,
    ANSI_RED,
    ANSI_RESET,
    ANSI_WHITE,
    ANSI_YELLOW,
)
from harness_core.client.terminal.renderers import (
    HAS_RICH,
    SKIN_REGISTRY,
    render_session_banner,
)
from harness_core.client.terminal.review import (
    RISK_BADGES,
    render_blast_radius_tree,
    render_side_by_side_diff,
    render_unified_diff,
)

from harness_core.gateway import redact_secrets

if HAS_RICH:
    from harness_core.client.terminal.renderers import RichConsole, RichTable
else:
    RichConsole = None  # type: ignore[assignment,misc]
    RichTable = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)


class HexConsoleCommandsMixin:
    """Mixin implementing slash-command dispatch and handlers for HexConsole."""

    def handle_slash_command(self, cmd_line: str) -> bool:
        """Dispatch slash commands. Returns True if REPL should terminate, False otherwise."""
        parts = cmd_line.strip().split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if cmd in ("/quit", "/exit"):
            print(f"{ANSI_DIM}Exiting HEX console.{ANSI_RESET}")
            return True
        elif cmd in ("/help", "/h", "/?"):
            self._cmd_help()
        elif cmd in ("/mode", "/m"):
            self._cmd_mode(arg)
        elif cmd in ("/plan", "/ask"):
            self._cmd_mode("plan")
        elif cmd == "/agent":
            self._cmd_mode("agent")
        elif cmd == "/code":
            self._cmd_mode("code")
        elif cmd in ("/rename", "/identity"):
            self._cmd_rename(arg)
        elif cmd in ("/status", "/tasks"):
            self._cmd_status()
        elif cmd == "/diff":
            self._cmd_diff()
        elif cmd == "/sbs":
            self._cmd_sbs(arg)
        elif cmd == "/rollback":
            self._cmd_rollback()
        elif cmd == "/fork":
            self._cmd_fork()
        elif cmd == "/skills":
            self._cmd_skills()
        elif cmd in ("/learn", "/synthesize"):
            self._cmd_learn(arg)
        elif cmd in ("/scan", "/scan-skill"):
            self._cmd_scan(arg)
        elif cmd == "/model":
            self._cmd_model(arg)
        elif cmd in ("/reasoning", "/effort", "/thinking"):
            self._cmd_reasoning(arg)
        elif cmd in ("/compressor", "/comp"):
            self._cmd_compressor(arg)
        elif cmd == "/budget":
            self._cmd_budget()
        elif cmd in ("/quota", "/antigravity", "/ag"):
            self._cmd_quota(arg)
        elif cmd in ("/blast", "/graph", "/ast"):
            self._cmd_blast(arg)
        elif cmd == "/proof":
            self._cmd_proof(arg)
        elif cmd in ("/memory", "/mem"):
            self._cmd_memory(arg)
        elif cmd == "/remember":
            self._cmd_remember(arg)
        elif cmd in ("/reflect", "/lessons"):
            self._cmd_reflect()
        elif cmd == "/search":
            self._cmd_search(arg)
        elif cmd == "/doctor":
            self._cmd_doctor(arg)
        elif cmd == "/recipe":
            self._cmd_recipe()
        elif cmd in ("/lsp", "/compiler"):
            self._cmd_lsp(arg)
        elif cmd == "/backup":
            self._cmd_backup()
        elif cmd == "/dump":
            self._cmd_dump()
        elif cmd == "/workers":
            self._cmd_workers()
        elif cmd in ("/harness2", "/h2"):
            self._cmd_harness2()
        elif cmd in ("/project", "/proj"):
            self._cmd_project(arg)
        elif cmd in ("/skin", "/theme"):
            self._cmd_skin(arg)
        elif cmd == "/voice":
            self._cmd_voice(arg)
        elif cmd in ("/banner", "/splash"):
            print(self.render_welcome_splash())
        elif cmd in ("/subagents", "/subagent", "/delegates"):
            self._cmd_subagents(arg)
        elif cmd in ("/ps", "/processes", "/proc"):
            self._cmd_ps(arg)
        elif cmd in ("/gc", "/cleanup"):
            self._cmd_gc(arg)
        elif cmd in ("/react", "/react-loop", "/loop"):
            self._cmd_react(arg)
        elif cmd in ("/rewind", "/undo"):
            self._cmd_rewind(arg)
        elif cmd in ("/lease", "/leases"):
            self._cmd_lease(arg)
        elif cmd in ("/compress", "/compact", "/compaction"):
            self._cmd_compress(arg)
        elif cmd in ("/kernel", "/repl"):
            self._cmd_kernel(arg)
        elif cmd == "/clear":
            self._cmd_clear()
        else:
            print(f"{ANSI_RED}Unknown command: {cmd}. Type /help for available commands.{ANSI_RESET}")
        return False

    handle_command = handle_slash_command

    def _cmd_mode(self, arg: str = "") -> None:
        target = arg.strip().lower()
        if not target:
            modes = ["plan", "agent", "code"]
            curr = getattr(self, "mode", "agent")
            if curr == "ask":
                curr = "plan"
            idx = modes.index(curr) if curr in modes else 1
            self.mode = modes[(idx + 1) % len(modes)]
            print(f"\n{ANSI_GREEN}✓ Switched mode to: {self.mode.upper()}{ANSI_RESET} (Usage: /mode <plan|agent|code> or press Tab)\n")
            return
        if target == "ask":
            target = "plan"
        if target not in ("plan", "agent", "code"):
            print(f"\n{ANSI_YELLOW}Unknown mode '{arg}'. Available modes: plan, agent, code{ANSI_RESET}\n")
            return
        self.mode = target
        print(f"\n{ANSI_GREEN}✓ Switched mode to: {self.mode.upper()}{ANSI_RESET}\n")

    def _cmd_rename(self, arg: str = "") -> None:
        new_name = arg.strip()
        if not new_name:
            active_name = "HEX"
            if hasattr(self.orchestrator, "soul_manager"):
                active_name = self.orchestrator.soul_manager.get_active_name(workspace_root=self.workspace_root)
            print(f"\n{ANSI_CYAN}Current agent persona name: {active_name}{ANSI_RESET} (Usage: /rename <new_name>)\n")
            return
        if hasattr(self.orchestrator, "soul_manager"):
            self.orchestrator.soul_manager.rename_identity(new_name, scope="global")
            print(f"\n{ANSI_GREEN}✓ Agent identity renamed to: {new_name}{ANSI_RESET}\n")
        else:
            print(f"\n{ANSI_YELLOW}Soul manager not available on orchestrator.{ANSI_RESET}\n")

    def _cmd_help(self) -> None:
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}{render_help('console')}{ANSI_RESET}\n")

    def _cmd_status(self) -> None:
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}HEX Console Session Status:{ANSI_RESET}")
        print(f"  Project ID:     {self.project_id}")
        print(f"  Workspace Root: {self.workspace_root}")
        print(f"  Skin / Theme:   {self.skin.name} ({self.skin.description})")
        print(f"  Streaming:      {'Enabled' if self.stream else 'Disabled'}")
        v_stat = (
            "MUTED"
            if self.voice_engine.is_muted()
            else ("ON" if self.voice_engine.config.tts_enabled else "OFF")
        )
        print(f"  Voice Mode:     {v_stat} (TTS:{self.voice_engine.config.tts_enabled}, STT:{self.voice_engine.config.stt_enabled})")
        r_stat = f"{ANSI_GREEN}ON{ANSI_RESET}" if getattr(self, "react_mode", False) else f"{ANSI_YELLOW}OFF{ANSI_RESET}"
        print(f"  ReAct Mode:     {r_stat}")
        print(f"  Active Task ID: {self.active_task_id or '(none)'}")

        workers = []
        if hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "list_workers"):
            try:
                workers = self.orchestrator.ledger.list_workers()
            except Exception as exc:
                logger.debug("Worker status listing failed: %s", exc)
        print(f"  Active Workers: {len(workers)}")
        for w in workers[:3]:
            wid = w.get("worker_id", "unknown")
            status = w.get("status") or w.get("health", "unknown")
            mclass = w.get("machine_class", "worker")
            print(f"    • {wid} [{mclass}] ({status})")

        if self.active_task_id and hasattr(self.orchestrator, "ledger"):
            task = self.orchestrator.ledger.get_task(self.active_task_id)
            if task:
                state = task.get("status")
                goal = task.get("goal")
                print(f"  Active Task:    [{state}] {goal}")
            proof = self.orchestrator.ledger.get_proof_bundle(self.active_task_id)
            if proof:
                ver_res = proof.get("verification_results") or {}
                verified = proof.get("verified", ver_res.get("passed", False))
                v_str = f"{ANSI_GREEN}VERIFIED{ANSI_RESET}" if verified else f"{ANSI_YELLOW}UNVERIFIED{ANSI_RESET}"
                sha = str(proof.get("workspace_tree_sha", ""))[:12]
                print(f"  Proof Bundle:   {v_str} (Merkle Tree: {sha}...)")
        elif hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "list_tasks"):
            try:
                tasks = self.orchestrator.ledger.list_tasks(limit=1)
                if tasks:
                    last = tasks[0]
                    print(f"  Last Task:      {last.get('task_id')} [{last.get('status')}] — {last.get('goal')}")
            except Exception as exc:
                logger.debug("Last task status lookup failed: %s", exc)
        print()

    def _cmd_diff(self) -> None:
        diff_text = ""
        if self.active_task_id and hasattr(self.orchestrator, "ledger"):
            attempts = self.orchestrator.ledger.list_attempts(self.active_task_id)
            chk = self.orchestrator.ledger.get_latest_checkpoint(self.active_task_id)
            if attempts and chk:
                last_ws = attempts[-1].get("workspace_path")
                snap_path = chk.get("snapshot_path")
                if last_ws and snap_path and Path(last_ws).is_dir() and Path(snap_path).is_dir():
                    if hasattr(self.orchestrator, "cow") and hasattr(self.orchestrator.cow, "compute_workspace_diff"):
                        diff_text = self.orchestrator.cow.compute_workspace_diff(snap_path, last_ws)
                    else:
                        from harness_core.storage.cow import compute_workspace_diff
                        diff_text = compute_workspace_diff(snap_path, last_ws)

        if not diff_text:
            print(f"{ANSI_DIM}No uncommitted changes detected in active workspace.{ANSI_RESET}")
        else:
            print(render_unified_diff(diff_text, title=f"Task {self.active_task_id} Workspace Diff"))

    def _cmd_sbs(self, arg: str = "") -> None:
        rel = arg.strip()
        if not rel:
            print(f"{ANSI_YELLOW}Usage: /sbs <relative_file_path>{ANSI_RESET}")
            return
        cur_file = (self.workspace_root / rel).resolve()
        if not cur_file.is_file():
            print(f"{ANSI_RED}File not found in workspace: {rel}{ANSI_RESET}")
            return
        new_text = cur_file.read_text(encoding="utf-8", errors="replace")
        old_text = new_text
        if self.active_task_id and hasattr(self.orchestrator, "ledger"):
            chk = self.orchestrator.ledger.get_latest_checkpoint(self.active_task_id)
            if chk and chk.get("snapshot_path"):
                snap_file = Path(chk["snapshot_path"]) / rel
                if snap_file.is_file():
                    old_text = snap_file.read_text(encoding="utf-8", errors="replace")
        print(render_side_by_side_diff(old_text, new_text, filename=rel))

    def _cmd_rollback(self) -> None:
        if not self.active_task_id:
            print(f"{ANSI_DIM}No active task to roll back.{ANSI_RESET}")
            return
        try:
            if hasattr(self.orchestrator, "cancel_task"):
                self.orchestrator.cancel_task(self.active_task_id, actor="console")
                print(f"{ANSI_YELLOW}Task {self.active_task_id} canceled and uncommitted CoW workspace rolled back.{ANSI_RESET}")
                self.active_task_id = None
            else:
                print(f"{ANSI_RED}Orchestrator does not support cancel_task.{ANSI_RESET}")
        except Exception as exc:
            print(f"{ANSI_RED}Rollback failed: {exc}{ANSI_RESET}")

    def _cmd_fork(self) -> None:
        if not self.active_task_id:
            print(f"{ANSI_DIM}No active task to fork into speculative branches.{ANSI_RESET}")
            return
        try:
            if hasattr(self.orchestrator, "fork_speculative_branches"):
                res = self.orchestrator.fork_speculative_branches(
                    self.active_task_id,
                    branch_strategies=[{"name": "speculative_branch_a"}, {"name": "speculative_branch_b"}],
                )
                winner = res.get("winner_branch_id") or res.get("winning_branch") or res.get("status") or "completed"
                print(f"{ANSI_GREEN}Speculative branches evaluated successfully. Promoted: {winner}{ANSI_RESET}")
            else:
                print(f"{ANSI_RED}Orchestrator does not support fork_speculative_branches.{ANSI_RESET}")
        except Exception as exc:
            print(f"{ANSI_RED}Fork speculative execution failed: {exc}{ANSI_RESET}")

    def _cmd_skills(self) -> None:
        skills = []
        if hasattr(self.orchestrator, "ledger") and self.orchestrator.ledger is not None:
            if hasattr(self.orchestrator.ledger, "list_skills"):
                try:
                    skills = list(self.orchestrator.ledger.list_skills())
                except Exception as exc:
                    logger.debug("Ledger list_skills failed: %s", exc)
            elif getattr(self.orchestrator.ledger, "conn", None) is not None:
                try:
                    with self.orchestrator.ledger._lock:
                        rows = self.orchestrator.ledger.conn.execute(
                            "SELECT * FROM skills ORDER BY created_at DESC"
                        ).fetchall()
                        skills = [self.orchestrator.ledger._row_to_dict(r) for r in rows if r]
                except Exception as exc:
                    logger.debug("Ledger SQLite skills query failed: %s", exc)

        # Also discover skills on disk if ledger list is empty or to enrich with disk skills
        seen_ids = {s.get("skill_id") or s.get("name") for s in skills if s.get("skill_id") or s.get("name")}
        from harness_core.cognition.skillspector import parse_skill_frontmatter
        from harness_core.cognition.soul import get_hex_home

        search_dirs = [
            self.workspace_root / ".hex" / "skills",
            self.workspace_root / "skills",
            get_hex_home() / "skills",
        ]
        for s_dir in search_dirs:
            if not s_dir.is_dir():
                continue
            for skill_md in s_dir.rglob("SKILL.md"):
                try:
                    fm, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
                    sname = str(fm.get("name") or skill_md.parent.name)
                    if sname not in seen_ids:
                        seen_ids.add(sname)
                        skills.append({
                            "skill_id": sname,
                            "name": sname,
                            "status": "active",
                            "risk_class": str(fm.get("risk_class") or "R1").upper(),
                            "disk_path": str(skill_md),
                            "verify": fm.get("verify"),
                        })
                except Exception as exc:
                    logger.debug("Skipping malformed SKILL.md metadata: %s", exc)

        if not skills:
            print(f"{ANSI_DIM}No registered skills found.{ANSI_RESET}")
            return

        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Registered Skills ({len(skills)}):{ANSI_RESET}")
        for s in skills:
            sid = s.get("skill_id") or s.get("name", "unknown")
            status = s.get("status", "unknown")
            scan = s.get("scan") or {}
            risk = scan.get("risk_score", s.get("risk_class", "R1"))
            gate = scan.get("gate_decision", "ALLOW")
            quarantine = "QUARANTINED" if status == "quarantined" else "ACTIVE"
            badge = RISK_BADGES.get(str(risk)[:2], f"[{risk}]")

            # Extract verify hook
            verify_cmd = ""
            if s.get("verify"):
                v = s["verify"]
                verify_cmd = v.get("command", "") if isinstance(v, dict) else str(v)
            elif s.get("disk_path") or s.get("path"):
                p = Path(s.get("disk_path") or s.get("path", ""))
                if p.is_dir():
                    p = p / "SKILL.md"
                if p.is_file():
                    try:
                        fm, _ = parse_skill_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
                        v = fm.get("verify")
                        if v:
                            verify_cmd = v.get("command", "") if isinstance(v, dict) else str(v)
                    except Exception as exc:
                        logger.debug("Skill verify metadata parse failed: %s", exc)
            elif s.get("manifest_json"):
                try:
                    m = json.loads(s["manifest_json"])
                    v = m.get("verify")
                    if v:
                        verify_cmd = v.get("command", "") if isinstance(v, dict) else str(v)
                except Exception as exc:
                    logger.debug("Skill manifest JSON parse failed: %s", exc)

            verify_tag = f" {ANSI_YELLOW}[VERIFY: {verify_cmd}]{ANSI_RESET}" if verify_cmd else ""
            print(f"  • {ANSI_BOLD}{sid:<24}{ANSI_RESET} {badge}  Gate: {gate:<16} Status: {status} ({quarantine}){verify_tag}")
        print()

    def _cmd_learn(self, arg: str = "") -> None:
        """Synthesize reusable SKILL.md bundle from conversation history or specified source."""
        from harness_core.skills import SkillCompiler, SkillSecurityViolationError

        tokens = arg.strip().split()
        is_global = "--global" in tokens
        is_dry_run = "--dry-run" in tokens
        cleaned_tokens = [t for t in tokens if t not in ("--global", "--dry-run")]
        target = " ".join(cleaned_tokens).strip()

        # If no target specified, attempt synthesis from current dialogue / session context
        if not target:
            messages = getattr(self, "messages", [])
            history_entries = getattr(self, "history", [])
            if messages:
                recent_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
                target = recent_user
            elif history_entries:
                target = history_entries[-1]

        if not target:
            print(f"{ANSI_YELLOW}Usage: /learn <target_file|description|task_id> [--global] [--dry-run]{ANSI_RESET}")
            return

        compiler = SkillCompiler(
            ledger=getattr(self.orchestrator, "ledger", None),
            scanner=getattr(self.orchestrator, "scanner", None),
            default_workspace_root=self.workspace_root,
        )

        try:
            res = compiler.compile_skill(
                source_input=target,
                is_global=is_global,
                workspace_root=self.workspace_root,
                dry_run=is_dry_run,
            )

            gate = getattr(res.scan_report, "gate_decision", "ALLOW")
            score = getattr(res.scan_report, "risk_score", 0)
            col = ANSI_GREEN if gate == "ALLOW" else (ANSI_RED if gate == "QUARANTINE" else ANSI_YELLOW)
            scope = "Global (~/.hex/skills)" if res.is_global else f"Workspace ({res.skill_dir.parent})"
            verify_info = res.frontmatter.get("verify")
            verify_cmd = verify_info.get("command") if isinstance(verify_info, dict) else (verify_info or "None")

            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Skill Synthesis Preview:{ANSI_RESET}")
            print(f"  Name:         {res.name}")
            print(f"  Description:  {res.description}")
            print(f"  Scope:        {scope}")
            print(f"  Verify Hook:  {verify_cmd}")
            print(f"  SkillSpector: {col}{gate}{ANSI_RESET} (Risk Score: {score}/100)")
            if res.quarantined:
                print(f"  {ANSI_RED}⚠️ Quarantined: {res.quarantine_path}{ANSI_RESET}")
            elif is_dry_run:
                print(f"  {ANSI_YELLOW}[DRY-RUN] Preview only. No files were written to disk.{ANSI_RESET}")
            else:
                print(f"  {ANSI_GREEN}✓ Active and registered at {res.skill_dir}{ANSI_RESET}")
            print()
        except SkillSecurityViolationError as exc:
            print(f"\n{ANSI_RED}SkillSpector Security Gate Violation:{ANSI_RESET} {exc}")
            if exc.quarantine_path:
                print(f"{ANSI_RED}Quarantined at: {exc.quarantine_path}{ANSI_RESET}\n")
        except Exception as exc:
            print(f"\n{ANSI_RED}Skill synthesis failed: {exc}{ANSI_RESET}\n")

    def _cmd_scan(self, arg: str = "") -> None:
        path_str = arg.strip()
        if not path_str:
            print(f"{ANSI_YELLOW}Usage: /scan <skill_bundle_directory>{ANSI_RESET}")
            return
        try:
            res = self.orchestrator.scanner.scan_and_register_skill(Path(path_str))
            scan = res.get("scan") or {}
            gate = scan.get("gate_decision", "UNKNOWN")
            score = scan.get("risk_score", 0)
            col = ANSI_GREEN if gate == "ALLOW" else (ANSI_RED if gate == "QUARANTINE" else ANSI_YELLOW)
            print(
                f"{col}{ANSI_BOLD}SkillSpector Scan Complete:{ANSI_RESET} {res.get('name')} ({res.get('skill_id')}) "
                f"→ Gate: {col}{gate}{ANSI_RESET} (Score: {score}/100)"
            )
        except Exception as exc:
            print(f"{ANSI_RED}Skill scan failed: {exc}{ANSI_RESET}")

    def _cmd_model(self, arg: str = "") -> None:
        arg = arg.strip()
        if arg:
            profile_names = {"hybrid", "local", "cloud", "offline"}
            provider_names = {"antigravity", "google-antigravity", "agy"}
            if hasattr(self.orchestrator, "router"):
                if arg.lower() in provider_names:
                    if hasattr(self.orchestrator.router, "switch_cloud_provider"):
                        self.orchestrator.router.switch_cloud_provider("antigravity")
                    self.model_profile = "antigravity"
                    final_id = self.orchestrator.router.cloud_model_id
                    print(f"{ANSI_GREEN}Provider switched to: antigravity (model: {final_id}; session-only){ANSI_RESET}")
                    return
                if arg.lower() in profile_names:
                    self.orchestrator.router.profile = arg.lower()
                    self.model_profile = arg.lower()
                    print(f"{ANSI_GREEN}Model profile updated to: {arg.lower()} (session-only){ANSI_RESET}")
                    return

                # Keep the immediately rendered state and the execution provider in
                # sync even when an older/custom orchestrator has no durable setter.
                self.model_profile = arg
                self.orchestrator.router.cloud_model_id = arg
                provider = getattr(self.orchestrator.router, "cloud_provider", None)
                if provider is not None and hasattr(provider, "model_id"):
                    provider.model_id = arg

            if hasattr(self.orchestrator, "set_active_model"):
                try:
                    res = self.orchestrator.set_active_model(arg, durable=True)
                    if isinstance(res, (tuple, list)) and len(res) >= 3:
                        prov, final_id, saved_path = res[:3]
                        scope = f" (provider: {prov}, project override saved to {saved_path})" if saved_path else f" (provider: {prov})"
                        print(f"{ANSI_GREEN}Model profile updated to: {arg}{scope}{ANSI_RESET}")
                        return
                except Exception as exc:
                    logger.debug("Model profile switch fallback: %s", exc)
            print(f"{ANSI_GREEN}Model profile updated to: {arg}{ANSI_RESET}")
            return
        else:
            in_stream = getattr(self, "stream_in", sys.stdin)
            out_stream = getattr(self, "stream_out", sys.stdout)
            is_interactive = (
                hasattr(in_stream, "isatty")
                and in_stream.isatty()
                and hasattr(out_stream, "isatty")
                and out_stream.isatty()
            )
            if is_interactive:
                from harness_core.client.ui_selector import select_option
                from harness_core.providers.cloud_provider import fetch_available_models

                active_provider = "antigravity"
                api_key: str | None = None

                if hasattr(self.orchestrator, "router"):
                    r = self.orchestrator.router
                    cp = getattr(r, "cloud_provider", None)
                    if cp is not None:
                        prov_id = getattr(cp, "provider_id", "")
                        if prov_id == "google_antigravity":
                            active_provider = "antigravity"
                            api_key = getattr(cp, "access_token", None)
                        elif hasattr(cp, "provider_type"):
                            pt = cp.provider_type
                            active_provider = str(getattr(pt, "value", pt)).lower()
                            api_key = getattr(cp, "api_key", None)
                if not active_provider or active_provider not in ("antigravity", "anthropic", "openai", "gemini", "local"):
                    active_provider = (os.getenv("HEX_CLOUD_PROVIDER") or "antigravity").lower()

                if not api_key:
                    if active_provider == "antigravity":
                        api_key = os.getenv("HEX_ANTIGRAVITY_TOKEN") or os.getenv("ANTIGRAVITY_OAUTH_TOKEN")
                    elif active_provider == "anthropic":
                        api_key = os.getenv("HEX_ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_API_KEY")
                    elif active_provider == "openai":
                        api_key = os.getenv("HEX_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
                    elif active_provider == "gemini":
                        api_key = os.getenv("HEX_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")

                print(f"◈ Querying live models from {active_provider}...")
                models = fetch_available_models(active_provider, api_key=api_key)
                if models:
                    try:
                        chosen_idx = select_option(
                            "Select Active Model:",
                            models,
                            stream_in=in_stream,
                            stream_out=getattr(self, "stream_out", sys.stdout),
                        )
                        chosen_model_id = models[chosen_idx][0]
                        self.model_profile = chosen_model_id
                        if hasattr(self.orchestrator, "router"):
                            self.orchestrator.router.cloud_model_id = chosen_model_id
                            if hasattr(self.orchestrator.router, "cloud_provider"):
                                cp = self.orchestrator.router.cloud_provider
                                if hasattr(cp, "model_id"):
                                    cp.model_id = chosen_model_id

                        if hasattr(self.orchestrator, "set_active_model"):
                            try:
                                res = self.orchestrator.set_active_model(chosen_model_id, durable=True)
                                if isinstance(res, (tuple, list)) and len(res) >= 3:
                                    prov, final_id, saved_path = res[:3]
                                    scope = f" (project override saved to {saved_path})" if saved_path else " (session-only)"
                                    print(f"{ANSI_GREEN}✓ Active model switched to: {final_id}{scope}{ANSI_RESET}")
                                    return
                            except Exception as exc:
                                logger.debug("Active model persistence fallback: %s", exc)
                        print(f"{ANSI_GREEN}✓ Active model switched to: {chosen_model_id}{ANSI_RESET}")
                        return
                    except Exception as exc:
                        print(f"{ANSI_RED}Model selection cancelled: {exc}{ANSI_RESET}")
                        return

            current = self.model_profile or "hybrid (Two-Tier MLX Local + Cloud)"
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Active Model Routing Configuration:{ANSI_RESET}")
            print(f"  Profile:          {current}")
            if hasattr(self.orchestrator, "router"):
                r = self.orchestrator.router
                prov_id = getattr(getattr(r, "cloud_provider", None), "provider_id", "cloud_frontier")
                print(f"  Tier-1 Local:     {getattr(r, 'local_model_id', 'local')}")
                print(f"  Tier-2 Provider:  {prov_id}")
                print(f"  Tier-2 Model:     {getattr(r, 'cloud_model_id', 'model')}")
                print(f"  Compressor Mode:  {getattr(r, 'compressor_mode', 'local')}")
                if hasattr(r, "budget_tracker"):
                    bt = r.budget_tracker
                    try:
                        max_usd = float(getattr(bt, "max_usd_per_task", 1.0))
                    except (TypeError, ValueError):
                        max_usd = 1.0
                    print(f"  Task Ceiling:     ${max_usd:.2f} USD")
            print()

    def _cmd_reasoning(self, arg: str = "") -> None:
        """Inspect or dynamically update the active model reasoning effort level."""
        from harness_core.core.reasoning_effort import (
            EFFORT_ALIASES,
            EFFORT_LADDER,
            clamp_effort,
            get_provider_supported_efforts,
            model_supports_reasoning,
        )

        router = getattr(self.orchestrator, "router", None)
        active_prov = getattr(router, "cloud_provider_type", None) or os.getenv("HEX_CLOUD_PROVIDER", "")
        active_model = getattr(router, "cloud_model_id", None) or os.getenv("HEX_CLOUD_MODEL_ID", "")
        supports = model_supports_reasoning(active_prov, active_model)
        supported_efforts = get_provider_supported_efforts(active_prov)

        level = arg.strip().lower()
        if not level:
            curr_effort = (
                getattr(router, "reasoning_effort", None)
                or os.getenv("HEX_REASONING_EFFORT")
                or ("medium" if supports else "none")
            )
            print()
            print(f"{ANSI_BOLD}{ANSI_CYAN}Model Reasoning Effort Telemetry{ANSI_RESET}")
            print(f"  Active Level:     {ANSI_GREEN}{curr_effort}{ANSI_RESET}")
            print(f"  Active Model:     {active_model or 'unconfigured'}")
            print(f"  Extended Thinking: {'Supported' if supports else 'Non-reasoning model'}")
            print(f"  Provider Set:     {', '.join(supported_efforts)}")
            print(f"  Canonical Ladder: {', '.join(EFFORT_LADDER)}")
            print(f"  Usage:            /reasoning <{' | '.join(EFFORT_LADDER)}>")
            print()
            return

        clean = EFFORT_ALIASES.get(level, level)
        if clean not in EFFORT_LADDER:
            print(f"{ANSI_YELLOW}Unknown reasoning effort '{arg}'. Canonical ladder: {', '.join(EFFORT_LADDER)}{ANSI_RESET}")
            return

        if router is not None:
            if hasattr(router, "set_reasoning_effort"):
                router.set_reasoning_effort(clean)
            else:
                router.reasoning_effort = clean
                if hasattr(router, "cloud_provider") and hasattr(router.cloud_provider, "reasoning_effort"):
                    router.cloud_provider.reasoning_effort = clean
        os.environ["HEX_REASONING_EFFORT"] = clean

        clamped = clamp_effort(clean, supported_efforts)
        clamp_note = f" (wire-clamped to '{clamped}' for {active_prov})" if clamped != clean and supports else ""
        print(f"{ANSI_GREEN}Reasoning effort updated to: {clean}{clamp_note} (session-only){ANSI_RESET}")

    def _cmd_compressor(self, arg: str = "") -> None:
        mode = arg.strip().lower()
        valid = ("deterministic", "cloud", "local", "off", "disabled")
        if mode not in valid:
            cur = getattr(getattr(self.orchestrator, "router", None), "compressor_mode", "deterministic")
            print(f"{ANSI_CYAN}Current log compressor mode:{ANSI_RESET} {cur} (Usage: /compressor <deterministic|cloud|local|off>; governs verbose log compression, not the live context window)")
            return
        if hasattr(self.orchestrator, "router"):
            self.orchestrator.router.compressor_mode = "off" if mode == "disabled" else mode
        print(f"{ANSI_GREEN}Log compressor mode updated to: {mode} (session-only; governs verbose log compression, not the live context window; sensitive/secret logs remain auto-pinned to local){ANSI_RESET}")

    def _cmd_compress(self, arg: str = "") -> None:
        """Manually compact the local session transcript buffer (display/rewind history).

        This does NOT shrink the live model context: agent loops build their context
        per run and compact it automatically during long runs.
        """
        from harness_core.cognition.context_compressor import (
            CompactionConfig,
            ContextCompactor,
            estimate_messages_tokens,
        )

        messages = getattr(self, "messages", [])
        if not messages:
            history_entries = getattr(self, "history", [])
            if history_entries:
                messages = [{"role": "user", "content": h} for h in history_entries]
                self.messages = messages

        if not messages:
            print(f"\n{ANSI_YELLOW}No conversation history to compact.{ANSI_RESET}\n")
            return

        orig_tokens = estimate_messages_tokens(messages)
        threshold = 0.5
        if arg.strip():
            try:
                threshold = float(arg.strip())
            except ValueError as exc:
                logger.debug("Ignoring invalid compression threshold %r: %s", arg, exc)

        compactor = ContextCompactor(
            CompactionConfig(
                max_context_tokens=max(500, orig_tokens),
                trigger_threshold=threshold,
            )
        )
        result = compactor.compact_messages(messages, force=True)

        if result.compacted_tokens < result.original_tokens:
            self.messages = result.compacted_messages
            self.last_compaction_result = result
            self.session_tokens_saved += (result.original_tokens - result.compacted_tokens)
            self.session_compression_ratio = result.compression_ratio
            pct_saved = (1.0 - result.compression_ratio) * 100
            print(
                f"\n{ANSI_GREEN}✓ Session Transcript Compacted{ANSI_RESET}\n"
                f"  Original:  {result.original_tokens:,} tokens ({len(result.compacted_messages) + result.phase3_summarized_turns} turns)\n"
                f"  Compacted: {result.compacted_tokens:,} tokens ({len(result.compacted_messages)} turns)\n"
                f"  Savings:   {pct_saved:.1f}% reduction\n"
                f"  Phase 1:   {result.phase1_demoted_tools} stale tool outputs demoted\n"
                f"  Phase 3:   {result.phase3_summarized_turns} middle turns summarized\n"
                f"  Note:      this trims the local transcript buffer only; the live model"
                f" context is compacted automatically by the agent loop during long runs."
            )
        else:
            print(
                f"\n{ANSI_CYAN}ℹ Transcript already compact ({orig_tokens:,} tokens). No compression applied.{ANSI_RESET}\n"
            )

    def _cmd_rewind(self, arg: str = "") -> None:
        """Rewind dialogue history to a specified previous turn with ledger branching."""
        target_spec = arg.strip() if arg.strip() else "-1"
        from harness_core.storage.timeline_rewind import TimelineRewindManager

        ledger = getattr(getattr(self, "orchestrator", None), "ledger", None)
        mgr = TimelineRewindManager(ledger=ledger)
        task_id = getattr(self, "active_task_id", None) or "session_console"

        result = mgr.rewind(task_id=task_id, target=target_spec, messages=getattr(self, "messages", []))
        self.messages = result.live_messages

        if hasattr(self, "react_loop") and self.react_loop is not None:
            if hasattr(self.react_loop, "messages"):
                self.react_loop.messages = list(self.messages)
            if hasattr(self.react_loop, "turns"):
                self.react_loop.turns = [
                    t for t in getattr(self.react_loop, "turns", [])
                    if getattr(t, "turn_index", 0) <= result.target_turn
                ]

        print(
            f"{ANSI_GREEN}✔ Rewound {result.turns_rewound} conversation turn(s) to turn "
            f"{result.target_turn} (Branch: {result.branch_id}). {len(self.messages)} message(s) "
            f"active; workspace files were not changed.{ANSI_RESET}"
        )
        if result.reverted_tool_count > 0:
            print(
                f"{ANSI_DIM}  Reverted {result.reverted_tool_count} tool call record(s) from "
                f"the superseded turns; no workspace files were rolled back.{ANSI_RESET}"
            )

    def _cmd_lease(self, arg: str = "") -> None:
        """Inspect, grant, or revoke temporal auto-approval leases."""
        parts = arg.strip().split()
        subcmd = parts[0].lower() if parts else "list"

        if not getattr(self, "approval_lease_manager", None):
            try:
                from harness_core.core.approval_lease import ApprovalLeaseManager
                ledger = getattr(self.orchestrator, "ledger", None)
                self.approval_lease_manager = ApprovalLeaseManager(ledger=ledger)
            except Exception as e:
                print(f"{ANSI_RED}ApprovalLeaseManager not available: {e}{ANSI_RESET}")
                return

        mgr = self.approval_lease_manager

        if subcmd in ("list", "ls", "status"):
            leases = mgr.list_active_leases()
            if not leases:
                print(f"{ANSI_DIM}No active temporal approval leases registered.{ANSI_RESET}")
                return

            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Active Temporal Approval Leases ({len(leases)}):{ANSI_RESET}")
            print(f"  {ANSI_BOLD}{'Lease ID':<18} {'Prefix/Paths':<30} {'Scope':<10} {'Expires In':<12}{ANSI_RESET}")
            print("  " + "─" * 72)
            now = time.time()
            for l in leases:
                desc = l.command_prefix or (", ".join(l.allowed_paths) if l.allowed_paths else "* (all)")
                if len(desc) > 28:
                    desc = desc[:25] + "..."
                remaining = max(0, int(l.expires_at - now))
                rem_str = f"{remaining}s" if remaining < 60 else f"{remaining // 60}m {remaining % 60}s"
                print(f"  {ANSI_GREEN}{l.lease_id:<18}{ANSI_RESET} {desc:<30} {l.scope:<10} {rem_str:<12}")
            print()

        elif subcmd in ("grant", "add", "new"):
            if len(parts) < 2:
                print(f"{ANSI_YELLOW}Usage: /lease grant <command_prefix> [ttl_seconds]{ANSI_RESET}")
                return
            prefix = parts[1]
            ttl = 900
            if len(parts) >= 3:
                try:
                    ttl = int(parts[2])
                except ValueError:
                    print(f"{ANSI_RED}Invalid TTL seconds: {parts[2]}. Defaulting to 900s.{ANSI_RESET}")
                    ttl = 900
            task_id = getattr(self, "active_task_id", None)
            lease = mgr.grant_lease(command_prefix=prefix, ttl_seconds=ttl, task_id=task_id)
            print(f"{ANSI_GREEN}✓ Granted temporal approval lease {lease.lease_id} for '{prefix}' (TTL: {ttl}s){ANSI_RESET}")

        elif subcmd in ("revoke", "rm", "cancel", "delete"):
            if len(parts) < 2:
                print(f"{ANSI_YELLOW}Usage: /lease revoke <lease_id>{ANSI_RESET}")
                return
            target_id = parts[1]
            success = mgr.revoke_lease(target_id)
            if success:
                print(f"{ANSI_GREEN}✓ Revoked approval lease {target_id}.{ANSI_RESET}")
            else:
                print(f"{ANSI_YELLOW}Lease {target_id} not found or already revoked.{ANSI_RESET}")

        elif subcmd in ("cleanup", "prune"):
            count = mgr.cleanup_expired()
            print(f"{ANSI_GREEN}✓ Pruned {count} expired or revoked approval lease(s).{ANSI_RESET}")

        else:
            print(f"{ANSI_YELLOW}Unknown lease subcommand: {subcmd}. Use: /lease [list | grant <prefix> [ttl] | revoke <id> | cleanup]{ANSI_RESET}")



    def _cmd_budget(self) -> None:
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Session Budget & Token Telemetry:{ANSI_RESET}")
        print(f"  Input Tokens:      {self.session_tokens_in:,}")
        print(f"  Output Tokens:     {self.session_tokens_out:,}")
        print(f"  Tokens Saved:      {self.session_tokens_saved:,}")
        ratio = f"{self.session_compression_ratio * 100:.1f}%" if self.session_compression_ratio > 0 else "0.0%"
        print(f"  Compression Ratio: {ratio}")
        print(f"  Session Cost:      ${self.session_cost_usd:.4f} USD")
        if hasattr(self.orchestrator, "router") and hasattr(self.orchestrator.router, "budget_tracker"):
            bt = self.orchestrator.router.budget_tracker
            spent = getattr(bt, "total_usd_spent", 0.0)
            print(f"  Lifetime Spend:    ${spent:.4f} USD")
        print()

    def _cmd_quota(self, arg: str = "") -> None:
        from harness_core.providers.antigravity_provider import AntigravityModelProvider, AntigravityOAuthManager

        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Google Antigravity OAuth & Quota Status:{ANSI_RESET}")
        mgr = AntigravityOAuthManager()
        cred = mgr.resolve_credential(auto_refresh=False)
        if not cred or not (cred.access_token or cred.refresh_token):
            print(f"  Status:           {ANSI_YELLOW}Unauthenticated{ANSI_RESET}")
            print("  Action:           Run `hex auth antigravity --auth-url` or sign in to Antigravity IDE")
            print()
            return

        print(f"  Session Status:   {ANSI_GREEN}Active (Subscription Quota){ANSI_RESET}")
        print(f"  Credential Source:{cred.source}")
        if cred.project_id:
            print(f"  Project ID:       {cred.project_id}")

        prov = getattr(getattr(self.orchestrator, "router", None), "cloud_provider", None)
        if not isinstance(prov, AntigravityModelProvider):
            prov = AntigravityModelProvider(oauth_manager=mgr)
        try:
            snap = prov.fetch_quota_status()
            print(f"  Plan Tier:        {snap.plan_name}")
            if snap.available_prompt_credits is not None:
                print(f"  Prompt Credits:   {snap.available_prompt_credits:,}")
            if snap.models:
                print("  Model Quotas:")
                for m in snap.models:
                    rem_pct = round(m.remaining_fraction * 100.0, 1)
                    col = ANSI_GREEN if rem_pct > 30 else (ANSI_YELLOW if rem_pct > 0 else ANSI_RED)
                    rst = f" (resets {m.reset_time})" if m.reset_time else ""
                    print(f"    • {m.model_id:<28} {col}{rem_pct:>5.1f}% remaining{ANSI_RESET}{rst}")
        except Exception as exc:
            print(f"  Live Quota Probe: {ANSI_DIM}{exc}{ANSI_RESET}")
        print()

    def _cmd_blast(self, arg: str = "") -> None:
        target = arg.strip()
        if not hasattr(self.orchestrator, "graphify") or self.orchestrator.graphify is None:
            print(f"{ANSI_YELLOW}Graphify adapter not initialized.{ANSI_RESET}")
            return
        if target in ("--html", "html"):
            out_path = self.workspace_root / ".hex" / "architecture_tree.html"
            if hasattr(self.orchestrator.graphify, "export_interactive_html"):
                saved = self.orchestrator.graphify.export_interactive_html(out_path, workspace_dir=self.workspace_root)
                print(f"{ANSI_GREEN}Interactive D3 Architecture Tree exported to:{ANSI_RESET} {saved}")
                return
        self.orchestrator.graphify.build_or_refresh(self.workspace_root)
        if not target or target.endswith((".py", ".ts", ".tsx", ".js", ".go", ".rs")):
            files = [target] if target else list(self.orchestrator.graphify.symbols_by_file.keys())[:2]
            br = self.orchestrator.graphify.compute_blast_radius(self.workspace_root, files)
            data = br.to_dict()
            data["risk_class"] = "R2" if files else "R0"
            print(render_blast_radius_tree(data))
            if hasattr(self.orchestrator.graphify, "analyze_architecture"):
                arch = self.orchestrator.graphify.analyze_architecture(self.workspace_root, top_n=5)
                print(f"\n{ANSI_DIM}{arch.get('compact_summary', '')}{ANSI_RESET}")
        else:
            q = self.orchestrator.graphify.query_symbol(target)
            data = {
                "modified_files": [f"{d['file']}:{d['qualified_name']}" for d in q.get("definitions", [])] or [target],
                "direct_callers": [c["qualified_name"] for c in q.get("hop1_callers", [])],
                "transitive_callers": [c["qualified_name"] for c in q.get("hop2_callers", [])],
                "pinned_tests": [],
                "risk_class": "R1",
            }
            print(render_blast_radius_tree(data))

    def _cmd_proof(self, arg: str = "") -> None:
        tid = arg.strip() or self.active_task_id
        if not tid and hasattr(self.orchestrator, "ledger"):
            tasks = self.orchestrator.ledger.list_tasks(limit=1)
            if tasks:
                tid = tasks[0]["task_id"]
        if not tid:
            print(f"{ANSI_DIM}No task available for proof inspection.{ANSI_RESET}")
            return
        proof = self.orchestrator.ledger.get_proof_bundle(tid)
        if not proof:
            print(f"{ANSI_YELLOW}No Proof-Carrying Artifact bundle found for task {tid}.{ANSI_RESET}")
            return
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Proof-Carrying Artifact Bundle ({proof['proof_id']}):{ANSI_RESET}")
        print(f"  Task ID:          {proof['task_id']}")
        print(f"  Workspace SHA:    {proof['workspace_tree_sha']}")
        print(f"  Git Diff SHA:     {proof['git_diff_sha']}")
        print(f"  Ledger Signature: {ANSI_GREEN}{proof['ledger_signature']}{ANSI_RESET}")
        diff_txt = proof.get("git_diff_text", "")
        if diff_txt:
            print(render_unified_diff(diff_txt, title=f"Proof Diff ({tid})"))

    def _cmd_memory(self, arg: str = "") -> None:
        from harness_core.cognition.memory import (
            AMEMController,
            CuratedMemoryStore,
            GuardrailsManager,
            HistorySnapshotManager,
            MemoryLifecycleManager,
        )
        ws = getattr(self, "workspace_root", None) or Path.cwd()
        store = CuratedMemoryStore(workspace_root=ws)
        controller = AMEMController(workspace_root=ws, store=store)
        lifecycle = MemoryLifecycleManager(workspace_root=ws, controller=controller)
        history_mgr = HistorySnapshotManager(workspace_root=ws)

        parts = arg.strip().split(maxsplit=1)
        subcmd = parts[0].lower() if parts else ""
        subarg = parts[1].strip() if len(parts) > 1 else ""

        if subcmd == "history":
            target = subarg or "memory"
            snaps = history_mgr.list_history(target)
            if not snaps:
                print(f"{ANSI_DIM}No history snapshots found for {target}.{ANSI_RESET}")
                return
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Memory History ({target}, {len(snaps)} snapshots):{ANSI_RESET}")
            for s in snaps:
                print(f"  • {ANSI_BOLD}{s['timestamp']}{ANSI_RESET} ({s['size']} bytes) — {s.get('created_iso', '')}")
            print()
            return

        elif subcmd == "rollback":
            if not subarg:
                print(f"{ANSI_YELLOW}Usage: /memory rollback <timestamp>{ANSI_RESET}")
                return
            ok = history_mgr.rollback("memory", subarg)
            if ok:
                print(f"{ANSI_GREEN}✓ Successfully rolled back memory to snapshot {subarg}.{ANSI_RESET}")
            else:
                print(f"{ANSI_RED}✗ Failed to rollback: snapshot {subarg} not found.{ANSI_RESET}")
            return

        elif not arg.strip():
            # Summary of active memory tokens and guardrails
            entries_info = store.list_entries("all")
            targets_data = entries_info.get("targets", {})
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Governed Curated Memory Summary:{ANSI_RESET}")
            for t_name, data in targets_data.items():
                print(f"  • {ANSI_BOLD}{t_name.upper()}{ANSI_RESET}: {data['usage']} chars ({data['count']} entries)")
            guardrails_mgr = GuardrailsManager(workspace_root=ws)
            rules = guardrails_mgr.list_guardrails()
            print(f"  • {ANSI_BOLD}GUARDRAILS{ANSI_RESET}: {len(rules)} active [AVOID] invariants")
            print()
            return

        else:
            # Query active memory, legacy orchestrator memory, and FTS5 cold archive
            query = arg.strip()
            legacy_mems = []
            if hasattr(self.orchestrator, "memory") and hasattr(self.orchestrator.memory, "retrieve_memories"):
                try:
                    legacy_mems = self.orchestrator.memory.retrieve_memories(
                        project_id=getattr(self, "project_id", "default"),
                        query=query,
                        include_personal=True,
                        include_episodic=True,
                        workspace_dir=ws,
                    )
                except Exception:
                    legacy_mems = []

            active_matches = []
            for item in controller.list_memories("all"):
                if query.lower() in item.text.lower() or any(query.lower() in t.lower() for t in item.tags):
                    active_matches.append(item)

            archived = lifecycle.search_archived_memories(query, limit=5)

            if not legacy_mems and not active_matches and not archived:
                print(f"{ANSI_DIM}No matching governed memories found.{ANSI_RESET}")
                return

            if legacy_mems:
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Governed Memories ({len(legacy_mems)}):{ANSI_RESET}")
                for m in legacy_mems:
                    stale_tag = f" {ANSI_YELLOW}[STALE - CODE CHANGED]{ANSI_RESET}" if m.get("is_stale") else ""
                    outcome_tag = f" [{m.get('outcome', 'useful')}]" if m.get("outcome") else ""
                    nodes_str = f" (nodes: {', '.join(m['source_nodes'])})" if m.get("source_nodes") else ""
                    print(
                        f"  • [{m['scope']}]{outcome_tag}{stale_tag} {ANSI_BOLD}{m['subject']}{ANSI_RESET}: "
                        f"{m['content']}{nodes_str} (conf={m['confidence']})"
                    )

            if active_matches or archived:
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Memory Results for '{query}':{ANSI_RESET}")
                for m in active_matches:
                    print(f"  • [{m.scope}] {ANSI_BOLD}{m.text}{ANSI_RESET} (hits: {m.hit_counter})")
                for a in archived:
                    print(f"  • {ANSI_DIM}[archived:{a['target']}]{ANSI_RESET} {a['content']} ({a['reason']})")
            print()

    def _cmd_remember(self, arg: str = "") -> None:
        if ":" not in arg:
            print(f"{ANSI_YELLOW}Usage: /remember <subject>: <content>{ANSI_RESET}")
            return
        subj, content = arg.split(":", 1)
        mem = self.orchestrator.memory.write_memory(
            scope="project",
            project_id=self.project_id,
            subject=subj.strip(),
            content=content.strip(),
            workspace_dir=self.workspace_root,
        )
        print(f"{ANSI_GREEN}✓ Stored governed project memory {mem['memory_id']} ('{mem['subject']}').{ANSI_RESET}")

    def _cmd_reflect(self) -> None:
        if not hasattr(self.orchestrator, "graphify") or not hasattr(self.orchestrator.graphify, "reflect_work_memory"):
            print(f"{ANSI_YELLOW}Graphify reflection unavailable.{ANSI_RESET}")
            return
        res = self.orchestrator.graphify.reflect_work_memory(self.workspace_root)
        md = (res.get("lessons_markdown") or "").strip()
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Graphify Work-Memory Reflection ({res.get('lessons_path')}):{ANSI_RESET}")
        print(md if md else f"{ANSI_DIM}No work-memory outcomes recorded yet.{ANSI_RESET}")
        print()

    def _cmd_search(self, arg: str = "") -> None:
        q = arg.strip()
        if not q:
            print(f"{ANSI_YELLOW}Usage: /search <query>{ANSI_RESET}")
            return
        if hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "search_tasks"):
            results = self.orchestrator.ledger.search_tasks(q, project_id=self.project_id)
            if not results:
                print(f"{ANSI_DIM}No tasks matched '{q}'.{ANSI_RESET}")
                return
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}FTS5 Search Results ({len(results)}):{ANSI_RESET}")
            for r in results:
                d = r.to_dict() if hasattr(r, "to_dict") else dict(r)
                print(f"  • [{d.get('task_id')}] ({d.get('status')}) score={d.get('score')}: {d.get('snippet')}")
            print()

    def _cmd_doctor(self, arg: str = "") -> None:
        from harness_core.client.doctor import HexDoctor

        doc = HexDoctor(workspace_root=self.workspace_root, data_dir=getattr(self.orchestrator, "data_dir", None))
        rep = doc.run_diagnostics(fix=("--fix" in arg), live=("--live" in arg))
        print(rep.format_summary(color=True))

    def _cmd_recipe(self) -> None:
        from harness_core.capabilities.recipes import detect_recipe

        rcp = detect_recipe(self.workspace_root)
        if not rcp:
            print(f"{ANSI_YELLOW}No build/test recipe detected in {self.workspace_root}.{ANSI_RESET}")
            return
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Detected Project Recipe:{ANSI_RESET} {rcp.name} ({rcp.kind})")
        print(f"  Bootstrap: {rcp.bootstrap or 'None'}")
        print(f"  Build:     {rcp.build or 'None'}")
        print(f"  Test:      {rcp.test}")
        print(f"  Start:     {rcp.start or 'None'}")
        print()

    def _cmd_lsp(self, arg: str = "") -> None:
        from harness_core.lsp.manager import LSPManager
        from harness_core.lsp.registry import LanguageServerRegistry

        reg = LanguageServerRegistry()
        tokens = arg.strip().split()
        subaction = tokens[0].lower() if tokens else ""
        target_file = tokens[1] if len(tokens) > 1 else None

        mgr = getattr(self.orchestrator, "lsp_manager", None)
        created_mgr = False
        if mgr is None:
            mgr = LSPManager(workspace_root=self.workspace_root, registry=reg)
            created_mgr = True

        try:
            if subaction in ("status", "servers"):
                specs = reg.get_all_specs()
                detected_specs = reg.detect_workspace_servers(self.workspace_root)
                detected_langs = {s.language_id for s in detected_specs}

                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Polyglot Language Server Status ({Path(self.workspace_root).name}):{ANSI_RESET}")
                header = f"  {'LANGUAGE':<12} {'SERVER':<26} {'STATUS':<14} {'EXTENSIONS'}"
                print(f"{ANSI_BOLD}{header}{ANSI_RESET}")
                print(f"  {'-' * (len(header) - 2)}")
                for spec in specs:
                    installed_bin = spec.resolve_binary()
                    badge = f"{ANSI_GREEN}[INSTALLED]{ANSI_RESET}" if installed_bin else f"{ANSI_DIM}[NOT FOUND]{ANSI_RESET}"
                    det = " *" if spec.language_id in detected_langs else ""
                    exts = ", ".join(spec.file_extensions)
                    print(f"  {spec.language_id + det:<12} {spec.server_name:<26} {badge:<23} {exts}")
                print(f"\n{ANSI_DIM}  (* = detected in workspace root){ANSI_RESET}\n")

            elif subaction in ("diagnostics", "diag"):
                f_path = (self.workspace_root / target_file).resolve() if target_file else None
                if f_path and f_path.is_file():
                    mgr.sync_file(f_path)
                    diags = mgr.get_diagnostics(file_path=f_path)
                else:
                    diags = mgr.get_diagnostics()

                errors = [d for d in diags if d.severity == 1 or getattr(d, "severity_name", "") == "ERROR"]
                warnings = [d for d in diags if d.severity == 2 or getattr(d, "severity_name", "") == "WARNING"]

                scope_label = target_file if target_file else "Workspace"
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}LSP Compiler Diagnostics — {scope_label}:{ANSI_RESET}")
                print(f"  Errors: {ANSI_RED}{len(errors)}{ANSI_RESET} | Warnings: {ANSI_YELLOW}{len(warnings)}{ANSI_RESET} | Total: {len(diags)}")

                if not diags:
                    print(f"  {ANSI_GREEN}No compiler syntax errors or warnings detected.{ANSI_RESET}\n")
                else:
                    print()
                    for d in diags:
                        rel_p = str(d.file_path)
                        try:
                            rel_p = str(Path(d.file_path).relative_to(self.workspace_root))
                        except Exception as exc:
                            logger.debug("Diagnostic path relative formatting skipped: %s", exc)
                        sev_badge = f"{ANSI_RED}[ERROR]{ANSI_RESET}" if d.severity == 1 or getattr(d, "severity_name", "") == "ERROR" else f"{ANSI_YELLOW}[WARN]{ANSI_RESET}"
                        code_str = f" [{d.code}]" if getattr(d, "code", None) else ""
                        print(f"  {rel_p}:{d.line + 1}:{d.character + 1} {sev_badge}{code_str} {d.message}")
                    print()

            else:
                detected_specs = reg.detect_workspace_servers(self.workspace_root)
                installed_detected = [s for s in detected_specs if s.resolve_binary()]
                diags = mgr.get_diagnostics()
                errors = [d for d in diags if d.severity == 1 or getattr(d, "severity_name", "") == "ERROR"]
                warnings = [d for d in diags if d.severity == 2 or getattr(d, "severity_name", "") == "WARNING"]

                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Language Server Protocol (LSP) Gateway Summary:{ANSI_RESET}")
                print(f"  Workspace:        {self.workspace_root}")
                active_langs = mgr.active_languages
                print(f"  Active Servers:   {', '.join(active_langs) if active_langs else '(none running)'}")
                detected_names = [f"{s.language_id}:{s.server_name}" for s in installed_detected]
                print(f"  Detected Specs:   {', '.join(detected_names) if detected_names else '(none installed)'}")
                print(f"  Compiler Status:  Errors: {ANSI_RED}{len(errors)}{ANSI_RESET} | Warnings: {ANSI_YELLOW}{len(warnings)}{ANSI_RESET}")
                if errors:
                    print(f"\n{ANSI_BOLD}{ANSI_RED}Top Fatal Syntax / Compiler Errors:{ANSI_RESET}")
                    for d in errors[:5]:
                        rel_p = str(d.file_path)
                        try:
                            rel_p = str(Path(d.file_path).relative_to(self.workspace_root))
                        except Exception as exc:
                            logger.debug("Warning path relative formatting skipped: %s", exc)
                        print(f"  • {rel_p}:{d.line + 1}:{d.character + 1} - {d.message}")
                print(f"\n{ANSI_DIM}  Use '/lsp status' for full server matrix, '/lsp diagnostics [file]' for details.{ANSI_RESET}\n")

        finally:
            if created_mgr:
                mgr.close_all()

    def _cmd_voice(self, arg: str = "") -> None:
        sub = arg.strip().split()
        subcmd = sub[0].lower() if sub else "status"
        param = sub[1] if len(sub) > 1 else ""

        if subcmd == "on":
            self.voice_engine.config.tts_enabled = True
            self.voice_engine.config.stt_enabled = True
            self.voice_engine.unmute()
            self.voice_engine.speak("Voice mode enabled", clean=False)
            print(f"\n{ANSI_GREEN}✔ Voice mode enabled (TTS and speech capture active).{ANSI_RESET}\n")
        elif subcmd == "off":
            self.voice_engine.config.tts_enabled = False
            self.voice_engine.config.stt_enabled = False
            self.voice_engine.stop()
            print(f"\n{ANSI_YELLOW}⏹ Voice mode disabled.{ANSI_RESET}\n")
        elif subcmd == "mute":
            is_muted = self.voice_engine.toggle_mute()
            if is_muted:
                print(f"\n{ANSI_YELLOW}🔇 Voice muted.{ANSI_RESET}\n")
            else:
                print(f"\n{ANSI_GREEN}🎙️ Voice unmuted.{ANSI_RESET}\n")
        elif subcmd == "voice":
            if param:
                self.voice_engine.set_voice(param)
                print(f"\n{ANSI_GREEN}✔ Voice set to: {param}{ANSI_RESET}\n")
            else:
                curr = self.voice_engine.config.voice_name or "(system default)"
                print(f"\n{ANSI_CYAN}Current voice: {curr}{ANSI_RESET}\n")
        elif subcmd == "rate":
            if param:
                try:
                    wpm = int(param)
                    self.voice_engine.set_rate(wpm)
                    print(f"\n{ANSI_GREEN}✔ Speech rate set to: {self.voice_engine.config.speech_rate} wpm{ANSI_RESET}\n")
                except ValueError:
                    print(f"\n{ANSI_RED}Invalid speech rate: {param}. Please provide an integer (80-400).{ANSI_RESET}\n")
            else:
                print(f"\n{ANSI_CYAN}Current speech rate: {self.voice_engine.config.speech_rate} wpm{ANSI_RESET}\n")
        elif subcmd == "status":
            from harness_core.capabilities.voice import probe_audio_hardware

            hw = probe_audio_hardware()
            v_stat = (
                "MUTED"
                if self.voice_engine.is_muted()
                else ("ON" if self.voice_engine.config.tts_enabled else "OFF")
            )
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}HEX Hands-Free Voice Status:{ANSI_RESET}")
            print(f"  Voice Mode:     {v_stat}")
            print(f"  TTS Enabled:    {self.voice_engine.config.tts_enabled}")
            print(f"  STT Enabled:    {self.voice_engine.config.stt_enabled}")
            print(f"  Muted:          {self.voice_engine.is_muted()}")
            print(f"  Active Voice:   {self.voice_engine.config.voice_name or '(default)'}")
            print(f"  Speech Rate:    {self.voice_engine.config.speech_rate} wpm")
            print(f"  Backend:        {self.voice_engine.config.backend}")
            print(f"  Host Platform:  {hw.get('platform')}")
            print(f"  TTS Synthesizer:{hw.get('tts_engine') or 'None (using mock)'}")
            print(f"  Audio Output:   {hw.get('audio_player') or 'None'}")
            print(f"  Audio Input:    {hw.get('mic_tool') or 'None'}\n")
        else:
            print(f"\n{ANSI_RED}Usage: /voice [on|off|mute|status|rate <wpm>|voice <name>]{ANSI_RESET}\n")

    def _cmd_gc(self, arg: str = "") -> None:
        """Run storage retention garbage collection sweep from TUI."""
        dry_run = "dry-run" in arg.lower() or "--dry-run" in arg.lower()
        print(f"\n{ANSI_CYAN}Running storage garbage collection sweep...{ANSI_RESET}")
        try:
            from harness_core.storage.gc import GarbageCollector

            collector = getattr(self.orchestrator, "gc", None) or GarbageCollector(
                data_dir=getattr(self.orchestrator, "data_dir", None) or (Path.home() / ".hex" / "data"),
                ledger=getattr(self.orchestrator, "ledger", None),
                workspace_root=self.workspace_root,
            )
            report = collector.run_sweep(dry_run=dry_run, full_vacuum=False)
            print(report.format_summary(color=True) + "\n")
        except Exception as exc:
            print(f"\n{ANSI_RED}GC sweep failed: {exc}{ANSI_RESET}\n")

    def _cmd_backup(self) -> None:
        from harness_core.storage.backup import create_backup

        res = create_backup(data_dir=getattr(self.orchestrator, "data_dir", None), workspace_root=self.workspace_root, quick=True)
        print(f"{ANSI_GREEN}✓ Quick state backup created:{ANSI_RESET} {res['backup_path']} ({res['files_archived']} files)")

    def _cmd_dump(self) -> None:
        from harness_core.storage.backup import generate_dump

        print(generate_dump(data_dir=getattr(self.orchestrator, "data_dir", None), workspace_root=self.workspace_root))

    def _cmd_workers(self) -> None:
        workers = self.orchestrator.ledger.list_workers() if hasattr(self.orchestrator, "ledger") else []
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}Registered Distributed Workers ({len(workers)}):{ANSI_RESET}")
        for w in workers:
            print(
                f"  • {ANSI_BOLD}{w['worker_id']}{ANSI_RESET} [{w['machine_class']}] "
                f"CoW={w['cow_backend']} Health={w.get('health', 'HEALTHY')} Heartbeat={w.get('last_heartbeat_at')}"
            )
        print()

    def _cmd_harness2(self) -> None:
        if not hasattr(self.orchestrator, "harness2_adapter"):
            print(f"{ANSI_YELLOW}Harness² adapter not available.{ANSI_RESET}")
            return
        res = self.orchestrator.harness2_adapter.propose_and_evaluate_candidate(
            parent_revision_id=None,
            base_tree={"systemprompt.md": "# Base Agent Instructions\nUse read_file.\n"},
            candidate_tree={"systemprompt.md": "# Refined Agent Instructions\nUse read_file and query_graphify.\n"},
            run_demo_probe=True,
        )
        print(
            f"{ANSI_GREEN}✓ Harness² Propose-Probe-Compose complete:{ANSI_RESET} "
            f"Revision {res['revision_id']} ({res['status']}) · Eval {res['evaluation_id']}"
        )

    def _cmd_subagents(self, arg: str = "") -> None:
        """Display live and completed subagents."""
        mgr = getattr(self.orchestrator, "subagent_manager", None)
        if mgr is None:
            print(f"\n{ANSI_YELLOW}⚠ Subagent Manager is not initialized on current orchestrator.{ANSI_RESET}\n")
            return

        active = mgr.list_active_subagents()
        if not active:
            print(f"\n{ANSI_CYAN}ℹ No active or historical subagents found in current session.{ANSI_RESET}\n")
            return

        print(f"\n{ANSI_BOLD}{ANSI_CYAN}HEX Sub-Agent Delegation Registry ({len(active)} agents):{ANSI_RESET}\n")
        header = f"  {'ID':<18} {'ROLE':<12} {'DEPTH':<7} {'STATUS':<12} {'CALLS':<7} {'GOAL'}"
        print(f"{ANSI_DIM}{header}{ANSI_RESET}")
        print(f"  {'-' * 80}")
        for sa in active:
            status_color = ANSI_GREEN if sa['status'] == 'completed' else (ANSI_YELLOW if sa['status'] == 'running' else ANSI_RED)
            goal_preview = sa['goal'][:35] + "..." if len(sa['goal']) > 35 else sa['goal']
            print(
                f"  {sa['subagent_id']:<18} {sa['role']:<12} {sa['depth']:<7} "
                f"{status_color}{sa['status']:<12}{ANSI_RESET} {sa['tool_calls_count']:<7} {goal_preview}"
            )
        print()

    def _cmd_ps(self, arg: str = "") -> None:
        """Display background supervised processes or manage/view specific process."""
        from harness_core.runtime.process_registry import get_process_registry

        registry = getattr(getattr(self.orchestrator, "gateway", None), "process_registry", None) or get_process_registry()
        arg_str = arg.strip()

        if arg_str.startswith("kill "):
            proc_id = arg_str[5:].strip()
            if not proc_id:
                print(f"\n{ANSI_RED}Usage: /ps kill <proc_id>{ANSI_RESET}\n")
                return
            try:
                res = registry.kill(proc_id)
                print(f"\n{ANSI_GREEN}✔ Terminated process {proc_id} (status: {res.get('status')}){ANSI_RESET}\n")
            except KeyError:
                print(f"\n{ANSI_RED}✖ Process not found: {proc_id}{ANSI_RESET}\n")
            except Exception as e:
                print(f"\n{ANSI_RED}✖ Failed killing process {proc_id}: {e}{ANSI_RESET}\n")
            return

        # If arg is a specific process ID
        if arg_str:
            try:
                session = registry.get(arg_str)
            except KeyError:
                session = None

            if session:
                s_dict = session.to_dict()
                st_val = str(s_dict.get("status", "")).lower()
                st_color = (
                    ANSI_GREEN if st_val == "running"
                    else (ANSI_BLUE if st_val == "completed"
                          else (ANSI_RED if st_val == "failed" else ANSI_YELLOW))
                )
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Background Process Details:{ANSI_RESET}")
                print(f"  ID:          {s_dict.get('id')}")
                print(f"  PID:         {s_dict.get('pid') or '-'}")
                print(f"  Status:      {st_color}{st_val.upper()}{ANSI_RESET}")
                print(f"  Uptime:      {s_dict.get('uptime')}s")
                print(f"  PTY:         {'YES' if s_dict.get('pty_enabled') else 'NO'}")
                print(f"  Exit Code:   {s_dict.get('exit_code') if s_dict.get('exit_code') is not None else '-'}")
                print(f"  CWD:         {s_dict.get('cwd')}")
                print(f"  Command:     {s_dict.get('command')}")
                tail = registry.get_tail_output(session.id, n=2000, strip_ansi_codes=False)
                print(f"\n{ANSI_BOLD}Terminal Tail ({len(tail)} chars):{ANSI_RESET}")
                print(f"{ANSI_DIM}{'─' * 60}{ANSI_RESET}")
                print(tail if tail else "(no output recorded)")
                print(f"{ANSI_DIM}{'─' * 60}{ANSI_RESET}\n")
                return
            else:
                print(f"\n{ANSI_RED}Process not found: {arg_str}. Showing all processes:{ANSI_RESET}\n")

        # Otherwise, query list_processes
        procs = registry.list_processes()
        if not procs:
            print(f"\n{ANSI_CYAN}ℹ No background processes currently tracked by ProcessRegistry.{ANSI_RESET}\n")
            return

        if HAS_RICH:
            table = RichTable(title=f"HEX PTY Background Process Supervisor ({len(procs)} processes)")
            table.add_column("ID", style="cyan", no_wrap=True)
            table.add_column("PID", style="magenta", justify="right")
            table.add_column("STATUS", justify="center")
            table.add_column("UPTIME", justify="right")
            table.add_column("PTY", justify="center")
            table.add_column("COMMAND", style="white")
            table.add_column("OUTPUT TAIL", style="dim")

            for p in procs:
                status_str = str(p.get("status", "")).upper()
                if status_str == "RUNNING":
                    status_styled = "[green]RUNNING[/green]"
                elif status_str == "COMPLETED":
                    status_styled = "[blue]COMPLETED[/blue]"
                elif status_str == "FAILED":
                    status_styled = "[red]FAILED[/red]"
                elif status_str == "KILLED":
                    status_styled = "[yellow]KILLED[/yellow]"
                else:
                    status_styled = status_str

                tail = registry.get_tail_output(p["id"], n=50, strip_ansi_codes=True).replace("\n", " ").strip()
                if len(tail) > 40:
                    tail = tail[-37:] + "..."
                cmd = p.get("command", "")
                if len(cmd) > 30:
                    cmd = cmd[:27] + "..."

                table.add_row(
                    p.get("id", ""),
                    str(p.get("pid") or "-"),
                    status_styled,
                    f"{p.get('uptime', 0.0):.1f}s",
                    "✓" if p.get("pty_enabled") else "✗",
                    cmd,
                    tail or "-",
                )
            console = RichConsole()
            console.print(table)
            print()
        else:
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}HEX PTY Background Process Supervisor ({len(procs)} processes):{ANSI_RESET}\n")
            header = f"  {'ID':<16} {'PID':<8} {'STATUS':<12} {'UPTIME':<9} {'PTY':<5} {'COMMAND':<25} {'OUTPUT TAIL'}"
            print(f"{ANSI_DIM}{header}{ANSI_RESET}")
            print(f"  {'-' * 85}")
            for p in procs:
                st = str(p.get("status", "")).upper()
                color = (
                    ANSI_GREEN if st == "RUNNING"
                    else (ANSI_BLUE if st == "COMPLETED"
                          else (ANSI_RED if st == "FAILED" else ANSI_YELLOW))
                )
                tail = registry.get_tail_output(p["id"], n=40, strip_ansi_codes=True).replace("\n", " ").strip()
                if len(tail) > 30:
                    tail = tail[-27:] + "..."
                cmd = p.get("command", "")
                if len(cmd) > 23:
                    cmd = cmd[:20] + "..."
                pty_str = "YES" if p.get("pty_enabled") else "NO"
                uptime_str = f"{p.get('uptime', 0.0):.1f}s"
                pid_str = str(p.get("pid") or "-")
                status_field = f"{color}{st:<12}{ANSI_RESET}"
                print(f"  {p.get('id', ''):<16} {pid_str:<8} {status_field} {uptime_str:<9} {pty_str:<5} {cmd:<25} {tail or '-'}")
            print()

    def _cmd_react(self, arg: str = "") -> None:
        """Toggle continuous multi-turn autonomous ReAct tool loop."""
        val = arg.strip().lower()
        if val in ("on", "1", "true", "enable", "enabled"):
            self.react_mode = True
            print(f"\n{ANSI_GREEN}✔ ReAct multi-turn autonomous tool loop enabled.{ANSI_RESET}\n")
        elif val in ("off", "0", "false", "disable", "disabled"):
            self.react_mode = False
            print(f"\n{ANSI_YELLOW}○ ReAct multi-turn autonomous tool loop disabled.{ANSI_RESET}\n")
        elif not val:
            self.react_mode = not getattr(self, "react_mode", False)
            state = f"{ANSI_GREEN}ON{ANSI_RESET}" if self.react_mode else f"{ANSI_YELLOW}OFF{ANSI_RESET}"
            print(f"\nReAct multi-turn tool loop is now {state}.\n")
        else:
            print(f"\n{ANSI_RED}Usage: /react [on|off]{ANSI_RESET}\n")

    def _cmd_kernel(self, arg: str = "") -> None:
        """Inspect and manage persistent REPL code kernels."""
        from harness_core.runtime.code_kernel import get_kernel_registry

        gateway = getattr(self.orchestrator, "gateway", None)
        registry = getattr(gateway, "kernel_registry", None) or get_kernel_registry()
        owner = getattr(gateway, "_active_session_key", "") or self.project_id or "default"
        ws_path = str(self.workspace_root) if self.workspace_root else os.getcwd()

        arg_str = arg.strip()
        subcmd = ""
        subarg = ""
        if arg_str:
            parts = arg_str.split(maxsplit=1)
            subcmd = parts[0].lower()
            subarg = parts[1] if len(parts) > 1 else ""
        else:
            subcmd = "status"

        if subcmd == "status":
            with registry._lock:
                kernels_list = list(registry._kernels.values())

            if not kernels_list:
                print(f"\n{ANSI_CYAN}ℹ No active code kernels currently tracked by KernelRegistry.{ANSI_RESET}\n")
                return

            if HAS_RICH:
                table = RichTable(title=f"HEX REPL Code Kernels ({len(kernels_list)} active)")
                table.add_column("OWNER", style="cyan")
                table.add_column("CWD", style="white")
                table.add_column("STATUS", justify="center")
                table.add_column("PID", style="magenta", justify="right")
                table.add_column("EXEC COUNT", justify="right")
                table.add_column("UPTIME", justify="right")
                table.add_column("LAST USED", justify="right")

                for k in kernels_list:
                    if k.alive():
                        st_text = "[green]RUNNING[/green]"
                    elif k.dead():
                        st_text = "[red]DEAD[/red]"
                    else:
                        st_text = "[yellow]PENDING[/yellow]"

                    pid_str = str(k.proc.pid) if k.proc and k.proc.pid else "-"
                    exec_str = str(k.execution_count)
                    now = time.monotonic()
                    created = getattr(k, "created_at", k.last_used)
                    uptime_str = f"{max(0.0, now - created):.1f}s"
                    last_str = f"{max(0.0, now - k.last_used):.1f}s ago"
                    cwd_display = k.cwd if len(k.cwd) <= 30 else "..." + k.cwd[-27:]

                    table.add_row(
                        str(k.owner),
                        cwd_display,
                        st_text,
                        pid_str,
                        exec_str,
                        uptime_str,
                        last_str,
                    )
                RichConsole().print(table)
                print()
            else:
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Active HEX REPL Code Kernels ({len(kernels_list)}):{ANSI_RESET}")
                print(f"  {'OWNER':<15} {'STATUS':<10} {'PID':<8} {'EXEC':<6} {'UPTIME':<9} {'LAST USED':<12} {'CWD'}")
                print(f"  {'-'*15} {'-'*10} {'-'*8} {'-'*6} {'-'*9} {'-'*12} {'-'*30}")
                for k in kernels_list:
                    if k.alive():
                        st_color = f"{ANSI_GREEN}RUNNING{ANSI_RESET}"
                    elif k.dead():
                        st_color = f"{ANSI_RED}DEAD{ANSI_RESET}"
                    else:
                        st_color = f"{ANSI_YELLOW}PENDING{ANSI_RESET}"

                    pid_str = str(k.proc.pid) if k.proc and k.proc.pid else "-"
                    exec_str = str(k.execution_count)
                    now = time.monotonic()
                    created = getattr(k, "created_at", k.last_used)
                    uptime_str = f"{max(0.0, now - created):.1f}s"
                    last_str = f"{max(0.0, now - k.last_used):.1f}s ago"
                    cwd_display = k.cwd if len(k.cwd) <= 30 else "..." + k.cwd[-27:]
                    print(f"  {str(k.owner):<15} {st_color:<19} {pid_str:<8} {exec_str:<6} {uptime_str:<9} {last_str:<12} {cwd_display}")
                print()

        elif subcmd == "reset":
            kernel, _ = registry.get_or_create(owner=owner, cwd=ws_path, reset=True)
            print(f"\n{ANSI_GREEN}✔ Code kernel reset. State and variables cleared.{ANSI_RESET}\n")

        elif subcmd in ("vars", "inspect"):
            kernel, _ = registry.get_or_create(owner=owner, cwd=ws_path)
            inspect_snippet = (
                "import json as _kjson\n"
                "_vars = [(k, type(v).__name__, repr(v)[:60]) for k, v in sorted(GLOBALS.items()) "
                "if not k.startswith('_') and k != 'GLOBALS']\n"
                "print(_kjson.dumps(_vars))\n"
            )
            raw_res = kernel.execute(code=inspect_snippet, timeout=10.0)
            stdout_text = raw_res.get("stdout", "").strip()

            vars_list: list[list[str]] = []
            if raw_res.get("status") == "ok" and stdout_text:
                try:
                    vars_list = json.loads(stdout_text)
                except Exception:
                    vars_list = []

            if not vars_list:
                print(f"\n{ANSI_CYAN}ℹ No user-defined variables in active kernel namespace.{ANSI_RESET}\n")
                return

            if HAS_RICH:
                table = RichTable(title=f"Active Kernel Variables ({len(vars_list)})")
                table.add_column("VARIABLE", style="cyan")
                table.add_column("TYPE", style="green")
                table.add_column("VALUE", style="white")
                for item in vars_list:
                    if len(item) >= 3:
                        table.add_row(str(item[0]), str(item[1]), str(item[2]))
                RichConsole().print(table)
                print()
            else:
                print(f"\n{ANSI_BOLD}{ANSI_CYAN}Active Kernel Variables ({len(vars_list)}):{ANSI_RESET}")
                print(f"  {'VARIABLE':<20} {'TYPE':<15} {'VALUE'}")
                print(f"  {'-'*20} {'-'*15} {'-'*30}")
                for item in vars_list:
                    if len(item) >= 3:
                        print(f"  {ANSI_BOLD}{str(item[0]):<20}{ANSI_RESET} {ANSI_GREEN}{str(item[1]):<15}{ANSI_RESET} {str(item[2])}")
                print()

        elif subcmd == "exec":
            code = subarg.strip()
            if not code:
                print(f"\n{ANSI_RED}Usage: /kernel exec <code>{ANSI_RESET}\n")
                return
            kernel, _ = registry.get_or_create(owner=owner, cwd=ws_path)
            res = kernel.execute(code=code, timeout=30.0)
            out = res.get("stdout", "")
            err = res.get("stderr", "")
            trace = res.get("traceback", "")
            st = res.get("status", "ok")
            color = ANSI_GREEN if st == "ok" else ANSI_RED
            print(f"\n{ANSI_BOLD}[Kernel Cell #{res.get('execution_count')} ({color}{st.upper()}{ANSI_RESET}{ANSI_BOLD})]{ANSI_RESET}")
            if out:
                print(out, end="" if out.endswith("\n") else "\n")
            if err or trace:
                print(f"{ANSI_RED}{err or trace}{ANSI_RESET}")
            if res.get("warning"):
                print(f"{ANSI_YELLOW}[Warning: {res['warning']}]{ANSI_RESET}")
            print()

        else:
            print(f"\n{ANSI_RED}Usage: /kernel [status | reset | vars | exec <code>]{ANSI_RESET}\n")

    def _cmd_skin(self, arg: str = "") -> None:
        name = arg.strip().lower()
        if not name:
            print(f"{ANSI_CYAN}Available skins:{ANSI_RESET} {', '.join(SKIN_REGISTRY.keys())} (Active: {self.skin_name})")
            return
        if name not in SKIN_REGISTRY:
            print(f"{ANSI_RED}Unknown skin '{name}'. Choose from: {', '.join(SKIN_REGISTRY.keys())}{ANSI_RESET}")
            return
        self.skin_name = name
        print(f"{ANSI_GREEN}Skin updated to: {name} (session-only; {self.skin.description}){ANSI_RESET}")

    def _cmd_project(self, arg: str = "") -> None:
        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        target = arg.strip()

        if not target:
            rec = registry.detect_enclosing_project(self.workspace_root)
            proj_name = rec.name if rec else self.workspace_root.name
            stack = rec.stack if rec else "generic"
            data_dir = self.workspace_root / ".hex" / "data"
            lessons_file = self.workspace_root / ".hex" / "reflections" / "LESSONS.md"
            lessons_count = 0
            if lessons_file.is_file():
                try:
                    lines = [
                        line
                        for line in lessons_file.read_text(encoding="utf-8").splitlines()
                        if line.strip().startswith("- ") or line.strip().startswith("* ")
                    ]
                    lessons_count = len(lines)
                except Exception as exc:
                    logger.debug("Reading LESSONS.md count failed: %s", exc)

            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Active Project Workspace:{ANSI_RESET}")
            print(f"  Name:          {proj_name}")
            print(f"  Path:          {self.workspace_root}")
            print(f"  Stack:         {stack}")
            print(f"  Lessons:       {lessons_count} recorded in .hex/reflections/LESSONS.md")
            print(f"  Data Dir:      {data_dir if data_dir.is_dir() else getattr(self.orchestrator, 'data_dir', 'default')}")
            print(f"  Config:        {self.workspace_root / '.hex' / 'config.yaml'}")
            print()
            return

        if target in ("list", "ls"):
            projects = registry.list_projects()
            print(f"\n{ANSI_BOLD}{ANSI_CYAN}Registered Project Workspaces ({len(projects)}):{ANSI_RESET}")
            if not projects:
                print("  No projects registered yet. Use '/project switch <path>' or 'hex project add <path>'.")
            else:
                print(f"  {'PROJECT':<20} {'STACK':<10} {'TASKS':<8} {'LAST ACTIVE':<24} {'PATH'}")
                print("  " + "-" * 78)
                for p in projects:
                    active_marker = " *" if str(Path(p.path).resolve()) == str(self.workspace_root.resolve()) else "  "
                    count = p.task_count
                    if hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "count_project_tasks"):
                        try:
                            count = self.orchestrator.ledger.count_project_tasks(p.id)
                        except Exception as exc:
                            logger.debug("Project task count lookup failed: %s", exc)
                    print(f"{active_marker}{p.name:<20} {p.stack:<10} {count:<8} {p.last_active:<24} {p.path}")
            print()
            return

        switch_target = target[7:].strip() if target.startswith("switch ") else target
        rec = registry.get_project(switch_target)
        matches = registry.find_name_matches(switch_target)
        if not rec and len(matches) > 1:
            print(f"{ANSI_YELLOW}Project name '{switch_target}' is ambiguous. Use one of these paths or IDs:{ANSI_RESET}")
            for match in matches:
                print(f"  • {match.id}  {match.path}")
            return
        if not rec and (Path(switch_target).exists() or Path(switch_target).is_dir()):
            rec = registry.register_project(Path(switch_target).resolve())

        if not rec:
            print(f"{ANSI_RED}Project '{switch_target}' not found in registry. Type '/project list' to view registered projects.{ANSI_RESET}")
            return

        new_ws = Path(rec.path).resolve()
        if hasattr(self.orchestrator, "switch_project"):
            sw = self.orchestrator.switch_project(new_ws, rec.id)
            self.workspace_root = Path(sw["workspace_root"])
            self.project_id = sw["project_id"]
            self.model_profile = sw.get("cloud_model_id") or self.model_profile
            print(f"\n{ANSI_GREEN}✓ Switched active project to '{rec.name}' ({rec.stack}){ANSI_RESET}")
            print(f"  Workspace: {new_ws}")
            print(f"  Config:    {sw.get('config_path') or rec.config_path}")
            print(f"  Model:     {sw.get('cloud_model_id')} ({sw.get('cloud_provider')})\n")
        else:
            self.workspace_root = new_ws
            self.project_id = rec.id
            registry.touch_active(new_ws)
            if hasattr(self.orchestrator, "graphify"):
                self.orchestrator.graphify.workspace_root = new_ws
                try:
                    self.orchestrator.graphify.build_or_refresh(new_ws)
                except Exception as exc:
                    logger.debug("Graphify refresh after project switch failed: %s", exc)
            proj_data = new_ws / ".hex" / "data"
            if proj_data.is_dir() and hasattr(self.orchestrator, "data_dir"):
                self.orchestrator.data_dir = proj_data
            print(f"\n{ANSI_GREEN}✓ Switched active project to '{rec.name}' ({rec.stack}){ANSI_RESET}")
            print(f"  Workspace: {new_ws}")
            print(f"  Config:    {rec.config_path}\n")

    def _cmd_clear(self) -> None:
        if os.name == "nt":
            os.system("cls")
        else:
            sys.stdout.write("\033[H\033[2J")
            sys.stdout.flush()

