# F4 — Plugin Ecosystem: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes plugin kinds, host-process isolation option, pinned public catalog and
a plugin API reference.

## Why

P3 delivered the executable plugin API with seven kinds and a boundary lint. Hermes goes
further: plugins can contribute browsers, context engines, media generators, delegation and
cron providers, some plugins run out-of-process, and there is a pinned catalog plus a written
API contract. F4 closes that gap.

## Current state (verified)

- `harness_core/extensions/plugin_api.py`: `PluginKind` (hook/tool/command/provider/platform/
  memory/theme), `PluginContext` with permission-gated registration, hook bus, `PluginHost`.
- `harness_core/extensions/manifest.py`: `PLUGIN_KINDS` kind→permission table, strict v2
  section validation, entry confinement.
- `harness_core/extensions/catalog.py`: strict catalog validator (SHA-pinned, HTTPS sources).
- `scripts/boundary_lint.py`: both-direction import boundary, CI-enforced.
- Example plugin at `docs/development/hermes-parity/examples/plugin-demo/`.

## Slices

### F4a - Extended plugin kinds

New kinds and permissions (manifest table, context methods, host accessors):

| Kind | Permission | Contribution |
| :--- | :--- | :--- |
| `browser` | `browser:register` | browser backend factory (e.g. a CDP endpoint provider) |
| `context-engine` | `context:register` | context assembly engine (messages + budget → messages) |
| `image-generation` | `image:register` | image generator callable |
| `video-generation` | `video:register` | video generator callable |
| `delegation` | `delegation:register` | subagent/delegator factory |
| `cron` | `cron:register` | scheduled-job provider |

Registration is generalized through one `_register(kind, bucket, name, value)` helper so each
method is two lines; `PluginContributions.summary()` reports every bucket.

### F4b - Host-process isolation

A plugin may ask to run out of process:

```json
"plugin": {"apiVersion": 2, "entry": "plugin.py", "kinds": ["tool"], "isolation": "subprocess"}
```

- Host: `IsolatedPluginHost` spawns `python -m harness_core.extensions.plugin_runner <root>`;
  registration messages arrive as JSON lines and callable contributions become proxies that
  send `invoke` and wait for the result with a timeout. `unload` terminates the child.
- Child (`plugin_runner.py`): loads the plugin, exposes a `PluginContext` whose registrations
  serialize metadata and whose callables are served from an invoke loop.
- The in-process host stays the default; isolation is opt-in and reported by `list_plugins`.

### F4c - Pinned catalog

- `plugin-catalog.json` at the repo root with entries for the repo's example plugins, pinned
  by their tree digest (computed with `tree_sha256`), validated by `catalog.py`.
- `hex extensions catalog validate <path>`? The CLI is capped; expose validation in
  `hex extensions` through the existing extension command module if a hook exists, otherwise
  the catalog is validated in tests and by CI (`scripts/boundary_lint`-style test).

### F4d - Plugin API reference

- `docs/reference/PLUGIN_API.md`: context surface, kinds, permissions, hooks, isolation, trust
  boundary, catalog format, and the boundary lint.
- `docs/guides/EXTENSIONS.md` links to it.

## Acceptance

- One example plugin exercising every kind (extended `plugin-demo`).
- Contract tests: permission denial per kind, namespacing, host accessors, isolation RPC
  round trip (register + invoke + unload) with a real child process.
- Catalog validates; a bad pin fails.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py`, boundary lint green.

## Risks

- The isolation protocol is concurrent (registration while invoking): use one reader thread
  with a pending map, bounded timeouts, and kill the child on unload.
- New kinds must stay permission-gated; the manifest table is the single source of truth.
- The catalog must not reference anything unverifiable: entries are pinned to on-disk digests.

## Out of scope

- Sandboxing plugin code (isolation is a process boundary, not a security sandbox).
