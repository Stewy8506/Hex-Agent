# P3 — Plugin Platform: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes plugin kinds, typed plugin context, plugin API contract, boundary
lint and pinned catalog (`plugins/AGENTS.md`, `hermes_cli/data/plugin_api.json`,
`plugin-catalog/`).

## Why

Hermes extends at the edges through plugins of many kinds. HEX's extension system
(`harness_core/extensions/`) is already strong at *data* extensions: strict JSON manifests,
SHA-verified packages, marketplace, lockfile and lifecycle for MCP servers, skills, themes and
structured cards. What it lacks is an **executable plugin layer**: a typed context that lets a
plugin contribute hooks, tools, commands, providers, platforms, memory providers and themes
under declared permissions.

## Current state (verified)

- `hex-extension.json` is validated field-by-field (`manifest.py:144-283`), permissions are a
  closed set (`mcp:stdio`, `mcp:http`, `secrets`, `theme`, `structured-cards`, `manifest.py:15-21`).
- `ExtensionManager` (758 lines) implements install/update/enable/disable/uninstall, lockfile
  sync, health and presentation (`lifecycle.py:49-757`).
- Marketplace and registry integration live in `marketplace.py` (1,276 lines).
- There is no plugin entry point, no hook bus, no tool/command registration and no boundary rule.

## Design

### Manifest v2 (additive)

The existing manifest gains one optional section, keeping every v1 field unchanged:

```json
"plugin": {
  "apiVersion": 2,
  "entry": "plugin.py",
  "kinds": ["hook", "tool"]
}
```

- `apiVersion` must be `2`; `entry` is a relative `.py` path inside the package (no traversal);
  `kinds` is a unique non-empty subset of the plugin kinds.
- Permissions stay in the existing top-level `permissions` array; the allowed set grows with
  `hooks:subscribe`, `tools:register`, `commands:register`, `providers:register`,
  `platforms:register`, `memory:register`.
- Validation rule: every declared kind requires its permission (`tool` → `tools:register`, ...).
  A plugin can never register a contribution it did not declare.

### Plugin API (`harness_core/extensions/plugin_api.py`)

- `PluginKind` (str enum): `hook`, `tool`, `command`, `provider`, `platform`, `memory`, `theme`.
- `PluginContext` (typed, passed to the plugin's `register(ctx)`):
  - `subscribe_hook(name, callback, priority=100)`
  - `register_tool(name, description, handler, schema=None)`
  - `register_command(name, handler, help_text="")`
  - `register_provider(profile)`
  - `register_platform(name, factory)`
  - `register_memory_provider(name, factory)`
  - `register_theme(theme)`
  - every method checks the declared permission and raises `PluginPermissionError` otherwise.
- Supported hooks (closed set): `session_start`, `session_end`, `pre_tool_call`,
  `post_tool_call`, `pre_prompt`, `post_response`.
- `PluginHost`:
  - `load(root)` validates the manifest, imports the entry module, calls `register(ctx)`,
    records contributions per plugin.
  - `enable(id)` / `disable(id)` / `unload(id)`; disabled plugins contribute nothing.
  - `dispatch_hook(name, payload)` runs callbacks by priority; a failing callback is logged and
    never stops the rest.
  - `list_plugins()` returns id, version, kinds, permissions, contributions.
- Namespacing: tools and commands are registered as `plugin:<id>:<name>` so a plugin can never
  shadow a core tool.
- Plugin code is trusted user code (same boundary as Hermes); the manifest permission set is
  the contract, not a sandbox.

### Boundary lint (`scripts/boundary_lint.py`)

Two directions, both AST-based:

1. **Core → plugin**: first-party source must not import plugin namespaces
   (`hex_plugin*`, `hex_provider_plugin*`, `harness_core.extensions.plugins*`).
2. **Plugin → core**: a plugin may only import the public API surface
   (`harness_core.extensions.plugin_api`, `harness_core.extensions.manifest`,
   `harness_core.providers.profile`, `harness_core.providers.registry`) plus stdlib/third-party;
   imports of private core modules are violations.

CLI: `python scripts/boundary_lint.py [--plugin-root PATH]`; exit 1 on violations.

### Catalog (`harness_core/extensions/catalog.py`)

A pinned catalog format for plugin distribution:

```json
{"version": 1, "plugins": [
  {"name": "acme-tools", "description": "...", "source": {"type": "git",
   "url": "https://github.com/acme/hex-plugin", "ref": "v1.2.0"},
   "sha": "0123456789abcdef0123456789abcdef01234567", "tags": ["tools"]}
]}
```

Validation: unique names, https-only sources, 40-hex commit pins, bounded strings, exact
fields. `load_catalog()` returns typed entries; `validate_catalog()` returns errors.

## Slices

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | manifest v2 section + plugin permissions | `feat(P3): plugin manifest v2` |
| S2 | PluginContext, hook bus, PluginHost | `feat(P3): executable plugin API` |
| S3 | catalog validator + boundary lint script | `feat(P3): plugin catalog and boundary lint` |
| S4 | docs and example plugin | `docs(P3): plugin authoring guide` |

## Tests

- Manifest: valid section accepted; bad apiVersion/entry/traversal/kind/permission rejected;
  kind without its permission rejected; v1 manifests still valid.
- Context: each registration enforces its permission (granted and denied cases); namespacing;
  duplicate names rejected.
- Host: loads a plugin from a temp extension, dispatches hooks in priority order, isolates a
  raising hook, disable removes contributions, unload is idempotent.
- Catalog: valid entry passes; bad SHA, duplicate name, non-https source rejected.
- Boundary lint: flags a core import of a plugin namespace and a plugin import of a private core
  module; accepts the public API.

## Acceptance

- `python -m pytest tests/extensions -q` green including the new tests.
- `python scripts/boundary_lint.py` clean on the repository.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.
- Example plugin under `docs/development/hermes-parity/examples/` exercises every kind.

## Risks

- Manifest strictness is load-bearing: the v2 section must be validated with the same
  exact-field discipline as v1 or it weakens an existing security boundary.
- Executable plugins are a trust boundary; docs must state it plainly.
- Boundary lint must not flag legitimate lazy imports in core; the pattern list is deliberately
  narrow (plugin namespaces only).

## Out of scope

- A sandbox for plugin code (plugins are trusted, like Hermes).
- Marketplace hosting; the catalog is a format and validator here.
