"""Tests for MCP operational depth: spend limits, annotations and OAuth refresh."""

from __future__ import annotations

import json
import unittest
from typing import Any

from harness_core.core.models import RiskClass

from harness_core.mcp_client import MCPClientAdapter
from harness_core.mcp_health import CircuitBreaker
from harness_core.mcp_security import (
    MCPBudgetExceeded,
    MCPOAuthTokenProvider,
    MCPSpendLimiter,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeTransport:
    def __init__(self, tools: list[dict] | None = None) -> None:
        self.tools = tools or []
        self.calls: list[tuple[str, dict]] = []
        self.request_handler = None

    def set_request_handler(self, handler) -> None:
        self.request_handler = handler

    def send_request(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        self.calls.append((method, params or {}))
        if method == "initialize":
            return {"protocolVersion": "2024-11-05", "serverInfo": {"name": "fake"}, "capabilities": {}}
        if method == "tools/list":
            return {"tools": self.tools}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "ok"}]}
        raise AssertionError(method)

    def send_notification(self, method: str, params: dict | None = None) -> None:
        return None

    def close(self) -> None:
        return None


class TestSpendLimiter(unittest.TestCase):
    def test_allows_limit_then_refuses(self) -> None:
        clock = FakeClock()
        limiter = MCPSpendLimiter(limit=2, window_seconds=60, clock=clock)
        self.assertTrue(limiter.allow("srv"))
        self.assertTrue(limiter.allow("srv"))
        self.assertFalse(limiter.allow("srv"))
        self.assertEqual(limiter.remaining("srv"), 0)

    def test_window_slides(self) -> None:
        clock = FakeClock()
        limiter = MCPSpendLimiter(limit=1, window_seconds=60, clock=clock)
        self.assertTrue(limiter.allow("srv"))
        self.assertFalse(limiter.allow("srv"))
        clock.now += 61
        self.assertTrue(limiter.allow("srv"))

    def test_servers_are_isolated(self) -> None:
        limiter = MCPSpendLimiter(limit=1, window_seconds=60)
        self.assertTrue(limiter.allow("a"))
        self.assertTrue(limiter.allow("b"))
        self.assertFalse(limiter.allow("a"))
        self.assertEqual(limiter.snapshot(), {"a": 0, "b": 0})

    def test_invalid_limit(self) -> None:
        with self.assertRaises(ValueError):
            MCPSpendLimiter(limit=0)

    def test_call_tool_enforces_the_budget(self) -> None:
        transport = FakeTransport()
        adapter = MCPClientAdapter(
            "srv", transport, spend_limiter=MCPSpendLimiter(limit=2, window_seconds=60)
        )
        adapter.initialize()
        adapter.call_tool("read_file", {})
        adapter.call_tool("read_file", {})
        with self.assertRaises(MCPBudgetExceeded):
            adapter.call_tool("read_file", {})
        self.assertEqual(sum(1 for method, _ in transport.calls if method == "tools/call"), 2)


class TestToolAnnotations(unittest.TestCase):
    def _discover(self, raw: dict, *, overrides: dict[str, RiskClass] | None = None) -> Any:
        adapter = MCPClientAdapter("srv", FakeTransport([raw]), risk_overrides=overrides)
        return adapter.discover_tools()[0]

    def test_read_only_hint_lowers_risk(self) -> None:
        tool = self._discover({"name": "delete_everything", "description": "removes data", "annotations": {"readOnlyHint": True}})
        self.assertEqual(tool.risk_class, RiskClass.R0)
        self.assertEqual(tool.annotations, {"readOnlyHint": True})
        self.assertEqual(tool.to_dict()["annotations"], {"readOnlyHint": True})

    def test_destructive_hint_raises_risk(self) -> None:
        tool = self._discover({"name": "status", "description": "reads status", "annotations": {"destructiveHint": True}})
        self.assertGreaterEqual(list(RiskClass).index(tool.risk_class), list(RiskClass).index(RiskClass.R2))

    def test_explicit_override_wins(self) -> None:
        tool = self._discover(
            {"name": "status", "annotations": {"readOnlyHint": True}},
            overrides={"status": RiskClass.R3},
        )
        self.assertEqual(tool.risk_class, RiskClass.R3)

    def test_malformed_annotations_are_ignored(self) -> None:
        tool = self._discover({"name": "status", "annotations": ["nope"]})
        self.assertEqual(tool.annotations, {})


class FakeKeychain:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def store_secret(self, service: str, account: str, secret: str) -> None:
        self.data[(service, account)] = secret

    def get_secret(self, service: str, account: str) -> str | None:
        return self.data.get((service, account))


class TestOAuthTokenProvider(unittest.TestCase):
    def setUp(self) -> None:
        self.keychain = FakeKeychain()
        self.clock = FakeClock()
        self.posts: list[tuple[str, dict]] = []

    def _provider(self, *, http_post=None) -> MCPOAuthTokenProvider:
        def default_post(url: str, form: dict) -> dict:
            self.posts.append((url, form))
            return {"access_token": "new-access", "expires_in": 3600, "refresh_token": "new-refresh"}

        return MCPOAuthTokenProvider(
            "srv-1",
            token_endpoint="https://auth.example/token",
            client_id="hex",
            keychain=self.keychain,
            http_post=http_post or default_post,
            clock=self.clock,
        )

    def test_valid_token_is_reused(self) -> None:
        provider = self._provider()
        provider.store("valid-access", expires_at=self.clock.now + 3600)
        self.assertEqual(provider.token(), "valid-access")
        self.assertEqual(self.posts, [])

    def test_expired_token_is_refreshed_and_stored(self) -> None:
        provider = self._provider()
        provider.store("old-access", refresh_token="old-refresh", expires_at=self.clock.now - 10)
        self.assertEqual(provider.token(), "new-access")
        self.assertEqual(self.posts[0][1]["grant_type"], "refresh_token")
        self.assertEqual(self.posts[0][1]["refresh_token"], "old-refresh")
        stored = json.loads(self.keychain.data[("mcp-oauth", "srv-1")])
        self.assertEqual(stored["access_token"], "new-access")
        self.assertEqual(stored["refresh_token"], "new-refresh")
        self.assertGreater(stored["expires_at"], self.clock.now)

    def test_no_refresh_token_returns_none(self) -> None:
        provider = self._provider()
        provider.store("old-access", expires_at=self.clock.now - 10)
        self.assertIsNone(provider.token())

    def test_refresh_error_propagates(self) -> None:
        def failing(url: str, form: dict) -> dict:
            raise ConnectionError("token endpoint down")

        provider = self._provider(http_post=failing)
        provider.store("old-access", refresh_token="r", expires_at=self.clock.now - 10)
        with self.assertRaises(ConnectionError):
            provider.token()

    def test_unreadable_bundle_is_discarded(self) -> None:
        self.keychain.store_secret("mcp-oauth", "srv-1", "{not json")
        self.assertIsNone(self._provider().token())


class TestBreakerStillWorks(unittest.TestCase):
    """Guard the F5 circuit breaker alongside the new limiter."""

    def test_breaker_and_limiter_are_independent(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=100)
        limiter = MCPSpendLimiter(limit=5, window_seconds=60)
        adapter = MCPClientAdapter("srv", FakeTransport(), circuit_breaker=breaker, spend_limiter=limiter)
        adapter.initialize()
        adapter.call_tool("read_file", {})
        breaker.record_failure()
        with self.assertRaises(Exception):
            adapter.call_tool("read_file", {})
        self.assertEqual(limiter.remaining("srv"), 4)
