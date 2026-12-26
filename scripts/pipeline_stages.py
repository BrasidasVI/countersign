#!/usr/bin/env python3
"""pipeline_stages - stepped Conductor review, role-routed implementation
(in isolated worktrees for providers that need them), and 4-phase deliberative
audit. Which provider fills a role is never tested here: the adapters
(providers.py) say what they can do.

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
import pipeline_roles  # noqa: E402
import providers  # noqa: E402
import selection  # noqa: E402
import workspaces  # noqa: E402
from schemas import (  # noqa: E402
    AUDIT_DELIBERATION_RESPONSE_SCHEMA,
    DELIBERATION_SCHEMA,
    FIX_CHECK_SCHEMA,
    VERDICT_SCHEMA,
)
from zcode_common import OrchestratorError, log  # noqa: E402


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------

def _call_backend_readonly(cl, backend: str, prompt: str, cfg, usage_by_agent: dict, *,
                           session: Optional[str] = None,
                           prepared: Optional[providers.Prepared] = None,
                           schema: Optional[dict] = None):
    """One read-only call of whichever provider holds the role."""
    if cfg.dry_run:
        log(f"DRY-RUN readonly {backend} (resume={'yes' if session else 'no'})")
        return cl.AgentResult(ok=True, text='{"summary":"dry-run"}', session_id="dry-run")
    res = cl.backends(cfg).get(backend).read(prompt, session=session, prepared=prepared,
                                             schema=schema)
    providers.add_usage(usage_by_agent, res.usage, backend)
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
                         check_overlap: bool = True, force: bool = False,
                         reverse: bool = False) -> list:
    """Apply a git diff uncommitted onto `repo` (`reverse`: take it out again).
    Returns list of touched paths."""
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
        ["git", "-C", str(repo), "apply", "--whitespace=nowarn",
         *(["-R"] if reverse else []), "-"],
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
    message = cl.build_commit_message(cfg.plan_path, intent_text, minors, repos)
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
            if not cl.stage_all(repo, excludes[repo]):
                continue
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
      record rationale & nit bullets, clean up the review workspaces, exit 0.
    - `--step` (first call or resume after human decisions): run ONE review
      round and return `EXIT_AWAITING_CONDUCTOR` (7) with `conductor_brief`
      unless consensus / blocked-on-human / cap was reached.
    - `--step --continue-review`: apply the pending round's revision via the
      drafter (resuming its persisted session), then run the next review round.
    """
    usage_by_agent = providers.new_usage()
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
            # whichever providers kept a checkout for this plan to resume in
            cl.backends(cfg).cleanup_reviews()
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

    prior_state = cl.begin_review(cfg)
    drafter_session: Optional[str] = prior_state.get("drafter_session_id")
    prior_objections = cl.pending_objections(cfg, prior_state)
    reviewer_session: Optional[str] = None
    if cfg.strategy == "chained" and not cfg.dry_run and not cfg.reviewer_choice.switched:
        sid, recorded_in = cl.recorded_reviewer_session(
            cfg.history_dir, "review-iter-*.json", cfg.reviewer)
        if sid:
            reviewer_session = sid
            log(f"reviewer chaining: resuming session recorded in {recorded_in}")

    # A round whose revision is written but whose review never came back (a
    # usage limit, an interrupt): the plan must not be revised a second time
    # for the same objections. The review alone is run again.
    revised_for = (int(prior_state.get("round") or 0)
                   if prior_state.get("status") == "revised" else 0)
    if revised_for:
        log(f"the plan is already revised for round {revised_for}: running the review of "
            f"round {revised_for + 1}")
        round_no = revised_for + 1
    elif cfg.continue_review:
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
        if drafter_session is None and drafter_chained and cfg.fork_session_id:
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
        providers.add_usage(usage_by_agent, revised.usage, cfg.drafter)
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
            providers.add_usage(usage_by_agent, revised.usage, cfg.drafter)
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
            cl.save_reviewer(cfg, status="revised", round=pending_round,
                             drafter_session_id=drafter_session,
                             pending_objections=pending_objections)
        round_no = pending_round + 1
    else:
        if prior_state.get("status") == "blocked-on-human" and prior_state.get("round"):
            round_no = int(prior_state["round"])
        else:
            round_no = 1

    report.iterations_used = round_no
    log(f"stepped review round {round_no}/{cfg.max_iterations}: "
        f"reviewer ({cfg.reviewer}) examining {cfg.plan_path.name}")
    answer = cl.ask_reviewer(cfg, report, usage_by_agent, settled=settled,
                             session=reviewer_session, label=f"round {round_no}",
                             prior_objections=prior_objections)
    review, verdict = answer.result, answer.verdict
    if verdict is None:
        cl.record_failure(review, answer.failed, cfg, report)
        return cl.EXIT_ERROR
    reviewer_session = answer.session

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
        **cl.reviewer_state(cfg),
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
                    cfg.history_dir, {**base_state, "status": "blocked-on-human",
                                      "pending_objections": verdict.blocking + verdict.minor})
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
                cfg.history_dir, {**base_state, "status": "no-consensus",
                                  "pending_objections": verdict.blocking + verdict.minor})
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
# Stage 2: Role-routed implementation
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


