# HEX Extensions

HEX extensions package skills, MCP servers, secret declarations, and declarative theme metadata in a versioned local bundle. The runtime owns installation, trust decisions, credential storage, MCP registration, and lifecycle state; the GPUI desktop is a typed ACP client.

## Current Delivery

- Local folder installation through `hex extensions install <path>` or the desktop **Add Extension** action.
- Installed inventory, details, health, permissions, skills, connectors, and secret metadata.
- Explicit candidate approval, enable/disable, and two-step uninstall.
- Write-only credential entry and deletion through the OS keychain.
- Revision-checked mutations and secret-free `extensions/changed` notifications.
- Search, category filters, and Extensions/Skills/Connectors views in the native desktop manager.

Marketplace discovery covers the Official MCP Registry and configured Git sources. Fully configured remote HTTPS MCP entries can be installed; package-only npm, PyPI, Cargo, OCI, NuGet, and MCPB entries remain visible but are not executable. Remote installs and updates always produce disabled candidates requiring separate approval. Project lockfiles pin exact registry versions or Git commits.

Declarative native themes and owner-bound structured tool cards are active. The runtime exposes their metadata only for enabled extensions whose installed manifest still matches its recorded SHA-256; the desktop applies a theme only after an explicit **Apply Theme** action.

## Bundle Format

An extension is a directory containing `hex-extension.json`:

```json
{
  "id": "example.tools",
  "name": "Example Tools",
  "version": "1.0.0",
  "description": "Example skill and MCP connector bundle.",
  "author": "Example Author",
  "homepage": "https://example.com",
  "license": "Apache-2.0",
  "category": "Developer Tools",
  "permissions": ["mcp:stdio", "secrets", "theme", "structured-cards"],
  "secrets": [
    {
      "key": "api_key",
      "label": "API key",
      "required": true,
      "description": "Credential for the Example MCP server."
    }
  ],
  "skills": ["SKILL.md", "skills/*/SKILL.md"],
  "mcpServers": {
    "example": {
      "command": ["npx", "-y", "example-mcp"],
      "cwd": ".",
      "env": {
        "EXAMPLE_API_KEY": "${secret:api_key}"
      }
    }
  },
  "themes": [
    {
      "id": "example-dark",
      "name": "Example Dark",
      "description": "Graphite surfaces with a sage accent.",
      "colors": {"accent": "#8FBF93", "background": "#101010"}
    }
  ],
  "structuredCards": [
    {
      "toolName": "ext:example.tools:example__lookup",
      "title": "Example lookup",
      "fields": [
        {"label": "Query", "path": "query", "type": "text"},
        {"label": "Matches", "path": "result.count", "type": "number"}
      ]
    }
  ]
}
```

Validation enforces:

- lowercase extension IDs and semantic versions;
- unique lowercase secret keys;
- relative skill globs ending in `SKILL.md`;
- argv-array stdio commands or HTTP(S) MCP URLs;
- extension-relative MCP working directories;
- declared, whole-value `${secret:key}` references in `env` and `headers`;
- explicit permissions for stdio, HTTP, secrets, themes, and structured cards;
- at most eight themes with unique IDs and opaque `#RRGGBB` values for the allowlisted `accent`, `background`, `surface`, `border`, `text`, and `textMuted` tokens;
- at most 32 structured cards, each bound to an exact `ext:<owning-extension-id>:<declared-server>__<tool>` ID, with a bounded title and 1–8 unique dotted object paths typed as `text`, `number`, or `boolean`;
- at least one skill, MCP server, theme, or structured card.

Supported permissions are `mcp:stdio`, `mcp:http`, `secrets`, `theme`, and `structured-cards`.

## Installation and Trust

Installed files live under `$HEX_HOME/extensions/<extension-id>/`. The lifecycle ledger stores public metadata and integrity state in the `extensions` table.

Local installs are staged and validated before an atomic swap. Source staging rejects symlinks, special files, private-key material, `.env` files, and common credential files. Skill bundles pass through SkillSpector; quarantined skills cannot activate.

New local installations are `candidate` and disabled. Enabling requires an explicit approval and checks:

1. the installed manifest still matches its recorded SHA-256;
2. every bundled skill is eligible for activation;
3. required keychain secrets exist;
4. requested MCP servers can be registered through the existing gateway.

Activation failure rolls back MCP registrations and skill status changes. Disable unregisters extension MCP servers and disables extension skills. Uninstall quarantines installed files, removes keychain secrets, and deletes the ledger row.

MCP server IDs use `ext:<extension-id>:<server-name>` and tool IDs use `<server-id>__<tool-name>`. Extension tools retain the normal gateway policy, approval, aliasing, and journaling path.

## Credential Boundary

Extension secret values are stored only in the OS keychain:

- service: `HEX Extensions`;
- account: `<extension-id>/<secret-key>`.

ACP credential requests are write-only. Responses and desktop state contain only key names, labels, required flags, descriptions, and whether a value is present. Values are resolved only into ephemeral child-process configuration and are never returned by list/detail/health methods.

