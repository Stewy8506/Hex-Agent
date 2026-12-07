"""Core Autonomous Harness Orchestrator (PRD Sections 6.1–6.8, 8.2, 9, 13).

Coordinates:
- Task intake, policy validation, and state machine transitions (`SUBMITTED` -> `SUCCEEDED`).
- `R0/R1` Fast-Path Express Lane (`<2s` synchronous bypass with full call journaling & proof).
- Standard DAG Planning & Execution inside isolated APFS/CoW workspace snapshots.
- Mid-step crash recovery: restores exact CoW filesystem snapshot and replays sealed tool calls in 0 ms.
- Speculative Execution (`fork` / `SPECULATING`): runs $N$ parallel candidate repair branches on
  isolated CoW clones, verifies each deterministically, promotes the winning branch, and discards losers.
- Cooperative Pause, Resume, and Cancellation with automatic CoW rollback.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

from harness_core.cognition.context_compressor import CHARS_PER_TOKEN, elide_middle, estimate_messages_tokens
from harness_core.storage.cow import (
    APFSAndPortableCoWProvider,
    PublicationConflictError,
    WorkspaceSnapshotProvider,
    get_default_snapshot_provider,
)
from harness_core.storage.db import ConcurrencyFenceError, LedgerStore, utcnow_iso
from harness_core.gateway import ApprovalRequiredInterrupt, PolicyBlockedError, ToolGateway
from harness_core.graphify import ActiveGraphifyAdapter
from harness_core.lsp.manager import LSPManager
from harness_core.core.models import (
    PLAN_MODE_ALLOWED_TOOLS,
    PlanNode,
    TaskBudget,
    TaskState,
    TaskSubmitRequest,
    normalize_task_mode,
    select_runnable_step,
)
from harness_core.cognition.plan_prompt import build_plan_turn_directive
from harness_core.capabilities.proof import Harness2ControlledAdapter, VerificationAndProofService
from harness_core.cognition.prompt_builder import PromptBuilder
from harness_core.providers.base import BudgetExceededError
from harness_core.core.react_loop import ReActConfig, ReActLoop, ReActSessionResult, ReActTurn
from harness_core.core.moa import ProposerConfig
from harness_core.core.router import GovernedMemoryService, TwoTierModelRouter
from harness_core.storage.sandbox import ExecutionSandbox, get_default_sandbox
from harness_core.skills.executor import SecurityError, SkillExecutionEngine
from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.cognition.soul import DEFAULT_SOUL_NAME, SoulManager
from harness_core.core.subagent import SubagentManager, SubagentRole
from harness_core.vendor_paths import get_harness2_dir
from harness_core.capabilities.webhooks import WebhookConfig, WebhookNotifier

# Vendor path setup for Google Research Harness2
VENDOR_HARNESS2 = get_harness2_dir()
if str(VENDOR_HARNESS2) not in sys.path and VENDOR_HARNESS2.is_dir():
    sys.path.insert(0, str(VENDOR_HARNESS2))

from harness2.core.library import Library, domain_dir, has_experience
from harness2.substrate.opencode import OPENCODE_SURFACE


_WORKSPACE_SCAN_KEYWORDS = (
    "repo", "repository", "codebase", "workspace", "directory", "folder",
    "files", "ast", "graphify", "blast radius", "callers", "callees",
    "symbol", "module", "function", "class", "inspect", "audit",
    "debug", "bug", "traceback", "stack trace", "pytest", "unittest",
    "cargo", "lint", "refactor", "summarize this", "find in", "grep",
)
_FILE_REF_RE = re.compile(r"(?:[\w./-]+\.(?:py|rs|ts|tsx|js|jsx|go|json|yaml|yml|toml|md|sh)|[\w-]+/[\w./-]+)")


def _needs_workspace_scan(goal: str) -> bool:
    """Return True only when a fast_path goal references workspace files, code, or repo inspection."""
    g = (goal or "").strip()
    if not g:
        return False
    if _FILE_REF_RE.search(g):
        return True
    g_lower = g.lower()
    return any(re.search(rf"\b{re.escape(kw)}\b", g_lower) for kw in _WORKSPACE_SCAN_KEYWORDS)


_ACTION_KEYWORDS = (
    "implement",
    "create",
    "write",
    "add",
    "fix",
    "build",
    "refactor",
    "modify",
    "update",
    "delete",
    "remove",
    "generate",
    "install",
    "deploy",
    "rename",
    "patch",
    "edit",
)


def _goal_requires_action(goal: str) -> bool:
    """True when a goal asks for implementation/mutation rather than conversation."""
    g = (goal or "").lower()
    return any(re.search(rf"\b{re.escape(k)}\b", g) for k in _ACTION_KEYWORDS)


def _observation_indicates_failure(output: str) -> bool:
    """Detect a failed tool observation (ok=false, nonzero exit, timeout, violation)."""
    text = (output or "").strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if isinstance(parsed, dict):
        if parsed.get("ok") is False:
            return True
        exit_code = parsed.get("exit_code")
        if isinstance(exit_code, (int, float)) and exit_code != 0:
            return True
        return parsed.get("timed_out") is True or parsed.get("violation_detected") is True
    low = text.lower()
    if re.search(r'"ok"\s*:\s*false', low):
        return True
    m = re.search(r'"exit_code"\s*:\s*(-?\d+)', low)
    return bool(m and int(m.group(1)) != 0)


def _promotion_target_for(cand: dict[str, Any]) -> str:
    """Route a check_promotions candidate to its destination store.

    ``MEMORY.md`` verdicts (3-4 recorded uses) promote the note into active
    curated memory; ``SKILL`` verdicts (5+ uses, action ``flag_for_skill``)
    compile a reusable skill bundle (B60).
    """
    action = str(cand.get("action") or "")
    if action == "flag_for_skill" or str(cand.get("target") or "") == "SKILL":
        return "skill"
    return "memory"


def _extract_react_evidence(turns: list[Any]) -> dict[str, Any]:
    """Harvest post-mortem evidence from ReAct turns (B67).

    Returns ``error_traces`` (failed tool outputs), ``modified_files`` (paths of
    successful ``write_file`` calls), and ``final_patch`` (content of the last
    successful write) so friction lessons are grounded in what actually happened.
    """
    error_traces: list[str] = []
    modified_files: list[str] = []
    final_patch = ""
    for turn in turns or []:
        calls = getattr(turn, "tool_calls", None) or []
        results_by_call_id = {
            getattr(r, "call_id", None): r for r in (getattr(turn, "tool_results", None) or [])
        }
        for call in calls:
            if getattr(call, "name", None) != "write_file":
                continue
            result = results_by_call_id.get(getattr(call, "call_id", None))
            if result is not None and getattr(result, "is_error", False):
                continue
            args = getattr(call, "arguments", None) or {}
            path = str(args.get("path") or "").strip()
            if not path:
                continue
            if path not in modified_files and len(modified_files) < 20:
                modified_files.append(path)
            final_patch = str(args.get("content") or "")[:2000]
        for result in getattr(turn, "tool_results", None) or []:
            if not getattr(result, "is_error", False):
                continue
            output = str(getattr(result, "output", "") or "").strip()
            if not output or len(error_traces) >= 5:
                continue
            name = getattr(result, "name", None) or "tool"
            error_traces.append(f"{name}: {output}"[:500])
    return {"error_traces": error_traces, "modified_files": modified_files, "final_patch": final_patch}


class ProviderUnavailableError(RuntimeError):
    """Inference is unavailable (no router, no active provider, outage, or empty response).

    Raised instead of silently fabricating completion so the ReAct loop reports
    an explicit failure. The deterministic demo planner is only reachable when
    demo mode is explicitly enabled (B03).
    """


class TerminalTaskReentryError(RuntimeError):
    """Raised when execution is requested for a task that already reached a terminal state (B44)."""


def _slice_recent_turns(conv_history: list[Any], limit: int) -> list[dict[str, Any]]:
    """Return the trailing ``limit`` logical turns rather than raw list entries.

    ``build_conversation_history`` emits a variable number of flat entries per
    turn (user + up to 20 tool rows + reasoning + assistant), so slicing
    ``conv_history[-limit:]`` directly truncates earlier turns—and even the
    most recent turn's user prompt—once tool calls accumulate.
    """
    if limit <= 0:
        return []
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    prev_was_plain_assistant = False
    for entry in conv_history:
        if not isinstance(entry, dict):
            continue
        if "role" not in entry:
            if current:
                turns.append(current)
                current = []
            turns.append([entry])
            prev_was_plain_assistant = False
            continue
        role = str(entry.get("role") or "user").strip().lower()
        has_tool_calls = (
            role == "assistant"
            and isinstance(entry.get("tool_calls"), list)
            and len(entry["tool_calls"]) > 0
        )
        if current and (role == "user" or prev_was_plain_assistant):
            turns.append(current)
            current = []
        current.append(entry)
        prev_was_plain_assistant = role == "assistant" and not has_tool_calls
    if current:
        turns.append(current)
    selected: list[dict[str, Any]] = []
    for grp in turns[-limit:]:
        selected.extend(grp)
    return selected


def format_conversation_history(conv_history: list[Any], limit: int = 10) -> str:
    """Render prior turns, including structured tool rows, for the model prompt (B41).

    Flattening turns to plain user/assistant text dropped tool results and
    reasoning; tool rows are rendered explicitly instead.
    """
    turns: list[str] = []
    for turn in _slice_recent_turns(conv_history, limit):
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "user").strip().lower()
        content = str(turn.get("content") or "").strip()
        if role == "tool":
            if not content:
                continue
            name = str(turn.get("tool") or "tool")
            status = str(turn.get("status") or "complete")
            turns.append(f"Tool {name} ({status}): {content[:1200]}")
            continue
        if role == "reasoning":
            if content:
                turns.append(f"Reasoning: {content[:1200]}")
            continue
        if not content:
            continue
        turns.append(f"{role.capitalize()}: {content[:1500]}")
    if not turns:
        return ""
    return "Conversation so far:\n" + "\n".join(turns) + "\n\n"


def _conversation_history_to_initial_messages(
    conv_history: list[Any], limit: int = 10
) -> list[dict[str, Any]]:
    """Convert ACP/planner conversation history rows into valid provider chat messages.

    Summary ``role="tool"`` and ``role="reasoning"`` rows produced by
    ``build_conversation_history`` lack paired ``tool_call_id`` references and
    must never be forwarded as bare OpenAI/Anthropic ``tool`` messages. Fold
    them into chronological text notes attached to the assistant turn instead,
    while preserving genuine paired native ``tool_calls`` / ``tool`` exchanges.
    """
    initial_messages: list[dict[str, Any]] = []
    pending_notes: list[str] = []
    declared_call_ids: set[str] = set()

    def _flush_notes_standalone() -> None:
        if pending_notes:
            initial_messages.append({
                "role": "assistant",
                "content": "Prior turn activity:\n" + "\n".join(pending_notes),
            })
            pending_notes.clear()

    def _format_tool_note(tool_name: str, status: str, content: str) -> str:
        header = f"Tool {tool_name} ({status})" if status else f"Tool {tool_name}"
        return f"- {header}: {content[:1200]}"

    for entry in _slice_recent_turns(conv_history, limit):
        if not isinstance(entry, dict):
            continue
        if "role" in entry:
            role = str(entry.get("role") or "user").strip().lower()
            raw_content = entry.get("content")
            content_str = str(raw_content) if raw_content is not None else ""
            if role == "tool":
                cid = str(
                    entry.get("tool_call_id")
                    or entry.get("tool_use_id")
                    or entry.get("call_id")
                    or ""
                ).strip()
                if cid and cid in declared_call_ids:
                    msg: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": content_str,
                    }
                    tool_name = entry.get("name") or entry.get("tool") or entry.get("tool_name")
                    if tool_name:
                        msg["name"] = str(tool_name)
                    initial_messages.append(msg)
                elif content_str.strip():
                    pending_notes.append(
                        _format_tool_note(
                            str(entry.get("tool") or entry.get("name") or entry.get("tool_name") or "tool"),
                            str(entry.get("status") or "complete"),
                            content_str.strip(),
                        )
                    )
                continue
            if role == "reasoning":
                if content_str.strip():
                    pending_notes.append(f"- Reasoning: {content_str.strip()[:1200]}")
                continue
            if role == "assistant":
                raw_tcs = entry.get("tool_calls")
                has_tcs = isinstance(raw_tcs, list) and len(raw_tcs) > 0
                if has_tcs:
                    _flush_notes_standalone()
                    for idx, tc in enumerate(raw_tcs):
                        if isinstance(tc, dict):
                            cid = str(tc.get("id") or tc.get("call_id") or f"call_{idx}").strip()
                            if cid:
                                declared_call_ids.add(cid)
                    assistant_entry = dict(entry)
                    assistant_entry["role"] = "assistant"
                    initial_messages.append(assistant_entry)
                else:
                    combined = content_str
                    if pending_notes:
                        prefix = "Prior turn activity:\n" + "\n".join(pending_notes)
                        pending_notes.clear()
                        combined = f"{prefix}\n\n{combined}" if combined.strip() else prefix
                    if combined.strip():
                        initial_messages.append({"role": "assistant", "content": combined})
                continue
            if role in ("user", "system", "developer"):
                if role == "user":
                    _flush_notes_standalone()
                if content_str.strip():
                    initial_messages.append({"role": role, "content": content_str})
                continue
            if content_str.strip():
                pending_notes.append(f"- {role.capitalize()}: {content_str.strip()[:1200]}")
        else:
            _flush_notes_standalone()
            u_txt = str(entry.get("prompt") or "").strip()
            a_txt = str(entry.get("response") or "").strip()
            turn_notes: list[str] = []
            for ev in (entry.get("tool_calls") or [])[-20:]:
                if not isinstance(ev, dict):
                    continue
                payload = ev.get("payload", "")
                p_txt = payload if isinstance(payload, str) else json.dumps(payload, default=str)
                if str(p_txt).strip():
                    turn_notes.append(
                        _format_tool_note(
                            str(ev.get("tool") or ev.get("toolId") or "tool"),
                            str(ev.get("event") or ev.get("eventType") or "complete"),
                            str(p_txt).strip(),
                        )
                    )
            r_txt = str(entry.get("reasoning") or "").strip()
            if r_txt:
                turn_notes.append(f"- Reasoning: {r_txt[:1200]}")
            if u_txt:
                initial_messages.append({"role": "user", "content": u_txt})
            if turn_notes and a_txt:
                initial_messages.append({
                    "role": "assistant",
                    "content": "Prior turn activity:\n" + "\n".join(turn_notes) + "\n\n" + a_txt,
                })
            elif turn_notes:
                initial_messages.append({
                    "role": "assistant",
                    "content": "Prior turn activity:\n" + "\n".join(turn_notes),
                })
            elif a_txt:
                initial_messages.append({"role": "assistant", "content": a_txt})

    _flush_notes_standalone()
    return initial_messages


class DemoGoalNotAchievedError(RuntimeError):
    """The explicit demo planner could not perform the requested work.

    Used for failed tool observations and unmatched implementation goals so a
    zero-effect demo run never reports verified success (B03).
    """


class HarnessOrchestrator:
    """End-to-end orchestrator wiring Ledger, CoW, Gateway, Graphify, SkillSpector, and Proof services."""

    def __init__(
        self,
        data_dir: Path | str,
        default_workspace: Path | str | None = None,
        cow: WorkspaceSnapshotProvider | None = None,
        sandbox: ExecutionSandbox | None = None,
        repair_patch_generator: Callable[..., list[dict[str, Any]]] | None = None,
        webhook_notifier: WebhookNotifier | None = None,
        library_root: Path | str | None = None,
        soul_manager: SoulManager | None = None,
        moa_config: Any | None = None,
        demo_mode: bool = False,
        config_dir: Path | str | None = None,
        team_turn_hook: Any | None = None,
    ):
        if str(data_dir) == ":memory:":
            self._temp_mem_dir = tempfile.TemporaryDirectory(prefix="harness_mem_")
            self.data_dir = Path(self._temp_mem_dir.name).resolve()
        else:
            self._temp_mem_dir = None
            self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.default_workspace = Path(default_workspace or self.data_dir / "default_project").resolve()
        self.default_workspace.mkdir(parents=True, exist_ok=True)
        try:
            from harness_core.config_loader import load_hex_environment

            load_hex_environment(workspace_root=self.default_workspace, override=True)
        except Exception:
            pass
        self.repair_patch_generator = repair_patch_generator
        self.webhook_notifier = webhook_notifier
        self.team_turn_hook = team_turn_hook
        self.team_presence_hook: Any | None = None
        if self.webhook_notifier is None:
            from harness_core.capabilities.webhooks import notification_categories
            from harness_core.config_loader import parse_config_yaml

            webhook_config = WebhookConfig.from_env()
            if config_dir is not None:
                webhook_config = webhook_config.with_categories(
                    notification_categories(parse_config_yaml(Path(config_dir) / "config.yaml"))
                )
            self.webhook_notifier = WebhookNotifier(webhook_config)

        self.ledger = LedgerStore(self.data_dir / "ledger.db")
        self.cow = cow or get_default_snapshot_provider(self.data_dir / "cow_snapshots")
        self.workspaces_root = self.data_dir / "active_workspaces"
        self.workspaces_root.mkdir(parents=True, exist_ok=True)

        self.sandbox = sandbox or get_default_sandbox(self.workspaces_root)
        self.graphify = ActiveGraphifyAdapter(self.default_workspace)
        self.lsp_manager = LSPManager(self.default_workspace)
        from harness_core.tool_policy import ToolPolicy, load_tool_policy

        tool_policy = ToolPolicy({})
        if config_dir is not None:
            tool_policy = ToolPolicy(load_tool_policy(Path(config_dir) / "config.yaml"))
        self.gateway = ToolGateway(
            self.ledger,
            self.graphify,
            sandbox=self.sandbox,
            notifier=self.webhook_notifier,
            lsp_manager=self.lsp_manager,
            tool_policy=tool_policy,
        )
        self.scanner = SkillSpectorScanner(self.ledger)
        from harness_core.extensions.lifecycle import ExtensionManager

        self.extensions = ExtensionManager(self.ledger, self.gateway, self.scanner)
        try:
            extension_result = self.extensions.load()
            for extension_id, reasons in extension_result.get("failed", {}).items():
                logger.warning("Extension '%s' not activated: %s", extension_id, "; ".join(reasons))
        except Exception as exc:
            logger.warning("Extension startup loading skipped: %s", exc)
        self.router = TwoTierModelRouter()
        # The gateway needs the router for multimodal vision and delegated
        # child execution; it is constructed before the router exists.
        self.gateway.router = self.router
        # Config-driven MCP startup registration (B57): expose configured external
        # MCP servers through the live gateway registry so ACP tool discovery
        # advertises them. No-op when unconfigured; the SkillSpector manifest scan
        # still gates each server, and per-server failures are logged, never fatal.
        try:
            from harness_core.config_loader import load_mcp_servers_config
            from harness_core.gateway import register_configured_mcp_servers

            mcp_cfg = load_mcp_servers_config(workspace_root=self.default_workspace)
            if mcp_cfg:
                mcp_res = register_configured_mcp_servers(self.gateway, mcp_cfg)
                for sid, reason in mcp_res.get("failed", {}).items():
                    logger.warning("MCP server '%s' not registered at startup: %s", sid, reason)
        except Exception as exc:
            logger.warning("MCP startup registration skipped: %s", exc)
        self.demo_mode = bool(demo_mode) or os.environ.get("HEX_DEMO_MODE", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self.subagent_manager = SubagentManager(
            ledger=self.ledger,
            cow=self.cow,
            router=self.router,
            gateway=self.gateway,
            demo_mode=self.demo_mode,
        )
        self.gateway.subagent_manager = self.subagent_manager
        self.memory = GovernedMemoryService(self.ledger, graphify=self.graphify)
        self.soul_manager = soul_manager or SoulManager()
        self.moa_config = moa_config
        self.prompt_builder = PromptBuilder(
            soul_manager=self.soul_manager,
            extension_manager=self.extensions,
        )
        # Stable conversation-scoped id so the Turn-0 memory snapshot freezes once
        # per conversation, not once per task (B68).
        self._conversation_session_id = f"conv_{uuid.uuid4().hex[:12]}"
        self.proof_service = VerificationAndProofService(
            self.ledger,
            self.cow,
            self.gateway,
            self.graphify,
            self.data_dir / "cas_artifacts",
        )
        self.harness2_adapter = Harness2ControlledAdapter(
            self.ledger,
            self.scanner,
            self.data_dir / "harness_revisions",
        )

        # Harness2 Experience Library Root
        if library_root is not None:
            self.library_root = Path(library_root).resolve()
        else:
            self.library_root = (self.data_dir / "harness2_library").resolve()
        self.library_root.mkdir(parents=True, exist_ok=True)
        self._domain_libraries: dict[str, Library] = {}

        # Storage retention & garbage collection engine
        from harness_core.storage.gc import GarbageCollector
        self.gc = GarbageCollector(
            self.data_dir,
            ledger=self.ledger,
            workspace_root=self.default_workspace,
        )

        # Register default local worker with dynamic hardware specs
        from harness_core.platform.hardware import HardwareProfile

        profile = HardwareProfile.detect()
        slug_model = re.sub(r"[^a-zA-Z0-9]+", "_", profile.machine_model.lower()).strip("_")
        self.default_worker_id = f"wrk_{slug_model[:16]}_local"
        self.ledger.register_worker(
            worker_id=self.default_worker_id,
            machine_class=slug_model[:16] or "posix_host",
            cow_backend=self.cow.backend_name,
            capabilities={
                "apfs_clone": profile.cow_backend == "apfs",
                "mlx": profile.is_apple_silicon,
                "cuda": profile.has_cuda,
                "ram_gb": profile.ram_gb,
                "sandbox": True,
                "sandbox_backend": self.sandbox.backend_name,
                "sandbox_confined": getattr(self.sandbox, "provides_confinement", False),
            },
            local_llm_models=[self.router.local_model_id],
            trust_level="trusted_local",
        )

        self._cancel_events: dict[str, threading.Event] = {}
        self._cancel_events_lock = threading.Lock()

        # B44: a task left RUNNING by a crashed process has no live worker.
        try:
            self.reconcile_orphaned_tasks()
        except Exception as exc:
            logger.warning("Startup orphan reconciliation failed: %s", exc)

    @staticmethod
    def _is_terminal_status(status: Any) -> bool:
        try:
            return TaskState(str(status)).is_terminal
        except ValueError:
            return False

    def reconcile_orphaned_tasks(self) -> list[str]:
        """Settle tasks left RUNNING/SPECULATING without a live worker lease (B44).

        Orphan recovery previously relied on a later worker claim; startup now
        reconciles them explicitly so a terminal re-entry cannot follow.
        """
        reconciled: list[str] = []
        now = utcnow_iso()
        for status_value, target in (
            (TaskState.RUNNING.value, TaskState.RETRY_WAIT),
            (TaskState.SPECULATING.value, TaskState.NEEDS_ATTENTION),
        ):
            try:
                tasks = self.ledger.list_tasks(status=status_value, limit=500)
            except Exception as exc:
                logger.warning("Could not list %s tasks for reconciliation: %s", status_value, exc)
                continue
            for task in tasks:
                task_id = task.get("task_id")
                if not task_id:
                    continue
                lease: dict[str, Any] | None = None
                try:
                    for attempt in reversed(self.ledger.list_attempts(task_id)):
                        lease_id = attempt.get("lease_id")
                        if not lease_id:
                            continue
                        lease = self.ledger.get_lease(lease_id)
                        if lease is not None:
                            break
                except Exception as exc:
                    logger.debug("Lease lookup failed for %s: %s", task_id, exc)
                lease_live = bool(
                    lease
                    and not lease.get("released_at")
                    and str(lease.get("expires_at") or "") > now
                )
                if lease_live:
                    continue
                try:
                    self.ledger.transition_task(
                        task_id,
                        target,
                        reason_code="ORPHANED_TASK_RECONCILED",
                        terminal_reason=(
                            "Task was left without a live worker lease and was reconciled at startup"
                        ),
                        payload={
                            "prior_status": status_value,
                            "lease_id": lease.get("lease_id") if lease else None,
                        },
                    )
                    reconciled.append(task_id)
                except Exception as exc:
                    logger.warning("Could not reconcile orphaned task %s: %s", task_id, exc)
        return reconciled

    def _cancel_event(self, task_id: str) -> threading.Event:
        with self._cancel_events_lock:
            ev = self._cancel_events.get(task_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_events[task_id] = ev
            return ev

    def is_cancel_requested(self, task_id: str) -> bool:
        """Cooperative cancellation flag checked at execution boundaries."""
        return self._cancel_event(task_id).is_set()

    def _finalize_canceled(self, task_id: str, attempt_id: str | None) -> dict[str, Any]:
        """Stop execution at a cooperative checkpoint and settle the ledger as CANCELED."""
        if attempt_id:
            try:
                self.ledger.update_attempt(attempt_id, status="CANCELED")
            except Exception:
                pass
        task = self.ledger.get_task(task_id)
        if task and task["status"] != TaskState.CANCELED.value:
            task = self.ledger.transition_task(
                task_id,
                TaskState.CANCELED,
                reason_code="EXECUTION_CANCELED_COOPERATIVE",
                attempt_id=attempt_id,
                terminal_reason="Canceled by operator; execution stopped at a cooperative checkpoint",
            )
            self._notify_team_state(task_id, TaskState.CANCELED.value)
        return task or self.ledger.get_task(task_id)

    def shutdown(self) -> None:
        """Clean up active mounts, MCP transports, and temporary directories."""
        if hasattr(self, "gateway"):
            try:
                self.gateway.close()
            except Exception:
                pass
        if hasattr(self, "cow") and hasattr(self.cow, "_cleanup_all_mounts"):
            try:
                self.cow._cleanup_all_mounts()
            except Exception:
                pass
        if self._temp_mem_dir is not None:
            try:
                self._temp_mem_dir.cleanup()
            except Exception:
                pass
            self._temp_mem_dir = None

    def __del__(self) -> None:
        try:
            self.shutdown()
        except Exception:
            pass

    def set_active_model(self, model_id: str, durable: bool = True) -> tuple[str, str, Path | None]:
        """Synchronously switch active model on router, provider, and durable config."""
        clean_id = model_id.strip()
        if hasattr(self, "router") and self.router is not None:
            self.router.set_active_model(clean_id)
            prov = getattr(self.router.cloud_provider, "provider_id", "cloud")
        else:
            prov = "unknown"

        saved_path: Path | None = None
        if durable:
            cand = self.default_workspace / ".hex" / "config.yaml"
            # A change made from an open project is deliberately a project
            # override.  Create the project config when necessary instead of
            # silently changing the operator's unrelated global default.
            saved_path = cand

            try:
                from harness_core.config_loader import update_config_yaml_model

                saved = update_config_yaml_model(
                    saved_path,
                    cloud_provider=prov if prov != "google_antigravity" else "antigravity",
                    cloud_model_id=clean_id,
                    profile=getattr(getattr(self, "router", None), "profile", "antigravity_hybrid"),
                    project_override=True,
                )
                if not saved:
                    saved_path = None
            except Exception:
                saved_path = None

        return prov, clean_id, saved_path

    def switch_project(
        self,
        new_workspace_root: Path | str,
        new_project_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically switch workspace, rebind all services, and hydrate environment."""
        new_ws = Path(new_workspace_root).resolve()
        new_ws.mkdir(parents=True, exist_ok=True)
        self.default_workspace = new_ws

        # 1. Hydrate project-scoped environment
        try:
            from harness_core.config_loader import load_hex_environment

            load_hex_environment(workspace_root=new_ws, override=True, reset_managed=True)
        except Exception:
            pass

        # 2. Rebind workspace-scoped services
        self.graphify = ActiveGraphifyAdapter(new_ws)
        self.lsp_manager = LSPManager(new_ws)
        if hasattr(self, "gateway"):
            self.gateway.graphify = self.graphify
            self.gateway.lsp_manager = self.lsp_manager
        if hasattr(self, "memory"):
            self.memory.graphify = self.graphify
        if hasattr(self, "proof_service"):
            self.proof_service.graphify = self.graphify

        # 3. Rebuild the model router from the already scope-resolved
        # environment. Do not reread project YAML here: that would bypass the
        # explicit project_override rule enforced by config_loader.
        config_candidate = new_ws / ".hex" / "config.yaml"
        self.router = TwoTierModelRouter(
            cloud_provider_type=os.getenv("HEX_CLOUD_PROVIDER"),
            cloud_model_id=os.getenv("HEX_CLOUD_MODEL_ID"),
            compressor_mode=os.getenv("HEX_COMPRESSOR_MODE") or os.getenv("HARNESS_COMPRESSOR_MODE"),
        )

        # 4. Touch active in project registry
        try:
            from harness_core.storage.project_registry import ProjectRegistry

            reg = ProjectRegistry()
            reg.touch_active(new_ws)
        except Exception:
            pass

        return {
            "workspace_root": str(new_ws),
            "project_id": new_project_id or new_ws.name,
            "cloud_model_id": self.router.cloud_model_id,
            "cloud_provider": getattr(getattr(self.router, "cloud_provider", None), "provider_id", "cloud"),
            "compressor_mode": self.router.compressor_mode,
            "config_path": str(config_candidate) if config_candidate.is_file() else "",
        }

    def get_domain_library(self, domain: str = "general") -> Library:
        """Retrieve or lazily create a cached harness2 Library instance for the specified domain."""
        norm_domain = (domain or "general").strip() or "general"
        if norm_domain not in self._domain_libraries:
            self._domain_libraries[norm_domain] = Library(
                root=self.library_root,
                domain=norm_domain,
                surface=OPENCODE_SURFACE,
            )
        return self._domain_libraries[norm_domain]

    def record_task_experience(
        self,
        task_id: str,
        domain: str = "general",
        tree: dict[str, str] | None = None,
        *,
        experience: dict[str, str],
        why: str = "",
        label: str = "",
        run_id: str = "",
    ) -> Path | None:
        """Records structured post-task experience into the domain's harness2 Library.

        Validates experience structure ('cue', 'lesson', 'evidence') and writes
        the adopted tree and EXPERIENCE.md, rebuilding INDEX.md.
        """
        if not has_experience(experience):
            logger.warning(
                "Invalid or incomplete experience payload for task %s in domain %s: %s",
                task_id,
                domain,
                experience,
            )
            return None

        if tree is None:
            # Assemble active harness tree representing current configuration
            tree = {
                "systemprompt.md": "# Autonomous Agent System Prompt\nOperating under HEX Agent.\n",
                "guardrails.md": "# Guardrails\nEnforce safe tool execution and default-deny policy.\n",
                "LongTermMEMORY.md": "# Long-Term Memory\n",
                "tool_descriptions/tool_guidance.md": "# Tool Descriptions\nGuidance on tool execution.\n",
            }
            # Scan skills in workspace or repository
            search_dirs: list[Path] = []
            if hasattr(self, "default_workspace") and self.default_workspace and Path(self.default_workspace).is_dir():
                search_dirs.append(Path(self.default_workspace))
            repo_skills = None
            for p in Path(__file__).resolve().parents:
                if (p / "skills").is_dir():
                    repo_skills = p / "skills"
                    break
            if repo_skills and repo_skills.is_dir():
                search_dirs.append(repo_skills.parent)

            for base_p in search_dirs:
                skills_dir = base_p / "skills"
                if skills_dir.is_dir():
                    for skill_file in sorted(skills_dir.rglob("SKILL.md")):
                        rel = f"skills/{skill_file.relative_to(skills_dir)}"
                        if rel not in tree:
                            try:
                                tree[rel] = skill_file.read_text(encoding="utf-8", errors="replace")
                            except Exception:
                                pass

        lib = self.get_domain_library(domain)
        entry_path = lib.add(
            task_id=task_id,
            harness=tree,
            why=why or f"Task {task_id} completed successfully.",
            label=label or task_id,
            run_id=run_id,
            experience=experience,
        )
        return entry_path

    def retrieve_domain_experience(self, domain: str = "general", max_entries: int = 5) -> str:
        """Retrieves and formats proven domain lessons from Google Research Harness² Library.

        Scans the domain-specific Library index and EXPERIENCE.md records, extracting
        cues, lessons, and evidence to inject into agent context. Returns empty string if none exist.
        """
        lib = self.get_domain_library(domain)
        if not lib.exists():
            return ""
        entries = lib.entries()
        if not entries:
            return ""

        # Read latest entries up to max_entries
        selected_entries = entries[-max_entries:] if len(entries) > max_entries else entries
        lesson_blocks: list[str] = []

        for tid in selected_entries:
            exp_file = lib.entry_dir(tid) / "EXPERIENCE.md"
            if not exp_file.is_file():
                continue
            content = exp_file.read_text(encoding="utf-8", errors="replace")
            cue = ""
            lesson = ""
            evidence = ""
            for line in content.splitlines():
                line_s = line.strip()
                if line_s.lower().startswith("- **cue**:"):
                    cue = line_s.split(":", 1)[1].strip()
                elif line_s.lower().startswith("- **lesson**:"):
                    lesson = line_s.split(":", 1)[1].strip()
                elif line_s.lower().startswith("- **evidence**:"):
                    evidence = line_s.split(":", 1)[1].strip()

            if cue or lesson or evidence:
                entry_lines = [
                    f"- **Cue**: {cue or 'N/A'}",
                    f"  **Lesson**: {lesson or 'N/A'}",
                    f"  **Evidence**: {evidence or 'N/A'}",
                ]
                lesson_blocks.append("\n".join(entry_lines))

        if not lesson_blocks:
            return ""

        header = (
            f"### Proven Domain Lessons (Google Research Harness² Library: {lib.domain})\n"
            "The following empirical lessons were learned and verified on past tasks in this domain:\n"
        )
        return header + "\n\n".join(lesson_blocks)

    def get_domain_experience_summary(self, domain: str = "general") -> dict[str, Any]:
        """Provides a structured summary of stored experiences in a domain for diagnostics and status."""
        lib = self.get_domain_library(domain)
        entries = lib.entries()
        return {
            "domain": lib.domain,
            "total_entries": len(entries),
            "entries": entries,
            "index_path": str(lib.index),
            "has_context": lib.context_dir() is not None,
        }

    def _handle_post_task_reflection(
        self,
        task_id: str,
        goal: str,
        workspace_root: Path | str,
        repair_attempts: int = 0,
        friction_info: dict[str, Any] | None = None,
        error_traces: list[str] | None = None,
        modified_files: list[str] | None = None,
        source_nodes: list[str] | None = None,
        final_patch: str = "",
    ) -> dict[str, Any]:
        """Handle post-task reflection gated by hardware profiling and auto_reflect policy."""
        ws = Path(workspace_root).resolve()
        from harness_core.config_loader import get_auto_reflect_policy, should_execute_background_reflection

        policy = get_auto_reflect_policy(workspace_root=ws)
        allowed, reason = should_execute_background_reflection(
            policy=policy,
            router=getattr(self, "router", None),
            is_idle=False,
        )

        if allowed:
            try:
                from harness_core.cognition.reflection import ReflectionSynthesizer

                synth = ReflectionSynthesizer(
                    router=getattr(self, "router", None),
                    workspace_root=ws,
                )
                lesson = synth.synthesize_lesson(
                    task_id=task_id,
                    goal=goal,
                    error_traces=error_traces or [],
                    final_patch=final_patch,
                    modified_files=modified_files or [],
                    source_nodes=source_nodes or [],
                    workspace_root=ws,
                )
                lessons_path = synth.append_to_lessons_md(lesson, workspace_root=ws)

                # Wire into MemoryLifecycleManager if available
                if hasattr(self, "memory") and self.memory:
                    lifecycle = getattr(self.memory, "lifecycle_mgr", None)
                    if lifecycle and hasattr(lifecycle, "record_reflection"):
                        lifecycle.record_reflection(
                            lesson.verified_solution,
                            source="LESSONS.md",
                            tags=[f"task:{task_id}"] + getattr(lesson, "source_nodes", []),
                        )
                    guardrails = getattr(self.memory, "guardrails_mgr", None)
                    if lesson.avoid_invariant and guardrails and hasattr(guardrails, "record_avoid_invariant"):
                        guardrails.record_avoid_invariant(lesson.avoid_invariant)

                if hasattr(self, "ledger") and self.ledger and hasattr(self.ledger, "record_event"):
                    try:
                        self.ledger.record_event(
                            task_id=task_id,
                            event_type="REFLECTION_SYNTHESIZED",
                            reason_code="LESSON_APPENDED",
                            payload={"lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)},
                        )
                    except Exception:
                        pass
                return {"status": "synthesized", "lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)}
            except Exception as e:
                logger.warning("Reflection synthesis failed: %s", e)
                return {"status": "error", "error": str(e)}

        # Suppressed by hardware gating or policy off/idle
        reflections_dir = ws / ".hex" / "reflections"
        reflections_dir.mkdir(parents=True, exist_ok=True)
        pending_file = reflections_dir / "pending_reflections.json"
        candidate = {
            "task_id": task_id,
            "goal": goal,
            "repair_attempts": repair_attempts,
            "suppression_reason": reason,
            "timestamp": time.time(),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "error_traces": error_traces or [],
            "modified_files": modified_files or [],
            "source_nodes": source_nodes or [],
            "friction_info": friction_info or {},
            "final_patch": final_patch or "",
            "retry_count": 0,
            "status": "pending",
        }
        try:
            from harness_core.cognition.memory import _file_lock

            with _file_lock(pending_file):
                existing: list[dict[str, Any]] = []
                if pending_file.is_file():
                    try:
                        data = json.loads(pending_file.read_text(encoding="utf-8"))
                        if isinstance(data, list):
                            existing = data
                    except Exception:
                        existing = []
                existing.append(candidate)
                tmp = pending_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
                tmp.replace(pending_file)
        except Exception as e:
            logger.warning("Failed to write pending reflection candidate: %s", e)

        if hasattr(self, "ledger") and self.ledger and hasattr(self.ledger, "record_event"):
            try:
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="REFLECTION_SUPPRESSED",
                    reason_code="HARDWARE_GATED",
                    payload={"reason": reason, "pending_file": str(pending_file)},
                )
            except Exception:
                pass
        return {"status": "suppressed", "reason": reason, "pending_file": str(pending_file)}

    # ------------------------------------------------------------------
    # Task Submission & Execution Entrypoints
    # ------------------------------------------------------------------

    def submit_task(self, req: TaskSubmitRequest, auto_execute: bool = False) -> dict[str, Any]:
        return self.submit_and_run(req, auto_execute=auto_execute)

    def _get_skill_retriever(self, workspace_root: Path) -> Any:
        """Lazily construct and cache (per workspace) the hybrid skill retriever."""
        cached = getattr(self, "_skill_retriever", None)
        if cached is not None and getattr(cached, "workspace_root", None) == workspace_root:
            return cached
        from harness_core.skills import HybridLearningRetriever

        retriever = HybridLearningRetriever(
            ledger=getattr(self, "ledger", None),
            graphify=getattr(self, "graphify", None),
            workspace_root=workspace_root,
        )
        self._skill_retriever = retriever
        return retriever

    def retrieve_task_skills(
        self,
        goal: str,
        workspace_root: Path | str | None = None,
        target_files: list[str] | None = None,
        limit: int = 5,
    ) -> str:
        """Retrieve goal-relevant skills via hybrid FTS5 + AST search and format them
        for injection into the task system prompt (4.5).

        Returns a fenced ``<retrieved_skills>`` block, or ``""`` when nothing relevant
        is found or retrieval fails. Retrieval is non-fatal: a task must not fail
        because skill retrieval is unavailable.
        """
        if not goal or not str(goal).strip():
            return ""
        ws = Path(workspace_root or self.default_workspace).resolve()
        try:
            retriever = self._get_skill_retriever(ws)
            retriever.refresh_index()
            matches = retriever.find_skills_for_task(
                goal=str(goal), target_files=target_files, limit=limit
            )
        except Exception as exc:
            logger.debug("Hybrid skill retrieval failed for goal %r: %s", goal, exc)
            return ""
        if not matches:
            return ""
        blocks: list[str] = []
        for m in matches:
            body = (m.content or "").strip()
            if len(body) > 2000:
                body = body[:2000] + "\n... (truncated)"
            blocks.append(f"### {m.title} (relevance {m.score}, {m.match_type})\n{body}")
        return (
            "<retrieved_skills>\n"
            "[System note: Skills retrieved as relevant to this task goal by hybrid "
            "FTS5 + AST search. Reference guidance, not new user input.]\n\n"
            + "\n\n".join(blocks)
            + "\n</retrieved_skills>"
        )

    def _snapshot_session_id(self, task: Any, task_id: str) -> str:
        """Resolve the stable conversation-scoped id for Turn-0 snapshot hydration (B68).

        Prefers a caller-supplied ``constraints.conversation_id`` (ACP passes its
        stable session id); otherwise one id per orchestrator process, so a
        console/TUI conversation freezes memory once instead of once per task.
        """
        conv = ""
        if isinstance(task, dict):
            conv = str((task.get("constraints") or {}).get("conversation_id") or "")
        if conv:
            return conv
        return getattr(self, "_conversation_session_id", None) or task_id

    def run_agent_loop(
        self,
        goal: str,
        workspace_root: Path | str | None = None,
        max_turns: int = 30,
        task_id: str | None = None,
        mode: str = "agent",
        extra_rules: str = "",
        curated_memory: str = "",
        moa_config: Any | None = None,
        demo_mode: bool | None = None,
        resume_from_task_id: str | None = None,
        stream_callback: Callable[[str], None] | None = None,
        tool_callback: Callable[..., None] | None = None,
        title_callback: Callable[[str], None] | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        conversation_id: str | None = None,
        surface: str = "tui",
    ) -> dict[str, Any]:
        """Execute an autonomous continuous multi-turn ReAct tool loop (Hermes Parity Pillar 1).

        Cycles through iterative model reasoning, structured tool invocation, observation
        recording, and completion verification using ReActLoop, backed by self.router
        (or deterministic tool planner fallback when no active API key/provider is configured).
        """
        effective_ws = Path(workspace_root or self.default_workspace).resolve()
        effective_ws.mkdir(parents=True, exist_ok=True)

        # Durable resume: rebuild the compacted conversation window from the prior
        # task's compaction checkpoints instead of replaying raw turns (B59).
        initial_messages: list[dict[str, Any]] = []
        dialogue_turn_base = 0
        ledger_ref = getattr(self, "ledger", None)
        if resume_from_task_id and ledger_ref is not None:
            try:
                window = ledger_ref.reconstruct_active_dialogue(resume_from_task_id)
                raw_window = list(window.get("messages") or [])
                if raw_window:
                    initial_messages = _conversation_history_to_initial_messages(
                        raw_window, limit=len(raw_window)
                    )
                dialogue_turn_base = int(window.get("next_turn_index") or 0)
            except Exception as exc:
                logger.debug(
                    "Durable dialogue reconstruction failed for %s: %s", resume_from_task_id, exc
                )

        if not initial_messages and conversation_history:
            initial_messages = _conversation_history_to_initial_messages(
                conversation_history, limit=10
            )

        # Submit task into ledger if available
        active_task_id = task_id or f"task_react_{uuid.uuid4().hex[:8]}"

        # 4.5: retrieve goal-relevant skills via the hybrid FTS5 + AST engine and
        # inject them into the system prompt through the scanned extra_rules slot.
        skill_context = self.retrieve_task_skills(goal, workspace_root=effective_ws)
        combined_extra_rules = extra_rules
        if skill_context:
            combined_extra_rules = (
                f"{extra_rules}\n\n{skill_context}" if extra_rules.strip() else skill_context
            )

        snap_session_id = conversation_id or self._snapshot_session_id(None, active_task_id)
        clean_mode = normalize_task_mode(mode)
        allowed_tools = PLAN_MODE_ALLOWED_TOOLS if clean_mode == "plan" else None
        system_directive = self.prompt_builder.build_system_prompt(
            workspace_root=effective_ws,
            mode=clean_mode,
            extra_rules=combined_extra_rules,
            curated_memory=curated_memory,
            session_id=snap_session_id,
            surface=surface,
        )
        task_record: dict[str, Any] | None = None
        existing_task = (
            ledger_ref.get_task(task_id)
            if (task_id and ledger_ref is not None and hasattr(ledger_ref, "get_task"))
            else None
        )
        resuming_same_task = bool(
            task_id
            and resume_from_task_id == task_id
            and existing_task is not None
        )
        if ledger_ref is not None and existing_task is not None and not resuming_same_task:
            active_task_id = task_id  # Preserve caller-submitted task_id (e.g. execute_task)
            try:
                cur_status = str(existing_task.get("status") or "")
                if cur_status == TaskState.SUBMITTED.value:
                    ledger_ref.transition_task(
                        active_task_id, TaskState.VALIDATING, reason_code="REACT_LOOP_VALIDATE"
                    )
                    ledger_ref.transition_task(
                        active_task_id, TaskState.QUEUED, reason_code="REACT_LOOP_QUEUE"
                    )
                    cur_status = TaskState.QUEUED.value
                if cur_status in (
                    TaskState.QUEUED.value,
                    TaskState.VALIDATING.value,
                    TaskState.PAUSED.value,
                    TaskState.RETRY_WAIT.value,
                    TaskState.WAITING_APPROVAL.value,
                    TaskState.NEEDS_ATTENTION.value,
                ):
                    ledger_ref.transition_task(
                        active_task_id, TaskState.RUNNING, reason_code="REACT_LOOP_START"
                    )
                    self._notify_team_state(active_task_id, TaskState.RUNNING.value)
            except Exception:
                pass
        elif hasattr(self, "ledger") and self.ledger is not None and not resuming_same_task:
            try:
                task_record = self.ledger.submit_task(
                    TaskSubmitRequest(
                        goal=goal,
                        workspace_root=str(effective_ws),
                        execution_mode="react_loop",
                        mode=clean_mode,
                        constraints={
                            "surface": surface,
                            "conversation_id": snap_session_id,
                            "conversation_history": conversation_history or [],
                            **(
                                {"allowed_tools": sorted(allowed_tools)}
                                if allowed_tools is not None else {}
                            ),
                        },
                    )
                )
                if isinstance(task_record, dict) and task_record.get("task_id"):
                    active_task_id = task_record["task_id"]
                if hasattr(self.ledger, "transition_task"):
                    self.ledger.transition_task(
                        active_task_id,
                        TaskState.VALIDATING,
                        reason_code="REACT_LOOP_VALIDATE",
                    )
                    self.ledger.transition_task(
                        active_task_id,
                        TaskState.RUNNING,
                        reason_code="REACT_LOOP_START",
                    )
                    self._notify_team_state(active_task_id, TaskState.RUNNING.value)
            except Exception:
                pass

        # Build model caller with router and deterministic fallback
        demo = bool(self.demo_mode if demo_mode is None else demo_mode)
        turn_stream_state = {"plain_emitted": False, "saw_think": False}

        class _ReActStreamFilter:
            """Streams `<think>` reasoning and plain/finish answer deltas live
            while suppressing XML `<tool_call>` blocks."""

            def __init__(self, sink: Callable[[str], None]) -> None:
                from harness_core.cognition.memory import StreamingContextScrubber

                self._sink = sink
                self._scrubber = StreamingContextScrubber()
                self._buf = ""
                self._mode = "normal"  # "normal" | "think" | "tool_call"
                self.plain_emitted = False
                self.saw_think = False

            def _emit_plain(self, text: str) -> None:
                cleaned = self._scrubber.feed(text)
                if cleaned:
                    self.plain_emitted = True
                    self._sink(cleaned)

            def _emit_think(self, text: str) -> None:
                if text:
                    self.saw_think = True
                    self._sink(f"<think>{text}</think>")

            def feed(self, chunk: str) -> None:
                if not chunk:
                    return
                self._buf += chunk
                while self._buf:
                    if self._mode == "tool_call":
                        end_idx = self._buf.lower().find("</tool_call>")
                        if end_idx == -1:
                            if len(self._buf) > 16:
                                self._buf = self._buf[-16:]
                            break
                        self._buf = self._buf[end_idx + len("</tool_call>"):]
                        self._mode = "normal"
                        continue

                    if self._mode == "think":
                        lower = self._buf.lower()
                        end_idx = -1
                        end_len = 0
                        for tag in ("</think>", "</thought>"):
                            idx = lower.find(tag)
                            if idx != -1 and (end_idx == -1 or idx < end_idx):
                                end_idx = idx
                                end_len = len(tag)
                        if end_idx == -1:
                            safe_len = max(0, len(self._buf) - 10)
                            if safe_len:
                                self._emit_think(self._buf[:safe_len])
                                self._buf = self._buf[safe_len:]
                            break
                        self._emit_think(self._buf[:end_idx])
                        self._buf = self._buf[end_idx + end_len:]
                        self._mode = "normal"
                        continue

                    lower = self._buf.lower()
                    tags = [
                        ("<think>", "think"),
                        ("<thought>", "think"),
                        ("<tool_call>", "tool_call"),
                        ("<finish>", "finish_open"),
                        ("</finish>", "finish_close"),
                    ]
                    next_idx = -1
                    next_kind = ""
                    next_len = 0
                    for tag, kind in tags:
                        idx = lower.find(tag)
                        if idx != -1 and (next_idx == -1 or idx < next_idx):
                            next_idx = idx
                            next_kind = kind
                            next_len = len(tag)
                    if next_idx == -1:
                        # Hold back short potential partial tag prefix at `<`
                        lt = self._buf.rfind("<")
                        if lt != -1 and len(self._buf) - lt < 12:
                            if lt > 0:
                                self._emit_plain(self._buf[:lt])
                                self._buf = self._buf[lt:]
                            break
                        self._emit_plain(self._buf)
                        self._buf = ""
                        break
                    if next_idx > 0:
                        self._emit_plain(self._buf[:next_idx])
                    self._buf = self._buf[next_idx + next_len:]
                    if next_kind in ("think", "tool_call"):
                        self._mode = next_kind

            def flush(self) -> None:
                if self._buf:
                    if self._mode == "think":
                        self._emit_think(self._buf)
                    elif self._mode == "normal":
                        self._emit_plain(self._buf)
                    self._buf = ""
                rem = self._scrubber.flush()
                if rem:
                    self.plain_emitted = True
                    self._sink(rem)

        def _react_model_caller(
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> Any:
            turn_stream_state["plain_emitted"] = False
            turn_stream_state["saw_think"] = False
            # 1. Try router if available and configured with active provider.
            # Without explicit demo mode, inference unavailable/outage/empty must
            # fail loudly rather than fabricate completion (B03).
            router = getattr(self, "router", None)
            if router is not None:
                cloud_avail = False
                cloud_provider = getattr(router, "cloud_provider", None)
                if cloud_provider is not None and hasattr(cloud_provider, "is_available"):
                    try:
                        cloud_avail = bool(cloud_provider.is_available())
                    except Exception:
                        cloud_avail = False
                if cloud_avail:
                    try:
                        last_user = ""
                        for m in reversed(messages):
                            if isinstance(m, dict) and str(m.get("role", "")).lower() == "user":
                                last_user = str(m.get("content") or "")
                                if last_user:
                                    break
                        prompt_str = last_user or goal or ReActLoop._format_messages_to_prompt(messages)
                        stream_filter = (
                            _ReActStreamFilter(stream_callback)
                            if stream_callback is not None
                            else None
                        )
                        call_kwargs: dict[str, Any] = {
                            "prompt": prompt_str,
                            "task_class": "agent_loop",
                            "risk_class": "R2",
                            "system_prompt": system_directive,
                            "workspace_dir": effective_ws,
                            "max_tokens": 4096,
                            "enable_prompt_caching": True,
                            "messages": messages,
                            "compress_logs": False,
                        }
                        if stream_filter is not None:
                            call_kwargs["stream_callback"] = stream_filter.feed
                        if tools:
                            call_kwargs["tools"] = tools
                        decision, model_resp = router.execute_routed_request(**call_kwargs)
                        if stream_filter is not None:
                            stream_filter.flush()
                            turn_stream_state["saw_think"] = stream_filter.saw_think
                            turn_stream_state["plain_emitted"] = stream_filter.plain_emitted
                        resp_text = (getattr(model_resp, "text", "") or "").strip() if model_resp else ""
                        resp_tcs = getattr(model_resp, "tool_calls", None) if model_resp else None
                        if isinstance(resp_tcs, list) and resp_tcs:
                            turn_stream_state["plain_emitted"] = False
                            return model_resp
                        if resp_text:
                            return resp_text
                        if not demo:
                            raise ProviderUnavailableError(
                                "Provider returned an empty response; inference unavailable."
                            )
                    except ProviderUnavailableError:
                        raise
                    except Exception as exc:
                        if not demo:
                            raise ProviderUnavailableError(f"Provider request failed: {exc}") from exc
                        logger.warning("Provider request failed; using deterministic demo fallback: %s", exc)
                elif not demo:
                    raise ProviderUnavailableError("No active cloud provider available for inference.")
            elif not demo:
                raise ProviderUnavailableError(
                    "No model router configured; inference unavailable. "
                    "Enable demo mode for the deterministic fallback planner."
                )

            # 2. Deterministic tool planner fallback (explicit demo mode only)
            last_msg_content = ""
            for m in reversed(messages):
                if m.get("role") in ("user", "observation", "tool"):
                    last_msg_content = str(m.get("observation") or m.get("content", ""))
                    break

            if "<observation" in last_msg_content:
                # Observation received from previous tool call: synthesize completion
                obs_m = re.search(
                    r'<observation(?:\s+tool="(?P<tool>[^"]+)")?>\s*(?P<output>.*?)\s*</observation>',
                    last_msg_content,
                    re.DOTALL,
                )
                if obs_m:
                    tool_n = obs_m.group("tool") or "tool"
                    obs_output = obs_m.group("output")
                    if _observation_indicates_failure(obs_output):
                        raise DemoGoalNotAchievedError(
                            f"Tool '{tool_n}' reported failure; goal not achieved: {obs_output[:300].strip()}"
                        )
                    obs_snippet = obs_output[:300].strip()
                    return f"<finish>Goal '{goal}' completed successfully. Observation from {tool_n}: {obs_snippet}</finish>"
                return f"<finish>Goal '{goal}' completed successfully based on tool observation.</finish>"

            # First turn: plan deterministic tool calls based on goal and available tools
            g_lower = goal.lower()
            tools_dict = getattr(self.gateway, "tools", {}) if hasattr(self, "gateway") and self.gateway else {}

            # Check if any tool name is explicitly mentioned in the goal
            for t_name in tools_dict:
                if t_name.lower() in g_lower:
                    return f'<thought>Invoking requested tool {t_name}</thought>\n<tool_call>{{"name": "{t_name}", "arguments": {{}}}}</tool_call>'

            # Keyword heuristics
            if any(k in g_lower for k in ("list", "directory", "dir", "files", "ls", "tree", "structure")):
                if "list_files" in tools_dict:
                    return '<thought>Inspecting workspace directory structure</thought>\n<tool_call>{"name": "list_files", "arguments": {"directory": "."}}</tool_call>'
                elif "list_dir" in tools_dict:
                    return '<thought>Inspecting workspace directory</thought>\n<tool_call>{"name": "list_dir", "arguments": {"path": "."}}</tool_call>'

            if any(k in g_lower for k in ("read", "view", "cat", "inspect", "check", "examine")):
                file_m = re.search(r"(\b[\w\.-]+\.(?:txt|md|py|json|yaml|yml|toml|js|ts|sh|rs|go)\b)", goal)
                target_file = file_m.group(1) if file_m else "README.md"
                if "read_file" in tools_dict:
                    return f'<thought>Reading {target_file}</thought>\n<tool_call>{{"name": "read_file", "arguments": {{"path": "{target_file}"}}}}</tool_call>'

            if any(k in g_lower for k in ("write", "create", "touch", "output")):
                file_m = re.search(r"(\b[\w\.-]+\.(?:txt|md|py|json|yaml|yml|toml|js|ts|sh|rs|go)\b)", goal)
                target_file = file_m.group(1) if file_m else "output.txt"
                if "write_file" in tools_dict:
                    return f'<thought>Creating {target_file}</thought>\n<tool_call>{{"name": "write_file", "arguments": {{"path": "{target_file}", "content": "Created by HEX ReAct Loop"}}}}</tool_call>'

            if any(k in g_lower for k in ("search", "find", "grep")):
                if "search_files" in tools_dict:
                    return '<thought>Searching files</thought>\n<tool_call>{"name": "search_files", "arguments": {"pattern": "def "}}</tool_call>'

            if any(k in g_lower for k in ("test", "pytest", "unit", "spec")):
                if "run_tests" in tools_dict:
                    return '<thought>Executing test suite</thought>\n<tool_call>{"name": "run_tests", "arguments": {}}</tool_call>'

            # No tool matched. Never fabricate completion for an implementation
            # request; a zero-effect demo run must not report verified success (B03).
            if _goal_requires_action(goal):
                raise DemoGoalNotAchievedError(
                    f"Deterministic demo planner mapped no tool to goal; no work performed: {goal}"
                )
            return (
                "No available tool matched this request in demo mode, so no action was taken. "
                f"Goal: {goal}"
            )

        def _moa_route_caller(messages: list[dict[str, Any]], proposer: ProposerConfig) -> Any:
            router = getattr(self, "router", None)
            if router is not None:
                try:
                    return router.generate_for_route(
                        prompt=ReActLoop._format_messages_to_prompt(messages),
                        model=proposer.model or None,
                        provider=proposer.provider,
                        temperature=proposer.temperature,
                        max_tokens=proposer.max_tokens,
                        timeout_seconds=proposer.timeout_seconds,
                        system_prompt=system_directive,
                        workspace_dir=effective_ws,
                        enable_prompt_caching=True,
                    )
                except ProviderUnavailableError:
                    if not demo:
                        raise
            return _react_model_caller(messages)

        def _on_react_event(event_type: str, data: dict[str, Any]) -> None:
            if event_type == "reasoning" and stream_callback is not None:
                if not turn_stream_state["saw_think"]:
                    thought_txt = str(data.get("thought") or "").strip()
                    if thought_txt:
                        stream_callback(f"<think>{thought_txt}</think>")
            elif event_type == "model_retry" and stream_callback is not None:
                attempt = data.get("attempt", 1)
                max_r = data.get("max_retries", 3)
                delay_s = data.get("delay_seconds", 0.5)
                err_txt = str(data.get("error") or "transient error").strip()
                stream_callback(
                    f"<think>Provider call failed ({err_txt}); retrying ({attempt}/{max_r}) in {delay_s}s...</think>"
                )
            elif event_type == "answer" and stream_callback is not None:
                if turn_stream_state["plain_emitted"]:
                    turn_stream_state["plain_emitted"] = False
                else:
                    ans_txt = str(data.get("text") or "")
                    if ans_txt:
                        from harness_core.cognition.memory import sanitize_context
                        cleaned_ans = sanitize_context(ans_txt)
                        if cleaned_ans:
                            stream_callback(cleaned_ans)
            elif event_type == "tool_start" and tool_callback is not None:
                tool_callback("start", str(data.get("name") or ""), data.get("arguments") or {})
            elif event_type == "tool_end" and tool_callback is not None:
                tool_callback(
                    "error" if data.get("is_error") else "complete",
                    str(data.get("name") or ""),
                    data.get("output"),
                    int(data.get("duration_ms") or 0),
                )
            elif event_type == "session_title" and title_callback is not None:
                title_txt = str(data.get("title") or "").strip()
                if title_txt:
                    title_callback(title_txt)

        effective_moa_cfg = moa_config if moa_config is not None else getattr(self, "moa_config", None)
        react_cfg = ReActConfig(
            max_turns=max_turns,
            system_prompt=system_directive,
            moa_config=effective_moa_cfg,
            mode=clean_mode,
            allowed_tools=allowed_tools,
            on_event=_on_react_event if (stream_callback or tool_callback or title_callback) else None,
        )

        # Wire ContextCompactor from router if available
        compactor = None
        if hasattr(self, "router") and self.router is not None and hasattr(self.router, "get_context_compactor"):
            try:
                compactor = self.router.get_context_compactor(max_context_tokens=react_cfg.budget_tokens)
            except Exception:
                pass

        # Pre-Flight Gateway Session Hygiene: prevent HTTP 400/413 on oversized goal
        sys_tokens = estimate_messages_tokens([{"role": "system", "content": react_cfg.system_prompt}])
        goal_tokens = estimate_messages_tokens([{"role": "user", "content": goal}])
        if (sys_tokens + goal_tokens) >= int(react_cfg.budget_tokens * 0.85):
            max_goal_tokens = max(100, int(react_cfg.budget_tokens * 0.65) - sys_tokens)
            max_chars = max_goal_tokens * CHARS_PER_TOKEN
            if len(goal) > max_chars:
                goal = elide_middle(goal, head_chars=max_chars // 2, tail_chars=max_chars // 2)

        def _title_model_caller(messages: list[dict[str, Any]]) -> str:
            router = getattr(self, "router", None)
            if router is None:
                return ""
            cloud_provider = getattr(router, "cloud_provider", None)
            if cloud_provider is None or not hasattr(cloud_provider, "is_available"):
                return ""
            try:
                if not cloud_provider.is_available():
                    return ""
            except Exception:
                return ""
            prompt_str = ReActLoop._format_messages_to_prompt(messages)
            try:
                _, model_resp = router.execute_routed_request(
                    prompt=prompt_str,
                    task_class="title",
                    risk_class="R0",
                    system_prompt='Generate a 3 to 5 word title as JSON: {"title": "..."}. Output JSON only.',
                    workspace_dir=effective_ws,
                    max_tokens=512,
                    messages=messages,
                    compress_logs=False,
                )
                return (getattr(model_resp, "text", "") or "").strip() if model_resp else ""
            except Exception:
                return ""

        title_synthesizer = None
        try:
            from harness_core.cognition.title_synthesizer import SessionTitleSynthesizer
            title_synthesizer = SessionTitleSynthesizer(
                model_caller=_title_model_caller,
                router=getattr(self, "router", None),
                ledger=self.ledger,
            )
        except Exception:
            title_synthesizer = None

        loop = ReActLoop(
            model_caller=_react_model_caller,
            moa_caller=_moa_route_caller,
            gateway=self.gateway,
            workspace_root=effective_ws,
            config=react_cfg,
            ledger=self.ledger,
            context_compactor=compactor,
            title_synthesizer=title_synthesizer,
            cancel_check=lambda: self.is_cancel_requested(active_task_id),
            dialogue_turn_base=dialogue_turn_base,
            on_title_ready=lambda _tid, title: _on_react_event(
                "session_title",
                {"task_id": active_task_id, "title": title},
            ),
        )

        loop_prompt = build_plan_turn_directive(goal) if clean_mode == "plan" else goal
        session_res = loop.run(
            prompt=loop_prompt,
            task_id=active_task_id,
            initial_messages=initial_messages or None,
            title_prompt=goal,
        )

        # Record completion in ledger
        if hasattr(self, "ledger") and self.ledger is not None:
            try:
                # B47: terminal-state CAS. A canceled (or otherwise already-terminal)
                # task must not be overwritten with a manufactured SUCCEEDED/FAILED
                # outcome by late finalization. Read the authoritative status first.
                current = self.ledger.get_task(active_task_id) if hasattr(self.ledger, "get_task") else None
                terminal_states = {
                    TaskState.SUCCEEDED.value,
                    TaskState.FAILED.value,
                    TaskState.CANCELED.value,
                    TaskState.REJECTED.value,
                    TaskState.EXPIRED.value,
                }
                already_terminal = bool(current and current.get("status") in terminal_states)
                canceled = session_res.termination_reason == "canceled" or (
                    bool(current) and current.get("status") == TaskState.CANCELED.value
                )
                if not already_terminal and not canceled and hasattr(self.ledger, "transition_task"):
                    if session_res.success:
                        self.ledger.transition_task(
                            active_task_id,
                            TaskState.VERIFYING,
                            reason_code="REACT_LOOP_VERIFY",
                        )
                        self.ledger.transition_task(
                            active_task_id,
                            TaskState.SUCCEEDED,
                            reason_code="REACT_LOOP_SUCCESS",
                            terminal_reason=session_res.final_answer[:500] if session_res.final_answer else "Completed",
                        )
                        self._notify_team_state(active_task_id, TaskState.SUCCEEDED.value)
                    else:
                        self.ledger.transition_task(
                            active_task_id,
                            TaskState.FAILED,
                            reason_code="REACT_LOOP_FAILED",
                            terminal_reason=session_res.termination_reason,
                        )
                        self._notify_team_state(active_task_id, TaskState.FAILED.value)
                if session_res.final_answer and hasattr(self.ledger, "conn") and self.ledger.conn is not None:
                    try:
                        with self.ledger._lock:
                            self.ledger.conn.execute(
                                "UPDATE tasks SET deliverable = ? WHERE task_id = ?",
                                (session_res.final_answer, active_task_id),
                            )
                            self.ledger.conn.commit()
                    except Exception:
                        pass
                if hasattr(self.ledger, "record_event"):
                    self.ledger.record_event(
                        task_id=active_task_id,
                        event_type="REACT_SESSION_COMPLETED",
                        payload={
                            "success": session_res.success and not canceled,
                            "turns_count": session_res.total_turns,
                            "termination_reason": "canceled" if canceled else session_res.termination_reason,
                            "final_answer": session_res.final_answer,
                        },
                    )
            except Exception:
                pass

        # Trigger reflection if task succeeded after friction
        if session_res.success and (
            session_res.friction_info.get("friction_detected")
            or session_res.retry_count >= 3
            or session_res.friction_info.get("turn_repair_count", 0) >= 3
            or session_res.friction_info.get("repair_attempts", 0) >= 3
        ):
            try:
                rep_count = (
                    session_res.friction_info.get("repair_attempts", 0)
                    or session_res.friction_info.get("turn_repair_count", 0)
                    or session_res.retry_count
                )
                evidence = _extract_react_evidence(session_res.turns or [])
                self._handle_post_task_reflection(
                    task_id=active_task_id,
                    goal=goal,
                    workspace_root=effective_ws,
                    repair_attempts=rep_count,
                    friction_info=session_res.friction_info,
                    error_traces=evidence["error_traces"],
                    modified_files=evidence["modified_files"],
                    final_patch=evidence["final_patch"],
                )
            except Exception as e:
                logger.warning("Agent loop friction reflection failed: %s", e)

        # Wire promotion checks into agent loop task completion (Plan 33-03 Task 1)
        if session_res.success:
            try:
                lifecycle = getattr(self.memory, "lifecycle_mgr", None)
                if lifecycle is None:
                    from harness_core.cognition.memory import MemoryLifecycleManager

                    lifecycle = MemoryLifecycleManager(workspace_root=effective_ws)
                if lifecycle and hasattr(lifecycle, "check_promotions"):
                    candidates = lifecycle.check_promotions()
                    for cand in candidates:
                        lifecycle.promote_entry(cand["id"], target=_promotion_target_for(cand))
            except Exception as e:
                logger.warning("Agent loop memory promotion check failed: %s", e)

        return {
            "success": session_res.success,
            "final_answer": session_res.final_answer,
            "turns_count": session_res.total_turns,
            "termination_reason": session_res.termination_reason,
            "turns": session_res.turns,
            "task_id": active_task_id,
            "compaction_result": session_res.compaction_result,
            "friction_info": session_res.friction_info,
        }

    def submit_and_run(
        self,
        req: TaskSubmitRequest,
        auto_execute: bool = True,
        on_submitted: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        task = self.ledger.submit_task(req)
        if on_submitted is not None:
            on_submitted(task)
        if task.get("task_id"):
            try:
                from harness_core.storage.project_registry import ProjectRegistry

                ProjectRegistry().record_task_submission(task.get("project_id") or req.project_id or "default")
            except Exception:
                pass
        if task["status"] != TaskState.SUBMITTED.value:
            return task
        task_id = task["task_id"]

        # Policy validation check (FR-003)
        if not req.goal or not req.goal.strip():
            return self.ledger.transition_task(
                task_id,
                TaskState.REJECTED,
                reason_code="EMPTY_GOAL",
                terminal_reason="Task goal cannot be empty",
            )

        constraints = task.get("constraints") or {}
        if constraints.get("disallowed_policy"):
            return self.ledger.transition_task(
                task_id,
                TaskState.REJECTED,
                reason_code="POLICY_VIOLATION",
                terminal_reason="Task violates configured security policy",
            )

        # Verify pinned skill integrity via SkillSpector if task invokes a skill (FR-039b, FR-039e)
        skill_id = constraints.get("skill_id")
        if skill_id:
            try:
                self.scanner.verify_skill_runtime_integrity(skill_id)
            except Exception as exc:
                return self.ledger.transition_task(
                    task_id,
                    TaskState.REJECTED,
                    reason_code="SKILLSPECTOR_BLOCK",
                    terminal_reason=str(exc),
                )

        self.ledger.transition_task(task_id, TaskState.VALIDATING, reason_code="POLICY_VALIDATED")
        self.ledger.transition_task(task_id, TaskState.QUEUED, reason_code="ENQUEUED")

        if auto_execute:
            return self.execute_task(task_id)
        return self.ledger.get_task(task_id)  # type: ignore[return-value]

    @staticmethod
    def _check_execution_fence(fence_check: Callable[[], bool] | None) -> None:
        if fence_check and fence_check():
            raise ConcurrencyFenceError("Worker execution fenced; attempt must stop")

    def execute_task(
        self,
        task_id: str,
        worker_id: str | None = None,
        lease_info: dict[str, Any] | None = None,
        fence_check: Callable[[], bool] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._check_execution_fence(fence_check)
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")
        if str(task.get("status")) == TaskState.CANCELED.value:
            # Cancellation is idempotent: replaying it never re-enters the task.
            return task
        if self.is_cancel_requested(task_id):
            return self._finalize_canceled(task_id, attempt_id=None)
        if self._is_terminal_status(task.get("status")):
            raise TerminalTaskReentryError(
                f"Task {task_id} is {task['status']} and will not be executed again; "
                "submit a new task instead."
            )

        wrk = worker_id or self.default_worker_id
        constraints = task.get("constraints") or {}
        source_ws = Path(constraints.get("workspace_root") or self.default_workspace).resolve()
        source_ws.mkdir(parents=True, exist_ok=True)

        # Fast-Path Express Lane (FR-001a): bypasses DAG planning ceremony for R0/R1 tasks
        try:
            if task["execution_mode"] == "react_loop":
                res = self.run_agent_loop(
                    goal=str(task.get("goal") or ""),
                    workspace_root=source_ws,
                    task_id=task_id,
                    mode=str(task.get("mode") or "agent"),
                    stream_callback=kwargs.get("stream_callback"),
                    tool_callback=kwargs.get("tool_callback"),
                    title_callback=kwargs.get("title_callback"),
                    conversation_history=constraints.get("conversation_history") or [],
                    conversation_id=constraints.get("conversation_id"),
                    surface=str(constraints.get("surface") or "tui"),
                )
                db_task = self.ledger.get_task(task_id) if hasattr(self.ledger, "get_task") else None
                if db_task:
                    if not db_task.get("deliverable") and res.get("final_answer"):
                        db_task["deliverable"] = res["final_answer"]
                    return db_task
                return {
                    "task_id": task_id,
                    "status": "SUCCEEDED" if res.get("success") else "FAILED",
                    "deliverable": res.get("final_answer", ""),
                    "final_answer": res.get("final_answer", ""),
                    "terminal_reason": res.get("termination_reason", ""),
                }

            if task["execution_mode"] == "fast_path":
                return self._execute_fast_path(
                    task, source_ws, wrk, lease_info=lease_info, fence_check=fence_check, **kwargs,
                )

            return self._execute_standard_dag(task, source_ws, wrk, lease_info=lease_info, fence_check=fence_check)
        except ConcurrencyFenceError:
            # A preempted attempt abandons its CoW workspace. Release the mount/dir so the
            # workspace root can be reclaimed; a live Linux overlay mount otherwise leaks and
            # blocks removal of the attempt directory.
            self._release_fenced_workspace(task_id)
            raise

    def _release_fenced_workspace(self, task_id: str) -> None:
        try:
            attempts = self.ledger.list_attempts(task_id)
            ws_path = attempts[-1].get("workspace_path") if attempts else None
            if ws_path:
                self.cow.release_workspace(ws_path)
        except Exception as e:
            logger.warning("Failed to release fenced workspace for %s: %s", task_id, e)

    def _execute_fast_path(
        self,
        task: dict[str, Any],
        source_ws: Path,
        worker_id: str,
        lease_info: dict[str, Any] | None = None,
        fence_check: Callable[[], bool] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._check_execution_fence(fence_check)
        task_id = task["task_id"]
        base_tree_sha = ""
        try:
            head_cmd = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=source_ws,
                capture_output=True,
                text=True,
                timeout=1,
            )
            if head_cmd.returncode == 0:
                base_tree_sha = head_cmd.stdout.strip()
        except Exception:
            pass
        if not base_tree_sha:
            base_tree_sha = self.cow.compute_tree_sha(source_ws)
        if lease_info is None:
            lease_info = self.ledger.acquire_lease_and_attempt(
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=str(source_ws),
            )
        attempt_id = lease_info["attempt_id"]
        fencing_token = lease_info["fencing_token"]

        self.ledger.transition_task(
            task_id,
            TaskState.RUNNING,
            reason_code="FAST_PATH_BYPASS",
            attempt_id=attempt_id,
            workspace_tree_sha=base_tree_sha,
            fencing_token=fencing_token,
            payload={"lane": "R0_R1_FAST_PATH"},
        )
        self._notify_team_state(task_id, TaskState.RUNNING.value)

        goal = (task.get("goal") or "").strip()
        requested_steps = (task.get("constraints") or {}).get("requested_steps")
        steps = requested_steps if requested_steps is not None else []

        conv_history = (task.get("constraints") or {}).get("conversation_history") or []
        history_block = format_conversation_history(conv_history)

        tool_results: list[dict[str, Any]] = []
        tool_cb = kwargs.get("tool_callback")
        try:
            for idx, st in enumerate(steps, start=1):
                self._check_execution_fence(fence_check)
                if self.is_cancel_requested(task_id):
                    return self._finalize_canceled(task_id, attempt_id)
                tid = st["tool_id"]
                t0 = time.time()
                if tool_cb:
                    tool_cb("start", tid, st.get("args", {}))
                try:
                    inv_res = self.gateway.invoke(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=st.get("step_id", f"fp_{idx}"),
                        sequence_in_step=idx,
                        tool_id=tid,
                        args=st.get("args", {}),
                        workspace_dir=source_ws,
                        fencing_token=fencing_token,
                    )
                    self._check_execution_fence(fence_check)
                except (PolicyBlockedError, ApprovalRequiredInterrupt, ConcurrencyFenceError):
                    # Operator-facing policy outcomes are reported by the
                    # approval flow, not as a tool diagnostic.
                    raise
                except Exception as exc:
                    if tool_cb:
                        tool_cb("error", tid, {"ok": False, "error": str(exc)}, int((time.time() - t0) * 1000))
                    raise
                dur_ms = int((time.time() - t0) * 1000)
                if tool_cb:
                    failed = isinstance(inv_res, dict) and inv_res.get("ok") is False
                    tool_cb("error" if failed else "complete", tid, inv_res, dur_ms)
                tool_results.append({
                    "step_id": st.get("step_id", f"fp_{idx}"),
                    "tool_id": tid,
                    "result": inv_res,
                })
        except PolicyBlockedError as exc:
            self._check_execution_fence(fence_check)
            self.ledger.update_attempt(attempt_id, status="FAILED", failure_class="POLICY_BLOCKED")
            self._notify_team_state(task_id, TaskState.FAILED.value)
            return self.ledger.transition_task(
                task_id,
                TaskState.FAILED,
                reason_code="FAST_PATH_POLICY_BLOCKED",
                attempt_id=attempt_id,
                fencing_token=fencing_token,
                terminal_reason=str(exc),
            )

        # Build full 5-slot system prompt via PromptBuilder for prefix-cache stability and persona grounding
        system_directive = None
        if hasattr(self, "prompt_builder") and self.prompt_builder is not None:
            try:
                surface = str((task.get("constraints") or {}).get("surface") or "tui")
                system_directive = self.prompt_builder.build_system_prompt(
                    workspace_root=source_ws,
                    mode=str(task.get("mode") or "agent"),
                    session_id=self._snapshot_session_id(task, task_id),
                    surface=surface,
                    include_tools=False,
                )
            except Exception as pb_exc:
                logger.debug("Fast-path system prompt build failed: %s", pb_exc)

        # Synthesize model response using active LLM / router if available
        synthesized_text = ""
        self._check_execution_fence(fence_check)
        if self.is_cancel_requested(task_id):
            return self._finalize_canceled(task_id, attempt_id)
        if hasattr(self, "router") and self.router is not None:
            is_testing = os.getenv("HEX_TESTING") == "1"
            cloud_p = getattr(self.router, "cloud_provider", None)
            is_unmocked_cloud = (
                is_testing
                and cloud_p is not None
                and not getattr(cloud_p, "_is_mock", False)
                and not hasattr(cloud_p, "mock_calls")
                and getattr(cloud_p, "http_transport", None) is None
                and not hasattr(self.router.execute_routed_request, "mock_calls")
            )

            if is_unmocked_cloud:
                synthesized_text = f"Synthesized response for: {goal}"
                raw_cb = kwargs.get("stream_callback")
                if raw_cb is not None:
                    raw_cb(synthesized_text)
            else:
                try:
                    if not steps:
                        prompt = (
                            f"{history_block}"
                            f"User Request: {goal}\n\n"
                            "Respond directly, helpfully, and authoritatively as HEX."
                        )
                    else:
                        findings_blocks = []
                        for tr in tool_results:
                            tid = tr["tool_id"]
                            r_dict = tr.get("result") or {}
                            if isinstance(r_dict, dict):
                                clean_dict = {k: v for k, v in r_dict.items() if not k.startswith("_")}
                            else:
                                clean_dict = r_dict
                            findings_blocks.append(f"Tool `{tid}` output:\n{json.dumps(clean_dict, default=str)[:3000]}")

                        context_str = "\n\n".join(findings_blocks)
                        prompt = (
                            f"{history_block}"
                            f"User Request / Goal: {goal}\n\n"
                            f"Workspace Context & Findings:\n{context_str}\n\n"
                            "Synthesize a direct, helpful, and concise response to the user's prompt based on the workspace findings."
                        )
                    raw_cb = kwargs.get("stream_callback")
                    scrubber = None
                    scrubbed_cb = raw_cb
                    if raw_cb is not None:
                        from harness_core.cognition.memory import StreamingContextScrubber
                        scrubber = StreamingContextScrubber()
                        def scrubbed_cb(chunk: str) -> None:
                            cleaned = scrubber.feed(chunk)
                            if cleaned:
                                raw_cb(cleaned)
                    decision, model_resp = self.router.execute_routed_request(
                        prompt=prompt,
                        task_class="synthesis",
                        risk_class="R2",
                        budget_remaining=1.0,
                        workspace_dir=source_ws,
                        max_tokens=4096,
                        stream_callback=scrubbed_cb,
                        system_prompt=system_directive,
                        enable_prompt_caching=True,
                    )
                    if scrubber is not None and raw_cb is not None:
                        rem = scrubber.flush()
                        if rem:
                            raw_cb(rem)
                    if model_resp and getattr(model_resp, "text", None):
                        from harness_core.cognition.memory import sanitize_context
                        synthesized_text = sanitize_context(model_resp.text).strip()
                except ConcurrencyFenceError:
                    raise
                except Exception as synth_exc:
                    synthesized_text = f"I completed task execution, but encountered an error synthesizing the response: {synth_exc}"

        self._check_execution_fence(fence_check)
        self.ledger.transition_task(
            task_id,
            TaskState.VERIFYING,
            reason_code="FAST_PATH_VERIFY",
            attempt_id=attempt_id,
            fencing_token=fencing_token,
        )
        verification = self.proof_service.run_verification_and_build_proof(
            task_id=task_id,
            attempt_id=attempt_id,
            base_snapshot_path=source_ws,
            workspace_dir=source_ws,
            modified_files=[],
            run_tests=False,
            authority_check=lambda: self._check_execution_fence(fence_check),
        )
        self._check_execution_fence(fence_check)
        self.ledger.update_attempt(
            attempt_id,
            status="SUCCEEDED",
            head_tree_sha=base_tree_sha,
        )
        if synthesized_text and hasattr(self.ledger, "conn"):
            try:
                with self.ledger._lock:
                    self.ledger.conn.execute(
                        "UPDATE tasks SET deliverable = ? WHERE task_id = ?",
                        (synthesized_text, task_id),
                    )
                    self.ledger.conn.commit()
            except Exception:
                pass

        self._check_execution_fence(fence_check)
        completed = self.ledger.transition_task(
            task_id,
            TaskState.SUCCEEDED,
            reason_code="FAST_PATH_VERIFIED",
            attempt_id=attempt_id,
            workspace_tree_sha=base_tree_sha,
            fencing_token=fencing_token,
            payload={"result": synthesized_text} if synthesized_text else {},
        )
        self._notify_team_state(task_id, TaskState.SUCCEEDED.value)
        self._commit_verified_team_turn(
            task_id=task_id,
            attempt_id=attempt_id,
            workspace_dir=source_ws,
            base_snapshot_path=source_ws,
            proof=verification["proof"],
        )
        return completed

    def generate_repair_patch(
        self,
        task_id: str,
        attempt_ws: Path,
        failure_digest: str,
        blast_report: Any,
        modified_files: list[str],
    ) -> list[dict[str, Any]]:
        """Generates concrete repair patch operations using model router or injected generator."""
        if self.repair_patch_generator is not None:
            try:
                return self.repair_patch_generator(
                    task_id=task_id,
                    attempt_ws=attempt_ws,
                    failure_digest=failure_digest,
                    blast_report=blast_report,
                    modified_files=modified_files,
                )
            except TypeError:
                try:
                    return self.repair_patch_generator(
                        task_id, attempt_ws, failure_digest, blast_report, modified_files
                    )
                except TypeError:
                    return self.repair_patch_generator(failure_digest)

        # Formulate repair prompt with failure context, blast radius, and surgical AST symbol slices
        blast_dict = blast_report.to_dict() if hasattr(blast_report, "to_dict") else {}
        mod_syms = list(blast_dict.get("modified_symbols") or [])
        impacted_symbols = mod_syms + list(blast_dict.get("hop1_dependents") or [])
        blast_warning = blast_dict.get("warning_message", "No AST blast warnings")

        # Identify target files from modified_files and failure_digest
        target_files = list(modified_files)
        for match in re.findall(r"([\w./\-]+\.(?:py|ts|tsx|js|jsx|go|rs))", failure_digest):
            clean_p = match.strip("'\"")
            if clean_p not in target_files:
                target_files.append(clean_p)

        # Use Graphify surgical symbol slicing instead of dumping whole files
        if hasattr(self.graphify, "extract_surgical_context"):
            surgical = self.graphify.extract_surgical_context(
                attempt_ws,
                target_files,
                target_symbols=mod_syms,
                failure_digest=failure_digest,
            )
            code_context_str = surgical["context_text"]
        else:
            file_contexts: list[str] = []
            for file_rel in target_files:
                file_path = attempt_ws / file_rel
                if file_path.is_file():
                    try:
                        file_contexts.append(f"--- File: {file_rel} ---\n{file_path.read_text(encoding='utf-8')}")
                    except Exception:
                        pass
            code_context_str = "\n\n".join(file_contexts) if file_contexts else "No existing code files found."

        arch_summary = ""
        if hasattr(self.graphify, "analyze_architecture"):
            try:
                arch_summary = self.graphify.analyze_architecture(attempt_ws, top_n=5).get("compact_summary", "")
            except Exception:
                arch_summary = ""

        task = self.ledger.get_task(task_id) or {}
        proj_id = task.get("project_id") or "default"
        domain = task.get("domain") or task.get("constraints", {}).get("domain") or "general"
        domain_lessons_ctx = self.retrieve_domain_experience(domain)
        memory_lessons_ctx = ""
        if hasattr(self.memory, "retrieve_graphify_lessons_context"):
            try:
                memory_lessons_ctx = self.memory.retrieve_graphify_lessons_context(
                    project_id=proj_id,
                    query=task.get("goal", ""),
                    target_symbols=mod_syms + target_files,
                    workspace_dir=attempt_ws,
                )
            except Exception:
                memory_lessons_ctx = ""

        # Ordered stable -> context -> volatile tiers for prompt prefix caching.
        repair_instructions = (
            "A verification test failed during execution. Fix the failing code with the shortest, most minimal patch.\n"
            "Follow pragmatic discipline: root-cause fix, no unrequested abstractions, zero boilerplate, deletion over addition.\n"
            "Instructions:\n"
            "Provide the repair patch as a JSON list of file write operations:\n"
            "```json\n"
            '[\n  {"tool_id": "write_file", "args": {"path": "<relative_path>", "content": "<file_content>"}}\n]\n'
            "```\n"
            "Provide only valid code in the content."
        )
        # Ground repair in the resolved SOUL persona + frozen memory from the REAL source workspace (B58): the CoW attempt clone excludes .hex.
        persona_grounding = ""
        if hasattr(self, "prompt_builder") and self.prompt_builder is not None:
            try:
                source_ws = Path(
                    (task.get("constraints") or {}).get("workspace_root") or self.default_workspace
                ).resolve()
                surface = str((task.get("constraints") or {}).get("surface") or "tui")
                persona_grounding = self.prompt_builder.build_system_prompt(
                    workspace_root=source_ws,
                    mode=str(task.get("mode") or "agent"),
                    session_id=self._snapshot_session_id(task, task_id),
                    surface=surface,
                ).strip()
            except Exception as pb_exc:
                logger.debug("Repair persona grounding failed: %s", pb_exc)
        if persona_grounding:
            stable_system_prompt = f"{persona_grounding}\n\n[Repair Task]\n{repair_instructions}"
        else:
            # Identity still resolves from the workspace soul even without a prompt builder (B64).
            fallback_ws = Path(
                (task.get("constraints") or {}).get("workspace_root") or self.default_workspace
            )
            fallback_identity = DEFAULT_SOUL_NAME
            try:
                fallback_identity = self.soul_manager.get_active_name(
                    workspace_root=fallback_ws.resolve()
                )
            except Exception as id_exc:
                logger.debug("Repair fallback identity resolution failed: %s", id_exc)
            stable_system_prompt = (
                f"You are {fallback_identity}, an autonomous AI agent and pairing partner.\n"
                + repair_instructions
            )
        cacheable_context_prefix = (
            (f"{arch_summary}\n\n" if arch_summary else "")
            + (f"{domain_lessons_ctx}\n\n" if domain_lessons_ctx else "")
            + (f"{memory_lessons_ctx}\n\n" if memory_lessons_ctx else "")
            + f"[AST Blast Radius Report]\nWarning: {blast_warning}\nImpacted Symbols: {impacted_symbols}\n\n"
            + f"[Surgical Source Code Context]\n{code_context_str}"
        )
        # Inject matching negative constraints ([AVOID]) into volatile prompt without mutating system prefix
        guardrail_lines: list[str] = []
        try:
            from harness_core.cognition.memory import GuardrailsManager
            gm = GuardrailsManager(workspace_root=attempt_ws)
            all_rules = gm.list_guardrails()
            tokens = {Path(f).name for f in target_files if f} | set(mod_syms)
            for rule in all_rules:
                if not tokens or any(tok in rule for tok in tokens):
                    guardrail_lines.append(rule)
        except Exception:
            pass
        guardrail_block = (
            "[Negative Constraints - DO NOT Repeat]\n" + "\n".join(guardrail_lines[:8]) + "\n\n"
            if guardrail_lines
            else ""
        )
        volatile_failure_prompt = f"{guardrail_block}[Failure Digest]\n{failure_digest}"
        budget_dict = task.get("budget") or {}
        task_budget = TaskBudget.from_dict(budget_dict)

        decision, model_response = self.router.execute_routed_request(
            prompt=volatile_failure_prompt,
            system_prompt=stable_system_prompt,
            cacheable_prefix=cacheable_context_prefix,
            enable_prompt_caching=True,
            task_class="repair",
            risk_class="R2",
            budget=task_budget,
        )

        response_text = model_response.text.strip()
        return self._parse_patch_operations(response_text, target_files)

    def _parse_patch_operations(self, text: str, fallback_files: list[str]) -> list[dict[str, Any]]:
        """Parses model response into concrete write_file tool operations."""
        json_matches = re.findall(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
        candidates = json_matches if json_matches else [text]

        for cand in candidates:
            cand = cand.strip()
            start_bracket = cand.find("[")
            end_bracket = cand.rfind("]")
            if start_bracket != -1 and end_bracket > start_bracket:
                cand_sub = cand[start_bracket : end_bracket + 1]
                try:
                    parsed = json.loads(cand_sub)
                    if isinstance(parsed, list) and parsed:
                        ops = []
                        for item in parsed:
                            if isinstance(item, dict):
                                if "tool_id" in item and "args" in item:
                                    ops.append(item)
                                elif "path" in item:
                                    ops.append({
                                        "tool_id": item.get("tool_id", "write_file"),
                                        "args": {
                                            "path": item["path"],
                                            "content": item.get("content", ""),
                                        },
                                    })
                        if ops:
                            return ops
                except json.JSONDecodeError:
                    pass

        py_matches = re.findall(r"```(?:python)?\s*(.*?)\s*```", text, re.DOTALL)
        if py_matches and fallback_files:
            return [{
                "tool_id": "write_file",
                "args": {
                    "path": fallback_files[0],
                    "content": py_matches[0],
                },
            }]

        return []

    def replan_dag(
        self,
        task_id: str,
        current_plan: dict[str, Any],
        mutated_step_id: str,
        actual_modified_files: list[str],
        attempt_ws: Path | str,
        *,
        completed_step_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Dynamically replans active DAG and selectively invalidates downstream dependent steps (FR-012b).

        1. Analyzes downstream reachability from mutated_step_id and file overlaps.
        2. Selectively invalidates downstream steps while preserving independent completed steps.
        3. Pins newly impacted tests discovered by Active Graphify to blast_radius_checks.
        4. Saves monotonically incremented plan revision and logs hash-chained PLAN_REVISED event.
        """
        attempt_ws_path = Path(attempt_ws)
        raw_dag = current_plan.get("dag") or current_plan.get("steps") or []
        dag_nodes: list[dict[str, Any]] = [
            n.to_dict() if hasattr(n, "to_dict") else dict(n)
            for n in raw_dag
        ]

        # 1. Construct directed child adjacency graph: parent_step -> list of dependent_steps
        children_map: dict[str, list[str]] = collections.defaultdict(list)
        for node in dag_nodes:
            sid = node.get("step_id")
            for dep in node.get("depends_on") or []:
                children_map[dep].append(sid)

        # 2. Downstream reachability traversal (BFS) from mutated_step_id
        downstream_ids: set[str] = set()
        queue: collections.deque[str] = collections.deque(children_map.get(mutated_step_id, []))
        while queue:
            curr = queue.popleft()
            if curr not in downstream_ids:
                downstream_ids.add(curr)
                for child in children_map.get(curr, []):
                    if child not in downstream_ids:
                        queue.append(child)

        # 3. Dynamic Blast-Radius Test Pinning via Active Graphify
        impacted_tests: list[str] = []
        if attempt_ws_path.is_dir() and actual_modified_files:
            try:
                blast_report = self.graphify.compute_blast_radius(attempt_ws_path, actual_modified_files)
                impacted_tests = list(blast_report.impacted_tests or [])
            except Exception:
                pass

        # Check if any step's input files, targets, or side effects overlap with actual_modified_files or impacted_tests
        norm_modified = {p.replace("\\", "/").lstrip("./") for p in actual_modified_files}
        norm_tests = {p.replace("\\", "/").lstrip("./") for p in impacted_tests}

        directly_affected: set[str] = set()
        for node in dag_nodes:
            sid = node.get("step_id")
            if not sid or sid == mutated_step_id:
                continue
            step_files: set[str] = set()
            args = node.get("args") or {}
            for k in ("path", "target", "file", "filename"):
                if k in args and isinstance(args[k], str):
                    step_files.add(args[k].replace("\\", "/").lstrip("./"))
            for k in ("targets", "inputs", "files", "side_effects"):
                val = args.get(k) or node.get(k)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            step_files.add(item.replace("\\", "/").lstrip("./"))
            if (step_files & norm_modified) or (step_files & norm_tests):
                directly_affected.add(sid)

        for aff_id in directly_affected:
            if aff_id not in downstream_ids:
                downstream_ids.add(aff_id)
                q: collections.deque[str] = collections.deque(children_map.get(aff_id, []))
                while q:
                    curr = q.popleft()
                    if curr not in downstream_ids:
                        downstream_ids.add(curr)
                        for child in children_map.get(curr, []):
                            if child not in downstream_ids:
                                q.append(child)

        # 4. Selective Invalidation:
        # Mark downstream steps as INVALIDATED and remove from completed_step_ids;
        # Preserve independent completed steps as COMPLETED.
        if completed_step_ids is None:
            completed_set = {
                n.get("step_id") for n in dag_nodes if n.get("status") == "COMPLETED"
            }
            completed_set.add(mutated_step_id)
        else:
            completed_set = completed_step_ids
            completed_set.add(mutated_step_id)

        for node in dag_nodes:
            sid = node.get("step_id")
            if sid in downstream_ids:
                node["status"] = "INVALIDATED"
                completed_set.discard(sid)
            elif sid in completed_set or sid == mutated_step_id or node.get("status") == "COMPLETED":
                node["status"] = "COMPLETED"
                completed_set.add(sid)
            else:
                node["status"] = node.get("status", "PENDING")

        preserved_ids = sorted(completed_set - downstream_ids)

        # 5. Merge blast radius test checks
        existing_checks = list(current_plan.get("blast_radius_checks") or [])
        combined_checks = sorted(set(existing_checks) | set(impacted_tests))

        # 6. Save monotonic plan revision
        new_plan = self.ledger.save_plan(
            task_id,
            dag_nodes,
            blast_radius_checks=combined_checks,
            rationale=f"Dynamic replan triggered by step {mutated_step_id}",
        )

        # 7. Record hash-chained PLAN_REVISED task event
        tree_sha = None
        if attempt_ws_path.is_dir():
            try:
                tree_sha = self.cow.compute_tree_sha(attempt_ws_path)
            except Exception:
                pass

        self.ledger.record_event(
            task_id,
            event_type="PLAN_REVISED",
            reason_code="SELECTIVE_SUBGRAPH_INVALIDATION",
            workspace_tree_sha=tree_sha,
            payload={
                "mutated_step_id": mutated_step_id,
                "invalidated_step_ids": sorted(downstream_ids),
                "preserved_step_ids": sorted(preserved_ids),
                "pinned_blast_radius_tests": combined_checks,
                "new_revision": new_plan["revision"],
            },
        )

        return new_plan

    def _notify_team_state(self, task_id: str, task_state: str) -> None:
        """Publish a bounded peer-state activity for real task transitions.

        Fire-and-forget: team presence must never break local execution.
        """
        if self.team_presence_hook is None:
            return
        try:
            self.team_presence_hook(task_id, task_state)
        except Exception as exc:
            logger.debug("Team presence hook skipped state %s: %s", task_state, exc)

    def _commit_verified_team_turn(
        self,
        *,
        task_id: str,
        attempt_id: str,
        workspace_dir: Path | str,
        base_snapshot_path: Path | str,
        proof: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        if self.team_turn_hook is None:
            return None
        from cloud.team_outbox import VerifiedTeamTurn

        try:
            return self.team_turn_hook(
                VerifiedTeamTurn(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    workspace_dir=workspace_dir,
                    base_snapshot_path=base_snapshot_path,
                    proof=proof,
                )
            )
        except Exception as exc:
            logger.warning("Verified team turn was not delivered (%s)", type(exc).__name__)
            return {"status": "queued", "error_type": type(exc).__name__}

    def export_workspace_delta(self, task_id: str, attempt_ws: Path | str) -> dict[str, Any]:
        """Exports workspace delta into a deterministic CAS tar.gz archive and records artifact in ledger."""
        ws_path = Path(attempt_ws).resolve()
        tree_sha = self.cow.compute_tree_sha(ws_path)
        cas_dir = self.data_dir / "cas"
        cas_dir.mkdir(parents=True, exist_ok=True)
        tmp_archive = cas_dir / f"tmp_{uuid.uuid4().hex}.tar.gz"
        archive_sha = self.cow.export_delta_archive(ws_path, tmp_archive)
        dest_archive = cas_dir / f"{archive_sha}.tar.gz"
        if dest_archive.exists():
            tmp_archive.unlink(missing_ok=True)
        else:
            tmp_archive.rename(dest_archive)

        artifact = self.ledger.record_artifact(
            task_id=task_id,
            kind="cow_delta_archive",
            uri=str(dest_archive),
            sha256=archive_sha,
            size_bytes=dest_archive.stat().st_size,
            media_type="application/gzip",
            sensitivity="internal",
        )
        now = utcnow_iso()
        with self.ledger._lock:
            if self.ledger.backend_type == "postgres":
                self.ledger._run_sync(
                    self.ledger._execute_pg,
                    "UPDATE tasks SET active_workspace_tree_sha = $1, updated_at = $2 WHERE task_id = $3",
                    tree_sha,
                    now,
                    task_id,
                )
            else:
                self.ledger.conn.execute(
                    "UPDATE tasks SET active_workspace_tree_sha = ?, updated_at = ? WHERE task_id = ?",
                    (tree_sha, now, task_id),
                )
                self.ledger.conn.commit()

        return {
            "artifact": artifact,
            "artifact_id": artifact["artifact_id"],
            "archive_path": str(dest_archive),
            "archive_sha": archive_sha,
            "workspace_tree_sha": tree_sha,
        }

    def reconstruct_workspace_from_delta(self, task_id: str, target_ws: Path | str) -> str:
        """Reconstructs workspace directory from the latest CAS delta archive and verifies Merkle tree SHA."""
        target_path = Path(target_ws).resolve()
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")

        artifacts = [a for a in self.ledger.list_artifacts(task_id) if a.get("kind") == "cow_delta_archive"]
        if not artifacts:
            chk = self.ledger.get_latest_checkpoint(task_id)
            if chk and chk.get("artifact_uri") and Path(chk["artifact_uri"]).is_file():
                archive_path = Path(chk["artifact_uri"]).resolve()
            else:
                raise FileNotFoundError(f"No CoW delta archive artifact found for task {task_id}")
        else:
            archive_path = Path(artifacts[-1]["uri"]).resolve()

        if not archive_path.is_file():
            raise FileNotFoundError(f"CoW delta archive file missing on disk: {archive_path}")

        reconstructed_sha = self.cow.import_delta_archive(
            archive_path, target_path, expected_tree_sha=task.get("active_workspace_tree_sha")
        )
        return reconstructed_sha

    def _run_compiler_preflight(self, attempt_ws: Path, modified_files: list[str]) -> dict[str, Any]:
        """Runs pre-flight compiler diagnostics on modified files to fail fast on syntax/type errors."""
        if not modified_files or self.lsp_manager is None:
            return {"passed": True, "error_count": 0, "errors": []}

        # Ensure manager's workspace_root matches attempt_ws
        if self.lsp_manager.workspace_root is None or self.lsp_manager.workspace_root != attempt_ws:
            self.lsp_manager.workspace_root = Path(attempt_ws).resolve()

        resolved_files: list[Path] = []
        for mf in modified_files:
            file_p = (attempt_ws / mf).resolve() if not Path(mf).is_absolute() else Path(mf).resolve()
            if not file_p.is_file():
                continue
            spec = self.lsp_manager.registry.find_server_for_file(
                file_p,
                workspace_root=attempt_ws,
                require_installed=True,
            )
            if not spec:
                continue
            resolved_files.append(file_p)
            try:
                content = file_p.read_text(encoding="utf-8", errors="replace")
                self.lsp_manager.sync_file(file_p, text=content, auto_start=True)
            except Exception as exc:
                logger.debug("LSP sync_file failed for %s: %s", file_p, exc)

        if not resolved_files:
            return {"passed": True, "error_count": 0, "errors": []}

        # Poll diagnostics for modified files with bounded timeout (up to 1.5s)
        all_errors: list[Any] = []
        start_time = time.time()
        timeout = 1.5
        time.sleep(0.05)

        while time.time() - start_time < timeout:
            current_errors = []
            for rf in resolved_files:
                diags = self.lsp_manager.get_diagnostics(file_path=rf, severity="error")
                for d in diags:
                    if d.severity == 1 or getattr(d, "severity_name", "") == "ERROR":
                        current_errors.append(d)
            if current_errors:
                all_errors = current_errors
                break
            time.sleep(0.05)

        if not all_errors:
            diags = self.lsp_manager.get_diagnostics(severity="error")
            target_str_set = {str(rf.resolve()) for rf in resolved_files}
            all_errors = [
                d for d in diags
                if (d.severity == 1 or getattr(d, "severity_name", "") == "ERROR") and (
                    str(Path(d.file_path).resolve()) in target_str_set
                    or any(str(rf).endswith(d.file_path) or d.file_path.endswith(str(rf)) for rf in resolved_files)
                )
            ]

        if all_errors:
            summary_lines = []
            for err in all_errors:
                rel_f = str(getattr(err, "file_path", ""))
                try:
                    rel_f = str(Path(rel_f).relative_to(attempt_ws))
                except Exception:
                    pass
                line = getattr(err, "line", 0) + 1
                col = getattr(err, "character", 0) + 1
                code_val = getattr(err, "code", None)
                code_str = f" {code_val}:" if code_val else ""
                summary_lines.append(f"[{rel_f}:{line}:{col}] [ERROR]{code_str} {err.message}")

            formatted_summary = "\n".join(summary_lines)
            return {
                "passed": False,
                "error_count": len(all_errors),
                "errors": all_errors,
                "summary": formatted_summary,
            }

        return {"passed": True, "error_count": 0, "errors": []}

    def _run_skill_verifications(
        self,
        task_id: str,
        attempt_id: str,
        attempt_ws: Path,
        modified_files: list[str],
        task: dict[str, Any],
        workspace_tree_sha: str,
    ) -> dict[str, Any]:
        """Runs deterministic skill verify: hooks for referenced or affected skills."""
        constraints = task.get("constraints") or {}
        metadata = task.get("metadata") or {}

        # 1. Collect candidate skill names / IDs from task references
        referenced_skill_names: set[str] = set()
        for source in (
            constraints.get("skills"),
            constraints.get("skill"),
            constraints.get("required_skills"),
            metadata.get("skills"),
            metadata.get("skill"),
            task.get("skill"),
            task.get("skills"),
        ):
            if isinstance(source, list):
                referenced_skill_names.update(str(s).strip() for s in source if s)
            elif isinstance(source, str) and source.strip():
                for s in re.split(r"[,;|\s]+", source.strip()):
                    if s.strip():
                        referenced_skill_names.add(s.strip())

        # 2. Collect candidate skill bundles from disk and ledger
        candidate_skills: list[dict[str, Any]] = []

        # From ledger active/pinned skills
        if self.ledger is not None:
            try:
                with self.ledger._lock:
                    rows = self.ledger.conn.execute(
                        "SELECT * FROM skills WHERE status IN ('active', 'pinned') ORDER BY created_at DESC"
                    ).fetchall()
                    for r in rows:
                        d = self.ledger._row_to_dict(r)
                        if d:
                            candidate_skills.append(d)
            except Exception:
                pass

        # Also look in workspace skill directories (.hex/skills, skills/custom)
        ws_skill_dirs = [
            attempt_ws / ".hex" / "skills",
            attempt_ws / "skills" / "custom",
            attempt_ws / "skills",
        ]
        seen_paths = {str(c.get("disk_path")) for c in candidate_skills if c.get("disk_path")}
        for base_d in ws_skill_dirs:
            if base_d.is_dir():
                for sub in base_d.iterdir():
                    if sub.is_dir() and (sub / "SKILL.md").is_file():
                        if str(sub) not in seen_paths:
                            candidate_skills.append({
                                "skill_id": f"skl_{sub.name.lower()}",
                                "name": sub.name,
                                "disk_path": str(sub),
                                "status": "active",
                            })
                            seen_paths.add(str(sub))

        # 3. Match candidate skills
        engine = SkillExecutionEngine(
            default_workspace_root=attempt_ws,
            ledger=self.ledger,
            scanner=self.scanner,
        )

        matched_skills: list[tuple[dict[str, Any], Any]] = []
        for cand in candidate_skills:
            disk_p = Path(cand["disk_path"]) if cand.get("disk_path") else None
            if not disk_p or not disk_p.exists():
                continue

            hook = engine.extract_verification_hook(disk_p)
            if hook is None:
                continue

            c_name = cand.get("name") or disk_p.name
            c_id = cand.get("skill_id") or ""

            # Check matching criteria:
            # - Explicitly referenced by name or id
            is_referenced = (
                c_name in referenced_skill_names
                or c_id in referenced_skill_names
                or any(r in c_name or r in c_id for r in referenced_skill_names)
            )

            # - AST invariant touches modified files
            ast_matched = False
            if hook.ast_invariant and modified_files:
                for mf in modified_files:
                    if mf in hook.ast_invariant or Path(mf).name in hook.ast_invariant:
                        ast_matched = True
                        break

            if is_referenced or ast_matched:
                matched_skills.append((cand, hook))

        if not matched_skills:
            return {"passed": True, "results": []}

        # 4. Execute verification hooks
        results: list[dict[str, Any]] = []
        for cand, hook in matched_skills:
            bundle_p = Path(cand["disk_path"])
            skill_name = cand.get("name") or bundle_p.name
            try:
                res = engine.run_skill_verification(
                    hook=hook,
                    workspace_root=attempt_ws,
                    skill_name=skill_name,
                    sandbox=self.sandbox,
                    skill_bundle_dir=bundle_p,
                    ledger=self.ledger,
                    scanner=self.scanner,
                )
            except SecurityError as sec_err:
                try:
                    self.ledger.record_event(
                        task_id=task_id,
                        event_type="SKILL_VERIFICATION_FAILED",
                        reason_code="SKILL_INTEGRITY_VIOLATION",
                        attempt_id=attempt_id,
                        workspace_tree_sha=workspace_tree_sha,
                        payload={
                            "skill_name": skill_name,
                            "error_message": str(sec_err),
                        },
                    )
                except Exception:
                    pass
                return {
                    "passed": False,
                    "failed_skill": skill_name,
                    "error_message": str(sec_err),
                    "result": {
                        "skill_name": skill_name,
                        "passed": False,
                        "error_message": str(sec_err),
                        "exit_code": -1,
                        "stdout": "",
                        "stderr": str(sec_err),
                    },
                }

            results.append(res.to_dict())

            if hook.must_pass and not res.passed:
                try:
                    self.ledger.record_event(
                        task_id=task_id,
                        event_type="SKILL_VERIFICATION_FAILED",
                        reason_code="SKILL_HOOK_FAILED",
                        attempt_id=attempt_id,
                        workspace_tree_sha=workspace_tree_sha,
                        payload={
                            "skill_name": res.skill_name,
                            "command": res.command,
                            "exit_code": res.exit_code,
                            "stdout": res.stdout[:4000],
                            "stderr": res.stderr[:4000],
                            "error_message": res.error_message,
                            "ast_invariant_passed": res.ast_invariant_passed,
                        },
                    )
                except Exception:
                    pass
                return {
                    "passed": False,
                    "failed_skill": res.skill_name,
                    "error_message": res.error_message or f"Hook failed with exit code {res.exit_code}",
                    "result": res.to_dict(),
                    "all_results": results,
                }

        return {"passed": True, "results": results}

    def _execute_standard_dag(
        self,
        task: dict[str, Any],
        source_ws: Path,
        worker_id: str,
        lease_info: dict[str, Any] | None = None,
        fence_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self._check_execution_fence(fence_check)
        task_id = task["task_id"]
        constraints = task.get("constraints") or {}

        attempt_ws = self.workspaces_root / f"ws_{task_id}_{len(self.ledger.list_attempts(task_id)) + 1}"
        latest_chk = self.ledger.get_latest_checkpoint(task_id)
        delta_artifacts = [a for a in self.ledger.list_artifacts(task_id) if a.get("kind") == "cow_delta_archive"]

        # Check if resuming from an existing CAS delta archive or valid local checkpoint (FR-012/FR-013)
        if delta_artifacts and Path(delta_artifacts[-1]["uri"]).is_file():
            latest_delta = delta_artifacts[-1]
            archive_path = Path(latest_delta["uri"]).resolve()
            expected_sha = task.get("active_workspace_tree_sha") or (latest_chk.get("workspace_tree_sha") if latest_chk else None)
            reconstructed_tree_sha = self.cow.import_delta_archive(
                archive_path, attempt_ws, expected_tree_sha=expected_sha
            )
            base_tree_sha = reconstructed_tree_sha
            base_snap = self.cow.create_snapshot(attempt_ws, label=f"reconstructed_{task_id}")
            base_snap_path = base_snap.snapshot_path
            completed_step_ids = set(latest_chk.get("completed_steps") or []) if latest_chk else set()
        elif latest_chk and Path(latest_chk["snapshot_path"]).is_dir():
            base_snap_path = Path(latest_chk["snapshot_path"])
            base_tree_sha = latest_chk["workspace_tree_sha"]
            completed_step_ids = set(latest_chk.get("completed_steps") or [])
            self.cow.clone_to_workspace(base_snap_path, attempt_ws)
        else:
            base_snap = self.cow.create_snapshot(source_ws, label=f"base_{task_id}")
            base_snap_path = base_snap.snapshot_path
            base_tree_sha = base_snap.workspace_tree_sha
            completed_step_ids = set()
            self.cow.clone_to_workspace(base_snap_path, attempt_ws)

        self._check_execution_fence(fence_check)
        # Auto-detect workspace recipe and inject into task context
        from harness_core.capabilities.recipes import detect_recipe
        detected_recipe = detect_recipe(attempt_ws)
        if detected_recipe and isinstance(task.get("context"), dict):
            task["context"]["recipe"] = detected_recipe.to_dict()

        # Create or reuse Plan DAG
        plan = self.ledger.get_latest_plan(task_id)
        if not plan:
            if task["status"] in (TaskState.QUEUED.value, TaskState.NEEDS_ATTENTION.value):
                self.ledger.transition_task(
                    task_id,
                    TaskState.PLANNING,
                    reason_code="BUILDING_DAG",
                    workspace_tree_sha=base_tree_sha,
                )
            req_steps = constraints.get("requested_steps") or [
                PlanNode(
                    step_id="step_1_inspect",
                    title="Inspect repository files",
                    tool_id="list_files",
                    args={},
                    risk_class="R0",
                ).to_dict(),
                PlanNode(
                    step_id="step_2_graph",
                    title="Build AST & call graph via Graphify",
                    tool_id="query_graphify",
                    args={},
                    depends_on=["step_1_inspect"],
                    risk_class="R1",
                ).to_dict(),
            ]
            self._check_execution_fence(fence_check)
            plan = self.ledger.save_plan(task_id, req_steps, rationale=f"DAG plan for: {task['goal']}")
            self.ledger.transition_task(
                task_id,
                TaskState.READY,
                reason_code="DAG_READY",
                workspace_tree_sha=base_tree_sha,
            )

        if lease_info is None:
            lease_info = self.ledger.acquire_lease_and_attempt(
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=str(attempt_ws),
            )
        attempt_id = lease_info["attempt_id"]
        fencing_token = lease_info["fencing_token"]

        cur_task = self.ledger.get_task(task_id)
        assert cur_task is not None
        if cur_task["status"] != TaskState.RUNNING.value:
            self.ledger.transition_task(
                task_id,
                TaskState.RUNNING,
                reason_code="WORKER_LEASE_CLAIMED",
                attempt_id=attempt_id,
                workspace_tree_sha=base_tree_sha,
                fencing_token=fencing_token,
            )

        dag_nodes: list[dict[str, Any]] = list(plan.get("dag") or [])
        for n in dag_nodes:
            if n.get("status") == "COMPLETED":
                completed_step_ids.add(n.get("step_id"))
            elif n.get("status") == "INVALIDATED":
                completed_step_ids.discard(n.get("step_id"))

        modified_files: list[str] = []
        replan_count = 0
        try:
            max_replans = max(0, int((task.get("constraints") or {}).get("max_replans", 20)))
        except (TypeError, ValueError):
            max_replans = 20

        try:
            while True:
                self._check_execution_fence(fence_check)
                if self.is_cancel_requested(task_id):
                    return self._finalize_canceled(task_id, attempt_id)
                # Find the next runnable node: not yet completed, with all depends_on completed
                runnable_node, unresolved_deps = select_runnable_step(
                    dag_nodes, completed_step_ids
                )

                if runnable_node is None:
                    pending = [n for n in dag_nodes if n.get("step_id") not in completed_step_ids]
                    if not pending:
                        break  # All nodes executed successfully
                    # B06: every remaining node has an unsatisfied dependency.
                    # Never run an out-of-order node; pause for attention.
                    attention_snap = self.cow.create_snapshot(
                        attempt_ws, label=f"{task_id}_dag_unsatisfied"
                    )
                    self.ledger.update_attempt(
                        attempt_id,
                        status="FAILED",
                        head_tree_sha=attention_snap.workspace_tree_sha,
                        failure_class="DAG_UNSATISFIED_DEPENDENCIES",
                    )
                    return self.ledger.transition_task(
                        task_id,
                        TaskState.NEEDS_ATTENTION,
                        reason_code="DAG_UNSATISFIED_DEPENDENCIES",
                        attempt_id=attempt_id,
                        workspace_tree_sha=attention_snap.workspace_tree_sha,
                        fencing_token=fencing_token,
                        terminal_reason=(
                            "DAG cannot make progress; unsatisfied dependencies: "
                            f"{unresolved_deps}"
                        ),
                        payload={"unresolved_dependencies": unresolved_deps},
                    )

                node = runnable_node
                step_id = node.get("step_id")

                step_modified_files: list[str] = []
                if "code_mode_ops" in node:
                    self.gateway.execute_code_mode_composition(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=step_id,
                        workspace_dir=attempt_ws,
                        operations=node["code_mode_ops"],
                        fencing_token=fencing_token,
                    )
                    for op in node["code_mode_ops"]:
                        if op.get("tool_id") == "write_file" and "path" in op.get("args", {}):
                            p = str(op["args"]["path"])
                            step_modified_files.append(p)
                            if p not in modified_files:
                                modified_files.append(p)
                else:
                    tool_id = node["tool_id"]
                    args = node.get("args", {})
                    self.gateway.invoke(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=step_id,
                        sequence_in_step=1,
                        tool_id=tool_id,
                        args=args,
                        workspace_dir=attempt_ws,
                        fencing_token=fencing_token,
                    )
                    if tool_id == "write_file" and "path" in args:
                        p = str(args["path"])
                        step_modified_files.append(p)
                        if p not in modified_files:
                            modified_files.append(p)

                self._check_execution_fence(fence_check)
                if "actual_modified_files" in node:
                    for f in node["actual_modified_files"]:
                        p = str(f)
                        if p not in step_modified_files:
                            step_modified_files.append(p)
                        if p not in modified_files:
                            modified_files.append(p)

                if node.get("simulate_crash_after_step"):
                    raise RuntimeError(f"Injected worker crash after step '{step_id}'")

                # Seal step checkpoint and CoW snapshot after each completed step
                completed_step_ids.add(step_id)
                node["status"] = "COMPLETED"

                # Check for unexpected side-effects
                declared = {
                    p.replace("\\", "/").lstrip("./")
                    for p in (node.get("side_effects") or [])
                }
                actual = {
                    p.replace("\\", "/").lstrip("./")
                    for p in step_modified_files
                }
                unexpected_side_effects = bool(actual - declared)
                explicit_replan = bool(node.get("trigger_replan") or node.get("args", {}).get("trigger_replan"))

                # Check if Active Graphify discovers new downstream tests/callers not yet pinned
                blast_new_callers = False
                if step_modified_files and attempt_ws.is_dir():
                    try:
                        b_rep = self.graphify.compute_blast_radius(attempt_ws, step_modified_files)
                        existing_pins = set(plan.get("blast_radius_checks") or [])
                        if set(b_rep.impacted_tests) - existing_pins:
                            blast_new_callers = True
                    except Exception:
                        pass

                self._check_execution_fence(fence_check)
                if unexpected_side_effects or explicit_replan or blast_new_callers:
                    if replan_count < max_replans:
                        replan_count += 1
                        plan = self.replan_dag(
                            task_id=task_id,
                            current_plan=plan,
                            mutated_step_id=step_id,
                            actual_modified_files=list(step_modified_files),
                            attempt_ws=attempt_ws,
                            completed_step_ids=completed_step_ids,
                        )
                        dag_nodes = list(plan.get("dag") or [])
                    else:
                        # B09: divergence persists after the replan budget is
                        # exhausted. Stop and hand the task back for attention
                        # instead of continuing to mutate unverified work.
                        budget_snap = self.cow.create_snapshot(
                            attempt_ws, label=f"{task_id}_replan_budget_exhausted"
                        )
                        self.ledger.update_attempt(
                            attempt_id,
                            status="FAILED",
                            head_tree_sha=budget_snap.workspace_tree_sha,
                            failure_class="REPLAN_BUDGET_EXHAUSTED",
                        )
                        return self.ledger.transition_task(
                            task_id,
                            TaskState.NEEDS_ATTENTION,
                            reason_code="REPLAN_BUDGET_EXHAUSTED",
                            attempt_id=attempt_id,
                            workspace_tree_sha=budget_snap.workspace_tree_sha,
                            fencing_token=fencing_token,
                            terminal_reason=(
                                f"Replan budget exhausted ({max_replans}) while divergence "
                                f"persisted after step '{step_id}'"
                            ),
                            payload={
                                "step_id": step_id,
                                "replan_count": replan_count,
                                "unexpected_side_effects": sorted(actual - declared),
                                "explicit_replan": explicit_replan,
                                "blast_radius_new_callers": blast_new_callers,
                            },
                        )

                self._check_execution_fence(fence_check)
                pending_ids = [n.get("step_id", "") for n in dag_nodes if n.get("step_id", "") not in completed_step_ids]
                step_snap = self.cow.create_snapshot(attempt_ws, label=f"{task_id}_{step_id}")
                delta_info = self.export_workspace_delta(task_id, attempt_ws)
                self.ledger.create_checkpoint(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    plan_revision=plan["revision"],
                    completed_steps=sorted(completed_step_ids),
                    pending_steps=pending_ids,
                    workspace_tree_sha=step_snap.workspace_tree_sha,
                    snapshot_path=str(step_snap.snapshot_path),
                    artifact_uri=delta_info.get("archive_path"),
                )

        except ApprovalRequiredInterrupt as apr_int:
            self._check_execution_fence(fence_check)
            # Seal CoW checkpoint and pause in WAITING_APPROVAL
            chk_snap = self.cow.create_snapshot(attempt_ws, label=f"{task_id}_wait_approval")
            delta_info = self.export_workspace_delta(task_id, attempt_ws)
            self.ledger.create_checkpoint(
                task_id=task_id,
                attempt_id=attempt_id,
                plan_revision=plan["revision"],
                completed_steps=sorted(completed_step_ids),
                pending_steps=[n.get("step_id", "") for n in dag_nodes if n.get("step_id", "") not in completed_step_ids],
                workspace_tree_sha=chk_snap.workspace_tree_sha,
                snapshot_path=str(chk_snap.snapshot_path),
                artifact_uri=delta_info.get("archive_path"),
            )
            self.ledger.update_attempt(
                attempt_id,
                status="PAUSED_APPROVAL",
                head_tree_sha=chk_snap.workspace_tree_sha,
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.WAITING_APPROVAL,
                reason_code="R3_APPROVAL_REQUIRED",
                attempt_id=attempt_id,
                workspace_tree_sha=chk_snap.workspace_tree_sha,
                fencing_token=fencing_token,
                payload={"approval_id": apr_int.approval_record["approval_id"]},
            )

        except PolicyBlockedError as pol_err:
            self._check_execution_fence(fence_check)
            # Roll back uncommitted CoW changes to last valid snapshot
            reverted_sha = self.cow.rollback_workspace(attempt_ws, base_snap_path)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=reverted_sha,
                failure_class="POLICY_BLOCKED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.FAILED,
                reason_code="POLICY_DENIED",
                attempt_id=attempt_id,
                workspace_tree_sha=reverted_sha,
                fencing_token=fencing_token,
                terminal_reason=str(pol_err),
            )

        except BudgetExceededError as budget_err:
            self._check_execution_fence(fence_check)
            forensic_snap = self.cow.create_snapshot(
                attempt_ws, label=f"{task_id}_budget_exhausted"
            )
            forensic_sha = forensic_snap.workspace_tree_sha
            forensic_path = str(forensic_snap.snapshot_path)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=forensic_sha,
                failure_class="BUDGET_EXCEEDED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.NEEDS_ATTENTION,
                reason_code="BUDGET_EXHAUSTED",
                attempt_id=attempt_id,
                workspace_tree_sha=forensic_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Task budget exhausted: {budget_err}",
                payload={
                    "forensic_snapshot_path": forensic_path,
                    "error": str(budget_err),
                },
            )

        except ConcurrencyFenceError:
            raise
        except Exception as crash_exc:
            self._check_execution_fence(fence_check)
            logger.error("Step execution crash in _execute_standard_dag: %s", crash_exc, exc_info=True)
            # Roll back dirty uncommitted files in attempt_ws to latest valid snapshot (FR-012a)
            latest_valid = self.ledger.get_latest_checkpoint(task_id)
            snap_to_restore = Path(latest_valid["snapshot_path"]) if latest_valid else base_snap_path
            reverted_sha = self.cow.rollback_workspace(attempt_ws, snap_to_restore)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=reverted_sha,
                failure_class="STEP_INTERRUPTED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.RETRY_WAIT,
                reason_code="STEP_CRASH_COW_REVERTED",
                attempt_id=attempt_id,
                workspace_tree_sha=reverted_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Step crash: {crash_exc}",
                payload={"error": str(crash_exc), "restored_snapshot": str(snap_to_restore)},
            )

        self._check_execution_fence(fence_check)
        # Transition to VERIFYING and generate Proof-Carrying Artifact Bundle (FR-018, FR-022)
        head_sha = self.cow.compute_tree_sha(attempt_ws)
        self.ledger.transition_task(
            task_id,
            TaskState.VERIFYING,
            reason_code="EXECUTION_COMPLETE_VERIFYING",
            attempt_id=attempt_id,
            workspace_tree_sha=head_sha,
            fencing_token=fencing_token,
        )

        preflight = self._run_compiler_preflight(attempt_ws, modified_files)
        self._check_execution_fence(fence_check)
        if not preflight["passed"]:
            failure_digest = (
                f"Compiler Diagnostic Pre-Flight Failed ({preflight['error_count']} compiler/syntax error(s)):\n"
                f"{preflight['summary']}"
            )
            self.ledger.record_event(
                task_id=task_id,
                event_type="LSP_COMPILER_PREFLIGHT_FAILED",
                reason_code="COMPILER_SYNTAX_ERROR",
                attempt_id=attempt_id,
                workspace_tree_sha=head_sha,
                payload={
                    "error_count": preflight["error_count"],
                    "errors": [e.to_dict() if hasattr(e, "to_dict") else e for e in preflight["errors"]],
                    "summary": preflight["summary"],
                },
            )
            ver_outcome = {
                "passed": False,
                "verification_results": {
                    "test_output_excerpt": failure_digest,
                    "compiler_preflight": preflight,
                },
            }
        else:
            ver_outcome = self.proof_service.run_verification_and_build_proof(
                task_id=task_id,
                attempt_id=attempt_id,
                base_snapshot_path=base_snap_path,
                workspace_dir=attempt_ws,
                modified_files=modified_files,
                run_tests=True,
                authority_check=lambda: self._check_execution_fence(fence_check),
            )

        # Post-edit deterministic skill verification hooks (FR-039 / F-01)
        self._check_execution_fence(fence_check)
        if ver_outcome["passed"]:
            skill_ver = self._run_skill_verifications(
                task_id=task_id,
                attempt_id=attempt_id,
                attempt_ws=attempt_ws,
                modified_files=modified_files,
                task=task,
                workspace_tree_sha=head_sha,
            )
            if not skill_ver["passed"]:
                fail_msg = (
                    f"Skill Verification Hook Failed for '{skill_ver.get('failed_skill')}':\n"
                    f"{skill_ver.get('error_message')}\n"
                    f"Stdout: {skill_ver.get('result', {}).get('stdout', '')}\n"
                    f"Stderr: {skill_ver.get('result', {}).get('stderr', '')}"
                )
                ver_outcome = {
                    "passed": False,
                    "verification_results": {
                        "test_output_excerpt": fail_msg,
                        "skill_verification": skill_ver,
                    },
                }

        repair_attempt = 0
        task_budget = TaskBudget.from_dict(task.get("budget"))
        constraints = task.get("constraints") or {}
        max_repair_retries = int(
            constraints.get("max_repair_attempts")
            or task_budget.max_retries_per_step
            or 2
        )
        budget_exceeded = False
        # B67: keep the last failure digest and applied patch for post-success reflection
        failure_digest = ""
        last_repair_patch_text = ""

        while not ver_outcome["passed"] and repair_attempt < max_repair_retries:
            self._check_execution_fence(fence_check)
            # Check budget limits
            tracker = getattr(self.router.cloud_provider, "budget_tracker", None)
            if tracker is not None:
                tracker.sync_with_task_budget(task_budget)
                if tracker.total_cost_usd >= tracker.max_cost_usd:
                    budget_exceeded = True
                    break
            if task_budget.max_cost_usd is not None and task_budget.max_cost_usd <= 0.0001:
                budget_exceeded = True
                break

            repair_attempt += 1

            raw_output = (
                ver_outcome.get("verification_results", {}).get("test_output_excerpt", "")
            )
            comp_result = self.router.compress_verbose_log(raw_output)
            failure_digest = comp_result.get("compressed_text", raw_output)

            blast_report = self.graphify.compute_blast_radius(attempt_ws, modified_files)

            # Transition state machine: VERIFYING -> RUNNING
            curr_sha = self.cow.compute_tree_sha(attempt_ws)
            self.ledger.transition_task(
                task_id,
                TaskState.RUNNING,
                reason_code="AUTONOMOUS_REPAIR_ATTEMPT",
                attempt_id=attempt_id,
                workspace_tree_sha=curr_sha,
                fencing_token=fencing_token,
                payload={
                    "repair_attempt": repair_attempt,
                    "max_retries": max_repair_retries,
                    "failure_digest": failure_digest[:500],
                },
            )

            try:
                patch_ops = self.generate_repair_patch(
                    task_id=task_id,
                    attempt_ws=attempt_ws,
                    failure_digest=failure_digest,
                    blast_report=blast_report,
                    modified_files=modified_files,
                )
            except BudgetExceededError:
                budget_exceeded = True
                break

            self._check_execution_fence(fence_check)
            # Apply repair patch operations to attempt_ws
            if patch_ops:
                repair_step_id = f"repair_{repair_attempt}"
                normalized_ops: list[dict[str, Any]] = []
                for op in patch_ops:
                    if "tool_id" in op and "args" in op:
                        normalized_ops.append(op)
                    elif "path" in op:
                        normalized_ops.append({
                            "tool_id": op.get("tool_id", "write_file"),
                            "args": {
                                "path": op["path"],
                                "content": op.get("content", ""),
                            },
                        })
                    elif "tool" in op:
                        normalized_ops.append({
                            "tool_id": op["tool"],
                            "args": op.get("args", {}),
                        })

                if normalized_ops:
                    try:
                        self.gateway.execute_code_mode_composition(
                            task_id=task_id,
                            attempt_id=attempt_id,
                            step_id=repair_step_id,
                            workspace_dir=attempt_ws,
                            operations=normalized_ops,
                            fencing_token=fencing_token,
                        )
                        for op in normalized_ops:
                            if op.get("tool_id") == "write_file" and "path" in op.get("args", {}):
                                file_p = str(op["args"]["path"])
                                if file_p not in modified_files:
                                    modified_files.append(file_p)
                                last_repair_patch_text = str(op["args"].get("content", ""))[:2000]
                    except BudgetExceededError:
                        budget_exceeded = True
                        break

            self._check_execution_fence(fence_check)
            # Transition state machine: RUNNING -> VERIFYING
            curr_sha = self.cow.compute_tree_sha(attempt_ws)
            self.ledger.transition_task(
                task_id,
                TaskState.VERIFYING,
                reason_code="REPAIR_VERIFICATION_ATTEMPT",
                attempt_id=attempt_id,
                workspace_tree_sha=curr_sha,
                fencing_token=fencing_token,
                payload={"repair_attempt": repair_attempt},
            )

            # Re-execute verification
            preflight = self._run_compiler_preflight(attempt_ws, modified_files)
            self._check_execution_fence(fence_check)
            if not preflight["passed"]:
                failure_digest = (
                    f"Compiler Diagnostic Pre-Flight Failed ({preflight['error_count']} compiler/syntax error(s)):\n"
                    f"{preflight['summary']}"
                )
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="LSP_COMPILER_PREFLIGHT_FAILED",
                    reason_code="COMPILER_SYNTAX_ERROR",
                    attempt_id=attempt_id,
                    workspace_tree_sha=curr_sha,
                    payload={
                        "error_count": preflight["error_count"],
                        "errors": [e.to_dict() if hasattr(e, "to_dict") else e for e in preflight["errors"]],
                        "summary": preflight["summary"],
                    },
                )
                ver_outcome = {
                    "passed": False,
                    "verification_results": {
                        "test_output_excerpt": failure_digest,
                        "compiler_preflight": preflight,
                    },
                }
            else:
                ver_outcome = self.proof_service.run_verification_and_build_proof(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    base_snapshot_path=base_snap_path,
                    workspace_dir=attempt_ws,
                    modified_files=modified_files,
                    run_tests=True,
                    authority_check=lambda: self._check_execution_fence(fence_check),
                )

            self._check_execution_fence(fence_check)
            # Re-execute skill verification in repair loop
            if ver_outcome["passed"]:
                skill_ver = self._run_skill_verifications(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    attempt_ws=attempt_ws,
                    modified_files=modified_files,
                    task=task,
                    workspace_tree_sha=curr_sha,
                )
                if not skill_ver["passed"]:
                    fail_msg = (
                        f"Skill Verification Hook Failed for '{skill_ver.get('failed_skill')}':\n"
                        f"{skill_ver.get('error_message')}\n"
                        f"Stdout: {skill_ver.get('result', {}).get('stdout', '')}\n"
                        f"Stderr: {skill_ver.get('result', {}).get('stderr', '')}"
                    )
                    ver_outcome = {
                        "passed": False,
                        "verification_results": {
                            "test_output_excerpt": fail_msg,
                            "skill_verification": skill_ver,
                        },
                    }

        self._check_execution_fence(fence_check)
        if not ver_outcome["passed"]:
            forensic_snap = self.cow.create_snapshot(
                attempt_ws, label=f"{task_id}_repair_exhausted_att{repair_attempt}"
            )
            forensic_sha = forensic_snap.workspace_tree_sha
            forensic_path = str(forensic_snap.snapshot_path)

            pending_steps = [
                n.get("step_id", "")
                for n in dag_nodes
                if n.get("step_id", "") not in completed_step_ids
            ]
            delta_info = self.export_workspace_delta(task_id, attempt_ws)
            self.ledger.create_checkpoint(
                task_id=task_id,
                attempt_id=attempt_id,
                plan_revision=plan["revision"],
                completed_steps=sorted(completed_step_ids),
                pending_steps=pending_steps,
                workspace_tree_sha=forensic_sha,
                snapshot_path=forensic_path,
                artifact_uri=delta_info.get("archive_path"),
            )

            if budget_exceeded:
                failure_class = "BUDGET_EXCEEDED"
                reason_code = "BUDGET_EXHAUSTED"
            else:
                failure_class = "REPAIR_RETRIES_EXHAUSTED"
                reason_code = "REPAIR_RETRIES_EXHAUSTED"

            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=forensic_sha,
                failure_class=failure_class,
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.NEEDS_ATTENTION,
                reason_code=reason_code,
                attempt_id=attempt_id,
                workspace_tree_sha=forensic_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Autonomous repair failed after {repair_attempt} attempt(s): {failure_class}",
                payload={
                    "repair_attempts": repair_attempt,
                    "max_retries": max_repair_retries,
                    "forensic_snapshot_path": forensic_path,
                    "verification_results": ver_outcome["verification_results"],
                    "modified_files": modified_files,
                },
            )

        # Publish only the verified delta into source_ws (B01): preserve Git metadata,
        # local Hex state, venvs, and concurrent user work; stop on conflict.
        if modified_files:
            try:
                self._check_execution_fence(fence_check)
                self.cow.publish_delta(base_snap_path, attempt_ws, source_ws)
            except PublicationConflictError as conflict:
                forensic_snap = self.cow.create_snapshot(
                    attempt_ws, label=f"{task_id}_publication_conflict"
                )
                self.ledger.update_attempt(
                    attempt_id,
                    status="FAILED",
                    head_tree_sha=forensic_snap.workspace_tree_sha,
                    failure_class="PUBLICATION_CONFLICT",
                )
                return self.ledger.transition_task(
                    task_id,
                    TaskState.NEEDS_ATTENTION,
                    reason_code="PUBLICATION_CONFLICT",
                    attempt_id=attempt_id,
                    workspace_tree_sha=forensic_snap.workspace_tree_sha,
                    fencing_token=fencing_token,
                    terminal_reason=str(conflict),
                    payload={
                        "conflicting_paths": conflict.conflicts,
                        "forensic_snapshot_path": str(forensic_snap.snapshot_path),
                        "modified_files": modified_files,
                    },
                )

        self._check_execution_fence(fence_check)
        head_sha = self.cow.compute_tree_sha(attempt_ws)
        self.ledger.update_attempt(attempt_id, status="SUCCEEDED", head_tree_sha=head_sha)
        ast_impact_dict = ver_outcome.get("ast_impact") or {}
        cited_nodes = list(
            dict.fromkeys(
                (ast_impact_dict.get("modified_symbols") or []) + list(modified_files)
            )
        )
        mem_outcome = "corrected" if repair_attempt > 0 else "useful"
        # Record episodic memory summary linked to Graphify AST nodes (FR-032)
        self.memory.write_memory(
            scope="episodic",
            project_id=task.get("project_id") or "default",
            subject=f"Task {task_id} succeeded",
            content=f"Goal '{task['goal']}' verified with proof {ver_outcome['proof']['proof_id']} and tree SHA {head_sha[:12]}.",
            provenance={"task_id": task_id, "proof_id": ver_outcome["proof"]["proof_id"]},
            source_nodes=cited_nodes,
            outcome=mem_outcome,
            workspace_dir=source_ws,
        )

        # Record harness2 experience if supplied in constraints or task payload
        task_constraints = task.get("constraints") or {}
        exp_payload = task_constraints.get("experience") or task.get("experience")
        if exp_payload and isinstance(exp_payload, dict):
            exp_domain = task.get("domain") or task_constraints.get("domain") or "general"
            exp_why = (
                task_constraints.get("experience_why")
                or task.get("experience_why")
                or f"Task {task_id} verified with proof {ver_outcome['proof']['proof_id']}."
            )
            exp_label = task_constraints.get("experience_label") or task.get("experience_label") or task_id
            exp_entry = self.record_task_experience(
                task_id=task_id,
                domain=exp_domain,
                experience=exp_payload,
                why=exp_why,
                label=exp_label,
            )
            if exp_entry:
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="HARNESS2_EXPERIENCE_RECORDED",
                    reason_code="EXPERIENCE_STORED",
                    attempt_id=attempt_id,
                    workspace_tree_sha=head_sha,
                    payload={
                        "task_id": task_id,
                        "domain": exp_domain,
                        "cue": exp_payload.get("cue"),
                        "lesson": exp_payload.get("lesson"),
                        "evidence": exp_payload.get("evidence"),
                        "entry_path": str(exp_entry),
                    },
                )

        # Autonomous Friction Reflection with Hardware Gating (PRD Section 7.3)
        # B67: write lessons into the real workspace (the CoW clone is unpublished
        # and its .hex tree is excluded from publish_delta) with the failure digest
        # and applied patch as evidence.
        if repair_attempt >= 3:
            try:
                self._handle_post_task_reflection(
                    task_id=task_id,
                    goal=task.get("goal") or "",
                    workspace_root=source_ws,
                    repair_attempts=repair_attempt,
                    error_traces=[failure_digest] if failure_digest else [],
                    modified_files=list(modified_files),
                    source_nodes=cited_nodes,
                    final_patch=last_repair_patch_text,
                )
            except Exception as e:
                logger.warning("Post-task friction reflection failed: %s", e)

        # Wire promotion checks into task completion (Plan 33-03 Task 1)
        try:
            lifecycle = getattr(self.memory, "lifecycle_mgr", None)
            if lifecycle is None:
                from harness_core.cognition.memory import MemoryLifecycleManager

                lifecycle = MemoryLifecycleManager(workspace_root=attempt_ws)
            if lifecycle and hasattr(lifecycle, "check_promotions"):
                candidates = lifecycle.check_promotions()
                for cand in candidates:
                    lifecycle.promote_entry(cand["id"], target=_promotion_target_for(cand))
        except Exception as e:
            logger.warning("Post-task memory promotion check failed: %s", e)

        self._check_execution_fence(fence_check)
        completed = self.ledger.transition_task(
            task_id,
            TaskState.SUCCEEDED,
            reason_code="PROOF_VERIFIED",
            attempt_id=attempt_id,
            workspace_tree_sha=head_sha,
            fencing_token=fencing_token,
            payload={
                "proof_id": ver_outcome["proof"]["proof_id"],
                "repair_attempts": repair_attempt,
            },
        )
        self._notify_team_state(task_id, TaskState.SUCCEEDED.value)
        self._commit_verified_team_turn(
            task_id=task_id,
            attempt_id=attempt_id,
            workspace_dir=attempt_ws,
            base_snapshot_path=base_snap_path,
            proof=ver_outcome["proof"],
        )
        return completed

    # ------------------------------------------------------------------
    # Pause, Resume, Cancel, and Speculative Branching (`fork`)
    # ------------------------------------------------------------------

    def pause_task(self, task_id: str, actor: str = "owner") -> dict[str, Any]:
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")
        return self.ledger.transition_task(
            task_id,
            TaskState.PAUSED,
            reason_code="COOPERATIVE_PAUSE_REQUESTED",
            actor=actor,
        )

    def resume_task(self, task_id: str, worker_id: str | None = None) -> dict[str, Any]:
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")
        if str(task.get("status")) == TaskState.CANCELED.value:
            return task
        if self._is_terminal_status(task.get("status")):
            raise TerminalTaskReentryError(
                f"Task {task_id} is {task['status']} and cannot be resumed; submit a new task instead."
            )
        if task.get("execution_mode") == "react_loop":
            # The ReAct path has no DAG steps to replay: re-enter the loop with the
            # durable compacted window instead of the DAG executor (B59).
            constraints = task.get("constraints") or {}
            if str(task.get("status")) != TaskState.RUNNING.value:
                try:
                    self.ledger.transition_task(
                        task_id, TaskState.RUNNING, reason_code="RESUMED_REACT_LOOP"
                    )
                except Exception:
                    pass
            return self.run_agent_loop(
                goal=str(task.get("goal") or ""),
                workspace_root=constraints.get("workspace_root") or self.default_workspace,
                task_id=task_id,
                mode=normalize_task_mode(task.get("mode") or constraints.get("mode")),
                resume_from_task_id=task_id,
                conversation_history=constraints.get("conversation_history") or [],
                conversation_id=constraints.get("conversation_id"),
                surface=str(constraints.get("surface") or "tui"),
            )
        if task["status"] in (
            TaskState.PAUSED.value,
            TaskState.RETRY_WAIT.value,
            TaskState.WAITING_APPROVAL.value,
            TaskState.NEEDS_ATTENTION.value,
        ):
            self.ledger.transition_task(
                task_id,
                TaskState.QUEUED,
                reason_code="RESUMED_FROM_CHECKPOINT",
            )
        return self.execute_task(task_id, worker_id=worker_id)

    def cancel_task(self, task_id: str, actor: str = "owner") -> dict[str, Any]:
        """FR-016: Cooperative cancel + CoW rollback of uncommitted workspace layer."""
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")
        self._cancel_event(task_id).set()
        # B12: fan cancellation out to live child subagents so a canceled parent
        # does not leave orphaned children running.
        mgr = getattr(self, "subagent_manager", None)
        if mgr is not None and hasattr(mgr, "interrupt_children_of"):
            try:
                mgr.interrupt_children_of(task_id)
            except Exception as exc:
                logger.debug("Cancel fan-out to subagents of %s failed: %s", task_id, exc)
        if task["status"] == TaskState.CANCELED.value:
            return task
        chk = self.ledger.get_latest_checkpoint(task_id)
        attempts = self.ledger.list_attempts(task_id)
        reverted_sha = task.get("active_workspace_tree_sha")
        if attempts and chk and Path(chk["snapshot_path"]).is_dir():
            last_ws = attempts[-1].get("workspace_path")
            if last_ws and Path(last_ws).is_dir():
                reverted_sha = self.cow.rollback_workspace(last_ws, chk["snapshot_path"])
        return self.ledger.transition_task(
            task_id,
            TaskState.CANCELED,
            reason_code="CANCELED_AND_COW_ROLLED_BACK",
            actor=actor,
            workspace_tree_sha=reverted_sha,
            terminal_reason="Canceled by operator; uncommitted CoW layer rolled back cleanly",
            payload={"clean_cancellation": True},
        )

    def fork_speculative_branches(
        self,
        task_id: str,
        branch_strategies: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """FR-021a & Stage 4 Acceptance: Forks a checkpoint's CoW snapshot into parallel
        speculative `attempt_id` branches, runs deterministic verification on each in isolation,
        commits the passing branch, and garbage-collects the losing CoW snapshot(s).
        """
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")

        constraints = task.get("constraints") or {}
        source_ws = Path(constraints.get("workspace_root") or self.default_workspace).resolve()
        chk = self.ledger.get_latest_checkpoint(task_id)
        if chk and Path(chk["snapshot_path"]).is_dir():
            base_snap_path = Path(chk["snapshot_path"])
            base_sha = chk["workspace_tree_sha"]
        else:
            snap = self.cow.create_snapshot(source_ws, label=f"fork_base_{task_id}")
            base_snap_path = snap.snapshot_path
            base_sha = snap.workspace_tree_sha

        if task["status"] in (TaskState.SUBMITTED.value, TaskState.VALIDATING.value, TaskState.QUEUED.value, TaskState.READY.value, TaskState.NEEDS_ATTENTION.value):
            if task["status"] == TaskState.QUEUED.value:
                self.ledger.transition_task(task_id, TaskState.READY, reason_code="PREPARE_SPECULATION")
            self.ledger.transition_task(task_id, TaskState.SPECULATING, reason_code="FORKED_SPECULATIVE_BRANCHES")
        elif task["status"] == TaskState.RUNNING.value:
            self.ledger.transition_task(task_id, TaskState.SPECULATING, reason_code="FORKED_SPECULATIVE_BRANCHES")

        def _run_single_branch(idx: int, strategy: dict[str, Any]) -> dict[str, Any]:
            label = strategy.get("label", f"branch_{idx}")
            branch_ws = self.workspaces_root / f"spec_{task_id}_{label}"
            self.cow.clone_to_workspace(base_snap_path, branch_ws)

            lease = self.ledger.acquire_lease_and_attempt(
                task_id,
                self.default_worker_id,
                base_tree_sha=base_sha,
                workspace_path=str(branch_ws),
                parent_attempt_id=chk["attempt_id"] if chk else None,
                branch_label=label,
            )
            att_id = lease["attempt_id"]
            mod_files: list[str] = []

            for s_idx, step in enumerate(strategy.get("steps", []), start=1):
                self.gateway.invoke(
                    task_id=task_id,
                    attempt_id=att_id,
                    step_id=f"{label}_s{s_idx}",
                    sequence_in_step=s_idx,
                    tool_id=step["tool_id"],
                    args=step.get("args", {}),
                    workspace_dir=branch_ws,
                )
                if step["tool_id"] == "write_file" and "path" in step.get("args", {}):
                    mod_files.append(str(step["args"]["path"]))

            ver = self.proof_service.run_verification_and_build_proof(
                task_id=task_id,
                attempt_id=att_id,
                base_snapshot_path=base_snap_path,
                workspace_dir=branch_ws,
                modified_files=mod_files,
                run_tests=True,
            )
            head_sha = self.cow.compute_tree_sha(branch_ws)
            return {
                "branch_label": label,
                "attempt_id": att_id,
                "workspace_path": str(branch_ws),
                "head_tree_sha": head_sha,
                "passed": ver["passed"],
                "proof": ver["proof"],
                "verification_results": ver["verification_results"],
            }

        with ThreadPoolExecutor(max_workers=max(1, len(branch_strategies))) as pool:
            outcomes = list(
                pool.map(lambda item: _run_single_branch(item[0], item[1]), enumerate(branch_strategies, start=1))
            )

        self.ledger.transition_task(task_id, TaskState.VERIFYING, reason_code="EVALUATING_SPECULATIVE_BRANCHES")

        winner = next((o for o in outcomes if o["passed"]), None)
        discarded: list[str] = []
        for o in outcomes:
            if winner and o["attempt_id"] == winner["attempt_id"]:
                self.ledger.update_attempt(o["attempt_id"], status="SUCCEEDED", head_tree_sha=o["head_tree_sha"])
            else:
                self.ledger.update_attempt(
                    o["attempt_id"],
                    status="DISCARDED",
                    head_tree_sha=o["head_tree_sha"],
                    failure_class="SPECULATIVE_LOSER",
                )
                # Cleanly garbage-collect losing branch CoW workspace
                self.cow.discard_snapshot(o["workspace_path"])
                import shutil
                shutil.rmtree(o["workspace_path"], ignore_errors=True)
                discarded.append(o["branch_label"])

        reflected_experience: dict[str, str] | None = None
        experience_entry_path: Path | None = None
        if winner:
            try:
                self.cow.publish_delta(base_snap_path, winner["workspace_path"], source_ws)
            except PublicationConflictError as conflict:
                return {
                    "task": self.ledger.transition_task(
                        task_id,
                        TaskState.NEEDS_ATTENTION,
                        reason_code="PUBLICATION_CONFLICT",
                        attempt_id=winner["attempt_id"],
                        workspace_tree_sha=winner["head_tree_sha"],
                        terminal_reason=str(conflict),
                        payload={
                            "conflicting_paths": conflict.conflicts,
                            "winning_branch": winner["branch_label"],
                        },
                    ),
                    "winning_branch": winner["branch_label"],
                    "branches": outcomes,
                    "discarded_branches": discarded,
                    "experience": None,
                    "experience_entry_path": None,
                }
            # Automatically distill contrastive speculative branch lesson into Harness2 Experience Library
            if discarded:
                exp_domain = task.get("domain") or constraints.get("domain") or "general"
                loser_excerpts: list[str] = []
                for o in outcomes:
                    if not o["passed"]:
                        ex = (o.get("verification_results") or {}).get("test_output_excerpt", "")[:160].replace("\n", " ")
                        loser_excerpts.append(f"{o['branch_label']} failed ({ex or 'verification check failed'})")
                contrast_str = "; ".join(loser_excerpts) if loser_excerpts else f"discarded { ', '.join(discarded) }"
                reflected_experience = {
                    "cue": f"When resolving speculative branches for '{task['goal'][:120]}'",
                    "lesson": (
                        f"Adopt strategy '{winner['branch_label']}' (tree SHA {winner['head_tree_sha'][:10]}) "
                        f"which passed deterministic verification, avoiding {', '.join(discarded)}."
                    ),
                    "evidence": (
                        f"Winning branch '{winner['branch_label']}' passed verification "
                        f"(proof {winner['proof']['proof_id']}); contrast: {contrast_str}."
                    ),
                    "confidence": "high",
                }
                experience_entry_path = self.record_task_experience(
                    task_id=task_id,
                    domain=exp_domain,
                    experience=reflected_experience,
                    why=f"Speculative branch '{winner['branch_label']}' beat {len(discarded)} competing branch(es).",
                    label=winner["branch_label"],
                    run_id=winner["attempt_id"],
                )
                if experience_entry_path:
                    self.ledger.record_event(
                        task_id=task_id,
                        event_type="HARNESS2_SPECULATIVE_EXPERIENCE_RECORDED",
                        reason_code="SPECULATIVE_CONTRAST_LEARNED",
                        attempt_id=winner["attempt_id"],
                        workspace_tree_sha=winner["head_tree_sha"],
                        payload={
                            "domain": exp_domain,
                            "winning_branch": winner["branch_label"],
                            "discarded_branches": discarded,
                            "experience": reflected_experience,
                            "entry_path": str(experience_entry_path),
                        },
                    )

            final_task = self.ledger.transition_task(
                task_id,
                TaskState.SUCCEEDED,
                reason_code="SPECULATIVE_WINNER_PROMOTED",
                attempt_id=winner["attempt_id"],
                workspace_tree_sha=winner["head_tree_sha"],
                payload={
                    "winning_branch": winner["branch_label"],
                    "winning_attempt_id": winner["attempt_id"],
                    "discarded_branches": discarded,
                    "proof_id": winner["proof"]["proof_id"],
                    "experience_entry_path": str(experience_entry_path) if experience_entry_path else None,
                },
            )
        else:
            final_task = self.ledger.transition_task(
                task_id,
                TaskState.NEEDS_ATTENTION,
                reason_code="ALL_SPECULATIVE_BRANCHES_FAILED",
                payload={"discarded_branches": discarded},
            )

        return {
            "task": final_task,
            "winning_branch": winner["branch_label"] if winner else None,
            "branches": outcomes,
            "discarded_branches": discarded,
            "experience": reflected_experience,
            "experience_entry_path": str(experience_entry_path) if experience_entry_path else None,
        }

    def trigger_background_self_improvement(
        self,
        domain: str = "software_engineering",
        task_id: str = "demo-1",
        mode: str = "parallel",
        k: int = 1,
        substrate: str = "opencode",
        proposer: str = "local",
    ) -> Any:
        """Trigger an automated Harness2 Propose-Probe-Compose self-improvement sweep
        to evolve domain guidance and persist newly reflected experience into the domain library.
        """
        from harness_core.harness2_adapter import OrchestratorBenchmarkAdapter, run_orchestrator_sweep

        runs_root = self.data_dir / "benchmarks"
        adapter = OrchestratorBenchmarkAdapter(
            self,
            runs_root=runs_root,
            substrate=substrate,
        )
        prop_backend = "llm" if proposer == "llm" else None
        outcome = run_orchestrator_sweep(
            adapter=adapter,
            task_id=task_id,
            mode=mode,
            k=k,
            proposer=prop_backend,
            record_to_library=True,
        )
        meta_task = self.ledger.submit_task(
            TaskSubmitRequest(
                goal=f"Automated Harness2 self-improvement sweep for task '{task_id}' in domain '{domain}'",
                execution_mode="fast_path",
                workspace_root=str(self.default_workspace),
                project_id=f"self_improve_{domain}",
            )
        )
        meta_task_id = meta_task["task_id"]
        self.ledger.record_event(
            task_id=meta_task_id,
            event_type="HARNESS2_SELF_IMPROVEMENT_COMPLETED",
            reason_code="SWEEP_EVAL_RECORDED",
            payload={
                "task_id": task_id,
                "domain": domain,
                "mode": mode,
                "k": k,
                "substrate": substrate,
                "status": "SUCCESS" if outcome.ok else "FAILED",
                "lesson": outcome.experience.get("lesson") if outcome.experience else None,
                "cache_hits": outcome.cache_hits,
            },
        )
        setattr(outcome, "meta_task_id", meta_task_id)
        return outcome

    def run_lifecycle_maintenance(
        self,
        workspace_root: Path | str | None = None,
        retention_days: int = 30,
    ) -> dict[str, Any]:
        """Execute lifecycle maintenance sweep (cold demotion of stale/diverged memories to archive.db)."""
        ws = Path(workspace_root or self.default_workspace).resolve()
        return run_lifecycle_maintenance(workspace_root=ws, retention_days=retention_days)

    def check_and_run_idle_workers(
        self,
        workspace_root: Path | str | None = None,
        max_items: int = 5,
    ) -> dict[str, Any]:
        """Execute idle reflection drainage and lifecycle maintenance sweeps when system is idle."""
        ws = Path(workspace_root or self.default_workspace).resolve()
        return process_pending_reflections(
            workspace_root=ws,
            is_idle=True,
            max_items=max_items,
            router=getattr(self, "router", None),
            memory=getattr(self, "memory", None),
            ledger=getattr(self, "ledger", None),
        )


def run_lifecycle_maintenance(
    workspace_root: Path | str,
    retention_days: int = 30,
) -> dict[str, Any]:
    """Helper executing memory lifecycle demotion sweep on workspace open, idle tick, or session teardown."""
    from harness_core.cognition.memory import MemoryLifecycleManager

    ws = Path(workspace_root).resolve()
    mgr = MemoryLifecycleManager(workspace_root=ws)
    demoted = mgr.run_demotion_sweep(retention_days=retention_days)
    return {
        "status": "success",
        "demoted_count": len(demoted),
        "demoted": demoted,
    }


def process_pending_reflections(
    workspace_root: Path | str,
    is_idle: bool = True,
    max_items: int = 5,
    router: Any = None,
    memory: Any = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Drain queued reflection candidates from .hex/reflections/pending_reflections.json during idle periods."""
    from harness_core.config_loader import get_auto_reflect_policy, should_execute_background_reflection
    from harness_core.cognition.memory import GuardrailsManager, MemoryLifecycleManager, _file_lock
    from harness_core.cognition.reflection import ReflectionSynthesizer

    ws = Path(workspace_root).resolve()
    reflections_dir = ws / ".hex" / "reflections"
    pending_file = reflections_dir / "pending_reflections.json"

    if not pending_file.is_file():
        return {"processed": 0, "completed": [], "failed": [], "skipped": 0}

    policy = get_auto_reflect_policy(workspace_root=ws)
    allowed, reason = should_execute_background_reflection(
        policy=policy,
        router=router,
        is_idle=is_idle,
    )
    if not allowed:
        logger.info("Skipping idle reflection processing: %s", reason)
        return {"processed": 0, "completed": [], "failed": [], "skipped": 0, "reason": reason}

    processed_count = 0
    completed_ids: list[str] = []
    failed_ids: list[str] = []

    with _file_lock(pending_file):
        try:
            data = json.loads(pending_file.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return {"processed": 0, "completed": [], "failed": [], "skipped": 0}
            candidates = data
        except Exception as e:
            logger.warning("Failed to read pending reflections: %s", e)
            return {"processed": 0, "completed": [], "failed": [], "skipped": 0}

        synth = ReflectionSynthesizer(
            router=router,
            workspace_root=ws,
        )

        for cand in candidates:
            if processed_count >= max_items:
                break

            status = cand.get("status")
            if status != "pending":
                continue

            retry_count = cand.get("retry_count", 0)
            if retry_count >= 3:
                cand["status"] = "failed"
                cand["last_error"] = cand.get("last_error") or "Max retries (3) exhausted"
                continue

            task_id = cand.get("task_id", "unknown_task")
            goal = cand.get("goal", "")
            error_traces = cand.get("error_traces", [])
            final_patch = cand.get("final_patch", "")
            modified_files = cand.get("modified_files", [])
            source_nodes = cand.get("source_nodes", [])

            cand["status"] = "processing"
            try:
                lesson = synth.synthesize_lesson(
                    task_id=task_id,
                    goal=goal,
                    error_traces=error_traces,
                    final_patch=final_patch,
                    modified_files=modified_files,
                    source_nodes=source_nodes,
                    workspace_root=ws,
                )
                lessons_path = synth.append_to_lessons_md(lesson, workspace_root=ws)

                # Record with memory lifecycle manager and guardrails if available
                lifecycle = getattr(memory, "lifecycle_mgr", None) if memory else None
                if lifecycle is None:
                    try:
                        lifecycle = MemoryLifecycleManager(workspace_root=ws)
                    except Exception:
                        lifecycle = None

                if lifecycle and hasattr(lifecycle, "record_reflection"):
                    lifecycle.record_reflection(
                        lesson.verified_solution,
                        source="LESSONS.md",
                        tags=[f"task:{task_id}"] + getattr(lesson, "source_nodes", []),
                    )

                guardrails = getattr(memory, "guardrails_mgr", None) if memory else None
                if guardrails is None:
                    try:
                        guardrails = GuardrailsManager(workspace_root=ws)
                    except Exception:
                        guardrails = None

                if lesson.avoid_invariant and guardrails and hasattr(guardrails, "record_avoid_invariant"):
                    guardrails.record_avoid_invariant(lesson.avoid_invariant)

                if ledger and hasattr(ledger, "record_event"):
                    try:
                        ledger.record_event(
                            task_id=task_id,
                            event_type="REFLECTION_SYNTHESIZED",
                            reason_code="IDLE_WORKER_DRAINED",
                            payload={"lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)},
                        )
                    except Exception:
                        pass

                cand["status"] = "completed"
                cand["synthesized_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                cand["lesson_id"] = lesson.lesson_id
                completed_ids.append(task_id)
                processed_count += 1

            except Exception as exc:
                logger.warning("Idle reflection synthesis failed for task %s: %s", task_id, exc)
                cand["retry_count"] = retry_count + 1
                cand["last_error"] = str(exc)
                if cand["retry_count"] >= 3:
                    cand["status"] = "failed"
                else:
                    cand["status"] = "pending"
                failed_ids.append(task_id)
                processed_count += 1

        # Atomically write back updated candidate statuses
        tmp = pending_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(candidates, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(pending_file)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    return {
        "processed": processed_count,
        "completed": completed_ids,
        "failed": failed_ids,
    }

