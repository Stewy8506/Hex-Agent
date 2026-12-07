"""Conversation history windowing, turn slicing, and React evidence helpers."""

from __future__ import annotations

import json
import re
from typing import Any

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

