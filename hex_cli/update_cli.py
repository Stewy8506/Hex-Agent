"""Parser registration for ``hex update`` (extracted from cli.py)."""

from __future__ import annotations

import argparse


def add_update_parser(sub: argparse._SubParsersAction) -> None:
    """Register the ``update`` command and its options."""
    p_update = sub.add_parser(
        "update", help="Check hex-backend for signed component updates and rollout verdicts"
    )
    p_update.add_argument("--channel", default=None, help="Release channel (default: HEX_CLOUD_CHANNEL or stable)")
    p_update.add_argument("--manifest", action="store_true", help="Print the signed release manifest for the channel")
    p_update.add_argument("--base-url", default=None, help="hex-backend base URL override (default: HEX_BACKEND_URL or http://127.0.0.1:8787)")
    p_update.add_argument("--json", action="store_true", help="Emit raw JSON output")