The desktop masks credential input, blocks clipboard selection and undo/redo snapshots, excludes credential drafts from IME snapshots, clears drafts before asynchronous requests, and stores drafts and modal text snapshots in zeroizing memory. `extensions/changed` carries only the catalog revision.

Do not place secret values in manifests, skill files, logs, support bundles, project files, databases, or `preferences.json`.

## CLI

```bash
hex extensions list
hex extensions show <extension-id>
hex extensions install <path>
hex extensions enable <extension-id>
hex extensions disable <extension-id>
hex extensions uninstall <extension-id>
hex extensions doctor
hex extensions search [query]
hex extensions install-registry <namespace/server> --version <exact-version>
hex extensions install-git <https-url> [--ref REF] [--path PATH]
hex extensions check-updates
hex extensions update <extension-id>
hex extensions sources list
hex extensions sources add <id> <name> <https-url> [--ref REF]
hex extensions sources remove <id>
hex extensions lock
hex extensions lock-read
hex extensions sync
```

`enable` performs the explicit candidate approval. Installation does not enable the bundle. `doctor` reports lifecycle health for each installed extension. Commands open and close the ledger and gateway deterministically and return a nonzero exit code on lifecycle or manifest errors.

## Desktop

Open **Settings → Tools → Manage extensions**, or choose **Open Extensions** from the command palette.

The manager provides:

- installed count, search, category filters, and responsive cards;
- Extensions, Skills, Connectors, and Discover views;
- marketplace search/pagination, source/version/permission badges, remote install, update checks, update-with-reapproval, and project locking;
- detail panels for permissions, health, skills, MCP servers, and credential metadata;
- approve/enable, disable, refresh, and confirmed uninstall actions;
- local folder selection for review-first installation;
- masked credential entry and deletion with no read-back value;
- explicit native theme application/reset from an enabled extension's details; selection applies for the current app session and is not persisted;
- bounded structured fields on matching extension tool cards, alongside the unchanged raw parameters/output and diff views.

Declarative UI never executes HTML, CSS, JavaScript, remote content, or arbitrary native code. Structured field paths whose names indicate tokens, secrets, passwords, credentials, or authorization are not rendered. Disable, update, uninstall, integrity failure, and catalog refresh remove stale presentation metadata; disabling an extension also unregisters its MCP tools.

The manager queues behind unresolved tool approvals. Closing it invalidates outstanding list/detail/mutation requests. Catalog and request generations prevent stale responses or folder-picker results from updating a newer manager instance. Mutations carry the current catalog revision; conflicts require refresh and retry.

## Marketplaces and Project Locks

Discovery uses unauthenticated, bounded HTTPS GET requests against the Official MCP Registry `/v0.1` API. Responses are JSON-only, limited to 2 MiB, time out after 12 seconds, reject redirects, and pin the connection to a validated public unicast IP while preserving TLS hostname verification. Registry metadata is provenance, not a security scan or namespace ownership proof.

Configure additional Git marketplaces in `.hex/extensions/sources.json`. Git operations use argv without a shell, disable interactive credentials and hooks, forbid file-protocol submodules, and time out after 90 seconds. Repositories can contain multiple `hex-extension.json` bundles or one `SKILL.md` pack. Persisted Git marketplace and registry base URLs reject userinfo, fragments, and query parameters so credentials cannot enter source catalogs or lockfiles. Secret header inputs become keychain declarations; secrets in transport URLs are rejected.

`hex extensions lock` writes `.hex/extensions.lock.json` atomically with mode `0600`. It records exact versions/commits, manifest digests, source descriptors, and enabled state, never credential values. `hex extensions sync` installs missing or mismatched locked entries disabled for review; it never automatically enables them. Lockfile fields are strictly allowlisted and symlink targets are rejected.

## ACP Surface

| Method | Purpose |
| :--- | :--- |
| `extensions/list` | Public installed summaries, verified enabled-only presentation metadata, and catalog revision |
| `extensions/get` | Public detail, health, skills, connectors, and secret metadata |
| `extensions/install` | Install a local path or remote source; remote installs cannot enable |
| `extensions/search` | Search registry/Git marketplaces with bounded pagination |
| `extensions/update` | Replace a remote extension with a disabled candidate |
| `extensions/updates/check` | List available remote updates |
| `extensions/sources/list` | List marketplace sources |
| `extensions/sources/add` | Add a public HTTPS Git source |
| `extensions/sources/remove` | Remove a configured Git source |
| `extensions/lock` | Write the project extension lockfile |
| `extensions/lock/read` | Read and validate the project lockfile |
| `extensions/lock/sync` | Reconcile installed extensions to the lockfile, disabled |
| `extensions/setEnabled` | Enable, approve, or disable with an expected revision |
| `extensions/uninstall` | Remove an extension with an expected revision |
| `extensions/health` | Inspect extension lifecycle health |
| `extensions/credentials/set` | Write a secret value to the OS keychain |
| `extensions/credentials/delete` | Delete a secret value from the OS keychain |
| `skills/list` | List runtime-visible skills and activation gates |
| `extensions/changed` | Notification containing only `{"revision": "..."}` |

