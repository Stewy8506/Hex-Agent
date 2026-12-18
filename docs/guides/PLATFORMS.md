# Platforms

HEX runs on macOS, Linux and Windows, and can be installed on Termux (Android)
through pip. This page records what is supported and where it is verified.

## Support matrix

| Platform | Status | Verified by |
| :--- | :--- | :--- |
| macOS (arm64, x86_64) | supported | full test suite; developer machines |
| Linux (x86_64, arm64) | supported | CI `ubuntu-latest` matrix legs |
| Windows (native, PowerShell) | supported | CI `windows-latest` matrix legs; ConPTY input tests gated with `platforms("win32")` |
| WSL2 | supported | runs the Linux install |
| Termux (Android) | best effort | documented pip install; `install.sh` refuses with guidance |
| iOS / Android apps | not shipped | the web control plane is the mobile surface |

## Install

macOS / Linux / WSL2:

```bash
curl -fsSL https://raw.githubusercontent.com/Stewy8506/Harness/main/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/Stewy8506/Harness/main/install.ps1 | iex
```

Termux (Android) - `install.sh` intentionally refuses there (no glibc, custom
prefix):

```bash
pkg install python clang rust binutils
pip install hex-ai        # or: pipx install hex-ai / uv tool install hex-ai
hex --help
```

## Platform-specific behaviour

- **Windows**: process supervision uses job objects and ConPTY; shell commands
  resolve through `harness_core.platform.shell` (PowerShell/cmd semantics).
- **macOS**: Copy-on-Write sandboxes use APFS clones.
- **Linux**: CoW uses OverlayFS; bubblewrap/Docker confinement is available.
- **Termux**: no native TUI release artifact is published for Android; the
  Python console (`hex --legacy`) and CLI remain usable.

`hex doctor` reports the detected platform, architecture, sandbox backends and
available language servers with remediation hints.
