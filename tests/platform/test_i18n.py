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
    assert i18n.resolve_locale("fr") == "en"  # unsupported falls back


def test_translation_and_fallback() -> None:
    assert i18n.t("web.unauthorized") == "Unauthorized"
    assert i18n.set_locale("es") == "es"
    assert i18n.t("web.unauthorized") == "No autorizado"
    assert i18n.t("missing.key") == "missing.key"


def test_interpolation_and_bad_params() -> None:
    i18n.set_locale("en")
    assert i18n.t("acp.method_not_found", method="x/y") == "Method not found: x/y"
    assert i18n.t("acp.method_not_found") == "Method not found: {method}"


def test_catalog_completeness() -> None:
    en = json.loads((i18n.LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    es = json.loads((i18n.LOCALES_DIR / "es.json").read_text(encoding="utf-8"))
    assert set(en) <= set(es)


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
