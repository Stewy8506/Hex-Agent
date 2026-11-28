"""Turn-level planning prompt guidance and artifact conventions for HEX Plan mode."""

from __future__ import annotations

PLAN_WORKFLOW_INSTRUCTIONS: str = (
    "[Plan Mode Protocol — Strictly Read-Only Specification]\n"
    "- You are in PLAN MODE. Inspect the repository thoroughly using read-only tools "
    "(read_file, list_files, search_files, query_graphify, lsp_diagnostics, lsp_definition, "
    "lsp_references, lsp_hover, session_search) and web/research tools before designing.\n"
    "- Mutating workspace tools (write_file, patch, terminal, process, run_tests, code_kernel, "
    "git_push_remote) are disabled and blocked by gateway policy.\n"
    "- If critical scope, architecture, or UX trade-offs are ambiguous, call clarify with concise "
    "options before locking the plan.\n"
    "- When decomposing multi-step implementation work, record concrete checklist steps using todo.\n"
    "- Write your verified specification to .hex/plans/ using write_plan (include exact file paths, "
    "symbol names, ordered phases, risks/trade-offs, and concrete verification commands).\n"
    "- In your reply, summarize the architectural approach, key files, trade-offs, and invite the "
    "operator to switch to Agent/Code mode (or click Implement Plan) to execute."
)


def build_plan_turn_directive(goal: str = "") -> str:
    """Build turn-scoped planning guidance without altering the base system identity."""
    clean = str(goal or "").strip()
    if not clean:
        return PLAN_WORKFLOW_INSTRUCTIONS
    return f"{PLAN_WORKFLOW_INSTRUCTIONS}\n\n[Planning Objective]\n{clean}"
