"""Pluggable memory providers for HEX.

The core defines the contract and a manager; it never inspects a provider's
internals. The built-in governed memory is one provider among several, and
external providers (user-modelling services, vector stores) plug in through the
same interface. Exactly one external provider is bound per profile, and recall
is fail-open: a broken provider never blocks the built-in results.
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MemoryEntry:
    """One portable memory item across providers."""

    entry_id: str
    subject: str
    content: str
    scope: str = "project"
    project_id: str = ""
    confidence: float = 0.9
    metadata: dict[str, Any] = field(default_factory=dict)


class MemoryProvider(ABC):
    """Contract for a memory backend."""

    name: str = "provider"

    @abstractmethod
    def available(self) -> bool:
        """True when the provider can serve requests right now."""

    @abstractmethod
    def recall(self, query: str, *, project_id: str, limit: int = 10) -> list[MemoryEntry]:
        """Return relevant entries for a project."""

    @abstractmethod
    def remember(self, entry: MemoryEntry) -> str:
        """Store an entry and return its id."""

    @abstractmethod
    def forget(self, entry_id: str) -> bool:
        """Remove an entry; True when it existed."""

    def shutdown(self) -> None:
        """Release resources (optional)."""
        return None


class BuiltinMemoryProvider(MemoryProvider):
    """Adapts the governed memory service (or any compatible store)."""

    name = "builtin"

    def __init__(self, service: Any) -> None:
        self._service = service

    def available(self) -> bool:
        return self._service is not None

    def recall(self, query: str, *, project_id: str, limit: int = 10) -> list[MemoryEntry]:
        if self._service is None:
            return []
        rows = self._service.retrieve_memories(project_id=project_id, query=query)
        entries: list[MemoryEntry] = []
        for row in list(rows)[:limit]:
            if not isinstance(row, dict):
                continue
            entries.append(
                MemoryEntry(
                    entry_id=str(row.get("memory_id") or ""),
                    subject=str(row.get("subject") or ""),
                    content=str(row.get("content") or ""),
                    scope=str(row.get("scope") or "project"),
                    project_id=str(row.get("project_id") or ""),
                    confidence=float(row.get("confidence") or 0.9),
                    metadata={"source": "builtin"},
                )
            )
        return entries

    def remember(self, entry: MemoryEntry) -> str:
        if self._service is None:
            raise RuntimeError("built-in memory provider is not configured")
        saved = self._service.write_memory(
            scope=entry.scope,
            project_id=entry.project_id or None,
            subject=entry.subject,
            content=entry.content,
            confidence=entry.confidence,
            provenance=dict(entry.metadata),
        )
        return str(saved.get("memory_id") or "")

    def forget(self, entry_id: str) -> bool:
        if self._service is None:
            return False
        try:
            self._service.forget_memory(entry_id)
        except KeyError:
            return False
        return True


class MemoryManager:
    """Routes memory operations to the bound external provider and the built-in one."""

    def __init__(
        self,
        providers: list[MemoryProvider] | None = None,
        *,
        builtin: MemoryProvider | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, MemoryProvider] = {provider.name: provider for provider in (providers or [])}
        if builtin is not None:
            self._providers.setdefault(builtin.name, builtin)
        self._active_external: str | None = None
        self._project_id: str = ""

    def register(self, provider: MemoryProvider) -> None:
        with self._lock:
            self._providers[provider.name] = provider

    @property
    def project_id(self) -> str:
        with self._lock:
            return self._project_id

    @property
    def active_provider(self) -> str | None:
        with self._lock:
            return self._active_external

    def provider_names(self) -> list[str]:
        with self._lock:
            return sorted(self._providers)

    def bind(self, project_id: str, *, provider: str | None = None) -> None:
        """Bind this manager to one project and (optionally) one external provider."""
        with self._lock:
            if provider is not None and provider not in self._providers:
                raise KeyError(f"unknown memory provider: {provider}")
            self._project_id = str(project_id)
            self._active_external = provider

    def _external(self) -> MemoryProvider | None:
        if self._active_external is None or self._active_external == "builtin":
            return None
        return self._providers.get(self._active_external)

    def _builtin(self) -> MemoryProvider | None:
        return self._providers.get("builtin")

    def recall(self, query: str, *, limit: int = 10) -> list[MemoryEntry]:
        """Recall from the external provider first, then built-in; fail-open."""
        with self._lock:
            project_id = self._project_id
            external = self._external()
            builtin = self._builtin()
        results: list[MemoryEntry] = []
        seen: set[str] = set()

        def collect(provider: MemoryProvider) -> None:
            try:
                found = provider.recall(query, project_id=project_id, limit=limit)
            except Exception as exc:  # a provider failure must not block recall
                logger.warning("Memory provider %s recall failed: %s", provider.name, exc)
                return
            for entry in found:
                if entry.entry_id and entry.entry_id not in seen:
                    seen.add(entry.entry_id)
                    results.append(entry)

        if external is not None:
            collect(external)
        if builtin is not None:
            collect(builtin)
        return results[: max(1, int(limit))]

    def remember(self, entry: MemoryEntry) -> str:
        """Store through the external provider when bound, else the built-in one."""
        with self._lock:
            external = self._external()
            builtin = self._builtin()
        if external is not None:
            try:
                return external.remember(entry)
            except Exception as exc:
                logger.warning("Memory provider %s write failed (%s); using built-in", external.name, exc)
        if builtin is not None:
            return builtin.remember(entry)
        raise RuntimeError("no memory provider is available")

    def forget(self, entry_id: str) -> bool:
        """Forget in the external provider first, then the built-in one."""
        with self._lock:
            providers = [item for item in (self._external(), self._builtin()) if item is not None]
        for provider in providers:
            try:
                if provider.forget(entry_id):
                    return True
            except Exception as exc:
                logger.warning("Memory provider %s forget failed: %s", provider.name, exc)
        return False

    def shutdown(self) -> dict[str, str]:
        """Shut every provider down, reporting each outcome instead of raising."""
        with self._lock:
            providers = list(self._providers.values())
        results: dict[str, str] = {}
        for provider in providers:
            try:
                provider.shutdown()
                results[provider.name] = "closed"
            except Exception as exc:
                results[provider.name] = f"error: {exc}"
                logger.warning("Memory provider %s shutdown failed: %s", provider.name, exc)
        return results
