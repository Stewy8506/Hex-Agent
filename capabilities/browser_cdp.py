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
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from .browser import BrowserAction, BrowserActionResult

logger = logging.getLogger(__name__)


class CDPError(RuntimeError):
    """A Chrome DevTools Protocol call failed."""


CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
)


def find_chrome_binary(explicit: str | None = None) -> str | None:
    """Locate a Chrome/Chromium binary (explicit path wins, then known locations, then PATH)."""
    if explicit:
        return explicit if Path(explicit).is_file() else None
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


@dataclass
class ChromeProcess:
    """A launched Chrome with its page-level CDP endpoint."""

    process: subprocess.Popen
    endpoint: str
    profile_dir: Path
    temporary_profile: bool = True

    def close(self) -> None:
        """Terminate Chrome and drop a temporary profile directory."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.temporary_profile:
            shutil.rmtree(self.profile_dir, ignore_errors=True)


def launch_chrome(
    *,
    binary: str | None = None,
    profile_dir: Path | str | None = None,
    headless: bool = True,
    target_url: str = "about:blank",
    timeout: float = 15.0,
) -> ChromeProcess:
    """Launch Chrome with remote debugging and return its page CDP endpoint.

    ``profile_dir`` keeps cookies/logins across runs; without it a temporary
    profile is created and removed on close.
    """
    chrome = find_chrome_binary(binary)
    if chrome is None:
        raise CDPError("Chrome/Chromium was not found; pass an explicit binary path")
    temporary = profile_dir is None
    profile = Path(profile_dir) if profile_dir is not None else Path(tempfile.mkdtemp(prefix="hex-chrome-"))
    profile.mkdir(parents=True, exist_ok=True)
    args = [chrome]
    if headless:
        args.append("--headless=new")
    args += [
        "--remote-debugging-port=0",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--metrics-recording-only",
        target_url,
    ]
    process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    lines: list[str] = []

    def _read_stderr() -> None:
        if process.stderr is None:
            return
        for line in process.stderr:
            lines.append(line)
            if len(lines) > 200:
                del lines[:100]

    threading.Thread(target=_read_stderr, name="chrome-stderr", daemon=True).start()
    port: int | None = None
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline and port is None:
            for line in list(lines):
                match = re.search(r"DevTools listening on ws://127\.0\.0\.1:(\d+)/", line)
                if match:
                    port = int(match.group(1))
                    break
            if port is None:
                time.sleep(0.05)
        if port is None:
            raise CDPError("Chrome did not expose a DevTools endpoint before the timeout")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            targets = json.loads(response.read().decode("utf-8"))
        pages = [item for item in targets if isinstance(item, dict) and item.get("type") == "page"]
        if not pages:
            raise CDPError("Chrome exposed no page target")
        endpoint = str(pages[0].get("webSocketDebuggerUrl") or "")
        if not endpoint:
            raise CDPError("Chrome page target has no websocket endpoint")
        return ChromeProcess(process=process, endpoint=endpoint, profile_dir=profile, temporary_profile=temporary)
    except Exception:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        if temporary:
            shutil.rmtree(profile, ignore_errors=True)
        raise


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


    def query_element(self, selector: str) -> BrowserActionResult:
        """Return JSON details (tag, text, id, classes, box) for the first match."""

        def operation() -> BrowserActionResult:
            expression = (
                "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
                "if(!el) return null; const rect=el.getBoundingClientRect();"
                "return {tag: el.tagName.toLowerCase(),"
                " text: String(el.innerText || el.value || '').slice(0, 500),"
                " id: el.id || '', classes: String(el.className || ''),"
                " rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height}};})()"
            )
            value = self._evaluate_value(expression)
            if value is None:
                return self._result(BrowserAction.SNAPSHOT, ok=False, error=f"selector not found: {selector}")
            return self._result(BrowserAction.SNAPSHOT, content=json.dumps(value, default=str))

        return self._run(BrowserAction.SNAPSHOT, operation)

    def highlight(self, selector: str) -> BrowserActionResult:
        """Outline and scroll to an element so a human sees what would be acted on."""

        def operation() -> BrowserActionResult:
            expression = (
                "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
                "if(!el) return 'NOT_FOUND';"
                "el.style.outline='3px solid #ff3b30';"
                "el.scrollIntoView({block:'center'}); return 'HIGHLIGHTED';})()"
            )
            outcome = str(self._evaluate_value(expression))
            return self._result(
                BrowserAction.SNAPSHOT,
                content=outcome,
                ok=outcome == "HIGHLIGHTED",
                error=None if outcome == "HIGHLIGHTED" else f"selector not found: {selector}",
            )

        return self._run(BrowserAction.SNAPSHOT, operation)

    def close(self) -> None:
        self.session.close()


@dataclass(frozen=True)
class RecordingStep:
    """One recorded browser step: screenshot, accessibility snapshot and metadata."""

    label: str
    url: str
    title: str
    screenshot_path: str
    ax_snapshot_path: str
    recorded_at: str


def record_step(session: CDPBrowserSession, output_dir: Path | str, label: str) -> RecordingStep:
    """Capture a screenshot, the accessibility snapshot and page metadata for one step.

    Artifacts are written as ``NNN-<label>.{png,ax.txt,json}`` in *output_dir*.
    """
    from dataclasses import asdict
    from datetime import datetime, timezone

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "step"
    index = len(list(directory.glob("*.json")))
    stem = f"{index:03d}-{safe}"

    shot = session.screenshot(directory / f"{stem}.png")
    if not shot.ok:
        raise CDPError(f"recording screenshot failed: {shot.error}")
    ax = session.snapshot()
    ax_path = directory / f"{stem}.ax.txt"
    ax_path.write_text(ax.content or "", encoding="utf-8")

    info = session._evaluate_value("({url: location.href, title: document.title})") or {}
    info = info if isinstance(info, dict) else {}
    step = RecordingStep(
        label=label,
        url=str(info.get("url") or ""),
        title=str(info.get("title") or ""),
        screenshot_path=shot.screenshot_path,
        ax_snapshot_path=str(ax_path),
        recorded_at=datetime.now(timezone.utc).isoformat(),
    )
    (directory / f"{stem}.json").write_text(json.dumps(asdict(step), indent=2), encoding="utf-8")
    return step


class CloudBrowserProvider(Protocol):
    """Creates remote CDP endpoints (Browserbase, Browser Use, ...)."""

    def create_endpoint(self) -> str: ...


class HttpCloudBrowserProvider:
    """Generic cloud-browser session client.

    The provider API is configuration (URL, token, endpoint field), so one
    tested implementation serves Browserbase-style JSON APIs and similar.
    """

    def __init__(
        self,
        api_url: str,
        api_token: str = "",
        *,
        request: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
        endpoint_field: str = "connectUrl",
    ) -> None:
        if not api_url:
            raise ValueError("cloud browser API URL is required")
        self.api_url = api_url
        self.api_token = api_token
        self.endpoint_field = endpoint_field
        self._request = request or self._http_request

    @staticmethod
    def _http_request(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8")
        data = json.loads(body) if body else {}
        if not isinstance(data, dict):
            raise CDPError("cloud browser provider returned a non-object response")
        return data

    def create_endpoint(self) -> str:
        """Create a remote session and return its CDP websocket endpoint."""
        headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
        data = self._request(self.api_url, headers, {})
        endpoint = str(data.get(self.endpoint_field) or "")
        if not endpoint.startswith(("ws://", "wss://")):
            raise CDPError(f"cloud browser provider returned no CDP endpoint ({self.endpoint_field!r})")
        return endpoint