Stale configuration revisions use ACP error `-32001`; stale extension revisions use `-32002`.

## Verification

Automated coverage includes manifest and path validation, staging rejection, keychain isolation, lifecycle rollback, revision conflicts, secret-free ACP responses, notification privacy, typed Rust payloads, strict theme/card schemas, tool ownership, enabled-only integrity checks, stale presentation removal, bounded/secret-free structured fields, native token application, modal filtering/navigation, approval queueing, request-generation guards, and credential clipboard/undo/IME isolation.

Native Metal layout, font rasterization, animation smoothness, folder-picker behavior, and real keychain prompts still require manual QA in the running app.

## Executable Plugins (API v2)

Extensions can also ship executable Python plugins. Add a `plugin` section to
`hex-extension.json`:

```json
"plugin": {
  "apiVersion": 2,
  "entry": "plugin.py",
  "kinds": ["hook", "tool"]
}
```

`kinds` are `hook`, `tool`, `command`, `provider`, `platform`, `memory` and
`theme`. Each kind requires its permission in the manifest's `permissions`
array (`hooks:subscribe`, `tools:register`, `commands:register`,
`providers:register`, `platforms:register`, `memory:register`, `theme`); a
manifest declaring a kind without its permission is rejected.

The entry module defines `register(ctx)`:

```python
def register(ctx):
    ctx.subscribe_hook("pre_tool_call", lambda payload: audit(payload), priority=10)
    ctx.register_tool("echo", "Echo text", lambda text: text)
    ctx.register_command("hello", lambda args: "hello " + " ".join(args))
```

- Supported hooks: `session_start`, `session_end`, `pre_tool_call`,
  `post_tool_call`, `pre_prompt`, `post_response`. Hooks run in priority order
  and a failing hook is logged without stopping the rest.
- Tools and commands are namespaced `plugin:<extension-id>:<name>`; they can
  never shadow core tools.
- `harness_core.extensions.plugin_api.PluginHost` loads an extension
  (`host.load(path)`), dispatches hooks (`host.dispatch_hook(...)`) and exposes
  only enabled contributions (`host.disable(plugin_id)`).
- The manifest validates entry paths (relative `.py` inside the bundle, no
  traversal or symlink escape) with the same strictness as every other field.
- Plugins are trusted user code, like any installed extension's MCP server
  command: the permission list is a contract, not a sandbox. Install only
  plugins you trust.

A complete example lives in
[`docs/development/hermes-parity/examples/plugin-demo/`](../development/hermes-parity/examples/plugin-demo/).

The plugin boundary is enforced in CI by `scripts/boundary_lint.py`: core must
never import plugin namespaces, and plugins may only import the public API
(`harness_core.extensions.plugin_api`, `harness_core.extensions.manifest`,
`harness_core.extensions.catalog`, `harness_core.providers.profile`,
`harness_core.providers.registry`).

## MCP Server Trust, Health and Secret Hygiene

MCP servers are executable processes, so HEX treats them as a trust boundary
(`harness_core.mcp_security`):

- **Fingerprints**: a server is identified by a SHA-256 over its executable
  identity - command, args, URL and the *names* of env vars/headers. Rotating a
  secret does not invalidate an approval; changing what runs does.
- **Trust records**: `MCPTrustStore` (`$HEX_HOME/mcp_trust.json`) stores
  approvals, optional per-server tool allowlists and an env-var reference for
  OAuth tokens (never the token itself). `require_trusted()` fails closed for an
  unknown or changed server. Enforcement in the startup path is opt-in until
  the `hex mcp` approval command lands with the P7 CLI work.
- **Tool allowlists**: `MCPClientAdapter(allowed_tools=...)` filters discovery;
  skipped tools are reported in `skipped_tools`.
- **Sampling and elicitation**: server-initiated requests are routed to
  handlers registered with `set_sampling_handler` / `set_elicitation_handler`.
  The initialize handshake advertises those capabilities only when a handler
  exists; unsupported requests receive JSON-RPC `-32601`.
- **Circuit breaker**: `CircuitBreaker` (`harness_core.mcp_health`) opens after
  repeated failures, rejects calls while open, allows one half-open probe after
  the cooldown and closes on success. Pass one as
  `MCPClientAdapter(circuit_breaker=...)`.
- **Secret masking**: `mask_secrets()` redacts credential-bearing values while
  preserving `${secret:name}` references. `get_manifest_data()` returns a
  masked server config, so display, telemetry and support bundles never see
  raw values.

## Plugin API Reference

The full contract for executable plugins (manifest v2, kinds and permissions,
hook bus, host-process isolation, catalog format and boundary rules) lives in
[PLUGIN_API.md](../reference/PLUGIN_API.md).