def _run_isolated_edit(cl, cfg, report, p, prompt: str, ws, worktrees: dict, *, kind: str,
                       session: Optional[str] = None, timeout: Optional[int] = None):
    """An edit pass in a workspace of checkouts, with the owner's side proven
    untouched: the provider's sandbox or guard is asserted, never only trusted."""
    owners = list(worktrees)
    before = workspaces.owner_snapshot(owners, ignore=[cfg.history_dir])
    pointers = ws.git_pointers()
    res = p.edit(prompt, worktrees=worktrees, workspace=ws, session=session, timeout=timeout,
                 kind=kind, report=report)
    moved = workspaces.ReviewWorkspace.changed(
        {"owner": before},
        {"owner": workspaces.owner_snapshot(owners, ignore=[cfg.history_dir])})
    if moved:
        res.ok, res.rate_limited = False, False
        res.stderr = (f"{p.label} modified the owner's checkout directly: "
                      + "; ".join(moved[:6]))
    elif ws.git_pointers() != pointers:
        res.ok, res.rate_limited = False, False
        res.stderr = (f"{p.label} changed the .git file of its worktree: nothing it wrote is "
                      "used, and no git command is run there")
    return res


def seed_working_trees(cl, cfg, repos: list) -> dict:
    """{resolved repo: its uncommitted state as a diff}, untracked files included."""
    seeds = {}
    for r in repos:
        r = Path(r).resolve()
        excludes = cl.artifact_excludes(r, cfg.plan_path)
        cl.git_run(r, "add", "-N", "--", *(["."] + excludes))
        seeds[r] = cl.git_run(r, "diff", "--binary", "HEAD", "--", *(["."] + excludes)).stdout
    return seeds


def edit_workspace(p, prefix: str, key_parts: list):
    """The WriteWorkspace a provider edits in. One that works directly in the
    directory it is given gets a plain one."""
    return (p.write_workspace(prefix, key_parts) if p.isolated
            else workspaces.WriteWorkspace.for_run(prefix, key_parts))


def fix_in_isolation(cl, cfg, report, p, prompt: str, repos: list, *,
                     session: Optional[str], timeout: Optional[int]):
    """The --verify fixer for a drafter that cannot edit the user's checkout
    in place: it edits a copy seeded with the working tree, and exactly what
    it changed is applied back, uncommitted. The next verify round reviews
    the result; nothing is committed on the strength of this pass."""
    ws = edit_workspace(p, "verify-fix", [str(cfg.plan_path),
                                          *(str(Path(r).resolve()) for r in repos)])
    try:
        for note in ws.ensure(repos, reset=True, seed_diffs=seed_working_trees(cl, cfg, repos)):
            log(f"verify fix workspace: {note}")
        dirs = "\n".join(f"- {wt.name}/" for wt in ws.worktrees.values())
        if p.isolated:
            prompt += ("\n\nWorkspace: the working tree(s) to fix are these directories; edit "
                       f"files only inside them:\n{dirs}\n")
        res = _run_isolated_edit(cl, cfg, report, p, prompt, ws, dict(ws.worktrees),
                                 kind="verify-fix", session=session, timeout=timeout)
        if res.ok:
            for d in ws.collect_diffs():
                _apply_patch_to_repo(cl, d["repo"], d["diff"], check_overlap=False)
        return res
    finally:
        ws.remove()


