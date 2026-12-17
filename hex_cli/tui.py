"""Interactive Terminal UI (TUI) Engine for HEX Agent."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from harness_core.capabilities.voice import (
    VoiceConfig,
    VoiceEngine,
    clean_text_for_speech,
)
from harness_core.client.command_catalog import completion_names, render_help
from harness_core.client.terminal.ansi import (
    ANSI_BLUE,
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_ESCAPE_RE,
    ANSI_GREEN,
    ANSI_ITALIC,
    ANSI_MAGENTA,
    ANSI_RED,
    ANSI_RESET,
    ANSI_WHITE,
    ANSI_YELLOW,
    _pad_visible,
    _truncate_visible,
    bg_rgb,
    colorize_rgb,
    fg_rgb,
    strip_ansi,
)
from harness_core.client.terminal.console_commands import HexConsoleCommandsMixin
from harness_core.client.terminal.renderers import (
    BRAILLE_SHIMMER,
    BUILTIN_SKILL_GROUPS,
    DEFAULT_PROMPT_SUGGESTIONS,
    EMBLEM_ART,
    HAS_RICH,
    HEX_BANNER_COMPACT,
    HEX_BANNER_FULL,
    HEX_TIPS,
    SKIN_REGISTRY,
    TOOL_CATEGORY_MAP,
    ActivitySpinner,
    StreamingTokenRenderer,
    TUISkin,
    _resolve_provider_label,
    format_terminal_markdown,
    render_docked_input_frame,
    render_hex_splash,
    render_session_banner,
    render_status_bar,
)
from harness_core.client.terminal.review import (
    RISK_BADGES,
    render_blast_radius_tree,
    render_side_by_side_diff,
    render_unified_diff,
)

from harness_core.gateway import ApprovalRequiredInterrupt, redact_secrets

if HAS_RICH:
    import rich
    from harness_core.client.terminal.renderers import (
        RichConsole,
        RichMarkdown,
        RichPanel,
        RichSyntax,
        RichTable,
        RichTree,
    )

logger = logging.getLogger(__name__)


class HexConsole(HexConsoleCommandsMixin):
    """Interactive pair-programming terminal REPL for HEX Agent."""

    SLASH_COMMANDS: list[str] = completion_names("console")

    def __init__(
        self,
        orchestrator: Any,
        project_id: str = "default",
        workspace_root: Path | str | None = None,
        stream: bool = True,
        model_profile: str | None = None,
        skin_name: str = "sapphire",
        quiet: bool = False,
        voice_enabled: bool = False,
        voice_name: str | None = None,
        speech_rate: int = 190,
        react_mode: bool = False,
    ):
        self.orchestrator = orchestrator
        self.project_id = project_id
        if workspace_root:
            self.workspace_root = Path(workspace_root).resolve()
        elif hasattr(orchestrator, "default_workspace") and orchestrator.default_workspace:
            self.workspace_root = Path(orchestrator.default_workspace).resolve()
        else:
            self.workspace_root = Path.cwd().resolve()
        self.stream = stream
        self.model_profile = model_profile
        self.skin_name = skin_name.lower() if skin_name.lower() in SKIN_REGISTRY else "sapphire"
        self.quiet = quiet
        self.react_mode: bool = bool(react_mode)
        self.active_task_id: str | None = None
        self.history: list[str] = []
        self.messages: list[dict[str, Any]] = []
        self.last_compaction_result: Any | None = None
        self._suggestion_idx: int = 0
        self.mode: str = "agent"  # "plan" | "agent" | "code"
        self.session_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.session_start = time.time()

        # Session token & budget telemetry
        self.session_tokens_in: int = 0
        self.session_tokens_out: int = 0
        self.session_tokens_saved: int = 0
        self.session_compression_ratio: float = 0.0
        self.session_cost_usd: float = 0.0

        # Hands-free real-time voice & speech pair-programming engine
        self.voice_engine = VoiceEngine(
            VoiceConfig(
                tts_enabled=voice_enabled,
                stt_enabled=voice_enabled,
                voice_name=voice_name,
                speech_rate=speech_rate,
            )
        )

        # Asynchronous background session title synthesizer (Phase 37)
        try:
            from harness_core.cognition.title_synthesizer import SessionTitleSynthesizer
            ledger = getattr(self.orchestrator, "ledger", None)
            router = getattr(self.orchestrator, "router", None)
            self.title_synthesizer = SessionTitleSynthesizer(ledger=ledger, router=router)
        except Exception:
            self.title_synthesizer = None

        # Temporal approval leasing manager (Phase 37)
        try:
            from harness_core.core.approval_lease import ApprovalLeaseManager
            ledger = getattr(self.orchestrator, "ledger", None)
            self.approval_lease_manager = getattr(self.orchestrator, "approval_lease_manager", None) or ApprovalLeaseManager(ledger=ledger)
        except Exception:
            self.approval_lease_manager = None

    @property
    def skin(self) -> TUISkin:
        return SKIN_REGISTRY.get(self.skin_name, SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"]))

    def _setup_readline(self) -> None:
        try:
            import readline

            slash_cmds = list(self.SLASH_COMMANDS)
            voice_cmds = ["/voice on", "/voice off", "/voice mute", "/voice status"]
            skin_cmds = [f"/skin {s}" for s in SKIN_REGISTRY]
            comp_cmds = ["/compressor local", "/compressor cloud"]
            candidates = sorted(set(slash_cmds + voice_cmds + skin_cmds + comp_cmds))

            def completer(text: str, state: int) -> str | None:
                buf = readline.get_line_buffer().lstrip()
                if buf.startswith("/"):
                    matches = [c + " " for c in candidates if c.startswith(buf)]
                    if state < len(matches):
                        return matches[state].split()[-1] if " " in buf else matches[state]
                return None

            readline.set_completer_delims(" \t\n")
            readline.set_completer(completer)
            if "libedit" in getattr(readline, "__doc__", ""):
                readline.parse_and_bind("bind ^I rl_complete")
            else:
                readline.parse_and_bind("tab: complete")
        except Exception as exc:
            logger.debug("Readline tab-completion setup skipped: %s", exc)

    def render_welcome_splash(self) -> str:
        """Render the HEX-grade full splash card."""
        comp_mode = getattr(getattr(self.orchestrator, "router", None), "compressor_mode", "deterministic")
        active_model = (
            self.model_profile
            or getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", None)
            or "claude-3-5-sonnet"
        )
        v_stat = (
            "MUTED"
            if self.voice_engine.is_muted()
            else ("ON" if self.voice_engine.config.tts_enabled else "OFF")
        )
        return render_hex_splash(
            self.orchestrator,
            skin_name=self.skin_name,
            model_id=active_model,
            compressor_mode=comp_mode,
            workspace_root=self.workspace_root,
            session_id=f"Session: {self.session_id}",
            voice_status=v_stat,
        )

    def get_status_bar(self) -> str:
        cow_backend = getattr(getattr(self.orchestrator, "cow", None), "backend_name", "apfs")
        comp_mode = getattr(getattr(self.orchestrator, "router", None), "compressor_mode", "local")
        active_model = (
            self.model_profile
            or getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", None)
            or "claude-3-5-sonnet"
        )
        elapsed = int(max(0.0, time.time() - self.session_start))
        v_stat = (
            "MUTED"
            if self.voice_engine.is_muted()
            else ("ON" if self.voice_engine.config.tts_enabled else "OFF")
        )
        return render_status_bar(
            model_id=active_model,
            compressor_mode=comp_mode,
            cow_backend=cow_backend,
            tokens_in=self.session_tokens_in,
            compression_ratio=self.session_compression_ratio,
            cost_usd=self.session_cost_usd,
            elapsed_seconds=elapsed,
            voice_status=v_stat,
            skin_name=self.skin_name,
        )

    def _get_next_suggestion(self) -> str:
        """Return the next ghost suggestion string in rotation."""
        sugg = DEFAULT_PROMPT_SUGGESTIONS[self._suggestion_idx % len(DEFAULT_PROMPT_SUGGESTIONS)]
        self._suggestion_idx += 1
        return sugg

    def _read_docked_input(self, prompt: str = "hex> ") -> str:
        """HEX-grade docked input frame with ghost suggestions and live status pills."""
        if (
            not hasattr(sys.stdin, "isatty")
            or not sys.stdin.isatty()
            or not hasattr(sys.stdout, "isatty")
            or not sys.stdout.isatty()
            or self.quiet
        ):
            return input(prompt)

        try:
            import select
            import shutil
            import termios
            import tty
        except ImportError:
            return input(prompt)

        ws_name = self.workspace_root.name if self.workspace_root else "Harness"
        git_branch = "main"
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                timeout=0.6,
            )
            if res.returncode == 0 and res.stdout.strip():
                git_branch = res.stdout.strip()
        except Exception as exc:
            logger.debug("Git branch probe skipped for prompt: %s", exc)

        active_model = (
            self.model_profile
            or getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", None)
            or "gemini-3.8-flash-tiered"
        )
        task_num = len(self.history) + 1
        mode = getattr(self, "mode", "agent")
        suggestion = self._get_next_suggestion()

        w = min(112, max(68, shutil.get_terminal_size(fallback=(100, 24)).columns))

        top, mid, bot = render_docked_input_frame(
            width=w,
            text="",
            cursor_pos=0,
            suggestion=suggestion,
            mode=mode,
            task_num=task_num,
            project_name=ws_name,
            git_branch=git_branch,
            model_id=active_model,
            skin=self.skin,
            enable_color=True,
        )

        sys.stdout.write(f"\n{top}\n{mid}\n{bot}")
        sys.stdout.flush()
        # Move cursor up 1 line to mid line, and position at column 4 (after '│ ❯ ')
        prompt_offset = 4
        sys.stdout.write(f"\033[A\r\033[{prompt_offset}C")
        sys.stdout.flush()

        buffer: list[str] = []
        cursor: int = 0
        hist_idx = len(self.history)
        fd = sys.stdin.fileno()

        try:
            old_settings = termios.tcgetattr(fd)
        except Exception:
            return input(prompt)

        slash_cmds = [
            "/help", "/mode", "/plan", "/agent", "/code", "/ask",
            "/status", "/tasks", "/diff", "/sbs", "/rollback", "/fork",
            "/skills", "/scan", "/model", "/reasoning", "/compressor", "/budget",
            "/quota", "/antigravity", "/blast", "/proof", "/memory",
            "/remember", "/reflect", "/search", "/doctor", "/recipe",
            "/lsp", "/backup", "/dump", "/workers", "/harness2", "/skin",
            "/voice", "/banner", "/clear", "/quit", "/exit",
        ]

        def _redraw(buf: list[str], cur: int, update_bot: bool = False) -> None:
            cur_txt = "".join(buf)
            _, n_mid, n_bot = render_docked_input_frame(
                width=w,
                text=cur_txt,
                cursor_pos=cur,
                suggestion=suggestion,
                mode=getattr(self, "mode", "agent"),
                task_num=task_num,
                project_name=ws_name,
                git_branch=git_branch,
                model_id=active_model,
                skin=self.skin,
                enable_color=True,
            )
            in_sp = w - 2 - 4
            if len(cur_txt) <= in_sp:
                scr_cur = prompt_offset + cur
            else:
                st = max(0, cur - in_sp + 4)
                scr_cur = prompt_offset + (cur - st)
            if update_bot:
                sys.stdout.write(f"\r{n_mid}\n\r{n_bot}\033[A\r\033[{scr_cur}C")
            else:
                sys.stdout.write(f"\r{n_mid}\r\033[{scr_cur}C")
            sys.stdout.flush()

        try:
            tty.setraw(fd)
            while True:
                ch = sys.stdin.read(1)
                if ch in ("\r", "\n"):
                    sys.stdout.write("\033[B\r\n")
                    sys.stdout.flush()
                    return "".join(buffer)
                elif ch == "\x03":  # Ctrl+C
                    sys.stdout.write("\033[B\r\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt()
                elif ch == "\x04":  # Ctrl+D
                    if not buffer:
                        sys.stdout.write("\033[B\r\n")
                        sys.stdout.flush()
                        raise EOFError()
                    if cursor < len(buffer):
                        buffer.pop(cursor)
                        _redraw(buffer, cursor)
                elif ch in ("\x7f", "\x08"):  # Backspace
                    if cursor > 0:
                        buffer.pop(cursor - 1)
                        cursor -= 1
                        _redraw(buffer, cursor)
                elif ch == "\x1b":  # Escape sequence
                    seq = ""
                    while select.select([sys.stdin], [], [], 0.05)[0]:
                        seq += sys.stdin.read(1)
                    if seq == "[A":  # Up arrow
                        if self.history and hist_idx > 0:
                            hist_idx -= 1
                            buffer = list(self.history[hist_idx])
                            cursor = len(buffer)
                            _redraw(buffer, cursor)
                    elif seq == "[B":  # Down arrow
                        if hist_idx < len(self.history) - 1:
                            hist_idx += 1
                            buffer = list(self.history[hist_idx])
                            cursor = len(buffer)
                            _redraw(buffer, cursor)
                        else:
                            hist_idx = len(self.history)
                            buffer = []
                            cursor = 0
                            _redraw(buffer, cursor)
                    elif seq == "[C":  # Right arrow
                        if cursor < len(buffer):
                            cursor += 1
                            _redraw(buffer, cursor)
                    elif seq == "[D":  # Left arrow
                        if cursor > 0:
                            cursor -= 1
                            _redraw(buffer, cursor)
                    elif seq in ("[H", "[1~"):  # Home
                        cursor = 0
                        _redraw(buffer, cursor)
                    elif seq in ("[F", "[4~"):  # End
                        cursor = len(buffer)
                        _redraw(buffer, cursor)
                    elif seq == "[3~":  # Delete
                        if cursor < len(buffer):
                            buffer.pop(cursor)
                            _redraw(buffer, cursor)
                elif ch == "\t":  # Tab completion or empty-line mode cycling
                    txt = "".join(buffer)
                    if not txt:
                        # Empty prompt: Tab cycles mode through plan -> agent -> code -> plan
                        mode_order = ["plan", "agent", "code"]
                        curr_mode = getattr(self, "mode", "agent")
                        if curr_mode == "ask":
                            curr_mode = "plan"
                        curr_idx = mode_order.index(curr_mode) if curr_mode in mode_order else 1
                        self.mode = mode_order[(curr_idx + 1) % len(mode_order)]
                        _redraw(buffer, cursor, update_bot=True)
                    elif txt.startswith("/"):
                        matches = [c for c in slash_cmds if c.startswith(txt)]
                        if len(matches) == 1:
                            buffer = list(matches[0] + " ")
                            cursor = len(buffer)
                            _redraw(buffer, cursor)
                elif ord(ch) >= 32:
                    b_val = ord(ch)
                    extra_bytes = 0
                    if (b_val & 0xE0) == 0xC0:
                        extra_bytes = 1
                    elif (b_val & 0xF0) == 0xE0:
                        extra_bytes = 2
                    elif (b_val & 0xF8) == 0xF0:
                        extra_bytes = 3

                    if extra_bytes > 0:
                        raw_bytes = bytearray([b_val])
                        for _ in range(extra_bytes):
                            nxt = sys.stdin.read(1)
                            raw_bytes.append(ord(nxt))
                        ch_str = raw_bytes.decode("utf-8", errors="replace")
                    else:
                        ch_str = ch

                    buffer.insert(cursor, ch_str)
                    cursor += len(ch_str)
                    _redraw(buffer, cursor)
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
            except Exception as exc:
                logger.debug("Could not restore terminal attributes: %s", exc)

    def start(self, input_fn: Callable[[str], str] | None = None) -> int:
        """Start interactive REPL prompt loop. Returns exit code 0 on termination."""
        self._setup_readline()
        if not self.quiet:
            print(self.render_welcome_splash())

        # Trigger non-blocking asynchronous retention sweep in daemon thread
        if not os.getenv("HEX_TESTING") and hasattr(self.orchestrator, "gc") and self.orchestrator.gc:
            try:
                self.orchestrator.gc.start_async_sweep()
            except Exception as exc:
                logger.debug("Background GC sweep skipped on startup: %s", exc)

        if input_fn is not None:
            read_line = input_fn
        else:
            read_line = self._read_docked_input

        try:
            while True:
                try:
                    line = read_line("hex> ")
                except (EOFError, KeyboardInterrupt):
                    print(f"\n{ANSI_DIM}Exiting HEX console.{ANSI_RESET}")
                    return 0

                line = line.strip()
                if not line:
                    continue

                self.history.append(line)

                try:
                    if line.startswith("/"):
                        should_exit = self.handle_slash_command(line)
                        if should_exit:
                            return 0
                    else:
                        self.handle_user_prompt(line)
                except KeyboardInterrupt:
                    print(f"\n{ANSI_YELLOW}⚡ Task cancelled by user (Ctrl+C).{ANSI_RESET}\n")
        finally:
            if hasattr(self, "voice_engine"):
                self.voice_engine.shutdown()

        return 0


    def handle_approval_prompt(
        self,
        apr_interrupt: ApprovalRequiredInterrupt,
        prompt_fn: Callable[[str], str] | None = None,
        shell_runner: Callable[[str | Path], Any] | None = None,
    ) -> dict[str, Any]:
        """Intercept privileged actions and prompt operator for interactive approval.

        Options:
        - [y] Approve: records APPROVED decision in ledger and resumes task execution.
        - [n] Reject: prompts for optional comment, records REJECTED decision.
        - [d] Full Diff: renders unified diff between base checkpoint and attempt workspace.
        - [s] Sandbox Shell: spawns subshell inside isolated CoW attempt directory.
        - [q] Abort: cancels task via cancel_task and rolls back uncommitted workspace.
        """
        approval = apr_interrupt.approval_record
        approval_id = approval.get("approval_id", "unknown")
        task_id = approval.get("task_id", "")
        step_id = approval.get("step_id", "")
        action_type = approval.get("action_type", "unknown")
        risk_class = approval.get("risk_class", "R3")
        blast_radius = approval.get("blast_radius_summary") or "(none)"
        action_params = approval.get("action_params") or {}
        redacted_params = redact_secrets(action_params)

        badge = RISK_BADGES.get(risk_class[:2], f"[{risk_class}]")

        print()
        print(f"{ANSI_BOLD}{ANSI_MAGENTA}🚨 Approval Required: {action_type} ({risk_class}){ANSI_RESET}")
        print("─" * 70)
        print(f"  {ANSI_BOLD}Approval ID:{ANSI_RESET}   {approval_id}")
        print(f"  {ANSI_BOLD}Task ID:{ANSI_RESET}       {task_id}")
        print(f"  {ANSI_BOLD}Step ID:{ANSI_RESET}       {step_id}")
        print(f"  {ANSI_BOLD}Risk Class:{ANSI_RESET}    {badge}")
        print(f"  {ANSI_BOLD}Blast Radius:{ANSI_RESET}  {blast_radius}")
        param_str = json.dumps(redacted_params, indent=2) if redacted_params else "{}"
        if "\n" in param_str:
            print(f"  {ANSI_BOLD}Parameters:{ANSI_RESET}")
            for pline in param_str.splitlines():
                print(f"    {ANSI_DIM}{pline}{ANSI_RESET}")
        else:
            print(f"  {ANSI_BOLD}Parameters:{ANSI_RESET}    {ANSI_DIM}{param_str}{ANSI_RESET}")
        print("─" * 70)
        print(f"  {ANSI_BOLD}Options:{ANSI_RESET} [y] Approve   [n] Reject   [d] Full Diff   [s] Sandbox Shell   [q] Abort")
        print()

        reader = prompt_fn if prompt_fn is not None else input

        while True:
            try:
                choice = reader("approval [y/n/d/s/q]> ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print(f"\n{ANSI_YELLOW}Approval input closed/interrupted; aborting task safely.{ANSI_RESET}")
                if hasattr(self.orchestrator, "cancel_task"):
                    try:
                        self.orchestrator.cancel_task(task_id, actor="owner")
                    except Exception as exc:
                        logger.debug("Task cancel during denied approval failed: %s", exc)
                return {
                    "decision": "ABORTED",
                    "approval_id": approval_id,
                    "task_id": task_id,
                }

            if not choice:
                continue

            if choice in ("y", "approve"):
                res = self.orchestrator.ledger.decide_approval(
                    approval_id, "APPROVED", decided_by="owner"
                )
                print(f"{ANSI_GREEN}✓ Approval recorded. Resuming task execution...{ANSI_RESET}")
                if hasattr(self.orchestrator, "resume_task"):
                    try:
                        task_res = self.orchestrator.resume_task(task_id)
                        res["task"] = task_res
                    except ApprovalRequiredInterrupt as next_apr:
                        return self.handle_approval_prompt(next_apr, prompt_fn=prompt_fn, shell_runner=shell_runner)
                    except Exception as exc:
                        print(f"{ANSI_RED}Resume task failed: {exc}{ANSI_RESET}")
                return res

            elif choice in ("n", "reject"):
                try:
                    comment = reader("Rejection comment (optional): ").strip()
                except (EOFError, KeyboardInterrupt):
                    comment = ""
                res = self.orchestrator.ledger.decide_approval(
                    approval_id, "REJECTED", decided_by="owner", comment=comment
                )
                print(f"{ANSI_RED}✗ Action rejected by operator.{ANSI_RESET}")
                return res

            elif choice in ("d", "diff"):
                diff_text = ""
                attempt_ws = None
                base_snap_path = None
                if hasattr(self.orchestrator, "ledger"):
                    attempts = self.orchestrator.ledger.list_attempts(task_id)
                    chk = self.orchestrator.ledger.get_latest_checkpoint(task_id)
                    if attempts:
                        attempt_ws = attempts[-1].get("workspace_path")
                    if chk:
                        base_snap_path = chk.get("snapshot_path")

                if attempt_ws and base_snap_path and Path(attempt_ws).is_dir() and Path(base_snap_path).is_dir():
                    if hasattr(self.orchestrator, "cow") and hasattr(self.orchestrator.cow, "compute_workspace_diff"):
                        diff_text = self.orchestrator.cow.compute_workspace_diff(base_snap_path, attempt_ws)
                    else:
                        from harness_core.storage.cow import compute_workspace_diff
                        diff_text = compute_workspace_diff(base_snap_path, attempt_ws)

                if not diff_text or not diff_text.strip():
                    print(f"{ANSI_DIM}--- Proposed Changes: (no changes) ---{ANSI_RESET}")
                else:
                    print(render_unified_diff(diff_text, title=f"Approval Workspace Diff ({approval_id})"))
                print(f"\n{ANSI_BOLD}Options:{ANSI_RESET} [y] Approve   [n] Reject   [d] Full Diff   [s] Sandbox Shell   [q] Abort\n")

            elif choice in ("s", "shell"):
                attempt_ws = None
                if hasattr(self.orchestrator, "ledger"):
                    attempts = self.orchestrator.ledger.list_attempts(task_id)
                    if attempts:
                        attempt_ws = attempts[-1].get("workspace_path")
                if not attempt_ws or not Path(attempt_ws).is_dir():
                    attempt_ws = str(self.workspace_root)

                print(f"{ANSI_YELLOW}Entering isolated CoW attempt subshell at {attempt_ws} (Type 'exit' to return)...{ANSI_RESET}")
                if shell_runner is not None:
                    shell_runner(attempt_ws)
                else:
                    sub_shell = os.environ.get("SHELL", "/bin/sh")
                    subprocess.run([sub_shell], cwd=attempt_ws)
                print(f"{ANSI_DIM}Returned from subshell.{ANSI_RESET}")
                print(f"\n{ANSI_BOLD}Options:{ANSI_RESET} [y] Approve   [n] Reject   [d] Full Diff   [s] Sandbox Shell   [q] Abort\n")

            elif choice in ("q", "abort"):
                if hasattr(self.orchestrator, "cancel_task"):
                    self.orchestrator.cancel_task(task_id, actor="owner")
                print(f"{ANSI_YELLOW}Task aborted by operator; uncommitted CoW changes rolled back.{ANSI_RESET}")
                return {
                    "decision": "ABORTED",
                    "approval_id": approval_id,
                    "task_id": task_id,
                }

            else:
                print(f"{ANSI_YELLOW}Invalid choice: '{choice}'. Enter [y] Approve, [n] Reject, [d] Full Diff, [s] Sandbox Shell, or [q] Abort.{ANSI_RESET}")

    def render_activity_feed(self, task_id: str) -> str:
        """Render HEX-style `┊` vertical activity feed for tool calls and AST blast-radius checks."""
        if not hasattr(self.orchestrator, "ledger"):
            return ""
        calls = self.orchestrator.ledger.list_tool_calls(task_id)
        lines: list[str] = []
        for c in calls:
            tool_id = c.get("tool_id", "tool")
            risk = c.get("risk_class", "R1")
            status = c.get("status", "SEALED")
            res = c.get("result") or {}
            is_replay = bool(c.get("replayed_from_call_id") or (isinstance(res, dict) and res.get("_replayed")))
            dur = res.get("_duration_ms", 0.0) if isinstance(res, dict) else 0.0

            if is_replay:
                badge = f"{ANSI_YELLOW}↻ [replayed]{ANSI_RESET}"
            elif status == "SEALED":
                if dur >= 1000.0:
                    badge = f"{ANSI_GREEN}✓ ({dur/1000.0:.1f}s){ANSI_RESET}"
                else:
                    badge = f"{ANSI_GREEN}✓{ANSI_RESET}"
            elif status in ("FAILED", "ERROR"):
                err_msg = res.get("error", status) if isinstance(res, dict) else status
                badge = f"{ANSI_RED}✗ [{err_msg}]{ANSI_RESET}"
            else:
                badge = f"{ANSI_CYAN}[{status}]{ANSI_RESET}"

            lines.append(f"  {ANSI_CYAN}┊{ANSI_RESET} ⚙ {ANSI_BOLD}{tool_id}{ANSI_RESET} ({risk}) {badge}")
            if isinstance(res, dict) and "ast_blast_radius" in res:
                warn_msg = res["ast_blast_radius"].get("warning_message", "")
                if warn_msg:
                    lines.append(f"  {ANSI_CYAN}┊{ANSI_RESET}   ↳ {ANSI_YELLOW}{warn_msg}{ANSI_RESET}")
        return "\n".join(lines)

    def _handle_react_loop_prompt(self, prompt: str) -> None:
        """Execute autonomous multi-turn ReAct tool loop and render live progress cards."""
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}◈ ReAct Autonomous Tool Loop{ANSI_RESET}")
        print(f"{ANSI_DIM}Goal: {prompt}{ANSI_RESET}\n")

        spinner = ActivitySpinner(self.skin, enabled=not self.quiet)
        spinner.start()
        try:
            existing_msgs = list(getattr(self, "messages", []) or [])
            if existing_msgs and existing_msgs[-1] == {"role": "user", "content": prompt}:
                prior_msgs = existing_msgs[:-1]
            else:
                prior_msgs = existing_msgs
            loop_kwargs: dict[str, Any] = {
                "goal": prompt,
                "workspace_root": self.workspace_root,
            }
            if prior_msgs:
                if getattr(self, "session_id", None):
                    loop_kwargs["conversation_id"] = self.session_id
                loop_kwargs["conversation_history"] = prior_msgs[-20:]
            if getattr(self, "mode", "agent") != "agent":
                loop_kwargs["mode"] = self.mode
            loop_result = self.orchestrator.run_agent_loop(**loop_kwargs)
        except KeyboardInterrupt:
            spinner.stop()
            print(f"\n{ANSI_YELLOW}⚡ ReAct loop cancelled by user (Ctrl+C).{ANSI_RESET}\n")
            return
        except Exception as exc:
            spinner.stop()
            print(f"\n{ANSI_RED}✖ ReAct execution error: {exc}{ANSI_RESET}\n")
            return
        finally:
            spinner.stop()

        self.active_task_id = loop_result.get("task_id") or getattr(self, "active_task_id", None)
        if self.active_task_id and getattr(self, "title_synthesizer", None):
            self.title_synthesizer.synthesize_async(task_id=self.active_task_id, prompt=prompt)

        turns = loop_result.get("turns") or []
        for turn in turns:
            t_idx = getattr(turn, "turn_index", None) or (turn.get("turn_index") if isinstance(turn, dict) else 1)
            thought = getattr(turn, "thought", None) or (turn.get("thought") if isinstance(turn, dict) else "")
            t_calls = getattr(turn, "tool_calls", None) or (turn.get("tool_calls") if isinstance(turn, dict) else [])
            t_res = getattr(turn, "tool_results", None) or (turn.get("tool_results") if isinstance(turn, dict) else [])

            if thought:
                print(f"{ANSI_BOLD}Turn {t_idx} ─ Thought:{ANSI_RESET} {thought}")

            for call in t_calls:
                c_name = getattr(call, "name", None) or (call.get("name") if isinstance(call, dict) else "")
                c_args = getattr(call, "arguments", None) or (call.get("arguments") if isinstance(call, dict) else {})
                print(f"  {ANSI_CYAN}🔧 Tool Call:{ANSI_RESET} {ANSI_BOLD}{c_name}{ANSI_RESET}({json.dumps(c_args, default=str)})")

            for res in t_res:
                r_name = getattr(res, "name", None) or (res.get("name") if isinstance(res, dict) else "")
                r_err = getattr(res, "is_error", None) or (res.get("is_error") if isinstance(res, dict) else False)
                r_out = getattr(res, "output", None) or (res.get("output") if isinstance(res, dict) else "")
                r_dur = getattr(res, "duration_ms", 0.0) or (res.get("duration_ms", 0.0) if isinstance(res, dict) else 0.0)
                status_badge = f"{ANSI_RED}✖ Error{ANSI_RESET}" if r_err else f"{ANSI_GREEN}✓ Observation{ANSI_RESET}"
                out_preview = str(r_out).strip()
                if len(out_preview) > 300:
                    out_preview = out_preview[:300] + "..."
                print(f"  {status_badge} [{r_name}] ({r_dur:.1f}ms): {out_preview}")
            print()

        success = loop_result.get("success", False)
        final_answer = loop_result.get("final_answer", "")
        turns_count = loop_result.get("turns_count", len(turns))
        term_reason = loop_result.get("termination_reason", "unknown")

        comp_res = loop_result.get("compaction_result")
        compaction_badge = ""
        if comp_res:
            pct = (1.0 - getattr(comp_res, "compression_ratio", 1.0)) * 100
            compaction_badge = f" [COMPACTED: -{pct:.0f}% tokens]"

        if success:
            print(f"{ANSI_GREEN}✔ ReAct Loop completed successfully in {turns_count} turn(s)! [{term_reason}]{compaction_badge}{ANSI_RESET}")
        else:
            print(f"{ANSI_YELLOW}⚠ ReAct Loop stopped: {term_reason} ({turns_count} turns){compaction_badge}{ANSI_RESET}")

        if hasattr(self, "messages"):
            if not (self.messages and self.messages[-1] == {"role": "user", "content": prompt}):
                self.messages.append({"role": "user", "content": prompt})
            if final_answer:
                try:
                    from harness_core.cognition.repetition_sentry import strip_thinking_tags
                    clean_ans, _ = strip_thinking_tags(final_answer)
                except Exception:
                    clean_ans = final_answer
                self.messages.append({"role": "assistant", "content": clean_ans})

        if final_answer:
            try:
                from harness_core.cognition.repetition_sentry import strip_thinking_tags
                clean_ans, _ = strip_thinking_tags(final_answer)
            except Exception:
                clean_ans = final_answer
            active_model = self.model_profile or getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", "react-agent")
            print(f"\n{ANSI_BOLD}HEX ReAct Result{ANSI_RESET} ({active_model}):\n")
            print(format_terminal_markdown(clean_ans.strip(), skin=self.skin))
            print()
            if hasattr(self, "voice_engine") and self.voice_engine.config.tts_enabled and not self.voice_engine.is_muted():
                cleaned = clean_text_for_speech(final_answer)
                sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
                speech_text = " ".join(sentences[:2]) if sentences else final_answer[:100]
                self.voice_engine.speak(speech_text, clean=False)

    def handle_user_prompt(self, prompt: str) -> None:
        """Submit natural language coding prompt to orchestrator."""
        if hasattr(self, "messages"):
            self.messages.append({"role": "user", "content": prompt})

        if getattr(self, "react_mode", False):
            self._handle_react_loop_prompt(prompt)
            return

        from harness_core.core.models import TaskSubmitRequest

        mode_val = getattr(self, "mode", "agent")
        effective_prompt = prompt
        if mode_val in ("plan", "ask"):
            effective_prompt = f"[MODE: PLAN - READ-ONLY ARCHITECTURE PLANNING & SPECIFICATION / DO NOT MODIFY FILES OR RUN MUTATING TOOLS]\n{prompt}"
        elif mode_val == "code":
            effective_prompt = f"[MODE: CODE - DIRECT CODE SYNTHESIS & TARGETED FILE EDITS]\n{prompt}"

        prior_tui_history = list(self.messages[:-1]) if getattr(self, "messages", None) else []
        tui_constraints: dict[str, Any] = {
            "surface": "tui",
            "conversation_id": getattr(self, "session_id", None),
        }
        if prior_tui_history:
            tui_constraints["conversation_history"] = prior_tui_history[-20:]

        req = TaskSubmitRequest(
            goal=effective_prompt,
            project_id=self.project_id,
            workspace_root=str(self.workspace_root) if self.workspace_root else None,
            execution_mode="fast_path" if mode_val in ("plan", "ask") else "auto",
            constraints=tui_constraints,
        )

        spinner = ActivitySpinner(self.skin, enabled=not self.quiet)
        spinner.start()
        def _on_sub(submitted: dict[str, Any]) -> None:
            tid = submitted.get("task_id")
            self.active_task_id = tid
            if tid and getattr(self, "title_synthesizer", None):
                self.title_synthesizer.ensure_instant_title(tid, prompt)

        try:
            task = self.orchestrator.submit_and_run(
                req,
                auto_execute=True,
                on_submitted=_on_sub,
            )
            if getattr(self, "active_task_id", None) and getattr(self, "title_synthesizer", None):
                self.title_synthesizer.synthesize_async(self.active_task_id, prompt)
        except KeyboardInterrupt:
            spinner.stop()
            print()
            canceled = False
            cancel_error = ""
            if getattr(self, "active_task_id", None) and hasattr(self.orchestrator, "cancel_task"):
                try:
                    result = self.orchestrator.cancel_task(self.active_task_id, actor="owner")
                    canceled = result.get("status") == "CANCELED" if isinstance(result, dict) else False
                except Exception as exc:
                    cancel_error = str(exc)
            if canceled:
                print(f"{ANSI_YELLOW}⚡ Task cancellation confirmed.{ANSI_RESET}\n")
            else:
                detail = f": {cancel_error}" if cancel_error else ""
                print(f"{ANSI_YELLOW}⚡ Cancellation requested but not confirmed for {self.active_task_id or 'the task'}{detail}{ANSI_RESET}\n")
            return
        except ApprovalRequiredInterrupt as apr_int:
            spinner.stop()
            apr_res = self.handle_approval_prompt(apr_int)
            task = apr_res.get("task") if isinstance(apr_res, dict) else None
            if not task:
                return
        except Exception as exc:
            spinner.stop()
            from harness_core.providers.base import ProviderUnavailableError

            is_auth_error = "401" in str(exc) or "UNAUTHENTICATED" in str(exc)
            err_title = (
                "Model Provider Error"
                if isinstance(exc, ProviderUnavailableError) or is_auth_error
                else "Execution Error"
            )

            def _col(txt: str, fg: tuple[int, int, int] | None = None, bold: bool = False) -> str:
                return colorize_rgb(txt, fg=fg, bold=bold)

            print()
            print(_col(f"✖ {err_title}: {exc}", fg=self.skin.danger_rgb, bold=True))
            if is_auth_error:
                print(_col("  Your authentication credentials are invalid or expired.", fg=self.skin.category_rgb))
                print(_col("  Options to resolve:", fg=self.skin.muted_rgb))
                print(_col("    • Re-authenticate Antigravity: hex auth antigravity --auth-url", fg=self.skin.category_rgb))
                print(_col("    • Re-run setup wizard:         hex setup", fg=self.skin.category_rgb))
                print(_col("    • Switch model provider:       /model (anthropic / openai / gemini / local)", fg=self.skin.category_rgb))
            else:
                print(_col("  Tip: Type /model to inspect active provider, or /help for commands.", fg=self.skin.muted_rgb))
            print()
            return
        finally:
            spinner.stop()

        self.active_task_id = task.get("task_id") if task else None
        tid = self.active_task_id
        status = task.get("status") if task else None

        task_seq = 1
        if tid and hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "get_project_task_sequence"):
            try:
                task_seq = self.orchestrator.ledger.get_project_task_sequence(tid, self.project_id)
            except Exception:
                task_seq = 1
        task_label = f"Task #{task_seq}"

        if status == "WAITING_APPROVAL":
            if hasattr(self.orchestrator, "ledger") and hasattr(self.orchestrator.ledger, "list_approvals"):
                try:
                    approvals = self.orchestrator.ledger.list_approvals(task_id=tid, decision="PENDING")
                    if approvals:
                        apr_res = self.handle_approval_prompt(ApprovalRequiredInterrupt(approvals[-1]))
                        if isinstance(apr_res, dict) and apr_res.get("task"):
                            task = apr_res["task"]
                            status = task.get("status")
                except Exception as exc:
                    logger.debug("Post-approval task refresh failed: %s", exc)

        if self.stream:
            renderer = StreamingTokenRenderer(output_stream=sys.stdout)
            renderer.feed(f"{ANSI_DIM}Executing {task_label}...{ANSI_RESET}\n")
            renderer.flush()

        if tid:
            feed = self.render_activity_feed(tid)
            if feed:
                print(feed)

        if status in ("COMPLETED", "SUCCEEDED"):
            print(f"{ANSI_GREEN}✔ {task_label} completed successfully!{ANSI_RESET}")
            proof = self.orchestrator.ledger.get_proof_bundle(tid) if hasattr(self.orchestrator, "ledger") else None

            # Render assistant's synthesized response / deliverable
            result_text = (
                task.get("result")
                or task.get("deliverable")
                or (task.get("payload") or {}).get("result")
                or (proof.get("summary") if proof else None)
            )
            if result_text:
                try:
                    from harness_core.cognition.repetition_sentry import strip_thinking_tags
                    clean_res, _ = strip_thinking_tags(result_text)
                except Exception:
                    clean_res = result_text
                active_model = self.model_profile or getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", "model")
                print(f"\n{ANSI_BOLD}HEX Assistant{ANSI_RESET} ({active_model}):\n")
                print(format_terminal_markdown(clean_res.strip(), skin=self.skin))
                print()
                if hasattr(self, "messages") and str(clean_res).strip():
                    self.messages.append({"role": "assistant", "content": str(clean_res).strip()})
            if hasattr(self, "voice_engine") and self.voice_engine.config.tts_enabled and not self.voice_engine.is_muted():
                raw_summary = (
                    task.get("summary")
                    or task.get("result")
                    or (proof.get("summary") if proof else None)
                    or f"{task_label} completed successfully."
                )
                cleaned = clean_text_for_speech(str(raw_summary))
                sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
                speech_text = " ".join(sentences[:2]) if sentences else f"{task_label} completed successfully."
                self.voice_engine.speak(speech_text, clean=False)
        elif status == "REJECTED":
            print(f"{ANSI_RED}✖ {task_label} rejected: {task.get('terminal_reason')}{ANSI_RESET}")
            if hasattr(self, "voice_engine") and self.voice_engine.config.tts_enabled and not self.voice_engine.is_muted():
                reason = task.get("terminal_reason") or "Task rejected."
                self.voice_engine.speak(f"Task rejected. {reason}", clean=True)
        elif status == "NEEDS_ATTENTION":
            print(f"{ANSI_YELLOW}⚠ {task_label} requires operator attention: {task.get('terminal_reason')}{ANSI_RESET}")
            if hasattr(self, "voice_engine") and self.voice_engine.config.tts_enabled and not self.voice_engine.is_muted():
                self.voice_engine.speak("Task requires operator attention.", clean=True)
        else:
            print(f"{task_label} status: {status}")


# Alias for backward & forward compatibility
HarnessTUI = HexConsole
CockpitTUI = HexConsole
