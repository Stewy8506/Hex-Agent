# F3 — Provider Ecosystem: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: Hermes provider plugins (44 unique provider ids extracted from
`plugins/model-providers/`) and its profile hook ecosystem.

## Why

HEX has a profile registry (P2) but the request path still reads the raw spec, the
built-in providers use no hooks, and the catalog is 26 ids against Hermes' 44. The
parity target is: every Hermes provider has a HEX counterpart, and the hooks are
actually exercised by real providers.

## Current state (verified)

- `providers/registry.py`: 26 `ProviderSpec` rows, wrapped in `ProviderProfile`
  through `GLOBAL_PROFILES`; `get_provider_spec` consults the registry.
- `providers/profile.py`: `ProviderProfile` with hooks (api key, base URL, headers,
  reasoning clamp, catalog) and discovery from `$HEX_HOME/providers` + entry points.
- `providers/cloud_provider.py:430` resolves the spec but builds credentials, URLs
  and headers itself - the profile hooks are not on the request path.
- Hermes roster (extracted with AST from the snapshot):
  actual, ai-gateway, alibaba, alibaba-cn, alibaba-coding-plan, alibaba-coding-plan-cn,
  alibaba-token-plan, alibaba-token-plan-cn, anthropic, arcee, azure-foundry, bedrock,
  commandcode, commandcode-anthropic, custom, deepinfra, deepseek, fireworks, gemini,
  gmi, huggingface, kilocode, kimi-coding, lmstudio, meta-ai, minimax, minimax-cn,
  minimax-oauth, nebius-token-factory, nous, novita, nvidia, ollama-cloud,
  openai-codex, opencode-go, opencode-zen, openrouter, qwen-oauth, router, solstice,
  stepfun, tencent-tokenhub, upstage, vertex, xai, xiaomi, zai (44 unique).

## Slices

### F3a - Request path uses the profile hooks

- `CloudModelProvider` resolves the `ProviderProfile` for its provider id and uses
  `profile.api_key()`, `profile.base_url()`, `profile.headers()` and
  `profile.models()` instead of the raw spec fields.
- Real hooks on built-ins:
  - OpenRouter: attribution headers (`HTTP-Referer`, `X-Title`).
  - Local providers (ollama, lmstudio, local, custom): dynamic catalog from
    `probe_local_endpoints()` so the model picker sees what is actually running.
  - Anthropic / Gemini: reasoning clamp through the existing
    `reasoning_effort` helpers (only where the helper knows the mapping).
- Tests: a fake provider spec with hooks proves the request builder uses them
  (key, URL, headers, catalog); built-in hooks are unit-tested.

### F3b - Provider auth flows

- `providers/auth.py`: `DeviceCodeAuthFlow` (request device code -> poll token
  endpoint with `authorization_pending`/`slow_down` handling -> store token),
  generic over an injectable HTTP callable; tokens are stored in the OS keychain
  (`storage/vault_keychain`) under `provider:<id>`.
- `ProviderProfile.auth_type` (`api_key`, `oauth_device_code`, `oauth_external`)
  documents how a provider authenticates.
- Tests: a fake OAuth server (loopback) drives a full device-code login,
  including pending/slow-down and expiry; the keychain is faked.

### F3c - Catalog expansion

- Add every missing Hermes provider id to `PROVIDER_SPECS` with its real base URL
  and env vars (extracted from the snapshot), categorized, `openai_chat` transport
  except where the URL implies another protocol.
- Providers whose base URL is env-only (`actual`, `commandcode`, `meta-ai`,
  `router`, `solstice`) are added with `base_url_env_var` set and an empty default.
- A parity test pins the expected provider id set (union of both rosters) so the
  catalog cannot silently shrink.

### F3d - `hex provider` CLI

- `hex provider list|doctor|login` - the parser is extracted to
  `hex_cli/provider_cli.py` and called from `build_parser` with a net-zero line
  budget (the ratchet allows a refactor, not growth).

## Acceptance

- `python -m pytest tests/providers tests/models -q` green.
- Every Hermes provider id resolves in HEX (`get_provider_spec`), verified by the
  parity test.
- A device-code login completes against a fake OAuth server and stores the token
  in the (faked) keychain.
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- Provider URLs/env names must be real: they come from the snapshot, not invention.
- Adding many providers must not slow import: `PROVIDER_SPECS` is data only.
- The request-path refactor touches every provider call: the existing provider
  suite is the safety net.

## Out of scope

- Porting every Hermes profile's per-model wire quirks (documented follow-ups).
