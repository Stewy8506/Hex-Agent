"""HEX private ACP-style JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harness_core.client.acp_cloud_teams import (
    ACPCloudTeamsMixin,
    _team_optional_text,
    _team_text,
    _team_text_list,
)
from harness_core.client.acp_commands import ACPCommandsMixin
from harness_core.client.acp_config_tools import (
    CONFIG_REVISION_CONFLICT,
    CONFIG_SCHEMA,
    CONFIG_SCHEMA_VERSION,
    EXTENSION_CREDENTIAL_MAX_LENGTH,
    EXTENSION_REVISION_CONFLICT,
    MCP_ENV_KEY_RE,
    MCP_MAX_COMMAND_PARTS,
    MCP_MAX_ENTRIES,
    MCP_SERVER_ID_RE,
    MCP_TEXT_MAX_LENGTH,
    PROVIDER_CREDENTIAL_MAX_LENGTH,
    ACPConfigToolsMixin,
    ConfigRevisionConflict,
)
from harness_core.client.acp_history import (
    _MAX_ATTACHMENT_BYTES,
    _MAX_ATTACHMENT_TOTAL_BYTES,
    _MAX_ATTACHMENTS,
    _SECRET_TEXT_NAMES,
    _SESSION_MODES,
    _THINK_CLOSE,
    _THINK_OPEN,
    _TOOL_DIFF_MAX_CHARS,
    CONFIG_TEXT_MAX_LENGTH,
    HEX_CONTRACT_FEATURES,
    HEX_CONTRACT_VERSION,
    ACPSession,
    SQLiteHistory,
    _bounded_tool_preview,
    _extract_tool_diff,
    _normalize_session_mode,
    _redact_sensitive_text,
    _render_attachments,
    _sanitize_provider_endpoint,
    _ThinkSplitter,
    _validate_provider_endpoint,
    build_conversation_history,
)
from harness_core.client.acp_sessions import ACPSessionsMixin
from harness_core.client.acp_standard import ACPStandardClientMixin, standard_update

from harness_core.extensions.errors import ExtensionRevisionConflict
from harness_core.i18n import t as _i18n_t

logger = logging.getLogger(__name__)

_SUPPORTED_METHODS = (
    "initialize", "ping",
    "session/new", "session/load", "session/list", "session/models",
    "session/prompt", "session/cancel", "session/command",
    "session/history", "session/historyContent", "session/toolResult",
    "session/subagents", "session/approvalDecision", "session/clarifyResponse",
    "session/rename", "session/delete", "session/archive", "session/pin",
    "project/list", "project/add", "project/switch", "project/remove",
    "tools/list", "tools/call", "tools/policy/get", "tools/policy/set",
    "skills/list",
    "extensions/list", "extensions/get", "extensions/setEnabled",
    "extensions/install", "extensions/uninstall", "extensions/health",
    "extensions/search", "extensions/update", "extensions/updates/check",
    "extensions/sources/list", "extensions/sources/add", "extensions/sources/remove",
    "extensions/lock", "extensions/lock/read", "extensions/lock/sync",
    "extensions/credentials/set", "extensions/credentials/delete",
    "mcp/servers/list", "mcp/servers/save", "mcp/servers/remove",
    "config/get", "config/set",
    "providers/list", "providers/credentials/set", "providers/credentials/delete",
    "providers/endpoint/set",
    "cloud/auth/status", "cloud/auth/register", "cloud/auth/login",
    "cloud/auth/logout", "cloud/devices/list", "cloud/devices/revoke",
    "cloud/update/check", "cloud/config/evaluate",
    "cloud/signal/start", "cloud/signal/stop", "cloud/signal/status",
    "cloud/sync/status", "cloud/sync/run",
    "cloud/telemetry/status", "cloud/telemetry/record", "cloud/telemetry/latency",
    "cloud/support/create", "cloud/support/list",
    "cloud/notifications/set",
    "cloud/tasks/list", "cloud/tasks/submit", "cloud/tasks/cancel",
    "cloud/vault/push", "cloud/vault/pull", "cloud/vault/status", "cloud/vault/activate",
    "team/status", "team/start", "team/stop", "team/connect", "team/handoff",
    "team/disconnect", "team/flush", "team/activity/status",
    "team/scope/claim", "team/scope/release", "team/scope/renew",
    "team/blackboard/note", "team/contract/change", "team/peer/query",
    "team/approval/status", "team/approval/respond",
    "team/task/offer", "team/task/claim", "team/task/list",
    "team/conflict/report", "team/replication/doctor", "team/replication/prune",
)


_VALUE_TYPE_ERROR_METHODS = frozenset({
    "initialize", "config/set", "providers/list",
    "providers/credentials/set", "providers/credentials/delete",
    "providers/endpoint/set", "tools/policy/set",
    "skills/list", "extensions/list", "extensions/get",
    "extensions/setEnabled", "extensions/install",
    "extensions/search", "extensions/update", "extensions/updates/check",
    "extensions/sources/list", "extensions/sources/add", "extensions/sources/remove",
    "extensions/lock", "extensions/lock/read", "extensions/lock/sync",
    "extensions/uninstall", "extensions/health",
    "extensions/credentials/set", "extensions/credentials/delete",
    "mcp/servers/list", "mcp/servers/save", "mcp/servers/remove",
    "cloud/tasks/list", "cloud/tasks/submit", "cloud/tasks/cancel",
    "maintenance/gcPreview", "maintenance/gcRun",
    "maintenance/storageBreakdown", "maintenance/cleanArtifacts",
    "session/toolResult", "session/load", "session/history",
    "session/historyContent", "session/approvalDecision",
    "project/list", "project/add", "project/switch", "project/remove",
    "team/activity/status", "team/scope/claim",
    "team/scope/release", "team/scope/renew",
    "team/blackboard/note", "team/contract/change",
    "team/peer/query", "team/handoff", "team/approval/status",
    "team/approval/respond", "team/task/offer",
    "team/task/claim", "team/task/list",
    "team/conflict/report", "team/replication/doctor",
    "team/replication/prune",
})


class ACPServer(ACPCloudTeamsMixin, ACPConfigToolsMixin, ACPCommandsMixin, ACPSessionsMixin, ACPStandardClientMixin):
    """HEX private ACP-style JSON-RPC 2.0 stdio server (not certified standard ACP)."""

    def __init__(
        self,
        orchestrator: Any | None = None,
        workspace_root: Path | str | None = None,
        config_dir: Path | str | None = None,
    ) -> None:
        self.workspace_root = (
            Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
        )
        self.config_dir = (
            Path(config_dir).expanduser().resolve()
            if config_dir
            else (Path.home() / ".hex")
        )
        self._orchestrator = orchestrator
        self.sessions: dict[str, ACPSession] = {}
        self.pending_approvals: dict[str, Any] = {}
        self.approval_bridge: Any | None = None
        self.clarify_bridge: Any | None = None
        self._lock = threading.Lock()
        self._config_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._persist_lock = threading.RLock()
        self._tools_call_task_id: str | None = None
        self._tools_call_seq = 0
        self._turn_threads: list[threading.Thread] = []
        self._shutting_down = False
        self._cloud_account: Any | None = None
        self._signal_link: Any | None = None
        self._transport_broker: Any | None = None
        self._signal_lock = threading.RLock()
        self._team_runtimes: dict[str, Any] = {}
        self._team_lock = threading.RLock()
        self._model_catalog_cache: dict[tuple[str, str, str, str, str], tuple[float, dict[str, Any]]] = {}
        self._model_catalog_cache_ttl: float = 60.0
        self._model_catalog_lock = threading.Lock()
        self._standard_acp = False
        self._acp_client_capabilities: dict[str, Any] = {}
        self._client_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._client_pending_lock = threading.Lock()
        self._client_request_seq = 0


    def _emit(self, obj: dict[str, Any]) -> None:
        """Serialize one JSON-RPC message to stdout (thread-safe).

        In standard-ACP mode every ``session/update`` also carries the
        standard ``update`` object, while HEX's private fields stay intact.
        """
        if (
            getattr(self, "_standard_acp", False)
            and obj.get("method") == "session/update"
            and isinstance(obj.get("params"), dict)
            and "update" not in obj["params"]
        ):
            mapped = standard_update(obj["params"])
            if mapped is not None:
                obj = {**obj, "params": {**obj["params"], "update": mapped}}
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            sys.stdout.write(data)
            sys.stdout.flush()


    @property
    def orchestrator(self) -> Any:
        if self._orchestrator is None:
            from harness_core.core.orchestrator import HarnessOrchestrator
            data_dir = self.workspace_root / ".hex" / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            self._orchestrator = HarnessOrchestrator(
                data_dir=data_dir,
                default_workspace=self.workspace_root,
                config_dir=self.config_dir,
            )
        self._wire_approval_bridge(self._orchestrator)
        return self._orchestrator

    def _wire_approval_bridge(self, orchestrator: Any) -> None:
        """Route gateway interrupts to this server's ACP client."""
        gateway = getattr(orchestrator, "gateway", None)
        if gateway is None:
            return

        if getattr(gateway, "approval_bridge", None) is None:
            from harness_core.client.acp_approval import AcpApprovalBridge
            from harness_core.core.approval_lease import ApprovalLeaseManager

            from cloud.team_approval import TeamApprovalBridge

            if getattr(gateway, "approval_lease_manager", None) is None:
                gateway.approval_lease_manager = ApprovalLeaseManager(getattr(orchestrator, "ledger", None))
            local_bridge = AcpApprovalBridge(
                emit=self._emit,
                session_for_task=self._session_for_task,
                workspace_root=self.workspace_root,
                lease_manager=gateway.approval_lease_manager,
                client_request=self.client_request,
                is_standard=lambda: getattr(self, "_standard_acp", False),
            )
            self.approval_bridge = TeamApprovalBridge(local_bridge, self._team_runtime_for_task)
            gateway.approval_bridge = self.approval_bridge

        if getattr(gateway, "clarify_bridge", None) is None:
            from harness_core.client.acp_clarify import AcpClarifyBridge

            self.clarify_bridge = AcpClarifyBridge(
                emit=self._emit,
                session_for_task=self._session_for_task,
            )
            gateway.clarify_bridge = self.clarify_bridge

    def _team_runtime_for_task(self, task_id: str | None) -> Any:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(task_id) if ledger is not None and task_id else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        session_id = constraints.get("team_project_session_id") if isinstance(constraints, Mapping) else None
        if not isinstance(session_id, str):
            return None
        with self._team_lock:
            runtime = self._team_runtimes.get(session_id)
        if runtime is None or not runtime.status().get("running"):
            return None
        workspace = constraints.get("workspace_root")
        if workspace is not None and Path(str(workspace)).resolve() != runtime.workspace_root:
            return None
        return runtime

    def _session_for_task(self, task_id: str | None) -> str | None:
        if not task_id:
            return None
        with self._lock:
            for sess in self.sessions.values():
                if sess.last_task_id == task_id:
                    return sess.session_id
        return None


    def _cloud_auth_register(self, params: dict[str, Any]) -> dict[str, Any]:
        res = self.cloud_account.register(
            str(params.get("email") or ""), str(params.get("password") or "")
        )
        self._emit_cloud_event("account_registered", email=params.get("email"))
        return res

    def _cloud_auth_login(self, params: dict[str, Any]) -> dict[str, Any]:
        res = self.cloud_account.login(
            str(params.get("email") or ""), str(params.get("password") or "")
        )
        self._emit_cloud_event(
            "account_logged_in",
            email=res.get("email"),
            device_record_id=res.get("device_record_id"),
        )
        return res

    def _cloud_auth_logout(self) -> dict[str, Any]:
        res = self.cloud_account.logout()
        self._signal_stop()
        self._emit_cloud_event("account_logged_out")
        return res

    def _cloud_devices_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        device_record_id = str(params.get("device_record_id") or "")
        if not device_record_id:
            raise ValueError("device_record_id is required.")
        res = self.cloud_account.revoke_device(device_record_id)
        if device_record_id == self.cloud_account.device_record_id():
            try:
                self._signal_stop()
            except Exception as exc:
                logger.debug("Local revocation signal cleanup failed: %s", exc)
        self._emit_cloud_event("device_revoked", device_record_id=device_record_id)
        return res

    def _cloud_config_evaluate(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud import flags as cloud_flags

        flags = self.cloud_account.evaluate_remote_config(
            subscription_tier=params.get("subscription_tier") or None,
            channel=params.get("channel") or None,
            profile=params.get("profile") or None,
            beta_opt_in=(
                bool(params.get("beta_opt_in"))
                if "beta_opt_in" in params
                else None
            ),
        )
        return {
            "flags": flags,
            "kill_switches": cloud_flags.active_kill_switches(),
        }

    def _dispatch_routes(self) -> dict[str, Any]:
        return {
            "initialize": self._handle_initialize,
            "session/new": self._handle_session_new,
            "session/load": self._handle_session_load,
            "session/history": self._handle_session_history,
            "session/historyContent": self._handle_session_history_content,
            "session/prompt": self._handle_session_prompt,
            "session/cancel": self._handle_session_cancel,
            "session/list": self._handle_session_list,
            "session/models": self._handle_session_models,
            "session/rename": self._handle_session_rename,
            "session/delete": self._handle_session_delete,
            "session/archive": self._handle_session_archive,
            "session/pin": self._handle_session_pin,
            "project/list": self._handle_project_list,
            "project/add": self._handle_project_add,
            "project/switch": self._handle_project_switch,
            "project/remove": self._handle_project_remove,
            "config/get": self._handle_config_get,
            "config/set": self._handle_config_set,
            "providers/list": self._handle_providers_list,
            "providers/credentials/set": self._handle_provider_credential_set,
            "providers/credentials/delete": self._handle_provider_credential_delete,
            "providers/endpoint/set": self._handle_provider_endpoint_set,
            "tools/list": self._handle_tools_list,
            "tools/call": self._handle_tools_call,
            "tools/policy/get": self._handle_tools_policy_get,
            "tools/policy/set": self._handle_tools_policy_set,
            "skills/list": self._handle_skills_list,
            "extensions/list": self._handle_extensions_list,
            "extensions/get": self._handle_extensions_get,
            "extensions/setEnabled": self._handle_extensions_set_enabled,
            "extensions/install": self._handle_extensions_install,
            "extensions/search": self._handle_extensions_search,
            "extensions/update": self._handle_extensions_update,
            "extensions/updates/check": self._handle_extensions_updates_check,
            "extensions/sources/list": self._handle_extensions_sources_list,
            "extensions/sources/add": self._handle_extensions_sources_add,
            "extensions/sources/remove": self._handle_extensions_sources_remove,
            "extensions/lock": self._handle_extensions_lock,
            "extensions/lock/read": self._handle_extensions_lock_read,
            "extensions/lock/sync": self._handle_extensions_lock_sync,
            "extensions/uninstall": self._handle_extensions_uninstall,
            "extensions/health": self._handle_extensions_health,
            "extensions/credentials/set": self._handle_extension_credential_set,
            "extensions/credentials/delete": self._handle_extension_credential_delete,
            "mcp/servers/list": self._handle_mcp_servers_list,
            "mcp/servers/save": self._handle_mcp_servers_save,
            "mcp/servers/remove": self._handle_mcp_servers_remove,
            "maintenance/gcPreview": self._handle_gc_preview,
            "maintenance/gcRun": self._handle_gc_run,
            "maintenance/storageBreakdown": self._handle_storage_breakdown,
            "maintenance/cleanArtifacts": self._handle_clean_artifacts,
            "session/approvalDecision": self._handle_session_approval_decision,
            "session/clarifyResponse": self._handle_session_clarify_response,
            "session/command": self._handle_session_command,
            "session/subagents": self._handle_session_subagents,
            "session/toolResult": self._handle_session_tool_result,
            "ping": lambda _p: {"pong": True},
            "cloud/auth/status": lambda _p: self.cloud_account.status(),
            "cloud/auth/register": self._cloud_auth_register,
            "cloud/auth/login": self._cloud_auth_login,
            "cloud/auth/logout": lambda _p: self._cloud_auth_logout(),
            "cloud/devices/list": lambda p: {
                "devices": self.cloud_account.list_devices(
                    include_revoked=bool(p.get("include_revoked"))
                )
            },
            "cloud/devices/revoke": self._cloud_devices_revoke,
            "cloud/update/check": lambda p: self.cloud_account.check_updates(
                installed_versions=p.get("installed_versions")
                if isinstance(p.get("installed_versions"), dict)
                else None,
                channel=p.get("channel") or None,
                platform_name=p.get("platform") or None,
            ),
            "cloud/config/evaluate": self._cloud_config_evaluate,
            "cloud/signal/start": lambda _p: self._signal_start(),
            "cloud/signal/stop": lambda _p: self._signal_stop(),
            "cloud/signal/status": lambda _p: self._signal_status(),
            "cloud/sync/status": self._sync_status,
            "cloud/sync/run": self._sync_run,
            "cloud/telemetry/status": lambda _p: self._cloud_telemetry_status(),
            "cloud/telemetry/record": self._cloud_telemetry_record,
            "cloud/telemetry/latency": self._cloud_telemetry_latency,
            "cloud/support/create": self._cloud_support_create,
            "cloud/support/list": lambda _p: self._cloud_support_list(),
            "cloud/notifications/set": self._cloud_notification_set,
            "cloud/tasks/list": self._handle_cloud_tasks_list,
            "cloud/tasks/submit": self._handle_cloud_task_submit,
            "cloud/tasks/cancel": self._handle_cloud_task_cancel,
            "cloud/vault/push": self._vault_push,
            "cloud/vault/pull": self._vault_pull,
            "cloud/vault/status": self._vault_status,
            "cloud/vault/activate": self._vault_activate,
            "team/status": self._team_status,
            "team/start": self._team_start,
            "team/stop": self._team_stop,
            "team/connect": self._team_connect,
            "team/handoff": self._team_handoff,
            "team/disconnect": self._team_disconnect,
            "team/flush": self._team_flush,
            "team/activity/status": self._team_activity_status,
            "team/scope/claim": self._team_scope_claim,
            "team/scope/release": self._team_scope_release,
            "team/scope/renew": self._team_scope_renew,
            "team/blackboard/note": self._team_blackboard_note,
            "team/contract/change": self._team_contract_change,
            "team/peer/query": self._team_peer_query,
            "team/task/offer": self._team_task_offer,
            "team/task/claim": self._team_task_claim,
            "team/task/list": self._team_task_list,
            "team/conflict/report": self._team_conflict_report,
            "team/replication/doctor": self._team_replication_doctor,
            "team/replication/prune": self._team_replication_prune,
            "team/approval/status": self._team_approval_status,
            "team/approval/respond": self._team_approval_respond,
        }

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        """Process incoming JSON-RPC 2.0 request and return structured response."""
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})
        if method not in ("session/load", "session/history", "session/historyContent", "session/toolResult"):
            params = params or {}

        if not method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        handler = self._dispatch_routes().get(method)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": (
                        _i18n_t("acp.method_not_found", method=method)
                        + ". This is HEX's private ACP dialect (hex-private-acp/1). Supported methods: "
                        + ", ".join(_SUPPORTED_METHODS)
                    ),
                },
            }

        try:
            res = handler(params)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except ConfigRevisionConflict as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": CONFIG_REVISION_CONFLICT,
                    "message": str(exc),
                    "data": {
                        "reason": "config_revision_conflict",
                        "expectedRevision": exc.expected_revision,
                        "actualRevision": exc.actual_revision,
                    },
                },
            }
        except ExtensionRevisionConflict as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": EXTENSION_REVISION_CONFLICT,
                    "message": str(exc),
                    "data": {"reason": "extension_revision_conflict"},
                },
            }
        except Exception as exc:
            logger.exception("Error handling ACP method %s: %s", method, exc)
            err_code = (
                -32602
                if method in _VALUE_TYPE_ERROR_METHODS and isinstance(exc, (ValueError, TypeError))
                else -32000
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": err_code, "message": str(exc)},
            }

    def _resolve_client_response(self, message: dict[str, Any]) -> bool:
        """Resolve a pending server->client request; True when it was one."""
        request_id = message.get("id")
        with self._client_pending_lock:
            entry = self._client_pending.pop(request_id, None)
        if entry is None:
            return False
        event, box = entry
        if message.get("error") is not None:
            box["error"] = message["error"]
        else:
            box["result"] = message.get("result")
        event.set()
        return True

    def client_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Send a request to the ACP client and wait for its response.

        The pending entry is registered *before* the request is written so a
        fast client can never answer before the waiter exists.
        """
        from harness_core.client.acp_standard import ACPClientError, ACPClientTimeout

        with self._client_pending_lock:
            self._client_request_seq += 1
            request_id = f"hex-srv-{self._client_request_seq}"
            event = threading.Event()
            box: dict[str, Any] = {}
            self._client_pending[request_id] = (event, box)
        try:
            self._emit(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            if not event.wait(timeout=timeout):
                raise ACPClientTimeout(f"client did not answer {method!r} within {timeout}s")
        finally:
            with self._client_pending_lock:
                self._client_pending.pop(request_id, None)
        if "error" in box:
            raise ACPClientError(f"client error for {method!r}: {box['error']}")
        result = box.get("result")
        return result if isinstance(result, dict) else {}

    def _shutdown_orderly(self, reason: str = "eof", join_timeout: float = 5.0) -> dict[str, Any]:
        """B49: orderly shutdown on EOF/interrupt instead of abandoning workers.

        Withdraws pending approvals so blocked turn threads wake, cancels each
        session's in-flight task (cooperative flag + CoW rollback), revokes
        active approval leases, and joins worker threads within a bounded
        timeout. Records an explicit interrupted state.
        """
        summary: dict[str, Any] = {
            "interrupted": True,
            "reason": reason,
            "canceled_tasks": [],
            "leases_revoked": 0,
        }
        if self._shutting_down:
            return summary
        self._shutting_down = True
        try:
            self._signal_stop()
        except Exception as exc:
            logger.debug("ACP shutdown signal cleanup failed: %s", exc)

        with self._lock:
            sessions = list(self.sessions.values())
        bridge = getattr(self, "approval_bridge", None)
        clarify_bridge = getattr(self, "clarify_bridge", None)
        orch = self._orchestrator

        for sess in sessions:
            sess.cancelled = True
            tid = sess.last_task_id
            for pending_bridge in (bridge, clarify_bridge):
                if pending_bridge is not None and hasattr(pending_bridge, "cancel_pending"):
                    try:
                        pending_bridge.cancel_pending(task_id=tid, session_id=sess.session_id)
                    except Exception as exc:
                        logger.debug("ACP shutdown interaction withdraw failed for %s: %s", sess.session_id, exc)
            if tid and orch is not None and hasattr(orch, "cancel_task"):
                try:
                    from harness_core.core.models import TaskState

                    ledger = getattr(orch, "ledger", None)
                    task = ledger.get_task(tid) if ledger is not None else None
                    terminal = task is not None and TaskState(task["status"]).is_terminal
                    if not terminal:
                        orch.cancel_task(tid, actor="acp-shutdown")
                        summary["canceled_tasks"].append(tid)
                except Exception as exc:
                    logger.debug("ACP shutdown could not cancel task %s: %s", tid, exc)
            try:
                self._persist_session(sess)
            except Exception as exc:
                logger.debug("ACP shutdown persist failed for %s: %s", sess.session_id, exc)

        gateway = getattr(orch, "gateway", None)
        leases = getattr(gateway, "approval_lease_manager", None)
        if leases is not None and hasattr(leases, "list_active_leases"):
            try:
                for lease in leases.list_active_leases():
                    if leases.revoke_lease(lease.lease_id):
                        summary["leases_revoked"] += 1
            except Exception as exc:
                logger.debug("ACP shutdown lease cleanup failed: %s", exc)

        for t in list(self._turn_threads):
            try:
                t.join(timeout=join_timeout)
            except Exception as exc:
                logger.debug("ACP shutdown thread join failed: %s", exc)
        return summary

    def run_stdio(self) -> None:
        """Run stdio JSON-RPC loop reading lines or Content-Length framing.

        session/prompt executes on a worker thread so the loop keeps reading
        stdin while a turn runs — session/cancel and approval decisions can
        reach an in-flight execution instead of queueing behind it.
        """
        # Ensure logs strictly go to stderr so stdout is purely JSON-RPC
        logging.basicConfig(stream=sys.stderr, level=logging.INFO)

        def _respond_async(req: dict[str, Any]) -> None:
            try:
                resp = self.handle_request(req)
            except Exception as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "error": {"code": -32000, "message": str(exc)},
                }
            self._emit(resp)

        shutdown_reason = "eof"
        while True:
            req: dict[str, Any] | None = None
            try:
                line = sys.stdin.readline()
                if not line:
                    break  # EOF

                line_str = line.strip()
                if not line_str:
                    continue

                # Support Content-Length header or direct raw JSON line
                if line_str.lower().startswith("content-length:"):
                    length = int(line_str.split(":", 1)[1].strip())
                    # Consume empty header separator
                    sep = sys.stdin.readline()
                    raw_body = sys.stdin.read(length)
                    req = json.loads(raw_body)
                else:
                    req = json.loads(line_str)

                if req.get("method") == "session/prompt":
                    worker = threading.Thread(target=_respond_async, args=(req,), daemon=True)
                    self._turn_threads.append(worker)
                    worker.start()
                elif "method" not in req and self._resolve_client_response(req):
                    # A response to a server-initiated request (fs/*, terminal/*,
                    # permission): resolved, never answered.
                    continue
                else:
                    resp = self.handle_request(req)
                    # JSON-RPC notifications (no id) must not receive a response.
                    if "id" in req:
                        self._emit(resp)
                    if req.get("method") == "session/cancel":
                        with self._lock:
                            sess = self.sessions.get((req.get("params") or {}).get("sessionId"))
                        if sess is not None:
                            sess.cancel_ack.set()
            except (KeyboardInterrupt, BrokenPipeError):
                shutdown_reason = "interrupt"
                break
            except Exception as exc:
                if isinstance(req, dict) and "id" not in req:
                    logger.warning("Ignoring failed notification %s: %s", req.get("method"), exc)
                    continue
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                self._emit(err_resp)

        # A dead client must fail any server->client request still waiting
        # instead of hanging the worker thread forever.
        with self._client_pending_lock:
            pending = list(self._client_pending.values())
            self._client_pending.clear()
        for event, box in pending:
            box["error"] = {"code": -32000, "message": "client disconnected"}
            event.set()

        # B49: EOF or interrupt — quiesce workers, cancel/roll back in-flight
        # turns, withdraw approvals, and clean leases before exiting.
        self._shutdown_orderly(shutdown_reason)
