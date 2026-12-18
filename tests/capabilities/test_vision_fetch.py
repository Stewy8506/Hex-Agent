"""Tests for the bounded, allowlisted remote image fetch used by vision."""

from __future__ import annotations

import email.message
import socket
import unittest
import urllib.error
from unittest.mock import patch

from harness_core.capabilities.vision import _fetch_remote_image


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "image/png") -> None:
        self._body = body
        headers = email.message.Message()
        headers["Content-Type"] = content_type
        self.headers = headers

    def read(self, amount: int | None = None) -> bytes:
        return self._body if amount is None else self._body[:amount]

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


class _FakeOpener:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.opened: list[str] = []

    def open(self, request: object, timeout: float | None = None) -> object:
        self.opened.append(request.full_url)  # type: ignore[attr-defined]
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _resolver(public_hosts: tuple[str, ...]):
    def _getaddrinfo(host: str, port: object, *args: object, **kwargs: object):
        address = "93.184.216.34" if host in public_hosts else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    return _getaddrinfo


def _redirect(location: str) -> urllib.error.HTTPError:
    headers = email.message.Message()
    headers["Location"] = location
    return urllib.error.HTTPError("https://example.com/a.png", 302, "Found", headers, None)


class TestRemoteImageFetch(unittest.TestCase):
    def _fetch(self, url: str, responses: list[object], public_hosts: tuple[str, ...] = ("example.com",), **kwargs: object):
        opener = _FakeOpener(responses)
        with (
            patch("harness_core.capabilities.vision.socket.getaddrinfo", _resolver(public_hosts)),
            patch("harness_core.capabilities.vision.urllib.request.build_opener", return_value=opener),
        ):
            return _fetch_remote_image(url, **kwargs), opener

    def test_public_image_accepted(self) -> None:
        (data, mime), _ = self._fetch("https://example.com/a.png", [_FakeResponse(b"PNGDATA")])
        self.assertEqual(data, b"PNGDATA")
        self.assertEqual(mime, "image/png")

    def test_private_host_refused_before_request(self) -> None:
        opener = _FakeOpener([])
        with (
            patch("harness_core.capabilities.vision.socket.getaddrinfo", _resolver(())),
            patch("harness_core.capabilities.vision.urllib.request.build_opener", return_value=opener),
        ):
            with self.assertRaises(PermissionError):
                _fetch_remote_image("http://internal.local/a.png")
        self.assertEqual(opener.opened, [])

    def test_link_local_metadata_endpoint_refused(self) -> None:
        def _metadata(host: str, port: object, *args: object, **kwargs: object):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]

        with patch("harness_core.capabilities.vision.socket.getaddrinfo", _metadata):
            with self.assertRaises(PermissionError):
                _fetch_remote_image("http://169.254.169.254/latest/meta-data")

    def test_non_image_refused(self) -> None:
        with self.assertRaises(ValueError):
            self._fetch("https://example.com/a.html", [_FakeResponse(b"<html>", "text/html")])

    def test_oversized_refused(self) -> None:
        with self.assertRaises(ValueError):
            self._fetch("https://example.com/a.png", [_FakeResponse(b"x" * 20)], max_bytes=10)

    def test_redirect_to_private_host_refused(self) -> None:
        with self.assertRaises(PermissionError):
            self._fetch("https://example.com/a.png", [_redirect("http://127.0.0.1/secret")])

    def test_redirect_to_public_host_followed(self) -> None:
        (data, _), opener = self._fetch(
            "https://example.com/a.png",
            [_redirect("https://cdn.example.com/a.png"), _FakeResponse(b"PNG2")],
            public_hosts=("example.com", "cdn.example.com"),
        )
        self.assertEqual(data, b"PNG2")
        self.assertEqual(opener.opened[-1], "https://cdn.example.com/a.png")
