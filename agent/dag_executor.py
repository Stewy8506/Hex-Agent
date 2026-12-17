"""Fast-path express lane, DAG execution loop, repair, and CoW publication helpers."""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from harness_core.cognition.soul import DEFAULT_SOUL_NAME
from harness_core.core.models import PlanNode, TaskBudget, TaskState, select_runnable_step
from harness_core.providers.base import BudgetExceededError
from harness_core.storage.cow import PublicationConflictError
from harness_core.storage.db import ConcurrencyFenceError

from harness_core.gateway import ApprovalRequiredInterrupt, PolicyBlockedError

from .history_window import _promotion_target_for, format_conversation_history


class DagExecutorMixin:
    """Mixin implementing fast-path and standard CoW DAG execution."""

    def _execute_fast_path(
        self,
        task: dict[str, Any],
        source_ws: Path,
        worker_id: str,
        lease_info: dict[str, Any] | None = None,
        fence_check: Callable[[], bool] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._check_execution_fence(fence_check)
        task_id = task["task_id"]
        base_tree_sha = ""
        try:
            head_cmd = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=source_ws,
                capture_output=True,
                text=True,
                timeout=1,
            )
            if head_cmd.returncode == 0:
                base_tree_sha = head_cmd.stdout.strip()
        except Exception as exc:
            logger.debug("Non-fatal orchestrator error: %s", exc)
        if not base_tree_sha:
            base_tree_sha = self.cow.compute_tree_sha(source_ws)
        if lease_info is None:
            lease_info = self.ledger.acquire_lease_and_attempt(
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=str(source_ws),
            )
        attempt_id = lease_info["attempt_id"]
        fencing_token = lease_info["fencing_token"]

        self.ledger.transition_task(
            task_id,
            TaskState.RUNNING,
            reason_code="FAST_PATH_BYPASS",
            attempt_id=attempt_id,
            workspace_tree_sha=base_tree_sha,
            fencing_token=fencing_token,
            payload={"lane": "R0_R1_FAST_PATH"},
        )
        self._notify_team_state(task_id, TaskState.RUNNING.value)

        goal = (task.get("goal") or "").strip()
        requested_steps = (task.get("constraints") or {}).get("requested_steps")
        steps = requested_steps if requested_steps is not None else []

        conv_history = (task.get("constraints") or {}).get("conversation_history") or []
        history_block = format_conversation_history(conv_history)

        tool_results: list[dict[str, Any]] = []
        tool_cb = kwargs.get("tool_callback")
        try:
            for idx, st in enumerate(steps, start=1):
                self._check_execution_fence(fence_check)
                if self.is_cancel_requested(task_id):
                    return self._finalize_canceled(task_id, attempt_id)
                tid = st["tool_id"]
                t0 = time.time()
                if tool_cb:
                    tool_cb("start", tid, st.get("args", {}))
                try:
                    inv_res = self.gateway.invoke(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=st.get("step_id", f"fp_{idx}"),
                        sequence_in_step=idx,
                        tool_id=tid,
                        args=st.get("args", {}),
                        workspace_dir=source_ws,
                        fencing_token=fencing_token,
                    )
                    self._check_execution_fence(fence_check)
                except (PolicyBlockedError, ApprovalRequiredInterrupt, ConcurrencyFenceError):
                    # Operator-facing policy outcomes are reported by the
                    # approval flow, not as a tool diagnostic.
                    raise
                except Exception as exc:
                    if tool_cb:
                        tool_cb("error", tid, {"ok": False, "error": str(exc)}, int((time.time() - t0) * 1000))
                    raise
                dur_ms = int((time.time() - t0) * 1000)
                if tool_cb:
                    failed = isinstance(inv_res, dict) and inv_res.get("ok") is False
                    tool_cb("error" if failed else "complete", tid, inv_res, dur_ms)
                tool_results.append({
                    "step_id": st.get("step_id", f"fp_{idx}"),
                    "tool_id": tid,
                    "result": inv_res,
                })
        except PolicyBlockedError as exc:
            self._check_execution_fence(fence_check)
            self.ledger.update_attempt(attempt_id, status="FAILED", failure_class="POLICY_BLOCKED")
            self._notify_team_state(task_id, TaskState.FAILED.value)
            return self.ledger.transition_task(
                task_id,
                TaskState.FAILED,
                reason_code="FAST_PATH_POLICY_BLOCKED",
                attempt_id=attempt_id,
                fencing_token=fencing_token,
                terminal_reason=str(exc),
            )

        # Build full 5-slot system prompt via PromptBuilder for prefix-cache stability and persona grounding
        system_directive = None
        if hasattr(self, "prompt_builder") and self.prompt_builder is not None:
            try:
                surface = str((task.get("constraints") or {}).get("surface") or "tui")
                system_directive = self.prompt_builder.build_system_prompt(
                    workspace_root=source_ws,
                    mode=str(task.get("mode") or "agent"),
                    session_id=self._snapshot_session_id(task, task_id),
                    surface=surface,
                    include_tools=False,
                )
            except Exception as pb_exc:
                logger.debug("Fast-path system prompt build failed: %s", pb_exc)

        # Synthesize model response using active LLM / router if available
        synthesized_text = ""
        self._check_execution_fence(fence_check)
        if self.is_cancel_requested(task_id):
            return self._finalize_canceled(task_id, attempt_id)
        if hasattr(self, "router") and self.router is not None:
            is_testing = os.getenv("HEX_TESTING") == "1"
            cloud_p = getattr(self.router, "cloud_provider", None)
            is_unmocked_cloud = (
                is_testing
                and cloud_p is not None
                and not getattr(cloud_p, "_is_mock", False)
                and not hasattr(cloud_p, "mock_calls")
                and getattr(cloud_p, "http_transport", None) is None
                and not hasattr(self.router.execute_routed_request, "mock_calls")
            )

            if is_unmocked_cloud:
                synthesized_text = f"Synthesized response for: {goal}"
                raw_cb = kwargs.get("stream_callback")
                if raw_cb is not None:
                    raw_cb(synthesized_text)
            else:
                try:
                    if not steps:
                        prompt = (
                            f"{history_block}"
                            f"User Request: {goal}\n\n"
                            "Respond directly, helpfully, and authoritatively as HEX."
                        )
                    else:
                        findings_blocks = []
                        for tr in tool_results:
                            tid = tr["tool_id"]
                            r_dict = tr.get("result") or {}
                            if isinstance(r_dict, dict):
                                clean_dict = {k: v for k, v in r_dict.items() if not k.startswith("_")}
                            else:
                                clean_dict = r_dict
                            findings_blocks.append(f"Tool `{tid}` output:\n{json.dumps(clean_dict, default=str)[:3000]}")

                        context_str = "\n\n".join(findings_blocks)
                        prompt = (
                            f"{history_block}"
                            f"User Request / Goal: {goal}\n\n"
                            f"Workspace Context & Findings:\n{context_str}\n\n"
                            "Synthesize a direct, helpful, and concise response to the user's prompt based on the workspace findings."
                        )
                    raw_cb = kwargs.get("stream_callback")
                    scrubber = None
                    scrubbed_cb = raw_cb
                    if raw_cb is not None:
                        from harness_core.cognition.memory import StreamingContextScrubber
                        scrubber = StreamingContextScrubber()
                        def scrubbed_cb(chunk: str) -> None:
                            cleaned = scrubber.feed(chunk)
                            if cleaned:
                                raw_cb(cleaned)
                    decision, model_resp = self.router.execute_routed_request(
                        prompt=prompt,
                        task_class="synthesis",
                        risk_class="R2",
                        budget_remaining=1.0,
                        workspace_dir=source_ws,
                        max_tokens=4096,
                        stream_callback=scrubbed_cb,
                        system_prompt=system_directive,
                        enable_prompt_caching=True,
                    )
                    if scrubber is not None and raw_cb is not None:
                        rem = scrubber.flush()
                        if rem:
                            raw_cb(rem)
                    if model_resp and getattr(model_resp, "text", None):
                        from harness_core.cognition.memory import sanitize_context
                        synthesized_text = sanitize_context(model_resp.text).strip()
                except ConcurrencyFenceError:
                    raise
                except Exception as synth_exc:
                    synthesized_text = f"I completed task execution, but encountered an error synthesizing the response: {synth_exc}"

        self._check_execution_fence(fence_check)
        self.ledger.transition_task(
            task_id,
            TaskState.VERIFYING,
            reason_code="FAST_PATH_VERIFY",
            attempt_id=attempt_id,
            fencing_token=fencing_token,
        )
        verification = self.proof_service.run_verification_and_build_proof(
            task_id=task_id,
            attempt_id=attempt_id,
            base_snapshot_path=source_ws,
            workspace_dir=source_ws,
            modified_files=[],
            run_tests=False,
            authority_check=lambda: self._check_execution_fence(fence_check),
        )
        self._check_execution_fence(fence_check)
        self.ledger.update_attempt(
            attempt_id,
            status="SUCCEEDED",
            head_tree_sha=base_tree_sha,
        )
        if synthesized_text and hasattr(self.ledger, "conn"):
            try:
                with self.ledger._lock:
                    self.ledger.conn.execute(
                        "UPDATE tasks SET deliverable = ? WHERE task_id = ?",
                        (synthesized_text, task_id),
                    )
                    self.ledger.conn.commit()
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)

        self._check_execution_fence(fence_check)
        completed = self.ledger.transition_task(
            task_id,
            TaskState.SUCCEEDED,
            reason_code="FAST_PATH_VERIFIED",
            attempt_id=attempt_id,
            workspace_tree_sha=base_tree_sha,
            fencing_token=fencing_token,
            payload={"result": synthesized_text} if synthesized_text else {},
        )
        self._notify_team_state(task_id, TaskState.SUCCEEDED.value)
        self._commit_verified_team_turn(
            task_id=task_id,
            attempt_id=attempt_id,
            workspace_dir=source_ws,
            base_snapshot_path=source_ws,
            proof=verification["proof"],
        )
        return completed

    def generate_repair_patch(
        self,
        task_id: str,
        attempt_ws: Path,
        failure_digest: str,
        blast_report: Any,
        modified_files: list[str],
    ) -> list[dict[str, Any]]:
        """Generates concrete repair patch operations using model router or injected generator."""
        if self.repair_patch_generator is not None:
            try:
                return self.repair_patch_generator(
                    task_id=task_id,
                    attempt_ws=attempt_ws,
                    failure_digest=failure_digest,
                    blast_report=blast_report,
                    modified_files=modified_files,
                )
            except TypeError:
                try:
                    return self.repair_patch_generator(
                        task_id, attempt_ws, failure_digest, blast_report, modified_files
                    )
                except TypeError:
                    return self.repair_patch_generator(failure_digest)

        # Formulate repair prompt with failure context, blast radius, and surgical AST symbol slices
        blast_dict = blast_report.to_dict() if hasattr(blast_report, "to_dict") else {}
        mod_syms = list(blast_dict.get("modified_symbols") or [])
        impacted_symbols = mod_syms + list(blast_dict.get("hop1_dependents") or [])
        blast_warning = blast_dict.get("warning_message", "No AST blast warnings")

        # Identify target files from modified_files and failure_digest
        target_files = list(modified_files)
        for match in re.findall(r"([\w./\-]+\.(?:py|ts|tsx|js|jsx|go|rs))", failure_digest):
            clean_p = match.strip("'\"")
            if clean_p not in target_files:
                target_files.append(clean_p)

        # Use Graphify surgical symbol slicing instead of dumping whole files
        if hasattr(self.graphify, "extract_surgical_context"):
            surgical = self.graphify.extract_surgical_context(
                attempt_ws,
                target_files,
                target_symbols=mod_syms,
                failure_digest=failure_digest,
            )
            code_context_str = surgical["context_text"]
        else:
            file_contexts: list[str] = []
            for file_rel in target_files:
                file_path = attempt_ws / file_rel
                if file_path.is_file():
                    try:
                        file_contexts.append(f"--- File: {file_rel} ---\n{file_path.read_text(encoding='utf-8')}")
                    except Exception as exc:
                        logger.debug("Non-fatal orchestrator error: %s", exc)
            code_context_str = "\n\n".join(file_contexts) if file_contexts else "No existing code files found."

        arch_summary = ""
        if hasattr(self.graphify, "analyze_architecture"):
            try:
                arch_summary = self.graphify.analyze_architecture(attempt_ws, top_n=5).get("compact_summary", "")
            except Exception:
                arch_summary = ""

        task = self.ledger.get_task(task_id) or {}
        proj_id = task.get("project_id") or "default"
        domain = task.get("domain") or task.get("constraints", {}).get("domain") or "general"
        domain_lessons_ctx = self.retrieve_domain_experience(domain)
        memory_lessons_ctx = ""
        if hasattr(self.memory, "retrieve_graphify_lessons_context"):
            try:
                memory_lessons_ctx = self.memory.retrieve_graphify_lessons_context(
                    project_id=proj_id,
                    query=task.get("goal", ""),
                    target_symbols=mod_syms + target_files,
                    workspace_dir=attempt_ws,
                )
            except Exception:
                memory_lessons_ctx = ""

        # Ordered stable -> context -> volatile tiers for prompt prefix caching.
        repair_instructions = (
            "A verification test failed during execution. Fix the failing code with the shortest, most minimal patch.\n"
            "Follow pragmatic discipline: root-cause fix, no unrequested abstractions, zero boilerplate, deletion over addition.\n"
            "Instructions:\n"
            "Provide the repair patch as a JSON list of file write operations:\n"
            "```json\n"
            '[\n  {"tool_id": "write_file", "args": {"path": "<relative_path>", "content": "<file_content>"}}\n]\n'
            "```\n"
            "Provide only valid code in the content."
        )
        # Ground repair in the resolved SOUL persona + frozen memory from the REAL source workspace (B58): the CoW attempt clone excludes .hex.
        persona_grounding = ""
        if hasattr(self, "prompt_builder") and self.prompt_builder is not None:
            try:
                source_ws = Path(
                    (task.get("constraints") or {}).get("workspace_root") or self.default_workspace
                ).resolve()
                surface = str((task.get("constraints") or {}).get("surface") or "tui")
                persona_grounding = self.prompt_builder.build_system_prompt(
                    workspace_root=source_ws,
                    mode=str(task.get("mode") or "agent"),
                    session_id=self._snapshot_session_id(task, task_id),
                    surface=surface,
                ).strip()
            except Exception as pb_exc:
                logger.debug("Repair persona grounding failed: %s", pb_exc)
        if persona_grounding:
            stable_system_prompt = f"{persona_grounding}\n\n[Repair Task]\n{repair_instructions}"
        else:
            # Identity still resolves from the workspace soul even without a prompt builder (B64).
            fallback_ws = Path(
                (task.get("constraints") or {}).get("workspace_root") or self.default_workspace
            )
            fallback_identity = DEFAULT_SOUL_NAME
            try:
                fallback_identity = self.soul_manager.get_active_name(
                    workspace_root=fallback_ws.resolve()
                )
            except Exception as id_exc:
                logger.debug("Repair fallback identity resolution failed: %s", id_exc)
            stable_system_prompt = (
                f"You are {fallback_identity}, an autonomous AI agent and pairing partner.\n"
                + repair_instructions
            )
        cacheable_context_prefix = (
            (f"{arch_summary}\n\n" if arch_summary else "")
            + (f"{domain_lessons_ctx}\n\n" if domain_lessons_ctx else "")
            + (f"{memory_lessons_ctx}\n\n" if memory_lessons_ctx else "")
            + f"[AST Blast Radius Report]\nWarning: {blast_warning}\nImpacted Symbols: {impacted_symbols}\n\n"
            + f"[Surgical Source Code Context]\n{code_context_str}"
        )
        # Inject matching negative constraints ([AVOID]) into volatile prompt without mutating system prefix
        guardrail_lines: list[str] = []
        try:
            from harness_core.cognition.memory import GuardrailsManager
            gm = GuardrailsManager(workspace_root=attempt_ws)
            all_rules = gm.list_guardrails()
            tokens = {Path(f).name for f in target_files if f} | set(mod_syms)
            for rule in all_rules:
                if not tokens or any(tok in rule for tok in tokens):
                    guardrail_lines.append(rule)
        except Exception as exc:
            logger.debug("Non-fatal orchestrator error: %s", exc)
        guardrail_block = (
            "[Negative Constraints - DO NOT Repeat]\n" + "\n".join(guardrail_lines[:8]) + "\n\n"
            if guardrail_lines
            else ""
        )
        volatile_failure_prompt = f"{guardrail_block}[Failure Digest]\n{failure_digest}"
        budget_dict = task.get("budget") or {}
        task_budget = TaskBudget.from_dict(budget_dict)

        decision, model_response = self.router.execute_routed_request(
            prompt=volatile_failure_prompt,
            system_prompt=stable_system_prompt,
            cacheable_prefix=cacheable_context_prefix,
            enable_prompt_caching=True,
            task_class="repair",
            risk_class="R2",
            budget=task_budget,
        )

        response_text = model_response.text.strip()
        return self._parse_patch_operations(response_text, target_files)

    def _parse_patch_operations(self, text: str, fallback_files: list[str]) -> list[dict[str, Any]]:
        """Parses model response into concrete write_file tool operations."""
        json_matches = re.findall(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
        candidates = json_matches if json_matches else [text]

        for cand in candidates:
            cand = cand.strip()
            start_bracket = cand.find("[")
            end_bracket = cand.rfind("]")
            if start_bracket != -1 and end_bracket > start_bracket:
                cand_sub = cand[start_bracket : end_bracket + 1]
                try:
                    parsed = json.loads(cand_sub)
                    if isinstance(parsed, list) and parsed:
                        ops = []
                        for item in parsed:
                            if isinstance(item, dict):
                                if "tool_id" in item and "args" in item:
                                    ops.append(item)
                                elif "path" in item:
                                    ops.append({
                                        "tool_id": item.get("tool_id", "write_file"),
                                        "args": {
                                            "path": item["path"],
                                            "content": item.get("content", ""),
                                        },
                                    })
                        if ops:
                            return ops
                except json.JSONDecodeError as exc:
                    logger.debug("Ignoring non-JSON repair candidate block: %s", exc)

        py_matches = re.findall(r"```(?:python)?\s*(.*?)\s*```", text, re.DOTALL)
        if py_matches and fallback_files:
            return [{
                "tool_id": "write_file",
                "args": {
                    "path": fallback_files[0],
                    "content": py_matches[0],
                },
            }]

        return []

    def replan_dag(
        self,
        task_id: str,
        current_plan: dict[str, Any],
        mutated_step_id: str,
        actual_modified_files: list[str],
        attempt_ws: Path | str,
        *,
        completed_step_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Dynamically replans active DAG and selectively invalidates downstream dependent steps (FR-012b).

        1. Analyzes downstream reachability from mutated_step_id and file overlaps.
        2. Selectively invalidates downstream steps while preserving independent completed steps.
        3. Pins newly impacted tests discovered by Active Graphify to blast_radius_checks.
        4. Saves monotonically incremented plan revision and logs hash-chained PLAN_REVISED event.
        """
        attempt_ws_path = Path(attempt_ws)
        raw_dag = current_plan.get("dag") or current_plan.get("steps") or []
        dag_nodes: list[dict[str, Any]] = [
            n.to_dict() if hasattr(n, "to_dict") else dict(n)
            for n in raw_dag
        ]

        # 1. Construct directed child adjacency graph: parent_step -> list of dependent_steps
        children_map: dict[str, list[str]] = collections.defaultdict(list)
        for node in dag_nodes:
            sid = node.get("step_id")
            for dep in node.get("depends_on") or []:
                children_map[dep].append(sid)

        # 2. Downstream reachability traversal (BFS) from mutated_step_id
        downstream_ids: set[str] = set()
        queue: collections.deque[str] = collections.deque(children_map.get(mutated_step_id, []))
        while queue:
            curr = queue.popleft()
            if curr not in downstream_ids:
                downstream_ids.add(curr)
                for child in children_map.get(curr, []):
                    if child not in downstream_ids:
                        queue.append(child)

        # 3. Dynamic Blast-Radius Test Pinning via Active Graphify
        impacted_tests: list[str] = []
        if attempt_ws_path.is_dir() and actual_modified_files:
            try:
                blast_report = self.graphify.compute_blast_radius(attempt_ws_path, actual_modified_files)
                impacted_tests = list(blast_report.impacted_tests or [])
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)

        # Check if any step's input files, targets, or side effects overlap with actual_modified_files or impacted_tests
        norm_modified = {p.replace("\\", "/").lstrip("./") for p in actual_modified_files}
        norm_tests = {p.replace("\\", "/").lstrip("./") for p in impacted_tests}

        directly_affected: set[str] = set()
        for node in dag_nodes:
            sid = node.get("step_id")
            if not sid or sid == mutated_step_id:
                continue
            step_files: set[str] = set()
            args = node.get("args") or {}
            for k in ("path", "target", "file", "filename"):
                if k in args and isinstance(args[k], str):
                    step_files.add(args[k].replace("\\", "/").lstrip("./"))
            for k in ("targets", "inputs", "files", "side_effects"):
                val = args.get(k) or node.get(k)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            step_files.add(item.replace("\\", "/").lstrip("./"))
            if (step_files & norm_modified) or (step_files & norm_tests):
                directly_affected.add(sid)

        for aff_id in directly_affected:
            if aff_id not in downstream_ids:
                downstream_ids.add(aff_id)
                q: collections.deque[str] = collections.deque(children_map.get(aff_id, []))
                while q:
                    curr = q.popleft()
                    if curr not in downstream_ids:
                        downstream_ids.add(curr)
                        for child in children_map.get(curr, []):
                            if child not in downstream_ids:
                                q.append(child)

        # 4. Selective Invalidation:
        # Mark downstream steps as INVALIDATED and remove from completed_step_ids;
        # Preserve independent completed steps as COMPLETED.
        if completed_step_ids is None:
            completed_set = {
                n.get("step_id") for n in dag_nodes if n.get("status") == "COMPLETED"
            }
            completed_set.add(mutated_step_id)
        else:
            completed_set = completed_step_ids
            completed_set.add(mutated_step_id)

        for node in dag_nodes:
            sid = node.get("step_id")
            if sid in downstream_ids:
                node["status"] = "INVALIDATED"
                completed_set.discard(sid)
            elif sid in completed_set or sid == mutated_step_id or node.get("status") == "COMPLETED":
                node["status"] = "COMPLETED"
                completed_set.add(sid)
            else:
                node["status"] = node.get("status", "PENDING")

        preserved_ids = sorted(completed_set - downstream_ids)

        # 5. Merge blast radius test checks
        existing_checks = list(current_plan.get("blast_radius_checks") or [])
        combined_checks = sorted(set(existing_checks) | set(impacted_tests))

        # 6. Save monotonic plan revision
        new_plan = self.ledger.save_plan(
            task_id,
            dag_nodes,
            blast_radius_checks=combined_checks,
            rationale=f"Dynamic replan triggered by step {mutated_step_id}",
        )

        # 7. Record hash-chained PLAN_REVISED task event
        tree_sha = None
        if attempt_ws_path.is_dir():
            try:
                tree_sha = self.cow.compute_tree_sha(attempt_ws_path)
            except Exception as exc:
                logger.debug("Non-fatal orchestrator error: %s", exc)

        self.ledger.record_event(
            task_id,
            event_type="PLAN_REVISED",
            reason_code="SELECTIVE_SUBGRAPH_INVALIDATION",
            workspace_tree_sha=tree_sha,
            payload={
                "mutated_step_id": mutated_step_id,
                "invalidated_step_ids": sorted(downstream_ids),
                "preserved_step_ids": sorted(preserved_ids),
                "pinned_blast_radius_tests": combined_checks,
                "new_revision": new_plan["revision"],
            },
        )

        return new_plan

    def _dag_prepare_attempt(
        self,
        task: dict[str, Any],
        source_ws: Path,
        worker_id: str,
        lease_info: dict[str, Any] | None,
        fence_check: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        self._check_execution_fence(fence_check)
        task_id = task["task_id"]
        constraints = task.get("constraints") or {}

        attempt_ws = self.workspaces_root / f"ws_{task_id}_{len(self.ledger.list_attempts(task_id)) + 1}"
        latest_chk = self.ledger.get_latest_checkpoint(task_id)
        delta_artifacts = [a for a in self.ledger.list_artifacts(task_id) if a.get("kind") == "cow_delta_archive"]

        # Check if resuming from an existing CAS delta archive or valid local checkpoint (FR-012/FR-013)
        if delta_artifacts and Path(delta_artifacts[-1]["uri"]).is_file():
            latest_delta = delta_artifacts[-1]
            archive_path = Path(latest_delta["uri"]).resolve()
            expected_sha = task.get("active_workspace_tree_sha") or (latest_chk.get("workspace_tree_sha") if latest_chk else None)
            reconstructed_tree_sha = self.cow.import_delta_archive(
                archive_path, attempt_ws, expected_tree_sha=expected_sha
            )
            base_tree_sha = reconstructed_tree_sha
            base_snap = self.cow.create_snapshot(attempt_ws, label=f"reconstructed_{task_id}")
            base_snap_path = base_snap.snapshot_path
            completed_step_ids = set(latest_chk.get("completed_steps") or []) if latest_chk else set()
        elif latest_chk and Path(latest_chk["snapshot_path"]).is_dir():
            base_snap_path = Path(latest_chk["snapshot_path"])
            base_tree_sha = latest_chk["workspace_tree_sha"]
            completed_step_ids = set(latest_chk.get("completed_steps") or [])
            self.cow.clone_to_workspace(base_snap_path, attempt_ws)
        else:
            base_snap = self.cow.create_snapshot(source_ws, label=f"base_{task_id}")
            base_snap_path = base_snap.snapshot_path
            base_tree_sha = base_snap.workspace_tree_sha
            completed_step_ids = set()
            self.cow.clone_to_workspace(base_snap_path, attempt_ws)

        self._check_execution_fence(fence_check)
        # Auto-detect workspace recipe and inject into task context
        from harness_core.capabilities.recipes import detect_recipe
        detected_recipe = detect_recipe(attempt_ws)
        if detected_recipe and isinstance(task.get("context"), dict):
            task["context"]["recipe"] = detected_recipe.to_dict()

        # Create or reuse Plan DAG
        plan = self.ledger.get_latest_plan(task_id)
        if not plan:
            if task["status"] in (TaskState.QUEUED.value, TaskState.NEEDS_ATTENTION.value):
                self.ledger.transition_task(
                    task_id,
                    TaskState.PLANNING,
                    reason_code="BUILDING_DAG",
                    workspace_tree_sha=base_tree_sha,
                )
            req_steps = constraints.get("requested_steps") or [
                PlanNode(
                    step_id="step_1_inspect",
                    title="Inspect repository files",
                    tool_id="list_files",
                    args={},
                    risk_class="R0",
                ).to_dict(),
                PlanNode(
                    step_id="step_2_graph",
                    title="Build AST & call graph via Graphify",
                    tool_id="query_graphify",
                    args={},
                    depends_on=["step_1_inspect"],
                    risk_class="R1",
                ).to_dict(),
            ]
            self._check_execution_fence(fence_check)
            plan = self.ledger.save_plan(task_id, req_steps, rationale=f"DAG plan for: {task['goal']}")
            self.ledger.transition_task(
                task_id,
                TaskState.READY,
                reason_code="DAG_READY",
                workspace_tree_sha=base_tree_sha,
            )

        if lease_info is None:
            lease_info = self.ledger.acquire_lease_and_attempt(
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=str(attempt_ws),
            )
        attempt_id = lease_info["attempt_id"]
        fencing_token = lease_info["fencing_token"]

        cur_task = self.ledger.get_task(task_id)
        assert cur_task is not None
        if cur_task["status"] != TaskState.RUNNING.value:
            self.ledger.transition_task(
                task_id,
                TaskState.RUNNING,
                reason_code="WORKER_LEASE_CLAIMED",
                attempt_id=attempt_id,
                workspace_tree_sha=base_tree_sha,
                fencing_token=fencing_token,
            )

        dag_nodes: list[dict[str, Any]] = list(plan.get("dag") or [])
        for n in dag_nodes:
            if n.get("status") == "COMPLETED":
                completed_step_ids.add(n.get("step_id"))
            elif n.get("status") == "INVALIDATED":
                completed_step_ids.discard(n.get("step_id"))

        modified_files: list[str] = []
        replan_count = 0
        try:
            max_replans = max(0, int((task.get("constraints") or {}).get("max_replans", 20)))
        except (TypeError, ValueError):
            max_replans = 20

        return {
            "task_id": task_id,
            "constraints": constraints,
            "attempt_ws": attempt_ws,
            "base_snap_path": base_snap_path,
            "base_tree_sha": base_tree_sha,
            "completed_step_ids": completed_step_ids,
            "attempt_id": attempt_id,
            "fencing_token": fencing_token,
            "plan": plan,
            "dag_nodes": dag_nodes,
            "modified_files": modified_files,
            "replan_count": replan_count,
            "max_replans": max_replans,
        }

    def _dag_run_step_loop(
        self,
        *,
        task: dict[str, Any],
        attempt_ws: Path,
        base_snap_path: Path,
        attempt_id: str,
        fencing_token: int,
        plan: dict[str, Any],
        completed_step_ids: set[str],
        dag_nodes: list[dict[str, Any]],
        modified_files: list[str],
        replan_count: int,
        max_replans: int,
        fence_check: Callable[[], bool] | None,
    ) -> dict[str, Any] | None:
        task_id = task["task_id"]
        try:
            while True:
                self._check_execution_fence(fence_check)
                if self.is_cancel_requested(task_id):
                    return self._finalize_canceled(task_id, attempt_id)
                # Find the next runnable node: not yet completed, with all depends_on completed
                runnable_node, unresolved_deps = select_runnable_step(
                    dag_nodes, completed_step_ids
                )

                if runnable_node is None:
                    pending = [n for n in dag_nodes if n.get("step_id") not in completed_step_ids]
                    if not pending:
                        break  # All nodes executed successfully
                    # B06: every remaining node has an unsatisfied dependency.
                    # Never run an out-of-order node; pause for attention.
                    attention_snap = self.cow.create_snapshot(
                        attempt_ws, label=f"{task_id}_dag_unsatisfied"
                    )
                    self.ledger.update_attempt(
                        attempt_id,
                        status="FAILED",
                        head_tree_sha=attention_snap.workspace_tree_sha,
                        failure_class="DAG_UNSATISFIED_DEPENDENCIES",
                    )
                    return self.ledger.transition_task(
                        task_id,
                        TaskState.NEEDS_ATTENTION,
                        reason_code="DAG_UNSATISFIED_DEPENDENCIES",
                        attempt_id=attempt_id,
                        workspace_tree_sha=attention_snap.workspace_tree_sha,
                        fencing_token=fencing_token,
                        terminal_reason=(
                            "DAG cannot make progress; unsatisfied dependencies: "
                            f"{unresolved_deps}"
                        ),
                        payload={"unresolved_dependencies": unresolved_deps},
                    )

                node = runnable_node
                step_id = node.get("step_id")

                step_modified_files: list[str] = []
                if "code_mode_ops" in node:
                    self.gateway.execute_code_mode_composition(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=step_id,
                        workspace_dir=attempt_ws,
                        operations=node["code_mode_ops"],
                        fencing_token=fencing_token,
                    )
                    for op in node["code_mode_ops"]:
                        if op.get("tool_id") == "write_file" and "path" in op.get("args", {}):
                            p = str(op["args"]["path"])
                            step_modified_files.append(p)
                            if p not in modified_files:
                                modified_files.append(p)
                else:
                    tool_id = node["tool_id"]
                    args = node.get("args", {})
                    self.gateway.invoke(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        step_id=step_id,
                        sequence_in_step=1,
                        tool_id=tool_id,
                        args=args,
                        workspace_dir=attempt_ws,
                        fencing_token=fencing_token,
                    )
                    if tool_id == "write_file" and "path" in args:
                        p = str(args["path"])
                        step_modified_files.append(p)
                        if p not in modified_files:
                            modified_files.append(p)

                self._check_execution_fence(fence_check)
                if "actual_modified_files" in node:
                    for f in node["actual_modified_files"]:
                        p = str(f)
                        if p not in step_modified_files:
                            step_modified_files.append(p)
                        if p not in modified_files:
                            modified_files.append(p)

                if node.get("simulate_crash_after_step"):
                    raise RuntimeError(f"Injected worker crash after step '{step_id}'")

                # Seal step checkpoint and CoW snapshot after each completed step
                completed_step_ids.add(step_id)
                node["status"] = "COMPLETED"

                # Check for unexpected side-effects
                declared = {
                    p.replace("\\", "/").lstrip("./")
                    for p in (node.get("side_effects") or [])
                }
                actual = {
                    p.replace("\\", "/").lstrip("./")
                    for p in step_modified_files
                }
                unexpected_side_effects = bool(actual - declared)
                explicit_replan = bool(node.get("trigger_replan") or node.get("args", {}).get("trigger_replan"))

                # Check if Active Graphify discovers new downstream tests/callers not yet pinned
                blast_new_callers = False
                if step_modified_files and attempt_ws.is_dir():
                    try:
                        b_rep = self.graphify.compute_blast_radius(attempt_ws, step_modified_files)
                        existing_pins = set(plan.get("blast_radius_checks") or [])
                        if set(b_rep.impacted_tests) - existing_pins:
                            blast_new_callers = True
                    except Exception as exc:
                        logger.debug("Non-fatal orchestrator error: %s", exc)

                self._check_execution_fence(fence_check)
                if unexpected_side_effects or explicit_replan or blast_new_callers:
                    if replan_count < max_replans:
                        replan_count += 1
                        plan = self.replan_dag(
                            task_id=task_id,
                            current_plan=plan,
                            mutated_step_id=step_id,
                            actual_modified_files=list(step_modified_files),
                            attempt_ws=attempt_ws,
                            completed_step_ids=completed_step_ids,
                        )
                        dag_nodes = list(plan.get("dag") or [])
                    else:
                        # B09: divergence persists after the replan budget is
                        # exhausted. Stop and hand the task back for attention
                        # instead of continuing to mutate unverified work.
                        budget_snap = self.cow.create_snapshot(
                            attempt_ws, label=f"{task_id}_replan_budget_exhausted"
                        )
                        self.ledger.update_attempt(
                            attempt_id,
                            status="FAILED",
                            head_tree_sha=budget_snap.workspace_tree_sha,
                            failure_class="REPLAN_BUDGET_EXHAUSTED",
                        )
                        return self.ledger.transition_task(
                            task_id,
                            TaskState.NEEDS_ATTENTION,
                            reason_code="REPLAN_BUDGET_EXHAUSTED",
                            attempt_id=attempt_id,
                            workspace_tree_sha=budget_snap.workspace_tree_sha,
                            fencing_token=fencing_token,
                            terminal_reason=(
                                f"Replan budget exhausted ({max_replans}) while divergence "
                                f"persisted after step '{step_id}'"
                            ),
                            payload={
                                "step_id": step_id,
                                "replan_count": replan_count,
                                "unexpected_side_effects": sorted(actual - declared),
                                "explicit_replan": explicit_replan,
                                "blast_radius_new_callers": blast_new_callers,
                            },
                        )

                self._check_execution_fence(fence_check)
                pending_ids = [n.get("step_id", "") for n in dag_nodes if n.get("step_id", "") not in completed_step_ids]
                step_snap = self.cow.create_snapshot(attempt_ws, label=f"{task_id}_{step_id}")
                delta_info = self.export_workspace_delta(task_id, attempt_ws)
                self.ledger.create_checkpoint(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    plan_revision=plan["revision"],
                    completed_steps=sorted(completed_step_ids),
                    pending_steps=pending_ids,
                    workspace_tree_sha=step_snap.workspace_tree_sha,
                    snapshot_path=str(step_snap.snapshot_path),
                    artifact_uri=delta_info.get("archive_path"),
                )

        except ApprovalRequiredInterrupt as apr_int:
            self._check_execution_fence(fence_check)
            # Seal CoW checkpoint and pause in WAITING_APPROVAL
            chk_snap = self.cow.create_snapshot(attempt_ws, label=f"{task_id}_wait_approval")
            delta_info = self.export_workspace_delta(task_id, attempt_ws)
            self.ledger.create_checkpoint(
                task_id=task_id,
                attempt_id=attempt_id,
                plan_revision=plan["revision"],
                completed_steps=sorted(completed_step_ids),
                pending_steps=[n.get("step_id", "") for n in dag_nodes if n.get("step_id", "") not in completed_step_ids],
                workspace_tree_sha=chk_snap.workspace_tree_sha,
                snapshot_path=str(chk_snap.snapshot_path),
                artifact_uri=delta_info.get("archive_path"),
            )
            self.ledger.update_attempt(
                attempt_id,
                status="PAUSED_APPROVAL",
                head_tree_sha=chk_snap.workspace_tree_sha,
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.WAITING_APPROVAL,
                reason_code="R3_APPROVAL_REQUIRED",
                attempt_id=attempt_id,
                workspace_tree_sha=chk_snap.workspace_tree_sha,
                fencing_token=fencing_token,
                payload={"approval_id": apr_int.approval_record["approval_id"]},
            )

        except PolicyBlockedError as pol_err:
            self._check_execution_fence(fence_check)
            # Roll back uncommitted CoW changes to last valid snapshot
            reverted_sha = self.cow.rollback_workspace(attempt_ws, base_snap_path)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=reverted_sha,
                failure_class="POLICY_BLOCKED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.FAILED,
                reason_code="POLICY_DENIED",
                attempt_id=attempt_id,
                workspace_tree_sha=reverted_sha,
                fencing_token=fencing_token,
                terminal_reason=str(pol_err),
            )

        except BudgetExceededError as budget_err:
            self._check_execution_fence(fence_check)
            forensic_snap = self.cow.create_snapshot(
                attempt_ws, label=f"{task_id}_budget_exhausted"
            )
            forensic_sha = forensic_snap.workspace_tree_sha
            forensic_path = str(forensic_snap.snapshot_path)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=forensic_sha,
                failure_class="BUDGET_EXCEEDED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.NEEDS_ATTENTION,
                reason_code="BUDGET_EXHAUSTED",
                attempt_id=attempt_id,
                workspace_tree_sha=forensic_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Task budget exhausted: {budget_err}",
                payload={
                    "forensic_snapshot_path": forensic_path,
                    "error": str(budget_err),
                },
            )

        except ConcurrencyFenceError:
            raise
        except Exception as crash_exc:
            self._check_execution_fence(fence_check)
            logger.error("Step execution crash in _execute_standard_dag: %s", crash_exc, exc_info=True)
            # Roll back dirty uncommitted files in attempt_ws to latest valid snapshot (FR-012a)
            latest_valid = self.ledger.get_latest_checkpoint(task_id)
            snap_to_restore = Path(latest_valid["snapshot_path"]) if latest_valid else base_snap_path
            reverted_sha = self.cow.rollback_workspace(attempt_ws, snap_to_restore)
            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=reverted_sha,
                failure_class="STEP_INTERRUPTED",
            )
            return self.ledger.transition_task(
                task_id,
                TaskState.RETRY_WAIT,
                reason_code="STEP_CRASH_COW_REVERTED",
                attempt_id=attempt_id,
                workspace_tree_sha=reverted_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Step crash: {crash_exc}",
                payload={"error": str(crash_exc), "restored_snapshot": str(snap_to_restore)},
            )

        return None

    def _dag_initial_verify(
        self,
        *,
        task: dict[str, Any],
        attempt_ws: Path,
        base_snap_path: Path,
        attempt_id: str,
        fencing_token: int,
        modified_files: list[str],
        fence_check: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        task_id = task["task_id"]
        self._check_execution_fence(fence_check)
        # Transition to VERIFYING and generate Proof-Carrying Artifact Bundle (FR-018, FR-022)
        head_sha = self.cow.compute_tree_sha(attempt_ws)
        self.ledger.transition_task(
            task_id,
            TaskState.VERIFYING,
            reason_code="EXECUTION_COMPLETE_VERIFYING",
            attempt_id=attempt_id,
            workspace_tree_sha=head_sha,
            fencing_token=fencing_token,
        )

        preflight = self._run_compiler_preflight(attempt_ws, modified_files)
        self._check_execution_fence(fence_check)
        if not preflight["passed"]:
            failure_digest = (
                f"Compiler Diagnostic Pre-Flight Failed ({preflight['error_count']} compiler/syntax error(s)):\n"
                f"{preflight['summary']}"
            )
            self.ledger.record_event(
                task_id=task_id,
                event_type="LSP_COMPILER_PREFLIGHT_FAILED",
                reason_code="COMPILER_SYNTAX_ERROR",
                attempt_id=attempt_id,
                workspace_tree_sha=head_sha,
                payload={
                    "error_count": preflight["error_count"],
                    "errors": [e.to_dict() if hasattr(e, "to_dict") else e for e in preflight["errors"]],
                    "summary": preflight["summary"],
                },
            )
            ver_outcome = {
                "passed": False,
                "verification_results": {
                    "test_output_excerpt": failure_digest,
                    "compiler_preflight": preflight,
                },
            }
        else:
            ver_outcome = self.proof_service.run_verification_and_build_proof(
                task_id=task_id,
                attempt_id=attempt_id,
                base_snapshot_path=base_snap_path,
                workspace_dir=attempt_ws,
                modified_files=modified_files,
                run_tests=True,
                authority_check=lambda: self._check_execution_fence(fence_check),
            )

        # Post-edit deterministic skill verification hooks (FR-039 / F-01)
        self._check_execution_fence(fence_check)
        if ver_outcome["passed"]:
            skill_ver = self._run_skill_verifications(
                task_id=task_id,
                attempt_id=attempt_id,
                attempt_ws=attempt_ws,
                modified_files=modified_files,
                task=task,
                workspace_tree_sha=head_sha,
            )
            if not skill_ver["passed"]:
                fail_msg = (
                    f"Skill Verification Hook Failed for '{skill_ver.get('failed_skill')}':\n"
                    f"{skill_ver.get('error_message')}\n"
                    f"Stdout: {skill_ver.get('result', {}).get('stdout', '')}\n"
                    f"Stderr: {skill_ver.get('result', {}).get('stderr', '')}"
                )
                ver_outcome = {
                    "passed": False,
                    "verification_results": {
                        "test_output_excerpt": fail_msg,
                        "skill_verification": skill_ver,
                    },
                }

        return ver_outcome

    def _dag_run_repair_loop(
        self,
        *,
        task: dict[str, Any],
        source_ws: Path,
        attempt_ws: Path,
        base_snap_path: Path,
        attempt_id: str,
        fencing_token: int,
        plan: dict[str, Any],
        dag_nodes: list[dict[str, Any]],
        completed_step_ids: set[str],
        modified_files: list[str],
        ver_outcome: dict[str, Any],
        fence_check: Callable[[], bool] | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int, str, str]:
        task_id = task["task_id"]
        repair_attempt = 0
        task_budget = TaskBudget.from_dict(task.get("budget"))
        constraints = task.get("constraints") or {}
        max_repair_retries = int(
            constraints.get("max_repair_attempts")
            or task_budget.max_retries_per_step
            or 2
        )
        budget_exceeded = False
        # B67: keep the last failure digest and applied patch for post-success reflection
        failure_digest = ""
        last_repair_patch_text = ""

        while not ver_outcome["passed"] and repair_attempt < max_repair_retries:
            self._check_execution_fence(fence_check)
            # Check budget limits
            tracker = getattr(self.router.cloud_provider, "budget_tracker", None)
            if tracker is not None:
                tracker.sync_with_task_budget(task_budget)
                if tracker.total_cost_usd >= tracker.max_cost_usd:
                    budget_exceeded = True
                    break
            if task_budget.max_cost_usd is not None and task_budget.max_cost_usd <= 0.0001:
                budget_exceeded = True
                break

            repair_attempt += 1

            raw_output = (
                ver_outcome.get("verification_results", {}).get("test_output_excerpt", "")
            )
            comp_result = self.router.compress_verbose_log(raw_output)
            failure_digest = comp_result.get("compressed_text", raw_output)

            blast_report = self.graphify.compute_blast_radius(attempt_ws, modified_files)

            # Transition state machine: VERIFYING -> RUNNING
            curr_sha = self.cow.compute_tree_sha(attempt_ws)
            self.ledger.transition_task(
                task_id,
                TaskState.RUNNING,
                reason_code="AUTONOMOUS_REPAIR_ATTEMPT",
                attempt_id=attempt_id,
                workspace_tree_sha=curr_sha,
                fencing_token=fencing_token,
                payload={
                    "repair_attempt": repair_attempt,
                    "max_retries": max_repair_retries,
                    "failure_digest": failure_digest[:500],
                },
            )

            try:
                patch_ops = self.generate_repair_patch(
                    task_id=task_id,
                    attempt_ws=attempt_ws,
                    failure_digest=failure_digest,
                    blast_report=blast_report,
                    modified_files=modified_files,
                )
            except BudgetExceededError:
                budget_exceeded = True
                break

            self._check_execution_fence(fence_check)
            # Apply repair patch operations to attempt_ws
            if patch_ops:
                repair_step_id = f"repair_{repair_attempt}"
                normalized_ops: list[dict[str, Any]] = []
                for op in patch_ops:
                    if "tool_id" in op and "args" in op:
                        normalized_ops.append(op)
                    elif "path" in op:
                        normalized_ops.append({
                            "tool_id": op.get("tool_id", "write_file"),
                            "args": {
                                "path": op["path"],
                                "content": op.get("content", ""),
                            },
                        })
                    elif "tool" in op:
                        normalized_ops.append({
                            "tool_id": op["tool"],
                            "args": op.get("args", {}),
                        })

                if normalized_ops:
                    try:
                        self.gateway.execute_code_mode_composition(
                            task_id=task_id,
                            attempt_id=attempt_id,
                            step_id=repair_step_id,
                            workspace_dir=attempt_ws,
                            operations=normalized_ops,
                            fencing_token=fencing_token,
                        )
                        for op in normalized_ops:
                            if op.get("tool_id") == "write_file" and "path" in op.get("args", {}):
                                file_p = str(op["args"]["path"])
                                if file_p not in modified_files:
                                    modified_files.append(file_p)
                                last_repair_patch_text = str(op["args"].get("content", ""))[:2000]
                    except BudgetExceededError:
                        budget_exceeded = True
                        break

            self._check_execution_fence(fence_check)
            # Transition state machine: RUNNING -> VERIFYING
            curr_sha = self.cow.compute_tree_sha(attempt_ws)
            self.ledger.transition_task(
                task_id,
                TaskState.VERIFYING,
                reason_code="REPAIR_VERIFICATION_ATTEMPT",
                attempt_id=attempt_id,
                workspace_tree_sha=curr_sha,
                fencing_token=fencing_token,
                payload={"repair_attempt": repair_attempt},
            )

            # Re-execute verification
            preflight = self._run_compiler_preflight(attempt_ws, modified_files)
            self._check_execution_fence(fence_check)
            if not preflight["passed"]:
                failure_digest = (
                    f"Compiler Diagnostic Pre-Flight Failed ({preflight['error_count']} compiler/syntax error(s)):\n"
                    f"{preflight['summary']}"
                )
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="LSP_COMPILER_PREFLIGHT_FAILED",
                    reason_code="COMPILER_SYNTAX_ERROR",
                    attempt_id=attempt_id,
                    workspace_tree_sha=curr_sha,
                    payload={
                        "error_count": preflight["error_count"],
                        "errors": [e.to_dict() if hasattr(e, "to_dict") else e for e in preflight["errors"]],
                        "summary": preflight["summary"],
                    },
                )
                ver_outcome = {
                    "passed": False,
                    "verification_results": {
                        "test_output_excerpt": failure_digest,
                        "compiler_preflight": preflight,
                    },
                }
            else:
                ver_outcome = self.proof_service.run_verification_and_build_proof(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    base_snapshot_path=base_snap_path,
                    workspace_dir=attempt_ws,
                    modified_files=modified_files,
                    run_tests=True,
                    authority_check=lambda: self._check_execution_fence(fence_check),
                )

            self._check_execution_fence(fence_check)
            # Re-execute skill verification in repair loop
            if ver_outcome["passed"]:
                skill_ver = self._run_skill_verifications(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    attempt_ws=attempt_ws,
                    modified_files=modified_files,
                    task=task,
                    workspace_tree_sha=curr_sha,
                )
                if not skill_ver["passed"]:
                    fail_msg = (
                        f"Skill Verification Hook Failed for '{skill_ver.get('failed_skill')}':\n"
                        f"{skill_ver.get('error_message')}\n"
                        f"Stdout: {skill_ver.get('result', {}).get('stdout', '')}\n"
                        f"Stderr: {skill_ver.get('result', {}).get('stderr', '')}"
                    )
                    ver_outcome = {
                        "passed": False,
                        "verification_results": {
                            "test_output_excerpt": fail_msg,
                            "skill_verification": skill_ver,
                        },
                    }

        self._check_execution_fence(fence_check)
        if not ver_outcome["passed"]:
            forensic_snap = self.cow.create_snapshot(
                attempt_ws, label=f"{task_id}_repair_exhausted_att{repair_attempt}"
            )
            forensic_sha = forensic_snap.workspace_tree_sha
            forensic_path = str(forensic_snap.snapshot_path)

            pending_steps = [
                n.get("step_id", "")
                for n in dag_nodes
                if n.get("step_id", "") not in completed_step_ids
            ]
            delta_info = self.export_workspace_delta(task_id, attempt_ws)
            self.ledger.create_checkpoint(
                task_id=task_id,
                attempt_id=attempt_id,
                plan_revision=plan["revision"],
                completed_steps=sorted(completed_step_ids),
                pending_steps=pending_steps,
                workspace_tree_sha=forensic_sha,
                snapshot_path=forensic_path,
                artifact_uri=delta_info.get("archive_path"),
            )

            if budget_exceeded:
                failure_class = "BUDGET_EXCEEDED"
                reason_code = "BUDGET_EXHAUSTED"
            else:
                failure_class = "REPAIR_RETRIES_EXHAUSTED"
                reason_code = "REPAIR_RETRIES_EXHAUSTED"

            self.ledger.update_attempt(
                attempt_id,
                status="FAILED",
                head_tree_sha=forensic_sha,
                failure_class=failure_class,
            )
            terminated = self.ledger.transition_task(
                task_id,
                TaskState.NEEDS_ATTENTION,
                reason_code=reason_code,
                attempt_id=attempt_id,
                workspace_tree_sha=forensic_sha,
                fencing_token=fencing_token,
                terminal_reason=f"Autonomous repair failed after {repair_attempt} attempt(s): {failure_class}",
                payload={
                    "repair_attempts": repair_attempt,
                    "max_retries": max_repair_retries,
                    "forensic_snapshot_path": forensic_path,
                    "verification_results": ver_outcome["verification_results"],
                    "modified_files": modified_files,
                },
            )
            return ver_outcome, terminated, repair_attempt, failure_digest, last_repair_patch_text

        return ver_outcome, None, repair_attempt, failure_digest, last_repair_patch_text

    def _dag_publish_and_reflect(
        self,
        *,
        task: dict[str, Any],
        source_ws: Path,
        attempt_ws: Path,
        base_snap_path: Path,
        attempt_id: str,
        fencing_token: int,
        modified_files: list[str],
        ver_outcome: dict[str, Any],
        repair_attempt: int,
        failure_digest: str,
        last_repair_patch_text: str,
        fence_check: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        task_id = task["task_id"]
        # Publish only the verified delta into source_ws (B01): preserve Git metadata,
        # local Hex state, venvs, and concurrent user work; stop on conflict.
        if modified_files:
            try:
                self._check_execution_fence(fence_check)
                self.cow.publish_delta(base_snap_path, attempt_ws, source_ws)
            except PublicationConflictError as conflict:
                forensic_snap = self.cow.create_snapshot(
                    attempt_ws, label=f"{task_id}_publication_conflict"
                )
                self.ledger.update_attempt(
                    attempt_id,
                    status="FAILED",
                    head_tree_sha=forensic_snap.workspace_tree_sha,
                    failure_class="PUBLICATION_CONFLICT",
                )
                return self.ledger.transition_task(
                    task_id,
                    TaskState.NEEDS_ATTENTION,
                    reason_code="PUBLICATION_CONFLICT",
                    attempt_id=attempt_id,
                    workspace_tree_sha=forensic_snap.workspace_tree_sha,
                    fencing_token=fencing_token,
                    terminal_reason=str(conflict),
                    payload={
                        "conflicting_paths": conflict.conflicts,
                        "forensic_snapshot_path": str(forensic_snap.snapshot_path),
                        "modified_files": modified_files,
                    },
                )

        self._check_execution_fence(fence_check)
        head_sha = self.cow.compute_tree_sha(attempt_ws)
        self.ledger.update_attempt(attempt_id, status="SUCCEEDED", head_tree_sha=head_sha)
        ast_impact_dict = ver_outcome.get("ast_impact") or {}
        cited_nodes = list(
            dict.fromkeys(
                (ast_impact_dict.get("modified_symbols") or []) + list(modified_files)
            )
        )
        mem_outcome = "corrected" if repair_attempt > 0 else "useful"
        # Record episodic memory summary linked to Graphify AST nodes (FR-032)
        self.memory.write_memory(
            scope="episodic",
            project_id=task.get("project_id") or "default",
            subject=f"Task {task_id} succeeded",
            content=f"Goal '{task['goal']}' verified with proof {ver_outcome['proof']['proof_id']} and tree SHA {head_sha[:12]}.",
            provenance={"task_id": task_id, "proof_id": ver_outcome["proof"]["proof_id"]},
            source_nodes=cited_nodes,
            outcome=mem_outcome,
            workspace_dir=source_ws,
        )

        # Record harness2 experience if supplied in constraints or task payload
        task_constraints = task.get("constraints") or {}
        exp_payload = task_constraints.get("experience") or task.get("experience")
        if exp_payload and isinstance(exp_payload, dict):
            exp_domain = task.get("domain") or task_constraints.get("domain") or "general"
            exp_why = (
                task_constraints.get("experience_why")
                or task.get("experience_why")
                or f"Task {task_id} verified with proof {ver_outcome['proof']['proof_id']}."
            )
            exp_label = task_constraints.get("experience_label") or task.get("experience_label") or task_id
            exp_entry = self.record_task_experience(
                task_id=task_id,
                domain=exp_domain,
                experience=exp_payload,
                why=exp_why,
                label=exp_label,
            )
            if exp_entry:
                self.ledger.record_event(
                    task_id=task_id,
                    event_type="HARNESS2_EXPERIENCE_RECORDED",
                    reason_code="EXPERIENCE_STORED",
                    attempt_id=attempt_id,
                    workspace_tree_sha=head_sha,
                    payload={
                        "task_id": task_id,
                        "domain": exp_domain,
                        "cue": exp_payload.get("cue"),
                        "lesson": exp_payload.get("lesson"),
                        "evidence": exp_payload.get("evidence"),
                        "entry_path": str(exp_entry),
                    },
                )

        # Autonomous Friction Reflection with Hardware Gating (PRD Section 7.3)
        # B67: write lessons into the real workspace (the CoW clone is unpublished
        # and its .hex tree is excluded from publish_delta) with the failure digest
        # and applied patch as evidence.
        if repair_attempt >= 3:
            try:
                self._handle_post_task_reflection(
                    task_id=task_id,
                    goal=task.get("goal") or "",
                    workspace_root=source_ws,
                    repair_attempts=repair_attempt,
                    error_traces=[failure_digest] if failure_digest else [],
                    modified_files=list(modified_files),
                    source_nodes=cited_nodes,
                    final_patch=last_repair_patch_text,
                )
            except Exception as e:
                logger.warning("Post-task friction reflection failed: %s", e)

        # Wire promotion checks into task completion (Plan 33-03 Task 1)
        try:
            lifecycle = getattr(self.memory, "lifecycle_mgr", None)
            if lifecycle is None:
                from harness_core.cognition.memory import MemoryLifecycleManager

                lifecycle = MemoryLifecycleManager(workspace_root=attempt_ws)
            if lifecycle and hasattr(lifecycle, "check_promotions"):
                candidates = lifecycle.check_promotions()
                for cand in candidates:
                    lifecycle.promote_entry(cand["id"], target=_promotion_target_for(cand))
        except Exception as e:
            logger.warning("Post-task memory promotion check failed: %s", e)

        self._check_execution_fence(fence_check)
        completed = self.ledger.transition_task(
            task_id,
            TaskState.SUCCEEDED,
            reason_code="PROOF_VERIFIED",
            attempt_id=attempt_id,
            workspace_tree_sha=head_sha,
            fencing_token=fencing_token,
            payload={
                "proof_id": ver_outcome["proof"]["proof_id"],
                "repair_attempts": repair_attempt,
            },
        )
        self._notify_team_state(task_id, TaskState.SUCCEEDED.value)
        self._commit_verified_team_turn(
            task_id=task_id,
            attempt_id=attempt_id,
            workspace_dir=attempt_ws,
            base_snapshot_path=base_snap_path,
            proof=ver_outcome["proof"],
        )
        return completed

    def _execute_standard_dag(
        self,
        task: dict[str, Any],
        source_ws: Path,
        worker_id: str,
        lease_info: dict[str, Any] | None = None,
        fence_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        prep = self._dag_prepare_attempt(task, source_ws, worker_id, lease_info, fence_check)
        early = self._dag_run_step_loop(
            task=task,
            attempt_ws=prep["attempt_ws"],
            base_snap_path=prep["base_snap_path"],
            attempt_id=prep["attempt_id"],
            fencing_token=prep["fencing_token"],
            plan=prep["plan"],
            completed_step_ids=prep["completed_step_ids"],
            dag_nodes=prep["dag_nodes"],
            modified_files=prep["modified_files"],
            replan_count=prep["replan_count"],
            max_replans=prep["max_replans"],
            fence_check=fence_check,
        )
        if early is not None:
            return early
        ver_outcome = self._dag_initial_verify(
            task=task,
            attempt_ws=prep["attempt_ws"],
            base_snap_path=prep["base_snap_path"],
            attempt_id=prep["attempt_id"],
            fencing_token=prep["fencing_token"],
            modified_files=prep["modified_files"],
            fence_check=fence_check,
        )
        ver_outcome, early_repair, repair_attempt, failure_digest, last_patch = self._dag_run_repair_loop(
            task=task,
            source_ws=source_ws,
            attempt_ws=prep["attempt_ws"],
            base_snap_path=prep["base_snap_path"],
            attempt_id=prep["attempt_id"],
            fencing_token=prep["fencing_token"],
            plan=prep["plan"],
            dag_nodes=prep["dag_nodes"],
            completed_step_ids=prep["completed_step_ids"],
            modified_files=prep["modified_files"],
            ver_outcome=ver_outcome,
            fence_check=fence_check,
        )
        if early_repair is not None:
            return early_repair
        return self._dag_publish_and_reflect(
            task=task,
            source_ws=source_ws,
            attempt_ws=prep["attempt_ws"],
            base_snap_path=prep["base_snap_path"],
            attempt_id=prep["attempt_id"],
            fencing_token=prep["fencing_token"],
            modified_files=prep["modified_files"],
            ver_outcome=ver_outcome,
            repair_attempt=repair_attempt,
            failure_digest=failure_digest,
            last_repair_patch_text=last_patch,
            fence_check=fence_check,
        )
