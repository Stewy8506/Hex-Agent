"""Tests for harness_core.i18n."""

from __future__ import annotations

import json

import pytest

from harness_core import i18n


@pytest.fixture(autouse=True)
def _clean() -> None:
    i18n.reset_cache()
    yield
    i18n.reset_cache()


def test_resolve_locale_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEX_LANG", raising=False)
    monkeypatch.delenv("LANG", raising=False)
    assert i18n.resolve_locale() == "en"
    monkeypatch.setenv("LANG", "es_ES.UTF-8")
    assert i18n.resolve_locale() == "es"
    monkeypatch.setenv("HEX_LANG", "en")
    assert i18n.resolve_locale() == "en"
    assert i18n.resolve_locale("zz") == "en"  # unsupported falls back


def test_translation_and_fallback() -> None:
    assert i18n.t("web.unauthorized") == "Unauthorized"
    assert i18n.set_locale("es") == "es"
    assert i18n.t("web.unauthorized") == "No autorizado"
    assert i18n.t("missing.key") == "missing.key"


def test_interpolation_and_bad_params() -> None:
    i18n.set_locale("en")
    assert i18n.t("acp.method_not_found", method="x/y") == "Method not found: x/y"
    assert i18n.t("acp.method_not_found") == "Method not found: {method}"


def test_every_catalog_is_complete() -> None:
    en = json.loads((i18n.LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    for path in sorted(i18n.LOCALES_DIR.glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        missing = sorted(set(en) - set(catalog))
        assert not missing, f"{path.name} is missing {missing}"


def test_more_than_two_locales_ship() -> None:
    assert {"en", "es", "fr", "de", "hi"} <= set(i18n.available_locales())


def test_extraction_check_passes_on_repository() -> None:
    from scripts.extract_i18n import main

    assert main(["--check"]) == 0


def test_extraction_detects_missing_key(tmp_path, monkeypatch) -> None:
    from scripts import extract_i18n

    source = tmp_path / "pkg"
    source.mkdir()
    (source / "module.py").write_text(
        'from harness_core.i18n import t\n\nt("missing.key")\nt("present.key")\n',
        encoding="utf-8",
    )
    catalog = tmp_path / "en.json"
    catalog.write_text('{"present.key": "Present"}', encoding="utf-8")
    monkeypatch.setattr(extract_i18n, "CATALOG", catalog)
    monkeypatch.setattr(extract_i18n, "SCAN_DIRS", ("pkg",))
    monkeypatch.setattr(extract_i18n, "ROOT", tmp_path)
    assert extract_i18n.main(["--check"]) == 1
    assert extract_i18n.main([]) == 0


def test_missing_key_falls_back_to_english(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "en.json").write_text('{"only.en": "English only"}', encoding="utf-8")
    (tmp_path / "es.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
    i18n.reset_cache()
    assert i18n.set_locale("es") == "es"
    assert i18n.t("only.en") == "English only"


def test_unreadable_catalog_degrades_to_key(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "en.json").write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
    i18n.reset_cache()
    assert i18n.t("any.key") == "any.key"


def test_set_locale_none_resolves_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEX_LANG", "de")
    assert i18n.set_locale(None) == "de"
    assert i18n.get_locale() == "de"


def test_reset_cache_clears_the_active_locale() -> None:
    i18n.set_locale("es")
    i18n.reset_cache()
    assert i18n.get_locale() in i18n.available_locales()


def test_interpolation_with_unknown_placeholder_returns_template() -> None:
    assert i18n.t("acp.method_not_found", other="x") == "Method not found: {method}"


def test_translations_are_non_empty_for_every_locale() -> None:
    for locale in i18n.available_locales():
        i18n.set_locale(locale)
        for key in ("web.unauthorized", "acp.method_not_found"):
            assert i18n.t(key).strip(), (locale, key)


def test_extraction_recognizes_aliases_and_ignores_dynamic_keys(tmp_path, monkeypatch) -> None:
    from scripts import extract_i18n

    source = tmp_path / "pkg"
    source.mkdir()
    (source / "module.py").write_text(
        "from harness_core.i18n import t as _i18n_t\n"
        '_i18n_t("alias.key")\n'
        'name = "x"\n'
        "t(name)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(extract_i18n, "SCAN_DIRS", ("pkg",))
    monkeypatch.setattr(extract_i18n, "ROOT", tmp_path)
    assert extract_i18n.used_keys() == {"alias.key"}


def test_missing_locales_dir_degrades_to_keys(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path / "missing")
    i18n.reset_cache()
    assert i18n.available_locales() == []
    assert i18n.resolve_locale("fr") == "en"
    assert i18n.t("any.key") == "any.key"
