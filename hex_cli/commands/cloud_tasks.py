"""Cloud task submission, status, and credential-safe worker commands."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

from cloud.cloud_tasks import (
    CloudTaskClient,
    CloudTaskError,
    clear_worker_api_key,
    load_worker_api_key,
    store_worker_api_key,
)
from cloud.session import CloudAccountError, CloudAccountManager, resolve_base_url


def _print_task(task: dict[str, Any]) -> None:
    print(
        f"{task.get('task_id')}  {task.get('status')}  {task.get('priority_label', '')}"
        f"  attempt {task.get('attempts', 0)}  tokens {task.get('tokens_used', 0)}"
    )


def _worker_key(args: argparse.Namespace) -> str | None:
    key = os.getenv("HEX_CLOUD_WORKER_API_KEY")
    key_file = getattr(args, "worker_key_file", None)
    if key_file:
        path = Path(key_file)
        if not path.is_file() or path.stat().st_size > 8192:
            raise ValueError("Worker key file is missing or too large.")
        key = path.read_text(encoding="utf-8").strip()
    if getattr(args, "worker_key", False):
        key = getpass.getpass("Worker API key: ")
    return key or load_worker_api_key()


def _public_worker_key_result(result: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in result.items() if key != "api_key"}


def run_cloud_task_command(args: argparse.Namespace) -> int:
    manager = CloudAccountManager(base_url=getattr(args, "base_url", None))
    domain = getattr(args, "cloud_domain", None)
    command = getattr(args, "cloud_operation", None)
    try:
        if domain == "worker" and command == "clear-key":
            clear_worker_api_key()
            result: Any = {"worker_key": "cleared"}
        else:
            client = CloudTaskClient(
                resolve_base_url(getattr(args, "base_url", None)),
                access_token_provider=manager.access_token,
                worker_api_key=_worker_key(args) if domain == "worker" else None,
            )
            if domain == "task":
                if command == "submit":
                    result = client.submit_task(
                        args.encrypted_payload_ref,
                        priority=args.priority,
                        max_wall_seconds=args.max_wall_seconds,
                        max_tokens=args.max_tokens,
                        max_retries=args.max_retries,
                        result_ttl_seconds=args.result_ttl_seconds,
                        max_cpu_seconds=args.max_cpu_seconds,
                        max_memory_mb=args.max_memory_mb,
                        max_disk_mb=args.max_disk_mb,
                        allow_network=args.allow_network,
                    )
                elif command == "list":
                    result = {"tasks": client.list_tasks()}
                elif command == "get":
                    result = client.get_task(args.task_id)
                elif command == "cancel":
                    result = client.cancel_task(args.task_id)
                elif command == "events":
                    for event in client.iter_task_events(max_seconds=args.max_seconds):
                        print(json.dumps(event, separators=(",", ":"), allow_nan=False), flush=True)
                    return 0
                else:
                    raise ValueError("Unknown cloud task operation.")
            elif domain == "worker":
                if command == "create-key":
                    issued = client.create_worker_key(
                        args.name, ttl_seconds=args.ttl_seconds, monthly_quota=args.monthly_quota
                    )
                    store_worker_api_key(str(issued["api_key"]))
                    result = {**_public_worker_key_result(issued), "worker_key": "saved in OS keychain"}
                elif command == "claim":
                    task = client.claim_task(lease_seconds=args.lease_seconds)
                    result = {"task": task} if task is not None else {"task": None}
                elif command == "get":
                    result = client.get_worker_task(args.task_id)
                elif command == "heartbeat":
                    result = client.heartbeat_task(
                        args.task_id, args.status, lease_seconds=args.lease_seconds
                    )
                elif command == "checkpoint":
                    result = client.checkpoint_task(args.task_id, args.encrypted_checkpoint_ref)
                elif command == "complete":
                    result = client.complete_task(
                        args.task_id, args.encrypted_result_ref, tokens_used=args.tokens_used
                    )
                elif command == "fail":
                    result = client.fail_task(args.task_id, args.error_code)
                elif command == "release":
                    result = client.release_task(args.task_id)
                else:
                    raise ValueError("Unknown cloud worker operation.")
            else:
                raise ValueError("Specify cloud task or cloud worker operations.")
    except (CloudAccountError, CloudTaskError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, ValueError) else 1

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, default=str, allow_nan=False))
    elif command == "list":
        for task in result["tasks"]:
            _print_task(task)
    elif command == "claim":
        if result["task"] is None:
            print("No task available.")
        else:
            _print_task(result["task"])
    elif command == "create-key":
        print(f"Worker key {result.get('key_id')} saved in the OS keychain (tasks:claim only).")
    elif command == "clear-key":
        print("Worker API key removed from the OS keychain.")
    else:
        _print_task(result)
    return 0
