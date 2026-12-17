"""ReAct continuous loop wiring and orchestration helpers for HarnessOrchestrator."""

from __future__ import annotations

import logging
import re
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from harness_core.cognition.context_compressor import CHARS_PER_TOKEN, elide_middle, estimate_messages_tokens
from harness_core.cognition.plan_prompt import build_plan_turn_directive
from harness_core.core.moa import ProposerConfig
from harness_core.core.models import PLAN_MODE_ALLOWED_TOOLS, TaskState, TaskSubmitRequest, normalize_task_mode
from harness_core.core.react_loop import ReActConfig, ReActLoop, ReActSessionResult
from harness_core.providers.base import BudgetExceededError

from .history_window import (
    DemoGoalNotAchievedError,
    ProviderUnavailableError,
    _conversation_history_to_initial_messages,
    _extract_react_evidence,
    _goal_requires_action,
    _observation_indicates_failure,
    _promotion_target_for,
)


def _resolve_react_loop_cls() -> type[ReActLoop]:
    for mod_name in ("harness_core.core.orchestrator", "agent.orchestrator"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "ReActLoop"):
            return mod.ReActLoop
    return ReActLoop


class _ReActStreamFilter:
    """Streams `<think>` reasoning and plain/finish answer deltas live while suppressing XML `<tool_call>` blocks."""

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



