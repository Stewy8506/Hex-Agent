"""Signed package registry search, inspection, and scan-gated installation."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from cloud.registry_client import RegistryClient, RegistryError
from cloud.session import CloudAccountError, CloudAccountManager, resolve_base_url


def _components(values: list[str]) -> dict[str, str]:
    components: dict[str, str] = {}
    for value in values:
        name, separator, version = value.partition("=")
        if not separator or not name or not version:
            raise ValueError("Installed components must use NAME=VERSION syntax.")
        if name in components:
            raise ValueError(f"Duplicate installed component: {name}")
        components[name] = version
    return components


def run_registry_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    command = getattr(args, "registry_cmd", None) or "search"
    try:
        client = RegistryClient(
            resolve_base_url(getattr(args, "base_url", None)),
            access_token_provider=manager.access_token,
        )
        if command == "search":
            result: Any = client.search(
                args.query,
                kind=args.kind,
                tag=args.tag,
                min_trust=args.min_trust,
                include_deprecated=args.include_deprecated,
            )
        elif command == "get":
            result = client.get_package(args.package_id)
        elif command == "install":
            result = client.install_package(
                args.package_id,
                args.destination,
                version=args.version,
                installed_components=_components(args.installed_component),
            )
        else:
            raise ValueError("Unknown registry command.")
    except (RegistryError, CloudAccountError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    elif command == "search":
        for package in result:
            print(
                f"{package.get('package_id')}  {package.get('latest_version')}  "
                f"{package.get('trust_badge')}  {package.get('display_name')}"
            )
    elif command == "install":
        print(f"Installed {result['package_id']}@{result['version']} at {result['installed_path']}")
        scan = result.get("local_scan")
        if scan is not None:
            print(f"Local SkillSpector gate: {scan.get('gate_decision')}")
    else:
        print(json.dumps(result, indent=2, default=str))
    return 0
