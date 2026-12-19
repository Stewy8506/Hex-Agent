"""Tests for the pinned plugin catalog format and the plugin boundary lint."""

from __future__ import annotations

import json
from pathlib import Path

from harness_core.extensions.catalog import (
    CATALOG_VERSION,
    CatalogEntry,
    load_catalog,
    validate_catalog,
)
from scripts.boundary_lint import lint_core, lint_plugin, main

SHA = "0123456789abcdef0123456789abcdef01234567"


def _catalog(**overrides: object) -> dict:
    entry = {
        "name": "acme-tools",
        "description": "Extra tools for HEX.",
        "source": {"type": "git", "url": "https://github.com/acme/hex-plugin", "ref": "v1.2.0"},
        "sha": SHA,
        "tags": ["tools", "acme"],
        "homepage": "https://acme.dev",
    }
    entry.update(overrides)
    return {"version": CATALOG_VERSION, "plugins": [entry]}


# --- catalog ---------------------------------------------------------------


def test_valid_catalog_passes() -> None:
    assert validate_catalog(_catalog()) == []


def test_load_catalog_returns_typed_entries(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(_catalog()), encoding="utf-8")
    entries = load_catalog(path)
    assert entries == (
        CatalogEntry(
            name="acme-tools",
            description="Extra tools for HEX.",
            source_type="git",
            url="https://github.com/acme/hex-plugin",
            ref="v1.2.0",
            sha=SHA,
            tags=("tools", "acme"),
            homepage="https://acme.dev",
        ),
    )


def test_catalog_rejects_unpinned_sha() -> None:
    errors = validate_catalog(_catalog(sha="main"))
    assert any("40-character" in error for error in errors)


def test_catalog_rejects_non_https_source() -> None:
    bad = _catalog()
    bad["plugins"][0]["source"]["url"] = "http://example.com/repo.git"
    errors = validate_catalog(bad)
    assert any("HTTPS" in error for error in errors)


def test_catalog_rejects_duplicate_names() -> None:
    doc = _catalog()
    doc["plugins"].append(dict(doc["plugins"][0]))
    errors = validate_catalog(doc)
    assert any("duplicate" in error for error in errors)


def test_catalog_rejects_unknown_fields_and_version() -> None:
    doc = _catalog()
    doc["plugins"][0]["signed_by"] = "someone"
    doc["version"] = 99
    errors = validate_catalog(doc)
    assert any("unsupported fields" in error for error in errors)
    assert any("version" in error for error in errors)


def test_load_catalog_raises_on_invalid(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(_catalog(sha="nope")), encoding="utf-8")
    try:
        load_catalog(path)
    except ValueError as exc:
        assert "invalid plugin catalog" in str(exc)
    else:
        raise AssertionError("load_catalog should reject an invalid catalog")


# --- boundary lint ---------------------------------------------------------


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_lint_core_flags_plugin_namespace_imports(tmp_path: Path) -> None:
    _write(tmp_path, "agent/bad.py", "import hex_plugin_foo\n")
    _write(tmp_path, "storage/worse.py", "from harness_core.extensions.plugins import thing\n")
    _write(tmp_path, "agent/ok.py", "import os\nfrom harness_core.providers import registry\n")
    violations = lint_core(tmp_path)
    assert len(violations) == 2
    assert any("hex_plugin_foo" in item for item in violations)
    assert any("harness_core.extensions.plugins" in item for item in violations)


def test_lint_plugin_allows_public_api_only(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "plugin.py",
        "import harness_core.gateway\n"
        "from harness_core.providers.registry import get_provider_spec\n"
        "from harness_core.extensions.plugin_api import PluginContext\n"
        "import os\n",
    )
    violations = lint_plugin(tmp_path)
    assert len(violations) == 1
    assert "harness_core.gateway" in violations[0]


def test_lint_plugin_ignores_relative_imports(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/plugin.py", "from . import helper\nfrom .helper import value\n")
    assert lint_plugin(tmp_path) == []


def test_boundary_lint_cli_exit_codes(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "agent/ok.py", "import os\n")
    assert main(["--repo-root", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": True, "violations": []}

    _write(tmp_path, "agent/bad.py", "import hex_plugin_x\n")
    assert main(["--repo-root", str(tmp_path), "--json"]) == 1


def test_lint_core_flags_mapped_root_imports(tmp_path: Path) -> None:
    _write(tmp_path, "agent/bad.py", "from providers.registry import get_provider_spec\n")
    _write(tmp_path, "tests/test_bad.py", "import storage.db\n")
    _write(
        tmp_path,
        "agent/ok.py",
        "from harness_core.providers.registry import get_provider_spec\nimport cloud.session\n",
    )
    violations = lint_core(tmp_path)
    assert len(violations) == 2, violations
    assert any("providers.registry" in item for item in violations)
    assert any("storage.db" in item for item in violations)


def test_catalog_source_path_must_be_relative() -> None:
    doc = _catalog()
    doc["plugins"][0]["source"]["path"] = "../outside"
    errors = validate_catalog(doc)
    assert any("source.path" in error for error in errors)


def test_repo_catalog_is_valid_and_pinned() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    entries = load_catalog(repo_root / "plugin-catalog.json")
    assert entries
    entry = entries[0]
    assert entry.name == "plugin-demo"
    assert entry.path == "docs/development/hermes-parity/examples/plugin-demo"
    assert len(entry.sha) == 40


def test_load_catalog_error_paths(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError):
        load_catalog(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_catalog(bad)


def test_catalog_rejects_non_object_and_non_list_plugins() -> None:
    assert validate_catalog([]) == ["catalog must be an object."]
    errors = validate_catalog({"version": 1, "plugins": "nope"})
    assert any("plugins must be a list" in error for error in errors)


def test_boundary_lint_ignores_non_python_and_reports_unparsable(tmp_path: Path) -> None:
    _write(tmp_path, "agent/notes.md", "import hex_plugin_x\n")  # not Python: ignored
    _write(tmp_path, "agent/broken.py", "def broken(:\n")  # unparsable
    violations = lint_core(tmp_path)
    assert len(violations) == 1
    assert "cannot parse" in violations[0]


def test_boundary_lint_plugin_reports_syntax_errors(tmp_path: Path) -> None:
    _write(tmp_path, "plugin.py", "def broken(:\n")
    violations = lint_plugin(tmp_path)
    assert len(violations) == 1
    assert "cannot parse" in violations[0]


def test_catalog_entry_field_rejections() -> None:
    assert any("tags" in error for error in validate_catalog(_catalog(tags="tools")))
    assert any("unique" in error for error in validate_catalog(_catalog(tags=["tools", "tools"])))
    assert any("homepage" in error for error in validate_catalog(_catalog(homepage="ftp://x")))
    bad_type = _catalog()
    bad_type["plugins"][0]["source"]["type"] = "ftp"
    assert any("source.type" in error for error in validate_catalog(bad_type))