def _isolated_implement(cl, cfg, report, targets: list, usage_by_agent: dict, p) -> int:
    """Implement in detached worktrees; the owner's checkout changes only on
    --apply-impl or after a verified audit."""
    prior_impl = pipeline_roles.load_impl_state(cfg.history_dir) or {}
    resuming = (prior_impl.get("implementer") == p.name
                and prior_impl.get("outcome") not in (None, "done")
                and bool(prior_impl.get("session_id")))
    ws = p.write_workspace("impl", [str(cfg.plan_path),
                                    *(str(Path(t).resolve()) for t in targets)])
    for n in ws.ensure(targets, reset=not resuming):
        log(f"{p.name} implement: {n}")
    plan_ref = ws.place(cfg.plan_path)
    repo_lines = "\n".join(f"- {wt.name}/ (for repo {Path(r).name})"
                           for r, wt in ws.worktrees.items())
    prompt = (
        f"COUNTERSIGN IMPLEMENTATION ({p.label} implementer).\n"
        f"The agreed plan is in {plan_ref} in this workspace: read it completely "
        "and implement it inside the repository worktree(s) listed below.\n\n"
        f"Target worktree directories:\n{repo_lines}\n\n"
        "Rules:\n"
        "- Edit ONLY files inside the target worktree directories above.\n"
        "- Do NOT touch .git/, .agents/, .gemini/, .codex/, countersign/, or secret/.env files.\n"
        "- Do NOT run git commit, git push, or branch operations.\n"
        "- Follow the plan accurately; if a small detail is unspecified, choose the "
        "simplest clean option and note it in your final summary.\n"
        "- Reply with a concise summary listing every changed file, key decisions, "
        "and any tests added or updated.\n"
    )
    report.implement_attempted = True
    res = _run_isolated_edit(cl, cfg, report, p, prompt, ws, dict(ws.worktrees), kind="impl",
                             session=prior_impl.get("session_id") if resuming else None)
    providers.add_usage(usage_by_agent, res.usage, p.name)
    p.note_model(report, res, "implementer")
    if res.model:
        report.agent_models.setdefault("implementer", f"{p.name} {res.model}")

    checks_out = _run_worktree_checks(cfg.checks, ws.worktrees, cfg.timeout) if res.ok else []
    pipeline_roles.save_impl_state(cfg.history_dir, {
        "implementer": p.name,
        "drafter": cfg.drafter,
        "plan_reviewer": _plan_reviewer(cfg),
        "model_served": res.model,
        "session_id": res.session_id,
        "mode": "worktree",
        "workspace_root": str(ws.root),
        "repos": [
            {"repo": str(Path(r).resolve()), "branch": cl._git_branch(Path(r)),
             "worktree": str(wt), "base": ws.bases[r]}
            for r, wt in ws.worktrees.items()
        ],
        "checks": checks_out,
        "plan_sha256": report.plan_sha256,
        "reply_summary": (res.text or "")[:2000],
        "outcome": "done" if res.ok else ("rate-limited" if res.rate_limited else "error"),
    })
    report.repos_touched = [str(Path(r).resolve()) for r in targets]
    if not res.ok:
        cl.record_failure(res, f"{p.label} implementer failed", cfg, report)
        return cl.EXIT_ERROR
    log(f"{p.name} implement done in isolated worktree(s) under {ws.root}; "
        "caller checkout untouched (run --apply-impl or --stage audit)")
    return cl.EXIT_CONSENSUS


def _plan_reviewer(cfg) -> Optional[str]:
    state = pipeline_roles.load_review_state(cfg.history_dir) or {}
    return state.get("reviewer") or cfg.reviewer or None


