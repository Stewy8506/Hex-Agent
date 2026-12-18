"""``hex extensions`` lifecycle commands."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.storage.db import LedgerStore

from harness_core.extensions.lifecycle import ExtensionError, ExtensionManager
from harness_core.extensions.manifest import ExtensionManifestError
from harness_core.extensions.marketplace import OFFICIAL_REGISTRY_URL, MarketplaceError
from harness_core.extensions.secrets import ExtensionSecretError
from harness_core.gateway import ToolGateway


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
    manager = ExtensionManager(ledger, gateway, SkillSpectorScanner(ledger), workspace_root=Path.cwd())
    command = getattr(args, "extensions_cmd", None) or "list"
    sources_command = getattr(args, "extensions_sources_cmd", None)
    try:
        if command == "list":
            result: Any = manager.list()
        elif command == "show":
            result = manager.get(args.extension_id)
        elif command == "install":
            result = manager.install_local(args.path, enable=args.enable)
        elif command == "install-git":
            result = manager.install_source({
                "kind": "git", "url": args.url, "ref": args.ref, "path": args.path,
            })
        elif command == "install-registry":
            result = manager.install_source({
                "kind": "mcp-registry", "registryUrl": OFFICIAL_REGISTRY_URL,
                "serverName": args.server_name, "version": args.version,
            })
        elif command == "search":
            result = manager.search(args.query, cursor=args.cursor, limit=args.limit)
        elif command == "update":
            result = manager.update(args.extension_id)
        elif command == "check-updates":
            result = manager.check_updates()
        elif command == "sources":
            if sources_command == "list":
                result = manager.source_list()
            elif sources_command == "add":
                result = manager.source_add(args.id, args.name, args.url, args.ref)
            else:
                result = manager.source_remove(args.id)
        elif command == "lock":
            result = manager.write_lock()
        elif command == "lock-read":
            result = manager.read_lock()
        elif command == "sync":
            result = manager.sync_lock()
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
    except (ExtensionError, ExtensionManifestError, ExtensionSecretError, MarketplaceError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        manager.close()
        ledger.close()
