# HEX Desktop Design-Parity Delivery Record

**Status:** DX1–DX4, AN1–AN4, registered-project navigation, the Teams workspace, and the native Extensions manager are implemented. The mockups remain the visual reference, but native pixel parity and interaction quality still require manual QA.

This document replaces the former staged parity plan. Historical mockup artifacts remain in [`docs/design/mockups-desktop/`](../design/mockups-desktop/); current behavior is documented in [`ROADMAP.md`](https://github.com/Stewy8506/Harness/blob/main/ROADMAP.md), the sibling `../Hex-App/docs/` directory, [`ANIMATIONS_PLAN.md`](https://github.com/Stewy8506/Harness/blob/main/ANIMATIONS_PLAN.md), and [`TEAMS_ARCHITECTURE.md`](https://github.com/Stewy8506/Harness/blob/main/TEAMS_ARCHITECTURE.md).

## Delivered Work

| Workstream | Delivered scope |
| :--- | :--- |
| **DX1 — Shell honesty** | Real usage reporting; dead controls and misleading placeholder navigation removed. |
| **DX2 — Session management** | Rename, delete, archive, pin, search, durable titles, and paged history. |
| **DX3 — Settings** | Revision-checked `config/get` and `config/set`, provider credentials/endpoints, tool policy, skills, runtime, retention, and local appearance settings. |
| **DX4 — Feed fidelity** | Live thought/reasoning updates, bounded tool diffs, approval cards, attachments, and canonical recovery. |
| **Project navigation** | `project/list`, `project/add`, `project/switch`, and `project/remove` across ACP, `hex-protocol`, CLI, and desktop. |
| **Teams** | Runtime lifecycle, roster, peer activity, scopes, blackboard, contracts, peer queries, shared task queue, approvals, handoff, conflict reporting, and provider-key vault controls. |
| **Extensions** | Secure local bundle lifecycle, typed ACP/Rust contract, native search/categories/detail views, skills/connectors/health, explicit approval, lifecycle actions, and write-only keychain credentials. |
| **AN1–AN4 motion** | Spring foundation, modal transitions, feed/interaction choreography, layout transitions, ambient motion, and reduced-motion policy. |

Files, Terminal, Browser, Notebook, and Automations destinations remain absent rather than being shipped as nonfunctional panes. Extensions is a working manager, not a placeholder destination. Bundled icons may remain unused; asset presence does not imply a working surface. See [Extensions](../guides/EXTENSIONS.md) for the cross-repository contract.

## Current Desktop Architecture

The live application is the source-built GPUI client in `../Hex-App`:

- `src/chat.rs` owns the root `ChatView`, ACP event pump, per-session state, command dispatch, and cross-session transitions.
- `src/acp_bridge.rs` owns supervised stdio transport and typed JSON-RPC calls to the Python runtime.
- `src/ui/shell.rs`, `sidebar.rs`, and `session_list.rs` implement the responsive shell, registered-project navigator, and session list.
- `src/ui/feed.rs`, `message.rs`, `composer.rs`, `tool_card.rs`, `reasoning.rs`, and `diff_view.rs` implement the conversation workbench.
- `src/ui/modals/` implements approvals, settings, account/device management, model selection, the command palette, session actions, and the native Extensions manager.
- `src/ui/teams.rs` implements the live Teams workspace and dispatch surface.
- `src/ui/motion/` implements the spring registry, per-window frame driver, reveal/control helpers, interpolation, ambient loops, and reduced-motion policy.

The app communicates with Harness over ACP JSON-RPC 2.0 on stdio. Team peer transport and replication are runtime responsibilities, not a direct desktop UI-feed network protocol. See [`TEAMS_ARCHITECTURE.md`](https://github.com/Stewy8506/Harness/blob/main/TEAMS_ARCHITECTURE.md) for the implemented transport and trust model.

## Visual Reference

The mockups define the intended visual language: a 1440×900 dark canvas, embedded Apfel Grotezk and Geist Mono typography, project-grouped navigation, a focused composer, bottom-anchored feed, restrained sage/rose diff tints, and the blue accent used for active or attention-required state.

The shipped client implements those tokens and components, with responsive compact-sidebar behavior for narrower windows. The mockups also contain placeholder destinations and data. The implementation follows an **exact visuals, honest data** rule:

- usage, context, token, session, and approval values come from live runtime state;
- project names and session counts come from the registered project and session stores;
- unavailable product destinations are omitted rather than represented as working controls;
- session location is shown as local unless a runtime surface reports remote execution;
- native window corner rounding and titlebar chrome remain OS-owned.

## Motion Delivery

Motion is documented in [`ANIMATIONS_PLAN.md`](https://github.com/Stewy8506/Harness/blob/main/ANIMATIONS_PLAN.md) and `../Hex-App/docs/motion-architecture.md`.

- `SMOOTH`: 0.45s, critically damped.
- `SNAPPY`: 0.18s, critically damped.
- `BOUNCY`: 0.45s, damping ratio 0.70.
- Spatial motion uses position, width, and opacity properties available in GPUI 0.2.2; there is no dependency on a newer GPUI transform API.
- Retargeting preserves live position and velocity. Springs settle and remove the per-window frame driver when idle.
- Reduced motion snaps spatial springs, caps opacity fades at 180ms, and disables ambient loops. macOS and Windows OS probes are implemented.
- Streaming token chunks are never independently animated. No audio is emitted.

AN-U, a possible future GPUI upgrade evaluation, remains deferred and gated; it is not part of the delivered work.

## Verification

From `../Hex-App`:

```bash
cargo check -p hex-desktop
cargo test -p hex-desktop
cargo clippy -p hex-desktop --all-targets
cargo doc -p hex-desktop --no-deps
```

CI builds and tests on macOS and checks out the sibling Harness repository for `hex-protocol`. Automated tests cover protocol behavior, spring integration, preferences, assets, themes, and GPUI acceptance flows. They do not prove native rendering quality.

Manual QA remains required for:

- Metal rendering, font shaping, window chrome, and high-DPI layouts;
- animation smoothness and reduced-motion behavior on each supported OS;
- real Python ACP startup, streaming, reconnect, and provider errors;
- project switching, Teams operations, approvals, and provider-key vault transfers;
- keyboard-only navigation and assistive-technology limitations.

Do not describe a visual check as complete unless it was performed on the native app. Historical screenshots or headless GPUI tests are not substitutes for that check.
