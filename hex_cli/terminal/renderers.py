"""Shared terminal skins, markdown formatter, banners, splash, status bar, and docked frame."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, TextIO

from harness_core.client.terminal.ansi import (
    ANSI_BLUE,
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_ESCAPE_RE,
    ANSI_GREEN,
    ANSI_ITALIC,
    ANSI_MAGENTA,
    ANSI_RED,
    ANSI_RESET,
    ANSI_WHITE,
    ANSI_YELLOW,
    _pad_visible,
    _truncate_visible,
    bg_rgb,
    colorize_rgb,
    fg_rgb,
    strip_ansi,
)

try:
    import rich
    from rich.console import Console as RichConsole
    from rich.markdown import Markdown as RichMarkdown
    from rich.panel import Panel as RichPanel
    from rich.syntax import Syntax as RichSyntax
    from rich.table import Table as RichTable
    from rich.tree import Tree as RichTree

    HAS_RICH = True
except ImportError:
    HAS_RICH = False

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TUISkin:
    name: str
    description: str
    banner_gradient: tuple[tuple[int, int, int], ...]
    border_rgb: tuple[int, int, int]
    heading_rgb: tuple[int, int, int]
    accent_rgb: tuple[int, int, int]
    category_rgb: tuple[int, int, int]
    text_rgb: tuple[int, int, int]
    muted_rgb: tuple[int, int, int]
    success_rgb: tuple[int, int, int]
    warn_rgb: tuple[int, int, int]
    danger_rgb: tuple[int, int, int]
    status_bg_rgb: tuple[int, int, int]
    spinner_faces: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    spinner_verbs: tuple[str, ...] = ("Thinking", "Analyzing", "Exploring", "Formulating", "Reflecting", "Synthesizing")
    prompt_symbol: str = "⚕"


SKIN_REGISTRY: dict[str, TUISkin] = {
    "sapphire": TUISkin(
        name="sapphire",
        description="Signature monochrome with #3b82f6 cobalt/sapphire blue accent",
        banner_gradient=(
            (255, 255, 255),  # Pure white highlight
            (147, 197, 253),  # Ice frost
            (59, 130, 246),   # Signature sapphire #3b82f6
            (37, 99, 235),    # Deep cobalt
            (148, 163, 184),  # Slate silver
            (71, 85, 105),    # Graphite shadow
        ),
        border_rgb=(63, 63, 70),
        heading_rgb=(255, 255, 255),
        accent_rgb=(59, 130, 246),
        category_rgb=(161, 161, 170),
        text_rgb=(244, 244, 245),
        muted_rgb=(113, 113, 122),
        success_rgb=(52, 211, 153),
        warn_rgb=(251, 191, 36),
        danger_rgb=(248, 113, 113),
        status_bg_rgb=(15, 17, 23),
        prompt_symbol="❯",
    ),
    "amber": TUISkin(
        name="amber",
        description="HEX-style warm gold, amber, and burnished bronze gradient",
        banner_gradient=(
            (255, 215, 0),    # Bright gold
            (245, 185, 15),   # Warm yellow-gold
            (235, 150, 20),   # Rich amber
            (217, 119, 24),   # Deep orange-amber
            (194, 89, 22),    # Burnished copper
            (168, 68, 20),    # Bronze shadow
        ),
        border_rgb=(180, 118, 42),
        heading_rgb=(250, 204, 21),
        accent_rgb=(245, 158, 11),
        category_rgb=(186, 135, 58),
        text_rgb=(243, 244, 246),
        muted_rgb=(138, 129, 115),
        success_rgb=(52, 211, 153),
        warn_rgb=(251, 191, 36),
        danger_rgb=(248, 113, 113),
        status_bg_rgb=(28, 25, 23),
        prompt_symbol="⚕",
    ),
    "cyberpunk": TUISkin(
        name="cyberpunk",
        description="High-contrast neon cyan, electric magenta, and violet grid",
        banner_gradient=(
            (0, 245, 255),
            (35, 205, 255),
            (95, 155, 255),
            (160, 105, 255),
            (220, 65, 255),
            (255, 40, 180),
        ),
        border_rgb=(0, 195, 215),
        heading_rgb=(0, 245, 255),
        accent_rgb=(244, 114, 182),
        category_rgb=(56, 189, 248),
        text_rgb=(241, 245, 249),
        muted_rgb=(100, 116, 139),
        success_rgb=(16, 185, 129),
        warn_rgb=(250, 204, 21),
        danger_rgb=(244, 63, 94),
        status_bg_rgb=(15, 23, 42),
        spinner_faces=("⚡", "◈", "◇", "◆", "◈", "⚡"),
        prompt_symbol="⚡",
    ),
    "matrix": TUISkin(
        name="matrix",
        description="Terminal phosphor emerald and deep jade monochrome",
        banner_gradient=(
            (167, 243, 208),
            (110, 231, 183),
            (52, 211, 153),
            (16, 185, 129),
            (5, 150, 105),
            (4, 120, 87),
        ),
        border_rgb=(16, 185, 129),
        heading_rgb=(110, 231, 183),
        accent_rgb=(52, 211, 153),
        category_rgb=(5, 150, 105),
        text_rgb=(209, 250, 229),
        muted_rgb=(75, 135, 105),
        success_rgb=(52, 211, 153),
        warn_rgb=(250, 204, 21),
        danger_rgb=(248, 113, 113),
        status_bg_rgb=(6, 28, 20),
        spinner_faces=("◢", "◣", "◤", "◥"),
        prompt_symbol="⌘",
    ),
    "nord": TUISkin(
        name="nord",
        description="Arctic frost blue, glacier cyan, and polar slate",
        banner_gradient=(
            (143, 188, 187),
            (136, 192, 208),
            (129, 161, 193),
            (94, 129, 172),
            (76, 86, 106),
            (67, 76, 94),
        ),
        border_rgb=(129, 161, 193),
        heading_rgb=(136, 192, 208),
        accent_rgb=(163, 190, 140),
        category_rgb=(129, 161, 193),
        text_rgb=(236, 239, 244),
        muted_rgb=(125, 138, 161),
        success_rgb=(163, 190, 140),
        warn_rgb=(235, 203, 139),
        danger_rgb=(191, 97, 106),
        status_bg_rgb=(46, 52, 64),
        spinner_faces=("❄", "❅", "❆", "❅"),
        prompt_symbol="❄",
    ),
    "mono": TUISkin(
        name="mono",
        description="Clean high-contrast grayscale for minimal or CI terminals",
        banner_gradient=(
            (255, 255, 255),
            (230, 230, 230),
            (200, 200, 200),
            (170, 170, 170),
            (140, 140, 140),
            (110, 110, 110),
        ),
        border_rgb=(140, 140, 140),
        heading_rgb=(255, 255, 255),
        accent_rgb=(220, 220, 220),
        category_rgb=(180, 180, 180),
        text_rgb=(240, 240, 240),
        muted_rgb=(130, 130, 130),
        success_rgb=(200, 200, 200),
        warn_rgb=(180, 180, 180),
        danger_rgb=(255, 255, 255),
        status_bg_rgb=(30, 30, 30),
        spinner_faces=("-", "\\", "|", "/"),
        prompt_symbol=">",
    ),
    "light": TUISkin(
        name="light",
        description="Light background theme for bright terminals and print",
        banner_gradient=(
            (60, 90, 140),
            (70, 110, 160),
            (90, 130, 180),
            (110, 150, 200),
            (140, 175, 215),
            (170, 200, 230),
        ),
        border_rgb=(90, 110, 140),
        heading_rgb=(30, 60, 110),
        accent_rgb=(30, 90, 160),
        category_rgb=(70, 100, 140),
        text_rgb=(30, 30, 40),
        muted_rgb=(110, 115, 125),
        success_rgb=(20, 120, 60),
        warn_rgb=(150, 100, 0),
        danger_rgb=(170, 30, 30),
        status_bg_rgb=(225, 230, 240),
        spinner_faces=("◐", "◓", "◑", "◒"),
        prompt_symbol="❯",
    ),
}


# ==============================================================================
# Retro-Block Title Banner & Braille Caduceus/Hex Emblem
# ==============================================================================

HEX_BANNER_FULL: tuple[str, ...] = (
    "██╗  ██╗███████╗██╗  ██╗          █████╗  ██████╗ ███████╗███╗   ██╗████████╗",
    "██║  ██║██╔════╝╚██╗██╔╝         ██╔══██╗██╔════╝ ██╔════╝████╗  ██║╚══██╔══╝",
    "███████║█████╗   ╚███╔╝  █████╗  ███████║██║  ███╗█████╗  ██╔██╗ ██║   ██║   ",
    "██╔══██║██╔══╝   ██╔██╗  ╚════╝  ██╔══██║██║   ██║██╔══╝  ██║╚██╗██║   ██║   ",
    "██║  ██║███████╗██╔╝ ██╗         ██║  ██║╚██████╔╝███████╗██║ ╚████║   ██║   ",
    "╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝         ╚═╝  ╚═╝ ╚═════╝ ╚══════╝╚═╝  ╚═══╝   ╚═╝   ",
)

HEX_BANNER_COMPACT: tuple[str, ...] = HEX_BANNER_FULL

# Geometric 3D Isometric Hex-Core & Circuit Emblem (purpose-built for HEX)
EMBLEM_ART: tuple[str, ...] = (
    "            ▄▄▀▀▀▀▀▀▄▄            ",
    "         ▄▀▀  ▄▄▄▄▄▄  ▀▀▄         ",
    "      ▄▀▀  ▄▀▀      ▀▀▄  ▀▀▄      ",
    "    ▄▀   ▄▀    ▄▄▄▄    ▀▄   ▀▄    ",
    "   ▐▌   ▐▌   ▄▀    ▀▄   ▐▌   ▐▌   ",
    "   ▐▌   ▐▌  ▐▌  ██  ▐▌  ▐▌   ▐▌   ",
    "   ▐▌   ▐▌  ▐▌ ████ ▐▌  ▐▌   ▐▌   ",
    "   ▐▌   ▐▌   ▀▄ ▀▀ ▄▀   ▐▌   ▐▌   ",
    "    ▀▄   ▀▄    ▀▀▀▀    ▄▀   ▄▀    ",
    "      ▀▄▄  ▀▄▄      ▄▄▀  ▄▄▀      ",
    "        ▐▌ ▀▀▄▄▀▀▀▀▄▄▀▀ ▐▌        ",
    "        ▐▌     ▀▀▀▀     ▐▌        ",
    "         ▀▄▄          ▄▄▀         ",
    "           ▀▀▄▄    ▄▄▀▀           ",
    "              ▀▀▀▀▀▀              ",
    "         ───═══╬═══───            ",
)

TOOL_CATEGORY_MAP: dict[str, str] = {
    # Filesystem
    "read_file": "filesystem",
    "write_file": "filesystem",
    "list_files": "filesystem",
    "patch": "filesystem",
    # Code Intelligence
    "query_graphify": "code-intelligence",
    "lsp_diagnostics": "code-intelligence",
    "lsp_definition": "code-intelligence",
    "lsp_references": "code-intelligence",
    "lsp_hover": "code-intelligence",
    # Execution & Runtime
    "terminal": "execution",
    "run_tests": "execution",
    "process": "execution",
    "code_kernel": "execution",
    # Search
    "search_files": "search",
    "web_search": "search",
    "web_extract": "search",
    # Cognition & Autonomy
    "todo": "cognition",
    "clarify": "cognition",
    "write_plan": "cognition",
    "memory": "cognition",
    "session_search": "cognition",
    # Governance & Ops
    "git_push_remote": "governance",
    "modify_system_policy": "governance",
    # Browser & Vision
    "browser": "browser-vision",
    "image_inspect": "browser-vision",
    "delegate": "agent-delegation",
}

BUILTIN_SKILL_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("architecture", ("active-graphify-blast-radius", "cow-snapshot-branching", "0ms-journal-replay")),
    ("autonomous-repair", ("multi-turn-repair-loop", "speculative-tree-of-work", "dynamic-dag-replan")),
    ("security-gates", ("nvidia-skillspector-static", "osv-cve-scanner", "local-semantic-alignment")),
    ("model-routing", ("tier1-local-compressor", "tier2-cloud-prefix-cache", "privacy-local-pinning")),
    ("distributed-ops", ("cas-fencing-leases", "cow-delta-tar-sync", "telegram-discord-webhooks")),
)


def format_terminal_markdown(text: str, skin: TUISkin | None = None) -> str:
    """Renders GitHub-flavored Markdown text with terminal ANSI formatting, skin colors, and code styling."""
    if not text:
        return ""

    sk = skin or SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"])
    heading_c = sk.heading_rgb if sk else (250, 204, 21)
    accent_c = sk.accent_rgb if sk else (245, 158, 11)
    cat_c = sk.category_rgb if sk else (186, 135, 58)

    lines = text.split("\n")
    out: list[str] = []
    in_code = False
    code_lang = ""

    for line in lines:
        stripped = line.strip()

        # Fenced code block open/close
        if stripped.startswith("```"):
            if not in_code:
                in_code = True
                code_lang = stripped[3:].strip()
                tag = f" [{code_lang}] " if code_lang else " "
                bar_len = max(0, 60 - len(tag) - 3)
                out.append(f"{ANSI_DIM}┌──{tag}{'─' * bar_len}{ANSI_RESET}")
            else:
                in_code = False
                out.append(f"{ANSI_DIM}└──{'─' * 60}{ANSI_RESET}")
            continue

        if in_code:
            out.append(f"{ANSI_DIM}│{ANSI_RESET} {ANSI_CYAN}{line}{ANSI_RESET}")
            continue

        # Horizontal rule
        if stripped in ("---", "***", "___") or (len(stripped) >= 3 and set(stripped) in ({"-"}, {"*"}, {"_"})):
            out.append(f"{ANSI_DIM}{'─' * 64}{ANSI_RESET}")
            continue

        # Blockquote
        if stripped.startswith(">"):
            quote_text = stripped[1:].strip()
            quote_text = re.sub(r"`([^`]+)`", f"{ANSI_CYAN}\\1{ANSI_RESET}", quote_text)
            quote_text = re.sub(r"\*\*([^*]+)\*\*", f"{ANSI_BOLD}\\1{ANSI_RESET}", quote_text)
            out.append(f"  {colorize_rgb('│', fg=accent_c)} \033[3m{quote_text}\033[0m")
            continue

        # Headings (# H1, ## H2, ### H3, #### H4)
        h_match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if h_match:
            level = len(h_match.group(1))
            title = h_match.group(2)
            title = re.sub(r"`([^`]+)`", f"{ANSI_CYAN}\\1{ANSI_RESET}", title)
            title = re.sub(r"\*\*([^*]+)\*\*", f"{ANSI_BOLD}\\1{ANSI_RESET}", title)
            if level == 1:
                hdr_icon = colorize_rgb("■", fg=heading_c, bold=True)
                hdr_txt = colorize_rgb(title.upper(), fg=heading_c, bold=True)
                out.append(f"\n{hdr_icon} {hdr_txt}")
            elif level == 2:
                hdr_icon = colorize_rgb("◆", fg=accent_c, bold=True)
                hdr_txt = colorize_rgb(title, fg=accent_c, bold=True)
                out.append(f"\n{hdr_icon} {hdr_txt}")
            else:
                hdr_icon = colorize_rgb("●", fg=cat_c, bold=True)
                hdr_txt = f"{ANSI_BOLD}{title}{ANSI_RESET}"
                out.append(f"\n{hdr_icon} {hdr_txt}")
            continue

        # Unordered bullet list (- item, * item, + item)
        bullet_match = re.match(r"^(\s*)[-*+]\s+(.+)$", line)
        if bullet_match:
            indent = bullet_match.group(1)
            content = bullet_match.group(2)
            content = re.sub(r"`([^`]+)`", f"{ANSI_CYAN}\\1{ANSI_RESET}", content)
            content = re.sub(r"\*\*([^*]+)\*\*", f"{ANSI_BOLD}\\1{ANSI_RESET}", content)
            content = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", "\033[3m\\1\033[0m", content)
            bullet_sym = colorize_rgb("•", fg=accent_c)
            out.append(f"{indent}  {bullet_sym} {content}")
            continue

        # Ordered numbered list (1. item, 2. item)
        num_match = re.match(r"^(\s*)(\d+)\.\s+(.+)$", line)
        if num_match:
            indent = num_match.group(1)
            num = num_match.group(2)
            content = num_match.group(3)
            content = re.sub(r"`([^`]+)`", f"{ANSI_CYAN}\\1{ANSI_RESET}", content)
            content = re.sub(r"\*\*([^*]+)\*\*", f"{ANSI_BOLD}\\1{ANSI_RESET}", content)
            content = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", "\033[3m\\1\033[0m", content)
            out.append(f"{indent}  {ANSI_BOLD}{num}.{ANSI_RESET} {content}")
            continue

        # Normal prose: inline formatting
        l = line
        l = re.sub(r"`([^`]+)`", f"{ANSI_CYAN}\\1{ANSI_RESET}", l)
        l = re.sub(r"\*\*([^*]+)\*\*", f"{ANSI_BOLD}\\1{ANSI_RESET}", l)
        l = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", "\033[3m\\1\033[0m", l)
        out.append(l)

    return "\n".join(out)


# ==============================================================================
# Streaming Token Renderer & Animated Spinner
# ==============================================================================


class StreamingTokenRenderer:
    """Progressive token accumulator and renderer with code fence detection and syntax highlighting."""

    def __init__(self, output_stream: TextIO | None = None, enable_color: bool = True):
        self.output_stream = output_stream
        self.enable_color = enable_color
        self._tokens: list[str] = []
        self._in_code_block = False

    def feed(self, token: str) -> None:
        """Feed a progressive token chunk."""
        self._tokens.append(token)
        if "```" in token:
            self._in_code_block = not self._in_code_block

        if self.enable_color and self._in_code_block:
            rendered = f"{ANSI_CYAN}{token}{ANSI_RESET}"
        else:
            rendered = token

        if self.output_stream is not None:
            self.output_stream.write(rendered)
            if hasattr(self.output_stream, "flush"):
                try:
                    self.output_stream.flush()
                except Exception as exc:
                    logger.debug("Stream flush failed: %s", exc)

    def flush(self) -> str:
        """Flush and return full accumulated content string."""
        if self.output_stream is not None and hasattr(self.output_stream, "flush"):
            try:
                self.output_stream.flush()
            except Exception as exc:
                logger.debug("Stream finish flush failed: %s", exc)
        return "".join(self._tokens)

    def get_content(self) -> str:
        """Return all accumulated tokens as a single string."""
        return "".join(self._tokens)


BRAILLE_SHIMMER: tuple[str, ...] = ("⠴", "⠦", "⠧", "⠇", "⠏", "⠋", "⠙", "⠹", "⠸", "⠼")


class ActivitySpinner:
    """Animated Claude-style terminal activity spinner with smooth braille morphing transitions."""

    def __init__(self, skin: TUISkin | None = None, out: TextIO = sys.stdout, enabled: bool = True) -> None:
        self.skin = skin or SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"])
        self.out = out
        self.enabled = enabled and hasattr(out, "isatty") and out.isatty()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._label: str = ""
        self._start_ts: float = 0.0

    def start(self, label: str = "") -> None:
        self._label = label
        self._start_ts = time.perf_counter()
        if not self.enabled:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._spin_loop, daemon=True)
        self._thread.start()

    def _spin_loop(self) -> None:
        idx = 0
        faces = self.skin.spinner_faces or ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        verbs = self.skin.spinner_verbs or ("Thinking", "Analyzing", "Exploring", "Formulating", "Reflecting", "Synthesizing")
        phrases = [v if v.endswith("...") else f"{v}..." for v in verbs]

        phrase_duration = 3.5
        transition_duration = 0.35
        cycle_duration = phrase_duration + transition_duration

        while not self._stop_event.is_set():
            elapsed = time.perf_counter() - self._start_ts
            face = faces[idx % len(faces)]

            cycle_idx = int(elapsed // cycle_duration)
            curr_phrase = phrases[cycle_idx % len(phrases)]
            next_phrase = phrases[(cycle_idx + 1) % len(phrases)]
            phase_time = elapsed % cycle_duration

            if phase_time < phrase_duration:
                text = curr_phrase
            else:
                t = (phase_time - phrase_duration) / transition_duration
                max_len = max(len(curr_phrase), len(next_phrase))
                chars = []
                for i in range(max_len):
                    cp = t * (max_len + 4) - 2 - i
                    if cp < 0:
                        chars.append(curr_phrase[i] if i < len(curr_phrase) else " ")
                    elif cp < 3:
                        chars.append(BRAILLE_SHIMMER[(idx + i) % len(BRAILLE_SHIMMER)])
                    else:
                        chars.append(next_phrase[i] if i < len(next_phrase) else " ")
                text = "".join(chars).rstrip()

            extra = f" {self._label}" if self._label else ""
            line = (
                f"\r  {colorize_rgb(face, fg=self.skin.heading_rgb, bold=True)} "
                f"{colorize_rgb(text, fg=self.skin.accent_rgb, bold=True)}{extra} "
                f"{colorize_rgb(f'({elapsed:.1f}s)', fg=self.skin.muted_rgb)}   \033[K"
            )
            try:
                self.out.write(line)
                self.out.flush()
            except Exception:
                break
            idx += 1
            self._stop_event.wait(0.08)

    def stop(self) -> None:
        if not self.enabled:
            return
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        try:
            self.out.write("\r" + (" " * 96) + "\r\033[K")
            self.out.flush()
        except Exception as exc:
            logger.debug("Spinner cleanup write failed: %s", exc)


# ==============================================================================
# Session Banners (Compact 78-col + HEX-Style Full Two-Column Splash)
# ==============================================================================


def render_session_banner(
    model_id: str = "claude-3-5-sonnet",
    compressor_mode: str = "M4 MLX Local",
    sandbox_backend: str = "bwrap",
    cow_backend: str = "apfs",
    voice_status: str | None = None,
    width: int = 78,
) -> str:
    """Render the compact 78-column HEX pair-programming session header banner."""
    title = "HEX Agent — Interactive Terminal Console"
    model_source = os.getenv("HEX_MODEL_SOURCE")
    source_suffix = f"  │  Source: {model_source}" if model_source else ""
    line1 = f"Model: {model_id}{source_suffix}  │  Compressor: {compressor_mode}"
    if voice_status:
        line2 = f"Sandbox: {sandbox_backend}  │  CoW Store: {cow_backend}  │  Voice: {voice_status}"
    else:
        line2 = f"Sandbox: {sandbox_backend}  │  CoW Store: {cow_backend}"
    hint = "Type /help for slash commands, or enter a natural language prompt."

    inner_w = width - 2
    t_pad = _pad_visible(f"  {ANSI_YELLOW}⚡ {ANSI_BOLD}{_truncate_visible(title, inner_w - 4)}{ANSI_RESET}", inner_w)
    l1_pad = _pad_visible(f"  {ANSI_WHITE}{_truncate_visible(line1, inner_w - 4)}{ANSI_RESET}", inner_w)
    l2_pad = _pad_visible(f"  {ANSI_WHITE}{_truncate_visible(line2, inner_w - 4)}{ANSI_RESET}", inner_w)
    h_pad = _pad_visible(f"  {ANSI_DIM}{_truncate_visible(hint, inner_w - 4)}{ANSI_RESET}", inner_w)

    border_top = "═" * (width - 2)
    border_bot = "═" * (width - 2)

    out = [
        f"{ANSI_BOLD}{ANSI_CYAN}╔{border_top}╗{ANSI_RESET}",
        f"{ANSI_CYAN}║{ANSI_RESET}{t_pad}{ANSI_CYAN}║{ANSI_RESET}",
        f"{ANSI_CYAN}║{ANSI_RESET}{l1_pad}{ANSI_CYAN}║{ANSI_RESET}",
        f"{ANSI_CYAN}║{ANSI_RESET}{l2_pad}{ANSI_CYAN}║{ANSI_RESET}",
        f"{ANSI_CYAN}║{ANSI_RESET}{h_pad}{ANSI_CYAN}║{ANSI_RESET}",
        f"{ANSI_BOLD}{ANSI_CYAN}╚{border_bot}╝{ANSI_RESET}",
    ]
    return "\n".join(out)


HEX_TIPS: tuple[str, ...] = (
    "/mode switches between plan, agent, and code. Tab on empty prompt cycles.",
    "/diff inspects unified diffs of uncommitted changes across your workspace.",
    "/proof displays cryptographic Proof-Carrying Artifact bundles & verification hashes.",
    "/plan runs fast-path read-only architecture planning without mutating files.",
    "/blast visualizes Active Graphify AST blast-radius trees and callers.",
    "/memory recalls cross-session learnings, preferences, and architecture facts.",
    "/doctor verifies compiler toolchains, sandboxes, CoW stores, and models.",
)


def _resolve_provider_label(orchestrator: Any = None, model_id: str = "") -> str:
    router = getattr(orchestrator, "router", None) if orchestrator else None
    if router is not None:
        c_prov = getattr(router, "cloud_provider", None)
        if c_prov is not None:
            pid = str(getattr(c_prov, "provider_id", "") or "")
            raw_ptype = getattr(c_prov, "provider_type", "")
            # provider_type may be an enum whose str() is "CloudProviderType.X".
            ptype = str(getattr(raw_ptype, "value", raw_ptype) or "")
            cls_name = type(c_prov).__name__.lower()
            if "antigravity" in pid or "antigravity" in ptype or "antigravity" in cls_name:
                return "Google Antigravity"
            from harness_core.providers.registry import get_provider_spec

            for candidate in (ptype, pid):
                key = candidate.strip().lower()
                if not key:
                    continue
                spec = get_provider_spec(key)
                if spec is not None:
                    return spec.display_name
            if "local" in pid or "mlx" in pid or "ollama" in pid or "local" in cls_name:
                return "Local AI"
    mid = (model_id or "").lower()
    if "claude" in mid or "sonnet" in mid or "haiku" in mid:
        return "Anthropic"
    if "gpt" in mid or mid.startswith("o1") or mid.startswith("o3") or mid.startswith("o4"):
        return "OpenAI"
    if "gemini" in mid:
        if (Path.home() / ".gemini" / "antigravity").exists():
            return "Google Antigravity"
        return "Google Gemini"
    return "Unknown provider"


def render_hex_splash(
    orchestrator: Any = None,
    *,
    skin_name: str = "sapphire",
    model_id: str | None = None,
    compressor_mode: str = "deterministic",
    workspace_root: Path | str | None = None,
    session_id: str | None = None,
    voice_status: str | None = None,
    width: int = 108,
    enable_color: bool = True,
) -> str:
    """Render the unboxed HEX retro-block gradient banner and two-column splash card."""
    skin = SKIN_REGISTRY.get(skin_name.lower(), SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"]))
    total_w = max(80, width)

    def _c(txt: str, fg: tuple[int, int, int] | None = None, bg: tuple[int, int, int] | None = None, bold: bool = False) -> str:
        return colorize_rgb(txt, fg=fg, bg=bg, bold=bold, enabled=enable_color)

    # 1. Subtle top 'did you know' tip
    tip_idx = int(time.time() // 60) % len(HEX_TIPS)
    tip_text = HEX_TIPS[tip_idx]
    tip_line = _c("did you know", fg=skin.category_rgb) + _c(" · ", fg=skin.muted_rgb) + _c(tip_text, fg=skin.muted_rgb)

    # 2. Centered Retro-Block Title Banner & Subtitle
    art_lines = HEX_BANNER_FULL if total_w >= 108 else HEX_BANNER_COMPACT
    grad = skin.banner_gradient
    banner_rows = [
        _c(_pad_visible(line, total_w, align="center"), fg=grad[min(idx, len(grad) - 1)], bold=True)
        for idx, line in enumerate(art_lines)
    ]
    sub_title = _c(_pad_visible("anv.dev", total_w, align="center"), fg=skin.category_rgb, bold=True)

    # 3. Dynamic metadata resolution
    ws_path = Path(workspace_root or (getattr(orchestrator, "default_workspace", None) or Path.cwd())).resolve()
    git_sha = "local"
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=str(ws_path),
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if res.returncode == 0 and res.stdout.strip():
            git_sha = res.stdout.strip()
    except Exception as exc:
        logger.debug("Git SHA probe failed for splash: %s", exc)

    try:
        from harness_core import __version__ as pkg_version
    except Exception:
        pkg_version = "unknown"

    active_model = model_id or getattr(getattr(orchestrator, "router", None), "cloud_model_id", None) or "gemini-3.8-flash-tiered"
    provider_label = _resolve_provider_label(orchestrator, active_model)

    home_str = str(Path.home())
    ws_disp = str(ws_path)
    if ws_disp.startswith(home_str):
        ws_disp = "~" + ws_disp[len(home_str):]

    sess_val = session_id or f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    if sess_val.startswith("Session: "):
        sess_val = sess_val[len("Session: "):]
    short_sess = sess_val.split("_")[-1] if "_" in sess_val else sess_val[:8]

    # 4. Left Column: Emblem Art
    left_w = 34
    left_lines: list[str] = []
    for idx, eline in enumerate(EMBLEM_ART):
        rgb = grad[min(idx // 3, len(grad) - 1)]
        left_lines.append(_c(_pad_visible(eline.strip(), left_w, align="center"), fg=rgb, bold=True))

    # 5. Right Column: Dynamic Tools & Stats
    tools_dict = getattr(getattr(orchestrator, "gateway", None), "tools", {}) or {}
    grouped_tools: dict[str, list[str]] = {}
    if tools_dict:
        for tid in sorted(tools_dict.keys()):
            if "__" in tid:
                srv, tname = tid.split("__", 1)
                grouped_tools.setdefault(f"mcp:{srv}", []).append(tname)
            else:
                cat = TOOL_CATEGORY_MAP.get(tid, "general")
                grouped_tools.setdefault(cat, []).append(tid)
    else:
        grouped_tools = {
            "filesystem": ["list_files", "patch", "read_file", "write_file"],
            "code-intelligence": ["query_graphify", "lsp_definition", "lsp_diagnostics", "lsp_hover", "lsp_references"],
            "execution": ["code_kernel", "process", "terminal", "run_tests"],
            "search": ["search_files", "web_extract", "web_search"],
            "cognition": ["clarify", "memory", "session_search", "todo"],
            "governance": ["modify_system_policy", "git_push_remote"],
            "browser-vision": ["browser", "image_inspect"],
        }

    total_tools = sum(len(v) for v in grouped_tools.values())

    db_skills_count = 0
    if orchestrator is not None and hasattr(orchestrator, "ledger"):
        try:
            with orchestrator.ledger._lock:
                if orchestrator.ledger.conn is not None:
                    row = orchestrator.ledger.conn.execute("SELECT COUNT(*) FROM skills").fetchone()
                    if row and row[0]:
                        db_skills_count = row[0]
        except Exception as exc:
            logger.debug("Ledger skills count lookup failed: %s", exc)
    disk_skills_count = 0
    from harness_core.resources import bundled_skills_dir

    builtin_skills_dir = bundled_skills_dir()
    if builtin_skills_dir.is_dir():
        disk_skills_count = len(list(builtin_skills_dir.rglob("SKILL.md")))
    builtin_skills_count = sum(len(g[1]) for g in BUILTIN_SKILL_GROUPS)
    total_skills = max(db_skills_count, disk_skills_count, builtin_skills_count)

    right_lines: list[str] = [
        _c(f"HEX Agent  v{pkg_version}", fg=skin.heading_rgb, bold=True) + _c(f"  (upstream {git_sha})", fg=skin.muted_rgb),
        _c(active_model, fg=skin.accent_rgb, bold=True) + _c(" · ", fg=skin.muted_rgb) + _c(provider_label, fg=skin.category_rgb),
        _c(ws_disp, fg=skin.muted_rgb),
        _c(f"Session: {short_sess}", fg=skin.muted_rgb),
    ]

    if voice_status and voice_status.strip().upper() in ("ON", "MUTED"):
        v_upper = voice_status.strip().upper()
        v_icon = "🎙️" if v_upper == "ON" else "🔇"
        right_lines.append(_c(f"{v_icon} Voice: {v_upper}", fg=skin.accent_rgb))
    else:
        right_lines.append("")

    right_lines.append(_c("Available Tools", fg=skin.heading_rgb, bold=True))
    cat_items = list(grouped_tools.items())[:6]
    for cat, tnames in cat_items:
        disp_tools = tnames[:4]
        names_str = ", ".join(disp_tools)
        rem_in_cat = len(tnames) - len(disp_tools)
        if rem_in_cat > 0:
            names_str += f", +{rem_in_cat} more"
        right_lines.append(
            _c(f"  {cat}: ", fg=skin.category_rgb) + _c(names_str, fg=skin.text_rgb)
        )

    rem_cats = len(grouped_tools) - len(cat_items)
    if rem_cats > 0:
        right_lines.append(_c(f"  +{rem_cats} more categories", fg=skin.muted_rgb))

    right_lines.append("")
    right_lines.append(_c(f"{total_tools} tools · {total_skills} skills", fg=skin.category_rgb, bold=True))
    right_lines.append("")
    right_lines.append(_c("type a message   /help for commands", fg=skin.muted_rgb))

    # 6. Compose floating two-column layout (no border box)
    gap = 4
    right_w = max(44, min(62, total_w - left_w - gap - 8))
    block_w = left_w + gap + right_w
    margin_l = max(4, (total_w - block_w) // 2)
    margin_str = " " * margin_l
    gap_str = " " * gap

    max_rows = max(len(left_lines), len(right_lines))
    v_offset = max(0, (max_rows - len(left_lines)) // 2)

    body_rows: list[str] = []
    for r in range(max_rows):
        l_idx = r - v_offset
        if 0 <= l_idx < len(left_lines):
            l_cell = _pad_visible(left_lines[l_idx], left_w)
        else:
            l_cell = " " * left_w

        if r < len(right_lines):
            r_cell = right_lines[r]
        else:
            r_cell = ""

        body_rows.append(f"{margin_str}{l_cell}{gap_str}{r_cell}".rstrip())

    tip_padded = " " * margin_l + tip_line
    return "\n".join(["", tip_padded, ""] + banner_rows + [sub_title, ""] + body_rows)


def render_status_bar(
    *,
    model_id: str = "gemini-2.5-pro",
    compressor_mode: str = "local",
    cow_backend: str = "apfs_clone",
    tokens_in: int = 0,
    max_context_tokens: int = 32768,
    compression_ratio: float = 0.0,
    cost_usd: float = 0.0,
    max_cost_usd: float = 2.0,
    elapsed_seconds: int = 0,
    voice_status: str | None = None,
    skin_name: str = "sapphire",
    width: int = 108,
    enable_color: bool = True,
) -> str:
    """Render the persistent bottom status bar with context window fill gauge (`[██░░░░░░░░] XX%`)."""
    skin = SKIN_REGISTRY.get(skin_name.lower(), SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"]))

    def _c(txt: str, fg: tuple[int, int, int] | None = None, bg: tuple[int, int, int] | None = None, bold: bool = False) -> str:
        return colorize_rgb(txt, fg=fg, bg=bg, bold=bold, enabled=enable_color)

    ctx_max = max(1, max_context_tokens)
    ctx_ratio = min(1.0, max(0.0, tokens_in / ctx_max))
    filled = int(round(ctx_ratio * 10))
    bar_str = ("█" * filled) + ("░" * (10 - filled))

    if tokens_in > 0:
        pct_val = max(1, int(round(ctx_ratio * 100))) if ctx_ratio > 0 else 0
        pct_str = f"{pct_val}%"
        if tokens_in >= 1000:
            tok_fmt = f"{tokens_in / 1000:.1f}k/{ctx_max // 1000}k"
        else:
            tok_fmt = f"{tokens_in}/{ctx_max // 1000}k"
        if compression_ratio > 0:
            sav_pct = int(round(compression_ratio * 100))
            ctx_str = f"ctx {tok_fmt} ({sav_pct}% saved)"
        else:
            ctx_str = f"ctx {tok_fmt}"
    else:
        pct_str = "--"
        ctx_str = "ctx --"

    # Color-code context gauge: normal < 60%, warn 60-85%, danger > 85%
    if ctx_ratio >= 0.85:
        gauge_fg = skin.danger_rgb
    elif ctx_ratio >= 0.60:
        gauge_fg = skin.warn_rgb
    else:
        gauge_fg = skin.accent_rgb

    parts = [
        _c(f" {skin.prompt_symbol} {model_id} ", fg=skin.heading_rgb, bg=skin.status_bg_rgb, bold=True),
    ]
    if tokens_in > 0:
        parts.extend([
            _c(f" {ctx_str} ", fg=skin.category_rgb, bg=skin.status_bg_rgb),
            _c(f" [{bar_str}] {pct_str} ", fg=gauge_fg, bg=skin.status_bg_rgb, bold=True),
        ])
    if compressor_mode and cow_backend:
        parts.append(_c(f" comp:{compressor_mode} · cow:{cow_backend} ", fg=skin.category_rgb, bg=skin.status_bg_rgb))
    elif compressor_mode:
        parts.append(_c(f" comp:{compressor_mode} ", fg=skin.category_rgb, bg=skin.status_bg_rgb))

    if voice_status:
        v_upper = voice_status.strip().upper()
        if v_upper == "ON":
            parts.append(_c(" 🎙️ ON ", fg=skin.accent_rgb, bg=skin.status_bg_rgb, bold=True))
        elif v_upper == "MUTED":
            parts.append(_c(" 🔇 MUTED ", fg=skin.warn_rgb, bg=skin.status_bg_rgb, bold=True))
        elif v_upper == "OFF":
            parts.append(_c(" 🎙️ OFF ", fg=skin.muted_rgb, bg=skin.status_bg_rgb))
        else:
            parts.append(_c(f" 🎙️ {voice_status} ", fg=skin.muted_rgb, bg=skin.status_bg_rgb))

    if cost_usd > 0.0:
        parts.append(_c(f" ${cost_usd:.3f} ", fg=skin.muted_rgb, bg=skin.status_bg_rgb))
    if elapsed_seconds > 0:
        parts.append(_c(f" {elapsed_seconds}s ", fg=skin.muted_rgb, bg=skin.status_bg_rgb))
    sep = _c("│", fg=skin.border_rgb, bg=skin.status_bg_rgb)
    rule = _c("─" * max(76, width), fg=skin.border_rgb)
    return f"{sep.join(parts)}\n{rule}"


# ==============================================================================
# HEX Docked Input Frame & Dynamic Ghost Suggestions
# ==============================================================================

DEFAULT_PROMPT_SUGGESTIONS: tuple[str, ...] = (
    "Ask me anything...",
    "Describe a feature or fix to implement...",
    "Find and fix bugs in this codebase...",
    "Explain how the model router works...",
    "Refactor a function or write unit tests...",
    "Type /help to see all available commands...",
    "Run tests and verify the latest changes...",
    "Inspect AST dependencies and blast radius...",
    "Ask about architecture, tools, or skills...",
    "Create a CoW snapshot branch to test an idea...",
    "Review git diff against origin/main...",
    "Search files or query the symbol index...",
    "Switch models with /model gemini-3.8-flash-tiered...",
    "Audit security gates and CVE vulnerabilities...",
    "Synthesize a new tool or MCP capability...",
    "What would you like to build or solve today?...",
)


def render_docked_input_frame(
    width: int = 100,
    text: str = "",
    cursor_pos: int = 0,
    suggestion: str = "Ask me anything...",
    mode: str = "plan",
    task_num: int = 1,
    project_name: str = "Harness",
    git_branch: str = "main",
    model_id: str = "gemini-3.8-flash-tiered",
    skin: TUISkin | None = None,
    enable_color: bool = True,
) -> tuple[str, str, str]:
    """Render the HEX-grade docked input frame with ghost suggestion and status footer."""
    sk = skin or SKIN_REGISTRY.get("sapphire", SKIN_REGISTRY["amber"])
    w = max(60, min(120, width))

    def _c(txt: str, fg: tuple[int, int, int] | None = None, bg: tuple[int, int, int] | None = None, bold: bool = False) -> str:
        return colorize_rgb(txt, fg=fg, bg=bg, bold=bold, enabled=enable_color)

    # 1. Top border
    top = _c("╭" + ("─" * (w - 2)) + "╮", fg=sk.border_rgb)

    # 2. Middle input line
    prompt_pfx = f"{_c('│', fg=sk.border_rgb)} {_c('❯', fg=sk.accent_rgb, bold=True)} "
    inner_space = w - 2 - 4  # 4 chars: '│ ❯ '

    if not text:
        sugg_disp = _truncate_visible(suggestion, inner_space)
        pad_len = max(0, inner_space - len(strip_ansi(sugg_disp)))
        mid = f"{prompt_pfx}{_c(sugg_disp, fg=sk.muted_rgb)}{' ' * pad_len}{_c('│', fg=sk.border_rgb)}"
    else:
        plain_len = len(text)
        if plain_len <= inner_space:
            disp_txt = text
            pad_len = max(0, inner_space - plain_len)
            mid = f"{prompt_pfx}{_c(disp_txt, fg=sk.text_rgb)}{' ' * pad_len}{_c('│', fg=sk.border_rgb)}"
        else:
            start = max(0, cursor_pos - inner_space + 4)
            disp_txt = "…" + text[start + 1 : start + inner_space]
            pad_len = max(0, inner_space - len(disp_txt))
            mid = f"{prompt_pfx}{_c(disp_txt, fg=sk.text_rgb)}{' ' * pad_len}{_c('│', fg=sk.border_rgb)}"

    # 3. Bottom border with fused status & shortcut pills
    right_plain = " enter send · tab mode · /help ─╯"
    right_colored = (
        _c(" enter send · tab mode · /help", fg=sk.muted_rgb)
        + _c(" ─╯", fg=sk.border_rgb)
    )

    mode_norm = (mode or "agent").lower()
    if mode_norm in ("plan", "ask"):
        mode_badge = _c("plan", fg=sk.accent_rgb, bold=True)
    elif mode_norm == "code":
        mode_badge = _c("code", fg=(190, 130, 255), bold=True)
    else:
        mode_badge = _c("agent", fg=sk.heading_rgb, bold=True)

    left_badges = [
        mode_badge,
    ]
    if project_name:
        left_badges.append(_c(project_name, fg=sk.heading_rgb))
    if git_branch:
        left_badges.append(_c(git_branch, fg=sk.category_rgb, bold=True))
    if model_id:
        left_badges.append(_c(model_id, fg=sk.category_rgb))

    sep = _c(" · ", fg=sk.muted_rgb)
    left_str = _c("╰─ ", fg=sk.border_rgb) + sep.join(left_badges) + " "
    left_plain_len = len(strip_ansi(left_str))
    right_plain_len = len(strip_ansi(right_plain))

    if left_plain_len + right_plain_len > w:
        left_badges_compact = [
            mode_badge,
            _c(git_branch or project_name, fg=sk.category_rgb, bold=True),
            _c(_truncate_visible(model_id, 18), fg=sk.category_rgb),
        ]
        left_str = _c("╰─ ", fg=sk.border_rgb) + sep.join(left_badges_compact) + " "
        left_plain_len = len(strip_ansi(left_str))

    if left_plain_len + right_plain_len > w:
        left_str = _c(f"╰─ {mode_norm} ", fg=sk.border_rgb)
        left_plain_len = len(strip_ansi(left_str))
        right_plain = " enter send ─╯"
        right_colored = _c(" enter send", fg=sk.muted_rgb) + _c(" ─╯", fg=sk.border_rgb)
        right_plain_len = len(strip_ansi(right_plain))

    dash_fill = max(1, w - left_plain_len - right_plain_len)
    bot = left_str + _c("─" * dash_fill, fg=sk.border_rgb) + right_colored

    return top, mid, bot

