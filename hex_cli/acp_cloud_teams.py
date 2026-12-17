"""ACP cloud auth, device telemetry, sync, vault, and peer team handlers."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from harness_core.client.acp_history import ACPSession

from harness_core.config_loader import update_env_file_atomic

logger = logging.getLogger(__name__)


def _team_text(
    params: Mapping[str, Any], key: str, *, allow_empty: bool = False
) -> str:
    value = params.get(key)
    if (
        not isinstance(value, str)
        or (not allow_empty and not value.strip())
        or "\x00" in value
    ):
        raise ValueError(f"{key} must be a valid non-empty string.")
    return value


def _team_optional_text(params: Mapping[str, Any], key: str) -> str | None:
    value = params.get(key)
    return None if value is None else _team_text(params, key)


def _team_text_list(params: Mapping[str, Any], key: str) -> list[str] | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list of strings.")
    return [_team_text({"value": item}, "value") for item in value]



class ACPCloudTeamsMixin:
    """Mixin implementing cloud/* and team/* RPC operations for ACPServer."""

    def _invalidate_model_catalog_cache(self) -> None:
        with self._model_catalog_lock:
            self._model_catalog_cache.clear()

    @property
    def cloud_account(self) -> Any:
        if self._cloud_account is None:
            from cloud.session import CloudAccountManager

            self._cloud_account = CloudAccountManager()
        return self._cloud_account

    def _emit_cloud_event(self, kind: str, **fields: Any) -> None:
        self._emit({
            "jsonrpc": "2.0",
            "method": "cloud/event",
            "params": {"kind": kind, **fields},
        })

    def _default_relay_uri(self) -> str:
        parsed = urlsplit(self.cloud_account.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("HEX cloud base URL must use HTTP or HTTPS.")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("HEX cloud base URL cannot contain credentials.")
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return urlunsplit((scheme, parsed.netloc, "/hex/relay/v1", "", ""))

    async def _serve_peer_sync(self, session: Any, _peer: Any) -> dict[str, Any]:
        with self._sync_control({}) as control:
            return await control.sync_with(session)

    async def _serve_team(self, project_session_id: str, session: Any, peer: Any) -> dict[str, Any]:
        with self._team_lock:
            runtime = self._team_runtimes.get(project_session_id)
        if runtime is None:
            raise ValueError("The requested team session is not running.")
        return await runtime.serve_session(session, peer)

    async def _serve_peer(self, session: Any, peer: Any) -> dict[str, Any]:
        from cloud.peer_dispatch import dispatch_peer_session

        return await dispatch_peer_session(
            session, peer, self._serve_peer_sync, self._serve_team, self._serve_key_vault
        )

    async def _serve_key_vault(self, session: Any, peer: Any, hello: Mapping[str, Any]) -> dict[str, Any]:
        """Serve an authenticated provider-key vault push or pull request."""
        from cloud.key_vault import (
            KeyVaultError,
            decode_frame,
            encode_frame,
            export_vault_payload,
            get_provider_key,
            import_vault_payload,
        )

        purpose = str(hello.get("purpose") or "")
        if purpose == "push":
            await session.receive()  # dispatcher replays the consumed hello; drop it
            payload = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            try:
                result = import_vault_payload(payload, from_device=peer.device_id)
            except KeyVaultError as exc:
                await session.send(encode_frame({"ok": False, "error": str(exc)}))
                raise
            await session.send(encode_frame({"ok": True, **result}))
            self._emit_cloud_event(
                "vault_keys_imported",
                peer_device_record_id=peer.device_id,
                providers=result["imported"],
            )
            return {"accepted": True, **result}
        if purpose == "pull":
            stored = [
                provider_id
                for provider_id in hello.get("providers") or []
                if get_provider_key(provider_id) is not None
            ]
            if not stored:
                raise KeyVaultError("No requested provider keys are stored on this device.")
            payload = export_vault_payload(self.cloud_account.device_record_id(), stored)
            await session.send(encode_frame(payload))
            return {"served": sorted(payload["keys"])}
        raise KeyVaultError("Unsupported key vault purpose.")

    def _vault_peer_and_providers(self, params: dict[str, Any]) -> tuple[Any, list[str]]:
        from cloud.key_vault import validate_provider_list
        from cloud.p2p_transport import PeerAddress

        peer_id = params.get("peer_device_id")
        peer_key = params.get("peer_signing_public_key")
        if not all(isinstance(value, str) and value for value in (peer_id, peer_key)):
            raise ValueError("peer_device_id and peer_signing_public_key are required.")
        return PeerAddress(peer_id, peer_key), validate_provider_list(params.get("providers"))

    def _vault_push(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.key_vault import (
            KeyVaultError,
            build_key_vault_hello,
            decode_frame,
            encode_frame,
            export_vault_payload,
        )

        peer, providers = self._vault_peer_and_providers(params)
        self._signal_start()
        broker = self._ensure_transport_broker()
        device_id = self.cloud_account.device_record_id()
        hello = build_key_vault_hello(device_id, "push", providers)
        payload = export_vault_payload(device_id, providers)
        if not payload["keys"]:
            raise KeyVaultError("No stored provider keys match the requested providers.")

        async def operation(session: Any) -> dict[str, Any]:
            await session.send(encode_frame(hello))
            await session.send(encode_frame(payload))
            ack = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            if ack.get("ok") is not True:
                raise KeyVaultError(str(ack.get("error") or "Peer rejected the provider keys."))
            return {
                "pushed": sorted(payload["keys"]),
                "peer_device_record_id": peer.device_id,
                "imported": ack.get("imported") or [],
            }

        return broker.run_with_peer(peer, operation, timeout=60.0)

    def _vault_pull(self, params: dict[str, Any]) -> dict[str, Any]:
        import asyncio

        from cloud.key_vault import build_key_vault_hello, decode_frame, encode_frame, import_vault_payload

        peer, providers = self._vault_peer_and_providers(params)
        self._signal_start()
        broker = self._ensure_transport_broker()
        hello = build_key_vault_hello(self.cloud_account.device_record_id(), "pull", providers)

        async def operation(session: Any) -> dict[str, Any]:
            await session.send(encode_frame(hello))
            payload = decode_frame(await asyncio.wait_for(session.receive(), timeout=30))
            result = import_vault_payload(payload, from_device=peer.device_id)
            return {**result, "peer_device_record_id": peer.device_id}

        return broker.run_with_peer(peer, operation, timeout=60.0)

    def _vault_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.storage.vault_keychain import is_keychain_available

        from cloud.key_vault import stored_provider_ids

        return {
            "providers": stored_provider_ids(),
            "keychain_available": is_keychain_available(),
        }

    def _vault_activate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Copy one vaulted provider key into the local credentials store."""
        from cloud.key_vault import KeyVaultError, get_provider_key

        spec = self._provider_from_params(params)
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")
        provider_id = str(params.get("provider") or "").strip()
        secret = get_provider_key(provider_id)
        if secret is None:
            raise KeyVaultError("No vaulted key exists for this provider.")
        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: secret}
            )
            os.environ[env_var] = secret
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        return {"provider": provider, "activated": True}

    def _new_transport_broker(self, link: Any) -> Any:
        from cloud.transport_broker import TransportBroker

        return TransportBroker(
            link.signaling,
            link.send_p2p_signal,
            self.cloud_account.peer_identity(),
            relay_uri=self._default_relay_uri(),
            session_handler=self._serve_peer,
            negotiation_timeout=30.0,
        )

    def _team_status(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("project_session_id")
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if session_id is not None:
            runtime = runtimes.get(str(session_id))
            return runtime.status() if runtime is not None else {
                "running": False, "project_session_id": session_id
            }
        return {
            "running": any(runtime.status().get("running") for runtime in runtimes.values()),
            "sessions": [runtime.status() for runtime in runtimes.values()],
        }

    def _team_start(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.team_runtime import TeamRuntime

        team_id = params.get("team_id")
        session_id = params.get("project_session_id")
        if not all(isinstance(value, str) and value for value in (team_id, session_id)):
            raise ValueError("team_id and project_session_id are required.")
        self._signal_start()
        broker = self._ensure_transport_broker()
        workspace = Path(str(params.get("workspace") or self.workspace_root)).resolve()
        ledger = getattr(self._orchestrator, "ledger", None) if workspace == self.workspace_root else None
        if ledger is None:
            raise ValueError("A running team session requires the workspace ledger.")
        with self._team_lock:
            existing = self._team_runtimes.get(session_id)
        if existing is not None:
            if (
                getattr(existing, "team_id", team_id) != team_id
                or existing.workspace_root != workspace
            ):
                raise ValueError("The team session is already bound to a different team or workspace.")
            if not existing.status().get("running"):
                broker.submit(existing.start).result(timeout=60)
            return existing.status()

        def on_event(event: dict[str, Any]) -> None:
            self._emit_cloud_event(str(event.get("kind") or "team_event"),
                                   project_session_id=session_id, **{
                                       key: value for key, value in event.items()
                                       if key not in {"kind", "project_session_id"}
                                   })

        runtime = broker.submit(lambda: TeamRuntime.create(
            account=self.cloud_account,
            team_id=team_id,
            project_session_id=session_id,
            workspace_root=workspace,
            data_dir=workspace / ".hex" / "data",
            ledger=ledger,
            global_home=self.config_dir,
            broker=broker,
            on_event=on_event,
        )).result(timeout=60)
        try:
            broker.submit(runtime.start).result(timeout=60)
        except BaseException:
            broker.submit(runtime.stop).result(timeout=30)
            raise
        with self._team_lock:
            self._team_runtimes[session_id] = runtime
        self._select_team_hook()
        return runtime.status()

    def _select_team_hook(self) -> None:
        if self._orchestrator is None or not hasattr(self._orchestrator, "team_turn_hook"):
            return
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        running = any(runtime.status().get("running") for runtime in runtimes.values())
        self._orchestrator.team_turn_hook = self._dispatch_team_turn if running else None
        if hasattr(self._orchestrator, "team_presence_hook"):
            self._orchestrator.team_presence_hook = self._dispatch_team_presence if running else None
        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None:
            gateway.peer_activity_advisor = self._team_peer_advisor if running else None
            gateway.team_ask_peer_provider = self._dispatch_team_ask_peer if running else None

    def _runtime_for_task(self, task_id: str) -> Any | None:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(task_id) if ledger is not None and task_id else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        session_id = (
            constraints.get("team_project_session_id")
            if isinstance(constraints, Mapping)
            else None
        )
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if isinstance(session_id, str) and session_id:
            return runtimes.get(session_id)
        if len(runtimes) == 1:
            return next(iter(runtimes.values()))
        return None

    def _dispatch_team_presence(self, task_id: str, task_state: str) -> None:
        from cloud.team_presence import peer_state_for_task_state

        peer_state = peer_state_for_task_state(task_state)
        if peer_state is None:
            return
        runtime = self._runtime_for_task(task_id)
        if runtime is None or not runtime.status().get("running"):
            return
        broker = self._transport_broker
        if broker is None:
            return
        broker.submit(lambda: runtime.peer_state(peer_state)).result(timeout=15)

    def _dispatch_team_ask_peer(
        self, peer_device_id: str, question: str, task_id: str
    ) -> dict[str, Any]:
        runtime = self._runtime_for_task(task_id)
        if runtime is None or not runtime.status().get("running"):
            raise ValueError("The task's team session is not running.")
        broker = self._transport_broker
        if broker is None:
            raise ValueError("No authenticated team transport is running.")
        return broker.submit(
            lambda: runtime.ask_peer(peer_device_id, question, task_id)
        ).result(timeout=max(runtime.peer_query_timeout + 15, 60))

    def _team_peer_advisor(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        workspace_dir: Any = None,
    ) -> dict[str, Any] | None:
        if workspace_dir is None:
            return None
        target = Path(str(workspace_dir)).resolve()
        with self._team_lock:
            runtimes = list(self._team_runtimes.values())
        runtime = next(
            (item for item in runtimes if Path(item.workspace_root) == target),
            None,
        )
        if runtime is None or not runtime.status().get("running"):
            return None
        graphify = getattr(self._orchestrator, "graphify", None)
        return runtime.peer_activity_advisor(graphify=graphify).advise(tool_id, args)

    def _dispatch_team_turn(self, turn: Any) -> dict[str, Any]:
        ledger = getattr(self._orchestrator, "ledger", None)
        task = ledger.get_task(turn.task_id) if ledger is not None else None
        constraints = task.get("constraints") if isinstance(task, Mapping) else None
        constraints = constraints if isinstance(constraints, Mapping) else {}
        session_id = constraints.get("team_project_session_id")
        workspace = constraints.get("workspace_root")
        with self._team_lock:
            runtimes = dict(self._team_runtimes)
        if session_id is not None:
            if not isinstance(session_id, str):
                raise ValueError("The team project session id is invalid.")
            runtime = runtimes.get(session_id)
            if runtime is None:
                raise ValueError("The task's team session is not running.")
        elif len(runtimes) == 1:
            runtime = next(iter(runtimes.values()))
        else:
            raise ValueError("A team project session id is required for this task.")
        if (
            workspace is not None
            and Path(str(workspace)).resolve() != runtime.workspace_root
        ):
            raise ValueError("The task workspace does not match its team session.")
        return runtime(turn)

    def _team_prompt_session(
        self, params: Mapping[str, Any], workspace: Path
    ) -> str | None:
        session_id = params.get("project_session_id")
        if session_id is None:
            return None
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("project_session_id must be a non-empty string.")
        runtime = self._team_runtime(session_id)
        if not runtime.status().get("running"):
            raise ValueError("The team session is not running.")
        if runtime.workspace_root != workspace.resolve():
            raise ValueError("The team session belongs to a different workspace.")
        return session_id

    def _team_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("project_session_id") or "")
        with self._team_lock:
            runtimes = [self._team_runtimes[session_id]] if session_id else list(self._team_runtimes.values())
            for runtime in runtimes:
                self._team_runtimes.pop(runtime.project_session_id, None)
        broker = self._transport_broker
        if broker is None:
            return {"stopped": len(runtimes)}
        for runtime in runtimes:
            broker.submit(runtime.stop).result(timeout=30)
        self._select_team_hook()
        return {"stopped": len(runtimes)}

    def _team_connect(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        return runtime.connect(str(params.get("device_record_id") or ""),
                               transport=str(params.get("transport") or "auto"))

    def _team_handoff(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        target = _team_text(params, "target_device_id")
        return self._run_team_operation(lambda: runtime.handoff(target), timeout=60.0)

    def _team_disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        device_id = str(params.get("device_record_id") or "")
        broker = self._ensure_transport_broker()

        async def disconnect() -> dict[str, Any]:
            return await runtime.disconnect(device_id)

        return broker.submit(disconnect).result(timeout=30)

    def _team_flush(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(str(params.get("project_session_id") or ""))
        broker = self._ensure_transport_broker()
        return broker.submit(runtime.flush).result(timeout=120)

    def _team_activity_status(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        limit = params.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Team activity limit must be an integer between 1 and 100.")
        return runtime.activity_status(limit=limit)

    def _team_scope_claim(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        ttl = params.get("ttl_seconds", 120)
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise ValueError("Team scope TTL must be an integer between 1 and 300.")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        claim_id = _team_optional_text(params, "claim_id")
        summary = _team_optional_text(params, "summary")
        return self._run_team_operation(lambda: runtime.claim_scope(
            task_id,
            paths=paths,
            symbols=symbols,
            ttl_seconds=ttl,
            claim_id=claim_id,
            summary=summary,
        ))

    def _team_scope_release(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        claim_id = _team_text(params, "claim_id")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        return self._run_team_operation(lambda: runtime.release_scope(
            task_id, claim_id, paths=paths, symbols=symbols,
        ))

    def _team_scope_renew(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        ttl = params.get("ttl_seconds", 120)
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise ValueError("Team scope TTL must be an integer between 1 and 300.")
        task_id = _team_text(params, "task_id")
        claim_id = _team_text(params, "claim_id")
        summary = _team_optional_text(params, "summary")
        return self._run_team_operation(lambda: runtime.renew_scope(
            task_id, claim_id, ttl_seconds=ttl, summary=summary,
        ))

    def _team_blackboard_note(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        pinned = params.get("pinned", False)
        if type(pinned) is not bool:
            raise ValueError("Team blackboard pinned must be a boolean.")
        body = _team_text(params, "body")
        task_id = _team_optional_text(params, "task_id")
        return self._run_team_operation(lambda: runtime.blackboard_note(
            body, task_id=task_id, pinned=pinned,
        ))

    def _team_contract_change(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        path = _team_text(params, "path")
        symbol = _team_text(params, "symbol")
        before = _team_text(params, "before", allow_empty=True)
        after = _team_text(params, "after", allow_empty=True)
        return self._run_team_operation(lambda: runtime.contract_change(
            task_id, path=path, symbol=symbol, before=before, after=after,
        ))

    def _team_peer_query(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        device_id = _team_text(params, "device_record_id")
        question = _team_text(params, "question")
        task_id = _team_text(params, "task_id")
        timeout = max(30.0, float(getattr(runtime, "peer_query_timeout", 15.0)) + 5.0)
        return self._run_team_operation(
            lambda: runtime.ask_peer(device_id, question, task_id), timeout=timeout
        )

    def _team_task_offer(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        task_id = _team_text(params, "task_id")
        goal = _team_text(params, "goal")
        if len(goal) > 1024:
            raise ValueError("Task-queue goals are bounded to 1024 characters.")
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        return self._run_team_operation(
            lambda: runtime.offer_task(task_id, goal, paths=paths, symbols=symbols)
        )

    def _team_task_claim(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        paths = _team_text_list(params, "paths")
        symbols = _team_text_list(params, "symbols")
        task_id = _team_optional_text(params, "task_id")
        if task_id:
            return self._run_team_operation(
                lambda: runtime.claim_task(task_id, paths=paths, symbols=symbols)
            )
        return self._run_team_operation(
            lambda: runtime.claim_next_task(paths=paths, symbols=symbols)
        )

    def _team_task_list(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        limit = params.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Task-queue limit must be an integer between 1 and 100.")
        return {"offers": runtime.offered_tasks(limit=limit)}

    def _team_conflict_report(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return self._run_team_operation(runtime.check_and_report_conflicts, timeout=60.0)

    def _team_replication_doctor(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return runtime.replication.doctor_report(deep=bool(params.get("deep")))

    def _team_replication_prune(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        max_turns = params.get("max_turns")
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer or omitted.")
        return runtime.replication.retention_prune(max_turns=max_turns)

    def _team_approval_status(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        return runtime.approval_status()

    def _team_approval_respond(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = self._team_runtime(_team_text(params, "project_session_id"))
        request_id = _team_text(params, "request_id")
        decision = _team_text(params, "decision")
        if decision not in {"APPROVE", "DENY"}:
            raise ValueError("Team approval decision must be APPROVE or DENY.")
        return self._run_team_operation(
            lambda: runtime.respond_approval(request_id, decision), timeout=30.0
        )

    def _run_team_operation(
        self, factory: Callable[[], Awaitable[Any]], *, timeout: float = 30.0
    ) -> Any:
        return self._ensure_transport_broker().submit(factory).result(timeout=timeout)

    def _team_runtime(self, session_id: str) -> Any:
        with self._team_lock:
            runtime = self._team_runtimes.get(session_id)
        if runtime is None:
            raise ValueError("The requested team session is not running.")
        return runtime

    def _stop_team_runtimes(self) -> None:
        with self._team_lock:
            runtimes = list(self._team_runtimes.values())
            self._team_runtimes.clear()
        broker = self._transport_broker
        if broker is not None:
            for runtime in runtimes:
                try:
                    broker.submit(runtime.stop).result(timeout=30)
                except Exception as exc:
                    logger.debug("ACP team runtime shutdown failed: %s", exc)
        self._select_team_hook()

    def _notification_push(self, notification: dict[str, Any]) -> None:
        self._emit_cloud_event("notification", notification=notification)

    def _signal_start(self) -> dict[str, Any]:
        from cloud.signaling import P2PSignalingClient, SignalLink

        with self._signal_lock:
            account = self.cloud_account
            device_id = account.device_record_id()
            if not device_id:
                raise ValueError("Device not enrolled; sign in to HEX cloud first.")
            if self._signal_link is None:
                self._signal_link = SignalLink(
                    account.base_url,
                    P2PSignalingClient(device_id),
                    token_provider=account.access_token,
                    device_id_provider=account.device_record_id,
                    ack_signer=account.peer_identity(),
                )
                self._signal_link.signaling.on_notification(self._notification_push)
            if self._transport_broker is None:
                self._transport_broker = self._new_transport_broker(self._signal_link)
            self._signal_link.start()
            self._transport_broker.start()
            return self._signal_status()

    def _signal_stop(self) -> dict[str, Any]:
        with self._signal_lock:
            link = self._signal_link
            broker = self._transport_broker
            self._signal_link = None
            self._transport_broker = None
        status = link.status() if link is not None else {
            "running": False,
            "connected": False,
            "attempts": 0,
            "last_error": None,
            "base_url": self.cloud_account.base_url,
        }
        self._stop_team_runtimes()
        if broker is not None:
            broker.stop()
        if link is not None:
            link.stop()
        status["running"] = False
        status["connected"] = False
        status["transport_broker"] = broker.status() if broker is not None else {
            "running": False, "local_device_id": None, "active_tunnels": []
        }
        return status

    def _signal_status(self) -> dict[str, Any]:
        with self._signal_lock:
            link = self._signal_link
            broker = self._transport_broker
        if link is not None:
            status = link.status()
        else:
            status = {
                "running": False,
                "connected": False,
                "attempts": 0,
                "last_error": None,
                "base_url": self.cloud_account.base_url,
            }
        status["transport_broker"] = broker.status() if broker is not None else {
            "running": False, "local_device_id": None, "active_tunnels": []
        }
        return status

    def _telemetry_client(self, enabled: bool = False) -> Any:
        from cloud.telemetry import TelemetryClient

        return TelemetryClient(
            self.cloud_account.base_url,
            enabled=enabled,
            access_token_provider=self.cloud_account.access_token,
        )

    def _cloud_telemetry_status(self) -> dict[str, Any]:
        import os

        enabled = os.getenv("HEX_TELEMETRY_ENABLED", "").lower() in {"1", "true", "yes", "on"}
        return {"enabled": enabled, "base_url": self.cloud_account.base_url}

    def _cloud_telemetry_record(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("telemetry params must be an object.")
        event: dict[str, Any] = {
            "kind": str(params.get("kind") or ""),
            "metrics": params.get("metrics") if isinstance(params.get("metrics"), dict) else {},
        }
        for field in ("component", "version", "os"):
            if params.get(field) is not None:
                event[field] = str(params[field])
        return self._telemetry_client(enabled=bool(params.get("enabled"))).record(event)

    def _cloud_telemetry_latency(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("telemetry params must be an object.")
        return self._telemetry_client().latency(str(params.get("kind") or "model_latency"))

    def _cloud_support_create(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.support_client import SupportClient

        if not isinstance(params, dict):
            raise ValueError("support params must be an object.")
        client = SupportClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return client.create_ticket(
            str(params.get("category") or "bug"),
            str(params.get("subject") or ""),
            str(params.get("description") or ""),
            diagnostic_bundle_ref=params.get("diagnostic_bundle_ref"),
            incident_id=params.get("incident_id"),
        )

    def _cloud_support_list(self) -> dict[str, Any]:
        from cloud.support_client import SupportClient

        client = SupportClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return {"tickets": client.list_tickets()}

    # -- Cloud task queue ---------------------------------------------------

    def _cloud_task_client(self) -> Any:
        from cloud.cloud_tasks import CloudTaskClient

        return CloudTaskClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )

    @staticmethod
    def _cloud_task_summary(task: dict[str, Any]) -> dict[str, Any]:
        def as_int(value: Any, default: int = 0) -> int:
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            return default

        def as_text(value: Any, default: str = "") -> str:
            return value if isinstance(value, str) else default

        summary: dict[str, Any] = {
            "taskId": as_text(task.get("task_id")),
            "status": as_text(task.get("status"), "QUEUED"),
            "priority": as_text(task.get("priority_label"), "standard"),
            "attempts": max(0, as_int(task.get("attempts"))),
            "tokensUsed": max(0, as_int(task.get("tokens_used"))),
            "createdAt": max(0, as_int(task.get("created_at"))),
            "updatedAt": max(0, as_int(task.get("updated_at"))),
            "cancelRequested": bool(task.get("cancel_requested")),
            "encryptedPayloadRef": as_text(task.get("encrypted_payload_ref")),
            "maxWallSeconds": max(0, as_int(task.get("max_wall_seconds"))),
            "maxTokens": max(0, as_int(task.get("max_tokens"))),
            "allowNetwork": bool(task.get("allow_network")),
        }
        result_ref = task.get("encrypted_result_ref")
        if isinstance(result_ref, str) and result_ref:
            summary["encryptedResultRef"] = result_ref
        error_code = task.get("error_code")
        if isinstance(error_code, str) and error_code:
            summary["errorCode"] = error_code
        return summary

    def _handle_cloud_tasks_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/list params must be an object")
        tasks = self._cloud_task_client().list_tasks()
        return {"tasks": [self._cloud_task_summary(task) for task in tasks]}

    def _handle_cloud_task_submit(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/submit params must be an object")
        payload_ref = params.get("encryptedPayloadRef")
        if not isinstance(payload_ref, str) or not payload_ref.strip():
            raise ValueError("encryptedPayloadRef is required")
        priority = params.get("priority", "standard")
        if priority not in ("interactive", "standard", "batch"):
            raise ValueError("priority must be 'interactive', 'standard', or 'batch'")

        def bounded(name: str, default: int, minimum: int, maximum: int) -> int:
            value = params.get(name, default)
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"{name} must be an integer")
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        allow_network = params.get("allowNetwork", False)
        if not isinstance(allow_network, bool):
            raise ValueError("allowNetwork must be a boolean")
        task = self._cloud_task_client().submit_task(
            payload_ref.strip(),
            priority=priority,
            max_wall_seconds=bounded("maxWallSeconds", 900, 1, 3600),
            max_tokens=bounded("maxTokens", 200_000, 1, 10_000_000),
            max_retries=bounded("maxRetries", 2, 0, 10),
            result_ttl_seconds=bounded("resultTtlSeconds", 86_400, 60, 604_800),
            max_cpu_seconds=bounded("maxCpuSeconds", 3600, 1, 3600),
            max_memory_mb=bounded("maxMemoryMb", 4096, 64, 65_536),
            max_disk_mb=bounded("maxDiskMb", 4096, 64, 65_536),
            allow_network=allow_network,
        )
        return {"task": self._cloud_task_summary(task)}

    def _handle_cloud_task_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("cloud/tasks/cancel params must be an object")
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("taskId is required")
        task = self._cloud_task_client().cancel_task(task_id.strip())
        return {"task": self._cloud_task_summary(task)}


    def _cloud_notification_set(self, params: dict[str, Any]) -> dict[str, Any]:
        from cloud.notifications import NotificationClient

        if not isinstance(params, dict):
            raise ValueError("notification params must be an object.")
        client = NotificationClient(
            self.cloud_account.base_url,
            access_token_provider=self.cloud_account.access_token,
        )
        return client.set_preference(str(params.get("category") or ""), bool(params.get("enabled")))

    def _ensure_transport_broker(self) -> Any:
        with self._signal_lock:
            if self._signal_link is None or self._transport_broker is None:
                raise ValueError("Authenticated signaling is not started.")
            return self._transport_broker

    def _sync_control(self, params: dict[str, Any]) -> Any:
        from cloud.sync_control import SyncControl

        workspace = Path(str(params.get("workspace") or self.workspace_root)).resolve()
        data_dir = Path(str(
            params.get("data_dir") or workspace / ".hex" / "data"
        )).resolve()
        ledger = getattr(self._orchestrator, "ledger", None)
        if workspace != self.workspace_root:
            ledger = None
        timeout = params.get("timeout", 120.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a finite positive number.")
        return SyncControl(
            workspace,
            data_dir=data_dir,
            global_home=self.config_dir,
            account=self.cloud_account,
            ledger=ledger,
            timeout=float(timeout),
        )

    def _sync_status(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._sync_control(params) as control:
            return control.status()

    def _sync_run(self, params: dict[str, Any]) -> dict[str, Any]:
        import asyncio

        url = params.get("url")
        peer_id = params.get("peer_id")
        peer_key = params.get("peer_signing_public_key")
        if not all(isinstance(value, str) and value for value in (peer_id, peer_key)):
            raise ValueError("peer_id and peer_signing_public_key are required.")
        requested_transport = params.get("transport")
        signaled = requested_transport in ("auto", "webrtc", "relay", "signaled") or params.get("signaling") is True
        if signaled:
            if url:
                raise ValueError("Signaled sync cannot also specify a direct WebSocket URL.")
            self._signal_start()
            broker = self._ensure_transport_broker()
            transport = requested_transport if requested_transport in ("webrtc", "relay") else "auto"
            with self._sync_control(params) as control:
                result = control.run_signaled(broker, peer_id, peer_key, transport=transport)
        else:
            if not isinstance(url, str) or not url:
                raise ValueError("url is required for direct WebSocket sync.")
            with self._sync_control(params) as control:
                result = asyncio.run(control.run_websocket(url, peer_id, peer_key))
        self._emit_cloud_event("sync_completed", **result)
        return result

