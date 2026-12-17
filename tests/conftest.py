"""Global pytest fixtures ensuring host HOME / ~/.hex state never leaks into tests.

The isolation layers here mirror the guarantees CI relies on:

* a socket-level network fence (loopback and AF_UNIX stay allowed),
* a guard that fails a test which writes into the real home directory,
* a pinned temp directory so ``tempfile`` never touches the host,
* scrubbing of real credentials from the environment,
* a ``platforms`` marker for host-gated tests.
"""

from __future__ import annotations

import os
import re
import socket
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REAL_HOME = Path.home().resolve()
REPO_ROOT = Path(__file__).resolve().parents[1]
_ACTIVE_TEST = threading.local()

_SECRET_ENV_PATTERN = re.compile(
    r"(?:^|_)(?:API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?)$",
    re.IGNORECASE,
)


@pytest.fixture(autouse=True)
def _isolate_hex_user_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect HOME, HEX_HOME, and ProjectRegistry per test case."""
    fake_home = tmp_path / "home"
    fake_hex_home = fake_home / ".hex"
    fake_hex_home.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HEX_HOME", str(fake_hex_home))
    monkeypatch.setenv("HEX_PROJECTS_REGISTRY", str(fake_hex_home / "projects.json"))
    monkeypatch.setenv("HEX_LANG", "en")


def _is_local_address(address: Any) -> bool:
    """Loopback, wildcard binds and AF_UNIX paths are local; everything else is not."""
    if isinstance(address, (str, bytes)):
        return True  # AF_UNIX path
    if isinstance(address, tuple) and address:
        host = str(address[0])
        return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""} or host.startswith("127.")
    return True


@pytest.fixture(autouse=True)
def _fence_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Block non-local socket connections unless the test opts in."""
    if request.node.get_closest_marker("network") or os.environ.get("HEX_TEST_ALLOW_NETWORK"):
        yield
        return

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_local_address(address):
            return real_connect(sock, address, *args, **kwargs)
        raise RuntimeError(
            f"Network access is disabled in tests (blocked connect to {address!r}). "
            "Mark the test @pytest.mark.network to allow it."
        )

    def guarded_connect_ex(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_local_address(address):
            return real_connect_ex(sock, address, *args, **kwargs)
        raise RuntimeError(
            f"Network access is disabled in tests (blocked connect_ex to {address!r}). "
            "Mark the test @pytest.mark.network to allow it."
        )

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield


def _install_home_write_guard() -> None:
    """Install a one-time audit hook that rejects writes into the real home dir."""
    if getattr(_install_home_write_guard, "_installed", False):
        return

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event != "open" or not getattr(_ACTIVE_TEST, "active", False):
            return
        if os.environ.get("HEX_TEST_ALLOW_HOME_WRITE"):
            return
        path = args[0] if args else None
        if not isinstance(path, (str, bytes, os.PathLike)):
            return
        mode = args[1] if len(args) > 1 else ""
        flags = args[2] if len(args) > 2 else 0
        writing = False
        if isinstance(mode, str):
            writing = any(char in mode for char in "wax+")
        elif isinstance(flags, int):
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND))
        if not writing:
            return
        try:
            resolved = os.path.realpath(os.fspath(path))
        except OSError:
            return
        home = str(REAL_HOME)
        repo = str(REPO_ROOT)
        under_home = resolved == home or resolved.startswith(home + os.sep)
        under_repo = resolved == repo or resolved.startswith(repo + os.sep)
        if under_home and not under_repo:
            # The checkout is physically nested under the home directory but is
            # project state, not host user state; only guard outside it.
            raise RuntimeError(f"Test attempted to write into the real home directory: {resolved}")

    sys.addaudithook(_hook)
    _install_home_write_guard._installed = True


@pytest.fixture(autouse=True)
def _guard_real_home() -> Iterator[None]:
    """Fail a test that writes into the real home directory (audit-hook based)."""
    _install_home_write_guard()
    _ACTIVE_TEST.active = True
    try:
        yield
    finally:
        _ACTIVE_TEST.active = False


@pytest.fixture(scope="session", autouse=True)
def _pin_tempdir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point tempfile at the pytest basetemp for the whole session."""
    base = str(tmp_path_factory.getbasetemp())
    previous_env = os.environ.get("TMPDIR")
    previous_tempdir = tempfile.tempdir
    os.environ["TMPDIR"] = base
    tempfile.tempdir = base
    try:
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        if previous_env is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = previous_env


@pytest.fixture(scope="session", autouse=True)
def _scrub_secret_env() -> Iterator[None]:
    """Remove real credentials from the environment for the session."""
    removed = {key: os.environ.pop(key) for key in list(os.environ) if _SECRET_ENV_PATTERN.search(key)}
    try:
        yield
    finally:
        os.environ.update(removed)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip items whose ``platforms`` marker does not include this host."""
    for item in items:
        marker = item.get_closest_marker("platforms")
        if marker and marker.args and sys.platform not in marker.args:
            item.add_marker(
                pytest.mark.skip(reason=f"requires platform(s) {', '.join(map(str, marker.args))}; running {sys.platform}")
            )
