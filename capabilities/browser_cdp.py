"""Chrome DevTools Protocol automation over the declared websockets dependency.

The HTML-only session in :mod:`harness_core.capabilities.browser` remains the
fallback when no CDP endpoint is attached. :class:`CDPBrowserSession` drives a
real Chrome/Chromium page and returns the same ``BrowserActionResult`` objects,
so callers do not care which backend served an action.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from .browser import BrowserAction, BrowserActionResult

logger = logging.getLogger(__name__)


class CDPError(RuntimeError):
    """A Chrome DevTools Protocol call failed."""


class CDPSession:
    """Synchronous facade over an asyncio CDP websocket connection.

    A dedicated event loop runs in a daemon thread; calls are submitted with
    ``run_coroutine_threadsafe`` and bounded by a timeout.
    """

    def __init__(self, endpoint: str, timeout: float = 10.0) -> None:
        self.endpoint = endpoint
        self.timeout = float(timeout)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="cdp-event-loop", daemon=True)
        self._thread.start()
        self._websocket: Any = None
        self._next_id = 0
        self._responses: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coroutine: Any) -> Any:
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(timeout=self.timeout + 5.0)

    async def _connect(self) -> None:
        import websockets

        self._websocket = await websockets.connect(self.endpoint, open_timeout=self.timeout)
        self._reader = asyncio.create_task(self._read_messages())

    async def _read_messages(self) -> None:
        try:
            async for raw in self._websocket:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    pending = self._responses.pop(message["id"], None)
                    if pending is not None and not pending.done():
                        pending.set_result(message)
        except Exception as exc:  # connection loss must wake every pending call
            for pending in list(self._responses.values()):
                if not pending.done():
                    pending.set_exception(ConnectionError(f"CDP connection lost: {exc}"))
            self._responses.clear()

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._websocket is None:
            raise ConnectionError("CDP session is not connected")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = self._loop.create_future()
        self._responses[request_id] = future
        payload = json.dumps({"id": request_id, "method": method, "params": params})
        await self._websocket.send(payload)
        try:
            response = await asyncio.wait_for(future, timeout=self.timeout)
        except asyncio.TimeoutError:
            self._responses.pop(request_id, None)
            raise TimeoutError(f"CDP call {method!r} timed out after {self.timeout}s") from None
        if response.get("error"):
            raise CDPError(f"CDP error for {method}: {response['error']}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def connect(self) -> None:
        """Open the websocket and start the message reader."""
        self._submit(self._connect())

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one CDP command and return its result."""
        return self._submit(self._call(method, params or {}))

    def close(self) -> None:
        """Close the websocket and stop the event loop."""
        if self._websocket is not None:
            with contextlib.suppress(Exception):
                self._submit(self._websocket.close())
            self._websocket = None
        if self._reader is not None:
            self._loop.call_soon_threadsafe(self._reader.cancel)
            self._reader = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2)


class CDPBrowserSession:
    """Drive a page over CDP, returning the shared browser action results."""

    def __init__(self, endpoint: str, timeout: float = 30.0) -> None:
        self.session = CDPSession(endpoint, timeout=timeout)

    def connect(self) -> None:
        self.session.connect()

    def _result(self, action: BrowserAction, **fields: Any) -> BrowserActionResult:
        return BrowserActionResult(action=action.value, **fields)

    def _run(self, action: BrowserAction, operation: Any) -> BrowserActionResult:
        try:
            return operation()
        except (CDPError, ConnectionError, OSError, TimeoutError, ValueError) as exc:
            logger.warning("CDP %s failed: %s", action.value, exc)
            return self._result(action, ok=False, error=str(exc))

    def _evaluate_value(self, expression: str) -> Any:
        result = self.session.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        remote = result.get("result") or {}
        if "value" in remote:
            return remote["value"]
        return remote.get("description", "")

    def navigate(self, url: str) -> BrowserActionResult:
        """Navigate the page and wait (bounded) for the load to complete."""

        def operation() -> BrowserActionResult:
            self.session.call("Page.enable")
            self.session.call("Page.navigate", {"url": url})
            for _ in range(100):
                if self._evaluate_value("document.readyState") == "complete":
                    break
                time.sleep(0.05)
            info = self._evaluate_value("({url: location.href, title: document.title})") or {}
            return self._result(
                BrowserAction.NAVIGATE,
                url=str(info.get("url") or url) if isinstance(info, dict) else url,
                title=str(info.get("title") or "") if isinstance(info, dict) else "",
                content=str(self._evaluate_value("document.body ? document.body.innerText.slice(0, 4000) : ''")),
            )

        return self._run(BrowserAction.NAVIGATE, operation)

    def snapshot(self) -> BrowserActionResult:
        """Return the accessibility tree as text."""

        def operation() -> BrowserActionResult:
            result = self.session.call("Accessibility.getFullAXTree")
            lines: list[str] = []
            for node in (result.get("nodes") or [])[:500]:
                role = (node.get("role") or {}).get("value")
                name = (node.get("name") or {}).get("value")
                if role and name:
                    lines.append(f"{role}: {name}")
            return self._result(BrowserAction.SNAPSHOT, content="\n".join(lines))

        return self._run(BrowserAction.SNAPSHOT, operation)

    def click(self, selector: str) -> BrowserActionResult:
        """Click the first element matching *selector*."""

        def operation() -> BrowserActionResult:
            expression = (
                "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
                "if(!el) return 'NOT_FOUND'; el.click(); return 'CLICKED';})()"
            )
            outcome = str(self._evaluate_value(expression))
            return self._result(
                BrowserAction.CLICK,
                content=outcome,
                ok=outcome == "CLICKED",
                error=None if outcome == "CLICKED" else f"selector not found: {selector}",
            )

        return self._run(BrowserAction.CLICK, operation)

    def type(self, selector: str, text: str) -> BrowserActionResult:
        """Focus *selector*, set its value and dispatch an input event."""

        def operation() -> BrowserActionResult:
            expression = (
                "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
                "if(!el) return 'NOT_FOUND'; el.focus(); el.value = " + json.dumps(text) + ";"
                "el.dispatchEvent(new Event('input', {bubbles: true})); return 'TYPED';})()"
            )
            outcome = str(self._evaluate_value(expression))
            return self._result(
                BrowserAction.TYPE,
                content=outcome,
                ok=outcome == "TYPED",
                error=None if outcome == "TYPED" else f"selector not found: {selector}",
            )

        return self._run(BrowserAction.TYPE, operation)

    def evaluate(self, script: str) -> BrowserActionResult:
        """Evaluate JavaScript in the page and return its value."""

        def operation() -> BrowserActionResult:
            value = self._evaluate_value(str(script))
            content = value if isinstance(value, str) else json.dumps(value)
            return self._result(BrowserAction.EVALUATE, content=content)

        return self._run(BrowserAction.EVALUATE, operation)

    def screenshot(self, output_path: Path | str | None = None) -> BrowserActionResult:
        """Capture a PNG of the viewport and write it to disk."""

        def operation() -> BrowserActionResult:
            result = self.session.call("Page.captureScreenshot", {"format": "png"})
            data = base64.b64decode(str(result.get("data", "")))
            target = Path(output_path) if output_path else Path.cwd() / "cdp_screenshot.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            return self._result(
                BrowserAction.SCREENSHOT,
                screenshot_path=str(target),
                content=f"{len(data)} bytes",
            )

        return self._run(BrowserAction.SCREENSHOT, operation)

    def close(self) -> None:
        self.session.close()
