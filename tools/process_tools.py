"""Background process tool implementation behind the ToolGateway.

Kept out of ``harness_core/gateway.py`` so the gateway stays a thin policy
boundary (and within its code-health size cap).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from harness_core.storage.sandbox import prepare_background_command

logger = logging.getLogger(__name__)


def start_background_process(gateway: Any, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Spawn a supervised background process confined by the active sandbox."""
    from harness_core.gateway import redact_secrets

    command = str(args.get("command", "")).strip()
    if not command:
        return {"ok": False, "error": "Command parameter is required"}

    cwd_arg = str(args.get("cwd", "")).strip()
    target_cwd = gateway._resolve_confined_path(workspace_dir, cwd_arg) if cwd_arg else workspace_dir
    pty_enabled = bool(args.get("pty", True))

    command_argv, env, confined = prepare_background_command(
        command, target_cwd, getattr(gateway, "sandbox", None)
    )
    try:
        session = gateway.process_registry.spawn(
            command=command,
            argv=command_argv,
            cwd=str(target_cwd),
            env=env,
            use_pty=pty_enabled,
        )
        data = session.to_dict()
        initial_output = redact_secrets(
            gateway.process_registry.get_tail_output(session.id, n=2000, strip_ansi_codes=False)
        )
        return redact_secrets(
            {"ok": True, "process_id": session.id, "confined": confined, "initial_output": initial_output, **data}
        )
    except Exception as exc:
        return {"ok": False, "error": f"Failed spawning process: {exc}"}
