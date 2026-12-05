"""Streaming SSE tests for CloudModelProvider and Orchestrator ReAct streaming."""

from __future__ import annotations

import io
import json
from unittest.mock import patch

from harness_core.providers.cloud_provider import CloudModelProvider, CloudProviderType


class _FakeSSEResp:
    def __init__(self, lines: list[bytes], content_type: str = "text/event-stream") -> None:
        self._lines = list(lines)
        self.status = 200
        self.headers = {"Content-Type": content_type}

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def __iter__(self):
        return iter(self._lines)

    def read(self) -> bytes:
        rem = b"".join(self._lines)
        self._lines.clear()
        return rem

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_cloud_provider_reports_streaming_capability() -> None:
    provider = CloudModelProvider(
        provider_type=CloudProviderType.CUSTOM,
        model_id="gpt-6-luna",
        api_key="test-key",
        base_url="https://example.invalid/v1",
    )
    assert provider.get_capabilities().supports_streaming is True


def test_openai_sse_streams_reasoning_and_tokens_incrementally() -> None:
    provider = CloudModelProvider(
        provider_type=CloudProviderType.CUSTOM,
        model_id="gpt-6-luna",
        api_key="test-key",
        base_url="https://example.invalid/v1",
    )
    sse_lines = [
        b'data: {"choices":[{"delta":{"reasoning_content":"Checking..."}}]}\n',
        b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n',
        b'data: {"choices":[{"delta":{"content":" world"}}]}\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}}\n',
        b"data: [DONE]\n",
    ]
    fake_resp = _FakeSSEResp(sse_lines)
    captured_reqs: list[dict] = []
    emitted: list[str] = []

    def _fake_urlopen(req, timeout=30.0):
        captured_reqs.append(json.loads(req.data.decode("utf-8")))
        return fake_resp

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        resp = provider.generate(
            prompt="Hi",
            stream_callback=emitted.append,
        )

    assert captured_reqs[0]["stream"] is True
    assert "".join(emitted) == "<think>Checking...</think>Hello world"
    assert emitted == ["<think>", "Checking...", "</think>", "Hello", " world"]
    assert resp.text == "Hello world"
    assert resp.usage.input_tokens == 10
    assert resp.usage.output_tokens == 4


def test_openai_sse_tool_calls_never_leak_to_stream_callback() -> None:
    provider = CloudModelProvider(
        provider_type=CloudProviderType.CUSTOM,
        model_id="gpt-6-luna",
        api_key="test-key",
        base_url="https://example.invalid/v1",
    )
    sse_lines = [
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"read_file","arguments":"{\\"path\\":"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"README.md\\"}"}}]}}]}\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n',
        b"data: [DONE]\n",
    ]
    fake_resp = _FakeSSEResp(sse_lines)
    emitted: list[str] = []

    with patch("urllib.request.urlopen", return_value=fake_resp):
        resp = provider.generate(
            prompt="Read readme",
            stream_callback=emitted.append,
        )

    assert emitted == []
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0]["name"] == "read_file"
    assert resp.tool_calls[0]["arguments"] == {"path": "README.md"}


def test_openai_sse_falls_back_gracefully_for_non_streaming_json_proxy() -> None:
    provider = CloudModelProvider(
        provider_type=CloudProviderType.CUSTOM,
        model_id="gpt-6-luna",
        api_key="test-key",
        base_url="https://example.invalid/v1",
    )
    body = json.dumps({
        "choices": [{"message": {"role": "assistant", "content": "Buffered reply"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }).encode("utf-8")
    fake_resp = _FakeSSEResp([body[:15], body[15:]], content_type="application/json")
    emitted: list[str] = []

    with patch("urllib.request.urlopen", return_value=fake_resp):
        resp = provider.generate(prompt="Hi", stream_callback=emitted.append)

    assert emitted == []
    assert resp.text == "Buffered reply"


def test_openai_sse_without_usage_estimates_input_tokens_from_messages_and_system() -> None:
    provider = CloudModelProvider(
        provider_type=CloudProviderType.CUSTOM,
        model_id="gpt-6-luna",
        api_key="test-key",
        base_url="https://example.invalid/v1",
    )
    sse_lines = [
        b'data: {"choices":[{"delta":{"content":"Picked up the prior task."}}]}\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
        b"data: [DONE]\n",
    ]
    fake_resp = _FakeSSEResp(sse_lines)
    long_system = "System instructions " * 40
    prior_user = "Original complex task description " * 20
    prior_assistant = "Earlier detailed analysis " * 20

    with patch("urllib.request.urlopen", return_value=fake_resp):
        resp = provider.generate(
            prompt="Try again?",
            system_prompt=long_system,
            messages=[
                {"role": "user", "content": prior_user},
                {"role": "assistant", "content": prior_assistant},
                {"role": "user", "content": "Try again?"},
            ],
            stream_callback=lambda _chunk: None,
        )

    expected_chars = len(long_system) + len(prior_user) + len(prior_assistant) + len("Try again?")
    assert resp.usage.input_tokens == expected_chars // 4
    assert resp.usage.input_tokens > 400
