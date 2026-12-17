"""Behaviour tests for the hermetic fixtures installed by tests/conftest.py."""

from __future__ import annotations

import os
import socket
import tempfile

import pytest

from tests.conftest import REAL_HOME


def test_network_fence_blocks_remote_connect() -> None:
    with pytest.raises(RuntimeError, match="Network access is disabled"):
        socket.create_connection(("192.0.2.1", 80), timeout=1)


def test_network_fence_allows_loopback() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=1)
        client.close()
    finally:
        server.close()


def test_home_write_guard_blocks_real_home() -> None:
    # Writing to the home directory itself would fail with IsADirectoryError if
    # the guard were absent, so a RuntimeError proves the audit hook fired
    # without ever risking a real file write.
    with pytest.raises(RuntimeError, match="real home directory"):
        with open(REAL_HOME, "w", encoding="utf-8"):
            pass


def test_tempdir_is_pinned() -> None:
    assert tempfile.gettempdir() == os.environ["TMPDIR"]
