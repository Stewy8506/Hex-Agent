# P2 — Provider Platform: Design

Status: planned
Parent: [HERMES_PARITY_PLAN.md](../HERMES_PARITY_PLAN.md)
Target parity: Hermes `ProviderProfile` ABC + registration + layered override discovery
(`providers/base.py`, `providers/__init__.py`).

## Why

Hermes' provider layer is an extension contract: 40 provider plugins, a profile object with
per-provider hooks, and user overrides discovered from `$HERMES_HOME`. HEX has 26 well-described
providers in one frozen tuple (`providers/registry.py:82`): rich metadata, but no way to register a
new provider, override one, or attach provider-specific behaviour without editing core source.

## Current state (verified)

- `ProviderSpec` (frozen dataclass) carries id, category, transport, base URL, env-var chains,
  curated models and two behaviours (`resolve_api_key`, `resolve_base_url`).
- `PROVIDER_SPECS` is a module-level tuple; `PROVIDER_REGISTRY` is its dict view;
  `get_provider_spec()` resolves aliases against the static dict.
- ~30 call sites consume `get_provider_spec` across CLI, onboarding, ACP, router and providers.
- Transports are `openai_chat`, `anthropic_messages`, `gemini_rest`, `antigravity`, `local`.
- No entry-point or file-based provider discovery exists.

## Design

### ProviderProfile

`providers/profile.py` defines a frozen `ProviderProfile` that wraps a `ProviderSpec` and adds
optional behaviour hooks, each delegating to the spec when unset:

| Field / hook | Purpose |
| :--- | :--- |
| `spec: ProviderSpec` | Metadata and defaults (unchanged contract). |
| `source: str` | `builtin`, `user`, or `entrypoint` (reported by doctor). |
| `version: str` | Plugin version for diagnostics. |
| `resolve_api_key(creds) -> str \| None` | Override credential resolution (OAuth, keychain, ...). |
| `resolve_base_url(creds) -> str` | Override endpoint resolution. |
| `build_headers(extra) -> dict[str, str]` | Provider-specific headers. |
| `clamp_reasoning(effort) -> str \| None` | Per-provider reasoning-effort limits. |
| `catalog() -> tuple[tuple[str, str], ...]` | Dynamic model catalog merged with curated models. |
| `validate() -> list[str]` | Registration-time configuration problems. |

The hook set is sized to HEX's needs (10 seams), not a copy of Hermes' ~40; new hooks are added
when a real consumer exists.

### Registry and precedence

`ProviderProfileRegistry` (thread-safe, lock-guarded):

- `register(profile, *, override=False)`; duplicates are rejected unless `override=True`.
- `get(provider_id)` / `list()` / `unregister(provider_id, source=...)`.
- Precedence: `builtin` < `user` < `entrypoint`; an override must be explicit, and a plugin can
  never silently shadow a built-in.
- `get_provider_spec()` consults the live registry first, so every existing consumer sees
  overrides without code changes. The static `PROVIDER_SPECS`/`PROVIDER_REGISTRY` remain the
  built-in view.

### Discovery

`load_provider_profiles(directory: Path | None = None) -> LoadReport`:

- Directory defaults to `$HEX_HOME/providers` (profile-aware, resolved at call time, never at
  import).
- Each `*.py` file is imported under a unique module name; it may expose `PROFILE` /
  `PROFILES`, or call `register_provider(profile, override=...)` at import.
- A file that raises is logged and skipped; it cannot crash startup.
- Loading is idempotent per path (tracked by resolved path + mtime), and a
  `reset_provider_discovery()` helper exists for tests.
- Called from process entry points (`hex` CLI main and the ACP server), not from library
  imports, so importing `harness_core` stays side-effect free.

### Security

User provider files are executable code by design (same trust model as Hermes plugin loading).
The loader documents that boundary, never loads from the workspace by default (only
`$HEX_HOME/providers`), and reports every loaded file in `hex doctor`.

## Slices

| Slice | Deliverable | Commit |
| :--- | :--- | :--- |
| S1 | `ProviderProfile` + registry + built-in wrapping | `feat(P2): provider profile registry` |
| S2 | User discovery loader + entry-point hook + doctor/CLI reporting | `feat(P2): provider profile discovery` |
| S3 | Docs (`SUPPORTED_MODELS.md`) and parity notes | `docs(P2): provider profile extension guide` |

## Tests

- Built-in registry contains all 26 specs; ids match `PROVIDER_SPECS`.
- `get_provider_spec` returns built-ins by default and alias resolution still works.
- User override replaces a built-in spec only with `override=True`; duplicate registration fails.
- A `.hex/providers/*.py` file registering `PROFILE` is discovered; a file calling
  `register_provider()` is discovered; reloading is idempotent.
- A raising plugin file is skipped and reported, not fatal.
- Hook delegation: a profile with a custom `resolve_api_key`/`build_headers` is honoured.
- Concurrent registrations do not corrupt the registry.

## Acceptance

- `python -m pytest tests/providers -q` green, including the new tests.
- `python scripts/run_tests.py tests -j 4` green.
- `ruff check .` and `scripts/check.py` green.
- `hex doctor` shows provider profile counts and sources.

## Risks

- Discovery must never run at import time (tests redirect `HEX_HOME` per test).
- Overrides change global resolution; explicit `override=True` and doctor reporting keep it visible.
- Hook delegation must not change behaviour for built-ins (they have no hooks set).

## Out of scope

- Entry-point packaging metadata (`importlib.metadata`) is wired as a thin optional path but the
  real ecosystem of published provider packages arrives with P3 (plugins).
- Per-provider wire quirks beyond the existing transports.
