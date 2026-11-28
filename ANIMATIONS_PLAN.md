# Animations plan and delivery record

**Status:** AN1–AN4 delivered in the GPUI desktop app (`../Hex-App`).  
**Updated:** 2026-11-28.  
**Scope:** native desktop motion only. The TUI, Python protocol, backend, and runtime data are outside this track.  
**Constraints:** no audio, no GPUI upgrade for AN1–AN4, no per-chunk streaming animation, and no claim of native visual verification. AN-U remains deferred and gated.

This document records the motion architecture that was planned and shipped. The desktop implementation lives in [`../Hex-App/src/ui/motion/`](../Hex-App/src/ui/motion/); the companion reference is [`../Hex-App/docs/motion-architecture.md`](../Hex-App/docs/motion-architecture.md).

---

## 1. Design Goals

- Prefer springs over generic easing for interactive state.
- Make every interactive animation interruptible without restarting or losing momentum.
- Keep defaults subtle and critically damped.
- Combine opacity with small positional offsets for entrances, exits, and reveals.
- Respect OS reduced-motion settings and the in-app motion preference.
- Animate message containers, never individual streaming token or thought chunks.
- Stop frame scheduling when all springs settle.

---

## 2. Delivered Module Map

```text
Hex-App/src/ui/motion/
  mod.rs          Public exports and two-tier architecture
  ambient.rs      Breathe, pulse, blink, spinner, rise, and cubic-bezier helpers
  presets.rs      SpringPreset, SMOOTH, SNAPPY, BOUNCY, analytic spring easing
  spring.rs       Symplectic-Euler Spring, retarget, handoff, settle
  system.rs       MotionSystem, SpringKey, lazy per-window frame driver
  lerp.rs         Scalar, pixel, and shortest-hue HSLA interpolation
  reduced.rs      MotionPreference, MotionKind, MotionPolicy, OS probes
  interaction.rs  RevealMotion, ControlMotion, press/hover/reveal helpers
```

`mod.rs` re-exports the public API so consumers use one motion surface rather than reaching into implementation modules.

### Two Execution Tiers

- **Tier A — analytic/ambient animation:** fire-and-forget step-response easing and periodic mockup curves through GPUI `AnimationElement`. Only monotonic curves are used where GPUI asserts normalized progress.
- **Tier B — simulated springs:** `MotionSystem` integrates active springs per frame, preserves velocity across retargets, supports underdamped bounce, and notifies only owning entities.

---

## 3. Spring Model and Presets

The simulator uses unit mass and the perceptual inputs `duration` and `bounce`:

```text
stiffness k = (2π / duration)²
damping   c = (1 - bounce) · (4π / duration)
frequency  ωₙ = 2π / duration
damping ratio ζ = 1 - bounce
```

| Preset | Duration | Bounce | Damping ratio | Intended use |
|:---|---:|---:|---:|:---|
| `SMOOTH` | 0.45s | 0.00 | 1.00 | Default layout, reveals, modal surfaces, session transitions |
| `SNAPPY` | 0.18s | 0.00 | 1.00 | Controls, press/hover, chips, small state changes |
| `BOUNCY` | 0.45s | 0.30 | 0.70 | Restrained banner/toast delight moments |

The shipped `SNAPPY` preset is 0.18s and critically damped. Earlier planning values are superseded.

### Integrator Contract

`Spring::step` clamps a frame delta to at most `1/30s`, computes acceleration from the active preset, and advances velocity before position. A spring settles only when both position and velocity are within tolerance, then snaps exactly to target and zeroes velocity.

- `retarget` preserves current position and velocity.
- `handoff` injects release velocity for gesture momentum.
- `snap` is used for initial state and reduced-motion spatial transitions.
- `MotionSystem` keys springs by owning entity, surface name, and optional dynamic slot so unrelated controls do not collide.

---

## 4. Reduced Motion and Accessibility

`MotionPreference` supports `system`, `reduced`, and `full`.

- `system` follows the OS probe.
- `reduced` snaps spatial springs and limits opacity transitions to 180ms.
- `full` enables the complete spring and ambient set regardless of the OS setting.

OS detection uses `NSWorkspace.accessibilityDisplayShouldReduceMotion` on macOS and `SPI_GETCLIENTAREAANIMATION` on Windows. Other platforms default to motion allowed unless an explicit preference is set.

`MotionPolicy` distinguishes `Spatial` from `Opacity`. Spatial values snap under reduced motion; opacity retains a short monotonic fade. Ambient helpers remain independently gated so loops do not continue merely because a spring settled.

---

## 5. Delivered Surface Treatment

