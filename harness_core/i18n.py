"""Lightweight i18n for HEX user-facing messages.

Catalogs are JSON files in ``harness_core/locales/<lang>.json``. Lookup falls
back ``locale -> en -> key`` and supports ``str.format`` interpolation. The
catalogs are cached per process and can be reset for tests.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LOCALE = "en"
LOCALES_DIR = Path(__file__).parent / "locales"

_lock = threading.RLock()
_catalogs: dict[str, dict[str, str]] = {}
_active_locale: str | None = None


def available_locales() -> list[str]:
    """Locales shipped with this install."""
    if not LOCALES_DIR.is_dir():
        return []
    return sorted(path.stem for path in LOCALES_DIR.glob("*.json"))


def resolve_locale(explicit: str | None = None) -> str:
    """Pick a supported locale from an argument, ``HEX_LANG`` or ``LANG``."""
    candidate = (explicit or os.environ.get("HEX_LANG") or os.environ.get("LANG") or "").strip()
    candidate = candidate.split(".")[0].split("_")[0].split("-")[0].lower()
    return candidate if candidate in available_locales() else DEFAULT_LOCALE


def _catalog(locale: str) -> dict[str, str]:
    with _lock:
        if locale not in _catalogs:
            path = LOCALES_DIR / f"{locale}.json"
            data: object = {}
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Cannot load i18n catalog %s: %s", path, exc)
            _catalogs[locale] = (
                {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}
            )
        return _catalogs[locale]


def set_locale(locale: str | None) -> str:
    """Activate a locale for this process; returns the resolved locale."""
    global _active_locale
    with _lock:
        _active_locale = resolve_locale(locale)
        return _active_locale


def get_locale() -> str:
    with _lock:
        return _active_locale if _active_locale is not None else resolve_locale()


def t(key: str, **params: object) -> str:
    """Translate *key*, falling back to English and then to the key itself."""
    template = _catalog(get_locale()).get(key) or _catalog(DEFAULT_LOCALE).get(key) or key
    if not params:
        return template
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template


def reset_cache() -> None:
    """Drop cached catalogs (tests, or after installing new locales)."""
    global _active_locale
    with _lock:
        _catalogs.clear()
        _active_locale = None