def implement_targets(cl, cfg, report, targets: list, usage_by_agent: dict) -> int:
    """The implementation pass, for --stage implement and for a review with
    --implement. Branch-guarded: every branch is checked before anything runs."""
    p = cl.backends(cfg).get(cfg.implementer)
    names = ", ".join(t.name for t in targets)
    report.repos_touched = [str(Path(r).resolve()) for r in targets]
    if cfg.dry_run:
        log(f"DRY-RUN {p.name} implement for {names}")
        report.implement_attempted = True
        report.outcome = "implement-done"
        return cl.EXIT_CONSENSUS
    if _guard_branches(cl, targets, report, "implement"):
        return cl.EXIT_BLOCKED_ON_BRANCH

    if p.isolated:
        rc = _isolated_implement(cl, cfg, report, targets, usage_by_agent, p)
        if rc != cl.EXIT_CONSENSUS:
            return rc
    elif p.delegated:
        p.resolve()
        log(f"implement pass: {p.label} works in delegate worktrees; the caller's tree "
            "stays untouched until the diff is applied")
        report.implement_attempted = True
        if cl.delegate_implement(cfg, report, targets) != "ok":
            return cl.EXIT_ERROR
        drun = cl.load_delegate_run(cfg.history_dir) or {}
        pipeline_roles.save_impl_state(cfg.history_dir, {
            "implementer": p.name,
            "drafter": cfg.drafter,
            "plan_reviewer": _plan_reviewer(cfg),
            "model_served": drun.get("model_served"),
            "session_id": drun.get("run_id"),
            "delegate_run_id": drun.get("run_id"),
            "mode": "worktree",
            "repos": drun.get("repos") or [],
            "plan_sha256": report.plan_sha256,
            "outcome": "done",
        })
    else:
        last = None
        for repo in targets:
            log(f"implement pass: {p.name} is editing {repo} on branch "
                f"'{cl._git_branch(repo)}' (changes stay UNCOMMITTED)")
            report.implement_attempted = True
            impl = p.edit(cl.build_implement_prompt(cfg.plan_path, repo, targets),
                          worktrees={repo: repo}, report=report)
            providers.add_usage(usage_by_agent, impl.usage, p.name)
            if not impl.ok:
                cl.record_failure(impl, f"implement pass failed for {repo}", cfg, report)
                return cl.EXIT_ERROR
            last = impl if impl.session_id else last
        pipeline_roles.save_impl_state(cfg.history_dir, {
            "implementer": p.name,
            "drafter": cfg.drafter,
            "plan_reviewer": _plan_reviewer(cfg),
            "model_served": last.model if last else None,
            "session_id": last.session_id if last else None,
            "mode": "working-tree",
            "repos": [{"repo": str(Path(r).resolve()), "branch": cl._git_branch(Path(r)),
                       "worktree": None, "base": None} for r in targets],
            "plan_sha256": report.plan_sha256,
            "outcome": "done",
        })
        log(f"{p.name} implement finished (changes stay uncommitted; request an audit when "
            "ready)")
    report.outcome = "implement-done"
    return cl.EXIT_CONSENSUS


def _unfinished(impl_state: Optional[dict], report) -> bool:
    """True when the recorded implementation pass failed. What it left in its
    worktree is half done, or was written by a pass that broke the rules."""
    outcome = (impl_state or {}).get("outcome")
    if (impl_state or {}).get("mode") != "worktree" or outcome in (None, "done"):
        return False
    report.outcome = "error"
    report.error = (f"the last implementation pass did not finish ({outcome}): re-run "
                    "--stage implement first, nothing is applied or audited")
    log(f"ERROR {report.error}")
    return True


def run_implement_stage(cl, cfg, report) -> int:
    """Opt-in Stage 2: implement the plan (or record/apply an implementation)."""
    usage_by_agent = providers.new_usage()
    report.usage = usage_by_agent
    report.stage = "implement"
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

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
                "plan_reviewer": _plan_reviewer(cfg),
                "model_served": None,
                # the host's own chat, when the host is who implemented
                "session_id": (cfg.fork_session_id if cfg.implementer == cfg.drafter
                               else None),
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
        if _unfinished(impl_state, report):
            return cl.EXIT_ERROR
        owner_repos = [Path(r["repo"]) for r in impl_state.get("repos") or []]
        if _guard_branches(cl, owner_repos, report, "apply"):
            return cl.EXIT_BLOCKED_ON_BRANCH
        if providers.adapter(impl_state.get("implementer")).delegated:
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

    return implement_targets(cl, cfg, report, targets, usage_by_agent)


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
                                   ws, usage_by_agent: dict) -> tuple[bool, str]:
    """Run the Auditor in edit mode inside the isolated/snapshotted worktree(s)."""
    if cfg.dry_run:
        log(f"DRY-RUN auditor ({auditor}) applying agreed fix")
        return True, "dry-run auditor fix"
    p = cl.backends(cfg).get(auditor)
    if p.isolated:
        plan_ref = ws.place(cfg.plan_path)
        fix_ref = ws.write_text("agreed-fix-plan.json", json.dumps(fix_plan, indent=2))
        repo_lines = "\n".join(f"- {Path(wt).name}/" for wt in worktrees_by_repo.values())
        res = _run_isolated_edit(
            cl, cfg, report, p,
            "COUNTERSIGN AUDIT - PHASE C (AUDITOR APPLIES AGREED FIX).\n"
            f"The agreed plan is at {plan_ref} and the consensus fix plan is at {fix_ref}.\n"
            f"Target worktree directories:\n{repo_lines}\n\n"
            "Apply ONLY the agreed_fixes in the consensus fix plan to the target worktree "
            "directories. Do NOT touch .git/, .agents/, .gemini/, .codex/, countersign/, or .env "
            "files, and do NOT run git commit, git push, or branch operations. "
            "Reply with a short summary of every file edited and how each fix ID was resolved.",
            ws, worktrees_by_repo, kind="audit-fix")
    else:
        res = p.edit(pipeline_roles.build_auditor_fix_prompt(intent_text, fix_plan),
                     worktrees=worktrees_by_repo, workspace=ws, report=report)
    providers.add_usage(usage_by_agent, res.usage, auditor)
    if not res.ok:
        cl.record_failure(res, f"{auditor} auditor fix failed", cfg, report)
        return False, report.error or res.stderr
    return True, res.text.strip()[:2000]


