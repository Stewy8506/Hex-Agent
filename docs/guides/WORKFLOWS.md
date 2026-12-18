# Durable Workflows

Workflows are multi-stage automation that survives restarts: each stage either
runs through an executor (an agent task by default) or waits for a human
approval, and every transition is persisted before work happens.

## Define

```yaml
# saved as JSON for the CLI, e.g. workflows/nightly.json
workflow_id: nightly-audit
name: Nightly audit
schedule: "0 3 * * *"       # optional cron trigger
stages:
  - stage_id: collect
    goal: Collect the nightly metrics
  - stage_id: review
    requires_approval: true
    depends_on: [collect]
  - stage_id: publish
    goal: Publish the report
    depends_on: [review]
```

Validation: unique stage ids, known dependencies, no cycles, at most 50 stages,
and a valid cron expression when `schedule` is set.

## Run

```bash
python scripts/workflow.py define workflows/nightly.json
python scripts/workflow.py start nightly-audit
python scripts/workflow.py run <run-id>          # advances until blocked/finished
python scripts/workflow.py approve <run-id> review --reason "looks good"
python scripts/workflow.py run <run-id>          # continues after approval
python scripts/workflow.py history nightly-audit
```

Statuses: run `pending|running|waiting_approval|succeeded|failed|canceled`;
stage `pending|running|waiting_approval|succeeded|failed|skipped`. A rejected
approval fails the run; stages depending on a failed stage are skipped.

## Durability

State lives in `<data dir>/workflows.db`. After a crash, a new engine instance
calls `resume_all()`: stages left `running` are re-queued (attempts increment)
and the run continues - at-least-once execution, never a lost run.

## Triggers

- **Manual**: `start`.
- **Schedule**: `python scripts/workflow.py tick` starts workflows whose cron is
  due (uses the same cron parser as `hex schedule`).
- **Webhook**: `WorkflowEngine.handle_webhook(workflow_id, raw_body, signature)`
  verifies an HMAC-SHA256 signature (`sha256=<hex>`) with the configured secret
  and starts a run with the JSON payload as context.

## Library

`harness_core.runtime.workflows`: `WorkflowDefinition`, `WorkflowRunStore`,
`WorkflowEngine` (`define`, `start`, `step`, `run_until_blocked`, `approve`,
`resume_all`, `handle_webhook`, `scheduled_due`, `trigger_scheduled`,
`history`). The executor is injectable: `WorkflowEngine(store, executor)` where
`executor(stage, context) -> dict`.