class ReActRunnerMixin:
    """Mixin implementing continuous ReAct loop execution for HarnessOrchestrator."""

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


    def _prepare_react_initial_messages(
        self,
        resume_from_task_id: str | None,
        conversation_history: list[dict[str, Any]] | None,
    ) -> tuple[list[dict[str, Any]], int]:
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
                logger.debug("Durable dialogue reconstruction failed for %s: %s", resume_from_task_id, exc)
        if not initial_messages and conversation_history:
            initial_messages = _conversation_history_to_initial_messages(conversation_history, limit=10)
        return initial_messages, dialogue_turn_base

    def _ensure_react_ledger_task(
        self,
        *,
        task_id: str | None,
        active_task_id: str,
        resume_from_task_id: str | None,
        goal: str,
        effective_ws: Path,
        clean_mode: str,
        snap_session_id: str,
        conversation_history: list[dict[str, Any]] | None,
        allowed_tools: frozenset[str] | None,
        surface: str,
    ) -> str:
        ledger_ref = getattr(self, "ledger", None)
        existing_task = (
            ledger_ref.get_task(task_id)
            if (task_id and ledger_ref is not None and hasattr(ledger_ref, "get_task"))
            else None
        )
        resuming_same_task = bool(task_id and resume_from_task_id == task_id and existing_task is not None)
        if ledger_ref is not None and existing_task is not None and not resuming_same_task:
            active_task_id = task_id or active_task_id
            try:
                cur_status = str(existing_task.get("status") or "")
                if cur_status == TaskState.SUBMITTED.value:
                    ledger_ref.transition_task(active_task_id, TaskState.VALIDATING, reason_code="REACT_LOOP_VALIDATE")
                    ledger_ref.transition_task(active_task_id, TaskState.QUEUED, reason_code="REACT_LOOP_QUEUE")
                    cur_status = TaskState.QUEUED.value
                if cur_status in (
                    TaskState.QUEUED.value,
                    TaskState.VALIDATING.value,
                    TaskState.PAUSED.value,
                    TaskState.RETRY_WAIT.value,
                    TaskState.WAITING_APPROVAL.value,
                    TaskState.NEEDS_ATTENTION.value,
                ):
                    ledger_ref.transition_task(active_task_id, TaskState.RUNNING, reason_code="REACT_LOOP_START")
                    self._notify_team_state(active_task_id, TaskState.RUNNING.value)
            except Exception as exc:
                logger.debug("Could not transition existing ReAct task %s: %s", active_task_id, exc)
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
                            **({"allowed_tools": sorted(allowed_tools)} if allowed_tools is not None else {}),
                        },
                    )
                )
                if isinstance(task_record, dict) and task_record.get("task_id"):
                    active_task_id = task_record["task_id"]
                if hasattr(self.ledger, "transition_task"):
                    self.ledger.transition_task(active_task_id, TaskState.VALIDATING, reason_code="REACT_LOOP_VALIDATE")
                    self.ledger.transition_task(active_task_id, TaskState.RUNNING, reason_code="REACT_LOOP_START")
                    self._notify_team_state(active_task_id, TaskState.RUNNING.value)
            except Exception as exc:
                logger.debug("Could not submit ReAct task to ledger: %s", exc)
        return active_task_id

    def _build_react_callers(
        self,
        *,
        goal: str,
        effective_ws: Path,
        system_directive: str,
        demo: bool,
        stream_callback: Callable[[str], None] | None,
        tool_callback: Callable[..., None] | None,
        title_callback: Callable[[str], None] | None,
    ) -> tuple[Any, Any, Any, Any]:
        loop_cls = _resolve_react_loop_cls()
        turn_stream_state = {"plain_emitted": False, "saw_think": False}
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
                        prompt_str = last_user or goal or loop_cls._format_messages_to_prompt(messages)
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
                        prompt=loop_cls._format_messages_to_prompt(messages),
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
            prompt_str = loop_cls._format_messages_to_prompt(messages)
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

        return _react_model_caller, _moa_route_caller, _on_react_event, _title_model_caller

    def _finalize_react_outcome(
        self,
        *,
        active_task_id: str,
        goal: str,
        effective_ws: Path,
        session_res: ReActSessionResult,
    ) -> dict[str, Any]:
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
                    except Exception as exc:
                        logger.debug("Non-fatal orchestrator error: %s", exc)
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
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)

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
        """Execute an autonomous continuous multi-turn ReAct tool loop (Hermes Parity Pillar 1)."""
        effective_ws = Path(workspace_root or self.default_workspace).resolve()
        effective_ws.mkdir(parents=True, exist_ok=True)
        initial_messages, dialogue_turn_base = self._prepare_react_initial_messages(
            resume_from_task_id, conversation_history
        )
        active_task_id = task_id or f"task_react_{uuid.uuid4().hex[:8]}"
        skill_context = self.retrieve_task_skills(goal, workspace_root=effective_ws)
        combined_extra_rules = (
            f"{extra_rules}\n\n{skill_context}"
            if (skill_context and extra_rules.strip())
            else (skill_context or extra_rules)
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
        active_task_id = self._ensure_react_ledger_task(
            task_id=task_id,
            active_task_id=active_task_id,
            resume_from_task_id=resume_from_task_id,
            goal=goal,
            effective_ws=effective_ws,
            clean_mode=clean_mode,
            snap_session_id=snap_session_id,
            conversation_history=conversation_history,
            allowed_tools=allowed_tools,
            surface=surface,
        )
        demo = bool(self.demo_mode if demo_mode is None else demo_mode)
        react_caller, moa_caller, on_event, title_caller = self._build_react_callers(
            goal=goal,
            effective_ws=effective_ws,
            system_directive=system_directive,
            demo=demo,
            stream_callback=stream_callback,
            tool_callback=tool_callback,
            title_callback=title_callback,
        )
        effective_moa_cfg = moa_config if moa_config is not None else getattr(self, "moa_config", None)
        react_cfg = ReActConfig(
            max_turns=max_turns,
            system_prompt=system_directive,
            moa_config=effective_moa_cfg,
            mode=clean_mode,
            allowed_tools=allowed_tools,
            on_event=on_event if (stream_callback or tool_callback or title_callback) else None,
        )
        compactor = None
        if hasattr(self, "router") and self.router is not None and hasattr(self.router, "get_context_compactor"):
            try:
                compactor = self.router.get_context_compactor(max_context_tokens=react_cfg.budget_tokens)
            except Exception as exc:
                logger.debug("Router get_context_compactor failed: %s", exc)
        sys_tokens = estimate_messages_tokens([{"role": "system", "content": react_cfg.system_prompt}])
        goal_tokens = estimate_messages_tokens([{"role": "user", "content": goal}])
        if (sys_tokens + goal_tokens) >= int(react_cfg.budget_tokens * 0.85):
            max_goal_tokens = max(100, int(react_cfg.budget_tokens * 0.65) - sys_tokens)
            max_chars = max_goal_tokens * CHARS_PER_TOKEN
            if len(goal) > max_chars:
                goal = elide_middle(goal, head_chars=max_chars // 2, tail_chars=max_chars // 2)
        title_synthesizer = None
        try:
            from harness_core.cognition.title_synthesizer import SessionTitleSynthesizer
            title_synthesizer = SessionTitleSynthesizer(
                model_caller=title_caller,
                router=getattr(self, "router", None),
                ledger=self.ledger,
            )
        except Exception as exc:
            logger.debug("Title synthesizer init failed: %s", exc)
        loop_cls = _resolve_react_loop_cls()
        loop = loop_cls(
            model_caller=react_caller,
            moa_caller=moa_caller,
            gateway=self.gateway,
            workspace_root=effective_ws,
            config=react_cfg,
            ledger=self.ledger,
            context_compactor=compactor,
            title_synthesizer=title_synthesizer,
            cancel_check=lambda: self.is_cancel_requested(active_task_id),
            dialogue_turn_base=dialogue_turn_base,
            on_title_ready=lambda _tid, title: on_event("session_title", {"task_id": active_task_id, "title": title}),
        )
        loop_prompt = build_plan_turn_directive(goal) if clean_mode == "plan" else goal
        session_res = loop.run(
            prompt=loop_prompt,
            task_id=active_task_id,
            initial_messages=initial_messages or None,
            title_prompt=goal,
        )
        return self._finalize_react_outcome(
            active_task_id=active_task_id,
            goal=goal,
            effective_ws=effective_ws,
            session_res=session_res,
        )
