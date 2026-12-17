"""Graphify-filtered peer presence for JIT tool observations (KV-cache safe).

When the local agent reads, searches, or edits a file that overlaps an active
peer's scope claim or planned contract change, the gateway appends a compact
``<peer_activity>`` block to the tool observation instead of invalidating the
Turn-0 KV cache with injected system context.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_PEER_ACTIVITY_TOOLS = frozenset({
    "read_file", "search_files", "list_files", "write_file", "patch",
})
_MAX_PEER_BLOCKS = 3
_MAX_LISTED_PATHS = 4
_CONTRACT_WINDOW_SECONDS = 900


def normalize_rel_path(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.replace("\\", "/").lstrip("./").strip()
    if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
        return None
    return normalized


def paths_overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


class PeerActivityAdvisor:
    """Checks gateway tool targets against live peer claims and contract changes."""

    tools = _PEER_ACTIVITY_TOOLS

    def __init__(
        self,
        activity: Any,
        *,
        local_device_id: str,
        host_epoch_provider: Callable[[], int],
        workspace_root: Path | str | None = None,
        graphify: Any | None = None,
        now_provider: Callable[[], float] = time.time,
    ) -> None:
        self.activity = activity
        self.local_device_id = local_device_id
        self.host_epoch_provider = host_epoch_provider
        self.workspace_root = (
            Path(workspace_root).resolve() if workspace_root else None
        )
        self.graphify = graphify
        self._now = now_provider

    def advise(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        workspace_dir: Path | str | None = None,
    ) -> dict[str, Any] | None:
        if tool_id not in self.tools or not isinstance(args, dict):
            return None
        target = normalize_rel_path(args.get("path"))
        if target is None:
            return None
        epoch = self.host_epoch_provider()
        now = self._now()
        peers: dict[str, dict[str, Any]] = {}
        for lock in self.activity.scope_locks(host_epoch=epoch):
            author = lock["author_device_record_id"]
            if author == self.local_device_id:
                continue
            claimed = [p for p in lock.get("paths") or [] if isinstance(p, str)]
            relevance = "direct-overlap" if any(paths_overlap(target, p) for p in claimed) else None
            if relevance is None:
                relevance = self._graphify_hop_relevance(target, claimed)
            if relevance is None:
                continue
            entry = peers.setdefault(author, {
                "peer": author,
                "relevance": relevance,
                "state": None,
                "claims": [],
                "contract_changes": [],
                "expires_at": lock.get("expires_at"),
            })
            entry["claims"] = (entry["claims"] + claimed)[:_MAX_LISTED_PATHS]
            if relevance == "1-hop-caller" and entry["relevance"] == "direct-overlap":
                entry["relevance"] = "direct-overlap"
            elif entry["relevance"] != "direct-overlap":
                entry["relevance"] = relevance
        for event in self.activity.recent_activity(limit=100, host_epoch=epoch):
            if event["kind"] != "CONTRACT_CHANGE":
                continue
            if event["author_device_record_id"] == self.local_device_id:
                continue
            if now - event["created_at"] > _CONTRACT_WINDOW_SECONDS:
                continue
            author = event["author_device_record_id"]
            overlap = any(
                paths_overlap(target, normalize_rel_path(p) or "")
                for p in event.get("paths") or []
            )
            if not overlap:
                continue
            entry = peers.setdefault(author, {
                "peer": author,
                "relevance": "direct-overlap",
                "state": None,
                "claims": [],
                "contract_changes": [],
                "expires_at": None,
            })
            if len(entry["contract_changes"]) < _MAX_LISTED_PATHS:
                entry["contract_changes"].append({
                    "path": event["data"]["path"],
                    "symbol": event["data"]["symbol"],
                })
        for state_event in self.activity.peer_activity(host_epoch=epoch):
            entry = peers.get(state_event["author_device_record_id"])
            if entry is not None:
                entry["state"] = state_event["data"]["state"]
        peers = {
            peer: entry
            for peer, entry in peers.items()
            if entry["claims"] or entry["contract_changes"]
        }
        if not peers:
            return None
        ordered = sorted(
            peers.values(),
            key=lambda item: (
                item["relevance"] != "direct-overlap",
                item["expires_at"] or 0,
                item["peer"],
            ),
        )[:_MAX_PEER_BLOCKS]
        return {
            "relevance": ordered[0]["relevance"],
            "peers": ordered,
            "guidance": (
                f"Avoid editing '{target}' while the peer claim is active; "
                "build callers against the planned signature or call ask_peer."
            ),
        }

    def _graphify_hop_relevance(self, target: str, claimed: list[str]) -> str | None:
        if self.graphify is None or self.workspace_root is None or not claimed:
            return None
        try:
            report = self.graphify.compute_blast_radius(self.workspace_root, [target])
        except Exception:
            return None
        if report is None:
            return None
        dependents = {
            normalize_rel_path(p)
            for p in getattr(report, "hop1_dependents", None) or []
        }
        dependents.discard(None)
        for claim_path in claimed:
            normalized = normalize_rel_path(claim_path)
            if normalized and any(paths_overlap(normalized, dep) for dep in dependents):
                return "1-hop-caller"
        return None


def render_peer_activity_block(block: dict[str, Any]) -> str:
    """Render the advisor block as a bounded <peer_activity> observation suffix."""
    relevance = str(block.get("relevance") or "direct-overlap")
    lines = [f'<peer_activity relevance="{relevance}">']
    for entry in (block.get("peers") or [])[:_MAX_PEER_BLOCKS]:
        if not isinstance(entry, dict):
            continue
        peer = str(entry.get("peer") or "unknown")
        state = entry.get("state")
        claims = [str(p) for p in (entry.get("claims") or [])[:_MAX_LISTED_PATHS]]
        changes = entry.get("contract_changes") or []
        fragments = [f"Peer {peer}"]
        if state:
            fragments.append(f"state {state}")
        if claims:
            fragments.append(f"claim: {', '.join(claims)}")
        if changes:
            symbols = ", ".join(
                f"{c.get('symbol')} ({c.get('path')})" for c in changes[:_MAX_LISTED_PATHS]
            )
            fragments.append(f"planned contract change: {symbols}")
        lines.append("  " + " — ".join(fragments))
    guidance = str(block.get("guidance") or "")
    if guidance:
        lines.append(f"  Guidance: {guidance}")
    lines.append("</peer_activity>")
    return "\n".join(lines)


def peer_state_for_task_state(task_state: str) -> str | None:
    """Map a ledger task transition to the bounded fast-lane peer-state vocabulary."""
    return {
        "PLANNING": "PLANNING",
        "READY": "PLANNING",
        "RUNNING": "RUNNING",
        "SPECULATING": "RUNNING",
        "VERIFYING": "VERIFYING",
        "WAITING_APPROVAL": "PLANNING",
        "SUCCEEDED": "COMPLETED",
        "FAILED": "IDLE",
        "REJECTED": "IDLE",
        "CANCELED": "IDLE",
        "EXPIRED": "IDLE",
    }.get(str(task_state).upper())
