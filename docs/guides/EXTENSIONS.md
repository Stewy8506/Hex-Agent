# HEX Extensions

HEX extensions package skills, MCP servers, secret declarations, and declarative theme metadata in a versioned local bundle. The runtime owns installation, trust decisions, credential storage, MCP registration, and lifecycle state; the GPUI desktop is a typed ACP client.

## Current Delivery

- Local folder installation through `hex extensions install <path>` or the desktop **Add Extension** action.
- Installed inventory, details, health, permissions, skills, connectors, and secret metadata.
- Explicit candidate approval, enable/disable, and two-step uninstall.
- Write-only credential entry and deletion through the OS keychain.
- Revision-checked mutations and secret-free `extensions/changed` notifications.
- Search, category filters, and Extensions/Skills/Connectors views in the native desktop manager.

Remote marketplace discovery, registry install/update, and project lockfiles are not part of this delivery. Declarative theme and structured-card permissions are validated by the manifest but their runtime surfaces are not active yet.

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
  "permissions": ["mcp:stdio", "secrets"],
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
  }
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
- at least one skill, MCP server, or theme.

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
```

`enable` performs the explicit candidate approval. Installation does not enable the bundle. `doctor` reports lifecycle health for each installed extension. Commands open and close the ledger and gateway deterministically and return a nonzero exit code on lifecycle or manifest errors.

## Desktop

Open **Settings → Tools → Manage extensions**, or choose **Open Extensions** from the command palette.

The manager provides:

- installed count, search, category filters, and responsive cards;
- Extensions, Skills, and Connectors views;
- detail panels for permissions, health, skills, MCP servers, and credential metadata;
- approve/enable, disable, refresh, and confirmed uninstall actions;
- local folder selection for review-first installation;
- masked credential entry and deletion with no read-back value.

The manager queues behind unresolved tool approvals. Closing it invalidates outstanding list/detail/mutation requests. Catalog and request generations prevent stale responses or folder-picker results from updating a newer manager instance. Mutations carry the current catalog revision; conflicts require refresh and retry.

## ACP Surface

| Method | Purpose |
| :--- | :--- |
| `extensions/list` | Public installed summaries and catalog revision |
| `extensions/get` | Public detail, health, skills, connectors, and secret metadata |
| `extensions/install` | Install a local path, disabled by default |
| `extensions/setEnabled` | Enable, approve, or disable with an expected revision |
| `extensions/uninstall` | Remove an extension with an expected revision |
| `extensions/health` | Inspect extension lifecycle health |
| `extensions/credentials/set` | Write a secret value to the OS keychain |
| `extensions/credentials/delete` | Delete a secret value from the OS keychain |
| `skills/list` | List runtime-visible skills and activation gates |
| `extensions/changed` | Notification containing only `{"revision": "..."}` |

Stale configuration revisions use ACP error `-32001`; stale extension revisions use `-32002`.

## Verification

Automated coverage includes manifest and path validation, staging rejection, keychain isolation, lifecycle rollback, revision conflicts, secret-free ACP responses, notification privacy, typed Rust payloads, modal filtering/navigation, approval queueing, request-generation guards, and credential clipboard/undo/IME isolation.

Native Metal layout, font rasterization, animation smoothness, folder-picker behavior, and real keychain prompts still require manual QA in the running app.
