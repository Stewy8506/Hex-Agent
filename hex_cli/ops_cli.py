"""Combined dispatch for operational CLI commands (``update``, ``provider``)."""

from __future__ import annotations

from typing import Any


def dispatch_ops_command(args: Any) -> int:
    """Route ``hex update`` and ``hex provider`` to their implementations."""
    if getattr(args, "cmd", "") == "provider":
        from harness_core.client.provider_cli import run_provider_command

        return run_provider_command(args)
    from harness_core.client.commands.update import run_update_command

    return run_update_command(args)
