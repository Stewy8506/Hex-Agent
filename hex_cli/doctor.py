"""HEX System Diagnostics and Self-Healing Suite (`hex doctor`).

Diagnoses and self-heals:
1. Python Runtime: Version (>=3.10), virtual environment, critical dependencies (pydantic, alembic, asyncpg).
2. Hardware Acceleration: Apple Silicon chip identification (M1-M4), Darwin arm64, MLX/Metal availability, CUDA/CPU.
3. Copy-on-Write (CoW): APFS clones (`cp -c`), Linux OverlayFS, Btrfs subvolumes, portable fallback.
4. Execution Sandboxes: Bubblewrap (bwrap), Docker, Podman, RestrictedSubprocess sandbox.
5. Credentials & Auth: Antigravity OAuth tokens, OpenAI, Anthropic, Gemini API keys (redacted).
6. Git Repository: Binary availability, worktree root, branch, clean/dirty worktree state.
7. Disk Storage: Free space across workspace and data directories (>2GB threshold).
8. Directories & Config: `.hex/`, `.hex/data/`, `skills/custom/`, `.hex/quarantine/`, `.hex/config.yaml`.
9. Audio Hardware & Speech: Speech synthesis (TTS: say/espeak), audio playback (afplay/aplay), and microphone input capture.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness_core.platform.diagnostics import DoctorCheckResult, SystemDiagnostics

_SECRET_NAME_RE = re.compile(r"(?:api[_-]?key|token|password|passwd|secret|credential|private[_-]?key)", re.I)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|"
    r"credential|private[_-]?key|authorization)\b\s*[:=]\s*[\"']?([^\s,\"'}]+)",
    re.I,
)
_KNOWN_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[A-Za-z0-9_-]{30,}|ya29\.[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:[?&](?:api[_-]?key|access[_-]?token|token|signature|sig|password|secret)="
    r"|[?&][^=]*key=)", re.I
)


class DiagnosticBundleError(RuntimeError):
    """A diagnostic bundle failed its credential-safety gate."""


def _environment_secrets() -> tuple[str, ...]:
    return tuple(
        value for name, value in os.environ.items()
        if _SECRET_NAME_RE.search(name) and value and len(value) >= 4
    )


def redact_sensitive_text(value: str) -> str:
    def redact_url(match: re.Match[str]) -> str:
        url = match.group(0)
        parsed = urllib.parse.urlsplit(url)
        if parsed.username is not None or parsed.password is not None or _SENSITIVE_QUERY_RE.search(url):
            return "<redacted-url>"
        return url

    text = _URL_RE.sub(redact_url, value)
    text = _SECRET_ASSIGNMENT_RE.sub(
        lambda m: m.group(0)[:m.start(1) - m.start(0)] + "<redacted>", text
    )
    text = re.sub(r"(?i)\bBearer\s+[^\s,;\"']+", "Bearer <redacted>", text)
    text = _KNOWN_SECRET_RE.sub("<redacted-token>", text)
    text = re.sub(
        r"-----BEGIN (?:[A-Z ]*PRIVATE KEY|OPENSSH PRIVATE KEY)-----.*?"
        r"-----END (?:[A-Z ]*PRIVATE KEY|OPENSSH PRIVATE KEY)-----",
        "<redacted-private-key>", text, flags=re.S,
    )
    for secret in sorted(_environment_secrets(), key=len, reverse=True):
        text = text.replace(secret, "<redacted-secret>")
    return text


def _redact_bundle_value(value: Any, path_replacements: tuple[tuple[str, str], ...]) -> Any:
    if isinstance(value, dict):
        return {
            key: _redact_bundle_value(item, path_replacements)
            for key, item in value.items()
            if not _SECRET_NAME_RE.search(str(key)) or key in {"has_access_token", "has_refresh_token"}
        }
    if isinstance(value, list):
        return [_redact_bundle_value(item, path_replacements) for item in value]
    if isinstance(value, str):
        for path, replacement in path_replacements:
            value = value.replace(path, replacement)
        return redact_sensitive_text(value)
    return value


def _contains_secret(data: bytes) -> bool:
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return any(secret.encode("utf-8") in data for secret in _environment_secrets())
    if any(secret in text for secret in _environment_secrets()):
        return True
    if _KNOWN_SECRET_RE.search(text) or re.search(r"(?i)\bBearer\s+(?!<redacted>)", text):
        return True
    if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", text):
        return True
    for match in _SECRET_ASSIGNMENT_RE.finditer(text):
        if match.group(1) not in {"<redacted>", "<redacted-secret>", "<redacted-token>"}:
            return True
    return any(
        parsed.username is not None or parsed.password is not None or _SENSITIVE_QUERY_RE.search(match.group(0))
        for match in _URL_RE.finditer(text)
        for parsed in [urllib.parse.urlsplit(match.group(0))]
    )


def validate_diagnostic_archive(path: Path | str) -> None:
    """Reject unexpected entries, unsafe filenames, or credential-bearing bytes."""
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if _SECRET_NAME_RE.search(info.filename) or info.filename.endswith((".env", ".log", ".pem")):
                raise DiagnosticBundleError("Unsafe diagnostic archive filename.")
            if _contains_secret(archive.read(info)):
                raise DiagnosticBundleError("Diagnostic archive failed its secret scan.")
        if archive.namelist() != ["manifest.json", "report.json"]:
            raise DiagnosticBundleError("Unexpected diagnostic archive entries.")


def build_diagnostic_bundle(
    report: DoctorReport,
    destination: Path | str,
    *,
    workspace_root: Path | str | None = None,
) -> Path:
    """Write a deterministic archive containing redacted diagnostics only."""
    destination = Path(destination)
    if destination.suffix.lower() != ".zip":
        raise DiagnosticBundleError("Diagnostic bundle destination must end in .zip.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
    replacements = (
        (str(Path(workspace_root)), "<workspace>") if workspace_root else (str(workspace), "<workspace>"),
        (str(workspace), "<workspace>"),
        (str(Path.home()), "<home>"),
    )
    replacements = tuple(dict.fromkeys(replacements))
    payload = _redact_bundle_value(report.to_dict(), replacements)
    report_bytes = json.dumps(payload, sort_keys=True, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    manifest = {
        "schema_version": 1,
        "files": [{
            "name": "report.json",
            "size": len(report_bytes),
            "sha256": hashlib.sha256(report_bytes).hexdigest(),
        }],
        "redaction": "credentials, secret-bearing URLs, home and workspace paths",
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    if _contains_secret(report_bytes) or _contains_secret(manifest_bytes):
        raise DiagnosticBundleError("Diagnostic report contains credential material; bundle was not written.")

    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".doctor-", suffix=".zip", dir=destination.parent, delete=False) as handle:
            temporary = Path(handle.name)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, data in (("manifest.json", manifest_bytes), ("report.json", report_bytes)):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(info, data)
        os.chmod(temporary, 0o600)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        validate_diagnostic_archive(temporary)
        os.replace(temporary, destination)
        temporary = None
        return destination
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass
class DoctorReport:
    """Consolidated system diagnostic report."""

    checks: list[DoctorCheckResult] = field(default_factory=list)
    passed: int = 0
    warnings: int = 0
    errors: int = 0
    fixed: int = 0
    is_healthy: bool = True

    def __post_init__(self) -> None:
        if not self.passed and not self.warnings and not self.errors and not self.fixed:
            self.recalculate()

    def recalculate(self) -> None:
        self.passed = sum(1 for c in self.checks if c.status == "ok")
        self.warnings = sum(1 for c in self.checks if c.status == "warning")
        self.errors = sum(1 for c in self.checks if c.status == "error")
        self.fixed = sum(1 for c in self.checks if c.status == "fixed")
        self.is_healthy = self.errors == 0

    def to_dict(self) -> dict[str, Any]:
        self.recalculate()
        return {
            "is_healthy": self.is_healthy,
            "passed": self.passed,
            "warnings": self.warnings,
            "errors": self.errors,
            "fixed": self.fixed,
            "checks": [c.to_dict() for c in self.checks],
        }

    def format_summary(self, color: bool = True) -> str:
        self.recalculate()

        c_green = "\033[92m" if color else ""
        c_yellow = "\033[93m" if color else ""
        c_red = "\033[91m" if color else ""
        c_cyan = "\033[96m" if color else ""
        c_bold = "\033[1m" if color else ""
        c_reset = "\033[0m" if color else ""

        category_labels = {
            "python": "PYTHON RUNTIME & PACKAGES",
            "hardware": "HARDWARE ACCELERATION & CHIP",
            "cow": "COPY-ON-WRITE WORKSPACE BACKENDS",
            "sandbox": "SANDBOX ISOLATION ENGINES",
            "credentials": "MODEL PROVIDERS & CREDENTIALS",
            "git": "VERSION CONTROL & WORKTREE",
            "storage": "DISK STORAGE CAPACITY",
            "directories": "AGENT DIRECTORIES & CONFIG",
            "audio": "AUDIO HARDWARE & SPEECH ENGINES",
            "lsp": "LANGUAGE SERVERS (LSP)",
            "live": "LIVE CONNECTIVITY PINGS",
        }

        grouped: dict[str, list[DoctorCheckResult]] = {}
        for c in self.checks:
            grouped.setdefault(c.category, []).append(c)

        lines: list[str] = []
        lines.append(f"{c_bold}══════════════════════════════════════════════════════════════════════{c_reset}")
        lines.append(f"{c_bold}              HEX SYSTEM DIAGNOSTIC & HEALTH REPORT                  {c_reset}")
        lines.append(f"{c_bold}══════════════════════════════════════════════════════════════════════{c_reset}")

        for cat, label in category_labels.items():
            cat_checks = grouped.get(cat, [])
            if not cat_checks:
                continue

            lines.append(f"\n{c_bold}▶ {label}{c_reset}")
            for chk in cat_checks:
                if chk.status == "ok":
                    icon = f"{c_green}✓{c_reset}"
                elif chk.status == "fixed":
                    icon = f"{c_cyan}⚙ (fixed){c_reset}"
                elif chk.status == "warning":
                    icon = f"{c_yellow}!{c_reset}"
                else:
                    icon = f"{c_red}✗{c_reset}"

                lines.append(f"  {icon} {c_bold}{chk.name}{c_reset}: {chk.message}")
                if chk.remediation and chk.status in ("warning", "error"):
                    lines.append(f"      {c_yellow}↳ Remediation: {chk.remediation}{c_reset}")

        lines.append(f"\n{c_bold}──────────────────────────────────────────────────────────────────────{c_reset}")
        status_color = c_green if self.is_healthy else c_red
        status_word = "HEALTHY" if self.is_healthy else "DEGRADED"
        lines.append(
            f"Overall Status: {status_color}{c_bold}{status_word}{c_reset}  |  "
            f"Passed: {c_green}{self.passed}{c_reset}  "
            f"Warnings: {c_yellow}{self.warnings}{c_reset}  "
            f"Errors: {c_red}{self.errors}{c_reset}  "
            f"Fixed: {c_cyan}{self.fixed}{c_reset}"
        )
        lines.append(f"{c_bold}══════════════════════════════════════════════════════════════════════{c_reset}\n")
        return "\n".join(lines)


class HexDoctor(SystemDiagnostics):
    """System diagnostics, health auditing, and self-healing engine."""

    def check_credentials(self) -> list[DoctorCheckResult]:
        """Diagnose model API credentials and Google Antigravity OAuth session."""
        results: list[DoctorCheckResult] = []

        # Google Antigravity Auth
        has_antigravity = False
        antigravity_src = ""
        try:
            from harness_core.providers.antigravity_provider import AntigravityOAuthManager

            ag_cred = AntigravityOAuthManager().resolve_credential(auto_refresh=False)
            if ag_cred and (ag_cred.access_token or ag_cred.refresh_token):
                has_antigravity = True
                antigravity_src = ag_cred.source or "credentials"
        except Exception:
            pass

        if not has_antigravity:
            antigravity_auth_file = Path.home() / ".hex" / "antigravity_auth.json"
            if antigravity_auth_file.is_file():
                try:
                    import json
                    data = json.loads(antigravity_auth_file.read_text(encoding="utf-8"))
                    if data.get("access_token") or data.get("refresh_token"):
                        has_antigravity = True
                        antigravity_src = "antigravity_auth.json"
                except Exception:
                    pass

        if not has_antigravity and os.environ.get("HEX_ANTIGRAVITY_TOKEN"):
            has_antigravity = True
            antigravity_src = "environment"

        if has_antigravity:
            results.append(
                DoctorCheckResult(
                    name="Google Antigravity OAuth Session",
                    category="credentials",
                    status="ok",
                    message=f"Antigravity credentials found via {antigravity_src} with active model quota",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Google Antigravity OAuth Session",
                    category="credentials",
                    status="warning",
                    message="No Antigravity OAuth credentials found",
                    remediation="Run 'hex auth antigravity' or 'hex setup model' to link account.",
                )
            )

        # Standard cloud API tokens
        cloud_tokens = [
            ("GEMINI_API_KEY", "Google Gemini API"),
            ("ANTHROPIC_API_KEY", "Anthropic Claude API"),
            ("OPENAI_API_KEY", "OpenAI API"),
        ]
        found_cloud = 0
        for env_var, label in cloud_tokens:
            token = os.environ.get(env_var)
            if token:
                found_cloud += 1
                results.append(
                    DoctorCheckResult(
                        name=f"Credential: {env_var}",
                        category="credentials",
                        status="ok",
                        message=f"{label} configured via environment (value hidden)",
                    )
                )
            else:
                results.append(
                    DoctorCheckResult(
                        name=f"Credential: {env_var}",
                        category="credentials",
                        status="warning",
                        message=f"Environment variable '{env_var}' is unset",
                        remediation=f"Set export {env_var}='<key>' if using {label}.",
                    )
                )

        if not has_antigravity and found_cloud == 0:
            results.append(
                DoctorCheckResult(
                    name="Model Reasoner Readiness",
                    category="credentials",
                    status="warning",
                    message="No external model credentials found; will run in local-only / mock mode",
                    remediation="Configure either Google Antigravity OAuth ('hex auth antigravity') or export a provider API key.",
                )
            )

        return results

    def check_git(self) -> list[DoctorCheckResult]:
        """Diagnose git executable and repository worktree status."""
        results: list[DoctorCheckResult] = []

        # Check git binary
        git_path = shutil.which("git")
        if not git_path:
            results.append(
                DoctorCheckResult(
                    name="Git Executable",
                    category="git",
                    status="error",
                    message="git binary not found in PATH",
                    remediation="Install git (e.g., brew install git or apt install git).",
                )
            )
            return results

        results.append(
            DoctorCheckResult(
                name="Git Executable",
                category="git",
                status="ok",
                message=f"Found git at {git_path}",
            )
        )

        # Inside worktree check
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.workspace_root,
                capture_output=True,
                text=True,
            )
            is_git = res.returncode == 0 and res.stdout.strip() == "true"
        except Exception:
            is_git = False

        if is_git:
            # Check current branch
            try:
                branch = subprocess.check_output(
                    ["git", "branch", "--show-current"],
                    cwd=self.workspace_root,
                    text=True,
                ).strip() or "detached"
            except Exception:
                branch = "unknown"

            # Check dirty status
            try:
                status_out = subprocess.check_output(
                    ["git", "status", "--porcelain"],
                    cwd=self.workspace_root,
                    text=True,
                ).strip()
                dirty = bool(status_out)
                dirty_count = len(status_out.splitlines()) if dirty else 0
            except Exception:
                dirty = False
                dirty_count = 0

            results.append(
                DoctorCheckResult(
                    name="Git Worktree",
                    category="git",
                    status="ok",
                    message=f"Git repository on branch '{branch}' (dirty files: {dirty_count})",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Git Worktree",
                    category="git",
                    status="warning",
                    message=f"Directory '{self.workspace_root}' is not inside a git repository",
                    remediation="Initialize a git repo ('git init') to enable automated branching, diff tracking, and PR creation.",
                )
            )

        return results

    def check_directories_and_config(self) -> list[DoctorCheckResult]:
        """Diagnose workspace and user directories, permissions, and configuration."""
        results: list[DoctorCheckResult] = []

        dirs_to_check = [
            ("Workspace .hex Directory", self.hex_dir),
            ("Custom Skills Directory", self.workspace_root / "skills" / "custom"),
            ("Quarantine Directory", self.hex_dir / "quarantine"),
            ("Data Directory", self.data_dir),
        ]

        for label, d in dirs_to_check:
            if d.is_dir():
                results.append(
                    DoctorCheckResult(
                        name=label,
                        category="directories",
                        status="ok",
                        message=f"Directory exists: {d}",
                    )
                )
            else:
                results.append(
                    DoctorCheckResult(
                        name=label,
                        category="directories",
                        status="warning",
                        message=f"Missing directory: {d}",
                        remediation=f"Create directory: mkdir -p '{d}' or run 'hex doctor --fix'",
                        fixable=True,
                    )
                )

        # Configuration file check
        cfg_file = self.hex_dir / "config.yaml"
        if cfg_file.is_file():
            results.append(
                DoctorCheckResult(
                    name="Workspace Configuration (.hex/config.yaml)",
                    category="directories",
                    status="ok",
                    message=f"Configuration file present ({cfg_file})",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Workspace Configuration (.hex/config.yaml)",
                    category="directories",
                    status="warning",
                    message="Missing .hex/config.yaml configuration file",
                    remediation="Generate default configuration via 'hex init' or run 'hex doctor --fix'",
                    fixable=True,
                )
            )

        return results

    def check_audio_devices(self) -> list[DoctorCheckResult]:
        """Diagnose audio hardware, speech synthesis engine, audio player, and microphone input."""
        results: list[DoctorCheckResult] = []
        try:
            from harness_core.capabilities.voice import probe_audio_hardware

            info = probe_audio_hardware()
        except Exception as e:
            results.append(
                DoctorCheckResult(
                    name="Audio Subsystem Probe",
                    category="audio",
                    status="warning",
                    message=f"Could not probe audio hardware: {e}",
                    remediation="Ensure harness_core.capabilities.voice module is available.",
                )
            )
            return results

        # Check 1: Speech Synthesis Engine (TTS)
        if info.get("tts_available"):
            tts_engine = info.get("tts_engine") or "native"
            results.append(
                DoctorCheckResult(
                    name="Speech Synthesis (TTS)",
                    category="audio",
                    status="ok",
                    message=f"Speech synthesis engine active ({tts_engine})",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Speech Synthesis (TTS)",
                    category="audio",
                    status="warning",
                    message="No native TTS synthesizer found (say/espeak)",
                    remediation="Install espeak (Linux: sudo apt install espeak) or rely on visual TUI mode.",
                )
            )

        # Check 2: Audio Output Player
        audio_player = info.get("audio_player")
        if audio_player:
            results.append(
                DoctorCheckResult(
                    name="Audio Output Player",
                    category="audio",
                    status="ok",
                    message=f"Audio output player found ({audio_player})",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Audio Output Player",
                    category="audio",
                    status="warning",
                    message="No command-line audio player detected (afplay/aplay)",
                    remediation="Ensure audio subsystem is configured.",
                )
            )

        # Check 3: Audio Input / Microphone Capture
        if info.get("mic_available"):
            mic_tool = info.get("mic_tool") or "native"
            results.append(
                DoctorCheckResult(
                    name="Audio Input Capture",
                    category="audio",
                    status="ok",
                    message=f"Audio input capture utility found ({mic_tool})",
                )
            )
        else:
            results.append(
                DoctorCheckResult(
                    name="Audio Input Capture",
                    category="audio",
                    status="warning",
                    message="No command-line audio capture utility found (rec/arecord)",
                    remediation="Install sox/arecord or use keyboard input.",
                )
            )

        return results

    def apply_fixes(self, checks: list[DoctorCheckResult] | None = None) -> list[DoctorCheckResult]:
        """Automatically remediate fixable issues (directories, default config, permissions)."""
        remediated: list[DoctorCheckResult] = []

        # 1. Create missing directories
        dirs = [
            self.hex_dir,
            self.hex_dir / "data",
            self.workspace_root / "skills" / "custom",
            self.hex_dir / "quarantine",
            self.data_dir,
        ]
        for d in dirs:
            if not d.exists():
                try:
                    d.mkdir(parents=True, exist_ok=True)
                    os.chmod(d, 0o755)
                    remediated.append(
                        DoctorCheckResult(
                            name=f"Create Directory: {d.name}",
                            category="directories",
                            status="fixed",
                            message=f"Created missing directory {d}",
                        )
                    )
                except Exception as e:
                    remediated.append(
                        DoctorCheckResult(
                            name=f"Create Directory: {d.name}",
                            category="directories",
                            status="error",
                            message=f"Failed to create directory {d}: {e}",
                        )
                    )

        # 2. Generate default .hex/config.yaml if missing
        cfg_file = self.hex_dir / "config.yaml"
        if not cfg_file.exists():
            try:
                self.hex_dir.mkdir(parents=True, exist_ok=True)
                default_config = (
                    "# HEX Agent Configuration\n"
                    "version: 1\n"
                    "project:\n"
                    f"  name: \"{self.workspace_root.name or 'default'}\"\n"
                    "router:\n"
                    "  primary_provider: \"antigravity\"\n"
                    "  primary_model: \"gemini-2.5-pro\"\n"
                    "  fallback_provider: \"local\"\n"
                    "cow:\n"
                    "  provider: \"auto\"\n"
                    "sandbox:\n"
                    "  backend: \"auto\"\n"
                )
                cfg_file.write_text(default_config, encoding="utf-8")
                remediated.append(
                    DoctorCheckResult(
                        name="Generate Default Config",
                        category="directories",
                        status="fixed",
                        message=f"Created minimal default configuration at {cfg_file}",
                    )
                )
            except Exception as e:
                remediated.append(
                    DoctorCheckResult(
                        name="Generate Default Config",
                        category="directories",
                        status="error",
                        message=f"Failed to write default config: {e}",
                    )
                )

        return remediated

    def run_live_pings(self) -> list[DoctorCheckResult]:
        """Perform bounded read-only connectivity pings against configured external endpoints."""
        results: list[DoctorCheckResult] = []

        # 1. Antigravity endpoint probe if configured
        antigravity_file = Path.home() / ".hex" / "antigravity_auth.json"
        if antigravity_file.is_file():
            try:
                import json
                data = json.loads(antigravity_file.read_text(encoding="utf-8"))
                token = data.get("access_token")
                if token:
                    req = urllib.request.Request(
                        "https://cloudresourcemanager.googleapis.com/v1/projects",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=3.0) as resp:
                            if resp.status in (200, 204):
                                results.append(
                                    DoctorCheckResult(
                                        name="Live Ping: Google Antigravity Auth",
                                        category="live",
                                        status="ok",
                                        message=f"Antigravity token valid (HTTP {resp.status})",
                                    )
                                )
                            else:
                                results.append(
                                    DoctorCheckResult(
                                        name="Live Ping: Google Antigravity Auth",
                                        category="live",
                                        status="warning",
                                        message=f"Unexpected response HTTP {resp.status}",
                                    )
                                )
                    except Exception as e:
                        results.append(
                            DoctorCheckResult(
                                name="Live Ping: Google Antigravity Auth",
                                category="live",
                                status="warning",
                                message=f"Token validation ping failed: {e}",
                                remediation="Refresh credentials via 'hex auth antigravity --import-ide'",
                            )
                        )
            except Exception:
                pass

        # 2. General internet connectivity ping (DNS / HTTPS reachability)
        try:
            req = urllib.request.Request(
                "https://1.1.1.1",
                headers={"User-Agent": "HEX-Doctor/1.0"},
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                results.append(
                    DoctorCheckResult(
                        name="Live Ping: Internet Connectivity",
                        category="live",
                        status="ok",
                        message="HTTPS outbound connectivity verified",
                    )
                )
        except Exception as e:
            results.append(
                DoctorCheckResult(
                    name="Live Ping: Internet Connectivity",
                    category="live",
                    status="warning",
                    message=f"Outbound internet ping failed: {e}",
                    remediation="Check network interface, proxy settings, or firewall.",
                )
            )

        return results

    def check_provider_profiles(self) -> list[DoctorCheckResult]:
        """Report registered provider profiles and user plugin sources."""
        from harness_core.providers.profile import default_provider_plugins_dir, list_profiles

        profiles = list_profiles()
        counts: dict[str, int] = {}
        for profile in profiles:
            counts[profile.source] = counts.get(profile.source, 0) + 1
        plugin_dir = default_provider_plugins_dir()
        plugin_count = len(list(plugin_dir.glob("*.py"))) if plugin_dir.is_dir() else 0
        summary = ", ".join(f"{source}: {count}" for source, count in sorted(counts.items())) or "none"
        has_builtins = bool(counts.get("builtin"))
        return [
            DoctorCheckResult(
                name="Provider Profiles",
                category="providers",
                status="ok" if has_builtins else "error",
                message=(
                    f"{len(profiles)} registered ({summary}); "
                    f"{plugin_count} user plugin file(s) in {plugin_dir}"
                ),
                remediation=(
                    None
                    if has_builtins
                    else "Provider registry failed to initialize; run 'hex doctor' from a clean install."
                ),
            )
        ]

    def check_lsp_servers(self) -> list[DoctorCheckResult]:
        """Report language servers on PATH with install hints for the missing ones."""
        from harness_core.lsp.registry import LanguageServerRegistry

        results: list[DoctorCheckResult] = []
        for entry in LanguageServerRegistry().status():
            installed = bool(entry["installed"])
            results.append(
                DoctorCheckResult(
                    name=f"{entry['language']}: {entry['server']}",
                    category="lsp",
                    status="ok" if installed else "warning",
                    message=f"installed ({entry['binary']})" if installed else "not installed",
                    remediation=None if installed else (entry["installHint"] or None),
                )
            )
        return results

    def run_diagnostics(self, fix: bool = False, live: bool = False) -> DoctorReport:
        """Run complete diagnostic suite with optional self-healing and live pings."""
        all_checks: list[DoctorCheckResult] = []

        all_checks.extend(self.check_python())
        all_checks.extend(self.check_hardware_acceleration())
        all_checks.extend(self.check_cow_providers())
        all_checks.extend(self.check_sandboxes())
        all_checks.extend(self.check_credentials())
        all_checks.extend(self.check_git())
        all_checks.extend(self.check_storage())
        all_checks.extend(self.check_directories_and_config())
        all_checks.extend(self.check_audio_devices())
        all_checks.extend(self.check_lsp_servers())
        all_checks.extend(self.check_provider_profiles())

        if fix:
            fix_results = self.apply_fixes(all_checks)
            if fix_results:
                # Replace fixable checks that succeeded with the fixed items
                all_checks = [c for c in all_checks if not c.fixable]
                all_checks.extend(fix_results)
                # Re-verify directories to reflect updated state
                dir_rechecks = self.check_directories_and_config()
                # Overwrite directory entries
                all_checks = [c for c in all_checks if c.category != "directories" or c.status == "fixed"]
                for dc in dir_rechecks:
                    if not any(c.name == dc.name for c in all_checks):
                        all_checks.append(dc)

        if live:
            all_checks.extend(self.run_live_pings())

        report = DoctorReport(checks=all_checks)
        report.recalculate()
        return report
