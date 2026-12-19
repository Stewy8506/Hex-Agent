"""Tests for the device-code auth flow, token storage and the OAuth transport."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from harness_core.providers.auth import (
    DeviceCodeAuthFlow,
    ProviderAuthDenied,
    ProviderAuthError,
    ProviderAuthExpired,
    ProviderTokenStore,
    http_post_form_json,
)


class FakeKeychain:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def store_secret(self, service: str, account: str, secret: str) -> None:
        self.data[(service, account)] = secret

    def get_secret(self, service: str, account: str) -> str | None:
        return self.data.get((service, account))

    def delete_secret(self, service: str, account: str) -> bool:
        return self.data.pop((service, account), None) is not None


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _flow(responses: list[dict[str, Any]], *, keychain: FakeKeychain | None = None):
    clock = FakeClock()
    queue = list(responses)

    def poll(_device_code: str) -> dict[str, Any]:
        return queue.pop(0) if queue else {"error": "authorization_pending"}

    flow = DeviceCodeAuthFlow(
        request_device_code=lambda: {
            "device_code": "dev-1",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://example.com/device",
            "expires_in": 900,
            "interval": 5,
        },
        poll_token=poll,
        store=ProviderTokenStore(keychain) if keychain is not None else None,
        clock=clock,
        sleep=clock.sleep,
    )
    return flow, clock


class TestDeviceCodeAuthFlow(unittest.TestCase):
    def test_success_stores_the_token(self) -> None:
        keychain = FakeKeychain()
        flow, clock = _flow(
            [{"error": "authorization_pending"}, {"error": "authorization_pending"}, {"access_token": "tok"}],
            keychain=keychain,
        )
        prompted: list[Any] = []
        self.assertEqual(flow.authorize("nous", on_prompt=prompted.append), "tok")
        self.assertEqual(prompted[0].user_code, "ABCD-EFGH")
        self.assertEqual(keychain.get_secret("hex-provider", "nous"), "tok")
        self.assertEqual(clock.sleeps, [5, 5, 5])

    def test_slow_down_increases_the_interval(self) -> None:
        flow, clock = _flow([{"error": "slow_down"}, {"access_token": "tok"}])
        self.assertEqual(flow.authorize("nous"), "tok")
        self.assertEqual(clock.sleeps, [5, 10])

    def test_expired_token_raises(self) -> None:
        flow, _ = _flow([{"error": "expired_token"}])
        with self.assertRaises(ProviderAuthExpired):
            flow.authorize("nous")

    def test_access_denied_raises(self) -> None:
        flow, _ = _flow([{"error": "access_denied"}])
        with self.assertRaises(ProviderAuthDenied):
            flow.authorize("nous")

    def test_timeout_raises(self) -> None:
        flow, _ = _flow([])
        with self.assertRaises(ProviderAuthExpired):
            flow.authorize("nous", timeout=12)

    def test_unexpected_error_raises(self) -> None:
        flow, _ = _flow([{"error": "server_error"}])
        with self.assertRaises(ProviderAuthError):
            flow.authorize("nous")

    def test_malformed_device_response_raises(self) -> None:
        flow = DeviceCodeAuthFlow(request_device_code=lambda: {"unexpected": True}, poll_token=lambda _: {})
        with self.assertRaises(ProviderAuthError):
            flow.authorize("nous")


class TestProviderTokenStore(unittest.TestCase):
    def test_round_trip(self) -> None:
        keychain = FakeKeychain()
        store = ProviderTokenStore(keychain)
        self.assertIsNone(store.load("nous"))
        store.save("nous", "tok")
        self.assertEqual(store.load("nous"), "tok")
        self.assertTrue(store.delete("nous"))
        self.assertIsNone(store.load("nous"))


class _OAuthHandler(BaseHTTPRequestHandler):
    polls = 0

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        if self.path == "/device":
            self._send(
                200,
                {
                    "device_code": "dev-1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "http://127.0.0.1/device",
                    "expires_in": 900,
                    "interval": 0,
                },
            )
        elif self.path == "/token":
            type(self).polls += 1
            if type(self).polls < 3:
                self._send(400, {"error": "authorization_pending"})
            else:
                self._send(200, {"access_token": "tok-123", "token_type": "bearer"})
        else:
            self._send(404, {"error": "not_found"})

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        return


class TestFakeOAuthServer(unittest.TestCase):
    def test_device_code_flow_over_http(self) -> None:
        _OAuthHandler.polls = 0
        server = HTTPServer(("127.0.0.1", 0), _OAuthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        keychain = FakeKeychain()
        try:
            flow = DeviceCodeAuthFlow(
                request_device_code=lambda: http_post_form_json(f"{base}/device", {"client_id": "hex"}),
                poll_token=lambda device_code: http_post_form_json(
                    f"{base}/token", {"device_code": device_code}
                ),
                store=ProviderTokenStore(keychain),
                sleep=lambda seconds: None,
            )
            token = flow.authorize("nous")
        finally:
            server.shutdown()
            thread.join(timeout=2)
        self.assertEqual(token, "tok-123")
        self.assertEqual(keychain.get_secret("hex-provider", "nous"), "tok-123")
        self.assertEqual(_OAuthHandler.polls, 3)


def test_zero_interval_is_clamped_to_one_second() -> None:
    clock = FakeClock()
    queue = [{"access_token": "tok"}]

    flow = DeviceCodeAuthFlow(
        request_device_code=lambda: {
            "device_code": "d",
            "user_code": "u",
            "verification_uri": "v",
            "interval": 0,
        },
        poll_token=lambda _device_code: queue.pop(0),
        clock=clock,
        sleep=clock.sleep,
    )
    assert flow.authorize("nous") == "tok"
    assert clock.sleeps == [1.0]
