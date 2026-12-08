#!/usr/bin/env python3
"""pipeline_stages - stepped Conductor review, role-routed implementation
(including Gemini isolated worktrees), and 4-phase deliberative audit.

Separated from countersign_loop.py to keep the orchestration engine modular
while reusing all existing CLI adapters, fork policy, snapshot, and git commit
helpers from countersign_loop.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_client  # noqa: E402
import pipeline_roles  # noqa: E402
from zcode_common import OrchestratorError, log  # noqa: E402


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------

def _accumulate(usage_by_agent: dict, usage: dict, backend: str, cl) -> None:
    key = cl.usage_key(backend)
    bucket = usage_by_agent.setdefault(key, {})
    for k, v in (usage or {}).items():
        if isinstance(v, (int, float)):
            bucket[k] = bucket.get(k, 0) + v


def _ensure_gemini_readonly(cl, cfg, report):
    """Lazily prepare a read-only GeminiReviewer when a stage needs Gemini in
    read-only mode (e.g. Gemini as auditor or Gemini as implementer in Phase B/D)
    even if Gemini was not the plan reviewer."""
    if cfg.gemini is not None:
        return cfg.gemini
    if not cfg.agy_cmd:
        cfg.agy_cmd = agy_client.resolve_agy_cmd(None, cfg.dry_run)
    cfg.gemini = cl.GeminiReviewer.create(cfg, cl.gemini_repos(cfg))
    cfg.gemini.report = report
    return cfg.gemini


def _call_backend_readonly(cl, backend: str, prompt: str, cfg, report,
                           usage_by_agent: dict, *,
                           session: Optional[str] = None,
                           attach: Optional[Path] = None,
                           schema_dict: Optional[dict] = None,
                           schema_name: Optional[str] = None,
                           cwd: Optional[Path] = None):
    """Unified read-only call for claude, gemini, or glm."""
    if cfg.dry_run:
        log(f"DRY-RUN readonly {backend} (resume={'yes' if session else 'no'})")
        return cl.AgentResult(ok=True, text='{"summary":"dry-run"}', session_id="dry-run")
    if backend == "gemini":
        g = _ensure_gemini_readonly(cl, cfg, report)
        schema_path = None
        if schema_dict is not None:
            schema_path = g.ws.write_schema(schema_dict)
            if schema_name:
                # write_schema uses agy-verdict-schema.json by default; use dedicated name
                with g.ws.writable():
                    schema_path = agy_client.write_schema(
                        g.ws.root / g.ws.OWN_DIR, schema_dict, filename=schema_name)
        res = g.review(prompt, session, attach, schema=schema_path)
    elif backend == "claude":
        body = prompt
        if attach is not None and attach.is_file():
            body = (prompt + "\n\n=== ATTACHED DOCUMENT ===\n"
                    + attach.read_text(encoding="utf-8")
                    + "\n=== END DOCUMENT ===")
        res = cl.call_claude(body, cwd=cwd or cfg.repo, cfg=cfg,
                             session_id=session, permission_mode="plan")
    else:
        if not cfg.zcode_cmd:
            cfg.zcode_cmd = cl.resolve_zcode_cmd(None, cfg.dry_run)
        res = cl.call_zcode(prompt, cwd=cwd or cfg.repo, cfg=cfg,
                            attach=attach, session_id=session, mode="plan")
    _accumulate(usage_by_agent, res.usage, backend, cl)
    return res


def _run_worktree_checks(checks: list, worktrees_by_repo: dict, timeout: int) -> list:
    """Run `--check` commands in target worktrees (supports `<repo>:<cmd>` scoping)."""
    results = []
    for raw in checks or []:
        spec = str(raw).strip()
        if not spec:
            continue
        scope, cmd_text = None, spec
        if ":" in spec:
            prefix, rest = spec.split(":", 1)
            if prefix.strip() and any(Path(r).name == prefix.strip() for r in worktrees_by_repo):
                scope, cmd_text = prefix.strip(), rest.strip()
        for repo, wt in worktrees_by_repo.items():
            repo_name = Path(repo).name
            if scope and repo_name != scope:
                continue
            try:
                proc = subprocess.run(
                    cmd_text, shell=True, cwd=str(wt), capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=timeout)
                results.append({
                    "repo": repo_name, "command": cmd_text,
                    "exit_code": proc.returncode,
                    "output_tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1000:],
                })
            except subprocess.TimeoutExpired:
                results.append({
                    "repo": repo_name, "command": cmd_text,
                    "exit_code": -1, "output_tail": f"timed out after {timeout}s",
                })
    return results


def _apply_patch_to_repo(cl, repo: Path, patch_text: str, *,
                         check_overlap: bool = True, force: bool = False) -> list:
    """Apply a git diff uncommitted onto `repo`. Returns list of touched paths."""
    if not patch_text.strip():
        return []
    # Extract paths touched by the patch
    touched = []
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                p = parts[3][2:] if parts[3].startswith("b/") else parts[3]
                if p not in touched:
                    touched.append(p)
    if check_overlap and not force and touched:
        status = cl.git_run(repo, "status", "--porcelain", "-uall", check=False).stdout.splitlines()
        dirty = set()
        for ln in status:
            if len(ln) > 3:
                name = ln[3:].strip().strip('"')
                if " -> " in name:
                    name = name.split(" -> ")[-1]
                dirty.add(name)
        overlap = sorted(dirty & set(touched))
        if overlap:
            raise OrchestratorError(
                f"refusing to apply patch to {repo.name}: overlapping uncommitted "
                f"changes in {', '.join(overlap[:8])} (resolve or pass --force)")
    proc = subprocess.run(
        ["git", "-C", str(repo), "apply", "--whitespace=nowarn", "-"],
        input=patch_text, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    if proc.returncode != 0:
        raise OrchestratorError(
            f"git apply failed in {repo.name}: {(proc.stderr or proc.stdout).strip()[:400]}")
    return touched


def _guard_branches(cl, repos: list, report, action: str) -> bool:
    """Return True if blocked on main/master (updating report)."""
    blocked = [(Path(r), cl._git_branch(Path(r))) for r in repos
               if cl._git_branch(Path(r)) in ("main", "master")]
    if not blocked:
        return False
    for r, b in blocked:
        log(f"{action} BLOCKED: {r} is on '{b}'. Create a feature branch and re-run; "
            "nothing has been staged, edited, or committed.")
    report.outcome = "blocked-on-branch"
    report.implement_refused = True
    report.branch_blocked_repos = [str(r) for r, _ in blocked]
    return True


def _commit_touched_repos(cl, cfg, report, repos: list, intent_text: str,
                          minors: list, applied_paths: Optional[dict] = None) -> int:
    """Branch-guarded auto-commit gate (identical invariants to run_verify)."""
    excludes = {Path(r): cl.artifact_excludes(Path(r), cfg.plan_path) for r in repos}
    touched = []
    for r in repos:
        r = Path(r)
        diff = cl.collect_repo_diff(r, excludes[r])
        if diff["diff"].strip():
            touched.append(diff)
    if not touched:
        return cl.EXIT_CONSENSUS
    if _guard_branches(cl, [r["repo"] for r in touched], report, "commit"):
        return cl.EXIT_BLOCKED_ON_BRANCH
    message = cl.build_commit_message(cfg.plan_path, intent_text, minors)
    commits = []
    for r in touched:
        repo = r["repo"]
        if applied_paths is not None:
            paths = applied_paths.get(repo.resolve())
            if not paths:
                continue
            cl.git_run(repo, "add", "-A", "--", *paths)
            cl.git_run(repo, "commit", "-m", message, "--", *paths)
        else:
            cl.git_run(repo, "add", "-A", "--", *(["."] + excludes[repo]))
            cl.git_run(repo, "commit", "-m", message)
        sha = cl.git_run(repo, "rev-parse", "HEAD").stdout.strip()
        commits.append({"repo": str(repo), "branch": r["branch"], "sha": sha})
        log(f"committed {repo.name}@{sha[:10]} on '{r['branch']}' "
            f"({len(r['diff'].splitlines())} diff lines)")
    report.commits = commits
    report.repos_touched = [str(r["repo"]) for r in touched]
    return cl.EXIT_CONSENSUS


# --------------------------------------------------------------------------
# Stage 1: Stepped Review with per-round Conductor check-in
# --------------------------------------------------------------------------

def run_review_step(cl, cfg, report) -> int:
    """Single-round stepped review supervised by the Conductor.

    - `--end-review`: finalize review early (Conductor judged nitpicking/done),
      record rationale & nit bullets, clean up Gemini workspace, exit 0.
    - `--step` (first call or resume after human decisions): run ONE review
      round and return `EXIT_AWAITING_CONDUCTOR` (7) with `conductor_brief`
      unless consensus / blocked-on-human / cap was reached.
    - `--step --continue-review`: apply the pending round's revision via the
      drafter (resuming its persisted session), then run the next review round.
    """
    usage_by_agent: dict = {"claude": {}, "zcode": {}, "gemini": {}}
    report.usage = usage_by_agent
    report.stage = "review"
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

    prior_state = pipeline_roles.load_review_state(cfg.history_dir) or {}

    if cfg.end_review:
        rounds_done = int(prior_state.get("round") or 0)
        reason = cfg.conductor_reason or "Conductor ended review early."
        nits = [str(n).strip() for n in (cfg.conductor_nits or []) if str(n).strip()]
        state = {
            **prior_state,
            "plan": str(cfg.plan_path),
            "drafter": prior_state.get("drafter") or cfg.drafter,
            "reviewer": prior_state.get("reviewer") or cfg.reviewer,
            "round": rounds_done,
            "status": "conductor-ended",
            "conductor_reason": reason,
            "conductor_nits": nits,
        }
        if not cfg.dry_run:
            pipeline_roles.save_review_state(cfg.history_dir, state)
            summary = {
                "outcome": "conductor-ended",
                "strategy": cfg.strategy,
                "iterations_used": rounds_done,
                "max_iterations": cfg.max_iterations,
                "conductor_reason": reason,
                "conductor_nits": nits,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "plan": str(cfg.plan_path),
                "history_dir": str(cfg.history_dir),
            }
            (cfg.history_dir / "run-summary.json").write_text(
                json.dumps(summary, indent=2), encoding="utf-8")
            # Remove any retained Gemini review workspace for this plan (exact same
            # key formula GeminiReviewer.__init__ uses, plus deregistering worktrees)
            g_repos = [Path(r).resolve() for r in cl.gemini_repos(cfg)]
            ws = agy_client.ReviewWorkspace.for_run(
                [cl._git_identity(r) or str(r) for r in g_repos] + [cfg.plan_path.stem])
            if ws.root.exists():
                for r in g_repos:
                    cand = ws.root / r.name
                    if cand.exists():
                        ws.worktrees[r] = cand
                notes = ws.remove()
                log("gemini review workspace removed after conductor early end"
                    + (f" ({'; '.join(notes)})" if notes else ""))
        report.outcome = "conductor-ended"
        report.iterations_used = rounds_done
        report.conductor_brief = {
            "round": rounds_done,
            "ended_early": True,
            "conductor_reason": reason,
            "conductor_nits": nits,
        }
        log(f"CONDUCTOR ENDED REVIEW EARLY after round {rounds_done}: {reason}")
        return cl.EXIT_CONSENSUS

    settled: dict = cl.load_settled_state(cfg.history_dir) if not cfg.dry_run else {}
    if cfg.decisions_file:
        settled.update(cl.load_decisions_file(cfg.decisions_file))
    if settled:
        if not cfg.dry_run:
            cl.persist_settled_state(cfg.history_dir, settled)
        report.decisions = dict(settled)

    plan_text = cfg.plan_path.read_text(encoding="utf-8").strip()
    if not plan_text:
        report.error = f"plan file {cfg.plan_path} is empty"
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    existing = sorted(int(m.group(1)) for p in cfg.history_dir.glob("plan-v*.md")
                      if (m := re.match(r"plan-v(\d+)\.md$", p.name)))
    vnum = existing[-1] if existing else 0

    drafter_session: Optional[str] = prior_state.get("drafter_session_id")
    reviewer_session: Optional[str] = None
    if cfg.strategy == "chained" and not cfg.dry_run:
        sid, recorded_in = cl.recorded_reviewer_session(
            cfg.history_dir, "review-iter-*.json", cfg.reviewer)
        if sid:
            reviewer_session = sid
            log(f"reviewer chaining: resuming session recorded in {recorded_in}")

    if cfg.continue_review:
        pending_round = int(prior_state.get("round") or 0)
        pending_objections = prior_state.get("pending_objections") or []
        if pending_round < 1 or not pending_objections:
            report.outcome = "error"
            report.error = ("--continue-review requires a prior stepped review round "
                            "in awaiting-conductor state (none found in review-state.json)")
            log(f"ERROR {report.error}")
            return cl.EXIT_ERROR
        if pending_round >= cfg.max_iterations:
            report.outcome = "no-consensus"
            report.iterations_used = pending_round
            log(f"NO CONSENSUS: already at max-iterations ({cfg.max_iterations})")
            return cl.EXIT_NO_CONSENSUS

        # Run Revise pass for pending_round
        objections_json = json.dumps(
            {"verdict": "revise",
             "objections": pending_objections,
             "settled_human_decisions": [{"question": q, "answer": a}
                                         for q, a in settled.items()]}, indent=2)
        drafter_chained = cfg.strategy == "chained" or bool(cfg.fork_session_id)
        fork_this = False
        if (drafter_session is None and drafter_chained
                and cfg.drafter == "claude" and cfg.fork_session_id):
            fd = cl.decide_fork_vs_fresh(
                policy=cfg.fork_policy, fork_target=True,
                explicit=cfg.fork_explicit, transcript=cfg.fork_transcript,
                plan_chars=len(plan_text), objections_chars=len(objections_json),
                brief_chars=len(cfg.brief_text),
                rounds_left=max(1, cfg.max_iterations - pending_round))
            report.fork_decision = ("fork: " if fd.fork else "fresh: ") + fd.reason
            log(f"fork policy [{cfg.fork_policy}] consensus revise -> "
                f"{'FORK' if fd.fork else 'FRESH'}: {fd.reason}")
            fork_this = fd.fork
        use_session = drafter_session if drafter_chained else None
        revise_timeout = min(
            cfg.timeout * cl.REVISE_TIMEOUT_MAX_MULTIPLE,
            int(cfg.timeout * max(1.0, len(plan_text) / cl.REVISE_TIMEOUT_STEP_CHARS)))
        revise_prompt = cl.build_revise_prompt(plan_text, objections_json,
                                               cfg.brief_text, settled)
        revised = cl.drafter(revise_prompt, cfg, use_session, "plan",
                             fork=fork_this, timeout=revise_timeout)
        if not revised.ok or not revised.text.strip():
            cl.record_failure(revised, "drafter revise failed", cfg, report)
            return cl.EXIT_ERROR
        _accumulate(usage_by_agent, revised.usage, cfg.drafter, cl)
        new_text = revised.text.strip()
        gate = (cl.check_revision_preserves_content(plan_text, new_text)
                if not cfg.dry_run else cl.RevisionGate(False))
        if gate.refused:
            revised = cl.drafter(revise_prompt + cl.TRUNCATION_RETRY_NOTE, cfg,
                                 use_session, "plan", fork=fork_this,
                                 timeout=revise_timeout)
            if not revised.ok or not revised.text.strip():
                cl.record_failure(revised, "drafter revise retry failed", cfg, report)
                return cl.EXIT_ERROR
            _accumulate(usage_by_agent, revised.usage, cfg.drafter, cl)
            new_text = revised.text.strip()
            gate = (cl.check_revision_preserves_content(plan_text, new_text)
                    if not cfg.dry_run else cl.RevisionGate(False))
            if gate.refused:
                report.outcome = "revise-truncated"
                report.error = f"{gate.detail} even after one re-ask"
                log(f"ERROR {report.error}")
                return cl.EXIT_ERROR
        for w in gate.warnings:
            report.warnings.append(w)
            log(f"WARNING: {w}")
        if drafter_chained and revised.session_id:
            drafter_session = revised.session_id
            if fork_this:
                report.forked_from_session = cfg.fork_session_id
        plan_text = new_text
        if not cfg.dry_run:
            cl.write_atomic(cfg.plan_path, plan_text + "\n")
            vnum += 1
            cl.snapshot(cfg.plan_path, cfg.history_dir, f"plan-v{vnum:02d}.md")
        round_no = pending_round + 1
    else:
        if prior_state.get("status") == "blocked-on-human" and prior_state.get("round"):
            round_no = int(prior_state["round"])
        else:
            round_no = 1

    report.iterations_used = round_no
    log(f"stepped review round {round_no}/{cfg.max_iterations}: "
        f"reviewer ({cfg.reviewer}) examining {cfg.plan_path.name}")
    plan_ref = (cfg.gemini.place(cfg.plan_path)
                if cfg.reviewer == "gemini" and cfg.gemini is not None else None)
    review = cl.reviewer(
        cl.build_review_prompt(cfg.plan_path.name, cfg.review_rules,
                               cfg.brief_text, settled, doc_ref=plan_ref),
        cfg, reviewer_session if cfg.strategy == "chained" else None)
    if not review.ok:
        cl.record_failure(review, "reviewer call failed", cfg, report)
        return cl.EXIT_ERROR
    _accumulate(usage_by_agent, review.usage, cfg.reviewer, cl)
    if cfg.reviewer == "glm":
        cl.note_reviewer_model(report, review.session_id)
    elif cfg.reviewer == "claude" and review.model:
        report.agent_models["reviewer"] = f"claude (model: {review.model})"
    if cfg.strategy == "chained" and review.session_id:
        reviewer_session = review.session_id

    verdict = cl.parse_verdict(review.text)
    for attempt in range(1, cfg.review_parse_retries + 1):
        if verdict.raw_ok:
            break
        retry_prompt = cl.build_review_prompt(
            cfg.plan_path.name, cfg.review_rules, cfg.brief_text, settled,
            doc_ref=plan_ref) + (
            "\n\nIMPORTANT: your PREVIOUS reply was not valid JSON. Respond "
            "with ONLY the raw JSON object.")
        review = cl.reviewer(retry_prompt, cfg,
                             reviewer_session if cfg.strategy == "chained" else None)
        if not review.ok:
            cl.record_failure(review, "reviewer retry failed", cfg, report)
            return cl.EXIT_ERROR
        _accumulate(usage_by_agent, review.usage, cfg.reviewer, cl)
        if cfg.strategy == "chained" and review.session_id:
            reviewer_session = review.session_id
        verdict = cl.parse_verdict(review.text)

    iter_record = {
        "verdict": verdict.approve, "raw_ok": verdict.raw_ok,
        "blocking": verdict.blocking, "minor": verdict.minor,
        "open_questions": verdict.open_questions,
        "fyi_notes": verdict.fyi_notes, "strengths": verdict.strengths,
        "repos_touched": verdict.repos_touched,
        "summary": verdict.summary, "sessionId": review.session_id,
        "reviewer": cfg.reviewer, "raw": verdict.raw,
    }
    if not cfg.dry_run:
        (cfg.history_dir / f"review-iter-{round_no:02d}.json").write_text(
            json.dumps(iter_record, indent=2, ensure_ascii=False), encoding="utf-8")

    for s in verdict.strengths:
        if s not in report.strengths:
            report.strengths.append(s)
    for note in verdict.fyi_notes:
        if note not in report.fyi_notes:
            report.fyi_notes.append(note)

    base_state = {
        "plan": str(cfg.plan_path),
        "drafter": cfg.drafter,
        "reviewer": cfg.reviewer,
        "round": round_no,
        "drafter_session_id": drafter_session,
        "reviewer_session_id": reviewer_session,
        "repos_touched": verdict.repos_touched,
    }

    if verdict.open_questions:
        fresh = [q for q in verdict.open_questions if q["question"] not in settled]
        if fresh:
            oq_path = cfg.history_dir / "open-questions.json"
            if not cfg.dry_run:
                oq_path.write_text(
                    json.dumps([{**q, "answer": ""} for q in fresh],
                               indent=2, ensure_ascii=False), encoding="utf-8")
                pipeline_roles.save_review_state(
                    cfg.history_dir, {**base_state, "status": "blocked-on-human"})
            report.open_questions_file = str(oq_path)
            report.outcome = "blocked-on-human"
            report.open_questions = fresh
            return cl.EXIT_BLOCKED_ON_HUMAN

    if verdict.approve and not verdict.minor:
        if not cfg.dry_run:
            pipeline_roles.save_review_state(
                cfg.history_dir, {**base_state, "status": "consensus"})
            (cfg.history_dir / "run-summary.json").write_text(json.dumps({
                "outcome": "consensus", "strategy": cfg.strategy,
                "iterations_used": round_no, "max_iterations": cfg.max_iterations,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "usage": usage_by_agent, "plan": str(cfg.plan_path),
                "history_dir": str(cfg.history_dir),
            }, indent=2), encoding="utf-8")
        report.outcome = "consensus"
        log(f"CONSENSUS reached on round {round_no}")
        return cl.EXIT_CONSENSUS

    prior_round_info = None
    if round_no > 1:
        prev_file = cfg.history_dir / f"review-iter-{round_no - 1:02d}.json"
        if prev_file.is_file():
            try:
                prev_data = json.loads(prev_file.read_text(encoding="utf-8"))
                prior_round_info = {"round": round_no - 1, **prev_data}
            except (OSError, ValueError):
                pass

    brief = pipeline_roles.build_conductor_brief(
        round_no=round_no, max_iterations=cfg.max_iterations,
        reviewer=cfg.reviewer,
        verdict_dict={
            "approve": verdict.approve,
            "blocking": verdict.blocking,
            "minor": verdict.minor,
            "strengths": verdict.strengths,
            "fyi_notes": verdict.fyi_notes,
            "summary": verdict.summary,
        },
        prior_round=prior_round_info,
    )
    report.conductor_brief = brief
    report.blocking_remaining = verdict.blocking
    report.minor_remaining = verdict.minor

    if round_no >= cfg.max_iterations:
        if not cfg.dry_run:
            pipeline_roles.save_review_state(
                cfg.history_dir, {**base_state, "status": "no-consensus"})
        report.outcome = "no-consensus"
        log(f"NO CONSENSUS after {round_no} round(s)")
        return cl.EXIT_NO_CONSENSUS

    if not cfg.dry_run:
        pipeline_roles.save_review_state(cfg.history_dir, {
            **base_state,
            "status": "awaiting-conductor",
            "pending_objections": verdict.blocking + verdict.minor,
        })
    report.outcome = "awaiting-conductor"
    log(f"AWAITING CONDUCTOR after round {round_no}: "
        f"{len(verdict.blocking)} blocking, {len(verdict.minor)} minor - "
        "Conductor decides whether to --continue-review or --end-review")
    return cl.EXIT_AWAITING_CONDUCTOR


# --------------------------------------------------------------------------
# Stage 2: Role-routed implementation (claude | glm | gemini)
# --------------------------------------------------------------------------

def _resolve_stage_targets(cl, cfg) -> list:
    if cfg.implement_repos:
        return list(cfg.implement_repos)
    rev_state = pipeline_roles.load_review_state(cfg.history_dir) or {}
    verdict = None
    if rev_state.get("repos_touched"):
        verdict = cl.Verdict(
            approve=True, raw_ok=True, blocking=[], minor=[], open_questions=[],
            fyi_notes=[], strengths=[], repos_touched=list(rev_state["repos_touched"]),
            summary="", raw="")
    return cl.resolve_implement_targets(cfg, verdict)


def _gemini_implement(cl, cfg, report, targets: list, usage_by_agent: dict) -> int:
    """Run Gemini (`agy -p`) as an isolated-worktree implementer with the
    write-scoped PreToolUse guard (no --dangerously-skip-permissions)."""
    if not cfg.agy_cmd:
        cfg.agy_cmd = agy_client.resolve_agy_cmd(None, cfg.dry_run)
    prior_impl = pipeline_roles.load_impl_state(cfg.history_dir) or {}
    resuming = (prior_impl.get("implementer") == "gemini"
                and prior_impl.get("outcome") not in (None, "done")
                and bool(prior_impl.get("session_id")))

    if cfg.dry_run:
        log(f"DRY-RUN gemini implement in isolated worktree(s) for "
            f"{', '.join(t.name for t in targets)}")
        report.outcome = "implement-done"
        report.implement_attempted = True
        report.repos_touched = [str(t) for t in targets]
        return cl.EXIT_CONSENSUS

    env = agy_client.check_cli(cfg.agy_cmd, cfg.gemini_model, cfg.gemini_effort)
    if env.failures:
        report.outcome = "error"
        report.error = "; ".join(env.failures)
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR
    for w in env.warnings:
        report.warnings.append(w)

    ws = agy_client.WriteWorkspace.for_run(
        "impl", [str(cfg.plan_path), *(str(Path(t).resolve()) for t in targets)])
    notes = ws.ensure(targets, reset=not resuming)
    for n in notes:
        log(f"gemini implement: {n}")
    guard_cmd = ws.write_guard(cfg.history_dir / "agy-impl-tool-calls.log")
    env = agy_client.check_workspace(
        env, cfg.agy_cmd, cwd=ws.root, guard_cmd=guard_cmd,
        strict=False, hook_name=agy_client.GUARD_WRITE_HOOK_NAME)
    for w in env.warnings:
        if w not in report.warnings:
            report.warnings.append(w)
    if env.failures:
        report.outcome = "error"
        report.error = "; ".join(env.failures)
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    plan_ref = ws.place(cfg.plan_path)
    repo_lines = "\n".join(f"- {wt.name}/ (for repo {Path(r).name})"
                           for r, wt in ws.worktrees.items())
    prompt = (
        "COUNTERSIGN IMPLEMENTATION (Gemini implementer).\n"
        f"The agreed plan is in {plan_ref} in this workspace: read it completely "
        "and implement it inside the repository worktree(s) listed below.\n\n"
        f"Target worktree directories:\n{repo_lines}\n\n"
        "Rules:\n"
        "- Edit ONLY files inside the target worktree directories above.\n"
        "- Do NOT touch .git/, .agents/, .gemini/, countersign/, or secret/.env files.\n"
        "- Follow the plan accurately; if a small detail is unspecified, choose the "
        "simplest clean option and note it in your final summary.\n"
        "- Reply with a concise summary listing every changed file, key decisions, "
        "and any tests added or updated.\n"
    )
    snap_helper = agy_client.ReviewWorkspace(ws.root)
    before_owner = snap_helper.snapshot(targets, ignore=[cfg.history_dir])
    quota_before = agy_client.read_quota(cfg.agy_cmd, ws.root)

    res = agy_client.call_agy(
        prompt, cmd=cfg.agy_cmd, cwd=ws.root, model=env.model.slug,
        schema_path=None,
        conversation_id=prior_impl.get("session_id") if resuming else None,
        timeout=cfg.timeout, mode="accept-edits",
    )
    after_owner = snap_helper.snapshot(targets, ignore=[cfg.history_dir])
    owner_diff = snap_helper.changed(
        {"owner": before_owner["owner"]}, {"owner": after_owner["owner"]})
    quota_after = agy_client.read_quota(cfg.agy_cmd, ws.root)
    spent_by_window = agy_client.quota_spent_by_window(quota_before, quota_after)
    _accumulate(usage_by_agent, res.usage, "gemini", cl)
    report.gemini = {
        "model": res.model or env.model.slug,
        "workspace": str(ws.root),
        "tool_calls": len(res.tool_calls),
        "tool_denials": list(res.tool_denials),
        "quota_spent": dict(spent_by_window),
    }
    if res.model:
        report.agent_models["implementer"] = f"agy {res.model}"
    if owner_diff:
        report.outcome = "error"
        report.error = ("Gemini implementer modified the owner's checkout directly: "
                        + "; ".join(owner_diff[:6]))
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    rev_state = pipeline_roles.load_review_state(cfg.history_dir) or {}
    repos_meta = [
        {"repo": str(Path(r).resolve()), "branch": cl._git_branch(Path(r)),
         "worktree": str(wt), "base": ws.bases[r]}
        for r, wt in ws.worktrees.items()
    ]
    checks_out = _run_worktree_checks(cfg.checks, ws.worktrees, cfg.timeout) if res.ok else []
    impl_outcome = "done" if res.ok else ("rate-limited" if res.rate_limited else "error")
    pipeline_roles.save_impl_state(cfg.history_dir, {
        "implementer": "gemini",
        "drafter": cfg.drafter,
        "plan_reviewer": rev_state.get("reviewer") or cfg.reviewer,
        "model_served": res.model or env.model.slug,
        "session_id": res.session_id,
        "mode": "worktree",
        "workspace_root": str(ws.root),
        "repos": repos_meta,
        "checks": checks_out,
        "plan_sha256": report.plan_sha256,
        "reply_summary": (res.text or "")[:2000],
        "outcome": impl_outcome,
    })
    report.implement_attempted = True
    report.repos_touched = [str(Path(r).resolve()) for r in targets]
    if not res.ok:
        report.outcome = "rate-limited" if res.rate_limited else "error"
        report.error = res.stderr or f"Gemini implementer failed ({res.failure})"
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR
    report.outcome = "implement-done"
    log(f"gemini implement done in isolated worktree(s) under {ws.root}; "
        "caller checkout untouched (run --apply-impl or --stage audit)")
    return cl.EXIT_CONSENSUS


def run_implement_stage(cl, cfg, report) -> int:
    """Opt-in Stage 2: implement the plan (or record/apply an implementation)."""
    usage_by_agent: dict = {"claude": {}, "zcode": {}, "gemini": {}}
    report.usage = usage_by_agent
    report.stage = "implement"
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

    rev_state = pipeline_roles.load_review_state(cfg.history_dir) or {}
    targets = _resolve_stage_targets(cl, cfg)

    if cfg.record_implement:
        repos_meta = [
            {"repo": str(Path(r).resolve()), "branch": cl._git_branch(Path(r)),
             "worktree": None, "base": None}
            for r in targets
        ]
        if not cfg.dry_run:
            pipeline_roles.save_impl_state(cfg.history_dir, {
                "implementer": cfg.implementer,
                "drafter": cfg.drafter,
                "plan_reviewer": rev_state.get("reviewer") or cfg.reviewer,
                "model_served": None,
                "session_id": cfg.fork_session_id,
                "mode": "working-tree",
                "repos": repos_meta,
                "plan_sha256": report.plan_sha256,
                "outcome": "done",
            })
        report.outcome = "implement-recorded"
        report.repos_touched = [str(Path(r).resolve()) for r in targets]
        log(f"recorded interactive implementation by {cfg.implementer}")
        return cl.EXIT_CONSENSUS

    if cfg.apply_impl:
        impl_state = pipeline_roles.load_impl_state(cfg.history_dir)
        if not impl_state or impl_state.get("mode") != "worktree":
            report.outcome = "error"
            report.error = "no isolated-worktree implementation recorded in impl-state.json"
            log(f"ERROR {report.error}")
            return cl.EXIT_ERROR
        owner_repos = [Path(r["repo"]) for r in impl_state.get("repos") or []]
        if _guard_branches(cl, owner_repos, report, "apply"):
            return cl.EXIT_BLOCKED_ON_BRANCH
        if impl_state.get("implementer") == "glm":
            applied = cl.delegate_apply_all(cfg, report)
            if applied is None:
                return cl.EXIT_ERROR
            report.repos_touched = [str(p) for p in applied]
        else:
            touched = []
            for r in impl_state.get("repos") or []:
                repo, wt, base = Path(r["repo"]), Path(r["worktree"]), str(r["base"])
                cl.git_run(wt, "add", "-A", "-N", "--", ".")
                patch = cl.git_run(wt, "diff", "--binary", base, "--", ".").stdout
                if patch.strip():
                    _apply_patch_to_repo(cl, repo, patch, check_overlap=True,
                                         force=cfg.force_apply)
                    touched.append(str(repo))
            report.repos_touched = touched
        report.outcome = "implement-applied"
        log(f"applied isolated-worktree implementation uncommitted to {len(report.repos_touched)} repo(s)")
        return cl.EXIT_CONSENSUS

    # Actual implementation run
    if not cfg.dry_run and _guard_branches(cl, targets, report, "implement"):
        return cl.EXIT_BLOCKED_ON_BRANCH

    if cfg.implementer == "gemini":
        return _gemini_implement(cl, cfg, report, targets, usage_by_agent)

    if cfg.implementer == "glm":
        report.implement_attempted = True
        if cfg.dry_run:
            log(f"DRY-RUN glm delegate implement for {', '.join(t.name for t in targets)}")
            report.outcome = "implement-done"
            return cl.EXIT_CONSENSUS
        how = cl.delegate_implement(cfg, report, targets)
        if how != "ok":
            return cl.EXIT_ERROR
        drun = cl.load_delegate_run(cfg.history_dir) or {}
        pipeline_roles.save_impl_state(cfg.history_dir, {
            "implementer": "glm",
            "drafter": cfg.drafter,
            "plan_reviewer": rev_state.get("reviewer") or cfg.reviewer,
            "model_served": drun.get("model_served"),
            "session_id": drun.get("run_id"),
            "delegate_run_id": drun.get("run_id"),
            "mode": "worktree",
            "repos": drun.get("repos") or [],
            "plan_sha256": report.plan_sha256,
            "outcome": "done",
        })
        report.outcome = "implement-done"
        return cl.EXIT_CONSENSUS

    # Default: Claude Code headless implementation
    last_sid = None
    for target_repo in targets:
        report.implement_attempted = True
        if cfg.dry_run:
            log(f"DRY-RUN claude implement for {target_repo}")
            continue
        impl = cl.call_claude(
            cl.build_implement_prompt(cfg.plan_path, target_repo, targets),
            cwd=target_repo, cfg=cfg, session_id=None, permission_mode="acceptEdits")
        _accumulate(usage_by_agent, impl.usage, "claude", cl)
        if not impl.ok:
            cl.record_failure(impl, f"implement pass failed for {target_repo}", cfg, report)
            return cl.EXIT_ERROR
        last_sid = impl.session_id or last_sid
    if not cfg.dry_run:
        pipeline_roles.save_impl_state(cfg.history_dir, {
            "implementer": "claude",
            "drafter": cfg.drafter,
            "plan_reviewer": rev_state.get("reviewer") or cfg.reviewer,
            "model_served": report.agent_models.get("claude"),
            "session_id": last_sid,
            "mode": "working-tree",
            "repos": [{"repo": str(Path(r).resolve()), "branch": cl._git_branch(Path(r)),
                       "worktree": None, "base": None} for r in targets],
            "plan_sha256": report.plan_sha256,
            "outcome": "done",
        })
    report.repos_touched = [str(Path(r).resolve()) for r in targets]
    report.outcome = "implement-done"
    log("claude implement finished (changes stay uncommitted; request audit when ready)")
    return cl.EXIT_CONSENSUS


# --------------------------------------------------------------------------
# Stage 3: Deliberative Audit (A Report -> B Deliberate -> C Auditor Fixes -> D Implementer Checks & Learns)
# --------------------------------------------------------------------------

def _collect_audit_diffs(cl, cfg, repos: list, impl_state: Optional[dict]) -> tuple[list, bool]:
    """Return (per_repo_diffs, is_worktree_mode)."""
    if impl_state and impl_state.get("mode") == "worktree" and impl_state.get("repos"):
        out = []
        for r in impl_state["repos"]:
            repo, wt, base = Path(r["repo"]), Path(r["worktree"]), str(r["base"])
            if not wt.is_dir():
                continue
            cl.git_run(wt, "add", "-A", "-N", "--", ".")
            diff = cl.git_run(wt, "diff", "--binary", base, "--", ".").stdout
            out.append({
                "repo": repo, "branch": cl._git_branch(repo), "diff": diff,
                "worktree": str(wt), "base": base,
            })
        return out, True
    excludes = {Path(r): cl.artifact_excludes(Path(r), cfg.plan_path) for r in repos}
    return [cl.collect_repo_diff(Path(r), excludes[Path(r)]) for r in repos], False


def _auditor_apply_fix_in_worktree(cl, cfg, report, auditor: str, fix_plan: dict,
                                   intent_text: str, worktrees_by_repo: dict,
                                   ws: Optional[agy_client.WriteWorkspace],
                                   usage_by_agent: dict) -> tuple[bool, str]:
    """Run the Auditor in edit mode inside the isolated/snapshotted worktree(s)."""
    prompt = pipeline_roles.build_auditor_fix_prompt(intent_text, fix_plan)
    if cfg.dry_run:
        log(f"DRY-RUN auditor ({auditor}) applying agreed fix")
        return True, "dry-run auditor fix"

    if auditor == "gemini":
        if ws is None:
            raise OrchestratorError("Gemini auditor fix requires an isolated WriteWorkspace")
        if not cfg.agy_cmd:
            cfg.agy_cmd = agy_client.resolve_agy_cmd(None, cfg.dry_run)
        env = agy_client.check_cli(cfg.agy_cmd, cfg.gemini_model, cfg.gemini_effort)
        if env.failures:
            report.error = "; ".join(env.failures)
            return False, report.error
        guard_cmd = ws.write_guard(cfg.history_dir / "agy-audit-fix-tool-calls.log")
        env = agy_client.check_workspace(
            env, cfg.agy_cmd, cwd=ws.root, guard_cmd=guard_cmd,
            strict=False, hook_name=agy_client.GUARD_WRITE_HOOK_NAME)
        if env.failures:
            report.error = "; ".join(env.failures)
            return False, report.error
        owner_repos = list(worktrees_by_repo.keys())
        snap_helper = agy_client.ReviewWorkspace(ws.root)
        before_owner = snap_helper.snapshot(owner_repos, ignore=[cfg.history_dir])
        plan_ref = ws.place(cfg.plan_path)
        fix_ref = ws.write_text("agreed-fix-plan.json", json.dumps(fix_plan, indent=2))
        repo_lines = "\n".join(f"- {Path(wt).name}/" for wt in worktrees_by_repo.values())
        agy_prompt = (
            "COUNTERSIGN AUDIT - PHASE C (AUDITOR APPLIES AGREED FIX).\n"
            f"The agreed plan is at {plan_ref} and the consensus fix plan is at {fix_ref}.\n"
            f"Target worktree directories:\n{repo_lines}\n\n"
            "Apply ONLY the agreed_fixes in the consensus fix plan to the target worktree "
            "directories. Do NOT touch .git/, .agents/, .gemini/, countersign/, or .env files. "
            "Reply with a short summary of every file edited and how each fix ID was resolved."
        )
        res = agy_client.call_agy(
            agy_prompt, cmd=cfg.agy_cmd, cwd=ws.root, model=env.model.slug,
            schema_path=None, conversation_id=None,
            timeout=cfg.timeout, mode="accept-edits",
        )
        after_owner = snap_helper.snapshot(owner_repos, ignore=[cfg.history_dir])
        owner_diff = snap_helper.changed(
            {"owner": before_owner["owner"]}, {"owner": after_owner["owner"]})
        _accumulate(usage_by_agent, res.usage, "gemini", cl)
        if owner_diff:
            report.error = "Gemini auditor modified owner checkout directly: " + "; ".join(owner_diff[:6])
            return False, report.error
        if not res.ok:
            report.outcome = "rate-limited" if res.rate_limited else "error"
            report.error = res.stderr or f"Gemini auditor fix failed ({res.failure})"
            return False, report.error
        return True, (res.text or "").strip()[:2000]

    if auditor == "claude":
        summaries = []
        for repo, wt in worktrees_by_repo.items():
            res = cl.call_claude(prompt, cwd=Path(wt), cfg=cfg,
                                 session_id=None, permission_mode="acceptEdits")
            _accumulate(usage_by_agent, res.usage, "claude", cl)
            if not res.ok:
                cl.record_failure(res, f"claude auditor fix failed for {Path(repo).name}", cfg, report)
                return False, report.error or res.stderr
            summaries.append(res.text.strip()[:1000])
        return True, "\n".join(summaries)

    # GLM auditor fix
    if not cfg.zcode_cmd:
        cfg.zcode_cmd = cl.resolve_zcode_cmd(None, cfg.dry_run)
    summaries = []
    for repo, wt in worktrees_by_repo.items():
        res = cl.call_zcode(prompt, cwd=Path(wt), cfg=cfg, mode="yolo")
        _accumulate(usage_by_agent, res.usage, "glm", cl)
        if not res.ok:
            cl.record_failure(res, f"glm auditor fix failed for {Path(repo).name}", cfg, report)
            return False, report.error or res.stderr
        summaries.append(res.text.strip()[:1000])
    return True, "\n".join(summaries)


def run_audit_stage(cl, cfg, report) -> int:
    """Opt-in Stage 3: Deliberative Audit.

    Phases:
      A (report)     : Auditor reviews diff read-only -> findings reported
      B (deliberate) : Implementer & Auditor deliberate to consensus fix plan
      C (apply-fix)  : Auditor applies ONLY the agreed fix in isolated/snapshotted worktree
      D (verify-fix) : Implementer checks patch (read-only) -> agrees & records lessons,
                       then verified diff is applied and auto-committed (unless --no-commit).
    """
    usage_by_agent: dict = {"claude": {}, "zcode": {}, "gemini": {}}
    report.usage = usage_by_agent
    report.verify_mode = True
    report.stage = "audit"
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

    impl_state = pipeline_roles.load_impl_state(cfg.history_dir)
    rev_state = pipeline_roles.load_review_state(cfg.history_dir) or {}
    audit_state = pipeline_roles.load_audit_state(cfg.history_dir) or {}

    implementer = cfg.implementer
    auditor = cfg.verify_reviewer
    # Hard no-self-audit invariant (double-checked here even if invoked programmatically)
    try:
        pipeline_roles.enforce_no_self_audit(implementer, auditor)
    except OrchestratorError as e:
        report.outcome = "invalid-role-pairing"
        report.error = str(e)
        log(f"ERROR {e}")
        return cl.EXIT_ERROR

    report.implementer = implementer
    report.auditor = auditor

    settled: dict = cl.load_settled_state(cfg.history_dir) if not cfg.dry_run else {}
    if cfg.decisions_file:
        settled.update(cl.load_decisions_file(cfg.decisions_file))
    if settled and not cfg.dry_run:
        cl.persist_settled_state(cfg.history_dir, settled)
        report.decisions = dict(settled)

    intent_text = cfg.plan_path.read_text(encoding="utf-8").strip()
    if not intent_text:
        report.error = f"plan/intent doc {cfg.plan_path} is empty"
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    repos = [Path(str(p)) for p in cfg.link_repos]
    if not repos:
        report.error = "audit stage needs at least one linked repository"
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    target_phase = cfg.audit_phase  # None -> auto-progress A->B->C->D
    current_phase = audit_state.get("phase") or ""
    auditor_session: Optional[str] = audit_state.get("auditor_session_id")
    impl_session: Optional[str] = (
        audit_state.get("implementer_session_id")
        or (impl_state.get("session_id") if impl_state else None)
    )
    audit_round = int(audit_state.get("round") or 1)
    minors_total: list = list(audit_state.get("minors") or [])

    # Determine starting phase
    if target_phase:
        start_phase = target_phase
    elif current_phase == "findings-reported":
        start_phase = "deliberate"
    elif current_phase == "fix-consensus":
        start_phase = "apply-fix"
    elif current_phase == "fix-applied":
        start_phase = "verify-fix"
    else:
        start_phase = "report"

    per_repo, is_worktree_mode = _collect_audit_diffs(cl, cfg, repos, impl_state)
    touched_diffs = [r for r in per_repo if r["diff"].strip()]
    if not touched_diffs and start_phase == "report":
        report.outcome = "error"
        report.error = "no implementation changes found to audit - implement first, then run audit"
        log(f"ERROR {report.error}")
        return cl.EXIT_ERROR

    # ---- Phase A: Read-only Audit Report -----------------------------------
    findings_numbered: list = list(audit_state.get("findings") or [])
    if start_phase == "report":
        report.audit_phase = "report"
        combined = cl.combine_diffs(per_repo)
        diff_patch_path = cfg.history_dir / f"audit-diff-v{audit_round:02d}.patch"
        if not cfg.dry_run:
            cl.write_atomic(diff_patch_path, combined + "\n")

        intent_ref = None
        diff_ref = None
        if auditor == "gemini" and not cfg.dry_run:
            g = _ensure_gemini_readonly(cl, cfg, report)
            intent_ref = g.place(cfg.plan_path)
            diff_ref = g.place(diff_patch_path)
        prompt = cl.build_verify_review_prompt(
            cfg.plan_path.name, intent_text, cfg.review_rules, settled, [],
            doc_ref=intent_ref)
        if diff_ref:
            prompt += f"\n\nThe git diff under review is the file {diff_ref} in this workspace: read all of it before reviewing."
        res = _call_backend_readonly(
            cl, auditor, prompt, cfg, report, usage_by_agent,
            session=auditor_session if cfg.strategy == "chained" else None,
            attach=None if auditor == "gemini" else diff_patch_path,
            schema_dict=agy_client.VERDICT_SCHEMA if auditor == "gemini" else None,
            schema_name="agy-verdict-schema.json",
        )
        if not res.ok:
            cl.record_failure(res, f"audit Phase A ({auditor}) failed", cfg, report)
            return cl.EXIT_ERROR
        if res.session_id:
            auditor_session = res.session_id
        verdict = cl.parse_verdict(res.text)
        for _ in range(cfg.review_parse_retries):
            if verdict.raw_ok:
                break
            res = _call_backend_readonly(
                cl, auditor,
                prompt + "\n\nIMPORTANT: your PREVIOUS reply was not valid JSON. Respond with ONLY the raw JSON object.",
                cfg, report, usage_by_agent,
                session=auditor_session if cfg.strategy == "chained" else None,
                attach=None if auditor == "gemini" else diff_patch_path,
                schema_dict=agy_client.VERDICT_SCHEMA if auditor == "gemini" else None,
                schema_name="agy-verdict-schema.json",
            )
            if not res.ok:
                cl.record_failure(res, f"audit Phase A retry ({auditor}) failed", cfg, report)
                return cl.EXIT_ERROR
            if res.session_id:
                auditor_session = res.session_id
            verdict = cl.parse_verdict(res.text)
        if not verdict.raw_ok:
            report.outcome = "error"
            report.error = "audit Phase A: auditor reply was not valid JSON even after retry"
            log(f"ERROR {report.error}")
            return cl.EXIT_ERROR

        for s in verdict.strengths:
            if s not in report.strengths:
                report.strengths.append(s)
        for note in verdict.fyi_notes:
            if note not in report.fyi_notes:
                report.fyi_notes.append(note)
        for m in verdict.minor:
            if m not in minors_total:
                minors_total.append(m)

        findings_numbered = pipeline_roles.number_findings(verdict.blocking, verdict.minor)
        findings_file = cfg.history_dir / f"audit-findings-v{audit_round:02d}.json"
        if not cfg.dry_run:
            findings_file.write_text(json.dumps({
                "round": audit_round, "auditor": auditor, "implementer": implementer,
                "blocking": findings_numbered, "minor": verdict.minor,
                "strengths": verdict.strengths, "fyi_notes": verdict.fyi_notes,
                "open_questions": verdict.open_questions, "summary": verdict.summary,
            }, indent=2, ensure_ascii=False), encoding="utf-8")
        report.audit_findings_file = str(findings_file)

        if verdict.open_questions:
            fresh = [q for q in verdict.open_questions if q["question"] not in settled]
            if fresh:
                oq_path = cfg.history_dir / "open-questions.json"
                if not cfg.dry_run:
                    oq_path.write_text(
                        json.dumps([{**q, "answer": ""} for q in fresh],
                                   indent=2, ensure_ascii=False), encoding="utf-8")
                report.open_questions_file = str(oq_path)
                report.open_questions = fresh
                report.outcome = "blocked-on-human"
                return cl.EXIT_BLOCKED_ON_HUMAN

        if not findings_numbered:
            log(f"audit Phase A clean ({auditor}): 0 blocking, {len(verdict.minor)} minor")
            applied_paths = None
            if is_worktree_mode and not cfg.dry_run:
                owner_repos = [Path(r["repo"]) for r in impl_state.get("repos") or []]
                if _guard_branches(cl, owner_repos, report, "commit"):
                    return cl.EXIT_BLOCKED_ON_BRANCH
                if implementer == "glm":
                    applied_paths = cl.delegate_apply_all(cfg, report)
                    if applied_paths is None:
                        return cl.EXIT_ERROR
                else:
                    applied_paths = {}
                    for r in per_repo:
                        if r["diff"].strip():
                            paths = _apply_patch_to_repo(cl, r["repo"], r["diff"])
                            applied_paths[Path(r["repo"]).resolve()] = paths
            if not cfg.dry_run and not cfg.no_commit:
                rc = _commit_touched_repos(cl, cfg, report, repos, intent_text,
                                           minors_total, applied_paths=applied_paths)
                if rc != cl.EXIT_CONSENSUS:
                    return rc
                if is_worktree_mode:
                    if implementer == "glm":
                        cl.delegate_clean_all(cfg, report)
                    elif impl_state.get("workspace_root"):
                        ws_root = Path(impl_state["workspace_root"])
                        if ws_root.exists():
                            ws_tmp = agy_client.WriteWorkspace(ws_root)
                            ws_tmp.worktrees = {
                                Path(r["repo"]).resolve(): Path(r["worktree"])
                                for r in impl_state.get("repos") or []
                            }
                            ws_tmp.remove()
            report.outcome = "audit-clean"
            return cl.EXIT_CONSENSUS

        # Blocking findings present
        audit_state = {
            **audit_state,
            "round": audit_round,
            "implementer": implementer,
            "auditor": auditor,
            "phase": "findings-reported",
            "auditor_session_id": auditor_session,
            "implementer_session_id": impl_session,
            "findings": findings_numbered,
            "findings_file": str(findings_file),
            "diff_patch_file": str(diff_patch_path),
            "minors": minors_total,
        }
        if not cfg.dry_run:
            pipeline_roles.save_audit_state(cfg.history_dir, audit_state)
        report.blocking_remaining = verdict.blocking
        report.minor_remaining = verdict.minor
        log(f"audit Phase A reported {len(findings_numbered)} blocking finding(s) -> {findings_file}")
        if cfg.step or target_phase == "report":
            report.outcome = "audit-findings"
            return cl.EXIT_AWAITING_CONDUCTOR
        start_phase = "deliberate"

    # ---- Phase B: Deliberation to Fix Consensus ----------------------------
    fix_plan: Optional[dict] = None
    fix_plan_file = cfg.history_dir / "audit-fix-plan.json"
    if start_phase == "deliberate":
        report.audit_phase = "deliberate"
        if not findings_numbered:
            report.outcome = "error"
            report.error = "Phase B (deliberate) needs findings from Phase A"
            return cl.EXIT_ERROR
        working_findings = list(findings_numbered)
        prior_delib: list = []
        diff_patch_path = Path(audit_state.get("diff_patch_file") or "")
        for d_round in range(1, cfg.max_deliberation_rounds + 1):
            log(f"audit Phase B deliberation round {d_round}/{cfg.max_deliberation_rounds}: "
                f"implementer ({implementer}) evaluating {len(working_findings)} finding(s)")
            diff_ref = None
            if implementer == "gemini" and diff_patch_path.is_file() and not cfg.dry_run:
                g = _ensure_gemini_readonly(cl, cfg, report)
                diff_ref = g.place(diff_patch_path)
            impl_prompt = pipeline_roles.build_implementer_deliberation_prompt(
                intent_text, working_findings, prior_delib, settled, diff_ref=diff_ref)
            impl_res = _call_backend_readonly(
                cl, implementer, impl_prompt, cfg, report, usage_by_agent,
                session=impl_session if (cfg.strategy == "chained" and implementer != "glm") else None,
                attach=diff_patch_path if (implementer != "gemini" and diff_patch_path.is_file()) else None,
                schema_dict=agy_client.DELIBERATION_SCHEMA if implementer == "gemini" else None,
                schema_name="agy-deliberation-schema.json",
            )
            if not impl_res.ok:
                cl.record_failure(impl_res, f"deliberation implementer ({implementer}) failed", cfg, report)
                return cl.EXIT_ERROR
            if impl_res.session_id:
                impl_session = impl_res.session_id
            ok_i, parsed_i = pipeline_roles.parse_implementer_deliberation(impl_res.text)
            if not ok_i:
                impl_res = _call_backend_readonly(
                    cl, implementer,
                    impl_prompt + "\n\nIMPORTANT: respond with ONLY the raw JSON object.",
                    cfg, report, usage_by_agent,
                    session=impl_session if (cfg.strategy == "chained" and implementer != "glm") else None,
                    schema_dict=agy_client.DELIBERATION_SCHEMA if implementer == "gemini" else None,
                    schema_name="agy-deliberation-schema.json",
                )
                ok_i, parsed_i = pipeline_roles.parse_implementer_deliberation(impl_res.text)
            if not ok_i:
                report.outcome = "error"
                report.error = "deliberation: implementer reply was not valid JSON"
                return cl.EXIT_ERROR

            if parsed_i["open_questions"]:
                fresh = [q for q in parsed_i["open_questions"] if q["question"] not in settled]
                if fresh:
                    oq_path = cfg.history_dir / "open-questions.json"
                    if not cfg.dry_run:
                        oq_path.write_text(
                            json.dumps([{**q, "answer": ""} for q in fresh],
                                       indent=2, ensure_ascii=False), encoding="utf-8")
                    report.open_questions_file = str(oq_path)
                    report.open_questions = fresh
                    report.outcome = "blocked-on-human"
                    return cl.EXIT_BLOCKED_ON_HUMAN

            stances = {f["id"]: f for f in parsed_i["findings"]}
            all_agreed = bool(working_findings) and all(
                stances.get(f["id"], {}).get("stance") == "agree" for f in working_findings)
            if all_agreed:
                agreed_fixes = [
                    {
                        "id": f["id"],
                        "target_files": [],
                        "description": stances[f["id"]].get("proposed_fix") or f.get("suggestion") or f.get("point"),
                        "verification": "verify against agreed plan and tests",
                    }
                    for f in working_findings
                ]
                fix_plan = {
                    "resolved": True,
                    "agreed_fixes": agreed_fixes,
                    "unresolved": [],
                    "summary": parsed_i.get("summary") or "Implementer agreed to all audit findings.",
                }
                if not cfg.dry_run:
                    (cfg.history_dir / f"audit-deliberation-v{d_round:02d}.json").write_text(
                        json.dumps({"round": d_round, "implementer": parsed_i,
                                    "auditor": None, "consensus": True},
                                   indent=2, ensure_ascii=False), encoding="utf-8")
                log(f"audit Phase B consensus on round {d_round} (implementer agreed to all findings)")
                break

            # Disputes or refinements -> Auditor responds
            log(f"audit Phase B round {d_round}: auditor ({auditor}) responding to disputes/refinements")
            aud_prompt = pipeline_roles.build_auditor_deliberation_prompt(
                intent_text, working_findings, parsed_i, settled)
            aud_res = _call_backend_readonly(
                cl, auditor, aud_prompt, cfg, report, usage_by_agent,
                session=auditor_session if cfg.strategy == "chained" else None,
                schema_dict=agy_client.AUDIT_DELIBERATION_RESPONSE_SCHEMA if auditor == "gemini" else None,
                schema_name="agy-audit-delib-response-schema.json",
            )
            if not aud_res.ok:
                cl.record_failure(aud_res, f"deliberation auditor ({auditor}) failed", cfg, report)
                return cl.EXIT_ERROR
            if aud_res.session_id:
                auditor_session = aud_res.session_id
            ok_a, parsed_a = pipeline_roles.parse_auditor_deliberation(aud_res.text)
            if not ok_a:
                aud_res = _call_backend_readonly(
                    cl, auditor,
                    aud_prompt + "\n\nIMPORTANT: respond with ONLY the raw JSON object.",
                    cfg, report, usage_by_agent,
                    session=auditor_session if cfg.strategy == "chained" else None,
                    schema_dict=agy_client.AUDIT_DELIBERATION_RESPONSE_SCHEMA if auditor == "gemini" else None,
                    schema_name="agy-audit-delib-response-schema.json",
                )
                ok_a, parsed_a = pipeline_roles.parse_auditor_deliberation(aud_res.text)
            if not ok_a:
                report.outcome = "error"
                report.error = "deliberation: auditor reply was not valid JSON"
                return cl.EXIT_ERROR

            if not cfg.dry_run:
                (cfg.history_dir / f"audit-deliberation-v{d_round:02d}.json").write_text(
                    json.dumps({"round": d_round, "implementer": parsed_i,
                                "auditor": parsed_a, "consensus": parsed_a["resolved"]},
                               indent=2, ensure_ascii=False), encoding="utf-8")

            if parsed_a["open_questions"]:
                fresh = [q for q in parsed_a["open_questions"] if q["question"] not in settled]
                if fresh:
                    oq_path = cfg.history_dir / "open-questions.json"
                    if not cfg.dry_run:
                        oq_path.write_text(
                            json.dumps([{**q, "answer": ""} for q in fresh],
                                       indent=2, ensure_ascii=False), encoding="utf-8")
                    report.open_questions_file = str(oq_path)
                    report.open_questions = fresh
                    report.outcome = "blocked-on-human"
                    return cl.EXIT_BLOCKED_ON_HUMAN

            if parsed_a["resolved"]:
                fix_plan = parsed_a
                log(f"audit Phase B consensus on round {d_round}: "
                    f"{len(fix_plan['agreed_fixes'])} agreed fix(es)")
                break
            prior_delib.append({"round": d_round, "implementer": parsed_i, "auditor": parsed_a})
            working_findings = [
                {"id": u.get("id", f"U{k}"), "severity": "blocking",
                 "point": u.get("point", ""), "suggestion": u.get("rationale", "")}
                for k, u in enumerate(parsed_a["unresolved"], 1)
            ]

        if fix_plan is None:
            audit_state = {**audit_state, "phase": "deadlock",
                           "auditor_session_id": auditor_session,
                           "implementer_session_id": impl_session}
            if not cfg.dry_run:
                pipeline_roles.save_audit_state(cfg.history_dir, audit_state)
            report.outcome = "audit-deadlock"
            log("AUDIT DEADLOCK: auditor and implementer did not converge on a fix plan")
            return cl.EXIT_VERIFY_NO_CONSENSUS

        if not cfg.dry_run:
            fix_plan_file.write_text(json.dumps(fix_plan, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
            audit_state = {
                **audit_state,
                "phase": "fix-consensus",
                "auditor_session_id": auditor_session,
                "implementer_session_id": impl_session,
                "fix_plan_file": str(fix_plan_file),
            }
            pipeline_roles.save_audit_state(cfg.history_dir, audit_state)
        report.audit_fix_plan_file = str(fix_plan_file)
        if target_phase == "deliberate":
            report.outcome = "fix-consensus"
            return cl.EXIT_AWAITING_CONDUCTOR
        start_phase = "apply-fix"

    # ---- Phase C: Auditor Applies ONLY the Agreed Fix ----------------------
    if fix_plan is None and fix_plan_file.is_file():
        fix_plan = json.loads(fix_plan_file.read_text(encoding="utf-8"))
    fix_patch_path = cfg.history_dir / f"audit-fix-v{audit_round:02d}.patch"
    fix_summary = str(audit_state.get("fix_summary") or "")
    fix_checks = list(audit_state.get("fix_checks") or [])
    fix_ws_root = audit_state.get("fix_workspace_root")

    if start_phase == "apply-fix":
        report.audit_phase = "apply-fix"
        if fix_plan is None:
            report.outcome = "error"
            report.error = "Phase C (apply-fix) requires consensus audit-fix-plan.json from Phase B"
            return cl.EXIT_ERROR
        if not fix_plan.get("agreed_fixes"):
            log("audit Phase C: all findings were withdrawn during deliberation - no edits needed")
            if not cfg.dry_run and not cfg.no_commit:
                rc = _commit_touched_repos(cl, cfg, report, repos, intent_text, minors_total)
                if rc != cl.EXIT_CONSENSUS:
                    return rc
            report.outcome = "audit-verified"
            return cl.EXIT_CONSENSUS

        pre_fix_refs: dict = {}
        fix_ws: Optional[agy_client.WriteWorkspace] = None
        if is_worktree_mode:
            worktrees_by_repo = {
                Path(r["repo"]).resolve(): Path(r["worktree"])
                for r in impl_state.get("repos") or []
            }
            if not cfg.dry_run:
                for repo, wt in worktrees_by_repo.items():
                    cl.git_run(wt, "add", "-A")
                    cl.git_run(wt, "-c", "user.name=countersign-temp",
                               "-c", "user.email=countersign@local",
                               "commit", "--allow-empty", "--no-verify",
                               "-m", f"countersign pre-audit-fix r{audit_round}")
                    pre_fix_refs[str(repo)] = cl.git_run(wt, "rev-parse", "HEAD").stdout.strip()
        else:
            # Working-tree mode (Claude implemented): isolate auditor edits in a
            # seeded WriteWorkspace so the owner's tree stays untouched until Phase D!
            seed_diffs = {}
            excludes = {Path(r): cl.artifact_excludes(Path(r), cfg.plan_path) for r in repos}
            for r in repos:
                r = Path(r).resolve()
                cl.git_run(r, "add", "-N", "--", *(["."] + excludes[r]))
                seed_diffs[r] = cl.git_run(r, "diff", "--binary", "HEAD", "--", *(["."] + excludes[r])).stdout
            fix_ws = agy_client.WriteWorkspace.for_run(
                "audit-fix", [str(cfg.plan_path), *(str(Path(r).resolve()) for r in repos)])
            if not cfg.dry_run:
                for note in fix_ws.ensure(repos, reset=True, seed_diffs=seed_diffs):
                    log(f"audit Phase C workspace: {note}")
                fix_ws_root = str(fix_ws.root)
            worktrees_by_repo = dict(fix_ws.worktrees) if not cfg.dry_run else {
                Path(r).resolve(): Path(r).resolve() for r in repos
            }
            for repo, base_sha in fix_ws.bases.items():
                pre_fix_refs[str(repo)] = base_sha

        log(f"audit Phase C: auditor ({auditor}) applying {len(fix_plan['agreed_fixes'])} agreed fix(es)")
        ok_fix, fix_summary = _auditor_apply_fix_in_worktree(
            cl, cfg, report, auditor, fix_plan, intent_text,
            worktrees_by_repo, fix_ws, usage_by_agent)
        if not ok_fix:
            return cl.EXIT_ERROR

        # Capture the exact patch produced by the auditor
        patch_parts = []
        per_repo_fix_patches: dict = {}
        if not cfg.dry_run:
            for repo, wt in worktrees_by_repo.items():
                pre_sha = pre_fix_refs[str(repo)]
                cl.git_run(wt, "add", "-A", "-N", "--", ".")
                p_text = cl.git_run(wt, "diff", "--binary", pre_sha, "--", ".").stdout
                per_repo_fix_patches[str(repo)] = p_text
                if p_text.strip():
                    patch_parts.append(f"### repo: {repo.name}\n{p_text.strip()}")
            cl.write_atomic(fix_patch_path, ("\n".join(patch_parts) + "\n") if patch_parts else "(no diff)\n")
            fix_checks = _run_worktree_checks(cfg.checks, worktrees_by_repo, cfg.timeout)
            audit_state = {
                **audit_state,
                "phase": "fix-applied",
                "fix_patch_file": str(fix_patch_path),
                "fix_summary": fix_summary,
                "fix_checks": fix_checks,
                "fix_workspace_root": fix_ws_root,
                "pre_fix_refs": pre_fix_refs,
                "per_repo_fix_patches": per_repo_fix_patches,
            }
            pipeline_roles.save_audit_state(cfg.history_dir, audit_state)
        report.audit_fix_patch = str(fix_patch_path)
        if target_phase == "apply-fix":
            report.outcome = "audit-fix-applied"
            return cl.EXIT_AWAITING_CONDUCTOR
        start_phase = "verify-fix"

    # ---- Phase D: Implementer Checks Auditor's Fix & Learns ----------------
    if start_phase == "verify-fix":
        report.audit_phase = "verify-fix"
        if fix_plan is None and fix_plan_file.is_file():
            fix_plan = json.loads(fix_plan_file.read_text(encoding="utf-8"))
        patch_file = Path(audit_state.get("fix_patch_file") or fix_patch_path)
        fix_patch_text = patch_file.read_text(encoding="utf-8") if patch_file.is_file() else ""
        patch_ref = None
        if implementer == "gemini" and patch_file.is_file() and not cfg.dry_run:
            g = _ensure_gemini_readonly(cl, cfg, report)
            patch_ref = g.place(patch_file)
        log(f"audit Phase D: implementer ({implementer}) checking auditor's fix patch & recording lessons")
        check_prompt = pipeline_roles.build_implementer_fix_check_prompt(
            intent_text, fix_plan or {}, fix_patch_text, fix_summary, fix_checks,
            patch_ref=patch_ref)
        check_res = _call_backend_readonly(
            cl, implementer, check_prompt, cfg, report, usage_by_agent,
            session=impl_session if (cfg.strategy == "chained" and implementer != "glm") else None,
            attach=None,
            schema_dict=agy_client.FIX_CHECK_SCHEMA if implementer == "gemini" else None,
            schema_name="agy-fix-check-schema.json",
        )
        if not check_res.ok:
            cl.record_failure(check_res, f"audit Phase D ({implementer}) failed", cfg, report)
            return cl.EXIT_ERROR
        ok_c, parsed_c = pipeline_roles.parse_fix_check(check_res.text)
        if not ok_c:
            check_res = _call_backend_readonly(
                cl, implementer,
                check_prompt + "\n\nIMPORTANT: respond with ONLY the raw JSON object.",
                cfg, report, usage_by_agent,
                session=impl_session if (cfg.strategy == "chained" and implementer != "glm") else None,
                schema_dict=agy_client.FIX_CHECK_SCHEMA if implementer == "gemini" else None,
                schema_name="agy-fix-check-schema.json",
            )
            ok_c, parsed_c = pipeline_roles.parse_fix_check(check_res.text)
        if not ok_c:
            report.outcome = "error"
            report.error = "audit Phase D: implementer fix-check reply was not valid JSON"
            return cl.EXIT_ERROR

        report.lessons_learned = list(parsed_c["lessons_learned"])
        report.disagreements = list(parsed_c["disagreements"])
        if not cfg.dry_run:
            pipeline_roles.save_audit_lessons(cfg.history_dir, {
                "round": audit_round, "implementer": implementer, "auditor": auditor,
                **parsed_c,
            })

        if parsed_c["verdict"] == "disagree":
            if not cfg.dry_run:
                pipeline_roles.save_audit_state(cfg.history_dir, {
                    **audit_state, "phase": "fix-disputed",
                    "disagreements": parsed_c["disagreements"],
                })
            report.outcome = "audit-fix-disputed"
            log(f"AUDIT FIX DISPUTED by implementer ({implementer}): "
                f"{len(parsed_c['disagreements'])} disagreement(s); nothing applied or committed")
            return cl.EXIT_AUDIT_DISPUTED

        # Implementer agreed! Apply verified changes & auto-commit (unless --no-commit)
        log(f"audit Phase D: implementer ({implementer}) AGREED with auditor's fix "
            f"({len(parsed_c['lessons_learned'])} lesson(s) recorded)")
        applied_paths = None
        if not cfg.dry_run:
            if is_worktree_mode:
                owner_repos = [Path(r["repo"]) for r in impl_state.get("repos") or []]
                if _guard_branches(cl, owner_repos, report, "commit"):
                    return cl.EXIT_BLOCKED_ON_BRANCH
                if implementer == "glm":
                    applied_paths = cl.delegate_apply_all(cfg, report)
                    if applied_paths is None:
                        return cl.EXIT_ERROR
                else:
                    applied_paths = {}
                    for r in impl_state.get("repos") or []:
                        repo, wt, base = Path(r["repo"]), Path(r["worktree"]), str(r["base"])
                        cl.git_run(wt, "add", "-A", "-N", "--", ".")
                        full_patch = cl.git_run(wt, "diff", "--binary", base, "--", ".").stdout
                        if full_patch.strip():
                            paths = _apply_patch_to_repo(cl, repo, full_patch)
                            applied_paths[repo.resolve()] = paths
            else:
                # Apply the auditor's fix patch onto the owner's feature-branch checkout
                per_repo_patches = audit_state.get("per_repo_fix_patches") or {}
                owner_repos = [Path(r) for r in per_repo_patches if per_repo_patches[r].strip()]
                if _guard_branches(cl, owner_repos, report, "commit"):
                    return cl.EXIT_BLOCKED_ON_BRANCH
                for repo_str, p_text in per_repo_patches.items():
                    if p_text.strip():
                        # Overlap check is False here because the patch was generated
                        # directly on top of the owner's uncommitted working-tree state
                        _apply_patch_to_repo(cl, Path(repo_str), p_text, check_overlap=False)

            if not cfg.no_commit:
                rc = _commit_touched_repos(cl, cfg, report, repos, intent_text,
                                           minors_total, applied_paths=applied_paths)
                if rc != cl.EXIT_CONSENSUS:
                    return rc
                # Clean up temporary worktrees after successful commit
                if is_worktree_mode:
                    if implementer == "glm":
                        cl.delegate_clean_all(cfg, report)
                    elif impl_state.get("workspace_root"):
                        ws_root = Path(impl_state["workspace_root"])
                        if ws_root.exists():
                            ws_tmp = agy_client.WriteWorkspace(ws_root)
                            ws_tmp.worktrees = {
                                Path(r["repo"]).resolve(): Path(r["worktree"])
                                for r in impl_state.get("repos") or []
                            }
                            ws_tmp.remove()
            if fix_ws_root and Path(fix_ws_root).exists():
                ws_fix = agy_client.WriteWorkspace(Path(fix_ws_root))
                ws_fix.worktrees = {
                    Path(r).resolve(): Path(fix_ws_root) / Path(r).name
                    for r in repos
                    if (Path(fix_ws_root) / Path(r).name).exists()
                }
                ws_fix.remove()
            pipeline_roles.save_audit_state(cfg.history_dir, {
                **audit_state, "phase": "verified", "commits": report.commits,
            })

        report.outcome = "audit-verified"
        return cl.EXIT_CONSENSUS

    report.outcome = "error"
    report.error = f"unknown audit phase {start_phase!r}"
    return cl.EXIT_ERROR
