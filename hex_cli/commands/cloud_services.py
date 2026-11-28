"""Opt-in telemetry, support ticket, and notification preference commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from cloud.notifications import NotificationClient, NotificationError
from cloud.support_client import SupportClient, SupportError
from cloud.telemetry import TelemetryClient, TelemetryError
from cloud.session import CloudAccountError, CloudAccountManager, resolve_base_url


def _metric(value: str) -> tuple[str, Any]:
    name, separator, raw = value.partition("=")
    if not separator or not name:
        raise ValueError("Metrics must use NAME=VALUE syntax.")
    lowered = raw.lower()
    if lowered in {"true", "false"}:
        return name, lowered == "true"
    try:
        return name, int(raw)
    except ValueError:
        pass
    try:
        return name, float(raw)
    except ValueError:
        return name, raw


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, default=str))


def run_telemetry_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    command = getattr(args, "telemetry_cmd", None) or "status"
    enabled = bool(getattr(args, "enable", False)) or os.getenv("HEX_TELEMETRY_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    try:
        client = TelemetryClient(
            resolve_base_url(getattr(args, "base_url", None)),
            enabled=enabled,
            access_token_provider=manager.access_token,
        )
        if command == "status":
            result: Any = {"enabled": enabled, "base_url": client.base_url}
        elif command == "record":
            metrics: dict[str, Any] = {}
            for item in args.metric:
                name, value = _metric(item)
                if name in metrics:
                    raise ValueError(f"Duplicate telemetry metric: {name}")
                metrics[name] = value
            event: dict[str, Any] = {"kind": args.kind, "metrics": metrics}
            if args.component:
                event["component"] = args.component
            if args.version:
                event["version"] = args.version
            if args.os:
                event["os"] = args.os
            result = client.record(event)
        elif command == "latency":
            result = client.latency(args.kind)
        else:
            raise ValueError("Unknown telemetry command.")
    except (TelemetryError, CloudAccountError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(result)
    elif command == "status":
        print(f"Telemetry: {'enabled' if enabled else 'disabled (opt-in)'}")
    elif command == "record":
        print("Telemetry accepted." if result.get("accepted") else "Telemetry disabled; nothing was sent.")
    else:
        _print_json(result)
    return 0


def run_support_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    command = getattr(args, "support_cmd", None) or "list"
    try:
        client = SupportClient(
            resolve_base_url(getattr(args, "base_url", None)),
            access_token_provider=manager.access_token,
        )
        if command == "list":
            result: Any = {"tickets": client.list_tickets()}
        elif command == "create":
            description = args.description
            if args.description_file:
                path = Path(args.description_file)
                if not path.is_file() or path.stat().st_size > 8000:
                    raise ValueError("Description file is missing or too large.")
                description = path.read_text(encoding="utf-8")
            if not description:
                raise ValueError("--description or --description-file is required.")
            result = client.create_ticket(
                args.category, args.subject, description,
                diagnostic_bundle_ref=args.bundle_ref,
                incident_id=args.incident,
            )
        else:
            raise ValueError("Unknown support command.")
    except (SupportError, CloudAccountError, ValueError, OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(result)
    elif command == "create":
        print(f"Created support ticket {result.get('ticket_id')} ({result.get('status')}).")
    else:
        for ticket in result["tickets"]:
            print(f"{ticket.get('ticket_id')}  {ticket.get('status')}  {ticket.get('category')}  {ticket.get('subject')}")
    return 0


def run_notification_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    try:
        client = NotificationClient(
            resolve_base_url(getattr(args, "base_url", None)),
            access_token_provider=manager.access_token,
        )
        result = client.set_preference(args.category, args.enabled == "true")
    except (NotificationError, CloudAccountError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(result)
    else:
        print(f"{result.get('category')} notifications: {'enabled' if result.get('enabled') else 'disabled'}")
    return 0
