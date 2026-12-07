"""Global pytest fixtures ensuring host HOME / ~/.hex state never leaks into tests."""

from __future__ import annotations

from pathlib import Path
import pytest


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