def _drop_impl_workspace(cl, cfg, report, impl_state: dict) -> None:
    """The implementer's worktrees, once their work is committed."""
    if providers.adapter(impl_state.get("implementer")).delegated:
        cl.delegate_clean_all(cfg, report)
    elif impl_state.get("workspace_root") and Path(impl_state["workspace_root"]).exists():
        ws = workspaces.WriteWorkspace(Path(impl_state["workspace_root"]))
        ws.worktrees = {Path(r["repo"]).resolve(): Path(r["worktree"])
                        for r in impl_state.get("repos") or []}
        ws.remove()


def _drop_fix_workspace(root: Optional[str]) -> None:
    if root and Path(root).exists():
        workspaces.WriteWorkspace(Path(root)).load().remove()


def _ask_json(cl, cfg, backend: str, prompt: str, usage_by_agent: dict, *, parse,
              session: Optional[str], prepared=None, schema: Optional[dict] = None,
              retries: int = 1) -> tuple:
    """(result, parsed reply or None, session). An unparseable reply is asked
    for again; a failed call comes back at once."""
    chained = cfg.strategy == "chained"
    for attempt in range(retries + 1):
        res = _call_backend_readonly(
            cl, backend, prompt + (cl.JSON_ONLY_NOTE if attempt else ""), cfg, usage_by_agent,
            session=session if chained else None, prepared=prepared, schema=schema)
        if not res.ok:
            return res, None, session
        if chained and res.session_id:
            session = res.session_id
        ok, parsed = parse(res.text)
        if ok:
            return res, parsed, session
        log(f"audit: {backend}'s reply was not valid JSON")
    return res, None, session


def _parse_verdict(cl):
    def parse(text):
        verdict = cl.parse_verdict(text)
        return verdict.raw_ok, verdict
    return parse


def _ask_human(cfg, report, questions: list, settled: dict) -> bool:
    """True when the audit has to wait for answers only the user can give."""
    fresh = [q for q in questions or [] if q["question"] not in settled]
    if not fresh:
        return False
    oq_path = cfg.history_dir / "open-questions.json"
    if not cfg.dry_run:
        oq_path.write_text(json.dumps([{**q, "answer": ""} for q in fresh],
                                      indent=2, ensure_ascii=False), encoding="utf-8")
    report.open_questions_file = str(oq_path)
    report.open_questions = fresh
    report.outcome = "blocked-on-human"
    return True


def _land(cl, cfg, report, impl_state: dict, repos: list, intent_text: str, minors: list, *,
          is_worktree_mode: bool, fix_patches: Optional[dict] = None) -> int:
    """Put the audited work into the owner's checkouts, and commit it unless
    --no-commit. Worktree mode brings the whole implementation; otherwise it
    is there already and only the auditor's fix is applied."""
    if cfg.dry_run:
        return cl.EXIT_CONSENSUS
    applied_paths = None
    if is_worktree_mode:
        owner_repos = [Path(r["repo"]) for r in impl_state.get("repos") or []]
        if _guard_branches(cl, owner_repos, report, "commit"):
            return cl.EXIT_BLOCKED_ON_BRANCH
        if providers.adapter(impl_state.get("implementer")).delegated:
            applied_paths = cl.delegate_apply_all(cfg, report)
            if applied_paths is None:
                return cl.EXIT_ERROR
        else:
            diffs, _ = _collect_audit_diffs(cl, cfg, repos, impl_state)
            applied_paths = {Path(d["repo"]).resolve(): _apply_patch_to_repo(cl, d["repo"], d["diff"])
                             for d in diffs if d["diff"].strip()}
    elif fix_patches:
        todo = {Path(r): text for r, text in fix_patches.items() if text.strip()}
        if _guard_branches(cl, list(todo), report, "commit"):
            return cl.EXIT_BLOCKED_ON_BRANCH
        for repo, text in todo.items():
            # No overlap check: the patch was made directly on top of the
            # owner's uncommitted working-tree state
            _apply_patch_to_repo(cl, repo, text, check_overlap=False)
    if cfg.no_commit:
        return cl.EXIT_CONSENSUS
    rc = _commit_touched_repos(cl, cfg, report, repos, intent_text, minors,
                               applied_paths=applied_paths)
    if rc == cl.EXIT_CONSENSUS and is_worktree_mode:
        _drop_impl_workspace(cl, cfg, report, impl_state)
    return rc


