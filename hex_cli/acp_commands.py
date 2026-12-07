"""ACP slash-command dispatcher and handlers."""

from __future__ import annotations

import time
from typing import Any

from harness_core.client.acp_history import ACPSession, _normalize_session_mode


class ACPCommandsMixin:
    """Mixin implementing session/command slash-command execution for ACPServer."""

    def _handle_session_command(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId") or params.get("session_id", "default")
        command_raw = (params.get("command") or "").strip()
        args = (params.get("args") or "").strip()

        if not command_raw:
            raise ValueError("command parameter is required")

        cmd = command_raw.split()[0].lower()
        if not args and len(command_raw.split()) > 1:
            args = command_raw[len(cmd):].strip()

        with self._lock:
            sess = self.sessions.get(sid)
        if sess is None:
            sess = ACPSession(session_id=sid, workspace_root=self.workspace_root)
            self.sessions[sid] = sess
            self._persist_session(sess)

        handlers = self._command_handlers()

        handler = handlers.get(cmd)
        if handler is None:
            from harness_core.client.command_catalog import load_catalog

            for spec in load_catalog():
                if spec.supported_on("acp") and cmd in spec.all_names():
                    handler = handlers.get(spec.name)
                    break
        if handler is None:
            return {
                "sessionId": sid,
                "command": cmd,
                "output": f"Unknown command: {cmd}. Type /help for available commands.",
                "isError": True,
            }

        metadata: dict[str, Any] = {}
        try:
            result = handler(sess, args)
            if isinstance(result, dict):
                output = result["output"]
                is_error = bool(result.get("isError", False))
                if not is_error:
                    metadata = {
                        key: result[key]
                        for key in ("model", "provider", "mode")
                        if result.get(key) is not None
                    }
            else:
                output = result
                is_error = False
        except Exception as exc:
            output = f"Command failed: {exc}"
            is_error = True

        return {
            "sessionId": sid,
            "command": cmd,
            "output": output,
            "isError": is_error,
            **metadata,
        }

    # ------------------------------------------------------------------
    # Slash-command implementations. Every handler performs the operation
    # it reports (or raises); none may emit a fabricated success message.
    # Availability is declared in the shared command_catalog.json (F06).
    # ------------------------------------------------------------------

    def _command_handlers(self) -> dict[str, Any]:
        return {
            "/help": self._cmd_help,
            "/mode": self._cmd_mode,
            "/m": self._cmd_mode,
            "/plan": self._cmd_plan,
            "/ask": self._cmd_plan,
            "/agent": self._cmd_agent,
            "/code": self._cmd_code,
            "/chat": self._cmd_chat,
            "/status": self._cmd_status,
            "/doctor": self._cmd_doctor,
            "/skills": self._cmd_skills,
            "/skill": self._cmd_skill,
            "/blast": self._cmd_blast,
            "/graph": self._cmd_blast,
            "/proof": self._cmd_proof,
            "/model": self._cmd_model,
            "/budget": self._cmd_budget,
            "/subagents": self._cmd_subagents,
            "/react": self._cmd_react,
            "/loop": self._cmd_react,
            "/diff": self._cmd_diff,
            "/sbs": self._cmd_sbs,
            "/scan": self._cmd_scan,
            "/scan-skill": self._cmd_scan,
            "/quota": self._cmd_quota,
            "/antigravity": self._cmd_quota,
            "/ag": self._cmd_quota,
            "/memory": self._cmd_memory,
            "/mem": self._cmd_memory,
            "/remember": self._cmd_remember,
            "/reflect": self._cmd_reflect,
            "/lessons": self._cmd_reflect,
            "/search": self._cmd_search,
            "/recipe": self._cmd_recipe,
            "/lsp": self._cmd_lsp,
            "/compiler": self._cmd_lsp,
            "/fork": self._cmd_fork,
            "/compressor": self._cmd_compressor,
            "/comp": self._cmd_compressor,
            "/rollback": self._cmd_rollback,
        }

    def _cmd_help(self, sess: ACPSession, args: str) -> str:
        from harness_core.client.command_catalog import render_help

        return render_help("acp")

    def _cmd_status(self, sess: ACPSession, args: str) -> str:
        lines = [
            f"Session ID: {sess.session_id}",
            f"Workspace: {sess.workspace_root}",
            f"Model: {sess.model}",
            f"Turns completed: {len(sess.history)}",
        ]
        if sess.last_task_id:
            lines.append(f"Last task: {sess.last_task_id}")
            ledger = getattr(self.orchestrator, "ledger", None)
            if ledger is not None:
                task = ledger.get_task(sess.last_task_id)
                if task:
                    lines.append(f"Last task status: {task.get('status')}")
        else:
            lines.append("Last task: none")
        return "\n".join(lines)

    def _cmd_doctor(self, sess: ACPSession, args: str) -> str:
        from harness_core.client.doctor import HexDoctor

        doc = HexDoctor(
            workspace_root=self.workspace_root,
            data_dir=getattr(self.orchestrator, "data_dir", None),
        )
        report = doc.run_diagnostics(fix="--fix" in args)
        return report.format_summary(color=False)

    def _cmd_skills(self, sess: ACPSession, args: str) -> str:
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("Skill registry unavailable: orchestrator has no ledger.")
        skills = ledger.list_skills()
        if not skills:
            return "No skills registered in the ledger."
        lines = [f"Registered Skills ({len(skills)}):"]
        for s in skills[:20]:
            name = s.get("name") or s.get("skill_id")
            scan = s.get("scan") or {}
            gate = (
                s.get("gate_decision")
                or scan.get("gate_decision")
                or s.get("risk_gate")
                or "unknown"
            )
            status = s.get("status") or "unknown"
            lines.append(f"  • {name} (gate: {gate}, status: {status})")
        return "\n".join(lines)

    def _cmd_skill(self, sess: ACPSession, args: str) -> str:
        """/skill enable|disable <name>: flips the ledger lifecycle status that
        SkillSpector enforces at execution time (non-active skills are rejected
        with SKILLSPECTOR_BLOCK)."""
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("Skill registry unavailable: orchestrator has no ledger.")
        parts = args.strip().split(maxsplit=1)
        if len(parts) != 2 or parts[0] not in ("enable", "disable"):
            raise ValueError("Usage: /skill enable <name>  |  /skill disable <name>")
        action, name = parts[0], parts[1].strip()
        skills = ledger.list_skills()
        match = next(
            (
                s
                for s in skills
                if (s.get("name") or s.get("skill_id") or "").lower() == name.lower()
                or s.get("skill_id") == name
            ),
            None,
        )
        if match is None:
            raise ValueError(f"Unknown skill: {name}")
        skill_id = match.get("skill_id") or match.get("name")
        status = (match.get("status") or "unknown").lower()
        skill_name = match.get("name") or skill_id

        if action == "disable":
            if status in ("disabled",):
                return f"Skill {skill_name} is already disabled."
            if status not in ("active", "pinned"):
                raise ValueError(
                    f"Skill {skill_name} cannot be disabled from status '{status}'."
                )
            ledger.set_skill_status(skill_id, "disabled")
            return f"Skill {skill_name} disabled. Running tasks with it will be rejected (SKILLSPECTOR_BLOCK)."

        # enable
        if status in ("active", "pinned"):
            return f"Skill {skill_name} is already enabled."
        if status == "quarantined":
            raise ValueError(
                f"Skill {skill_name} is quarantined by SkillSpector and cannot be "
                "enabled until a passing re-scan."
            )
        if status == "candidate":
            raise ValueError(
                f"Skill {skill_name} is a candidate and has not been approved yet."
            )
        if status != "disabled":
            raise ValueError(f"Skill {skill_name} has unknown status '{status}'.")
        ledger.set_skill_status(skill_id, "active")
        return f"Skill {skill_name} enabled."

    def _cmd_blast(self, sess: ACPSession, args: str) -> str:
        graphify = getattr(self.orchestrator, "graphify", None)
        if graphify is None:
            raise ValueError("Graphify adapter not initialized on this orchestrator.")
        target = args.strip()
        ws = sess.workspace_root
        if target in ("--html", "html"):
            out_path = ws / ".hex" / "architecture_tree.html"
            saved = graphify.export_interactive_html(out_path, workspace_dir=ws)
            return f"Interactive architecture tree exported to: {saved}"
        graphify.build_or_refresh(ws)
        if not target or target.endswith((".py", ".ts", ".tsx", ".js", ".go", ".rs")):
            files = [target] if target else list(graphify.symbols_by_file.keys())[:2]
            data = graphify.compute_blast_radius(ws, files).to_dict()
        else:
            q = graphify.query_symbol(target)
            data = {
                "modified_files": [f"{d['file']}:{d['qualified_name']}" for d in q.get("definitions", [])] or [target],
                "direct_callers": [c["qualified_name"] for c in q.get("hop1_callers", [])],
                "transitive_callers": [c["qualified_name"] for c in q.get("hop2_callers", [])],
            }
        lines = [f"Blast radius for {target or 'workspace sample'}:"]
        lines.append(f"  Modified: {', '.join(data.get('modified_files') or []) or 'none'}")
        lines.append(f"  Direct callers ({len(data.get('direct_callers') or [])}): {', '.join((data.get('direct_callers') or [])[:10]) or 'none'}")
        lines.append(f"  Transitive callers ({len(data.get('transitive_callers') or [])}): {', '.join((data.get('transitive_callers') or [])[:10]) or 'none'}")
        return "\n".join(lines)

    def _cmd_proof(self, sess: ACPSession, args: str) -> str:
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None:
            raise ValueError("Ledger unavailable: cannot inspect proof artifacts.")
        tid = args.strip() or sess.last_task_id
        if not tid:
            tasks = ledger.list_tasks(limit=1)
            tid = tasks[0]["task_id"] if tasks else None
        if not tid:
            return "No task available for proof inspection."
        proof = ledger.get_proof_bundle(tid)
        if not proof:
            return f"No Proof-Carrying Artifact bundle found for task {tid}."
        lines = [
            f"Proof bundle {proof['proof_id']} (task {proof['task_id']}):",
            f"  Workspace SHA:    {proof['workspace_tree_sha']}",
            f"  Git diff SHA:     {proof['git_diff_sha']}",
            f"  Ledger signature: {proof['ledger_signature']}",
        ]
        if hasattr(ledger, "verify_chain_integrity"):
            report = ledger.verify_chain_integrity(tid)
            state = "VALID" if report.valid else f"INVALID ({len(report.errors)} errors)"
            lines.append(f"  Event chain: {state} ({report.verified_events} events verified)")
        return "\n".join(lines)

    def _apply_session_mode(self, sess: ACPSession, target_mode: str, note: str = "") -> dict[str, Any]:
        mode = _normalize_session_mode(target_mode)
        sess.mode = mode
        sess.updated_at = time.time()
        self._persist_session(sess)
        msg = f"Active mode switched to: {mode}"
        if note:
            msg = f"{msg}. {note}"
        self._emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sess.session_id,
                "updateType": "mode",
                "mode": mode,
            },
        })
        return {
            "output": msg,
            "mode": mode,
        }

    def _cmd_mode(self, sess: ACPSession, args: str) -> dict[str, Any]:
        clean = args.strip()
        if not clean:
            return {
                "output": f"Active mode: {sess.mode} (available: plan, agent, code, chat)",
                "mode": sess.mode,
            }
        return self._apply_session_mode(sess, clean)

    def _cmd_plan(self, sess: ACPSession, args: str) -> dict[str, Any]:
        task_note = args.strip()
        note = f"Ready to plan: {task_note}" if task_note else "Read-only planning and specification enabled."
        return self._apply_session_mode(sess, "plan", note=note)

    def _cmd_agent(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "agent", note="Autonomous execution enabled.")

    def _cmd_code(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "code", note="Direct code synthesis enabled.")

    def _cmd_chat(self, sess: ACPSession, args: str) -> dict[str, Any]:
        return self._apply_session_mode(sess, "chat", note="General chat mode enabled.")

    def _cmd_model(self, sess: ACPSession, args: str) -> dict[str, Any]:
        if not args:
            router = getattr(self.orchestrator, "router", None)
            current = getattr(router, "cloud_model_id", None) or sess.model
            provider = getattr(getattr(router, "cloud_provider", None), "provider_id", None)
            return {
                "output": f"Active model: {current} (session profile: {sess.model})",
                "model": current,
                "provider": provider,
            }
        if not hasattr(self.orchestrator, "set_active_model"):
            raise ValueError("Model switching unavailable: orchestrator has no set_active_model.")
        prov, final_id, _saved = self.orchestrator.set_active_model(args, durable=False)
        sess.model = final_id
        return {
            "output": f"Active model switched to: {final_id} (provider: {prov}; session-only)",
            "model": final_id,
            "provider": prov,
        }

    def _cmd_budget(self, sess: ACPSession, args: str) -> str:
        router = getattr(self.orchestrator, "router", None)
        tracker = getattr(router, "budget_tracker", None)
        if tracker is None:
            tracker = getattr(getattr(router, "cloud_provider", None), "budget_tracker", None)
        if tracker is None:
            raise ValueError("Budget telemetry unavailable: no active provider budget tracker.")
        spent = getattr(tracker, "total_usd_spent", 0.0)
        lines = [f"Provider budget telemetry:", f"  Lifetime spend: ${spent:.4f} USD"]
        for attr, label in (("total_tokens_in", "Input tokens"), ("total_tokens_out", "Output tokens")):
            val = getattr(tracker, attr, None)
            if val is not None:
                lines.append(f"  {label}: {val:,}")
        return "\n".join(lines)

    def _cmd_subagents(self, sess: ACPSession, args: str) -> str:
        mgr = getattr(self.orchestrator, "subagent_manager", None)
        if mgr is None:
            raise ValueError("Subagent manager not initialized on this orchestrator.")
        active = mgr.list_active_subagents()
        if not active:
            return "No active or historical subagents found."
        lines = [f"Subagent registry ({len(active)}):"]
        for sa in active:
            lines.append(
                f"  • {sa['subagent_id']} role={sa['role']} depth={sa['depth']} "
                f"status={sa['status']} calls={sa['tool_calls_count']} goal={sa['goal'][:60]}"
            )
        return "\n".join(lines)

    def _cmd_react(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "react_enabled"):
            raise ValueError("ReAct mode control unavailable on this orchestrator.")
        arg_lower = args.lower()
        if arg_lower == "off":
            self.orchestrator.react_enabled = False
        elif arg_lower == "on":
            self.orchestrator.react_enabled = True
        else:
            self.orchestrator.react_enabled = not self.orchestrator.react_enabled
        state = "ENABLED" if self.orchestrator.react_enabled else "DISABLED"
        return f"Autonomous ReAct loop: {state}"

    def _cmd_diff(self, sess: ACPSession, args: str) -> str:
        import subprocess

        git_diff = subprocess.check_output(
            ["git", "diff", "--stat"],
            cwd=sess.workspace_root,
            text=True,
            timeout=5,
        )
        return git_diff.strip() or "No uncommitted modifications in active workspace."

    def _cmd_sbs(self, sess: ACPSession, args: str) -> str:
        import subprocess

        target_file = args.strip()
        if not target_file:
            raise ValueError("Usage: /sbs <filepath>")
        path = sess.workspace_root / target_file
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {target_file}")
        diff = subprocess.check_output(
            ["git", "diff", "--", target_file],
            cwd=sess.workspace_root,
            text=True,
            timeout=5,
        )
        return diff.strip() or f"No uncommitted changes for {target_file}."

    def _cmd_scan(self, sess: ACPSession, args: str) -> str:
        path_str = args.strip()
        if not path_str:
            raise ValueError("Usage: /scan <skill_bundle_directory>")
        scanner = getattr(self.orchestrator, "scanner", None)
        if scanner is None:
            raise ValueError("SkillSpector scanner unavailable on this orchestrator.")
        scan_dir = (sess.workspace_root / path_str).resolve()
        if not scan_dir.is_dir():
            raise FileNotFoundError(f"Skill bundle directory not found: {scan_dir}")
        res = scanner.scan_and_register_skill(scan_dir)
        scan = res.get("scan") or {}
        gate = scan.get("gate_decision", "UNKNOWN")
        score = scan.get("risk_score", 0)
        return (
            f"SkillSpector scan complete: {res.get('name')} ({res.get('skill_id')}) "
            f"→ gate: {gate} (risk score: {score}/100)"
        )

    def _cmd_quota(self, sess: ACPSession, args: str) -> str:
        from harness_core.providers.antigravity_provider import (
            AntigravityModelProvider,
            AntigravityOAuthManager,
        )

        mgr = AntigravityOAuthManager()
        cred = mgr.resolve_credential(auto_refresh=False)
        if not cred or not (cred.access_token or cred.refresh_token):
            return (
                "Antigravity status: unauthenticated.\n"
                "Run `hex auth antigravity --auth-url` or sign in to the Antigravity IDE."
            )
        lines = ["Antigravity status: authenticated", f"  Credential source: {cred.source}"]
        if cred.project_id:
            lines.append(f"  Project ID: {cred.project_id}")
        prov = getattr(getattr(self.orchestrator, "router", None), "cloud_provider", None)
        if not isinstance(prov, AntigravityModelProvider):
            prov = AntigravityModelProvider(oauth_manager=mgr)
        try:
            snap = prov.fetch_quota_status()
            lines.append(f"  Plan tier: {snap.plan_name}")
            if snap.available_prompt_credits is not None:
                lines.append(f"  Prompt credits: {snap.available_prompt_credits:,}")
            for m in snap.models or []:
                rem_pct = round(m.remaining_fraction * 100.0, 1)
                reset = f" (resets {m.reset_time})" if m.reset_time else ""
                lines.append(f"  • {m.model_id}: {rem_pct}% remaining{reset}")
        except Exception as exc:
            lines.append(f"  Live quota probe failed: {exc}")
        return "\n".join(lines)

    def _cmd_memory(self, sess: ACPSession, args: str) -> str:
        from harness_core.storage import compute_project_id

        memory = getattr(self.orchestrator, "memory", None)
        if memory is None:
            raise ValueError("Governed memory service unavailable on this orchestrator.")
        items = memory.retrieve_memories(
            project_id=compute_project_id(sess.workspace_root),
            query=args.strip(),
            workspace_dir=sess.workspace_root,
        )
        if not items:
            return f"No governed memories matched '{args.strip()}'." if args.strip() else "No governed memories recorded for this project."
        lines = [f"Governed memories ({len(items)}):"]
        for m in items[:20]:
            stale = " [stale]" if m.get("is_stale") else ""
            lines.append(f"  • {m.get('memory_id')} '{m.get('subject')}': {str(m.get('content'))[:120]}{stale}")
        return "\n".join(lines)

    def _cmd_remember(self, sess: ACPSession, args: str) -> str:
        from harness_core.storage import compute_project_id

        if ":" not in args:
            raise ValueError("Usage: /remember <subject>: <content>")
        memory = getattr(self.orchestrator, "memory", None)
        if memory is None:
            raise ValueError("Governed memory service unavailable on this orchestrator.")
        subject, content = args.split(":", 1)
        if not subject.strip() or not content.strip():
            raise ValueError("Usage: /remember <subject>: <content> (both parts required)")
        mem = memory.write_memory(
            scope="project",
            project_id=compute_project_id(sess.workspace_root),
            subject=subject.strip(),
            content=content.strip(),
            workspace_dir=sess.workspace_root,
        )
        return f"Stored governed project memory {mem['memory_id']} ('{mem['subject']}')."

    def _cmd_reflect(self, sess: ACPSession, args: str) -> str:
        graphify = getattr(self.orchestrator, "graphify", None)
        if graphify is None or not hasattr(graphify, "reflect_work_memory"):
            raise ValueError("Graphify work-memory reflection unavailable.")
        res = graphify.reflect_work_memory(sess.workspace_root)
        md = (res.get("lessons_markdown") or "").strip()
        header = f"Work-memory reflection ({res.get('lessons_path')}):"
        return f"{header}\n{md}" if md else f"{header}\nNo work-memory outcomes recorded yet."

    def _cmd_search(self, sess: ACPSession, args: str) -> str:
        query = args.strip()
        if not query:
            raise ValueError("Usage: /search <query>")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "search_tasks"):
            raise ValueError("Task journal search unavailable: orchestrator has no FTS5 ledger.")
        results = ledger.search_tasks(query)
        if not results:
            return f"No tasks matched '{query}'."
        lines = [f"FTS5 search results ({len(results)}):"]
        for r in results:
            lines.append(f"  • [{r.get('task_id')}] ({r.get('status')}) score={r.get('score')}: {r.get('snippet')}")
        return "\n".join(lines)

    def _cmd_recipe(self, sess: ACPSession, args: str) -> str:
        from harness_core.capabilities.recipes import detect_recipe

        rcp = detect_recipe(sess.workspace_root)
        if not rcp:
            return f"No build/test recipe detected in {sess.workspace_root}."
        return (
            f"Detected recipe: {rcp.name} ({rcp.kind})\n"
            f"  Bootstrap: {rcp.bootstrap or 'None'}\n"
            f"  Build:     {rcp.build or 'None'}\n"
            f"  Test:      {rcp.test}\n"
            f"  Start:     {rcp.start or 'None'}"
        )

    def _cmd_lsp(self, sess: ACPSession, args: str) -> str:
        from harness_core.lsp.registry import LanguageServerRegistry

        tokens = args.strip().split()
        subaction = tokens[0].lower() if tokens else "status"
        reg = LanguageServerRegistry()
        if subaction in ("diag", "diagnostics"):
            mgr = getattr(self.orchestrator, "lsp_manager", None)
            if mgr is None:
                raise ValueError("LSP diagnostics unavailable: no LSP manager on this orchestrator.")
            target_file = tokens[1] if len(tokens) > 1 else None
            if target_file:
                f_path = (sess.workspace_root / target_file).resolve()
                if not f_path.is_file():
                    raise FileNotFoundError(f"File not found: {target_file}")
                mgr.sync_file(f_path)
                diags = mgr.get_diagnostics(file_path=f_path)
            else:
                diags = mgr.get_diagnostics()
            errors = [d for d in diags if d.severity == 1]
            warnings = [d for d in diags if d.severity == 2]
            lines = [f"LSP diagnostics: {len(errors)} errors, {len(warnings)} warnings, {len(diags)} total"]
            for d in diags[:30]:
                sev = "ERROR" if d.severity == 1 else "WARN"
                lines.append(f"  [{sev}] {d.file_path}:{d.line + 1}:{d.character + 1} {d.message}")
            return "\n".join(lines)
        specs = reg.get_all_specs()
        detected = {s.language_id for s in reg.detect_workspace_servers(sess.workspace_root)}
        lines = ["Language server status (* = detected in workspace):"]
        for spec in specs:
            installed = "installed" if spec.resolve_binary() else "not found"
            mark = "*" if spec.language_id in detected else " "
            lines.append(f"  {mark} {spec.language_id:<12} {spec.server_name:<26} [{installed}]")
        return "\n".join(lines)

    def _resolve_task_id(self, sess: ACPSession, args: str) -> str:
        tid = args.strip() or sess.last_task_id
        if not tid:
            raise ValueError("No task specified and no task has run in this session. Usage: pass a task_id.")
        return tid

    def _cmd_fork(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "fork_speculative_branches"):
            raise ValueError("Speculative forking unavailable on this orchestrator.")
        tid = self._resolve_task_id(sess, args)
        res = self.orchestrator.fork_speculative_branches(
            tid,
            branch_strategies=[{"name": "speculative_branch_a"}, {"name": "speculative_branch_b"}],
        )
        winner = res.get("winner_branch_id") or res.get("winning_branch") or res.get("status") or "completed"
        return f"Speculative branches evaluated for {tid}. Promoted: {winner}"

    def _cmd_compressor(self, sess: ACPSession, args: str) -> str:
        router = getattr(self.orchestrator, "router", None)
        if router is None:
            raise ValueError("Compressor control unavailable: orchestrator has no router.")
        mode = args.strip().lower()
        valid = ("deterministic", "cloud", "local", "off", "disabled")
        if not mode:
            cur = getattr(router, "compressor_mode", "deterministic")
            return (
                f"Current log compressor mode: {cur} "
                f"(usage: /compressor <{'|'.join(valid)}>; governs verbose log compression, "
                "not the live context window)"
            )
        if mode not in valid:
            raise ValueError(f"Invalid compressor mode '{mode}'. Valid: {', '.join(valid)}")
        router.compressor_mode = "off" if mode == "disabled" else mode
        return (
            f"Log compressor mode set to: {router.compressor_mode} (session-only; governs verbose "
            "log compression, not the live context window)"
        )

    def _cmd_rollback(self, sess: ACPSession, args: str) -> str:
        if not hasattr(self.orchestrator, "cancel_task"):
            raise ValueError("Rollback unavailable: orchestrator has no cancel_task.")
        tid = self._resolve_task_id(sess, args)
        res = self.orchestrator.cancel_task(tid, actor="acp")
        sess.last_task_id = None
        status = res.get("status") if isinstance(res, dict) else "CANCELED"
        return f"Task {tid} canceled (status: {status}); uncommitted CoW workspace layer rolled back."

