"""Tests for MCP trust records, masking, allowlists, capability honesty and the breaker."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core.mcp_client import MCPClientAdapter, StdioMCPTransport
from harness_core.mcp_health import CircuitBreaker, MCPCircuitOpenError
from harness_core.mcp_security import (
    MCPTrustStore,
    MCPUntrustedServerError,
    mask_secrets,
    server_fingerprint,
)


class _FakeTransport:
    def __init__(self, tools: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.tools = tools or []
        self.fail = fail
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.request_handler = None

    def set_request_handler(self, handler) -> None:
        self.request_handler = handler

    def send_request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
        self.requests.append((method, params or {}))
        if self.fail:
            raise ConnectionError("transport down")
        if method == "initialize":
            return {"protocolVersion": "2024-11-05", "serverInfo": {"name": "fake"}, "capabilities": {}}
        if method == "tools/list":
            return {"tools": self.tools}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "ok"}]}
        raise AssertionError(method)

    def send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        return None

    def close(self) -> None:
        return None


def _config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "command": ["python", "server.py"],
        "args": ["--flag"],
        "env": {"API_KEY": "secret-value"},
    }
    config.update(overrides)
    return config


# --- fingerprints ----------------------------------------------------------


def test_fingerprint_is_stable_and_ignores_secret_values() -> None:
    first = server_fingerprint(_config())
    assert server_fingerprint(_config(env={"API_KEY": "rotated"})) == first


@pytest.mark.parametrize(
    "override",
    [
        {"command": ["node", "server.js"]},
        {"args": ["--other"]},
        {"url": "https://example.com/mcp"},
        {"env": {"API_KEY": "x", "EXTRA_TOKEN": "y"}},
    ],
)
def test_fingerprint_changes_with_executable_identity(override: dict[str, Any]) -> None:
    assert server_fingerprint(_config(**override)) != server_fingerprint(_config())


# --- masking ---------------------------------------------------------------


def test_mask_secrets_masks_credentials_only() -> None:
    masked = mask_secrets(
        {
            "API_KEY": "sk-123",
            "GITHUB_TOKEN": "ghp_123",
            "PASSWORD": "hunter2",
            "PATH": "/usr/bin",
            "CONFIG": "${secret:api_key}",
        }
    )
    assert masked == {
        "API_KEY": "***",
        "GITHUB_TOKEN": "***",
        "PASSWORD": "***",
        "PATH": "/usr/bin",
        "CONFIG": "${secret:api_key}",
    }


# --- trust store -----------------------------------------------------------


def test_trust_store_requires_explicit_trust(tmp_path: Path) -> None:
    store = MCPTrustStore(tmp_path / "trust.json")
    config = _config()
    with pytest.raises(MCPUntrustedServerError):
        store.require_trusted("acme", config)
    fingerprint = server_fingerprint(config)
    store.trust("acme", fingerprint, allowed_tools=("read_file",))
    record = store.require_trusted("acme", config)
    assert record.allowed_tools == ("read_file",)


def test_trust_store_persists_and_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "trust.json"
    config = _config()
    MCPTrustStore(path).trust("acme", server_fingerprint(config))
    reopened = MCPTrustStore(path)
    assert reopened.is_trusted("acme", server_fingerprint(config))
    path.write_text("{not json", encoding="utf-8")
    assert MCPTrustStore(path).get("acme") is None


def test_changed_fingerprint_requires_reapproval(tmp_path: Path) -> None:
    store = MCPTrustStore(tmp_path / "trust.json")
    store.trust("acme", server_fingerprint(_config()))
    with pytest.raises(MCPUntrustedServerError):
        store.require_trusted("acme", _config(args=["--changed"]))


def test_revoke(tmp_path: Path) -> None:
    store = MCPTrustStore(tmp_path / "trust.json")
    store.trust("acme", server_fingerprint(_config()))
    assert store.revoke("acme") is True
    assert store.revoke("acme") is False
    assert store.list() == []


# --- adapter: allowlists, capabilities, manifest ----------------------------


def test_allowlist_filters_discovered_tools() -> None:
    transport = _FakeTransport(tools=[{"name": "read_file"}, {"name": "write_file"}])
    adapter = MCPClientAdapter("srv", transport, allowed_tools={"read_file"})
    discovered = adapter.discover_tools()
    assert [tool.name for tool in discovered] == ["read_file"]
    assert adapter.skipped_tools == ["write_file"]


def test_sampling_capability_is_only_advertised_with_a_handler() -> None:
    transport = _FakeTransport()
    adapter = MCPClientAdapter("srv", transport)
    adapter.initialize()
    assert "sampling" not in transport.requests[0][1]["capabilities"]
    adapter.set_sampling_handler(lambda params: {"content": []})
    adapter.initialize()
    assert transport.requests[1][1]["capabilities"]["sampling"] == {}


def test_server_request_dispatch() -> None:
    adapter = MCPClientAdapter("srv", _FakeTransport())
    with pytest.raises(LookupError):
        adapter.handle_server_request("sampling/createMessage", {})
    adapter.set_sampling_handler(lambda params: {"echo": params})
    assert adapter.handle_server_request("sampling/createMessage", {"n": 1}) == {"echo": {"n": 1}}
    assert adapter.handle_server_request("roots/list", {}) == {"roots": []}
    with pytest.raises(LookupError):
        adapter.handle_server_request("unknown/method", {})


def test_manifest_masks_server_secrets() -> None:
    adapter = MCPClientAdapter(
        "srv",
        _FakeTransport(),
        server_config={"command": ["python"], "env": {"API_KEY": "sk-real"}, "headers": {"Authorization": "Bearer x"}},
    )
    manifest = adapter.get_manifest_data()
    assert manifest["server_config"]["env"]["API_KEY"] == "***"
    assert manifest["server_config"]["headers"]["Authorization"] == "***"
    assert "sk-real" not in str(manifest)


# --- circuit breaker -------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_breaker_opens_half_opens_and_closes() -> None:
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.state == "closed"
    breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.allow() is False
    clock.now += 11
    assert breaker.state == "half_open"
    assert breaker.allow() is True
    assert breaker.allow() is False  # only one probe
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.allow() is True


def test_call_tool_integrates_the_breaker() -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=100.0)
    adapter = MCPClientAdapter("srv", _FakeTransport(fail=True), circuit_breaker=breaker)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            adapter.call_tool("read_file", {})
    with pytest.raises(MCPCircuitOpenError):
        adapter.call_tool("read_file", {})
    breaker.record_success()
    adapter.transport.fail = False
    assert adapter.call_tool("read_file", {})["ok"] is True


# --- stdio routing of server-initiated requests -----------------------------

_SAMPLING_SERVER = r'''
import sys, json

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "sampling-server"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": "srv-1", "method": "sampling/createMessage", "params": {"maxTokens": 10}})
        answer = json.loads(sys.stdin.readline())
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [], "samplingAnswer": answer}})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
'''


def _sampling_adapter(tmp_path: Path, handler=None) -> tuple[MCPClientAdapter, StdioMCPTransport]:
    script = tmp_path / "sampling_server.py"
    script.write_text(_SAMPLING_SERVER, encoding="utf-8")
    transport = StdioMCPTransport([sys.executable, str(script)])
    adapter = MCPClientAdapter("sampling-server", transport)
    if handler is not None:
        adapter.set_sampling_handler(handler)
    adapter.initialize()
    return adapter, transport


def test_stdio_routes_sampling_request_to_handler(tmp_path: Path) -> None:
    adapter, transport = _sampling_adapter(
        tmp_path, lambda params: {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}
    )
    try:
        result = transport.send_request("tools/list", {}, timeout=10)
        answer = result["samplingAnswer"]
        assert answer["result"]["content"][0]["text"] == "hi"
    finally:
        adapter.close()


def test_stdio_refuses_sampling_without_handler(tmp_path: Path) -> None:
    adapter, transport = _sampling_adapter(tmp_path)
    try:
        result = transport.send_request("tools/list", {}, timeout=10)
        assert result["samplingAnswer"]["error"]["code"] == -32601
    finally:
        adapter.close()


def test_breaker_snapshot_reports_state() -> None:
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
    breaker.record_failure()
    snapshot = breaker.snapshot()
    assert snapshot["state"] == "closed"
    assert snapshot["failures"] == 1
    assert snapshot["failure_threshold"] == 2
    assert snapshot["recovery_timeout"] == 10.0


def test_breaker_zero_recovery_timeout_half_opens_immediately() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.0)
    breaker.record_failure()
    assert breaker.state == "half_open"
    assert breaker.allow()
    assert not breaker.allow()  # only one probe


def test_fingerprint_of_missing_config_is_stable() -> None:
    assert server_fingerprint(None) == server_fingerprint({})


def test_mask_secrets_keeps_non_string_values() -> None:
    masked = mask_secrets({"timeout": 30, "nested": {"API_KEY": "x"}, "API_KEY": "sk-1"})
    assert masked["timeout"] == 30
    assert masked["API_KEY"] == "***"
    assert masked["nested"] == {"API_KEY": "x"}  # masking is top-level only


def test_trust_requires_id_and_fingerprint(tmp_path) -> None:
    store = MCPTrustStore(tmp_path / "trust.json")
    with pytest.raises(ValueError):
        store.trust("", "abc")
    with pytest.raises(ValueError):
        store.trust("srv", "")


def test_breaker_half_open_failure_reopens_with_a_fresh_cooldown() -> None:
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=10.0, clock=clock)
    breaker.record_failure()
    assert breaker.state == "open"
    clock.now += 11
    assert breaker.allow()  # the half-open probe
    breaker.record_failure()
    assert breaker.state == "open"
    assert not breaker.allow()
    clock.now += 11  # a fresh cooldown, not a permanent lockout
    assert breaker.state == "half_open"
    assert breaker.allow()


def test_trust_record_round_trips_and_mismatch_is_untrusted(tmp_path) -> None:
    from harness_core.mcp_security import MCPTrustRecord

    store = MCPTrustStore(tmp_path / "trust.json")
    record = store.trust("srv", "f" * 64, allowed_tools=("read_file",), oauth_token_env="MCP_TOKEN")
    assert MCPTrustRecord.from_dict(record.to_dict()) == record
    assert store.is_trusted("srv", "f" * 64)
    assert not store.is_trusted("srv", "e" * 64)
    assert MCPTrustRecord.from_dict({}).server_id == ""
