# F10 — Durable Workflows and Automation: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes durable multi-stage workflows with schedules, webhooks and approvals.

## Why

HEX has cron jobs and Teams approvals but no durable multi-stage workflow engine: a run
that spans stages, pauses for a human, survives a restart and can be triggered by a schedule
or a signed webhook. Hermes' workflow surface provides that.

## Current state (verified)

- `runtime/scheduler.py`: cron parsing, a locked tick, durable job claims, execution ledger.
- `runtime/daemon.py`, `cloud/team_approval.py`: approval machinery for Teams.
- No workflow definition, run store, webhook trigger or resume-after-restart path.

## Design

### Definitions (`harness_core/runtime/workflows.py`)

```yaml
workflow_id: nightly-audit
name: Nightly audit
schedule: "0 3 * * *"         # optional cron trigger
stages:
  - stage_id: collect
    goal: "Collect the nightly metrics"
  - stage_id: review
    requires_approval: true
    depends_on: [collect]
  - stage_id: publish
    goal: "Publish the report"
    depends_on: [review]
```

- `WorkflowStage(stage_id, goal, depends_on=(), requires_approval=False)`.
- `WorkflowDefinition.from_dict` validates unique ids, known dependencies, no cycles, at most
  50 stages, and a valid cron expression when `schedule` is set.

### Durable run store (`WorkflowRunStore`, SQLite)

Tables: `workflow_runs(run_id, workflow_id, status, trigger, context_json, created_at,
updated_at)`, `stage_runs(run_id, stage_id, status, attempt, started_at, finished_at,
output_json, error)` and `stage_approvals(run_id, stage_id, decision, reason, decided_at)`.

Statuses: run `pending|running|waiting_approval|succeeded|failed|canceled`; stage
`pending|running|waiting_approval|succeeded|failed|skipped`.

Every transition is committed, so a new engine instance on the same database resumes.

### Engine (`WorkflowEngine`)

- `define(definition)` registers it in the store.
- `start(workflow_id, trigger="manual", context=None)` creates a run and its stage rows.
- `step(run_id)` executes every *ready* stage (all dependencies succeeded):
  - approval stage → status `waiting_approval`, the run pauses;
  - task stage → `executor(stage, context)` (injectable; defaults to a no-op returning
    `{"ok": true}`; an orchestrator executor submits a real agent task);
  - a stage failure marks the run failed; a run whose stages are all terminal is
    succeeded;
- `run_until_blocked(run_id)` loops `step` until waiting/finished.
- `approve(run_id, stage_id, decision="approve"|"reject", reason="")` records the decision;
  approve → stage succeeded, reject → stage failed.
- `resume_all()` resumes every non-terminal run (called at startup after a crash/restart).
- `history(workflow_id=None, limit=50)` returns runs with their stage statuses.
- `scheduled_due(now)` uses the existing `CronParser` against each definition's schedule and
  the run's last trigger time; `trigger_scheduled()` starts those runs.
- `handle_webhook(workflow_id, raw_body, signature, ...)` verifies an HMAC-SHA256 signature
  with the configured secret (constant-time) and starts a run with the JSON payload as
  context; an unsigned or invalid request is rejected.

Thread safety: one RLock per engine serializes steps; the store uses its own lock.

### CLI

`scripts/workflow.py` (`define`, `start`, `step`, `approve`, `history`, `tick`) until the
`hex workflow` subcommand lands with the capped CLI file.

## Acceptance

- A run executes stages in dependency order, pauses at an approval, resumes after
  `approve`, and finishes succeeded.
- Restart survival: a run left `running` in the database is resumed by a *new* engine
  instance and reaches the same final state.
- A rejected approval fails the run; a failing stage marks the run failed and dependents
  skipped.
- A signed webhook starts a run; a bad signature is refused.
- A cron-scheduled workflow is due at the right minute and not before.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- Durable state must be written before doing external work (write-ahead), or a crash can
  double-execute a stage: `step` marks a stage running and commits before calling the executor.
- Approval identity: the engine records who decided; the web/Teams surfaces map onto it.
- Executor errors must be captured per stage, never lose the run.

## Out of scope

- A web UI for workflows (the API/script is the surface); distributed workers (single host).