def run_audit_stage(cl, cfg, report) -> int:
    """Opt-in Stage 3: Deliberative Audit.

    Phases:
      A (report)     : Auditor reviews diff read-only -> findings reported
      B (deliberate) : Implementer & Auditor deliberate to consensus fix plan
      C (apply-fix)  : Auditor applies ONLY the agreed fix in isolated/snapshotted worktree
      D (verify-fix) : Implementer checks patch (read-only) -> agrees & records lessons,
                       then verified diff is applied and auto-committed (unless --no-commit).
    """
    usage_by_agent = providers.new_usage()
    report.usage = usage_by_agent
    report.verify_mode = True
    report.stage = "audit"
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

    impl_state = pipeline_roles.load_impl_state(cfg.history_dir)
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
    audit_round = int(audit_state.get("round") or 1)
    if current_phase in selection.AUDIT_DONE:
        # that audit is over: this one is new, and keeps the old one's records
        audit_state, current_phase, audit_round = {}, "", audit_round + 1
    choice = cfg.auditor_choice
    # A session means something only to the provider that made it
    auditor_session: Optional[str] = (
        audit_state.get("auditor_session_id")
        if audit_state.get("auditor") == auditor and not (choice and choice.switched) else None)
    impl_session: Optional[str] = None
    if cl.backends(cfg).get(implementer).resumes_implement_session:
        for state, key in ((audit_state, "implementer_session_id"), (impl_state or {}, "session_id")):
            if state.get("implementer") == implementer and state.get(key):
                impl_session = state[key]
                break
    minors_total: list = list(audit_state.get("minors") or [])

    def save_state(**fields) -> None:
        audit_state.update({
            "implementer": implementer, "auditor": auditor, "round": audit_round,
            "auditor_session_id": auditor_session, "implementer_session_id": impl_session,
            **fields})
        if choice is not None:
            audit_state.update(auditor_source=choice.source, auditor_pinned=choice.pinned,
                               exhausted_auditors=list(choice.exhausted),
                               auditor_history=list(choice.history))
        if not cfg.dry_run:
            pipeline_roles.save_audit_state(cfg.history_dir, audit_state)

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

    if _unfinished(impl_state, report):
        return cl.EXIT_ERROR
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

        # Recorded before anything is spent: a re-run finds the same auditor
        save_state(phase="report", diff_patch_file=str(diff_patch_path))
        while True:
            p = cl.backends(cfg).get(auditor)
            prep = p.prepare([cfg.plan_path], attach=diff_patch_path,
                             attach_label="DIFF (git diff)")
            prompt = cl.build_verify_review_prompt(
                cfg.plan_path.name, intent_text, cfg.review_rules, settled, [],
                doc_ref=prep.ref(cfg.plan_path))
            diff_ref = prep.ref(diff_patch_path)
            if diff_ref:
                prompt += (f"\n\nThe git diff under review is the file {diff_ref} in this "
                           "workspace: read all of it before reviewing.")
            res, verdict, auditor_session = _ask_json(
                cl, cfg, auditor, prompt, usage_by_agent, parse=_parse_verdict(cl),
                session=auditor_session, prepared=prep, schema=VERDICT_SCHEMA,
                retries=cfg.review_parse_retries)
            if res.ok:
                break
            # A usage limit may hand the audit on, but only before the auditor
            # has findings: it has to deliberate on and fix its own.
            if (res.rate_limited and choice and not choice.pinned and cfg.reviewer_priority
                    and not findings_numbered):
                spent = auditor
                moved = selection.fail_over(
                    "auditor", choice, order=cfg.reviewer_priority, excluded=implementer,
                    checks=cfg.hook_checks, reset_at=res.reset_at)
                report.warnings += [w for w in choice.warnings if w not in report.warnings]
                if moved:
                    cl.backends(cfg).close(spent, report, "replaced")
                    auditor = cfg.verify_reviewer = report.auditor = choice.name
                    auditor_session = None
                    save_state()
                    cl.backends(cfg).get(auditor).ready(report)
                    continue
                save_state()
                res.stderr = ("every auditor in the priority order is at its usage limit: "
                              f"{selection.limits_text(choice.exhausted)}. {res.stderr}")
            cl.record_failure(res, f"audit Phase A ({auditor}) failed", cfg, report)
            return cl.EXIT_ERROR
        if verdict is None:
            report.outcome = "error"
            report.error = "audit Phase A: auditor reply was not valid JSON even after retry"
            log(f"ERROR {report.error}")
            return cl.EXIT_ERROR
        p.note_model(report, res, "auditor")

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

        if _ask_human(cfg, report, verdict.open_questions, settled):
            save_state()
            return cl.EXIT_BLOCKED_ON_HUMAN

        if not findings_numbered:
            log(f"audit Phase A clean ({auditor}): 0 blocking, {len(verdict.minor)} minor")
            rc = _land(cl, cfg, report, impl_state or {}, repos, intent_text, minors_total,
                       is_worktree_mode=is_worktree_mode)
            if rc != cl.EXIT_CONSENSUS:
                return rc
            save_state(phase="clean", findings=[], minors=minors_total, commits=report.commits)
            report.outcome = "audit-clean"
            return cl.EXIT_CONSENSUS

        # Blocking findings present
        save_state(phase="findings-reported", findings=findings_numbered,
                   findings_file=str(findings_file), diff_patch_file=str(diff_patch_path),
                   minors=minors_total)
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
            prep = cl.backends(cfg).get(implementer).prepare(
                attach=diff_patch_path if diff_patch_path.is_file() else None,
                attach_label="DIFF (git diff)")
            impl_prompt = pipeline_roles.build_implementer_deliberation_prompt(
                intent_text, working_findings, prior_delib, settled,
                diff_ref=prep.ref(diff_patch_path))
            impl_res, parsed_i, impl_session = _ask_json(
                cl, cfg, implementer, impl_prompt, usage_by_agent,
                parse=pipeline_roles.parse_implementer_deliberation,
                session=impl_session, prepared=prep, schema=DELIBERATION_SCHEMA)
            if not impl_res.ok:
                cl.record_failure(impl_res, f"deliberation implementer ({implementer}) failed", cfg, report)
                return cl.EXIT_ERROR
            if parsed_i is None:
                report.outcome = "error"
                report.error = "deliberation: implementer reply was not valid JSON"
                return cl.EXIT_ERROR

            if _ask_human(cfg, report, parsed_i["open_questions"], settled):
                save_state()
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
            # an auditor that starts fresh has not seen the diff
            prep = cl.backends(cfg).get(auditor).prepare(
                attach=(diff_patch_path if diff_patch_path.is_file()
                        and not (auditor_session and cfg.strategy == "chained") else None),
                attach_label="DIFF (git diff)")
            if prep.ref(diff_patch_path):
                aud_prompt += (f"\n\nThe audited git diff is the file {prep.ref(diff_patch_path)} "
                               "in this workspace.")
            aud_res, parsed_a, auditor_session = _ask_json(
                cl, cfg, auditor, aud_prompt, usage_by_agent,
                parse=pipeline_roles.parse_auditor_deliberation,
                session=auditor_session, prepared=prep,
                schema=AUDIT_DELIBERATION_RESPONSE_SCHEMA)
            if not aud_res.ok:
                cl.record_failure(aud_res, f"deliberation auditor ({auditor}) failed", cfg, report)
                return cl.EXIT_ERROR
            if parsed_a is None:
                report.outcome = "error"
                report.error = "deliberation: auditor reply was not valid JSON"
                return cl.EXIT_ERROR

            if not cfg.dry_run:
                (cfg.history_dir / f"audit-deliberation-v{d_round:02d}.json").write_text(
                    json.dumps({"round": d_round, "implementer": parsed_i,
                                "auditor": parsed_a, "consensus": parsed_a["resolved"]},
                               indent=2, ensure_ascii=False), encoding="utf-8")

            if _ask_human(cfg, report, parsed_a["open_questions"], settled):
                save_state()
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
            save_state(phase="deadlock")
            report.outcome = "audit-deadlock"
            log("AUDIT DEADLOCK: auditor and implementer did not converge on a fix plan")
            return cl.EXIT_VERIFY_NO_CONSENSUS

        if not cfg.dry_run:
            fix_plan_file.write_text(json.dumps(fix_plan, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
            save_state(phase="fix-consensus", fix_plan_file=str(fix_plan_file))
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
            rc = _land(cl, cfg, report, impl_state or {}, repos, intent_text, minors_total,
                       is_worktree_mode=is_worktree_mode)
            if rc != cl.EXIT_CONSENSUS:
                return rc
            save_state(phase="verified", commits=report.commits)
            report.outcome = "audit-verified"
            return cl.EXIT_CONSENSUS

        pre_fix_refs: dict = {}
        fix_ws: Optional[workspaces.WriteWorkspace] = None
        impl_worktrees: dict = {}      # where a fix made elsewhere has to go, once agreed
        prov = cl.backends(cfg).get(auditor)
        ws_key = [str(cfg.plan_path), *(str(Path(r).resolve()) for r in repos)]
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
                if prov.isolated:
                    # It edits only checkouts its sandbox or guard was set up
                    # for: a second set, at the commit just made.
                    impl_worktrees = worktrees_by_repo
                    fix_ws = edit_workspace(prov, "audit-fix", ws_key)
                    for note in fix_ws.ensure(list(impl_worktrees), reset=True, revisions={
                            repo: pre_fix_refs[str(repo)] for repo in impl_worktrees}):
                        log(f"audit Phase C workspace: {note}")
                    fix_ws_root = str(fix_ws.root)
                    worktrees_by_repo = dict(fix_ws.worktrees)
        else:
            # Working-tree mode: isolate the auditor's edits in a seeded
            # WriteWorkspace so the owner's tree stays untouched until Phase D!
            seed_diffs = seed_working_trees(cl, cfg, repos)
            fix_ws = edit_workspace(prov, "audit-fix", ws_key)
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
            save_state(phase="fix-applied", fix_patch_file=str(fix_patch_path),
                       fix_summary=fix_summary, fix_checks=fix_checks,
                       fix_workspace_root=fix_ws_root, pre_fix_refs=pre_fix_refs,
                       per_repo_fix_patches=per_repo_fix_patches,
                       fix_made_elsewhere=bool(impl_worktrees))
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
        prep = cl.backends(cfg).get(implementer).prepare(
            [patch_file] if patch_file.is_file() else [])
        log(f"audit Phase D: implementer ({implementer}) checking auditor's fix patch & recording lessons")
        check_prompt = pipeline_roles.build_implementer_fix_check_prompt(
            intent_text, fix_plan or {}, fix_patch_text, fix_summary, fix_checks,
            patch_ref=prep.ref(patch_file))
        check_res, parsed_c, impl_session = _ask_json(
            cl, cfg, implementer, check_prompt, usage_by_agent,
            parse=pipeline_roles.parse_fix_check, session=impl_session, prepared=prep,
            schema=FIX_CHECK_SCHEMA)
        if not check_res.ok:
            cl.record_failure(check_res, f"audit Phase D ({implementer}) failed", cfg, report)
            return cl.EXIT_ERROR
        if parsed_c is None:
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

        # Worktree mode: the implementer's checkouts hold the fix exactly when
        # it is agreed, so --apply-impl never lands a disputed one.
        impl_checkouts = ({str(Path(r["repo"]).resolve()): Path(r["worktree"])
                           for r in (impl_state or {}).get("repos") or []}
                          if is_worktree_mode and not cfg.dry_run else {})

        def move_fix(reverse: bool) -> None:
            for repo, text in (audit_state.get("per_repo_fix_patches") or {}).items():
                if repo in impl_checkouts:
                    _apply_patch_to_repo(cl, impl_checkouts[repo], text, check_overlap=False,
                                         reverse=reverse)

        if parsed_c["verdict"] == "disagree":
            if not audit_state.get("fix_made_elsewhere"):
                move_fix(reverse=True)
            save_state(phase="fix-disputed", disagreements=parsed_c["disagreements"])
            report.outcome = "audit-fix-disputed"
            log(f"AUDIT FIX DISPUTED by implementer ({implementer}): "
                f"{len(parsed_c['disagreements'])} disagreement(s); nothing applied or committed")
            return cl.EXIT_AUDIT_DISPUTED

        # Implementer agreed! Apply verified changes & auto-commit (unless --no-commit)
        log(f"audit Phase D: implementer ({implementer}) AGREED with auditor's fix "
            f"({len(parsed_c['lessons_learned'])} lesson(s) recorded)")
        if audit_state.get("fix_made_elsewhere"):
            move_fix(reverse=False)
            save_state(fix_made_elsewhere=False)     # a re-run must not apply it twice
        rc = _land(cl, cfg, report, impl_state or {}, repos, intent_text, minors_total,
                   is_worktree_mode=is_worktree_mode,
                   fix_patches=audit_state.get("per_repo_fix_patches"))
        if rc != cl.EXIT_CONSENSUS:
            return rc
        if not cfg.dry_run:
            _drop_fix_workspace(fix_ws_root)
        save_state(phase="verified", commits=report.commits)

        report.outcome = "audit-verified"
        return cl.EXIT_CONSENSUS

    report.outcome = "error"
    report.error = f"unknown audit phase {start_phase!r}"
    return cl.EXIT_ERROR
