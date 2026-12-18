"""Pinned plugin catalog format, validation and loading.

The catalog is a signed-off list of installable plugins: every entry points at
an HTTPS source pinned to a 40-hex commit/SHA. Validation is strict and
collection-friendly: ``validate_catalog`` returns every problem instead of
raising on the first one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

CATALOG_VERSION = 1
MAX_ENTRIES = 1000
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SOURCE_TYPES = {"git", "mcp"}
_ENTRY_FIELDS = {"name", "description", "source", "sha", "tags", "homepage"}
_SOURCE_FIELDS = {"type", "url", "ref", "path"}


@dataclass(frozen=True)
class CatalogEntry:
    """One validated catalog entry."""

    name: str
    description: str
    source_type: str
    url: str
    ref: str
    sha: str
    tags: tuple[str, ...]
    homepage: str = ""
    path: str = ""


def _validate_entry(raw: Any, index: int) -> list[str]:
    location = f"plugins[{index}]"
    if not isinstance(raw, dict):
        return [f"{location} must be an object."]
    errors: list[str] = []
    extra = set(raw) - _ENTRY_FIELDS
    if extra:
        errors.append(f"{location} has unsupported fields: {', '.join(sorted(extra))}.")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        errors.append(f"{location}.name must be a lowercase identifier.")
    description = raw.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 500:
        errors.append(f"{location}.description must contain 1-500 characters.")
    source = raw.get("source")
    if not isinstance(source, dict):
        errors.append(f"{location}.source must be an object.")
    else:
        extra_source = set(source) - _SOURCE_FIELDS
        if extra_source:
            errors.append(f"{location}.source has unsupported fields: {', '.join(sorted(extra_source))}.")
        if source.get("type") not in _SOURCE_TYPES:
            errors.append(f"{location}.source.type must be one of {', '.join(sorted(_SOURCE_TYPES))}.")
        url = source.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            errors.append(f"{location}.source.url must be an HTTPS URL.")
        ref = source.get("ref")
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 120:
            errors.append(f"{location}.source.ref must contain 1-120 characters.")
        path = source.get("path")
        if path is not None:
            if (
                not isinstance(path, str)
                or not path.strip()
                or PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts
            ):
                errors.append(f"{location}.source.path must be a relative path inside the repository.")
    sha = raw.get("sha")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        errors.append(f"{location}.sha must be a pinned 40-character lowercase hex digest.")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 10 or any(
        not isinstance(tag, str) or not _TAG_RE.fullmatch(tag) for tag in tags
    ):
        errors.append(f"{location}.tags must be at most 10 lowercase tags.")
    elif len(set(tags)) != len(tags):
        errors.append(f"{location}.tags must be unique.")
    homepage = raw.get("homepage", "")
    if homepage and (not isinstance(homepage, str) or not homepage.startswith(("https://", "http://"))):
        errors.append(f"{location}.homepage must be an HTTP(S) URL when set.")
    return errors


def validate_catalog(data: Any) -> list[str]:
    """Return every problem in a catalog document (empty list means valid)."""
    if not isinstance(data, dict):
        return ["catalog must be an object."]
    errors: list[str] = []
    extra = set(data) - {"version", "plugins"}
    if extra:
        errors.append(f"catalog has unsupported fields: {', '.join(sorted(extra))}.")
    version = data.get("version")
    if isinstance(version, bool) or version != CATALOG_VERSION:
        errors.append(f"catalog.version must be {CATALOG_VERSION}.")
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        return [*errors, "catalog.plugins must be a list."]
    if len(plugins) > MAX_ENTRIES:
        errors.append(f"catalog.plugins must contain at most {MAX_ENTRIES} entries.")
    seen: set[str] = set()
    for index, raw in enumerate(plugins):
        errors.extend(_validate_entry(raw, index))
        if isinstance(raw, dict) and isinstance(raw.get("name"), str):
            name = raw["name"]
            if name in seen:
                errors.append(f"duplicate plugin name in catalog: {name!r}.")
            seen.add(name)
    return errors


def load_catalog(path: Path | str) -> tuple[CatalogEntry, ...]:
    """Load and validate a catalog file, raising ValueError on any problem."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"catalog not found: {source}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read catalog {source}: {type(exc).__name__}") from exc
    errors = validate_catalog(data)
    if errors:
        raise ValueError("invalid plugin catalog: " + " ".join(errors))
    entries: list[CatalogEntry] = []
    for raw in data["plugins"]:
        entries.append(
            CatalogEntry(
                name=raw["name"],
                description=raw["description"].strip(),
                source_type=raw["source"]["type"],
                url=raw["source"]["url"],
                ref=raw["source"]["ref"].strip(),
                sha=raw["sha"],
                tags=tuple(raw.get("tags", [])),
                homepage=raw.get("homepage", ""),
                path=str(raw["source"].get("path") or ""),
            )
        )
    return tuple(entries)
