"""ACP session persistence, initialize/load/list, prompt turn, and tool calls."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from harness_core.client.acp_history import (
    HEX_CONTRACT_FEATURES,
    HEX_CONTRACT_VERSION,
    ACPSession,
    SQLiteHistory,
    _bounded_tool_preview,
    _extract_tool_diff,
    _normalize_session_mode,
    _render_attachments,
    _sqlite3_module,
    _ThinkSplitter,
    build_conversation_history,
)
from harness_core.client.acp_standard import is_standard_initialize, standard_initialize_fields

from harness_core import __version__

logger = logging.getLogger(__name__)


class ACPSessionsMixin:
    """Mixin implementing initialize, session/*, tools/call, approvals, and subagents."""

    @property
    def _sessions_dir(self) -> Path:
        return self.workspace_root / ".hex" / "data" / "acp_sessions"

    def _session_path(self, session_id: str) -> Path | None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", session_id):
            return None
        return self._sessions_dir / f"{session_id}.json"

    def _session_dir_for(self, sess: ACPSession) -> Path:
        if sess.storage_dir is not None:
            return sess.storage_dir
        if isinstance(sess.history, SQLiteHistory):
            return sess.history.path.parent
        return self._sessions_dir

    def _persist_session(self, sess: ACPSession) -> bool:
        if self._session_path(sess.session_id) is None:
            return False
        session_dir = self._session_dir_for(sess)
        path = session_dir / f"{sess.session_id}.json"
        with self._persist_lock:
            try:
                history = sess.history
                if not isinstance(history, SQLiteHistory):
                    durable = SQLiteHistory(session_dir / "history.db", sess.session_id)
                    # Commit all legacy records first. A failed metadata replace
                    # leaves both the source JSON and its in-memory list intact.
                    durable.migrate(history)
                else:
                    durable = history
                session_dir.mkdir(parents=True, exist_ok=True)
                payload: dict[str, Any] = {
                    "session_id": sess.session_id,
                    "workspace_root": str(sess.workspace_root),
                    "model": sess.model,
                    "created_at": sess.created_at,
                    "updated_at": sess.updated_at,
                    "last_task_id": sess.last_task_id,
                    "history_store": "sqlite",
                    "title": sess.title,
                    "archived": sess.archived,
                    "pinned": sess.pinned,
                }
                # Slash mode switches inside project sessions are live-only
                # and reset to 'agent' on reload; only projectless chat
                # sessions persist their identity across restarts.
                if sess.projectless:
                    payload["projectless"] = True
                    payload["mode"] = "chat"
                tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(path)
                sess.history = durable
                return True
            except Exception as exc:
                logger.warning("Failed to persist ACP session %s: %s", sess.session_id, exc)
                return False

    def _load_session_from_disk(
        self, session_id: str, sessions_dir: Path | None = None
    ) -> ACPSession | None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", session_id):
            return None
        target_dir = sessions_dir or self._sessions_dir
        path = target_dir / f"{session_id}.json"
        if not path.is_file() and sessions_dir is None:
            try:
                from harness_core.storage.project_registry import ProjectRegistry

                for proj in ProjectRegistry().list_projects():
                    candidate_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                    candidate_path = candidate_dir / f"{session_id}.json"
                    if candidate_path.is_file():
                        target_dir = candidate_dir
                        path = candidate_path
                        break
            except Exception as exc:
                logger.debug("Project registry lookup failed while loading %s: %s", session_id, exc)
        if not path.is_file():
            return None
        with self._persist_lock:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["session_id"] != session_id:
                    raise ValueError("Session metadata identity does not match its path")
                if data.get("history_store") == "sqlite":
                    db_path = target_dir / "history.db"
                    if not db_path.is_file():
                        raise FileNotFoundError("Session history storage is missing")
                    history = SQLiteHistory(db_path, session_id)
                else:
                    history = data.get("history") or []
                created_ts = float(data.get("created_at") or time.time())
                raw_updated = data.get("updated_at")
                if raw_updated is None:
                    try:
                        raw_updated = max(created_ts, float(path.stat().st_mtime))
                    except OSError:
                        raw_updated = created_ts
                fallback_root = target_dir.parent.parent.parent if sessions_dir is not None else self.workspace_root
                raw_mode = data.get("mode")
                try:
                    loaded_mode = _normalize_session_mode(raw_mode) if raw_mode is not None else "agent"
                except ValueError:
                    loaded_mode = "agent"
                sess = ACPSession(
                    session_id=session_id,
                    workspace_root=Path(data.get("workspace_root") or fallback_root),
                    model=data.get("model", "default"),
                    mode=loaded_mode,
                    history=history,
                    created_at=created_ts,
                    updated_at=float(raw_updated),
                    last_task_id=data.get("last_task_id"),
                    title=str(data.get("title") or ""),
                    archived=bool(data.get("archived")),
                    pinned=bool(data.get("pinned")),
                    projectless=bool(data.get("projectless", False)),
                    storage_dir=target_dir,
                )
                if not isinstance(history, SQLiteHistory) and target_dir == self._sessions_dir:
                    self._persist_session(sess)
                return sess
            except Exception as exc:
                logger.warning("Failed to load ACP session %s from disk: %s", session_id, exc)
                return None

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("initialize params must be an object")
        requested_version = params.get("hexContractVersion")
        if requested_version is not None and (
            type(requested_version) is not int
            or requested_version < 1
            or requested_version > HEX_CONTRACT_VERSION
        ):
            raise ValueError(
                "hexContractVersion must be an integer between 1 and "
                f"{HEX_CONTRACT_VERSION}"
            )
        standard = is_standard_initialize(params)
        if standard:
            self._standard_acp = True
            client_capabilities = params.get("clientCapabilities")
            self._acp_client_capabilities = (
                dict(client_capabilities) if isinstance(client_capabilities, dict) else {}
            )
        result = {
            "protocolVersion": "2024-11-05",
            "protocolDialect": "hex-private-acp/1",
            "hexContractVersion": HEX_CONTRACT_VERSION,
            "capabilities": {
                "session": {
                    "streaming": True,
                    "cancel": True,
                    "history": True,
                    "loadSession": True,
                },
                "tools": {
                    "listChanged": False,
                },
                "prompts": {},
                "features": list(HEX_CONTRACT_FEATURES),
            },
            "serverInfo": {
                "name": "HEX",
                "version": __version__,
                "description": (
                    "HEX internal ACP-style dialect (hex-private-acp/1); not a "
                    "certified standard Agent Client Protocol implementation. "
                    "Zed/VSCode/Neovim/Cursor interop is unverified."
                ),
            },
        }
        if standard:
            result.update(standard_initialize_fields(__version__))
        return result

    def _handle_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_cwd = params.get("cwd") or params.get("rootUri")
        has_explicit_cwd = isinstance(raw_cwd, str) and bool(raw_cwd.strip())
        raw_mode = params.get("mode")
        mode = _normalize_session_mode(raw_mode) if raw_mode is not None else "agent"
        projectless = (not has_explicit_cwd) and mode == "chat"

        cwd_param = raw_cwd if has_explicit_cwd else str(self.workspace_root)
        if str(cwd_param).startswith("file://"):
            cwd_path = Path(str(cwd_param)[7:]).resolve()
        else:
            cwd_path = Path(cwd_param).resolve()

        session_id = f"acp_sess_{uuid.uuid4().hex[:12]}"
        model = params.get("model", "default")
        explicit_storage_dir: Path | None = None
        if not projectless and cwd_path != self.workspace_root and (cwd_path / ".hex").is_dir():
            explicit_storage_dir = cwd_path / ".hex" / "data" / "acp_sessions"
        sess = ACPSession(
            session_id=session_id,
            workspace_root=cwd_path,
            model=model,
            mode=mode,
            projectless=projectless,
            storage_dir=explicit_storage_dir,
        )

        with self._lock:
            self.sessions[session_id] = sess
        self._persist_session(sess)

        tools_count = len(self.orchestrator.gateway.tools) if hasattr(self.orchestrator, "gateway") else 26
        
        disk_skills_count = 0
        from harness_core.resources import bundled_skills_dir

        builtin_skills_dir = bundled_skills_dir()
        if builtin_skills_dir.is_dir():
            disk_skills_count = len(list(builtin_skills_dir.rglob("SKILL.md")))
        skills_count = disk_skills_count or 83

        cow_backend = getattr(self.orchestrator.cow, "backend_name", "apfs_clone") if hasattr(self.orchestrator, "cow") else "apfs_clone"

        router_model = getattr(getattr(self.orchestrator, "router", None), "cloud_model_id", None)
        active_model = model or router_model or ""

        from harness_core.client.tui import _resolve_provider_label, render_hex_splash
        provider_label = _resolve_provider_label(self.orchestrator, active_model)

        splash_text = render_hex_splash(
            self.orchestrator,
            model_id=active_model,
            workspace_root=cwd_path,
            session_id=session_id,
            enable_color=False,
        )

        return {
            "sessionId": session_id,
            "cwd": "" if projectless else str(cwd_path),
            "model": active_model,
            "mode": sess.mode,
            "provider": provider_label,
            "toolsCount": tools_count,
            "skillsCount": skills_count,
            "cowBackend": cow_backend,
            "splashText": splash_text,
        }

    def _validate_history_params(self, params: Any, allowed: set[str], *, identifier: str = "sessionId") -> None:
        if not isinstance(params, dict):
            raise ValueError("Session history params must be an object")
        if params.keys() - allowed:
            raise ValueError("Unknown session history parameter")
        sid = params.get(identifier)
        if not isinstance(sid, str) or len(sid) > 256 or self._session_path(sid) is None:
            raise ValueError(f"{identifier} must be a valid session identifier")

    @staticmethod
    def _history_integer(params: dict[str, Any], name: str, default: int, minimum: int, maximum: int) -> int:
        value = params.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
        return value

    def _existing_session(self, sid: str) -> ACPSession:
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        return sess

    def _durable_history(self, sess: ACPSession) -> SQLiteHistory:
        if not isinstance(sess.history, SQLiteHistory):
            if not self._persist_session(sess):
                raise OSError("Session history persistence unavailable; source retained")
        return sess.history

    def _session_id_for_task(self, task_id: str) -> str:
        matches: set[str] = set()
        scan_dirs: list[Path] = [self._sessions_dir]
        try:
            from harness_core.storage.project_registry import ProjectRegistry

            for proj in ProjectRegistry().list_projects():
                proj_sessions_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                if proj_sessions_dir not in scan_dirs:
                    scan_dirs.append(proj_sessions_dir)
        except Exception as exc:
            logger.debug("Project registry scan skipped for task lookup: %s", exc)
        for sdir in scan_dirs:
            db_path = sdir / "history.db"
            if db_path.is_file():
                # Read-only lookup cannot create storage when a resume entry is stale.
                conn = _sqlite3_module().connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
                try:
                    matches.update(row[0] for row in conn.execute(
                        "SELECT DISTINCT session_id FROM history WHERE task_id = ? LIMIT 2",
                        (task_id,),
                    ))
                finally:
                    conn.close()
        with self._lock:
            matches.update(sess.session_id for sess in self.sessions.values()
                           if not isinstance(sess.history, SQLiteHistory) and sess.has_task(task_id))
        if not matches:
            raise KeyError(f"Task not found in ACP session history: {task_id}")
        if len(matches) != 1:
            raise ValueError(f"Task maps to multiple ACP sessions: {task_id}")
        sid = matches.pop()
        self._validate_history_params({"sessionId": sid}, {"sessionId"})
        return sid

    def _emit_todo_update(self, sess: ACPSession, todos: Any) -> None:
        if not isinstance(todos, list):
            return
        wire_todos: list[dict[str, Any]] = []
        for item in todos[:200]:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "pending")
            if status not in ("pending", "in_progress", "completed", "cancelled"):
                continue
            wire_item: dict[str, Any] = {
                "id": str(item.get("id") or len(wire_todos) + 1),
                "content": str(item.get("content") or item.get("task") or "")[:4000],
                "status": status,
            }
            if item.get("parent") is not None:
                wire_item["parent"] = str(item["parent"])
            if item.get("updated_at") is not None:
                wire_item["updatedAt"] = str(item["updated_at"])
            wire_todos.append(wire_item)
        self._emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "todo",
                "todos": wire_todos,
            },
        })

    def _handle_session_load(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("Session history params must be an object")
        if ("sessionId" in params) == ("taskId" in params):
            raise ValueError("Exactly one of sessionId or taskId is required")
        identifier = "taskId" if "taskId" in params else "sessionId"
        allowed = {"sessionId", "taskId", "paged"}
        if getattr(self, "_standard_acp", False):
            # Standard ACP sends the workspace and MCP config with a load; the
            # workspace is already resolved by the server, so they are accepted
            # and ignored rather than rejected.
            allowed |= {"cwd", "mcpServers"}
        self._validate_history_params(params, allowed, identifier=identifier)
        paged = params.get("paged", False)
        if type(paged) is not bool:
            raise ValueError("paged must be a boolean")
        sid = self._session_id_for_task(params["taskId"]) if identifier == "taskId" else params["sessionId"]
        sess = self._existing_session(sid)
        with self._lock:
            self.sessions[sess.session_id] = sess
        # B41: approvals live only in memory, so a reloaded session must not
        # leave the client waiting on a request no turn is listening for.
        withdrawn = 0
        bridge = getattr(self, "approval_bridge", None)
        if bridge is not None and hasattr(bridge, "cancel_pending"):
            try:
                withdrawn = bridge.cancel_pending(
                    session_id=sess.session_id,
                    reason="Session reloaded; pending approval withdrawn and denied.",
                )
            except Exception as exc:
                logger.warning(
                    "Could not withdraw pending approvals for %s: %s", sess.session_id, exc
                )
        clarify_bridge = getattr(self, "clarify_bridge", None)
        if clarify_bridge is not None:
            try:
                clarify_bridge.cancel_pending(
                    session_id=sess.session_id,
                    reason="Session reloaded; pending clarification withdrawn.",
                )
            except Exception as exc:
                logger.warning(
                    "Could not withdraw pending clarifications for %s: %s", sess.session_id, exc
                )
        if not sess.projectless:
            workspace = sess.workspace_root.resolve()
            try:
                todo_path = (workspace / ".hex" / "todo.json").resolve()
                todo_path.relative_to(workspace)
                stored_todos = json.loads(todo_path.read_text(encoding="utf-8"))
            except FileNotFoundError as exc:
                logger.debug("No workspace todo.json present for %s: %s", sess.session_id, exc)
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("Could not hydrate todos for %s: %s", sess.session_id, exc)
            else:
                if isinstance(stored_todos, list):
                    self._emit_todo_update(sess, stored_todos)
        result = {
            "sessionId": sess.session_id,
            "cwd": "" if sess.projectless else str(sess.workspace_root),
            "model": sess.model,
            "mode": sess.mode,
            "pendingApprovalsWithdrawn": withdrawn,
        }
        if paged:
            history = self._durable_history(sess)
            return history.page(len(history), 32, result)
        result.update(historyCount=len(sess.history), history=list(sess.history))
        return result

    def _handle_session_history(self, params: dict[str, Any]) -> dict[str, Any]:
        self._validate_history_params(params, {"sessionId", "before", "limit"})
        limit = self._history_integer(params, "limit", 32, 1, 32)
        # Validate even before looking up storage, without treating bool as int.
        before = self._history_integer(params, "before", 0, 0, 2**31 - 1)
        history = self._durable_history(self._existing_session(params["sessionId"]))
        return history.page(before if "before" in params else len(history), limit)

    def _handle_session_history_content(self, params: dict[str, Any]) -> dict[str, Any]:
        self._validate_history_params(params, {"sessionId", "turnIndex", "field", "offset", "limit"})
        if "turnIndex" not in params:
            raise ValueError("turnIndex is required")
        index = self._history_integer(params, "turnIndex", 0, 0, 2**31 - 1)
        name = params.get("field")
        if not isinstance(name, str) or name not in {"prompt", "response"}:
            raise ValueError("field must be prompt or response")
        offset = self._history_integer(params, "offset", 0, 0, 2**31 - 1)
        limit = self._history_integer(params, "limit", 4096, 1, 4096)
        history = self._durable_history(self._existing_session(params["sessionId"]))
        return history.content(index, name, offset, limit)

    def _append_history(self, sess: ACPSession, record: dict[str, Any]) -> None:
        with self._persist_lock:
            sess.history.append(record)
            sess.updated_at = time.time()
            self._persist_session(sess)

    def _handle_session_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        if type(params.get("pagedResponse", False)) is not bool:
            raise ValueError("pagedResponse must be a boolean")
        sid = params.get("sessionId")
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None and sid:
            sess = self._load_session_from_disk(sid)
            if sess is not None:
                with self._lock:
                    self.sessions[sid] = sess
        if sess is None:
            # Auto-create session if client provided prompt without explicit new
            sess = ACPSession(
                session_id=sid or f"acp_sess_{uuid.uuid4().hex[:12]}",
                workspace_root=self.workspace_root,
            )
            with self._lock:
                self.sessions[sess.session_id] = sess
            self._persist_session(sess)

        if sess.running:
            clarify_bridge = getattr(self, "clarify_bridge", None)
            if clarify_bridge is not None and hasattr(clarify_bridge, "cancel_pending"):
                clarify_bridge.cancel_pending(
                    task_id=sess.last_task_id,
                    session_id=sid,
                    reason="Superseded by a new prompt; clarification withdrawn.",
                )
            raise ValueError(
                "A turn is already running in this session; wait for completion or send session/cancel."
            )

        if "mode" in params and params.get("mode") is not None:
            previous_mode = sess.mode
            sess.mode = _normalize_session_mode(params.get("mode"))
            if sess.mode != previous_mode:
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sess.session_id,
                        "updateType": "mode",
                        "mode": sess.mode,
                    },
                })

        prompt_data = params.get("prompt")
        prompt_text = ""
        if isinstance(prompt_data, str):
            prompt_text = prompt_data
        elif isinstance(prompt_data, list):
            for part in prompt_data:
                if isinstance(part, dict) and part.get("type") == "text":
                    prompt_text += part.get("text", "")
        elif isinstance(prompt_data, dict):
            prompt_text = prompt_data.get("text", str(prompt_data))
        prompt_text += _render_attachments(params.get("attachments"))

        # Cancellation is per-turn: a cancelled turn does not poison the session.
        sess.cancelled = False
        sess.cancel_ack.set()
        sess.running = True
        try:
            return self._execute_prompt_turn(sess, params, prompt_text)
        finally:
            sess.running = False
            self._persist_session(sess)

    def _build_turn_callbacks(
        self,
        sess: ACPSession,
        task_id: str,
        paged_response: bool,
        active_tool_calls: dict[str, str],
        turn_tool_events: list[dict[str, Any]],
    ) -> tuple[Any, Any, Any, Any, dict[str, bool]]:
        stream_state = {"streamed": False}
        splitter = _ThinkSplitter()

        def stream_cb(chunk: str) -> None:
            if not chunk or sess.cancelled:
                return
            for kind, text in splitter.feed(chunk):
                if not text or sess.cancelled:
                    return
                stream_state["streamed"] = True
                update_type = "agent_thought" if kind == "thought" else "agent_response"
                step = 4096 if (paged_response and kind == "answer") else len(text)
                for offset in range(0, len(text), step):
                    if sess.cancelled:
                        return
                    self._emit({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sess.session_id,
                            "updateType": update_type,
                            "delta": text[offset:offset + step],
                        },
                    })

        def flush_splitter() -> None:
            for kind, text in splitter.flush():
                if not text or sess.cancelled:
                    return
                stream_state["streamed"] = True
                update_type = "agent_thought" if kind == "thought" else "agent_response"
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sess.session_id,
                        "updateType": update_type,
                        "delta": text,
                    },
                })

        def tool_cb(event_type: str, tool_id: str, payload: Any, dur_ms: int = 0) -> None:
            if sess.cancelled:
                return
            if event_type == "start":
                call_id = f"{tool_id}_{int(time.time() * 1000)}"
                active_tool_calls[tool_id] = call_id
            else:
                call_id = active_tool_calls.pop(tool_id, f"{tool_id}_{int(time.time() * 1000)}")

            tool = {
                "eventType": event_type,
                "toolId": tool_id,
                "callId": call_id,
                "durationMs": dur_ms,
                "payload": _bounded_tool_preview(payload, error=event_type == "error"),
            }
            diff = _extract_tool_diff(payload) if event_type != "start" else None
            if diff:
                tool["diff"] = diff
            if event_type != "start":
                turn_tool_events.append({
                    "tool": tool_id,
                    "event": event_type,
                    "payload": tool["payload"],
                    "durationMs": dur_ms,
                })
                del turn_tool_events[:-30]
                if isinstance(payload, dict) and tool_id == "todo" and isinstance(payload.get("todos"), list):
                    self._emit_todo_update(sess, payload["todos"])
                elif event_type == "complete" and isinstance(payload, dict) and isinstance(payload.get("plan"), dict):
                    plan = payload["plan"]
                    plan_path = str(plan.get("path") or "")
                    if plan_path.startswith(".hex/plans/") and plan_path.endswith(".md"):
                        self._emit({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sess.session_id,
                                "updateType": "plan",
                                "plan": {
                                    "path": plan_path,
                                    "title": str(plan.get("title") or "Implementation Plan")[:300],
                                    "markdown": str(plan.get("markdown") or ""),
                                },
                            },
                        })
                tool["taskId"] = task_id
                ledger_call_id = payload.get("_call_id") if isinstance(payload, dict) else None
                if not ledger_call_id and event_type == "error":
                    exc = sys.exc_info()[1]
                    if getattr(exc, "_hex_task_id", None) == task_id:
                        ledger_call_id = getattr(exc, "_hex_ledger_call_id", None)
                if isinstance(ledger_call_id, str) and ledger_call_id:
                    tool["ledgerCallId"] = ledger_call_id

            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "tool",
                    "tool": tool,
                },
            })

        def title_cb(new_title: str) -> None:
            cleaned = str(new_title or "").strip()[:120]
            if not cleaned:
                return
            sess.title = cleaned
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "title",
                    "title": cleaned,
                },
            })

        return stream_cb, flush_splitter, tool_cb, title_cb, stream_state

    def _extract_deliverable(self, task_id: str, exec_res: dict[str, Any]) -> Any:
        deliverable = (
            exec_res.get("payload", {}).get("result")
            or exec_res.get("deliverable")
            or exec_res.get("result")
        )
        if not deliverable and hasattr(self.orchestrator, "ledger"):
            try:
                db_task = self.orchestrator.ledger.get_task(task_id)
                if db_task:
                    deliverable = (
                        db_task.get("deliverable")
                        or (db_task.get("payload") or {}).get("result")
                        or db_task.get("result")
                    )
            except Exception as exc:
                logger.debug("Deliverable ledger lookup failed for task %s: %s", task_id, exc)
        return deliverable

    def _execute_prompt_turn(
        self, sess: ACPSession, params: dict[str, Any], prompt_text: str
    ) -> dict[str, Any]:
        start_t = time.time()
        if not isinstance(sess.history, SQLiteHistory):
            self._persist_session(sess)

        conversation_history = build_conversation_history(sess.history)

        from harness_core.core.models import TaskSubmitRequest
        from harness_core.storage import compute_project_id

        exec_mode = str(params.get("execution_mode") or "react_loop")
        team_session_id = self._team_prompt_session(params, sess.workspace_root)
        constraints = {
            "surface": "acp",
            "conversation_id": sess.session_id,
            "conversation_history": conversation_history,
            "mode": sess.mode,
        }
        if team_session_id is not None:
            constraints["team_project_session_id"] = team_session_id
        task_req = TaskSubmitRequest(
            goal=prompt_text,
            project_id=compute_project_id(sess.workspace_root),
            execution_mode=exec_mode,
            mode=sess.mode,
            workspace_root=str(sess.workspace_root),
            constraints=constraints,
        )
        sub_res = self.orchestrator.submit_task(task_req)
        task_id = sub_res["task_id"]
        sess.last_task_id = task_id

        paged_response = params.get("pagedResponse", False)
        active_tool_calls: dict[str, str] = {}
        turn_tool_events: list[dict[str, Any]] = []
        stream_cb, flush_splitter, tool_cb, title_cb, stream_state = self._build_turn_callbacks(
            sess, task_id, paged_response, active_tool_calls, turn_tool_events
        )

        import inspect
        exec_kwargs: dict[str, Any] = {
            "stream_callback": stream_cb,
            "tool_callback": tool_cb,
        }
        try:
            sig = inspect.signature(self.orchestrator.execute_task)
            if "title_callback" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                exec_kwargs["title_callback"] = title_cb
        except Exception as exc:
            logger.debug("Could not inspect orchestrator.execute_task signature: %s", exc)

        exec_res = self.orchestrator.execute_task(task_id, **exec_kwargs)
        flush_splitter()

        raw_status = exec_res.get("status", "COMPLETED")
        status_str = "completed" if raw_status in ("SUCCEEDED", "COMPLETED") else raw_status.lower()
        if status_str == "canceled" or sess.cancelled:
            status_str = "cancelled"

        if status_str == "cancelled":
            sess.cancel_ack.wait(timeout=5.0)
            terminal_reason = "Session execution was cancelled."
            self._append_history(sess, {
                "task_id": task_id,
                "prompt": prompt_text,
                "status": status_str,
                "response": terminal_reason,
                "duration": time.time() - start_t,
                "tool_calls": list(turn_tool_events),
            })
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "status",
                    "status": "Cancelled",
                },
            })
            return {
                "sessionId": sess.session_id,
                "status": "cancelled",
                "content": [{"type": "text", "text": terminal_reason}],
                "taskId": task_id,
            }

        streamed = stream_state["streamed"]
        if streamed:
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sess.session_id,
                    "updateType": "stream_end",
                    "status": "Ready",
                },
            })

        deliverable = self._extract_deliverable(task_id, exec_res)
        terminal_reason = (
            deliverable
            or exec_res.get("terminal_reason")
            or exec_res.get("model_response")
            or "Task completed."
        )

        self._append_history(sess, {
            "task_id": task_id,
            "prompt": prompt_text,
            "status": status_str,
            "response": terminal_reason,
            "duration": time.time() - start_t,
            "tool_calls": list(turn_tool_events),
        })

        terminal_text = str(terminal_reason)
        response_chars = len(terminal_text)
        turn_index = len(sess.history) - 1
        paged_final = paged_response and not streamed and response_chars > 4096
        if paged_final:
            stream_cb(terminal_text)

        update_notif: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "status",
                "status": "Ready",
            },
        }
        if not streamed and not paged_final:
            update_notif["params"]["delta"] = terminal_text

        usage = self._last_turn_usage()
        if usage:
            update_notif["params"]["usage"] = usage
        self._emit(update_notif)

        response_metadata: dict[str, Any] = {}
        if paged_response and response_chars > 4096:
            response_metadata = {"responseChars": response_chars, "turnIndex": turn_index}
            terminal_text = terminal_text[:4096] + f"\n[Full response: /history-turn {turn_index} response]"

        return {
            "sessionId": sess.session_id,
            "status": status_str,
            "content": [{"type": "text", "text": terminal_text}],
            "taskId": task_id,
            **response_metadata,
        }

    def _last_turn_usage(self) -> dict[str, Any] | None:
        """CamelCase usage payload for the terminal session/update status.

        Reads the router's last_usage snapshot; returns None when the runtime
        has not recorded a routed call, so the desktop gauge stays empty
        instead of showing fabricated numbers.
        """
        router = getattr(getattr(self, "orchestrator", None), "router", None)
        last_usage = getattr(router, "last_usage", None)
        if not last_usage:
            return None
        usage: dict[str, Any] = {
            "inputTokens": int(last_usage.get("input_tokens") or 0),
            "outputTokens": int(last_usage.get("output_tokens") or 0),
        }
        model_id = last_usage.get("model_id")
        if model_id:
            usage["modelId"] = str(model_id)
            try:
                from harness_core.models.model_metadata import get_model_context_length

                context_limit = get_model_context_length(str(model_id), allow_network=False)
                if context_limit:
                    usage["contextLimit"] = int(context_limit)
            except Exception as exc:
                logger.debug("Could not resolve context limit for %s: %s", model_id, exc)
        return usage

    def _handle_session_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId")
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        sess.cancelled = True

        # B48: wake any blocking approval wait bound to this session/task so the
        # turn stops promptly instead of blocking until the approval timeout.
        bridge = getattr(self, "approval_bridge", None)
        if bridge is not None and hasattr(bridge, "cancel_pending"):
            try:
                bridge.cancel_pending(task_id=sess.last_task_id, session_id=sid)
            except Exception as exc:
                logger.debug("ACP cancel could not withdraw approvals for %s: %s", sid, exc)

        clarify_bridge = getattr(self, "clarify_bridge", None)
        if clarify_bridge is not None and hasattr(clarify_bridge, "cancel_pending"):
            try:
                clarify_bridge.cancel_pending(task_id=sess.last_task_id, session_id=sid)
            except Exception as exc:
                logger.debug("ACP cancel could not withdraw clarifications for %s: %s", sid, exc)

        # Reach the active execution: cooperative cancel flag + ledger
        # transition + CoW rollback of the uncommitted workspace layer.
        tid = sess.last_task_id
        if tid and sess.running and hasattr(self.orchestrator, "cancel_task"):
            sess.cancel_ack.clear()
            try:
                from harness_core.core.models import TaskState

                task = None
                ledger = getattr(self.orchestrator, "ledger", None)
                if ledger is not None:
                    task = ledger.get_task(tid)
                terminal = task is not None and TaskState(task["status"]).is_terminal
                if not terminal:
                    self.orchestrator.cancel_task(tid, actor="acp")
            except Exception as exc:
                logger.debug("ACP cancel could not reach task %s: %s", tid, exc)

        self._persist_session(sess)
        return {"sessionId": sid, "cancelled": True}

    def _handle_session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            known = dict(self.sessions)

        def summary(sess: ACPSession) -> dict[str, Any]:
            item = {
                "sessionId": sess.session_id,
                "cwd": "" if sess.projectless else str(sess.workspace_root),
                "model": sess.model,
                "created_at": sess.created_at,
                "updated_at": sess.updated_at,
                "turns": len(sess.history),
                "title": sess.title,
                "archived": sess.archived,
                "pinned": sess.pinned,
            }
            if sess.mode != "agent":
                item["mode"] = sess.mode
            return item

        sess_list = [summary(sess) for sess in known.values()]
        seen_ids = set(known.keys())
        scan_dirs: list[Path] = [self._sessions_dir]
        try:
            from harness_core.storage.project_registry import ProjectRegistry

            for proj in ProjectRegistry().list_projects():
                proj_sessions_dir = Path(proj.path) / ".hex" / "data" / "acp_sessions"
                if proj_sessions_dir not in scan_dirs:
                    scan_dirs.append(proj_sessions_dir)
        except Exception as exc:
            logger.debug("Skipping project registry scan in session/list: %s", exc)
        # Inactive sessions contribute only metadata, never retained transcripts.
        for sdir in scan_dirs:
            if sdir.is_dir():
                for path in sorted(sdir.glob("*.json")):
                    if path.stem not in seen_ids:
                        sess = self._load_session_from_disk(path.stem, sessions_dir=sdir)
                        if sess is not None:
                            seen_ids.add(path.stem)
                            sess_list.append(summary(sess))
                        del sess
        sess_list.sort(
            key=lambda item: (
                bool(item.get("pinned")),
                float(item.get("updated_at") or item.get("created_at") or 0.0),
            ),
            reverse=True,
        )
        return {"sessions": sess_list}

    def _session_for_meta_update(self, session_id: Any) -> ACPSession:
        if not isinstance(session_id, str) or self._session_path(session_id) is None:
            raise ValueError(f"sessionId must be a valid session identifier, got {session_id!r}")
        return self._existing_session(session_id)

    def _handle_session_rename(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        title = params.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        title = title.strip()[:200]
        with self._lock:
            sess.title = title
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; rename retained in memory only")
        return {"sessionId": sess.session_id, "title": sess.title}

    def _handle_session_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        session_id = sess.session_id
        for bridge in (self.approval_bridge, self.clarify_bridge):
            if bridge is not None and hasattr(bridge, "cancel_pending"):
                bridge.cancel_pending(
                    task_id=sess.last_task_id,
                    session_id=session_id,
                    reason="Session deleted; pending interaction withdrawn.",
                )
        with self._lock:
            self.sessions.pop(session_id, None)
        path = (
            (sess.storage_dir / f"{session_id}.json")
            if sess.storage_dir is not None
            else self._session_path(session_id)
        )
        errors: list[str] = []
        if isinstance(sess.history, SQLiteHistory):
            try:
                sess.history.delete_all()
            except Exception as exc:
                errors.append(f"history: {exc}")
        if path is not None and path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                errors.append(f"metadata: {exc}")
        if errors:
            raise OSError("Session delete partially failed: " + "; ".join(errors))
        return {"sessionId": session_id, "deleted": True}

    def _handle_session_archive(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        archived = bool(params.get("archived", True))
        with self._lock:
            sess.archived = archived
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; archive retained in memory only")
        return {
            "sessionId": sess.session_id,
            "archived": sess.archived,
            "pinned": sess.pinned,
        }

    def _handle_session_pin(self, params: dict[str, Any]) -> dict[str, Any]:
        sess = self._session_for_meta_update(params.get("sessionId"))
        pinned = bool(params.get("pinned", True))
        with self._lock:
            sess.pinned = pinned
        if not self._persist_session(sess):
            raise OSError("Session persistence unavailable; pin retained in memory only")
        return {
            "sessionId": sess.session_id,
            "archived": sess.archived,
            "pinned": sess.pinned,
        }

    def _ensure_tools_call_task(self, *, force_refresh: bool = False) -> str:
        """Ledger task backing direct tools/call so gateway policy always applies."""
        ledger = self.orchestrator.ledger
        with self._lock:
            task_id = None if force_refresh else self._tools_call_task_id
            if task_id is not None:
                try:
                    if ledger.get_task(task_id) is None:
                        task_id = None
                except Exception:
                    task_id = None
            if task_id is None:
                record = ledger.submit_task({
                    "goal": "ACP direct tools/call",
                    "execution_mode": "standard",
                    "workspace_root": str(self.workspace_root),
                })
                task_id = record["task_id"]
                self._tools_call_task_id = task_id
                self._tools_call_seq = 0
            return task_id

    def _handle_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.gateway import ApprovalRequiredInterrupt, PolicyBlockedError

        name = params.get("name")
        args = params.get("arguments") or {}
        if not name:
            raise ValueError("Tool call missing 'name' parameter")

        gateway = self.orchestrator.gateway
        if name not in gateway.tools:
            raise KeyError(f"Unknown tool: {name}")

        def _invoke_with_task(force_refresh: bool = False) -> dict[str, Any]:
            task_id = self._ensure_tools_call_task(force_refresh=force_refresh)
            with self._lock:
                self._tools_call_seq += 1
                seq = self._tools_call_seq
            return gateway.invoke(
                task_id=task_id,
                attempt_id="att_acp_tools",
                step_id="acp_tools_call",
                sequence_in_step=seq,
                tool_id=name,
                args=args,
                workspace_dir=self.workspace_root,
            )

        # Mandatory gateway boundary (B02): policy, approval, and journaling
        # run inside invoke(); handlers are never dispatched directly here.
        try:
            try:
                inv_res = _invoke_with_task()
            except KeyError as exc:
                if "Task not found:" not in str(exc):
                    raise
                inv_res = _invoke_with_task(force_refresh=True)
        except PolicyBlockedError as exc:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"ok": False, "error": f"Denied by gateway policy: {exc}"},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }
        except ApprovalRequiredInterrupt as exc:
            approval_id = exc.approval_record.get("approval_id", "unknown")
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "ok": False,
                                "error": (
                                    f"Tool '{name}' requires owner approval before execution "
                                    f"(approval_id={approval_id}); no side effects were performed."
                                ),
                                "approvalId": approval_id,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(inv_res, ensure_ascii=False, default=str),
                }
            ]
        }

    def _handle_session_approval_decision(self, params: dict[str, Any]) -> dict[str, Any]:
        approval_id = params.get("approvalId") or params.get("approval_id")
        decision = (params.get("decision") or "reject").lower()
        reason = params.get("reason", "")
        ttl = params.get("leaseTtlSeconds", params.get("lease_ttl_seconds"))
        if not approval_id:
            raise ValueError("approvalId is required")

        with self._lock:
            self.pending_approvals[approval_id] = {
                "decision": decision,
                "reason": reason,
                "timestamp": time.time(),
                "status": "decided",
            }

        if self.approval_bridge is not None:
            outcome = self.approval_bridge.resolve(approval_id, decision, reason or None, ttl)
        else:
            from harness_core.client.acp_approval import _APPROVE_ONCE, _APPROVE_SCOPE, _DENY

            if decision not in _APPROVE_ONCE | _APPROVE_SCOPE | _DENY:
                raise ValueError(f"Unknown approval decision: {decision!r}")
            outcome = {"applied": False, "outcome": None, "lease_id": None, "lease_ttl_seconds": None}

        # B35: distinguish a late decision against an already closed approval
        # (expired/canceled/resolved) from a genuinely unknown id ("acknowledged").
        if outcome["applied"]:
            status = "applied"
        else:
            status = outcome.get("closed_reason") or "acknowledged"

        return {
            "approvalId": approval_id,
            "decision": decision,
            "status": status,
            "applied": outcome["applied"],
            "outcome": outcome["outcome"],
            "leaseId": outcome["lease_id"],
            "leaseTtlSeconds": outcome["lease_ttl_seconds"],
        }

    def _handle_session_clarify_response(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("session/clarifyResponse params must be an object")
        if params.keys() - {"sessionId", "clarifyId", "answer", "selectedOption", "skipped"}:
            raise ValueError("Unknown session/clarifyResponse parameter")
        clarify_id = params.get("clarifyId")
        if not isinstance(clarify_id, str) or not re.fullmatch(r"clr_[A-Za-z0-9]+", clarify_id):
            raise ValueError("clarifyId must be a valid clarification identifier")
        answer = params.get("answer", "")
        selected_option = params.get("selectedOption")
        skipped = params.get("skipped", False)
        if not isinstance(answer, str) or "\x00" in answer:
            raise ValueError("answer must be a string")
        if selected_option is not None and not isinstance(selected_option, str):
            raise ValueError("selectedOption must be a string when provided")
        if type(skipped) is not bool:
            raise ValueError("skipped must be a boolean")
        sid = params.get("sessionId")
        if not isinstance(sid, str) or self._session_path(sid) is None:
            raise ValueError("sessionId must be a valid session identifier")
        sess = self._existing_session(sid)
        bridge = self.clarify_bridge
        if bridge is None:
            raise RuntimeError("Interactive clarification is unavailable")
        outcome = bridge.resolve(
            clarify_id,
            session_id=sess.session_id,
            answer=answer,
            selected_option=selected_option,
            skipped=skipped,
        )
        if outcome.get("error"):
            raise ValueError(str(outcome["error"]))
        return {
            "clarifyId": clarify_id,
            "status": "applied" if outcome.get("applied") else (
                outcome.get("closed_reason") or "acknowledged"
            ),
            "applied": bool(outcome.get("applied")),
        }

    def _handle_session_tool_result(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("session/toolResult params must be an object")
        if params.keys() - {"sessionId", "taskId", "callId", "offset", "limit"}:
            raise ValueError("Unknown session/toolResult parameter")
        for key in ("sessionId", "taskId", "callId"):
            value = params.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"{key} must be a nonempty string of at most 256 characters")
        sid, task_id, call_id = params["sessionId"], params["taskId"], params["callId"]
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)
        if sess is None:
            raise KeyError(f"Session not found: {sid}")
        if task_id != sess.last_task_id and not sess.has_task(task_id):
            raise KeyError("Task does not belong to this session")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None:
            raise KeyError("Tool result storage unavailable")
        return ledger.get_tool_result_page(
            task_id, call_id, offset=params.get("offset", 0), limit=params.get("limit", 4096)
        )

    def _handle_session_subagents(self, params: dict[str, Any]) -> dict[str, Any]:
        """Structured subagent telemetry for this session's own tasks.

        The cockpit's agents rail and drill-down modal render from this, so it
        reports only what the SubagentManager recorded — never invented activity.
        """
        sid = params.get("sessionId") or params.get("session_id") or "default"
        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = self._load_session_from_disk(sid)

        task_ids: set[str] = set()
        if sess is not None:
            if sess.last_task_id:
                task_ids.add(str(sess.last_task_id))
            task_ids.update(sess.task_ids())

        records: list[dict[str, Any]] = []
        mgr = getattr(self.orchestrator, "subagent_manager", None)
        if mgr is not None and task_ids:
            for rec in mgr.list_active_subagents():
                if rec.get("parent_task_id") not in task_ids:
                    continue
                try:
                    full = mgr.get_subagent_status(rec["subagent_id"])
                except Exception:
                    full = dict(rec)
                records.append(self._subagent_wire(full))
        return {"sessionId": sid, "subagents": records}

    @staticmethod
    def _subagent_wire(rec: dict[str, Any]) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "subagentId": rec.get("subagent_id", ""),
            "parentTaskId": rec.get("parent_task_id", ""),
            "role": rec.get("role", "general"),
            "goal": rec.get("goal", ""),
            "depth": int(rec.get("depth") or 0),
            "status": rec.get("status", "pending"),
            "startedAt": float(rec.get("started_at") or 0.0),
            "endedAt": rec.get("ended_at"),
            "interrupted": bool(rec.get("interrupted")),
            "toolCallsCount": int(rec.get("tool_calls_count") or 0),
        }
        result = rec.get("result")
        if result:
            wire["result"] = {
                "status": result.get("status", wire["status"]),
                "summary": result.get("summary", ""),
                "findings": list(result.get("findings") or []),
                "diffSummary": result.get("diff_summary", ""),
                "artifacts": list(result.get("artifacts") or []),
                "durationSeconds": float(result.get("duration_seconds") or 0.0),
                "error": result.get("error"),
            }
        return wire
