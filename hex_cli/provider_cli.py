"""``hex provider`` CLI: inspect the provider catalog and profiles."""

from __future__ import annotations

import argparse
import json


def add_provider_parser(sub: argparse._SubParsersAction) -> None:
    """Register the ``provider`` command group."""
    parser = sub.add_parser("provider", help="Inspect model providers, profiles and credentials")
    subs = parser.add_subparsers(dest="provider_cmd", required=True)
    subs.add_parser("list", help="List providers with profile source and catalog size")
    show = subs.add_parser("show", help="Show one provider profile")
    show.add_argument("provider_id")
    subs.add_parser("doctor", help="Check provider profiles and credential presence")


def run_provider_command(args: argparse.Namespace) -> int:
    """Execute a provider subcommand."""
    from harness_core.providers.profile import list_profiles
    from harness_core.providers.registry import get_provider_spec

    command = getattr(args, "provider_cmd", "")
    profiles = list_profiles()

    if command == "list":
        for profile in sorted(profiles, key=lambda item: item.id):
            spec = profile.spec
            print(
                f"{spec.id:24s} {profile.source:10s} {spec.transport:18s}"
                f" models={len(profile.models()):3d}  {spec.name}"
            )
        return 0

    if command == "show":
        provider_id = str(getattr(args, "provider_id", "")).strip().lower()
        profile = next((item for item in profiles if item.id == provider_id), None)
        spec = get_provider_spec(provider_id)
        if profile is None or spec is None:
            print(f"error: unknown provider {provider_id!r}")
            return 1
        print(
            json.dumps(
                {
                    "id": spec.id,
                    "name": spec.name,
                    "category": spec.category,
                    "transport": spec.transport,
                    "baseUrl": profile.base_url(),
                    "source": profile.source,
                    "version": profile.version,
                    "apiKeyConfigured": bool(profile.api_key()),
                    "models": [model_id for model_id, _ in profile.models()],
                },
                indent=2,
            )
        )
        return 0

    if command == "doctor":
        problems = 0
        for profile in profiles:
            if profile.spec.requires_api_key and profile.api_key() is None:
                problems += 1
                print(f"warning: {profile.id}: no API key configured")
        print(f"providers: {len(profiles)}  without credentials: {problems}")
        return 0

    print(f"error: unknown provider command {command!r}")
    return 1
