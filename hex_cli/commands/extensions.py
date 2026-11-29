"""``hex extensions`` lifecycle commands."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.extensions.lifecycle import ExtensionError, ExtensionManager
from harness_core.extensions.manifest import ExtensionManifestError
from harness_core.extensions.secrets import ExtensionSecretError
from harness_core.gateway import ToolGateway
from storage.db import LedgerStore


def _print(value: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, default=str))
    elif isinstance(value, list):
        for item in value:
            print(
                f"{item.get('id')}  {item.get('version')}  "
                f"{item.get('status')}  {item.get('name')}"
            )
    else:
        print(json.dumps(value, indent=2, default=str))


def run_extensions_command(args: argparse.Namespace) -> int:
    ledger = LedgerStore(Path(args.data_dir) / "ledger.db")
    gateway = ToolGateway(ledger)
    manager = ExtensionManager(ledger, gateway, SkillSpectorScanner(ledger))
    command = getattr(args, "extensions_cmd", None) or "list"
    try:
        if command == "list":
            result: Any = manager.list()
        elif command == "show":
            result = manager.get(args.extension_id)
        elif command == "install":
            result = manager.install_local(args.path, enable=args.enable)
        elif command == "enable":
            result = manager.set_enabled(args.extension_id, True, approve=True)
        elif command == "disable":
            result = manager.set_enabled(args.extension_id, False)
        elif command == "uninstall":
            result = manager.uninstall(args.extension_id)
        elif command == "doctor":
            result = [
                {"id": item["id"], **manager.health(item["id"])}
                for item in manager.list()
            ]
        else:
            raise ValueError("Unknown extensions command.")
        _print(result, bool(getattr(args, "json", False)))
        return 0
    except (ExtensionError, ExtensionManifestError, ExtensionSecretError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        manager.close()
        ledger.close()