| Surface | Delivered behavior |
|:---|:---|
| Modal card and scrim | Interruptible paired spatial/opacity motion; close and Esc retarget from current state |
| Sidebar collapse | Width spring with parallel content fade; documented layout exception |
| Session switch | Crossfade/rise without animating streamed text |
| Thinking and tool-card disclosure | `RevealMotion` pairs with 8px rise and opacity |
| Feed message entrance | Container-level entrance only |
| Approval-card state | Color/state transition without restarting the feed |
| Attachment chips | Add/remove reveal retargeting and cleanup of removed slots |
| Buttons, pills, and icon controls | `ControlMotion` press/hover with 1px offset and 18% press opacity attenuation |
| Home logo | Spring step-response entrance |
| Banner/toast | Restrained `BOUNCY` treatment where present |
| Ambient glow, pulse, caret, spinner | Existing periodic behavior with reduced-motion gates |

GPUI 0.2.2 does not expose arbitrary `Div` scale/translate transforms. The implementation therefore uses opacity and positional offsets for general controls, SVG transformation where appropriate, and width interpolation only for the sidebar collapse.

---

## 6. Phase Delivery Record

### AN1 — Motion Core

Delivered the module split, preset conversions, analytic easing, symplectic-Euler simulator, velocity-preserving retargeting, handoff support, lazy per-window driver, interpolation helpers, and reduced-motion policy.

### AN2 — Modals and Overlays

Delivered shared modal/scrim motion, interruptible entrance/exit, queue-promotion behavior, and control press feedback while preserving modal priority and focus behavior.

### AN3 — Feed and Composer Micro-Interactions

Delivered disclosure reveals, message-container entrances, approval state transitions, attachment chip motion, and press/hover feedback. Streaming chunks remain instantaneous and frame-coalesced by the transport/UI pump.

### AN4 — Shell Navigation and Layout

Delivered sidebar width motion, session transitions, dock/control feedback, and banner choreography where those surfaces are active. Nonfunctional mockup destinations are not presented as working panes.

No per-phase commit hashes are asserted here. The delivery record describes shipped source and tests rather than reconstructing commit history.

---

## 7. Verification

Automated coverage includes:

- Preset conversion identities and damping ratios.
- Critically damped monotonicity and bounded underdamped overshoot.
- Retarget position/velocity continuity.
- Velocity handoff through the target.
- Large-delta clamping and finite settlement.
- Exact settle snap and zero idle stepping.
- Driver activation/shutdown with synthetic frame ticks.
- Reduced-motion spatial snap and shortened opacity fade.
- Stable, distinct dynamic spring slots.
- Shortest-hue color interpolation and interaction helper behavior.

Run from `Hex-App`:

```bash
cargo test -p hex-desktop --lib
cargo test -p hex-desktop --tests
cargo clippy -p hex-desktop --all-targets
```

### Manual QA Still Required

- Spam-open/close a modal and press Esc during entrance.
- Rapidly toggle the sidebar and switch sessions.
- Add and immediately remove an attachment chip.
- Repeatedly expand/collapse reasoning and tool output.
- Press/hold/release send, dock, and modal controls.
- Enable OS reduced motion and verify spatial motion stops while short opacity fades remain.
- Inspect interactive Metal rendering on each supported platform.

Automated math, frame simulation, and headless GPUI tests do not prove visual smoothness. Native visual QA remains user-run.

---

## 8. Performance Rules

- Animate opacity and positional offsets by default.
- Keep sidebar width as the single documented layout-animation exception.
- Schedule frames lazily and stop when every spring settles.
- Notify only entities that own moved springs.
- Clamp stalled-frame deltas to `1/30s`.
- Never animate per streaming chunk.
- Remove transient spring slots when chips, messages, or disclosures unmount.
- Keep ambient loops reduced-motion gated.

---

## 9. GPUI Version Decision and AN-U

At plan time, the vendored GPUI 0.2.2 source was inspected for animation, transform, scheduling, opacity, pointer, and color APIs. That was historical evidence for this implementation, not a claim about the latest published GPUI release today. The app remains on GPUI 0.2.2 for AN1–AN4.

The shipped design works within 0.2.2's constraints: Tier B springs provide interruption and bounce, opacity/offset choreography provides spatial feedback, and SVG transformation covers icon-specific scale/rotation.

**AN-U is deferred and gated.** Revisit only if:

1. A stable GPUI release newer than 0.2.2 provides useful element transforms/interpolation; or
2. The user explicitly accepts git-main dependency risk.

Any AN-U spike must run in an isolated worktree, pin a specific version/commit, measure compile breakage, verify platform rendering, and prototype one transform surface before adoption. It must not be mixed into AN1–AN4 or performed as an unprompted dependency upgrade.
