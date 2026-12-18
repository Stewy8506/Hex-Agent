# HEX Documentation

**Product overview, architecture references, operator guides, protocol specifications, testing conventions, security policy, and desktop design references for HEX Agent.**

## Start Here

| Document | Purpose |
| :--- | :--- |
| [Repository README](https://github.com/Stewy8506/Harness/blob/main/README.md) | Product capabilities, installation, supported providers, and daily commands |
| [Roadmap](https://github.com/Stewy8506/Harness/blob/main/ROADMAP.md) | Delivered backend/desktop phases and explicitly deferred work |
| [Backend Plan](https://github.com/Stewy8506/Harness/blob/main/BACKEND_PLAN.md) | Implemented backend integration contract and client module map |
| [Teams Architecture](https://github.com/Stewy8506/Harness/blob/main/TEAMS_ARCHITECTURE.md) | Normative shipped Teams runtime, wire schema, security boundaries, and limitations |
| [Animations Plan](https://github.com/Stewy8506/Harness/blob/main/ANIMATIONS_PLAN.md) | Delivered AN1–AN4 motion architecture, verification, and deferred GPUI upgrade |
| [Security Policy](https://github.com/Stewy8506/Harness/blob/main/SECURITY.md) | Supported versions, private vulnerability reporting, and security scope |
| [Testing](https://github.com/Stewy8506/Harness/blob/main/tests/README.md) | Python subsystem test layout and commands |

## Architecture and Operations

| Path | Contents |
| :--- | :--- |
| [architecture/ARCHITECTURE.md](architecture/ARCHITECTURE.md) | Presentation, orchestration, cognition, model/provider, cloud/Teams, and storage/isolation planes |
| [guides/RUNBOOK.md](guides/RUNBOOK.md) | CLI and cockpit operations, projects, sync/Teams, retention, recovery, skills, extensions, and service deployment |
| [guides/EXTENSIONS.md](guides/EXTENSIONS.md) | Extension bundles, trust lifecycle, keychain secrets, registry/Git marketplaces, updates, project lockfiles, declarative themes/cards, CLI/ACP operations, and native manager |
| [guides/SUBAGENTS.md](guides/SUBAGENTS.md) | Hierarchical delegation, R0–R4 role restrictions, CoW scratchpads, and recursion limits |
| [guides/BROWSER_AND_VISION.md](guides/BROWSER_AND_VISION.md) | Accessibility snapshots and multimodal image inspection |
| [guides/SKILL_LIFECYCLE.md](guides/SKILL_LIFECYCLE.md) | Skill usage telemetry, curator lifecycle, backups/rollback, and the skills hub |
| [guides/GATEWAYS.md](guides/GATEWAYS.md) | Gateway adapter contract, pairing, delivery ledger, and platform configuration |
| [guides/WORKFLOWS.md](guides/WORKFLOWS.md) | Durable multi-stage workflows: definitions, approvals, schedules, webhooks and restart recovery |
| [guides/REMOTE_ACCESS.md](guides/REMOTE_ACCESS.md) | Exposing the web control plane safely: tokens, sessions, tunnels, TLS and the threat model |
| [guides/PLATFORMS.md](guides/PLATFORMS.md) | Supported platforms (macOS, Linux, Windows, WSL2, Termux), install commands and platform-specific behaviour |
| [reference/DESKTOP_CONTRACT.md](reference/DESKTOP_CONTRACT.md) | Transports, auth, ACP/HTTP surface and stability rules for desktop clients |
| [reference/PLUGIN_API.md](reference/PLUGIN_API.md) | Plugin manifest v2, kinds and permissions, hook bus, isolation, catalog and boundary rules |
| [reference/ACP_INTEGRATION.md](reference/ACP_INTEGRATION.md) | Stdio JSON-RPC integration, session/update contract, and editor/desktop configuration |
| [reference/SUPPORTED_MODELS.md](reference/SUPPORTED_MODELS.md) | Provider catalog, curated model IDs, environment variables, credential pool, and keychain behavior |
| [development/CONTRIBUTING.md](https://github.com/Stewy8506/Harness/blob/main/CONTRIBUTING.md) | Repository setup, tests, benchmarks, and contribution checks |
| [development/desktop-design-parity-plan.md](development/desktop-design-parity-plan.md) | Desktop visual tokens and DX1–DX4 delivery record; removed placeholder destinations are documented in the roadmap |

## Module Documentation

- [agent/](https://github.com/Stewy8506/Harness/blob/main/agent/README.md) — orchestration, ReAct, routing, subagents, MoA, approvals, and Teams hooks
- [cloud/](https://github.com/Stewy8506/Harness/blob/main/cloud/README.md) — backend clients, signaling, sync, Teams, vault, registry, integrations, telemetry, and support
- [cognition/](https://github.com/Stewy8506/Harness/blob/main/cognition/README.md) — identity, memory, prompt compilation, compaction, reflection, and skill security
- [providers/](https://github.com/Stewy8506/Harness/blob/main/providers/README.md) — 26 provider registry and local/direct/dormant gateway adapters
- [storage/](https://github.com/Stewy8506/Harness/blob/main/storage/README.md) — ledger, CoW, sandboxes, keychain, backup, GC, project registry, and conversation rewind
- [hex_cli/](https://github.com/Stewy8506/Harness/blob/main/hex_cli/README.md) — CLI, console, TUI launcher, 77-method ACP server, dashboard, and command catalog
- [crates/hex-protocol/](https://github.com/Stewy8506/Harness/blob/main/crates/hex-protocol/README.md) — shared Rust ACP client and typed project/cloud/Teams/vault models

## Research and Design References

| Path | Contents |
| :--- | :--- |
| [research/HERMES_LEARNING_AND_SOUL_ANALYSIS.md](research/HERMES_LEARNING_AND_SOUL_ANALYSIS.md) | Comparative analysis of Hermes Agent's identity and learning model versus HEX cognition |
| [design/mockups-desktop/](design/mockups-desktop/) | Standalone desktop artboards and bundled fonts used as visual references for `Hex-App` |
| [design/mockups-tui/](design/mockups-tui/) | Terminal artboards used as cell-layout references for `crates/hex-tui` |

Research documents and mockups are historical/design inputs, not statements of currently shipped behavior. The roadmap, backend plan, Teams architecture, and module READMEs describe the implemented system.
