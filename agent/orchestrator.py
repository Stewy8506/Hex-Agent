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
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from harness_core.capabilities.proof import Harness2ControlledAdapter, VerificationAndProofService
from harness_core.capabilities.webhooks import WebhookConfig, WebhookNotifier
from harness_core.cognition.context_compressor import CHARS_PER_TOKEN, elide_middle, estimate_messages_tokens
from harness_core.cognition.plan_prompt import build_plan_turn_directive
from harness_core.cognition.prompt_builder import PromptBuilder
from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.cognition.soul import DEFAULT_SOUL_NAME, SoulManager
from harness_core.core.moa import ProposerConfig
from harness_core.core.models import (
    PLAN_MODE_ALLOWED_TOOLS,
    PlanNode,
    TaskBudget,
    TaskState,
    TaskSubmitRequest,
    normalize_task_mode,
    select_runnable_step,
)
from harness_core.core.react_loop import ReActConfig, ReActLoop, ReActSessionResult, ReActTurn
from harness_core.core.router import GovernedMemoryService, TwoTierModelRouter
from harness_core.core.subagent import SubagentManager, SubagentRole
from harness_core.lsp.manager import LSPManager
from harness_core.providers.base import BudgetExceededError
from harness_core.skills.executor import SecurityError, SkillExecutionEngine
from harness_core.storage.cow import (
    APFSAndPortableCoWProvider,
    PublicationConflictError,
    WorkspaceSnapshotProvider,
    get_default_snapshot_provider,
)
from harness_core.storage.db import ConcurrencyFenceError, LedgerStore, utcnow_iso
from harness_core.storage.sandbox import ExecutionSandbox, get_default_sandbox

from harness_core.gateway import ApprovalRequiredInterrupt, PolicyBlockedError, ToolGateway
from harness_core.graphify import ActiveGraphifyAdapter
from harness_core.vendor_paths import get_harness2_dir

# Vendor path setup for Google Research Harness2
VENDOR_HARNESS2 = get_harness2_dir()
if str(VENDOR_HARNESS2) not in sys.path and VENDOR_HARNESS2.is_dir():
    sys.path.insert(0, str(VENDOR_HARNESS2))

from harness2.core.library import Library, domain_dir, has_experience
from harness2.substrate.opencode import OPENCODE_SURFACE

from .dag_executor import DagExecutorMixin
from .history_window import (
    DemoGoalNotAchievedError,
    ProviderUnavailableError,
    TerminalTaskReentryError,
    _conversation_history_to_initial_messages,
    _extract_react_evidence,
    _goal_requires_action,
    _needs_workspace_scan,
    _observation_indicates_failure,
    _promotion_target_for,
    _slice_recent_turns,
    format_conversation_history,
)
from .react_runner import ReActRunnerMixin
from .reflection_runner import (
    ReflectionMixin,
    process_pending_reflections,
    run_lifecycle_maintenance,
)


class HarnessOrchestrator(ReActRunnerMixin, DagExecutorMixin, ReflectionMixin):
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

    MAX_CANCEL_EVENTS = 256

    def _prune_cancel_events_locked(self, exclude: str) -> int:
        """Drop cancel events for terminal tasks once the registry is large."""
        removed = 0
        for tid in list(self._cancel_events):
            if tid == exclude:
                continue
            if len(self._cancel_events) - removed <= self.MAX_CANCEL_EVENTS // 2:
                break
            try:
                task = self.ledger.get_task(tid)
            except Exception as exc:
                logger.debug("Could not check task %s for cancel-event pruning: %s", tid, exc)
                continue
            status = str((task or {}).get("status") or "")
            if task is None or status in ("SUCCEEDED", "FAILED", "CANCELED", "ABANDONED", "COMPLETED"):
                self._cancel_events.pop(tid, None)
                removed += 1
        return removed

    def _cancel_event(self, task_id: str) -> threading.Event:
        with self._cancel_events_lock:
            ev = self._cancel_events.get(task_id)
            if ev is None:
                if len(self._cancel_events) >= self.MAX_CANCEL_EVENTS:
                    self._prune_cancel_events_locked(exclude=task_id)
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
        # Services capture the router at construction; a project switch must
        # rebind every consumer or vision/delegation keep using the old one.
        if hasattr(self, "gateway"):
            self.gateway.router = self.router
        if hasattr(self, "subagent_manager"):
            self.subagent_manager.router = self.router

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
        self.ledger.set_active_workspace_tree_sha(task_id, tree_sha)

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

