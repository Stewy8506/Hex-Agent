# Plugin API Reference (v2)

Executable plugins extend a HEX extension bundle with Python code. This page is
the contract; see [Extensions](../guides/EXTENSIONS.md) for installation and trust.

## Manifest

`hex-extension.json` gains one section:

```json
"plugin": {
  "apiVersion": 2,
  "entry": "plugin.py",
  "kinds": ["hook", "tool"],
  "isolation": "subprocess"
}
```

- `apiVersion` must be `2`.
- `entry` is a relative `.py` path inside the bundle (no traversal, no symlink escape).
- `kinds` is a unique, non-empty subset of the kinds below.
- `isolation` is optional: `in_process` (default) or `subprocess`.
- Every declared kind requires its permission in the top-level `permissions` array.

## Kinds and permissions

| Kind | Permission | Context method |
| :--- | :--- | :--- |
| `hook` | `hooks:subscribe` | `subscribe_hook(hook, callback, priority=100)` |
| `tool` | `tools:register` | `register_tool(name, description, handler, schema=None)` |
| `command` | `commands:register` | `register_command(name, handler, help_text="")` |
| `provider` | `providers:register` | `register_provider(profile, name=None)` |
| `platform` | `platforms:register` | `register_platform(name, factory)` |
| `memory` | `memory:register` | `register_memory_provider(name, factory)` |
| `theme` | `theme` | `register_theme(theme)` |
| `browser` | `browser:register` | `register_browser(name, factory)` |
| `context-engine` | `context:register` | `register_context_engine(name, engine)` |
| `image-generation` | `image:register` | `register_image_generator(name, generator)` |
| `video-generation` | `video:register` | `register_video_generator(name, generator)` |
| `delegation` | `delegation:register` | `register_delegator(name, factory)` |
| `cron` | `cron:register` | `register_cron_provider(name, factory)` |

A registration without the matching permission raises `PluginPermissionError`.

## Entry module

```python
from harness_core.extensions.plugin_api import PluginContext

def register(ctx: PluginContext) -> None:
    ctx.subscribe_hook("pre_tool_call", lambda payload: audit(payload), priority=10)
    ctx.register_tool("echo", "Echo text", lambda text: text)
```

The module must define `register(ctx)`. Registrations are namespaced
`plugin:<extension-id>:<name>`; a plugin can never shadow a core tool or command.

## Hooks

`session_start`, `session_end`, `pre_tool_call`, `post_tool_call`, `pre_prompt`,
`post_response`. Callbacks receive a dict payload; they run in priority order and
a raising callback is logged without stopping the rest.

## Host-process isolation

With `"isolation": "subprocess"` the plugin runs in a child process
(`python -m harness_core.extensions.plugin_runner <root>`):

- `hook`, `tool` and `command` callables are proxied over a JSON-lines
  invoke/result RPC with bounded timeouts.
- `theme` registrations are declarative and cross the boundary as data.
- Other kinds raise a clear error and require in-process execution.
- Unloading the plugin shuts the child down (killed if it does not exit).
- Isolation is a process boundary, not a security sandbox.

## Host surface

`PluginHost` exposes enabled contributions: `tools()`, `commands()`,
`providers()`, `platforms()`, `memory_providers()`, `themes()`, `browsers()`,
`context_engines()`, `image_generators()`, `video_generators()`, `delegators()`,
`cron_providers()`, plus `dispatch_hook()`, `invoke_tool()`, `invoke_command()`,
`enable()`, `disable()`, `unload()` and `list_plugins()`.

## Catalog format

`plugin-catalog.json`:

```json
{"version": 1, "plugins": [
  {"name": "plugin-demo", "description": "...",
   "source": {"type": "git", "url": "https://github.com/owner/repo", "ref": "main",
              "path": "optional/subdirectory"},
   "sha": "<40-hex commit>", "tags": ["example"], "homepage": "https://..."}
]}
```

Names are unique, sources are HTTPS-only, `sha` is a pinned commit, and `path`
is a relative subdirectory. `harness_core.extensions.catalog.load_catalog()`
validates a file; the repository's own `plugin-catalog.json` is checked in CI.

## Boundary rules

`scripts/boundary_lint.py` enforces both directions:

- Core must not import plugin namespaces (`hex_plugin*`, `harness_core.extensions.plugins*`).
- Plugins may import only the public API: `harness_core.extensions.plugin_api`,
  `harness_core.extensions.manifest`, `harness_core.extensions.catalog`,
  `harness_core.providers.profile`, `harness_core.providers.registry`.

## Trust

Plugin code runs with the user's authority (in-process) or as a child process of
it. Permissions are a contract, not a sandbox: install only plugins you trust.
