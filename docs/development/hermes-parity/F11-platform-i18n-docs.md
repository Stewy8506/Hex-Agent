# F11 — Platform, i18n and Docs Breadth: Design

Status: planned
Parent: [HERMES_FULL_PARITY_PLAN.md](../HERMES_FULL_PARITY_PLAN.md)
Target parity: native Windows/Termux support, broad i18n with extraction, and docs content
parity for every user-facing feature.

## Why

The last breadth phase: HEX runs on macOS/Linux/Windows and has an en/es i18n framework and a
MkDocs site, but the catalogs are thin, there is no extraction tool, and docs links are not
checked.

## Current state (verified)

- Windows: ConPTY input paths, `msvcrt` locking, job objects, and Windows-only tests gated
  by `platforms("win32")`; CI has windows-latest matrix legs. Termux: no documented install
  path (`install.sh` targets macOS/Linux).
- i18n (`harness_core/i18n.py`, P7): `en` and `es` catalogs, locale resolution, fallback
  chain, `t()`; a test asserts en is a subset of es.
- Docs: MkDocs site (`mkdocs.yml`); `mkdocs build` warns about links that point outside
  `docs/` or at missing files.

## Slices

### F11a - i18n breadth and extraction

- Catalogs `fr`, `de` and `hi` with every `en` key translated.
- Generalize the completeness test: every shipped catalog must contain all `en` keys
  (a partial catalog is a test failure, not a silent fallback).
- `scripts/extract_i18n.py`: AST-scan the first-party source for `t("key")` calls, report
  keys used but missing from `en` (and `en` keys never used), with `--json` and a
  `--check` mode that exits non-zero on missing keys. CI runs `--check`.

### F11b - Docs content parity and link integrity

- `scripts/check_docs_links.py`: parse every Markdown file under `docs/` and the root docs,
  verify relative links resolve on disk (and within `docs/` for MkDocs), with `--json` and
  a non-zero exit on broken links; CI runs it.
- Fix every broken link it finds (docs are the product surface here).
- Ensure every user-facing feature has a page: the docs index covers CLI, TUI, ACP,
  extensions/plugins, gateways, skills, workflows, remote access, teams, models, memory,
  sandboxing.

### F11c - Platform support

- `docs/guides/PLATFORMS.md`: the support matrix (macOS, Linux, Windows, Termux), what is
  verified where (CI legs vs manual), and install commands per platform.
- `install.sh` refuses Termux and points at the documented pip/pipx path (Termux has no
  glibc; the script's platform assumptions should not half-run there).
- `hex doctor` already reports platform/hardware; the guide documents the expected output.

## Acceptance

- Every catalog has all `en` keys; `extract_i18n.py --check` passes.
- `check_docs_links.py` passes on the repository; CI runs both checks.
- Platform guide committed; `install.sh` handles Termux explicitly (tested by a shell-level
  guard test that stubs `uname`/`$PREFIX`).
- `scripts/run_tests.py tests -j 4`, `ruff check .`, `scripts/check.py` green.

## Risks

- Translations authored here must stay simple and accurate; a wrong translation is worse
  than a missing one, so the catalogs stay short and the completeness test is the gate.
- Link checking can surface dozens of pre-existing breaks: fix them rather than exempting
  them.
- Termux cannot be executed in this environment; the guide documents the path and the
  install script guard is unit-tested with stubs.

## Out of scope

- Native Termux packaging (APT repository); Windows installer MSIX.
