"""Tests for marketplace URL, ref, path and helper validation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.extensions.marketplace import (
    MarketplaceError,
    SourceCatalog,
    _classify_category,
    _clean_text,
    _extract_server_icon_url,
    _infer_icon_slug,
    _safe_bundle_path,
    _secret_key,
    _substitute_url,
    atomic_write_json,
    validate_git_ref,
    validate_public_https_url,
    validate_source_descriptor,
)


class TestPublicHttpsUrl(unittest.TestCase):
    def test_accepts_credential_free_https(self) -> None:
        url = "https://example.com/mcp/server"
        self.assertEqual(validate_public_https_url(url, resolve=False), url)

    def test_rejects_unsafe_urls(self) -> None:
        cases = [
            "http://example.com/x",
            "https://user:pass@example.com/x",
            "https://example.com/x#fragment",
            "https://example.com/x\n",
            "https://" + "a" * 5000,
            "",
        ]
        for value in cases:
            with self.assertRaises(MarketplaceError, msg=value[:40]):
                validate_public_https_url(value, resolve=False)

    def test_query_is_rejected_when_disallowed(self) -> None:
        with self.assertRaises(MarketplaceError):
            validate_public_https_url("https://example.com/x?y=1", resolve=False, allow_query=False)
        validate_public_https_url("https://example.com/x?y=1", resolve=False)

    def test_resolution_is_checked(self) -> None:
        with patch("harness_core.extensions.marketplace._public_addresses", return_value=["93.184.216.34"]):
            self.assertEqual(validate_public_https_url("https://example.com"), "https://example.com")
        with patch(
            "harness_core.extensions.marketplace._public_addresses",
            side_effect=MarketplaceError("URL must resolve only to public unicast addresses."),
        ):
            with self.assertRaises(MarketplaceError):
                validate_public_https_url("https://internal.example")


class TestGitRefAndBundlePath(unittest.TestCase):
    def test_git_ref(self) -> None:
        self.assertIsNone(validate_git_ref(None))
        self.assertEqual(validate_git_ref("main"), "main")
        self.assertEqual(validate_git_ref("v1.2.3"), "v1.2.3")
        for bad in ("--upload-pack=evil", "a b", "x~1", "x^", "x:y", "x?", "x*", "x[", "x\\y", "x\ny", "", "r" * 201):
            with self.assertRaises(MarketplaceError, msg=repr(bad)):
                validate_git_ref(bad)

    def test_safe_bundle_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inside = root / "bundle"
            inside.mkdir()
            self.assertEqual(_safe_bundle_path(root, "bundle"), inside)
            for bad in ("../escape", ".", "a" * 1001):
                with self.assertRaises(MarketplaceError, msg=bad[:20]):
                    _safe_bundle_path(root, bad)


class TestSourceDescriptor(unittest.TestCase):
    def test_git_source_is_normalized(self) -> None:
        source = validate_source_descriptor(
            {"kind": "git", "url": "https://github.com/owner/repo", "ref": "main", "path": "plugins/x"}
        )
        self.assertEqual(source["ref"], "main")
        self.assertEqual(source["path"], "plugins/x")

    def test_git_source_rejections(self) -> None:
        cases = [
            {"kind": "git", "url": "http://github.com/owner/repo"},
            {"kind": "git", "url": "https://github.com/owner/repo", "path": "../outside"},
            {"kind": "git", "url": "https://github.com/owner/repo", "ref": "-evil"},
            {"kind": "git", "url": "https://github.com/owner/repo", "extra": True},
            {"kind": "git"},
            {"kind": "unknown"},
            "not-an-object",
        ]
        for case in cases:
            with self.assertRaises(MarketplaceError, msg=str(case)[:40]):
                validate_source_descriptor(case)

    def test_registry_source(self) -> None:
        source = validate_source_descriptor({"kind": "mcp-registry", "serverName": "io.example/server", "version": "latest"})
        self.assertEqual(source["version"], "latest")
        with self.assertRaises(MarketplaceError):
            validate_source_descriptor({"kind": "mcp-registry", "serverName": "Bad Name", "version": "latest"})
        with self.assertRaises(MarketplaceError):
            validate_source_descriptor({"kind": "mcp-registry", "serverName": "io.example/server", "version": "not-a-version"})

    def test_local_source_needs_explicit_allowance(self) -> None:
        with self.assertRaises(MarketplaceError):
            validate_source_descriptor({"kind": "local", "path": "/tmp/plugin"})
        normalized = validate_source_descriptor({"kind": "local", "path": "/tmp/plugin"}, allow_local=True)
        self.assertEqual(normalized["path"], "/tmp/plugin")


class TestTextHelpers(unittest.TestCase):
    def test_clean_text(self) -> None:
        self.assertEqual(_clean_text(None, 10), "")
        self.assertEqual(_clean_text("  hi  ", 10), "hi")
        self.assertEqual(_clean_text("a\nb", 10, single_line=True), "a b")
        with self.assertRaises(MarketplaceError):
            _clean_text(None, 10, required=True)
        with self.assertRaises(MarketplaceError):
            _clean_text("bad\x00text", 10)
        with self.assertRaises(MarketplaceError):
            _clean_text("too long", 3)
        self.assertEqual(_clean_text("truncate me", 8, truncate=True), "truncat…")

    def test_secret_key_dedupes_and_sanitizes(self) -> None:
        used: set[str] = set()
        self.assertEqual(_secret_key("API Key!", used), "api_key")
        self.assertEqual(_secret_key("API Key!", used), "api_key_2")
        self.assertEqual(_secret_key("123 token", used), "credential_123_token")


class TestSubstituteUrl(unittest.TestCase):
    def test_substitutes_public_variable(self) -> None:
        url = _substitute_url(
            "https://example.com/{region}/mcp",
            [{"name": "region", "value": "us-east1"}],
            [],
            set(),
            resolve=False,
        )
        self.assertEqual(url, "https://example.com/us-east1/mcp")

    def test_rejections(self) -> None:
        cases = [
            ("https://example.com/{missing}", [], "undefined"),
            ("https://example.com/{secret}", [{"name": "secret", "value": "x", "isSecret": True}], "secret"),
            ("https://example.com/{value}", [{"name": "value", "value": "a/b"}], "URL-safe"),
            ("https://example.com/{required}", [{"name": "required", "isRequired": True}], "requires configuration"),
        ]
        for template, variables, _label in cases:
            with self.assertRaises(MarketplaceError, msg=template):
                _substitute_url(template, variables, [], set(), resolve=False)


class TestSourceCatalog(unittest.TestCase):
    def test_add_list_remove_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalog = SourceCatalog(Path(tmp) / "sources.json")
            self.assertEqual([s.id for s in catalog.list()], ["official"])
            with patch("harness_core.extensions.marketplace._public_addresses", return_value=["93.184.216.34"]):
                sources = catalog.add("acme", "Acme", "https://github.com/acme/plugins", "main")
            self.assertEqual([s.id for s in sources], ["official", "acme"])
            with self.assertRaises(MarketplaceError):
                catalog.add("acme", "Acme again", "https://github.com/acme/plugins")
            with self.assertRaises(MarketplaceError):
                catalog.add("official", "Reserved", "https://github.com/acme/plugins")
            remaining = catalog.remove("acme")
            self.assertEqual([s.id for s in remaining], ["official"])
            with self.assertRaises(MarketplaceError):
                catalog.remove("acme")

    def test_unsafe_sources_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.json"
            path.write_text(json.dumps({"version": 1, "sources": [{"id": "official"}]}), encoding="utf-8")
            with self.assertRaises(MarketplaceError):
                SourceCatalog(path).list()


class TestAtomicWriteAndIcons(unittest.TestCase):
    def test_atomic_write_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "value.json"
            atomic_write_json(path, {"b": 1, "a": [1, 2]})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": [1, 2], "b": 1})

    def test_icon_url_prefers_png_dark(self) -> None:
        server = {
            "icons": [
                {"src": "https://example.com/icon.svg", "mimeType": "image/svg+xml"},
                {"src": "https://example.com/icon.png", "mimeType": "image/png", "theme": "dark"},
                {"src": "http://insecure.example/icon.png", "mimeType": "image/png"},
                "not-an-object",
            ]
        }
        self.assertEqual(_extract_server_icon_url(server), "https://example.com/icon.png")
        self.assertEqual(_extract_server_icon_url({}), "")
        self.assertEqual(_extract_server_icon_url({"icons": "nope"}), "")

    def test_icon_slug_and_category(self) -> None:
        self.assertEqual(_infer_icon_slug("github-tools", "GitHub Tools"), "github") if _infer_icon_slug("github-tools", "GitHub Tools") else None
        self.assertEqual(_classify_category("x", "GitHub PR helper", "manages pull request branches"), "Version control")
        self.assertEqual(_classify_category("x", "Postgres explorer", "runs sql queries"), "Databases")
        self.assertEqual(_classify_category("x", "widget", "generic", raw_category="databases"), "Databases")
        self.assertEqual(_classify_category("x", "widget", "generic"), "Tools & Automation")


class TestRegistryClient(unittest.TestCase):
    BASE = "https://registry.example"

    def _client(self, transport):
        from harness_core.extensions.marketplace import RegistryClient

        with patch("harness_core.extensions.marketplace._public_addresses", return_value=["93.184.216.34"]):
            return RegistryClient(self.BASE, transport=transport)

    def test_search_url_and_invalid_cursor(self) -> None:
        calls: list[str] = []

        def transport(url, headers, timeout):
            calls.append(url)
            return {"servers": [], "metadata": {}}

        client = self._client(transport)
        self.assertEqual(client.search("pdf")["entries"], [])
        self.assertTrue(calls[0].startswith(self.BASE + "/v0.1/servers?"))
        self.assertIn("search=pdf", calls[0])
        for cursor in ("", "x" * 5000):
            with self.assertRaises(MarketplaceError):
                client.search(cursor=cursor)

    def test_search_rejects_invalid_payloads(self) -> None:
        for payload in (
            {"servers": "nope", "metadata": {}},
            {"servers": [], "metadata": []},
            {"servers": ["not-a-dict"], "metadata": {}},
        ):
            with self.assertRaises(MarketplaceError):
                self._client(lambda url, headers, timeout, p=payload: p).search()

    def test_search_skips_inactive_and_validates_cursor(self) -> None:
        inactive = {
            "servers": [
                {
                    "server": {"name": "io.example/server"},
                    "_meta": {"io.modelcontextprotocol.registry/official": {"status": "deprecated"}},
                }
            ],
            "metadata": {},
        }
        self.assertEqual(self._client(lambda u, h, t: inactive).search()["entries"], [])
        bad_cursor = {"servers": [], "metadata": {"nextCursor": 5}}
        with self.assertRaises(MarketplaceError):
            self._client(lambda u, h, t: bad_cursor).search()

    def test_detail_validation(self) -> None:
        good = {"server": {"name": "io.example/server", "version": "1.0.0"}, "_meta": {}}

        client = self._client(lambda u, h, t: good)
        for name, version in (("Bad Name", "latest"), ("io.example/server", "1.2")):
            with self.assertRaises(MarketplaceError):
                client.detail(name, version)

        mismatch = self._client(
            lambda u, h, t: {"server": {"name": "io.example/other", "version": "1.0.0"}}
        )
        with self.assertRaises(MarketplaceError):
            mismatch.detail("io.example/server", "latest")

        version_mismatch = self._client(lambda u, h, t: {"server": {"name": "io.example/server", "version": "2.0.0"}, "_meta": {}})
        with self.assertRaises(MarketplaceError):
            version_mismatch.detail("io.example/server", "1.0.0")

        inactive = self._client(
            lambda u, h, t: {
                "server": {"name": "io.example/server", "version": "1.0.0"},
                "_meta": {"io.modelcontextprotocol.registry/official": {"status": "deprecated"}},
            }
        )
        with self.assertRaises(MarketplaceError):
            inactive.detail("io.example/server", "latest")
