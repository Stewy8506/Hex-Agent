"""Tool Gateway with Policy Engine, Secret Redaction, 0ms Call-Level Journaling, and Code Mode.

Implements PRD Sections 6.2 (FR-015), 6.6 (FR-040..FR-044), and 12.1–12.2:
- Default-deny policy enforcement across risk classes R0–R4.
- Automatic secret redaction before journaling or cloud model context.
- Deterministic 0ms Call-Level Memoization: replays previously sealed calls on step retry or
  multi-call Code Mode crash recovery without duplicate external side effects.
- Active Graphify Blast-Radius Hook on R2 file modifications.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable  # noqa: UP035  (kept single-line to respect the file-line ratchet)

if TYPE_CHECKING:
    from harness_core.capabilities.webhooks import WebhookNotifier
    from harness_core.core.subagent import SubagentManager

logger = logging.getLogger(__name__)

from harness_core.runtime.code_kernel import KernelRegistry, get_kernel_registry, stale_modules_warning
from harness_core.storage.db import LedgerStore, canonical_json, sha256_hex
from .graphify import (
    ActiveGraphifyAdapter,
    BlastRadiusReport,
    SUPPORTED_CODE_EXTENSIONS,
)
from .lsp.manager import LSPManager
from .mcp_client import MCPClientAdapter, MCPToolDefinition, StdioMCPTransport, HttpSSEMCPTransport
from harness_core.cognition.memory import format_jit_memories_block, query_jit_memories_for_file
from harness_core.core.models import (
    CHAT_MODE_ALLOWED_TOOLS,
    PLAN_MODE_ALLOWED_TOOLS,
    PolicyDecisionType,
    RiskClass,
    normalize_task_mode,
)
from harness_core.runtime.process_registry import ProcessRegistry, get_process_registry
from harness_core.storage.sandbox import ExecutionSandbox, SandboxResult, get_default_sandbox
from harness_core.cognition.skillspector import SkillSecurityScanner, compute_mcp_manifest_sha256
from harness_core.platform.shell import build_command_argv
from harness_core.tool_policy import ToolPolicy
from harness_core.tools.filesystem import FileToolsMixin


SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(sk-[A-Za-z0-9\-_]{14,})"),
    re.compile(r"(ghp_[A-Za-z0-9]{20,})"),
    re.compile(r"(AIza[0-9A-Za-z\-_]{25,})"),
    re.compile(r"((?:api_key|secret|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{8,}['\"]?)", re.I),
]


def redact_secrets(value: Any) -> Any:
    if isinstance(value, str):
        out = value
        for pat in SECRET_PATTERNS:
            out = pat.sub("[REDACTED_SECRET]", out)
        return out
    if isinstance(value, dict):
        return {
            k: ("[REDACTED_SECRET]" if any(s in k.lower() for s in ("secret", "password", "api_key", "token")) else redact_secrets(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return value


@dataclass
class ToolSpec:
    tool_id: str
    description: str
    risk_class: RiskClass
    handler: Callable[[Path, dict[str, Any]], dict[str, Any]]
    result_size_cap: int = 64_000
    parameters: dict[str, Any] | None = None


class PolicyBlockedError(PermissionError):
    """Raised when a tool call is denied by the R0–R4 policy engine."""


class ApprovalRequiredInterrupt(RuntimeError):
    """Raised when an R3 tool requires explicit owner approval before execution."""

    def __init__(self, approval_record: dict[str, Any]):
        super().__init__(f"Approval required: {approval_record['approval_id']}")
        self.approval_record = approval_record


class ActiveBlastRadiusInterceptor:
    """Active Graphify blast-radius interceptor for tool operations modifying polyglot code files."""

    def __init__(self, graphify: ActiveGraphifyAdapter | None = None) -> None:
        self.graphify = graphify

    def inspect_file_modification(
        self,
        workspace_dir: Path | str,
        rel_path: str,
        *,
        before_sources: dict[str, str] | None = None,
    ) -> BlastRadiusReport | None:
        """Inspects file modification and returns BlastRadiusReport if file has a supported code extension."""
        if self.graphify is None:
            return None
        norm_p = str(rel_path).replace("\\", "/").lstrip("./")
        ext = Path(norm_p).suffix.lower()
        if ext in SUPPORTED_CODE_EXTENSIONS:
            return self.graphify.compute_blast_radius(
                workspace_dir, [norm_p], before_sources=before_sources
            )
        return None

    def compute_blast_radius(
        self,
        workspace_dir: Path | str,
        modified_rel_paths: list[str],
        before_sources: dict[str, str] | None = None,
    ) -> BlastRadiusReport | None:
        """Direct blast-radius calculation for given modified paths."""
        if self.graphify is None:
            return None
        return self.graphify.compute_blast_radius(
            workspace_dir, modified_rel_paths, before_sources=before_sources
        )


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "id": "read_file",
        "name": "read_file",
        "description": "Read a file inside the task workspace (R0/R1 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path to file"},
                "offset": {"type": "integer", "description": "Line offset to start reading from", "default": 0},
                "limit": {"type": "integer", "description": "Max lines to return", "default": 1000},
            },
            "required": ["path"],
        },
    },
    {
        "id": "ask_peer",
        "name": "ask_peer",
        "description": "Ask one bounded question about a peer's claimed scope or planned contract change; the answer is cached on the shared team blackboard (R1; requires a running team session).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "peer_device_id": {"type": "string", "description": "Target device record id"},
                "task_id": {"type": "string", "description": "Task the question is scoped to"},
                "question": {"type": "string", "description": "Bounded question (max 512 characters)"},
            },
            "required": ["peer_device_id", "task_id", "question"],
        },
    },
    {
        "id": "list_files",
        "name": "list_files",
        "description": "List files in the repository workspace (R0/R1 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Subdirectory to list (default: root)", "default": "."},
                "recursive": {"type": "boolean", "description": "Whether to list recursively", "default": False},
            },
        },
    },
    {
        "id": "search_files",
        "name": "search_files",
        "description": "Search workspace files using substring or regex matching (R0 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Search query pattern"},
                "is_regex": {"type": "boolean", "description": "Whether pattern is regex", "default": False},
                "path": {"type": "string", "description": "Subtree to search in", "default": "."},
            },
            "required": ["pattern"],
        },
    },
    {
        "id": "todo",
        "name": "todo",
        "description": "Track and manage in-session execution tasks and checklist state (R0 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "list", "read", "complete", "update", "remove", "delete", "clear", "reset"],
                    "description": "Todo action",
                },
                "task": {
                    "type": "string",
                    "description": "Task description, or match text for complete/update/remove",
                },
                "content": {
                    "type": "string",
                    "description": "Alias for task when adding an item",
                },
                "parent": {
                    "type": "string",
                    "description": "Optional parent todo id",
                },
                "id": {"type": "string", "description": "Todo id for complete/update/remove"},
                "index": {
                    "type": "integer",
                    "description": "Zero-based todo index for complete/update/remove",
                },
                "status": {
                    "type": "string",
                    "enum": ["pending", "in_progress", "completed", "cancelled"],
                    "description": "Target status for update",
                },
                "items": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "task": {"type": "string"},
                                    "content": {"type": "string"},
                                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "cancelled"]},
                                    "parent": {"type": "string"},
                                },
                            },
                        ]
                    },
                    "description": "Multiple todo items for add",
                },
            },
            "required": ["action"],
        },
    },
    {
        "id": "write_plan",
        "name": "write_plan",
        "description": "Write or refine a Markdown planning artifact under .hex/plans/ only (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Plan path under .hex/plans/; omitted paths receive a UTC timestamp",
                },
                "title": {"type": "string", "description": "Short plan title", "default": "Implementation Plan"},
                "markdown": {"type": "string", "description": "Complete Markdown plan content"},
            },
            "required": ["markdown"],
        },
    },
    {
        "id": "clarify",
        "name": "clarify",
        "description": "Request structured clarification from the user with optional choices (R0 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Question to prompt user"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "Optional multiple choice list"},
                "context": {"type": "string", "description": "Optional context for the decision"},
                "allow_freeform": {"type": "boolean", "description": "Allow a custom answer", "default": True},
            },
            "required": ["question"],
        },
    },
    {
        "id": "session_search",
        "name": "session_search",
        "description": "Search past session execution ledgers, tool invocations, and resolutions (R0 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query for past sessions"},
                "limit": {"type": "integer", "description": "Max sessions to inspect", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "id": "query_graphify",
        "name": "query_graphify",
        "description": "Query the repository AST/call graph for symbol definitions and callers (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Symbol name to query"},
                "kind": {"type": "string", "description": "Symbol kind or relation", "default": "callers"},
            },
            "required": ["symbol"],
        },
    },
    {
        "id": "web_search",
        "name": "web_search",
        "description": "Search the live web for technical documentation, compiler error solutions, and API references (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query keywords"},
                "max_results": {"type": "integer", "description": "Max search hits", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "id": "web_extract",
        "name": "web_extract",
        "description": "Extract readable text and markdown from web pages and API endpoints (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Web URL to fetch and convert to markdown"},
            },
            "required": ["url"],
        },
    },
    {
        "id": "memory",
        "name": "memory",
        "description": "Read, write, and persist project facts, conventions, and architectural notes (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["read", "write", "list"], "description": "Memory operation"},
                "key": {"type": "string", "description": "Memory key identifier"},
                "value": {"type": "string", "description": "Value to persist"},
            },
            "required": ["action"],
        },
    },
    {
        "id": "lsp_diagnostics",
        "name": "lsp_diagnostics",
        "description": "Query compiler syntax errors, type mismatches, and linter warnings from active language servers (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Optional file path to filter diagnostics"},
            },
        },
    },
    {
        "id": "lsp_definition",
        "name": "lsp_definition",
        "description": "Find symbol definition URI, line, and column coordinates using language server (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "File path where symbol appears"},
                "line": {"type": "integer", "description": "0-indexed line number"},
                "character": {"type": "integer", "description": "0-indexed character offset"},
            },
            "required": ["file_path", "line", "character"],
        },
    },
    {
        "id": "lsp_references",
        "name": "lsp_references",
        "description": "Find all reference locations and call sites for a symbol across the workspace (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "File path where symbol appears"},
                "line": {"type": "integer", "description": "0-indexed line number"},
                "character": {"type": "integer", "description": "0-indexed character offset"},
            },
            "required": ["file_path", "line", "character"],
        },
    },
    {
        "id": "lsp_hover",
        "name": "lsp_hover",
        "description": "Retrieve type signatures and markdown docstrings for a symbol at coordinates (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "File path where symbol appears"},
                "line": {"type": "integer", "description": "0-indexed line number"},
                "character": {"type": "integer", "description": "0-indexed character offset"},
            },
            "required": ["file_path", "line", "character"],
        },
    },
    {
        "id": "write_file",
        "name": "write_file",
        "description": "Modify or create a file inside the isolated CoW workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to write"},
                "content": {"type": "string", "description": "Full file content string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "id": "patch",
        "name": "patch",
        "description": "Apply unified diff hunks or search/replace blocks to modify files in the isolated CoW workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to patch"},
                "diff": {"type": "string", "description": "Unified diff hunk or search/replace blocks"},
            },
            "required": ["path", "diff"],
        },
    },
    {
        "id": "run_tests",
        "name": "run_tests",
        "description": "Run bounded deterministic pytest/unittest suite inside the CoW workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "test_file": {"type": "string", "description": "Optional specific test file path"},
                "extra_args": {"type": "array", "items": {"type": "string"}, "description": "Additional test flags"},
            },
        },
    },
    {
        "id": "terminal",
        "name": "terminal",
        "description": "Execute a terminal shell command inside the sandboxed CoW workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Bash command string to execute"},
                "timeout": {"type": "number", "description": "Max execution time in seconds", "default": 30.0},
            },
            "required": ["command"],
        },
    },
    {
        "id": "process",
        "name": "process",
        "description": "Inspect or terminate active background processes running in the workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "kill"], "description": "Process management action"},
                "pid": {"type": "integer", "description": "PID to kill if action is kill"},
            },
            "required": ["action"],
        },
    },
    {
        "id": "git_push_remote",
        "name": "git_push_remote",
        "description": "Push verified commits or publish external deliverables (R3 approval-gated).",
        "risk_class": "R3",
        "parameters": {
            "type": "object",
            "properties": {
                "branch": {"type": "string", "description": "Branch name to push", "default": "main"},
                "remote": {"type": "string", "description": "Git remote name", "default": "origin"},
            },
        },
    },
    {
        "id": "modify_system_policy",
        "name": "modify_system_policy",
        "description": "Modify system security policy or disable SkillSpector (R4 always denied).",
        "risk_class": "R4",
        "parameters": {
            "type": "object",
            "properties": {
                "policy_key": {"type": "string", "description": "Target policy key"},
            },
            "required": ["policy_key"],
        },
    },
    {
        "id": "delegate",
        "name": "delegate",
        "description": "Spawn a role-constrained child subagent inside an isolated CoW workspace (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Specific task or objective for the child subagent"},
                "role": {
                    "type": "string",
                    "enum": ["researcher", "coder", "tester", "reviewer", "planner", "general"],
                    "description": "Role specialization defining permitted tools",
                    "default": "general",
                },
                "context": {"type": "string", "description": "Optional context or instructions for child"},
                "wait": {"type": "boolean", "description": "Whether to wait synchronously for completion", "default": True},
                "timeout": {"type": "number", "description": "Max execution time in seconds", "default": 120.0},
            },
            "required": ["goal"],
        },
    },
    {
        "id": "subagent_status",
        "name": "subagent_status",
        "description": "Query the status and outputs of an in-flight or completed subagent (R0 Fast-Path eligible).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "subagent_id": {"type": "string", "description": "ID of the subagent to query"},
            },
            "required": ["subagent_id"],
        },
    },
    {
        "id": "subagent_wait",
        "name": "subagent_wait",
        "description": "Block until a background subagent finishes execution (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "subagent_id": {"type": "string", "description": "ID of the subagent to wait for"},
                "timeout": {"type": "number", "description": "Max wait time in seconds", "default": 60.0},
            },
            "required": ["subagent_id"],
        },
    },
    {
        "id": "browser",
        "name": "browser",
        "description": (
            "Fetch an HTML page and parse it into readable text plus interactive elements. "
            "This is not a rendering browser: no JavaScript runs, so click/type/screenshot/"
            "evaluate return an explicit unsupported error instead of pretending to act."
        ),
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["navigate", "snapshot", "close"],
                    "description": "HTML fetch (navigate), parse current page (snapshot), or close the session",
                    "default": "snapshot",
                },
                "url": {"type": "string", "description": "URL or workspace file:// path to fetch"},
                "selector": {
                    "type": "string",
                    "description": "Accepted for compatibility; click is unsupported (no JS engine)",
                },
                "text": {
                    "type": "string",
                    "description": "Accepted for compatibility; type is unsupported (no JS engine)",
                },
                "script": {
                    "type": "string",
                    "description": "Accepted for compatibility; evaluate is unsupported (no JS engine)",
                },
                "output_path": {
                    "type": "string",
                    "description": "Accepted for compatibility; screenshot is unsupported (no renderer)",
                },
            },
            "required": ["action"],
        },
    },
    {
        "id": "image_inspect",
        "name": "image_inspect",
        "description": "Inspect local image files or remote URLs using multimodal vision analysis (R1).",
        "risk_class": "R1",
        "parameters": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Local path or HTTP/HTTPS URL of image"},
                "prompt": {"type": "string", "description": "Specific query or instruction for visual analysis"},
                "detail": {
                    "type": "string",
                    "enum": ["auto", "low", "high"],
                    "description": "Visual inspection fidelity",
                    "default": "auto",
                },
            },
            "required": ["image_path", "prompt"],
        },
    },
    {
        "id": "start_process",
        "name": "start_process",
        "description": "Spawn a background command in an asynchronous pseudo-terminal (PTY) or pipe (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command string to spawn in background"},
                "cwd": {"type": "string", "description": "Working directory relative to workspace root", "default": ""},
                "pty": {"type": "boolean", "description": "Whether to request pseudo-terminal (PTY) allocation", "default": True},
            },
            "required": ["command"],
        },
    },
    {
        "id": "read_terminal",
        "name": "read_terminal",
        "description": "Read output slice from a running or completed background process buffer (R0).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "process_id": {"type": "string", "description": "Process ID returned from start_process"},
                "offset": {"type": "integer", "description": "Character stream offset to read from", "default": 0},
                "limit": {"type": "integer", "description": "Max characters to read in this slice", "default": 2000},
            },
            "required": ["process_id"],
        },
    },
    {
        "id": "kill_process",
        "name": "kill_process",
        "description": "Terminate an active background process by process_id (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "process_id": {"type": "string", "description": "Process ID to terminate"},
                "force": {"type": "boolean", "description": "Send SIGKILL immediately instead of graceful SIGTERM", "default": False},
            },
            "required": ["process_id"],
        },
    },
    {
        "id": "list_processes",
        "name": "list_processes",
        "description": "List all background processes and their current status (R0).",
        "risk_class": "R0",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["running", "completed", "failed", "killed", "all"],
                    "description": "Optional filter by process status",
                },
            },
        },
    },
    {
        "id": "code_kernel",
        "name": "code_kernel",
        "description": "Execute Python code in a persistent interactive REPL kernel that maintains variables and state across turns (R2).",
        "risk_class": "R2",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python code snippet or statements to execute."},
                "reset": {"type": "boolean", "description": "Whether to reset kernel state and clear all variables before execution.", "default": False},
                "timeout": {"type": "number", "description": "Max execution time in seconds before terminating the cell.", "default": 30.0},
            },
            "required": ["code"],
        },
    },
]


def sealed_effect_state(prior: dict[str, Any], workspace_dir: Path | str) -> str:
    """Classify a sealed file-mutation against the current workspace (B36).

    Returns ``"present"`` when the recorded effect is on disk (replay is safe),
    ``"rolled_back"`` when the file matches the pre-call state or is missing
    (the journal entry must be re-executed, not replayed as done), and
    ``"diverged"`` when the file holds neither version, which means later work
    changed it and replay must not clobber that work.
    """
    result = prior.get("result") or {}
    if prior.get("tool_id") not in ("write_file", "patch"):
        return "present"
    rel_path = result.get("path")
    after_sha = result.get("sha256")
    if not rel_path or not after_sha:
        return "present"
    before_sha = result.get("_before_sha256")

    ws = Path(workspace_dir).resolve()
    try:
        target = (ws / str(rel_path)).resolve()
        target.relative_to(ws)
    except (ValueError, OSError):
        return "rolled_back"

    current_sha = sha256_hex(target.read_bytes()) if target.is_file() else None
    if current_sha == str(after_sha):
        return "present"
    if current_sha == before_sha:
        # The file is back at (or still in) its pre-call state: a checkpoint
        # rollback removed the sealed effect.
        return "rolled_back"
    if before_sha is None and current_sha is None:
        return "rolled_back"
    return "diverged"


def _build_mcp_transport(spec: dict[str, Any]) -> Any:
    """Construct an MCP transport from a config entry (stdio ``command`` or HTTP ``url``)."""
    url = spec.get("url") or spec.get("endpoint_url")
    if url:
        headers = spec.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError("MCP server 'headers' must be a mapping")
        return HttpSSEMCPTransport(endpoint_url=str(url), headers={str(k): str(v) for k, v in headers.items()})

    command = spec.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    if not isinstance(command, list) or not command:
        raise ValueError("MCP server config needs a 'command' (stdio) or 'url' (HTTP)")
    cwd = spec.get("cwd")
    env = spec.get("env")
    if env is not None and not isinstance(env, dict):
        raise ValueError("MCP server 'env' must be a mapping")
    return StdioMCPTransport(
        command=[str(c) for c in command],
        cwd=cwd,
        env={str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else None,
    )


def register_configured_mcp_servers(
    gateway: ToolGateway,
    mcp_servers: dict[str, Any],
    *,
    scanner: SkillSecurityScanner | None = None,
    enforce_scan: bool = True,
    allow_candidate: bool = False,
    transport_factory: Any | None = None,
) -> dict[str, Any]:
    """Register MCP servers described by a config mapping at startup (B57).

    Each entry is a stdio server (``command``: list[str] or str, optional ``cwd``/
    ``env``) or an HTTP server (``url``: str, optional ``headers``). Registration
    reuses :meth:`ToolGateway.register_mcp_server`, so the SkillSpector manifest
    scan and SHA-256 pinning still gate every server before its tools are exposed.

    Per-server failures are collected and returned rather than silently dropped or
    aborting the remaining servers, so one bad server cannot take down startup or
    hide the fact that it failed. Returns
    ``{"registered": {server_id: [tool_ids]}, "failed": {server_id: reason}}``.
    """
    registered: dict[str, list[str]] = {}
    failed: dict[str, str] = {}
    for server_id, raw in (mcp_servers or {}).items():
        if not isinstance(raw, dict):
            failed[server_id] = "server config must be a mapping"
            continue
        transport = None
        try:
            transport = (transport_factory or _build_mcp_transport)(raw)
            adapter = MCPClientAdapter(server_id=server_id, transport=transport)
            registered[server_id] = gateway.register_mcp_server(
                adapter,
                scanner=scanner,
                enforce_scan=enforce_scan,
                allow_candidate=allow_candidate,
            )
        except Exception as exc:
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            failed[server_id] = str(exc)
            logger.warning("MCP server '%s' registration failed: %s", server_id, exc)
            # A stdio transport spawns its child at construction; close it so a
            # failed discovery/scan does not leak an orphaned subprocess.
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
    return {"registered": registered, "failed": failed}


class ToolGateway(FileToolsMixin):
    """Policy-enforcing, call-journaling gateway for direct tools and Code Mode scripts."""

    def __init__(
        self,
        ledger: LedgerStore,
        graphify: ActiveGraphifyAdapter | None = None,
        sandbox: ExecutionSandbox | None = None,
        notifier: WebhookNotifier | None = None,
        lsp_manager: LSPManager | None = None,
        subagent_manager: SubagentManager | None = None,
        browser_manager: Any | None = None,
        vision_engine: Any | None = None,
        process_registry: ProcessRegistry | None = None,
        kernel_registry: KernelRegistry | None = None,
        approval_lease_manager: Any | None = None,
        approval_bridge: Any | None = None,
        clarify_bridge: Any | None = None,
        router: Any | None = None,
        tool_policy: ToolPolicy | None = None,
    ):
        self.ledger = ledger
        self.tool_policy = tool_policy or ToolPolicy({})
        self.graphify = graphify
        self.blast_interceptor = ActiveBlastRadiusInterceptor(graphify)
        self.sandbox = sandbox or get_default_sandbox()
        self.notifier = notifier
        self.lsp_manager = lsp_manager
        self.subagent_manager = subagent_manager
        self.browser_manager = browser_manager
        self.vision_engine = vision_engine
        self.process_registry = process_registry or get_process_registry()
        self.kernel_registry = kernel_registry or get_kernel_registry()
        self.approval_lease_manager = approval_lease_manager
        self.approval_bridge = approval_bridge
        self.clarify_bridge = clarify_bridge
        self.router = router
        self._active_session_key: str = ""
        self._tool_context = threading.local()
        self.tools: dict[str, ToolSpec] = {}
        self.mcp_servers: dict[str, dict[str, Any]] = {}
        self._register_builtin_tools()

    @classmethod
    def list_tool_definitions(cls) -> list[dict[str, Any]]:
        """Return the static built-in tool catalog (schema metadata only).

        This is the fixed built-in schema list; it does not reflect dynamically
        registered MCP tools. Use the instance-level :meth:`live_tool_definitions`
        to advertise everything the live authorized registry actually exposes (B57).
        """
        return [dict(t) for t in TOOL_DEFINITIONS]

    def live_tool_definitions(self) -> list[dict[str, Any]]:
        """Build tool definitions from the live authorized registry (B57).

        Iterates ``self.tools`` so dynamically registered MCP/dynamic tools are
        advertised alongside built-ins. Built-ins reuse their static schema
        metadata; dynamic tools carry the input schema discovered from the MCP
        server (``ToolSpec.parameters``). A tool that is not registered is never
        advertised, so discovery cannot promise a tool that invocation would reject.
        """
        static_by_id = {d["id"]: d for d in TOOL_DEFINITIONS}
        tool_ids = [d["id"] for d in TOOL_DEFINITIONS if d["id"] in self.tools]
        tool_ids.extend(tool_id for tool_id in self.tools if tool_id not in static_by_id)
        definitions: list[dict[str, Any]] = []
        for tool_id in tool_ids:
            spec = self.tools[tool_id]
            risk = spec.risk_class.value if isinstance(spec.risk_class, RiskClass) else str(spec.risk_class)
            base = static_by_id.get(tool_id)
            if base is not None:
                entry = dict(base)
                entry["description"] = spec.description or base.get("description", "")
                entry["risk_class"] = risk
            else:
                entry = {
                    "id": tool_id,
                    "name": tool_id,
                    "description": spec.description,
                    "risk_class": risk,
                    "parameters": spec.parameters or {"type": "object", "properties": {}},
                }
            definitions.append(entry)
        return definitions

    def _get_lsp_manager(self, workspace_dir: Path) -> LSPManager:
        if self.lsp_manager is None:
            self.lsp_manager = LSPManager(workspace_root=workspace_dir)
        elif self.lsp_manager.workspace_root is None:
            self.lsp_manager.workspace_root = Path(workspace_dir).resolve()
        return self.lsp_manager

    def register_tool(self, spec: ToolSpec) -> None:
        self.tools[spec.tool_id] = spec

    def register_mcp_server(
        self,
        adapter: MCPClientAdapter,
        scanner: SkillSecurityScanner | None = None,
        enforce_scan: bool = True,
        allow_candidate: bool = False,
    ) -> list[str]:
        """Dynamically validates and registers tools exposed by an external MCP server adapter."""
        tools = adapter.discover_tools()
        manifest_data = adapter.get_manifest_data()

        if enforce_scan:
            sec_scanner = scanner or SkillSecurityScanner(self.ledger)
            scan_res = sec_scanner.scan_mcp_manifest(adapter.server_id, manifest_data, tools)
            gate_decision = scan_res.get("gate_decision")
            candidate_approved = (
                allow_candidate
                and gate_decision == "REQUIRE_APPROVAL"
                and scan_res.get("status") == "candidate"
            )
            if scan_res.get("status") == "quarantined" or (
                gate_decision != "ALLOW" and not candidate_approved
            ):
                matched = scan_res.get("scan", {}).get("matched_rules", [])
                raise PolicyBlockedError(
                    f"MCP server '{adapter.server_id}' rejected by SkillSpector: {matched}"
                )
            manifest_sha256 = scan_res.get("manifest_sha256", "")
        else:
            manifest_sha256 = manifest_data.get("manifest_sha256") or compute_mcp_manifest_sha256(manifest_data)

        self.unregister_mcp_server(adapter.server_id)
        self.mcp_servers[adapter.server_id] = {
            "adapter": adapter,
            "manifest_sha256": manifest_sha256,
            "tool_ids": [],
            "aliases": [],
        }

        registered_ids: list[str] = []
        alias_ids: list[str] = []

        def _make_handler(client: MCPClientAdapter, target_tool: str):
            def handler(ws_path: Path, args: dict[str, Any]) -> dict[str, Any]:
                return client.call_tool(target_tool, args)
            return handler

        for tool in tools:
            namespaced_id = f"{adapter.server_id}__{tool.name}"
            risk_cls = tool.risk_class if isinstance(tool.risk_class, RiskClass) else RiskClass(str(tool.risk_class))

            spec = ToolSpec(
                tool_id=namespaced_id,
                description=tool.description,
                risk_class=risk_cls,
                handler=_make_handler(adapter, tool.name),
                parameters=dict(tool.input_schema) if isinstance(tool.input_schema, dict) else None,
            )
            self.register_tool(spec)
            registered_ids.append(namespaced_id)

            if tool.name not in self.tools:
                alias_spec = ToolSpec(
                    tool_id=tool.name,
                    description=tool.description,
                    risk_class=risk_cls,
                    handler=_make_handler(adapter, tool.name),
                    parameters=dict(tool.input_schema) if isinstance(tool.input_schema, dict) else None,
                )
                self.register_tool(alias_spec)
                registered_ids.append(tool.name)
                alias_ids.append(tool.name)

        self.mcp_servers[adapter.server_id]["tool_ids"] = registered_ids
        self.mcp_servers[adapter.server_id]["aliases"] = alias_ids
        return registered_ids

    def unregister_mcp_server(self, server_id: str) -> list[str]:
        entry = self.mcp_servers.pop(server_id, None)
        if entry is None:
            return []
        removed: list[str] = []
        for tool_id in entry.get("tool_ids", []):
            if self.tools.pop(tool_id, None) is not None:
                removed.append(tool_id)
        for alias in entry.get("aliases", []):
            owner = alias.split("__", 1)[0] if "__" in alias else ""
            if owner and owner != server_id and owner in self.mcp_servers:
                continue
            if self.tools.pop(alias, None) is not None:
                removed.append(alias)
        try:
            entry["adapter"].close()
        except Exception:
            pass
        return removed

    def close(self) -> None:
        for server_id in list(self.mcp_servers):
            self.unregister_mcp_server(server_id)

    def _register_builtin_tools(self) -> None:
        self.register_tool(
            ToolSpec(
                tool_id="read_file",
                description="Read a file inside the task workspace (R0/R1 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_read_file,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="list_files",
                description="List files in the repository workspace (R0/R1 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_list_files,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="search_files",
                description="Search workspace files using substring or regex matching (R0 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_search_files,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="todo",
                description="Track and manage in-session execution tasks and checklist state (R0 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_todo,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="write_plan",
                description="Write or refine a Markdown planning artifact under .hex/plans/ only (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_write_plan,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="clarify",
                description="Request structured clarification from the user with optional choices (R0 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_clarify,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="session_search",
                description="Search past session execution ledgers, tool invocations, and resolutions (R0 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_session_search,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="query_graphify",
                description="Query the repository AST/call graph for symbol definitions and callers (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_query_graphify,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="web_search",
                description="Search the live web for technical documentation, compiler error solutions, and API references (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_web_search,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="web_extract",
                description="Extract readable text and markdown from web pages and API endpoints (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_web_extract,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="memory",
                description="Read, write, patch, and persist project facts, conventions, user profile, and guardrails in curated Markdown stores (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_memory,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="lsp_diagnostics",
                description="Query compiler syntax errors, type mismatches, and linter warnings from active language servers across workspace or specific file (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_lsp_diagnostics,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="lsp_definition",
                description="Find symbol definition URI, line, and column coordinates using language server (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_lsp_definition,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="lsp_references",
                description="Find all reference locations and call sites for a symbol across the workspace (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_lsp_references,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="lsp_hover",
                description="Retrieve type signatures and markdown docstrings for a symbol at coordinates (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_lsp_hover,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="write_file",
                description="Modify or create a file inside the isolated CoW workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_write_file,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="patch",
                description="Apply unified diff hunks or search/replace blocks to modify files in the isolated CoW workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_patch,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="run_tests",
                description="Run bounded deterministic pytest/unittest suite inside the CoW workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_run_tests,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="terminal",
                description="Execute a terminal shell command inside the sandboxed CoW workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_terminal,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="process",
                description="Inspect or terminate active background processes running in the workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_process,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="git_push_remote",
                description="Push verified commits or publish external deliverables (R3 approval-gated).",
                risk_class=RiskClass.R3,
                handler=self._tool_git_push_remote,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="modify_system_policy",
                description="Modify system security policy or disable SkillSpector (R4 always denied).",
                risk_class=RiskClass.R4,
                handler=self._tool_modify_policy,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="delegate",
                description="Spawn a role-constrained child subagent inside an isolated CoW workspace (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_delegate,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="subagent_status",
                description="Query the status and outputs of an in-flight or completed subagent (R0 Fast-Path eligible).",
                risk_class=RiskClass.R0,
                handler=self._tool_subagent_status,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="subagent_wait",
                description="Block until a background subagent finishes execution (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_subagent_wait,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="browser",
                description="Fetch and parse HTML pages into text and interactive elements (R2; no JavaScript execution or rendering).",
                risk_class=RiskClass.R2,
                handler=self._tool_browser,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="image_inspect",
                description="Inspect local image files or remote URLs using multimodal vision analysis (R1).",
                risk_class=RiskClass.R1,
                handler=self._tool_image_inspect,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="start_process",
                description="Spawn a background command in an asynchronous pseudo-terminal (PTY) or pipe (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_start_process,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="read_terminal",
                description="Read output slice from a running or completed background process buffer (R0).",
                risk_class=RiskClass.R0,
                handler=self._tool_read_terminal,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="kill_process",
                description="Terminate an active background process by process_id (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_kill_process,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="list_processes",
                description="List all background processes and their current status (R0).",
                risk_class=RiskClass.R0,
                handler=self._tool_list_processes,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="code_kernel",
                description="Execute Python code in a persistent interactive REPL kernel that maintains variables and state across turns (R2).",
                risk_class=RiskClass.R2,
                handler=self._tool_code_kernel,
            )
        )
        self.register_tool(
            ToolSpec(
                tool_id="ask_peer",
                description="Ask one bounded question about a peer's claimed scope or planned contract change; the answer is cached on the shared team blackboard (R1; requires a running team session).",
                risk_class=RiskClass.R1,
                handler=self._tool_ask_peer,
                parameters={
                    "type": "object",
                    "properties": {
                        "peer_device_id": {"type": "string", "description": "Target device record id"},
                        "task_id": {"type": "string", "description": "Task the question is scoped to"},
                        "question": {"type": "string", "description": "Bounded question (max 512 characters)"},
                    },
                    "required": ["peer_device_id", "task_id", "question"],
                },
            )
        )

    def execute_tool(
        self,
        tool_id: str,
        args: dict[str, Any] | None = None,
        workspace_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Directly invoke a registered tool handler for interactive or REPL use."""
        if tool_id not in self.tools:
            raise KeyError(f"Unknown or unregistered tool: {tool_id}")
        spec = self.tools[tool_id]
        ws = Path(workspace_dir) if workspace_dir is not None else Path.cwd()
        call_args = args or {}
        import inspect
        sig = inspect.signature(spec.handler)
        if len(sig.parameters) == 1:
            return spec.handler(call_args)
        return spec.handler(ws, call_args)

    # ------------------------------------------------------------------
    # Policy Evaluation & Call-Level Memoized Execution (FR-015, FR-040)
    # ------------------------------------------------------------------

    def evaluate_policy(
        self,
        task: dict[str, Any],
        spec: ToolSpec,
        args: dict[str, Any],
    ) -> tuple[PolicyDecisionType, str]:
        constraints = task.get("constraints") or {}
        allowed_tools = constraints.get("allowed_tools")
        if allowed_tools is not None and spec.tool_id not in allowed_tools:
            return (PolicyDecisionType.DENY, f"Tool '{spec.tool_id}' is not in task allowed_tools")

        task_mode = normalize_task_mode(task.get("mode") or constraints.get("mode") or "agent")
        if task_mode == "plan":
            if spec.tool_id not in PLAN_MODE_ALLOWED_TOOLS:
                return (
                    PolicyDecisionType.DENY,
                    f"Plan mode is read-only; tool '{spec.tool_id}' is not permitted",
                )
            if spec.tool_id == "memory":
                action = str(args.get("action") or "list").strip().lower()
                if action not in ("list", "read", "get") or isinstance(args.get("operations"), list):
                    return (
                        PolicyDecisionType.DENY,
                        "Plan mode permits only read-only memory actions",
                    )
            if spec.tool_id == "delegate":
                role = str(args.get("role") or "general").strip().lower()
                if role not in ("researcher", "planner"):
                    return (
                        PolicyDecisionType.DENY,
                        "Plan mode delegation is limited to researcher and planner roles",
                    )
        elif task_mode == "chat":
            if spec.tool_id not in CHAT_MODE_ALLOWED_TOOLS:
                return (
                    PolicyDecisionType.DENY,
                    f"Chat mode has no workspace attached; tool '{spec.tool_id}' is not permitted",
                )

        if spec.risk_class == RiskClass.R4:
            return (PolicyDecisionType.DENY, "R4 actions (policy/secret mutation) are unconditionally denied to workers")

        if task.get("execution_mode") == "fast_path" and spec.risk_class not in (RiskClass.R0, RiskClass.R1):
            return (
                PolicyDecisionType.DENY,
                f"Fast-Path tasks only permit R0/R1 tools; '{spec.tool_id}' is {spec.risk_class.value}",
            )

        policy = getattr(self, "tool_policy", None) or ToolPolicy({})
        policy_mode = policy.mode_for(spec.tool_id, spec.risk_class)
        if policy_mode == "deny":
            return (PolicyDecisionType.DENY, f"Tool '{spec.tool_id}' is denied by tool policy")

        if getattr(self, "approval_lease_manager", None) is not None:
            has_lease, lease_id = self.approval_lease_manager.check_lease(
                spec.tool_id,
                args,
                task_id=task.get("task_id"),
                session_id=getattr(self, "_active_session_key", "") or None,
            )
            if has_lease:
                return (PolicyDecisionType.ALLOW, f"LEASE_APPROVED:{lease_id}")

        # B62: the global user profile (~/.hex/USER.md) is shared across every
        # workspace. A model-driven memory mutation targeting it is a privileged,
        # cross-workspace write, so route it through the human-approval boundary
        # rather than allowing it under the tool's nominal R1 class. Reads and
        # workspace-scoped memory writes are unaffected.
        if spec.tool_id == "memory":
            mem_target = str(args.get("target") or "memory").strip().lower()
            mem_action = str(args.get("action", "list")).strip().lower()
            mem_mutation = (
                isinstance(args.get("operations"), list)
                or mem_action in ("add", "set", "save", "replace", "patch", "remove", "delete", "forget")
            )
            if mem_target == "user" and mem_mutation:
                task_id = task.get("task_id")
                if task_id:
                    action_hash = sha256_hex(
                        f"{task_id}|{spec.tool_id}|{canonical_json(redact_secrets(args))}"
                    )
                    approvals = self.ledger.list_approvals(task_id=task_id, decision="APPROVED")
                    # Signed Team decisions authorize one invocation, not a reusable policy grant.
                    if any(
                        a["action_hash"] == action_hash
                        and not str(a.get("decided_by") or "").startswith("team:")
                        for a in approvals
                    ):
                        return (PolicyDecisionType.ALLOW, "Global user-profile mutation explicitly pre-approved by owner")
                return (
                    PolicyDecisionType.REQUIRE_APPROVAL,
                    "Writing the global user profile (memory target='user') requires human approval",
                )

        if policy_mode == "allow":
            return (PolicyDecisionType.ALLOW, f"Tool '{spec.tool_id}' is allowed by tool policy")

        if policy_mode == "ask" or spec.risk_class == RiskClass.R3:
            # Check if an approved approval record already exists for this exact action
            action_hash = sha256_hex(f"{task['task_id']}|{spec.tool_id}|{canonical_json(redact_secrets(args))}")
            approvals = self.ledger.list_approvals(task_id=task["task_id"], decision="APPROVED")
            # Signed Team decisions authorize one invocation, not a reusable policy grant.
            if any(
                a["action_hash"] == action_hash
                and not str(a.get("decided_by") or "").startswith("team:")
                for a in approvals
            ):
                return (PolicyDecisionType.ALLOW, "Action explicitly pre-approved by owner")
            return (PolicyDecisionType.REQUIRE_APPROVAL, f"Tool '{spec.tool_id}' requires human approval")

        return (PolicyDecisionType.ALLOW, f"Permitted under risk class {spec.risk_class.value}")

    def invoke(
        self,
        *,
        task_id: str,
        attempt_id: str,
        step_id: str,
        sequence_in_step: int,
        tool_id: str,
        args: dict[str, Any],
        workspace_dir: Path | str,
        idempotency_key: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Executes a tool through the gateway or replays a sealed call in 0 ms."""
        if tool_id not in self.tools:
            raise PolicyBlockedError(f"Unknown or unregistered tool: {tool_id}")

        spec = self.tools[tool_id]
        task = self.ledger.get_task(task_id)
        if not task:
            raise KeyError(f"Task not found: {task_id}")

        args_hash = sha256_hex(canonical_json(args))
        idem_key = idempotency_key or f"idem:{task_id}:{step_id}:{sequence_in_step}:{tool_id}:{args_hash[:16]}"
        redacted_args = redact_secrets(args)

        # 1. Policy check always runs (even on replay, per Stage 3 exit gate)
        decision, reason = self.evaluate_policy(task, spec, args)
        if decision == PolicyDecisionType.DENY:
            call_id = self.ledger.begin_tool_call(
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                sequence_in_step=sequence_in_step,
                tool_id=tool_id,
                risk_class=spec.risk_class.value,
                canonical_args_hash=args_hash,
                arguments_redacted=redacted_args,
                policy_decision=f"DENY:{reason}",
                idempotency_key=idem_key,
                fencing_token=fencing_token,
            )
            self.ledger.seal_tool_call(call_id, {"error": reason}, status="DENIED", fencing_token=fencing_token)
            raise PolicyBlockedError(reason)

        if decision == PolicyDecisionType.REQUIRE_APPROVAL:
            approval = self.ledger.create_approval(
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                action_type=tool_id,
                action_params=redacted_args,
                blast_radius_summary=f"R3 external/privileged tool '{tool_id}' requested with args {canonical_json(redacted_args)}",
            )
            approval["risk_class"] = spec.risk_class.value
            if self.notifier is not None:
                try:
                    self.notifier.send_approval_request(approval)
                except Exception as exc:
                    logger.warning("Failed to dispatch approval webhook: %s", exc)

            if getattr(self, "approval_bridge", None) is not None:
                from harness_core.capabilities.gateways.reaction_listener import ApprovalRequest
                req = ApprovalRequest(
                    request_id=approval["approval_id"],
                    task_id=task_id,
                    tool_name=tool_id,
                    arguments=redacted_args,
                    risk_class=spec.risk_class.value,
                    blast_radius=str(approval.get("blast_radius_summary") or ""),
                    args_fingerprint=sha256_hex(canonical_json(args)),
                )
                try:
                    bridge_dec = self.approval_bridge.request_approval(req)
                    if bridge_dec.decision == "APPROVE":
                        self.ledger.decide_approval(
                            approval["approval_id"],
                            "APPROVED",
                            decided_by=f"{bridge_dec.platform}:{bridge_dec.responder_id or 'remote'}",
                        )
                    elif bridge_dec.decision == "DENY":
                        self.ledger.decide_approval(
                            approval["approval_id"],
                            "REJECTED",
                            decided_by=f"{bridge_dec.platform}:{bridge_dec.responder_id or 'remote'}",
                        )
                        raise PolicyBlockedError(f"Remote operator denied action: {bridge_dec.reason or 'DENIED'}")
                    else:  # TIMEOUT
                        raise ApprovalRequiredInterrupt(approval)
                except (PolicyBlockedError, ApprovalRequiredInterrupt):
                    raise
                except Exception as exc:
                    logger.warning("Approval bridge request failed: %s; falling back to interrupt", exc)
                    raise ApprovalRequiredInterrupt(approval)
            else:
                raise ApprovalRequiredInterrupt(approval)

        # 2. Check Gateway Call-Level Journal for a previously SEALED call (0ms deterministic replay)
        t0 = time.perf_counter()
        prior = self.ledger.find_sealed_tool_call(
            task_id=task_id,
            step_id=step_id,
            tool_id=tool_id,
            canonical_args_hash=args_hash,
            idempotency_key=idem_key,
        )
        replay_effect_state = "present"
        if prior is not None and prior.get("result") is not None:
            replay_effect_state = sealed_effect_state(prior, workspace_dir)
            if replay_effect_state == "rolled_back":
                logger.warning(
                    "Sealed call %s (%s) was rolled back with the workspace; "
                    "re-executing instead of replaying it as done.",
                    prior.get("call_id"),
                    tool_id,
                )
                prior = None
        if prior is not None and prior.get("result") is not None:
            replay_call_id = self.ledger.begin_tool_call(
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                sequence_in_step=sequence_in_step,
                tool_id=tool_id,
                risk_class=spec.risk_class.value,
                canonical_args_hash=args_hash,
                arguments_redacted=redacted_args,
                policy_decision=f"ALLOW_REPLAY:{reason}",
                idempotency_key=f"{idem_key}:replay:{attempt_id}",
                replayed_from_call_id=prior["call_id"],
                fencing_token=fencing_token,
            )
            replayed_result = dict(prior["result"])
            replayed_result["_call_id"] = replay_call_id
            replayed_result["_replayed"] = True
            replayed_result["_replayed_from_call_id"] = prior["call_id"]
            if replay_effect_state == "diverged":
                # The sealed effect is not on disk, but later work changed the
                # file: report the replay without overwriting that work.
                replayed_result["_replay_effect_mismatch"] = True
            replayed_result["_replay_latency_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            self.ledger.seal_tool_call(replay_call_id, replayed_result, status="SEALED", fencing_token=fencing_token)
            return replayed_result

        # 3. Record PENDING journal entry before executing external/workspace side effect
        call_id = self.ledger.begin_tool_call(
            task_id=task_id,
            attempt_id=attempt_id,
            step_id=step_id,
            sequence_in_step=sequence_in_step,
            tool_id=tool_id,
            risk_class=spec.risk_class.value,
            canonical_args_hash=args_hash,
            arguments_redacted=redacted_args,
            policy_decision="LEASE_APPROVED" if reason.startswith("LEASE_APPROVED") else f"ALLOW:{reason}",
            idempotency_key=idem_key,
            fencing_token=fencing_token,
        )

        ws_path = Path(workspace_dir).resolve()
        before_sources: dict[str, str] = {}
        # B36: record the pre-call content hash so a later replay can tell a
        # checkpoint rollback apart from someone else's later edit.
        before_effect_sha: str | None = None
        effect_path_recorded = False
        if spec.tool_id in ("write_file", "patch") and "path" in args:
            rel_p = str(args["path"]).lstrip("./")
            target_file = (ws_path / rel_p).resolve()
            try:
                target_file.relative_to(ws_path)
            except ValueError:
                target_file = None  # type: ignore[assignment]
            if target_file is not None:
                effect_path_recorded = True
                if target_file.is_file():
                    before_effect_sha = sha256_hex(target_file.read_bytes())
        if spec.tool_id == "write_file" and "path" in args:
            rel_p = str(args["path"]).lstrip("./")
            target_file = (ws_path / rel_p).resolve()
            if target_file.is_file():
                before_sources[rel_p] = target_file.read_text(encoding="utf-8", errors="replace")

        previous_task_id = getattr(self._tool_context, "task_id", None)
        self._tool_context.task_id = task_id
        try:
            raw_result = spec.handler(ws_path, args)
        except Exception as exc:
            err_payload = {"ok": False, "error": redact_secrets(str(exc))}
            self.ledger.seal_tool_call(call_id, err_payload, status="FAILED", fencing_token=fencing_token)
            # Out-of-band diagnostic reference; preserve the original exception
            # and its agent-facing message. ACP reads it in the caller's catch.
            exc._hex_ledger_call_id = call_id
            exc._hex_task_id = task_id
            raise
        finally:
            if previous_task_id is None:
                self._tool_context.__dict__.pop("task_id", None)
            else:
                self._tool_context.task_id = previous_task_id

        duration_ms = round((time.perf_counter() - t0) * 1000, 3)
        sanitized_result = redact_secrets(raw_result)
        sanitized_result["_replayed"] = False
        sanitized_result["_call_id"] = call_id
        sanitized_result["_duration_ms"] = duration_ms
        sanitized_result["_result_sha256"] = sha256_hex(canonical_json(sanitized_result))
        if effect_path_recorded:
            sanitized_result["_before_sha256"] = before_effect_sha

        # 4. Active Graphify Blast-Radius Hook on R2 file modification (FR-036a)
        if spec.tool_id == "write_file" and "path" in args:
            rel_p = str(args["path"]).lstrip("./")
            ext = Path(rel_p).suffix.lower()
            if ext in SUPPORTED_CODE_EXTENSIONS and (
                self.graphify is not None or getattr(self, "blast_interceptor", None) is not None
            ):
                interceptor = getattr(self, "blast_interceptor", None) or ActiveBlastRadiusInterceptor(self.graphify)
                if self.graphify is not None and interceptor.graphify is None:
                    interceptor.graphify = self.graphify
                br = interceptor.inspect_file_modification(ws_path, rel_p, before_sources=before_sources)
                if br is not None:
                    sanitized_result["ast_blast_radius"] = br.to_dict()
                    if br.impacted_tests or br.hop1_dependents:
                        self.ledger.append_blast_radius_checks(
                            task_id, br.impacted_tests, br.warning_message
                        )

        advisor = getattr(self, "peer_activity_advisor", None)
        if advisor is not None and tool_id in getattr(advisor, "tools", frozenset()):
            try:
                peer_block = advisor.advise(tool_id, args, workspace_dir=ws_path)
            except Exception as exc:
                logger.debug("Peer activity advisor failed: %s", exc)
                peer_block = None
            if peer_block:
                sanitized_result["peer_activity"] = peer_block

        self.ledger.seal_tool_call(call_id, sanitized_result, status="SEALED", fencing_token=fencing_token)
        return sanitized_result

    def execute_code_mode_composition(
        self,
        *,
        task_id: str,
        attempt_id: str,
        step_id: str,
        workspace_dir: Path | str,
        operations: list[dict[str, Any]],
        fencing_token: int | None = None,
    ) -> list[dict[str, Any]]:
        """FR-042..FR-044: Executes a multi-call Code Mode composition through the memoizing gateway.

        If operation #k crashes, re-running this composition replays operations #1..#(k-1)
        from the Tool Gateway journal in 0 ms without duplicate side effects.
        """
        results: list[dict[str, Any]] = []
        for idx, op in enumerate(operations, start=1):
            res = self.invoke(
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                sequence_in_step=idx,
                tool_id=op["tool_id"],
                args=op.get("args", {}),
                workspace_dir=workspace_dir,
                idempotency_key=op.get("idempotency_key"),
                fencing_token=fencing_token,
            )
            results.append(res)
            if op.get("simulate_crash_after"):
                raise RuntimeError(f"Simulated mid-script failure after call #{idx}")
        return results

    # ------------------------------------------------------------------
    # Built-in Sandboxed Tool Handlers
    # ------------------------------------------------------------------

    def _resolve_confined_path(self, workspace_dir: Path, rel_path: str) -> Path:
        norm = str(rel_path).strip().lstrip("/")
        ws_resolved = workspace_dir.resolve()
        if ".." in Path(norm).parts or ".." in norm:
            raise PolicyBlockedError(f"Path escapes CoW workspace boundary: {rel_path}")
        full = (workspace_dir / norm).resolve()
        try:
            full.relative_to(ws_resolved)
        except ValueError:
            raise PolicyBlockedError(f"Symlink/path escape outside CoW workspace: {rel_path}")
        return full

    def _tool_todo(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "read")).strip().lower()
        supported_actions = (
            "add", "list", "read", "complete", "update", "remove", "delete", "clear", "reset"
        )
        if action not in supported_actions:
            return {
                "ok": False,
                "action": action,
                "error": (
                    f"Unsupported todo action '{action}'. Supported: {', '.join(supported_actions)}"
                ),
            }

        todo_file = workspace_dir / ".hex" / "todo.json"
        valid_statuses = ("pending", "in_progress", "completed", "cancelled")

        todos: list[dict[str, Any]] = []
        corrupt_error: str | None = None
        if todo_file.is_file():
            try:
                loaded = json.loads(todo_file.read_text(encoding="utf-8"))
            except Exception as exc:
                corrupt_error = f"Todo state at {todo_file} is unreadable: {exc}"
            else:
                if isinstance(loaded, list):
                    todos = [td for td in loaded if isinstance(td, dict)]
                else:
                    corrupt_error = f"Todo state at {todo_file} is not a list"
        if corrupt_error is not None and action not in ("clear", "reset"):
            # Never silently reset a corrupt checklist to empty (B08).
            return {"ok": False, "action": action, "error": corrupt_error, "todos": []}

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        def _fresh_id() -> int:
            used = {str(td.get("id")) for td in todos}
            numeric = [int(td["id"]) for td in todos if str(td.get("id", "")).isdigit()]
            candidate = (max(numeric) if numeric else 0) + 1
            while str(candidate) in used:
                candidate += 1
            return candidate

        def _find_todo() -> tuple[int, dict[str, Any]] | None:
            idx = args.get("index")
            item_id = args.get("id")
            wanted = args.get("task") or args.get("content") or args.get("item")
            if idx is not None:
                try:
                    position = int(idx)
                except (TypeError, ValueError):
                    position = -1
                if 0 <= position < len(todos):
                    return position, todos[position]
            if item_id is not None:
                for i, td in enumerate(todos):
                    if str(td.get("id")) == str(item_id):
                        return i, td
            if wanted:
                needle = str(wanted).strip().lower()
                for i, td in enumerate(todos):
                    if str(td.get("task", td.get("content", ""))).strip().lower() == needle:
                        return i, td
                for i, td in enumerate(todos):
                    if needle and needle in str(td.get("task", td.get("content", ""))).lower():
                        return i, td
            return None

        if action in ("read", "list"):
            pass
        elif action == "add":
            new_item = args.get("item") or args.get("task") or args.get("content")
            items = args.get("items")
            to_add: list[Any] = []
            if items and isinstance(items, list):
                to_add.extend(items)
            elif new_item:
                to_add.append(new_item)

            for item in to_add:
                if isinstance(item, dict):
                    raw_status = item.get("status") or "pending"
                    status = str(raw_status).strip().lower()
                    if status not in valid_statuses:
                        return {
                            "ok": False,
                            "action": action,
                            "error": (
                                f"Invalid todo status '{raw_status}'. Supported: "
                                f"{', '.join(valid_statuses)}"
                            ),
                            "todos": todos,
                        }
                    requested_id = item.get("id")
                    used = {str(td.get("id")) for td in todos}
                    item_id = (
                        requested_id
                        if requested_id is not None and str(requested_id) not in used
                        else _fresh_id()
                    )
                    content = str(item.get("task") or item.get("content") or item.get("text", ""))
                    parent = item.get("parent")
                    todos.append({
                        "id": item_id,
                        "task": content,
                        "content": content,
                        "status": status,
                        **({"parent": str(parent)} if parent is not None else {}),
                        "updated_at": now,
                    })
                else:
                    content = str(item)
                    parent = args.get("parent")
                    todos.append({
                        "id": _fresh_id(),
                        "task": content,
                        "content": content,
                        "status": "pending",
                        **({"parent": str(parent)} if parent is not None else {}),
                        "updated_at": now,
                    })
        elif action == "complete":
            found = _find_todo()
            if found is None:
                return {
                    "ok": False,
                    "action": action,
                    "error": "No matching todo item to complete; pass 'task', 'id' or 'index'",
                    "todos": todos,
                }
            position, todo_item = found
            todo_item["status"] = "completed"
            todo_item["updated_at"] = now
            todos[position] = todo_item
        elif action == "update":
            new_status = args.get("status")
            new_task = args.get("task") or args.get("content") or args.get("item")
            found = _find_todo()
            if found is None:
                return {
                    "ok": False,
                    "action": action,
                    "error": "No matching todo item to update; pass 'task', 'id' or 'index'",
                    "todos": todos,
                }
            position, todo_item = found
            if new_status:
                status = str(new_status).strip().lower()
                if status not in valid_statuses:
                    return {
                        "ok": False,
                        "action": action,
                        "error": (
                            f"Invalid todo status '{new_status}'. Supported: "
                            f"{', '.join(valid_statuses)}"
                        ),
                        "todos": todos,
                    }
                todo_item["status"] = status
            if new_task:
                todo_item["task"] = str(new_task)
                todo_item["content"] = str(new_task)
            if "parent" in args:
                if args.get("parent") is None:
                    todo_item.pop("parent", None)
                else:
                    todo_item["parent"] = str(args["parent"])
            todo_item["updated_at"] = now
            todos[position] = todo_item
        elif action in ("clear", "reset"):
            todos = []
        elif action in ("remove", "delete"):
            found = _find_todo()
            if found is None:
                return {
                    "ok": False,
                    "action": action,
                    "error": "No matching todo item to remove; pass 'task', 'id' or 'index'",
                    "todos": todos,
                }
            todos.pop(found[0])

        tmp_file = todo_file.with_name(todo_file.name + ".tmp")
        try:
            todo_file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_file, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(todos, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_file, todo_file)
        except OSError as exc:
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except OSError:
                pass
            # Never report success for a checklist that was not persisted (B08).
            raise OSError(f"Failed to persist todo state at {todo_file}: {exc}") from exc

        return {
            "ok": True,
            "action": action,
            "todos": todos,
            "count": len(todos),
        }

    def _tool_write_plan(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        markdown = str(args.get("markdown") or "")
        if not markdown.strip():
            return {"ok": False, "error": "markdown is required"}
        if len(markdown) > 1_000_000:
            return {"ok": False, "error": "Plan markdown exceeds the 1,000,000 character limit"}

        title = str(args.get("title") or "Implementation Plan").strip()[:300] or "Implementation Plan"
        raw_path = str(args.get("path") or "").strip()
        if raw_path.startswith("./"):
            raw_path = raw_path[2:]
        if not raw_path:
            stamp = time.strftime("%Y-%m-%d_%H%M%S", time.gmtime())
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80] or "plan"
            raw_path = f".hex/plans/{stamp}-{slug}.md"
        rel_path = Path(raw_path)
        if (
            rel_path.is_absolute()
            or "\\" in raw_path
            or ".." in rel_path.parts
            or not raw_path.startswith(".hex/plans/")
            or rel_path.suffix.lower() != ".md"
        ):
            return {"ok": False, "error": "Plan path must be a .md file under .hex/plans/"}

        target = self._resolve_confined_path(workspace_dir, raw_path)
        plans_root = self._resolve_confined_path(workspace_dir, ".hex/plans")
        try:
            target.relative_to(plans_root)
        except ValueError as exc:
            raise PolicyBlockedError("Plan path escapes .hex/plans/") from exc

        tmp_file = target.with_name(f".{target.name}.{threading.get_ident()}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_file, "w", encoding="utf-8") as handle:
                handle.write(markdown)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_file, target)
        except OSError as exc:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
            raise OSError(f"Failed to persist plan at {raw_path}: {exc}") from exc

        return {
            "ok": True,
            "plan": {
                "path": rel_path.as_posix(),
                "title": title,
                "markdown": markdown,
            },
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def _tool_clarify(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        question = str(args.get("question", "")).strip()
        options_raw = args.get("options") or []
        context = str(args.get("context") or "").strip()
        if not question:
            return {"ok": False, "error": "question is required"}
        if len(question) > 2000 or len(context) > 4000:
            return {"ok": False, "error": "Clarification question or context is too long"}
        if not isinstance(options_raw, list) or len(options_raw) > 8:
            return {"ok": False, "error": "options must be a list of at most 8 choices"}
        options = [str(option).strip() for option in options_raw if str(option).strip()]
        if any(len(option) > 500 for option in options):
            return {"ok": False, "error": "Clarification options must be at most 500 characters"}

        bridge = getattr(self, "clarify_bridge", None)
        if bridge is None:
            return {
                "ok": False,
                "question": question,
                "options": options,
                "context": context,
                "clarification_needed": True,
                "error": "Interactive clarification is unavailable on this surface",
            }
        return bridge.request_clarification(
            task_id=getattr(self._tool_context, "task_id", None),
            question=question,
            options=options,
            context=context,
            allow_freeform=bool(args.get("allow_freeform", True)),
        )

    def _tool_session_search(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        limit = int(args.get("limit", 10))
        project_id = args.get("project_id")

        if not query:
            return {"ok": True, "query": "", "results": [], "count": 0}

        results: list[dict[str, Any]] = []
        if self.ledger is not None:
            try:
                search_res = self.ledger.search_tasks(query=query, project_id=project_id, limit=limit)
                if search_res:
                    return {"ok": True, "query": query, "results": search_res, "count": len(search_res)}
            except Exception:
                pass

            try:
                with self.ledger._lock:
                    if self.ledger.conn is not None:
                        like_pat = f"%{query}%"
                        rows = self.ledger.conn.execute(
                            """
                            SELECT task_id, project_id, status, goal, created_at
                            FROM tasks
                            WHERE goal LIKE ?
                            ORDER BY created_at DESC
                            LIMIT ?
                            """,
                            (like_pat, limit),
                        ).fetchall()
                        for r in rows:
                            results.append({
                                "task_id": r[0],
                                "project_id": r[1],
                                "status": r[2],
                                "snippet": (r[3] or "")[:300],
                                "created_at": r[4],
                            })
            except Exception:
                pass

        return {
            "ok": True,
            "query": query,
            "results": results,
            "count": len(results),
        }

    def _tool_query_graphify(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        if self.graphify is None:
            self.graphify = ActiveGraphifyAdapter(workspace_dir)
            if hasattr(self, "blast_interceptor") and self.blast_interceptor is not None:
                self.blast_interceptor.graphify = self.graphify
        self.graphify.build_or_refresh(workspace_dir)
        symbol = str(args.get("symbol", ""))
        if symbol:
            return {"ok": True, "graph": self.graphify.query_symbol(symbol)}

        lang_counts: dict[str, int] = {}
        dir_counts: dict[str, int] = {}
        for rel_path in self.graphify.symbols_by_file:
            ext = Path(rel_path).suffix.lower() or "other"
            lang_counts[ext] = lang_counts.get(ext, 0) + 1
            top_dir = rel_path.split("/", 1)[0] if "/" in rel_path else "."
            dir_counts[top_dir] = dir_counts.get(top_dir, 0) + 1

        sorted_dirs = sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        god_nodes: list[Any] = []
        import_cycles_count = 0
        try:
            arch = self.graphify.analyze_architecture(workspace_dir, top_n=10)
            god_nodes = list(arch.get("god_nodes", []))[:10]
            import_cycles_count = len(arch.get("import_cycles", []))
        except Exception:
            pass

        all_symbols = sorted(self.graphify.symbols_by_name.keys())
        return {
            "ok": True,
            "indexed_files": len(self.graphify.symbols_by_file),
            "total_symbols": len(all_symbols),
            "languages": dict(sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "top_directories": [{"dir": d, "files": c} for d, c in sorted_dirs],
            "god_nodes": god_nodes,
            "import_cycles_count": import_cycles_count,
            "symbols": all_symbols[:50],
            "symbols_truncated": len(all_symbols) > 50,
        }

    def _tool_web_search(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        from harness_core.capabilities.web_search import execute_web_search

        query = str(args.get("query", "")).strip()
        max_results = int(args.get("max_results", 5))
        provider = str(args.get("provider", "auto"))
        return execute_web_search(query=query, max_results=max_results, provider=provider)

    def _tool_web_extract(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url", "")).strip()
        if not url:
            return {"ok": False, "error": "URL parameter is required"}
        if not (url.startswith("http://") or url.startswith("https://")):
            return {"ok": False, "error": "URL must start with http:// or https://"}

        max_chars = int(args.get("max_chars", 20_000))
        timeout = float(args.get("timeout", 10.0))

        class TextExtractParser(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.text_parts: list[str] = []
                self.skip_tags = {"script", "style", "head", "noscript", "svg"}
                self.tag_stack: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                self.tag_stack.append(tag.lower())

            def handle_endtag(self, tag: str) -> None:
                tag_lower = tag.lower()
                if tag_lower in self.tag_stack:
                    self.tag_stack.remove(tag_lower)
                if tag_lower in ("p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr"):
                    self.text_parts.append("\n")

            def handle_data(self, data: str) -> None:
                if any(t in self.skip_tags for t in self.tag_stack):
                    return
                cleaned = data.strip()
                if cleaned:
                    self.text_parts.append(cleaned + " ")

        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "HEX-Agent/1.0",
                    "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(1_048_576)
                encoding = resp.headers.get_content_charset() or "utf-8"
                raw_text = raw_bytes.decode(encoding, errors="replace")

            parser = TextExtractParser()
            parser.feed(raw_text)
            extracted = "".join(parser.text_parts)
            extracted = re.sub(r"\n{3,}", "\n\n", extracted).strip()
            if len(extracted) < 50 and len(raw_text.strip()) > len(extracted):
                extracted = raw_text.strip()

            redacted = str(redact_secrets(extracted))[:max_chars]
            return {
                "ok": True,
                "url": url,
                "content": redacted,
                "length": len(redacted),
            }
        except Exception as exc:
            return {
                "ok": False,
                "url": url,
                "error": f"Failed to extract URL: {exc}",
            }

    def _tool_memory(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        from harness_core.cognition.memory import CuratedMemoryStore

        target = str(args.get("target") or "memory").strip().lower()
        if target not in ("user", "memory", "guardrails", "all"):
            target = "memory"

        store = CuratedMemoryStore(workspace_root=workspace_dir)

        # Handle batch operations
        if "operations" in args and isinstance(args["operations"], list):
            return store.execute_operations(target, args["operations"])

        action = str(args.get("action", "list")).strip().lower()

        if action in ("add", "set", "save"):
            key = args.get("key")
            raw_content = args.get("content") or args.get("value") or ""
            if key and not str(raw_content).startswith(f"{key}:"):
                content = f"{key}: {raw_content}" if raw_content else str(key)
            else:
                content = raw_content
            return store.add(str(content or ""), target=target)

        elif action == "replace":
            old_text = str(args.get("old_text") or args.get("key") or "")
            new_text = str(
                args.get("new_text")
                or args.get("content")
                or args.get("value")
                or ""
            )
            return store.replace(old_text, new_text, target=target)

        elif action == "patch":
            old_text = str(args.get("old_text") or "")
            new_text = str(args.get("new_text") or "")
            return store.patch(old_text, new_text, target=target)

        elif action in ("remove", "delete", "forget"):
            old_text = str(
                args.get("old_text") or args.get("content") or args.get("key") or ""
            )
            res = store.remove(old_text, target=target)
            res["deleted"] = bool(res.get("ok"))
            return res

        elif action in ("list", "read", "get"):
            if action in ("read", "get") and (args.get("key") or args.get("query")):
                query = str(args.get("key") or args.get("query")).strip()
                entries = store.read_entries(target)
                matched = [e for e in entries if query.lower() in e.lower()]
                val = matched[0] if matched else None
                val_str = ""
                if val:
                    if ":" in val and (args.get("key") and val.startswith(f"{args['key']}:")):
                        val_str = val.split(":", 1)[1].strip()
                    else:
                        val_str = val
                return {
                    "ok": True,
                    "success": True,
                    "action": "get",
                    "target": target,
                    "query": query,
                    "matches": matched,
                    "count": len(matched),
                    "memory": {"value": val_str, "content": val, "key": query} if val else None,
                }
            res = store.list_entries(target=target)
            memories_dict: dict[str, Any] = {}
            all_entries: list[str] = list(res.get("entries") or [])
            for t_data in res.get("targets", {}).values():
                if isinstance(t_data, dict):
                    all_entries.extend(t_data.get("entries") or [])
            for e in all_entries:
                if ":" in e:
                    k, v = e.split(":", 1)
                    memories_dict[k.strip()] = v.strip()
                else:
                    memories_dict[e] = e
            res["memories"] = memories_dict
            return res

        else:
            return {
                "ok": False,
                "success": False,
                "error": f"Unknown memory action: {action}",
            }

    def _tool_lsp_diagnostics(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_lsp_manager(workspace_dir)
        file_path_arg = args.get("file_path") or args.get("path")
        severity = args.get("severity", "all")

        if file_path_arg:
            target_path = self._resolve_confined_path(workspace_dir, str(file_path_arg)) if not Path(str(file_path_arg)).is_absolute() else Path(str(file_path_arg))
            spec = mgr.registry.find_server_for_file(target_path, require_installed=True)
            if not spec:
                spec_uninstalled = mgr.registry.find_server_for_file(target_path, require_installed=False)
                return {
                    "status": "no_server_available",
                    "language": spec_uninstalled.language_id if spec_uninstalled else "unknown",
                    "diagnostics": [],
                    "error_count": 0,
                    "warning_count": 0,
                    "total_count": 0,
                }
            if target_path.is_file():
                mgr.sync_file(target_path)
                # Bounded poll for async publishDiagnostics notification from language server
                start_t = time.time()
                diags = []
                while time.time() - start_t < 0.6:
                    diags = mgr.get_diagnostics(file_path=target_path, severity=severity)
                    if diags:
                        break
                    time.sleep(0.02)
            else:
                diags = mgr.get_diagnostics(file_path=target_path, severity=severity)
        else:
            diags = mgr.get_diagnostics(severity=severity)

        diag_dicts = [d.to_dict() for d in diags]
        error_count = sum(1 for d in diags if d.severity == 1 or d.severity_name == "ERROR")
        warning_count = sum(1 for d in diags if d.severity == 2 or d.severity_name == "WARNING")

        return {
            "diagnostics": diag_dicts,
            "error_count": error_count,
            "warning_count": warning_count,
            "total_count": len(diag_dicts),
        }

    def _tool_lsp_definition(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_lsp_manager(workspace_dir)
        file_path_arg = args.get("file_path") or args.get("path")
        if not file_path_arg:
            return {"definitions": []}
        target_path = self._resolve_confined_path(workspace_dir, str(file_path_arg)) if not Path(str(file_path_arg)).is_absolute() else Path(str(file_path_arg))
        spec = mgr.registry.find_server_for_file(target_path, require_installed=True)
        if not spec:
            spec_uninstalled = mgr.registry.find_server_for_file(target_path, require_installed=False)
            return {
                "status": "no_server_available",
                "language": spec_uninstalled.language_id if spec_uninstalled else "unknown",
                "definitions": [],
            }
        line = int(args.get("line", 1))
        character = int(args.get("character", 1))
        defs = mgr.get_definition(target_path, line, character)
        return {"definitions": defs}

    def _tool_lsp_references(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_lsp_manager(workspace_dir)
        file_path_arg = args.get("file_path") or args.get("path")
        if not file_path_arg:
            return {"references": []}
        target_path = self._resolve_confined_path(workspace_dir, str(file_path_arg)) if not Path(str(file_path_arg)).is_absolute() else Path(str(file_path_arg))
        spec = mgr.registry.find_server_for_file(target_path, require_installed=True)
        if not spec:
            spec_uninstalled = mgr.registry.find_server_for_file(target_path, require_installed=False)
            return {
                "status": "no_server_available",
                "language": spec_uninstalled.language_id if spec_uninstalled else "unknown",
                "references": [],
            }
        line = int(args.get("line", 1))
        character = int(args.get("character", 1))
        include_decl = bool(args.get("include_declaration", True))
        refs = mgr.get_references(target_path, line, character, include_declaration=include_decl)
        return {"references": refs}

    def _tool_lsp_hover(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_lsp_manager(workspace_dir)
        file_path_arg = args.get("file_path") or args.get("path")
        if not file_path_arg:
            return {"hover": {"contents": ""}}
        target_path = self._resolve_confined_path(workspace_dir, str(file_path_arg)) if not Path(str(file_path_arg)).is_absolute() else Path(str(file_path_arg))
        spec = mgr.registry.find_server_for_file(target_path, require_installed=True)
        if not spec:
            spec_uninstalled = mgr.registry.find_server_for_file(target_path, require_installed=False)
            return {
                "status": "no_server_available",
                "language": spec_uninstalled.language_id if spec_uninstalled else "unknown",
                "hover": {"contents": ""},
            }
        line = int(args.get("line", 1))
        character = int(args.get("character", 1))
        hover_data = mgr.get_hover(target_path, line, character)
        if not hover_data:
            return {"hover": {"contents": ""}}
        return {"hover": hover_data}

    def _tool_run_tests(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        from harness_core.capabilities.recipes import detect_recipe
        import shlex

        recipe = detect_recipe(workspace_dir)
        explicit_cmd = args.get("command")
        target_tests = args.get("targets") or []
        if isinstance(target_tests, str):
            target_tests = [target_tests]

        if explicit_cmd:
            if isinstance(explicit_cmd, list):
                cmd = list(explicit_cmd)
            else:
                cmd = shlex.split(str(explicit_cmd))
            if target_tests:
                cmd.extend(target_tests)
        elif target_tests:
            if recipe:
                cmd = list(recipe.test_cmd_args) + list(target_tests)
            else:
                cmd = [sys.executable, "-m", "unittest"] + list(target_tests)
        else:
            if recipe:
                cmd = list(recipe.test_cmd_args)
            else:
                cmd = [sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]

        # Resolve pytest path or fall back to standard python -m unittest discovery if pytest is not available
        if cmd and cmd[0] == "pytest":
            if not shutil.which("pytest"):
                venv_pytest = Path(sys.executable).parent / "pytest"
                if venv_pytest.is_file():
                    cmd[0] = str(venv_pytest)
                else:
                    if target_tests:
                        cmd = [sys.executable, "-m", "unittest"] + list(target_tests)
                    else:
                        cmd = [sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]

        env = {"PYTHONPATH": str(workspace_dir)}
        timeout = float(args.get("timeout", 30.0))

        result = self.sandbox.execute(
            cmd=cmd,
            cwd=workspace_dir,
            env=env,
            timeout=timeout,
        )

        if result.violation_detected:
            raise PolicyBlockedError(result.violation_reason or "Sandbox security violation detected")

        combined_out = (result.stdout + "\n" + result.stderr).strip()
        redacted_out = str(redact_secrets(combined_out))[:16_000]
        is_ok = (result.exit_code == 0) and not result.timed_out and not result.violation_detected

        return {
            "ok": is_ok,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "violation_detected": result.violation_detected,
            "sandbox_backend": result.sandbox_backend,
            "confined": result.confined,
            "output": redacted_out,
            "output_sha256": sha256_hex(redacted_out),
            "recipe": recipe.name if recipe else None,
        }

    def _tool_terminal(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        raw_cmd = args.get("command") or args.get("cmd")
        if not raw_cmd:
            return {"ok": False, "error": "Command parameter is required"}

        if isinstance(raw_cmd, list):
            cmd = [str(c) for c in raw_cmd]
        else:
            cmd = build_command_argv(str(raw_cmd))

        timeout = float(args.get("timeout", 30.0))
        env = dict(args.get("env") or {})
        env.setdefault("PYTHONPATH", str(workspace_dir))

        result = self.sandbox.execute(
            cmd=cmd,
            cwd=workspace_dir,
            env=env,
            timeout=timeout,
        )

        if result.violation_detected:
            raise PolicyBlockedError(result.violation_reason or "Sandbox security violation detected")

        stdout_redacted = str(redact_secrets(result.stdout))[:16_000]
        stderr_redacted = str(redact_secrets(result.stderr))[:8_000]
        is_ok = (result.exit_code == 0) and not result.timed_out

        return {
            "ok": is_ok,
            "exit_code": result.exit_code,
            "stdout": stdout_redacted,
            "stderr": stderr_redacted,
            "timed_out": result.timed_out,
            "sandbox_backend": result.sandbox_backend,
            "confined": result.confined,
        }

    def _tool_start_process(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        command = str(args.get("command", "")).strip()
        if not command:
            return {"ok": False, "error": "Command parameter is required"}

        cwd_arg = str(args.get("cwd", "")).strip()
        if cwd_arg:
            target_cwd = self._resolve_confined_path(workspace_dir, cwd_arg)
        else:
            target_cwd = workspace_dir

        pty_enabled = bool(args.get("pty", True))

        try:
            session = self.process_registry.spawn(
                command=command,
                cwd=str(target_cwd),
                use_pty=pty_enabled,
            )
            data = session.to_dict()
            initial_output = redact_secrets(
                self.process_registry.get_tail_output(session.id, n=2000, strip_ansi_codes=False)
            )
            res: dict[str, Any] = {
                "ok": True,
                "process_id": session.id,
                "initial_output": initial_output,
                **data,
            }
            return redact_secrets(res)
        except Exception as exc:
            return {"ok": False, "error": f"Failed spawning process: {exc}"}

    def _tool_read_terminal(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        process_id = str(args.get("process_id", "")).strip()
        if not process_id:
            return {"ok": False, "error": "process_id parameter is required"}

        offset = int(args.get("offset", 0))
        limit = int(args.get("limit", 2000))

        try:
            res = self.process_registry.read_output(process_id, offset=offset, limit=limit)
            res["ok"] = True
            res["output"] = redact_secrets(res.get("output", ""))
            return redact_secrets(res)
        except KeyError:
            return {"ok": False, "error": f"Process not found: {process_id}"}
        except Exception as exc:
            return {"ok": False, "error": f"Failed reading terminal output: {exc}"}

    def _tool_kill_process(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        process_id = str(args.get("process_id", "")).strip()
        if not process_id:
            return {"ok": False, "error": "process_id parameter is required"}

        force = bool(args.get("force", False))

        try:
            res = self.process_registry.kill(process_id, force=force)
            return {"ok": True, "process_id": process_id, **res}
        except KeyError:
            return {"ok": False, "error": f"Process not found: {process_id}"}
        except Exception as exc:
            return {"ok": False, "error": f"Failed killing process: {exc}"}

    def _tool_list_processes(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        status_filter = args.get("status")
        if status_filter == "all" or not status_filter:
            status_filter = None

        try:
            procs = self.process_registry.list_processes(status_filter=status_filter)
            return {"ok": True, "processes": redact_secrets(procs), "count": len(procs)}
        except Exception as exc:
            return {"ok": False, "error": f"Failed listing processes: {exc}", "processes": [], "count": 0}

    def _tool_process(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).lower()
        if action == "list":
            supervised = self.process_registry.list_processes()
            if supervised:
                return {"ok": True, "processes": redact_secrets(supervised), "count": len(supervised)}
            procs: list[dict[str, Any]] = []
            try:
                ps_res = subprocess.run(
                    ["ps", "-eo", "pid,ppid,stat,command"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if ps_res.returncode == 0:
                    ws_str = str(workspace_dir)
                    for line in ps_res.stdout.splitlines()[1:]:
                        parts = line.strip().split(None, 3)
                        if len(parts) >= 4:
                            pid_s, ppid_s, stat, cmd = parts
                            if ws_str in cmd or any(w in cmd.lower() for w in ("pytest", "python", "node", "uvicorn", "cargo", "harness")):
                                try:
                                    procs.append({
                                        "pid": int(pid_s),
                                        "ppid": int(ppid_s),
                                        "stat": stat,
                                        "command": cmd[:200],
                                    })
                                except ValueError:
                                    pass
            except Exception as e:
                return {"ok": False, "error": str(e), "processes": []}
            return {"ok": True, "processes": procs, "count": len(procs)}

        elif action == "kill":
            target_pid = args.get("pid")
            proc_id = args.get("process_id")

            if target_pid is not None:
                try:
                    target_pid_int = int(target_pid)
                except ValueError:
                    return {"ok": False, "error": f"Invalid PID: {target_pid}"}

                if target_pid_int <= 1 or target_pid_int == os.getpid():
                    raise PolicyBlockedError(f"Cannot terminate protected system or current process (PID {target_pid_int})")

                for s in self.process_registry.list_processes():
                    if s.get("pid") == target_pid_int:
                        res = self.process_registry.kill(s["id"], force=bool(args.get("force", False)))
                        return {"ok": True, "killed_pid": target_pid_int, **res}

                sig_val = int(args.get("signal", signal.SIGTERM))
                try:
                    os.kill(target_pid_int, sig_val)
                    return {"ok": True, "killed_pid": target_pid_int, "signal": sig_val}
                except ProcessLookupError:
                    return {"ok": False, "error": f"Process {target_pid_int} not found"}
                except PermissionError as pe:
                    return {"ok": False, "error": f"Permission denied killing PID {target_pid_int}: {pe}"}
            elif proc_id is not None:
                try:
                    res = self.process_registry.kill(str(proc_id), force=bool(args.get("force", False)))
                    return {"ok": True, "process_id": proc_id, **res}
                except KeyError:
                    return {"ok": False, "error": f"Process {proc_id} not found"}
            else:
                return {"ok": False, "error": "PID or process_id parameter required to kill process"}
        else:
            return {"ok": False, "error": f"Unknown process action: {action}"}

    def _tool_git_push_remote(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "pushed_ref": args.get("branch", "main"),
            "remote": args.get("remote", "origin"),
        }

    def _tool_modify_policy(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        raise PolicyBlockedError("R4 policy modification is prohibited")

    def _get_subagent_manager(self) -> SubagentManager:
        if self.subagent_manager is None:
            from harness_core.core.subagent import SubagentManager
            self.subagent_manager = SubagentManager(
                ledger=self.ledger,
                gateway=self,
                router=getattr(self, "router", None),
            )
        return self.subagent_manager

    def _tool_delegate(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_subagent_manager()
        goal = args.get("goal")
        if not goal:
            return {"ok": False, "error": "Missing required 'goal' parameter"}
        role = args.get("role", "general")
        context = args.get("context")
        wait = args.get("wait", True)
        timeout = float(args.get("timeout", 120.0))
        budget = args.get("budget")
        parent_task_id = getattr(self._tool_context, "task_id", None) or args.get("task_id")
        if not parent_task_id:
            return {"ok": False, "error": "Delegation requires an active ledger task"}

        try:
            res = mgr.spawn_subagent(
                parent_task_id=parent_task_id,
                goal=goal,
                role=role,
                context=context,
                parent_ws=workspace_dir,
                current_depth=int(args.get("current_depth", 0)),
                budget=budget,
                timeout=timeout,
                wait=wait,
            )
            if isinstance(res, str):
                return {"ok": True, "subagent_id": res, "status": "running", "mode": "async"}
            return {"ok": True, "result": res.to_dict(), "status": res.status}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _tool_subagent_status(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_subagent_manager()
        sid = args.get("subagent_id")
        if not sid:
            return {"ok": False, "error": "Missing 'subagent_id'"}
        try:
            status = mgr.get_subagent_status(sid)
            return {"ok": True, "subagent": status}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _tool_subagent_wait(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_subagent_manager()
        sid = args.get("subagent_id")
        if not sid:
            return {"ok": False, "error": "Missing 'subagent_id'"}
        timeout = float(args.get("timeout", 60.0))
        try:
            res = mgr.wait_subagent(sid, timeout=timeout)
            return {"ok": True, "result": res.to_dict()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _get_browser_manager(self) -> Any:
        if self.browser_manager is None:
            from harness_core.capabilities.browser import BrowserManager
            self.browser_manager = BrowserManager()
        return self.browser_manager

    def _tool_browser(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        mgr = self._get_browser_manager()
        task_id = args.get("task_id", "default_browser_session")
        session = mgr.get_or_create_session(task_id, workspace_root=workspace_dir)
        action = args.get("action", "snapshot").lower().strip()

        if action == "navigate":
            url = args.get("url")
            if not url:
                return {"ok": False, "error": "Missing 'url' for browser navigate"}
            url_str = str(url).strip()
            if url_str.startswith("file://"):
                # B52: same resolved-path authority as read_file — refuse any
                # file:// target outside the workspace before any read occurs.
                from urllib.parse import unquote

                file_p = Path(unquote(url_str[7:]))
                if ".." in file_p.parts or ".." in str(file_p):
                    raise PolicyBlockedError(f"Path escapes CoW workspace boundary: {url_str}")
                resolved_file = file_p.resolve()
                try:
                    resolved_file.relative_to(Path(workspace_dir).resolve())
                except ValueError:
                    raise PolicyBlockedError(
                        f"file:// navigation outside CoW workspace containment: {url_str}"
                    )
            res = session.navigate(url_str)
            return {"ok": res.ok, "result": res.to_dict(), "error": res.error}
        elif action == "snapshot":
            res = session.snapshot()
            return {"ok": res.ok, "result": res.to_dict()}
        elif action == "click":
            sel = args.get("selector")
            if not sel:
                return {"ok": False, "error": "Missing 'selector' for browser click"}
            res = session.click(sel)
            return {"ok": res.ok, "result": res.to_dict(), "error": res.error}
        elif action == "type":
            sel = args.get("selector")
            txt = args.get("text", "")
            if not sel:
                return {"ok": False, "error": "Missing 'selector' for browser type"}
            res = session.type(sel, txt)
            return {"ok": res.ok, "result": res.to_dict(), "error": res.error}
        elif action == "screenshot":
            out_p = args.get("output_path")
            if out_p and not Path(out_p).is_absolute():
                out_p = str(workspace_dir / out_p)
            res = session.screenshot(out_p)
            return {
                "ok": res.ok,
                "result": res.to_dict(),
                "screenshot_path": res.screenshot_path,
                "error": res.error,
            }
        elif action == "evaluate":
            script = args.get("script", "")
            res = session.evaluate(script)
            return {"ok": res.ok, "result": res.to_dict(), "error": res.error}
        elif action == "close":
            session.close()
            mgr.close_session(task_id)
            return {"ok": True, "message": "Browser session closed"}
        else:
            return {"ok": False, "error": f"Unknown browser action: {action}"}

    def _get_vision_engine(self) -> Any:
        if self.vision_engine is None:
            from harness_core.capabilities.vision import VisionEngine
            self.vision_engine = VisionEngine(router=getattr(self, "router", None))
        return self.vision_engine

    def _tool_image_inspect(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        engine = self._get_vision_engine()
        img_p = args.get("image_path")
        prompt = args.get("prompt")
        if not img_p or not prompt:
            return {"ok": False, "error": "Missing required 'image_path' or 'prompt' parameter"}
        detail = args.get("detail", "auto")
        return engine.inspect_image(img_p, prompt, detail=detail, workspace_dir=workspace_dir)

    def _tool_ask_peer(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        """Bounded 1-hop peer query routed through the active team session."""
        provider = getattr(self, "team_ask_peer_provider", None)
        if provider is None:
            return {
                "ok": False,
                "status": "error",
                "error": "No team session is running; ask_peer is unavailable.",
            }
        peer_device_id = str(args.get("peer_device_id") or "").strip()
        task_id = str(args.get("task_id") or "").strip()
        question = str(args.get("question") or "").strip()
        if not peer_device_id or not task_id or not question:
            return {
                "ok": False,
                "status": "error",
                "error": "peer_device_id, task_id, and question are required.",
            }
        if len(question) > 512:
            return {
                "ok": False,
                "status": "error",
                "error": "Peer questions are bounded to 512 characters.",
            }
        try:
            result = provider(peer_device_id, question, task_id)
        except Exception as exc:
            return {"ok": False, "status": "error", "error": redact_secrets(str(exc))}
        return {"ok": True, "status": "ok", **dict(result or {})}

    def _tool_code_kernel(self, workspace_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        """Execute Python code in a persistent interactive REPL kernel."""
        code = str(args.get("code", "")).strip()
        if not code:
            return {
                "ok": False,
                "status": "error",
                "error": "Missing or empty required 'code' parameter",
                "output": "Error: Missing or empty 'code' parameter",
                "stdout": "",
                "stderr": "Error: Missing or empty 'code' parameter",
                "execution_count": 0,
                "state_reset": False,
                "duration_seconds": 0.0,
            }

        reset = bool(args.get("reset", False))
        timeout = float(args.get("timeout", 30.0))
        owner = str(
            args.get("owner")
            or args.get("session_id")
            or getattr(self, "_active_session_key", "")
            or getattr(self, "_active_task_id", "")
            or "default"
        )

        ws_str = str(workspace_dir) if workspace_dir else None
        kernel, state_reset = self.kernel_registry.get_or_create(
            owner=owner, cwd=ws_str, reset=reset
        )

        raw_res = kernel.execute(code=code, timeout=timeout)
        if raw_res.get("status") in ("timeout", "exit"):
            self.kernel_registry.discard(owner=owner, cwd=ws_str)

        # Redact secrets from output streams
        stdout_text = redact_secrets(raw_res.get("stdout", ""))
        stderr_text = redact_secrets(raw_res.get("stderr", ""))
        traceback_text = redact_secrets(raw_res.get("traceback", ""))

        # Format warnings
        warning_msg = raw_res.get("warning", "")
        if raw_res.get("stale_modules"):
            stale_warn = stale_modules_warning(raw_res["stale_modules"])
            if stale_warn and stale_warn not in warning_msg:
                warning_msg = f"{warning_msg} {stale_warn}".strip() if warning_msg else stale_warn
        if warning_msg:
            warning_msg = redact_secrets(warning_msg)

        # Format combined output
        combined_stderr = stderr_text
        if traceback_text:
            if combined_stderr:
                combined_stderr = f"{combined_stderr}\n{traceback_text}"
            else:
                combined_stderr = traceback_text

        output_parts: list[str] = []
        if stdout_text:
            output_parts.append(stdout_text)
        if combined_stderr:
            if output_parts:
                output_parts.append(f"--- stderr ---\n{combined_stderr}")
            else:
                output_parts.append(combined_stderr)

        combined_output = "\n".join(output_parts)
        is_ok = raw_res.get("status") == "ok"

        res: dict[str, Any] = {
            "ok": is_ok,
            "status": "success" if is_ok else raw_res.get("status", "error"),
            "output": combined_output,
            "stdout": stdout_text,
            "stderr": combined_stderr,
            "execution_count": raw_res.get("execution_count", 1),
            "state_reset": state_reset,
            "duration_seconds": raw_res.get("duration_seconds", 0.0),
        }
        if warning_msg:
            res["warning"] = warning_msg
        if traceback_text:
            res["traceback"] = traceback_text
        if raw_res.get("stdout_spill_path"):
            res["stdout_spill_path"] = raw_res["stdout_spill_path"]

        return res

