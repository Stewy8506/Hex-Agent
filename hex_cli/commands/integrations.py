"""`hex cloud integrations` — enumerate connectors and manage OAuth lifecycle."""

from __future__ import annotations

import argparse
import json
from typing import Any

from cloud.integrations_client import IntegrationError, IntegrationsClient
from cloud.session import CloudAccountError, CloudAccountManager, resolve_base_url


def _print_result(result: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, default=str))
        return
    if isinstance(result, list):
        for entry in result:
            if isinstance(entry, dict):
                label = (
                    entry.get("provider")
                    or entry.get("integration_id")
                    or entry.get("id")
                    or "?"
                )
                status = entry.get("status") or entry.get("health") or ""
                scopes = entry.get("scopes") or []
                print(f"{label}  {status}  {','.join(scopes)}".rstrip())
            else:
                print(entry)
        return
    if isinstance(result, dict):
        for key, value in result.items():
            print(f"{key}: {value}")
        return
    print(result)


def run_integrations_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    command = getattr(args, "cloud_operation", None) or "list"
    try:
        client = IntegrationsClient(
            resolve_base_url(getattr(args, "base_url", None)),
            access_token_provider=manager.access_token,
        )
        if command == "catalogue":
            result: Any = client.catalogue()
        elif command == "list":
            result = client.list_integrations()
        elif command == "oauth-start":
            result = client.start_oauth(args.provider, scopes=args.scopes or None)
        elif command == "connect":
            result = client.connect(
                args.provider,
                args.access_token,
                scopes=args.scopes or None,
                external_account=getattr(args, "external_account", None),
                refresh_token=getattr(args, "refresh_token", None),
                expires_in=getattr(args, "expires_in", None),
            )
        elif command == "rotate":
            result = client.rotate(
                args.integration_id,
                args.access_token,
                refresh_token=getattr(args, "refresh_token", None),
                expires_in=getattr(args, "expires_in", None),
            )
        elif command == "health":
            result = client.health(args.integration_id)
        elif command == "disconnect":
            result = {"disconnected": client.disconnect(args.integration_id)}
        else:  # pragma: no cover - argparse restricts the choices
            raise ValueError(f"Unknown integrations command: {command}")
    except (IntegrationError, CloudAccountError, ValueError) as exc:
        print(f"error: {exc}")
        return 1
    _print_result(result, getattr(args, "json", False))
    return 0
