#!/usr/bin/env python3
"""Workflow CLI: define, start, run, approve, history and scheduled ticks.

The `hex workflow` subcommand lands with the CLI decomposition (the argparse
builder is at its ratchet cap); this script exposes the same operations:

    python scripts/workflow.py define path/to/workflow.json
    python scripts/workflow.py start demo
    python scripts/workflow.py run <run-id>
    python scripts/workflow.py approve <run-id> review --reason "looks good"
    python scripts/workflow.py approve <run-id> review --reject
    python scripts/workflow.py history [demo]
    python scripts/workflow.py tick
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from harness_core.runtime.workflows import WorkflowDefinition, WorkflowEngine, WorkflowRunStore


def _engine(args: argparse.Namespace) -> WorkflowEngine:
    data_dir = Path(args.data_dir) if args.data_dir else Path.home() / ".hex" / "data"
    store = WorkflowRunStore(data_dir / "workflows.db")
    return WorkflowEngine(store, webhook_secret=args.webhook_secret or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage and run durable HEX workflows.")
    parser.add_argument("--data-dir", help="Data directory (default: ~/.hex/data)")
    parser.add_argument("--webhook-secret", help="Secret used to verify webhook signatures")
    sub = parser.add_subparsers(dest="command", required=True)
    define = sub.add_parser("define", help="Register a workflow definition from JSON")
    define.add_argument("path")
    start = sub.add_parser("start", help="Start a run")
    start.add_argument("workflow_id")
    run = sub.add_parser("run", help="Advance a run until it blocks or finishes")
    run.add_argument("run_id")
    approve = sub.add_parser("approve", help="Decide a waiting approval")
    approve.add_argument("run_id")
    approve.add_argument("stage_id")
    approve.add_argument("--reason", default="")
    approve.add_argument("--reject", action="store_true")
    history = sub.add_parser("history", help="List runs")
    history.add_argument("workflow_id", nargs="?")
    sub.add_parser("tick", help="Start scheduled workflows that are due")

    args = parser.parse_args(argv)
    engine = _engine(args)
    try:
        if args.command == "define":
            definition = WorkflowDefinition.from_dict(
                json.loads(Path(args.path).read_text(encoding="utf-8"))
            )
            engine.define(definition)
            result = {"defined": definition.workflow_id}
        elif args.command == "start":
            result = engine.start(args.workflow_id)
        elif args.command == "run":
            result = engine.run_until_blocked(args.run_id)
        elif args.command == "approve":
            result = engine.approve(
                args.run_id,
                args.stage_id,
                decision="reject" if args.reject else "approve",
                reason=args.reason,
            )
        elif args.command == "history":
            result = engine.history(args.workflow_id)
        else:
            result = engine.trigger_scheduled()
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.store.close()
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
