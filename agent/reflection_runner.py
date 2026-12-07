"""Reflection, skill verification, compiler preflight, and lifecycle maintenance helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from harness_core.core.models import TaskSubmitRequest, normalize_task_mode
from harness_core.skills.executor import SecurityError, SkillExecutionEngine
from harness_core.vendor_paths import get_harness2_dir

from harness2.core.library import Library, domain_dir, has_experience  # type: ignore[import-not-found]
from harness2.substrate.opencode import OPENCODE_SURFACE  # type: ignore[import-not-found]
from .history_window import _promotion_target_for

class ReflectionMixin:
    def get_domain_library(self, domain: str = "general") -> Library:
        """Retrieve or lazily create a cached harness2 Library instance for the specified domain."""
        norm_domain = (domain or "general").strip() or "general"
        if norm_domain not in self._domain_libraries:
            self._domain_libraries[norm_domain] = Library(
                root=self.library_root,
                domain=norm_domain,
                surface=OPENCODE_SURFACE,
            )
        return self._domain_libraries[norm_domain]

    def record_task_experience(
        self,
        task_id: str,
        domain: str = "general",
        tree: dict[str, str] | None = None,
        *,
        experience: dict[str, str],
        why: str = "",
        label: str = "",
        run_id: str = "",
    ) -> Path | None:
        """Records structured post-task experience into the domain's harness2 Library.

        Validates experience structure ('cue', 'lesson', 'evidence') and writes
        the adopted tree and EXPERIENCE.md, rebuilding INDEX.md.
        """
        if not has_experience(experience):
            logger.warning(
                "Invalid or incomplete experience payload for task %s in domain %s: %s",
                task_id,
                domain,
                experience,
            )
            return None

        if tree is None:
            # Assemble active harness tree representing current configuration
            tree = {
                "systemprompt.md": "# Autonomous Agent System Prompt\nOperating under HEX Agent.\n",
                "guardrails.md": "# Guardrails\nEnforce safe tool execution and default-deny policy.\n",
                "LongTermMEMORY.md": "# Long-Term Memory\n",
                "tool_descriptions/tool_guidance.md": "# Tool Descriptions\nGuidance on tool execution.\n",
            }
            # Scan skills in workspace or repository
            search_dirs: list[Path] = []
            if hasattr(self, "default_workspace") and self.default_workspace and Path(self.default_workspace).is_dir():
                search_dirs.append(Path(self.default_workspace))
            repo_skills = None
            for p in Path(__file__).resolve().parents:
                if (p / "skills").is_dir():
                    repo_skills = p / "skills"
                    break
            if repo_skills and repo_skills.is_dir():
                search_dirs.append(repo_skills.parent)

            for base_p in search_dirs:
                skills_dir = base_p / "skills"
                if skills_dir.is_dir():
                    for skill_file in sorted(skills_dir.rglob("SKILL.md")):
                        rel = f"skills/{skill_file.relative_to(skills_dir)}"
                        if rel not in tree:
                            try:
                                tree[rel] = skill_file.read_text(encoding="utf-8", errors="replace")
                            except Exception as exc:
                                logger.debug("Non-fatal orchestrator error: %s", exc)

        lib = self.get_domain_library(domain)
        entry_path = lib.add(
            task_id=task_id,
            harness=tree,
            why=why or f"Task {task_id} completed successfully.",
            label=label or task_id,
            run_id=run_id,
            experience=experience,
        )
        return entry_path

    def retrieve_domain_experience(self, domain: str = "general", max_entries: int = 5) -> str:
        """Retrieves and formats proven domain lessons from Google Research Harness² Library.

        Scans the domain-specific Library index and EXPERIENCE.md records, extracting
        cues, lessons, and evidence to inject into agent context. Returns empty string if none exist.
        """
        lib = self.get_domain_library(domain)
        if not lib.exists():
            return ""
        entries = lib.entries()
        if not entries:
            return ""

        # Read latest entries up to max_entries
        selected_entries = entries[-max_entries:] if len(entries) > max_entries else entries
        lesson_blocks: list[str] = []

        for tid in selected_entries:
            exp_file = lib.entry_dir(tid) / "EXPERIENCE.md"
            if not exp_file.is_file():
                continue
            content = exp_file.read_text(encoding="utf-8", errors="replace")
            cue = ""
            lesson = ""
            evidence = ""
            for line in content.splitlines():
                line_s = line.strip()
                if line_s.lower().startswith("- **cue**:"):
                    cue = line_s.split(":", 1)[1].strip()
                elif line_s.lower().startswith("- **lesson**:"):
                    lesson = line_s.split(":", 1)[1].strip()
                elif line_s.lower().startswith("- **evidence**:"):
                    evidence = line_s.split(":", 1)[1].strip()

            if cue or lesson or evidence:
                entry_lines = [
                    f"- **Cue**: {cue or 'N/A'}",
                    f"  **Lesson**: {lesson or 'N/A'}",
                    f"  **Evidence**: {evidence or 'N/A'}",
                ]
                lesson_blocks.append("\n".join(entry_lines))

        if not lesson_blocks:
            return ""

        header = (
            f"### Proven Domain Lessons (Google Research Harness² Library: {lib.domain})\n"
            "The following empirical lessons were learned and verified on past tasks in this domain:\n"
        )
        return header + "\n\n".join(lesson_blocks)

    def get_domain_experience_summary(self, domain: str = "general") -> dict[str, Any]:
        """Provides a structured summary of stored experiences in a domain for diagnostics and status."""
        lib = self.get_domain_library(domain)
        entries = lib.entries()
        return {
            "domain": lib.domain,
            "total_entries": len(entries),
            "entries": entries,
            "index_path": str(lib.index),
            "has_context": lib.context_dir() is not None,
        }

    def _handle_post_task_reflection(
        self,
        task_id: str,
        goal: str,
        workspace_root: Path | str,
        repair_attempts: int = 0,
        friction_info: dict[str, Any] | None = None,
        error_traces: list[str] | None = None,
        modified_files: list[str] | None = None,
        source_nodes: list[str] | None = None,
        final_patch: str = "",
    ) -> dict[str, Any]:
        """Handle post-task reflection gated by hardware profiling and auto_reflect policy."""
        ws = Path(workspace_root).resolve()
        from harness_core.config_loader import get_auto_reflect_policy, should_execute_background_reflection

        policy = get_auto_reflect_policy(workspace_root=ws)
        allowed, reason = should_execute_background_reflection(
            policy=policy,
            router=getattr(self, "router", None),
            is_idle=False,
        )

        if allowed:
            try:
                from harness_core.cognition.reflection import ReflectionSynthesizer

                synth = ReflectionSynthesizer(
                    router=getattr(self, "router", None),
                    workspace_root=ws,
                )
                lesson = synth.synthesize_lesson(
                    task_id=task_id,
                    goal=goal,
                    error_traces=error_traces or [],
                    final_patch=final_patch,
                    modified_files=modified_files or [],
                    source_nodes=source_nodes or [],
                    workspace_root=ws,
                )
                lessons_path = synth.append_to_lessons_md(lesson, workspace_root=ws)

                # Wire into MemoryLifecycleManager if available
                if hasattr(self, "memory") and self.memory:
                    lifecycle = getattr(self.memory, "lifecycle_mgr", None)
                    if lifecycle and hasattr(lifecycle, "record_reflection"):
                        lifecycle.record_reflection(
                            lesson.verified_solution,
                            source="LESSONS.md",
                            tags=[f"task:{task_id}"] + getattr(lesson, "source_nodes", []),
                        )
                    guardrails = getattr(self.memory, "guardrails_mgr", None)
                    if lesson.avoid_invariant and guardrails and hasattr(guardrails, "record_avoid_invariant"):
                        guardrails.record_avoid_invariant(lesson.avoid_invariant)

                if hasattr(self, "ledger") and self.ledger and hasattr(self.ledger, "record_event"):
                    try:
                        self.ledger.record_event(
                            task_id=task_id,
                            event_type="REFLECTION_SYNTHESIZED",
                            reason_code="LESSON_APPENDED",
                            payload={"lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)},
                        )
                    except Exception as exc:
                        logger.debug("Non-fatal orchestrator error: %s", exc)
                return {"status": "synthesized", "lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)}
            except Exception as e:
                logger.warning("Reflection synthesis failed: %s", e)
                return {"status": "error", "error": str(e)}

        # Suppressed by hardware gating or policy off/idle
        reflections_dir = ws / ".hex" / "reflections"
        reflections_dir.mkdir(parents=True, exist_ok=True)
        pending_file = reflections_dir / "pending_reflections.json"
        candidate = {
            "task_id": task_id,
            "goal": goal,
            "repair_attempts": repair_attempts,
            "suppression_reason": reason,
            "timestamp": time.time(),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "error_traces": error_traces or [],
            "modified_files": modified_files or [],
            "source_nodes": source_nodes or [],
            "friction_info": friction_info or {},
            "final_patch": final_patch or "",
            "retry_count": 0,
            "status": "pending",
        }
        try:
            from harness_core.cognition.memory import _file_lock

            with _file_lock(pending_file):
                existing: list[dict[str, Any]] = []
                if pending_file.is_file():
                    try:
                        data = json.loads(pending_file.read_text(encoding="utf-8"))
                        if isinstance(data, list):
                            existing = data
                    except Exception:
                        existing = []
                existing.append(candidate)
                tmp = pending_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
                tmp.replace(pending_file)
        except Exception as e:
            logger.warning("Failed to write pending reflection candidate: %s", e)

        if hasattr(self, "ledger") and self.ledger and hasattr(self.ledger, "record_event"):
            try:
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="REFLECTION_SUPPRESSED",
                    reason_code="HARDWARE_GATED",
                    payload={"reason": reason, "pending_file": str(pending_file)},
                )
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)
        return {"status": "suppressed", "reason": reason, "pending_file": str(pending_file)}

    def _run_compiler_preflight(self, attempt_ws: Path, modified_files: list[str]) -> dict[str, Any]:
        """Runs pre-flight compiler diagnostics on modified files to fail fast on syntax/type errors."""
        if not modified_files or self.lsp_manager is None:
            return {"passed": True, "error_count": 0, "errors": []}

        # Ensure manager's workspace_root matches attempt_ws
        if self.lsp_manager.workspace_root is None or self.lsp_manager.workspace_root != attempt_ws:
            self.lsp_manager.workspace_root = Path(attempt_ws).resolve()

        resolved_files: list[Path] = []
        for mf in modified_files:
            file_p = (attempt_ws / mf).resolve() if not Path(mf).is_absolute() else Path(mf).resolve()
            if not file_p.is_file():
                continue
            spec = self.lsp_manager.registry.find_server_for_file(
                file_p,
                workspace_root=attempt_ws,
                require_installed=True,
            )
            if not spec:
                continue
            resolved_files.append(file_p)
            try:
                content = file_p.read_text(encoding="utf-8", errors="replace")
                self.lsp_manager.sync_file(file_p, text=content, auto_start=True)
            except Exception as exc:
                logger.debug("LSP sync_file failed for %s: %s", file_p, exc)

        if not resolved_files:
            return {"passed": True, "error_count": 0, "errors": []}

        # Poll diagnostics for modified files with bounded timeout (up to 1.5s)
        all_errors: list[Any] = []
        start_time = time.time()
        timeout = 1.5
        time.sleep(0.05)

        while time.time() - start_time < timeout:
            current_errors = []
            for rf in resolved_files:
                diags = self.lsp_manager.get_diagnostics(file_path=rf, severity="error")
                for d in diags:
                    if d.severity == 1 or getattr(d, "severity_name", "") == "ERROR":
                        current_errors.append(d)
            if current_errors:
                all_errors = current_errors
                break
            time.sleep(0.05)

        if not all_errors:
            diags = self.lsp_manager.get_diagnostics(severity="error")
            target_str_set = {str(rf.resolve()) for rf in resolved_files}
            all_errors = [
                d for d in diags
                if (d.severity == 1 or getattr(d, "severity_name", "") == "ERROR") and (
                    str(Path(d.file_path).resolve()) in target_str_set
                    or any(str(rf).endswith(d.file_path) or d.file_path.endswith(str(rf)) for rf in resolved_files)
                )
            ]

        if all_errors:
            summary_lines = []
            for err in all_errors:
                rel_f = str(getattr(err, "file_path", ""))
                try:
                    rel_f = str(Path(rel_f).relative_to(attempt_ws))
                except Exception as exc:
                    logger.debug("Non-fatal orchestrator error: %s", exc)
                line = getattr(err, "line", 0) + 1
                col = getattr(err, "character", 0) + 1
                code_val = getattr(err, "code", None)
                code_str = f" {code_val}:" if code_val else ""
                summary_lines.append(f"[{rel_f}:{line}:{col}] [ERROR]{code_str} {err.message}")

            formatted_summary = "\n".join(summary_lines)
            return {
                "passed": False,
                "error_count": len(all_errors),
                "errors": all_errors,
                "summary": formatted_summary,
            }

        return {"passed": True, "error_count": 0, "errors": []}

    def _run_skill_verifications(
        self,
        task_id: str,
        attempt_id: str,
        attempt_ws: Path,
        modified_files: list[str],
        task: dict[str, Any],
        workspace_tree_sha: str,
    ) -> dict[str, Any]:
        """Runs deterministic skill verify: hooks for referenced or affected skills."""
        constraints = task.get("constraints") or {}
        metadata = task.get("metadata") or {}

        # 1. Collect candidate skill names / IDs from task references
        referenced_skill_names: set[str] = set()
        for source in (
            constraints.get("skills"),
            constraints.get("skill"),
            constraints.get("required_skills"),
            metadata.get("skills"),
            metadata.get("skill"),
            task.get("skill"),
            task.get("skills"),
        ):
            if isinstance(source, list):
                referenced_skill_names.update(str(s).strip() for s in source if s)
            elif isinstance(source, str) and source.strip():
                for s in re.split(r"[,;|\s]+", source.strip()):
                    if s.strip():
                        referenced_skill_names.add(s.strip())

        # 2. Collect candidate skill bundles from disk and ledger
        candidate_skills: list[dict[str, Any]] = []

        # From ledger active/pinned skills
        if self.ledger is not None:
            try:
                with self.ledger._lock:
                    rows = self.ledger.conn.execute(
                        "SELECT * FROM skills WHERE status IN ('active', 'pinned') ORDER BY created_at DESC"
                    ).fetchall()
                    for r in rows:
                        d = self.ledger._row_to_dict(r)
                        if d:
                            candidate_skills.append(d)
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)

        # Also look in workspace skill directories (.hex/skills, skills/custom)
        ws_skill_dirs = [
            attempt_ws / ".hex" / "skills",
            attempt_ws / "skills" / "custom",
            attempt_ws / "skills",
        ]
        seen_paths = {str(c.get("disk_path")) for c in candidate_skills if c.get("disk_path")}
        for base_d in ws_skill_dirs:
            if base_d.is_dir():
                for sub in base_d.iterdir():
                    if sub.is_dir() and (sub / "SKILL.md").is_file():
                        if str(sub) not in seen_paths:
                            candidate_skills.append({
                                "skill_id": f"skl_{sub.name.lower()}",
                                "name": sub.name,
                                "disk_path": str(sub),
                                "status": "active",
                            })
                            seen_paths.add(str(sub))

        # 3. Match candidate skills
        engine = SkillExecutionEngine(
            default_workspace_root=attempt_ws,
            ledger=self.ledger,
            scanner=self.scanner,
        )

        matched_skills: list[tuple[dict[str, Any], Any]] = []
        for cand in candidate_skills:
            disk_p = Path(cand["disk_path"]) if cand.get("disk_path") else None
            if not disk_p or not disk_p.exists():
                continue

            hook = engine.extract_verification_hook(disk_p)
            if hook is None:
                continue

            c_name = cand.get("name") or disk_p.name
            c_id = cand.get("skill_id") or ""

            # Check matching criteria:
            # - Explicitly referenced by name or id
            is_referenced = (
                c_name in referenced_skill_names
                or c_id in referenced_skill_names
                or any(r in c_name or r in c_id for r in referenced_skill_names)
            )

            # - AST invariant touches modified files
            ast_matched = False
            if hook.ast_invariant and modified_files:
                for mf in modified_files:
                    if mf in hook.ast_invariant or Path(mf).name in hook.ast_invariant:
                        ast_matched = True
                        break

            if is_referenced or ast_matched:
                matched_skills.append((cand, hook))

        if not matched_skills:
            return {"passed": True, "results": []}

        # 4. Execute verification hooks
        results: list[dict[str, Any]] = []
        for cand, hook in matched_skills:
            bundle_p = Path(cand["disk_path"])
            skill_name = cand.get("name") or bundle_p.name
            try:
                res = engine.run_skill_verification(
                    hook=hook,
                    workspace_root=attempt_ws,
                    skill_name=skill_name,
                    sandbox=self.sandbox,
                    skill_bundle_dir=bundle_p,
                    ledger=self.ledger,
                    scanner=self.scanner,
                )
            except SecurityError as sec_err:
                try:
                    self.ledger.record_event(
                        task_id=task_id,
                        event_type="SKILL_VERIFICATION_FAILED",
                        reason_code="SKILL_INTEGRITY_VIOLATION",
                        attempt_id=attempt_id,
                        workspace_tree_sha=workspace_tree_sha,
                        payload={
                            "skill_name": skill_name,
                            "error_message": str(sec_err),
                        },
                    )
                except Exception as exc:
                    logger.debug("Non-fatal orchestrator error: %s", exc)
                return {
                    "passed": False,
                    "failed_skill": skill_name,
                    "error_message": str(sec_err),
                    "result": {
                        "skill_name": skill_name,
                        "passed": False,
                        "error_message": str(sec_err),
                        "exit_code": -1,
                        "stdout": "",
                        "stderr": str(sec_err),
                    },
                }

            results.append(res.to_dict())

            if hook.must_pass and not res.passed:
                try:
                    self.ledger.record_event(
                        task_id=task_id,
                        event_type="SKILL_VERIFICATION_FAILED",
                        reason_code="SKILL_HOOK_FAILED",
                        attempt_id=attempt_id,
                        workspace_tree_sha=workspace_tree_sha,
                        payload={
                            "skill_name": res.skill_name,
                            "command": res.command,
                            "exit_code": res.exit_code,
                            "stdout": res.stdout[:4000],
                            "stderr": res.stderr[:4000],
                            "error_message": res.error_message,
                            "ast_invariant_passed": res.ast_invariant_passed,
                        },
                    )
                except Exception as exc:
                    logger.debug("Non-fatal orchestrator error: %s", exc)
                return {
                    "passed": False,
                    "failed_skill": res.skill_name,
                    "error_message": res.error_message or f"Hook failed with exit code {res.exit_code}",
                    "result": res.to_dict(),
                    "all_results": results,
                }

        return {"passed": True, "results": results}

    def trigger_background_self_improvement(
        self,
        domain: str = "software_engineering",
        task_id: str = "demo-1",
        mode: str = "parallel",
        k: int = 1,
        substrate: str = "opencode",
        proposer: str = "local",
    ) -> Any:
        """Trigger an automated Harness2 Propose-Probe-Compose self-improvement sweep
        to evolve domain guidance and persist newly reflected experience into the domain library.
        """
        from harness_core.harness2_adapter import OrchestratorBenchmarkAdapter, run_orchestrator_sweep

        runs_root = self.data_dir / "benchmarks"
        adapter = OrchestratorBenchmarkAdapter(
            self,
            runs_root=runs_root,
            substrate=substrate,
        )
        prop_backend = "llm" if proposer == "llm" else None
        outcome = run_orchestrator_sweep(
            adapter=adapter,
            task_id=task_id,
            mode=mode,
            k=k,
            proposer=prop_backend,
            record_to_library=True,
        )
        meta_task = self.ledger.submit_task(
            TaskSubmitRequest(
                goal=f"Automated Harness2 self-improvement sweep for task '{task_id}' in domain '{domain}'",
                execution_mode="fast_path",
                workspace_root=str(self.default_workspace),
                project_id=f"self_improve_{domain}",
            )
        )
        meta_task_id = meta_task["task_id"]
        self.ledger.record_event(
            task_id=meta_task_id,
            event_type="HARNESS2_SELF_IMPROVEMENT_COMPLETED",
            reason_code="SWEEP_EVAL_RECORDED",
            payload={
                "task_id": task_id,
                "domain": domain,
                "mode": mode,
                "k": k,
                "substrate": substrate,
                "status": "SUCCESS" if outcome.ok else "FAILED",
                "lesson": outcome.experience.get("lesson") if outcome.experience else None,
                "cache_hits": outcome.cache_hits,
            },
        )
        setattr(outcome, "meta_task_id", meta_task_id)
        return outcome

    def run_lifecycle_maintenance(
        self,
        workspace_root: Path | str | None = None,
        retention_days: int = 30,
    ) -> dict[str, Any]:
        """Execute lifecycle maintenance sweep (cold demotion of stale/diverged memories to archive.db)."""
        ws = Path(workspace_root or self.default_workspace).resolve()
        return run_lifecycle_maintenance(workspace_root=ws, retention_days=retention_days)

    def check_and_run_idle_workers(
        self,
        workspace_root: Path | str | None = None,
        max_items: int = 5,
    ) -> dict[str, Any]:
        """Execute idle reflection drainage and lifecycle maintenance sweeps when system is idle."""
        ws = Path(workspace_root or self.default_workspace).resolve()
        return process_pending_reflections(
            workspace_root=ws,
            is_idle=True,
            max_items=max_items,
            router=getattr(self, "router", None),
            memory=getattr(self, "memory", None),
            ledger=getattr(self, "ledger", None),
        )


def run_lifecycle_maintenance(
    workspace_root: Path | str,
    retention_days: int = 30,
) -> dict[str, Any]:
    """Helper executing memory lifecycle demotion sweep on workspace open, idle tick, or session teardown."""
    from harness_core.cognition.memory import MemoryLifecycleManager

    ws = Path(workspace_root).resolve()
    mgr = MemoryLifecycleManager(workspace_root=ws)
    demoted = mgr.run_demotion_sweep(retention_days=retention_days)
    return {
        "status": "success",
        "demoted_count": len(demoted),
        "demoted": demoted,
    }


def process_pending_reflections(
    workspace_root: Path | str,
    is_idle: bool = True,
    max_items: int = 5,
    router: Any = None,
    memory: Any = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Drain queued reflection candidates from .hex/reflections/pending_reflections.json during idle periods."""
    from harness_core.config_loader import get_auto_reflect_policy, should_execute_background_reflection
    from harness_core.cognition.memory import GuardrailsManager, MemoryLifecycleManager, _file_lock
    from harness_core.cognition.reflection import ReflectionSynthesizer

    ws = Path(workspace_root).resolve()
    reflections_dir = ws / ".hex" / "reflections"
    pending_file = reflections_dir / "pending_reflections.json"

    if not pending_file.is_file():
        return {"processed": 0, "completed": [], "failed": [], "skipped": 0}

    policy = get_auto_reflect_policy(workspace_root=ws)
    allowed, reason = should_execute_background_reflection(
        policy=policy,
        router=router,
        is_idle=is_idle,
    )
    if not allowed:
        logger.info("Skipping idle reflection processing: %s", reason)
        return {"processed": 0, "completed": [], "failed": [], "skipped": 0, "reason": reason}

    processed_count = 0
    completed_ids: list[str] = []
    failed_ids: list[str] = []

    with _file_lock(pending_file):
        try:
            data = json.loads(pending_file.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return {"processed": 0, "completed": [], "failed": [], "skipped": 0}
            candidates = data
        except Exception as e:
            logger.warning("Failed to read pending reflections: %s", e)
            return {"processed": 0, "completed": [], "failed": [], "skipped": 0}

        synth = ReflectionSynthesizer(
            router=router,
            workspace_root=ws,
        )

        for cand in candidates:
            if processed_count >= max_items:
                break

            status = cand.get("status")
            if status != "pending":
                continue

            retry_count = cand.get("retry_count", 0)
            if retry_count >= 3:
                cand["status"] = "failed"
                cand["last_error"] = cand.get("last_error") or "Max retries (3) exhausted"
                continue

            task_id = cand.get("task_id", "unknown_task")
            goal = cand.get("goal", "")
            error_traces = cand.get("error_traces", [])
            final_patch = cand.get("final_patch", "")
            modified_files = cand.get("modified_files", [])
            source_nodes = cand.get("source_nodes", [])

            cand["status"] = "processing"
            try:
                lesson = synth.synthesize_lesson(
                    task_id=task_id,
                    goal=goal,
                    error_traces=error_traces,
                    final_patch=final_patch,
                    modified_files=modified_files,
                    source_nodes=source_nodes,
                    workspace_root=ws,
                )
                lessons_path = synth.append_to_lessons_md(lesson, workspace_root=ws)

                # Record with memory lifecycle manager and guardrails if available
                lifecycle = getattr(memory, "lifecycle_mgr", None) if memory else None
                if lifecycle is None:
                    try:
                        lifecycle = MemoryLifecycleManager(workspace_root=ws)
                    except Exception:
                        lifecycle = None

                if lifecycle and hasattr(lifecycle, "record_reflection"):
                    lifecycle.record_reflection(
                        lesson.verified_solution,
                        source="LESSONS.md",
                        tags=[f"task:{task_id}"] + getattr(lesson, "source_nodes", []),
                    )

                guardrails = getattr(memory, "guardrails_mgr", None) if memory else None
                if guardrails is None:
                    try:
                        guardrails = GuardrailsManager(workspace_root=ws)
                    except Exception:
                        guardrails = None

                if lesson.avoid_invariant and guardrails and hasattr(guardrails, "record_avoid_invariant"):
                    guardrails.record_avoid_invariant(lesson.avoid_invariant)

                if ledger and hasattr(ledger, "record_event"):
                    try:
                        ledger.record_event(
                            task_id=task_id,
                            event_type="REFLECTION_SYNTHESIZED",
                            reason_code="IDLE_WORKER_DRAINED",
                            payload={"lesson_id": lesson.lesson_id, "lessons_path": str(lessons_path)},
                        )
                    except Exception as exc:
                        logger.debug("Non-fatal orchestrator error: %s", exc)

                cand["status"] = "completed"
                cand["synthesized_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                cand["lesson_id"] = lesson.lesson_id
                completed_ids.append(task_id)
                processed_count += 1

            except Exception as exc:
                logger.warning("Idle reflection synthesis failed for task %s: %s", task_id, exc)
                cand["retry_count"] = retry_count + 1
                cand["last_error"] = str(exc)
                if cand["retry_count"] >= 3:
                    cand["status"] = "failed"
                else:
                    cand["status"] = "pending"
                failed_ids.append(task_id)
                processed_count += 1

        # Atomically write back updated candidate statuses
        tmp = pending_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(candidates, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(pending_file)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError as exc:
                    logger.debug("Non-fatal reflection tmp cleanup failed: %s", exc)

    return {
        "processed": processed_count,
        "completed": completed_ids,
        "failed": failed_ids,
    }
