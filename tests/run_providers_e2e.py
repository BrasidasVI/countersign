#!/usr/bin/env python3
"""End-to-end tests for "every provider is equal" (stub CLIs, real git
repositories, no network, no real agent CLI on the PATH).

  M   the matrix: every ordered pair of Claude, Codex and Gemini as host and
      other, through a review with a revision, implement, and an audit with a
      fix - once with the third CLI absent, once with all three installed
  S   who reviews: implied, asked (exit 9, nothing spent), none, saved settings
  P   priority order: only a usage limit moves on; what the replacement gets
  A   the same for the auditor, before it has findings
  F   preflight, its markers, host sandboxes
  R   regressions: a repository called "countersign", --verify with a drafter
      that cannot edit in place, cleanup, Codex failures
"""
from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "countersign_loop.py"
STUBS = {"claude": ("claude", "stub_claude.py"), "codex": ("codex", "stub_codex.py"),
         "gemini": ("agy", "stub_agy.py")}
IMPLEMENTED = {"claude": "stub-implement.txt", "codex": "codex-implemented.txt",
               "gemini": "gemini-implemented.txt"}
FIXED = {"claude": "audit-fix-applied.txt", "codex": "codex-audit-fix.txt",
         "gemini": "gemini-audit-fix.txt"}
failures: list = []


def check(name: str, cond, detail="") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}"
          + (f"  [{str(detail)[-1500:]}]" if detail and not cond else ""), flush=True)
    if not cond:
        failures.append(name)


def git(repo, *argv) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True,
                          check=True).stdout


class Scene:
    """One home directory, one repository with a plan, and a PATH that holds
    exactly the named agent CLIs."""

    def __init__(self, tmp: Path, name: str, clis=("claude", "codex", "gemini"), *,
                 repo_name: str = "app", config: dict | None = None, **env):
        self.base = tmp / name
        self.home = self.base / "home"
        self.home.mkdir(parents=True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for tool in ("git", "sh", "env", "cat", "printf", "test"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.install(*clis)
        if config is not None:
            self.config(config)
        self.repo = self.base / repo_name
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "README.md").write_text("# App\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".countersign/\n", encoding="utf-8")
        self.plan = self.repo / "plan.md"
        self.plan.write_text("# Plan\n\n## Goal\n\nAdd a health endpoint with tests.\n",
                             encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        git(self.repo, "checkout", "-q", "-b", "feat/work")
        self.history = self.repo / ".countersign" / "plan-history"
        self.env = {"HOME": str(self.home), "PATH": str(self.bin), "LANG": "C.UTF-8",
                    "CS_STUB_STATE_DIR": str(self.base), "CS_STUB_KEY": "k",
                    "CS_STUB_MATRIX": "1", **env}

    def install(self, *clis) -> None:
        for cli in clis:
            command, stub = STUBS[cli]
            path = self.bin / command
            path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / stub}" "$@"\n')
            path.chmod(0o755)

    def config(self, section: dict) -> None:
        d = self.home / ".countersign"
        d.mkdir(exist_ok=True)
        (d / "config.json").write_text(json.dumps({"countersign": section}))

    def seed_claude_transcript(self, sid: str = "seeded-claude-session") -> Path:
        encoded = re.sub(r"[^A-Za-z0-9-]", "-", str(self.repo.resolve()))
        proj = self.home / ".claude" / "projects" / encoded
        proj.mkdir(parents=True, exist_ok=True)
        path = proj / f"{sid}.jsonl"
        path.write_text(
            json.dumps({"sessionId": sid, "type": "user", "message": "seeded"}) + "\n",
            encoding="utf-8")
        return path

    def run(self, *args, plan: bool = True, no_fork: bool = True, **env) -> tuple:
        proc = subprocess.run(
            [sys.executable, str(ENGINE), *([str(self.plan)] if plan else []),
             *(["--link-repo", str(self.repo)] if plan else []),
             "--heartbeat", "0", "--max-retries", "0",
             *(["--no-fork"] if no_fork else []), *args],
            capture_output=True, text=True, env={**self.env, **env}, cwd=self.repo, timeout=240)
        lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
        return proc.returncode, json.loads(lines[-1]) if lines else {}, proc.stderr

    def calls(self, provider=None) -> list:
        path = self.base / "cs-stub-state" / "calls.jsonl"
        rows = [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if provider in (None, r["provider"])]

    def state(self, name="review-state") -> dict:
        path = self.history / f"{name}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def workspaces(self) -> list:
        wt = self.home / ".countersign" / "wt"
        return sorted(p.name for p in wt.iterdir()) if wt.is_dir() else []


# --------------------------------------------------------------------------

def matrix_pair(tmp: Path, host: str, other: str, third: bool) -> list:
    """Returns (name, ok, detail) rows; runs in a thread."""
    rows = []
    label = f"M {host} hosts, {other} reviews" + (", all installed" if third else ", third absent")

    def row(name, ok, detail=""):
        rows.append((f"{label}: {name}", ok, detail))

    s = Scene(tmp, f"m-{host}-{other}-{int(third)}",
              ("claude", "codex", "gemini") if third else (host, other))
    who = ["--drafter", host]
    rc, rep, err = s.run("--step", *who, *(["--reviewer", other] if third else []))
    row("round 1 objects", rc == 7 and rep["reviewer"] == other
        and rep["conductor_brief"]["blocking_count"] == 1, f"{rc} {rep} {err}")
    rc, rep, err = s.run("--step", "--continue-review", *who)
    row("the host revises, round 2 agrees",
        rc == 0 and rep["outcome"] == "consensus" and "## Stub revision" in s.plan.read_text()
        and {c["provider"] for c in s.calls()} == {host, other}, f"{rc} {rep} {err}")
    row("nothing is left behind", s.workspaces() == [], s.workspaces())
    # third absent: the host implements; all installed: the other one does
    impl, aud = (other, host) if third else (host, other)
    git(s.repo, "commit", "-qam", "agreed plan")
    head = git(s.repo, "rev-parse", "HEAD")
    rc, rep, err = s.run("--stage", "implement", "--implementer", impl, *who)
    row(f"{impl} implements", rc == 0 and rep["outcome"] == "implement-done", f"{rc} {rep} {err}")
    if impl != "claude":
        row("the owner's checkout is untouched until the audit",
            not git(s.repo, "status", "--porcelain").strip(), git(s.repo, "status", "--porcelain"))
    rc, rep, err = s.run("--stage", "audit", *who)
    row(f"{aud} audits and fixes, {impl} agrees",
        rc == 0 and rep["outcome"] == "audit-verified" and rep["auditor"] == aud
        and rep["implementer"] == impl and rep["lessons_learned"], f"{rc} {rep} {err}")
    files = git(s.repo, "show", "--name-only", "--format=", "HEAD").split()
    row("implementation and fix are committed together",
        git(s.repo, "rev-parse", "HEAD~1") == head
        and {IMPLEMENTED[impl], FIXED[aud]} <= set(files), files)
    row("the checkout is clean and no workspace is left",
        not git(s.repo, "status", "--porcelain").strip() and s.workspaces() == []
        and len(git(s.repo, "worktree", "list").splitlines()) == 1,
        f"{s.workspaces()} {git(s.repo, 'worktree', 'list')}")
    row("tokens are counted under each provider's own name",
        {k for k, v in rep["usage"].items() if v} == {impl, aud}, rep["usage"])
    return rows


def matrix(tmp: Path) -> None:
    print("scenario M: every ordered pair, three stages")
    jobs = [(h, o, t) for h, o in itertools.permutations(STUBS, 2) for t in (False, True)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for rows in pool.map(lambda j: matrix_pair(tmp, *j), jobs):
            for r in rows:
                check(*r)


def selection(tmp: Path) -> None:
    print("scenario S: who reviews")
    s = Scene(tmp, "s-ask")
    rc, rep, err = s.run("--step", "--drafter", "claude")
    check("S three hooked up, none named: exit 9, both candidates, nothing spent",
          rc == 9 and rep["outcome"] == "needs-provider-choice"
          and rep["provider_choice_role"] == "reviewer"
          and sorted(rep["provider_candidates"]) == ["codex", "gemini"]
          and rep["providers_checked"]["codex"]["signed_in"] is True
          and not s.calls() and not s.history.exists(), f"{rc} {rep}")
    rc, rep, _ = s.run("--step", "--drafter", "claude", "--dry-run")
    check("S a dry run previews the question", rc == 9, rep)
    rc, rep, _ = s.run("--step", "--drafter", "claude", "--reviewer", "openai")
    check("S a named reviewer is used without asking", rc == 7 and rep["reviewer"] == "codex", rep)
    s.config({"reviewer": "gemini"})
    rc, rep, err = s.run("--step", "--continue-review", "--drafter", "claude")
    check("S the review in progress keeps its reviewer, whatever the settings say",
          rc == 0 and rep["reviewer"] == "codex", f"{rc} {rep} {err}")
    s2 = Scene(tmp, "s-decisions", config={"reviewer": "codex"}, CS_STUB_MATRIX="",
               CS_AGY_MODE="openq")
    rc, rep, _ = s2.run("--step", "--drafter", "claude", "--reviewer", "gemini")
    questions = json.loads(Path(rep["open_questions_file"]).read_text())
    decisions = s2.base / "decisions.json"
    decisions.write_text(json.dumps([{**q, "answer": "flag on"} for q in questions]))
    rc, rep, err = s2.run("--step", "--drafter", "claude", "--decisions", str(decisions))
    check("S so does one resumed with the user's decisions",
          rc == 0 and rep["reviewer"] == "gemini", f"{rc} {rep} {err}")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("S a new review follows the settings", rep["reviewer"] == "gemini", rep)

    s = Scene(tmp, "s-implement-ask")
    (s.repo / "x.txt").write_text("x\n")
    s.run("--stage", "implement", "--record-implement", "--implementer", "claude",
          "--drafter", "claude")
    rc, rep, _ = s.run("--stage", "audit", "--drafter", "claude")
    check("S an audit nobody can be implied for asks for the auditor",
          rc == 9 and rep["provider_choice_role"] == "auditor" and not s.calls(), f"{rc} {rep}")

    s = Scene(tmp, "s-none", ("claude",))
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("S nobody else hooked up: no-provider, with the reasons",
          rc == 2 and rep["outcome"] == "no-provider"
          and "codex login" not in rep["error"] and "Codex CLI is not installed" in rep["error"],
          f"{rc} {rep}")
    s = Scene(tmp, "s-signedout", ("claude", "codex", "gemini"), CS_CODEX_MODE="signedout")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("S an installed but signed-out provider is not hooked up",
          rc == 7 and rep["reviewer"] == "gemini", f"{rc} {rep}")
    s = Scene(tmp, "s-billing", ("claude", "codex"), OPENAI_API_KEY="k", CODEX_API_KEY="k")
    rc, rep, err = s.run("--step", "--drafter", "claude")
    check("S API keys in the environment never reach codex, sign-in check included",
          rc == 7 and rep["reviewer"] == "codex", f"{rc} {rep} {err}")

    s = Scene(tmp, "s-set")
    rc, rep, _ = s.run("--set-reviewer-priority", "google,codex", plan=False)
    saved = json.loads((s.home / ".countersign" / "config.json").read_text())["countersign"]
    check("S --set-reviewer-priority needs no plan and saves backend names",
          rc == 0 and saved["reviewer_priority"] == ["gemini", "codex"], f"{rc} {rep} {saved}")
    rc, rep, _ = s.run("--set-reviewer", "codex", plan=False)
    check("S --set-reviewer warns that it shadows the order",
          rc == 0 and rep["warnings"], f"{rc} {rep}")
    for bad in ("gemini,gemini", "mistral", ""):
        rc, rep, _ = s.run("--set-reviewer-priority", bad, plan=False)
        check(f"S priority {bad!r} is refused", rc == 2, rep)
    proc = subprocess.run([sys.executable, str(ENGINE)], capture_output=True, text=True, env=s.env)
    check("S a review without a plan fails as before",
          proc.returncode == 2 and "plan_file" in proc.stderr, proc.stderr)


def priority(tmp: Path) -> None:
    print("scenario P: the priority order")
    order = {"reviewer_priority": ["claude", "codex", "gemini"]}
    s = Scene(tmp, "p-move", config=order, CS_CODEX_LIMIT_AT="2")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("P the first entry outside the host's family reviews",
          rc == 7 and rep["reviewer"] == "codex", f"{rc} {rep}")
    rc, rep, err = s.run("--step", "--continue-review", "--drafter", "claude")
    state = s.state()
    check("P a usage limit hands the round to the next one",
          rc == 0 and rep["reviewer"] == "gemini" and state["reviewer"] == "gemini"
          and state["reviewer_history"][0]["reason"] == "usage limit"
          and state["exhausted_reviewers"][0]["name"] == "codex"
          and state["exhausted_reviewers"][0]["reset_at"], f"{rc} {rep} {state} {err}")
    check("P the switch is reported", any("took over" in w for w in rep["warnings"]),
          rep["warnings"])
    took = s.calls("gemini")[0]
    check("P the replacement starts fresh and hears the earlier objections",
          "--conversation" not in took["args"] and "Prior objections" in took["prompt"]
          and "codex objection" in took["prompt"], took)
    check("P a limited round is not counted", rep["iterations_used"] == 2, rep)
    check("P both workspaces are gone", s.workspaces() == [], s.workspaces())

    for name, env in (("an error", {"CS_CODEX_MODE": "badmodel"}),
                      ("a bad reply", {"CS_CODEX_MODE": "noreply"})):
        s = Scene(tmp, f"p-{name.split()[1]}", config=order, **env)
        rc, rep, _ = s.run("--step", "--drafter", "claude")
        check(f"P {name} does not move on", rc == 2 and rep["reviewer"] == "codex"
              and not s.calls("gemini"), f"{rc} {rep}")
    s = Scene(tmp, "p-brief", config=order, CS_CODEX_LIMIT_AT="1",
              CS_CODEX_LIMIT_TEXT="Rate limit reached. Please try again in 1s.")
    rc, rep, err = s.run("--step", "--drafter", "claude", "--max-retries", "1")
    check("P a brief limit that clears does not move on",
          rc == 7 and rep["reviewer"] == "codex" and len(s.calls("codex")) == 2
          and not s.calls("gemini"), f"{rc} {rep} {err}")
    s = Scene(tmp, "p-explicit", config=order, CS_CODEX_MODE="limit")
    rc, rep, _ = s.run("--step", "--drafter", "claude", "--reviewer", "codex")
    check("P a named reviewer is never replaced",
          rc == 2 and rep["outcome"] == "rate-limited" and not s.calls("gemini"), f"{rc} {rep}")
    s = Scene(tmp, "p-config", config={**order, "reviewer": "codex"}, CS_CODEX_MODE="limit")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("P nor is countersign.reviewer, and the double setting is pointed out",
          rep["outcome"] == "rate-limited" and not s.calls("gemini")
          and any("takes precedence" in w for w in rep["warnings"]), f"{rc} {rep}")
    s = Scene(tmp, "p-implied", ("claude", "codex"), CS_CODEX_MODE="limit")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("P an implied reviewer has nobody to hand over to", rep["outcome"] == "rate-limited", rep)
    s = Scene(tmp, "p-missing", ("claude", "gemini"), config=order)
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("P an entry that is not hooked up is skipped with a warning",
          rep["reviewer"] == "gemini" and any("codex is skipped" in w for w in rep["warnings"]), rep)

    s = Scene(tmp, "p-all", config=order, CS_CODEX_MODE="limit", CS_AGY_MODE="quota")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("P all at their limit: rate-limited, with what is known of the resets",
          rc == 2 and rep["outcome"] == "rate-limited" and "every reviewer" in rep["error"]
          and "codex (resets" in rep["error"], f"{rc} {rep}")
    state = s.state()
    for e in state["exhausted_reviewers"]:
        e["reset_at"] = "2020-01-01T00:00:00+00:00" if e["name"] == "gemini" else (
            "2099-01-01T00:00:00+00:00")
    (s.history / "review-state.json").write_text(json.dumps(state))
    rc, rep, err = s.run("--step", "--drafter", "claude", CS_AGY_MODE="revise")
    check("P after a reset the re-run continues with that entry",
          rc == 7 and rep["reviewer"] == "gemini", f"{rc} {rep} {err}")
    check("P a revision already written is not written twice",
          s.plan.read_text().count("## Stub revision") == 0)

    # limited right after the revision, nobody to take over; then a re-run
    s = Scene(tmp, "p-revised", ("claude", "codex"), CS_CODEX_LIMIT_AT="2")
    s.run("--step", "--drafter", "claude")
    rc, rep, _ = s.run("--step", "--continue-review", "--drafter", "claude")
    check("P a limit after the revision stops the round", rep["outcome"] == "rate-limited", rep)
    rc, rep, err = s.run("--step", "--continue-review", "--drafter", "claude")
    check("P the re-run reviews without revising again",
          rc == 0 and s.plan.read_text().count("## Stub revision") == 1
          and rep["iterations_used"] == 2, f"{rc} {rep} {err}")
    resumed = s.calls("codex")[-1]["args"]
    check("P and resumes the reviewer's session",
          resumed[-3:] == ["resume", "stub-codex-1", "-"], resumed)

    # non---step run_loop() stopping on all-exhausted rate limits after round 1
    # revision, then resuming after gemini's reset_at both without --step and
    # with --step --continue-review
    for mode, resume_args in (("loop", ()), ("step", ("--step", "--continue-review"))):
        s = Scene(tmp, f"p-loop-all-{mode}", config=order,
                  CS_CODEX_LIMIT_AT="2", CS_AGY_MODE="quota")
        rc, rep, err = s.run("--drafter", "claude")
        state = s.state()
        check(f"P looping run all-exhausted after round 1 revision persists state ({mode})",
              rc == 2 and rep["outcome"] == "rate-limited"
              and state.get("status") == "revised" and state.get("round") == 1
              and any("codex objection" in ob.get("point", "")
                      for ob in state.get("pending_objections") or []),
              f"{rc} {rep} {state} {err}")
        for e in state["exhausted_reviewers"]:
            e["reset_at"] = "2020-01-01T00:00:00+00:00" if e["name"] == "gemini" else (
                "2099-01-01T00:00:00+00:00")
        (s.history / "review-state.json").write_text(json.dumps(state))
        rc, rep, err = s.run(*resume_args, "--drafter", "claude", CS_AGY_MODE="revise")
        gemini_calls = s.calls("gemini")
        post = gemini_calls[-1] if gemini_calls else {}
        check(f"P looping resume ({mode}) passes prior codex objection, reaches consensus, "
              "and does not revise twice",
              rc == 0 and rep["outcome"] == "consensus" and rep["reviewer"] == "gemini"
              and len(gemini_calls) == 2
              and "Prior objections" in post.get("prompt", "")
              and "codex objection" in post.get("prompt", "")
              and s.plan.read_text().count("## Stub revision") == 1,
              f"{rc} {rep} {post} {err}")

    # priority failover on a JSON parse-retry rebuilds the prompt fresh
    s = Scene(tmp, "p-parse-retry-failover", config=order,
              CS_CODEX_MODE="badjson", CS_CODEX_LIMIT_AT="2")
    rc, rep, err = s.run("--step", "--drafter", "claude")
    codex_calls = s.calls("codex")
    gemini_calls = s.calls("gemini")
    check("P parse-retry failover: second codex prompt asks for JSON, replacement gemini "
          "prompt omits it and starts fresh",
          rc == 7 and rep["reviewer"] == "gemini"
          and len(codex_calls) == 2
          and "your PREVIOUS reply was not valid JSON" in codex_calls[1]["prompt"]
          and len(gemini_calls) == 1
          and "your PREVIOUS reply was not valid JSON" not in gemini_calls[0]["prompt"]
          and "--conversation" not in gemini_calls[0]["args"],
          f"{rc} {rep} {codex_calls} {gemini_calls} {err}")


def audits(tmp: Path) -> None:
    print("scenario A: the auditor and usage limits")
    order = {"reviewer_priority": ["codex", "gemini"]}

    def implemented(name, config=order, **env):
        s = Scene(tmp, name, config=config, **env)
        (s.repo / "impl.txt").write_text("by the host\n")
        s.run("--stage", "implement", "--record-implement", "--implementer", "claude",
              "--drafter", "claude")
        return s

    s = implemented("a-move", CS_CODEX_MODE="limit")
    rc, rep, err = s.run("--stage", "audit", "--drafter", "claude", "--audit-phase", "report")
    state = s.state("audit-state")
    check("A an unpinned auditor at its limit is replaced before it has findings",
          rc == 7 and rep["auditor"] == "gemini" and state.get("auditor") == "gemini"
          and state.get("auditor_pinned") is False and state["auditor_source"] == "priority"
          and state["exhausted_auditors"][0]["name"] == "codex", f"{rc} {rep} {state} {err}")
    rc, rep, err = s.run("--stage", "audit", "--drafter", "claude", CS_CODEX_MODE="")
    check("A the resumed audit keeps the new auditor", rc == 0 and rep["auditor"] == "gemini",
          f"{rc} {rep} {err}")

    s = implemented("a-findings")
    s.run("--stage", "audit", "--drafter", "claude", "--audit-phase", "report")
    rc, rep, _ = s.run("--stage", "audit", "--drafter", "claude", CS_CODEX_MODE="limit")
    check("A after findings the auditor is not replaced",
          rep["auditor"] == "codex" and rep["outcome"] == "rate-limited"
          and not s.calls("gemini"), f"{rc} {rep}")

    s = implemented("a-pinned", CS_CODEX_MODE="limit")
    rc, rep, _ = s.run("--stage", "audit", "--drafter", "claude", "--auditor", "codex")
    check("A a named auditor is not replaced",
          rep["outcome"] == "rate-limited" and not s.calls("gemini"), f"{rc} {rep}")

    s = Scene(tmp, "a-inherited", config=order, CS_CODEX_LIMIT_AT="3")
    s.run("--step", "--drafter", "claude")
    s.run("--step", "--continue-review", "--drafter", "claude")
    (s.repo / "impl.txt").write_text("by the host\n")
    s.run("--stage", "implement", "--record-implement", "--implementer", "claude",
          "--drafter", "claude")
    rc, rep, err = s.run("--stage", "audit", "--drafter", "claude", "--audit-phase", "report")
    check("A one inherited from a reviewer the order picked can be",
          rc == 7 and rep["auditor"] == "gemini", f"{rc} {rep} {err}")

    s = implemented("a-committed", config={"reviewer": "codex"})
    git(s.repo, "add", "impl.txt")
    git(s.repo, "commit", "-qm", "by the host")
    head = git(s.repo, "rev-parse", "HEAD")
    rc, rep, err = s.run("--stage", "audit", "--drafter", "claude", CS_STUB_MATRIX="")
    check("A a clean audit of work already committed ends clean, with no commit",
          rc == 0 and rep["outcome"] == "audit-clean" and rep["commits"] == []
          and git(s.repo, "rev-parse", "HEAD") == head, f"{rc} {rep} {err}")

    # The implementer disputes a fix that was made in a second set of checkouts
    # (codex) or in its own (claude): neither may stay in its worktree.
    for auditor in ("codex", "claude"):
        s = Scene(tmp, f"a-dispute-{auditor}")
        s.run("--stage", "implement", "--implementer", "gemini", "--drafter", "claude")
        wt = Path(s.state("impl-state")["repos"][0]["worktree"])

        def content():
            return {p.name: p.read_text() for p in wt.iterdir() if p.is_file() and p.name != ".git"}
        before = content()
        rc, rep, err = s.run("--stage", "audit", "--drafter", "claude", "--auditor", auditor,
                             CS_AGY_FIX_CHECK="disagree")
        fix = Path(rep.get("audit_fix_patch") or "/nonexistent")
        check(f"A a disputed fix by {auditor} is not left in the implementer's worktree",
              rc == 8 and rep["outcome"] == "audit-fix-disputed" and "diff --git" in fix.read_text()
              and content() == before, f"{rc} {rep} {content()} {before} {err}")

    s = implemented("a-self", config={"reviewer": "codex"})
    rc, rep, _ = s.run("--stage", "audit", "--drafter", "claude", "--audit-phase", "report")
    check("A countersign.reviewer audits when no review is recorded", rep["auditor"] == "codex", rep)
    rc, rep, _ = s.run("--stage", "audit", "--drafter", "claude", "--implementer", "codex",
                       "--auditor", "openai")
    check("A Codex cannot audit its own work",
          rc == 2 and rep["outcome"] == "invalid-role-pairing", f"{rc} {rep}")


def preflights(tmp: Path) -> None:
    print("scenario F: preflight")
    s = Scene(tmp, "f")
    rc, rep, err = s.run("--preflight", "--drafter", "codex", "--dry-run", plan=False)
    check("F a dry run spends nothing and lists who still needs it",
          rc == 0 and sorted(rep["preflight_needed"]) == ["claude", "codex", "gemini"]
          and not s.calls(), f"{rc} {rep}")
    rc, rep, err = s.run("--preflight", "--drafter", "codex", plan=False)
    check("F a bare preflight never asks and probes the host",
          rc == 0 and {c["provider"] for c in s.calls()} == {"codex"}, f"{rc} {rep} {err}")
    check("F the codex report has version, sandbox and session",
          rep["codex"]["version"] == "0.180.0" and rep["codex"]["sandbox"] == ["read-only"]
          and rep["codex"]["session"], rep["codex"])
    rc, rep, _ = s.run("--preflight", "--drafter", "codex", "--dry-run", plan=False)
    check("F only the others are still needed",
          sorted(rep["preflight_needed"]) == ["claude", "gemini"], rep)
    rc, rep, _ = s.run("--preflight", "--drafter", "codex", "--dry-run", plan=False,
                       CS_CODEX_VERSION="0.181.0")
    check("F a new version needs it again", "codex" in rep["preflight_needed"], rep)
    rc, rep, _ = s.run("--preflight", "--drafter", "claude", "--dry-run", plan=False)
    check("F so does another host", "codex" in rep["preflight_needed"], rep)
    rc, rep, err = s.run("--preflight", "--providers", "gemini,claude", "--drafter", "codex",
                         plan=False)
    check("F --providers probes exactly those", rc == 0 and rep["preflight_needed"] == []
          and len(s.calls("codex")) == 1, f"{rc} {rep} {err}")
    rc, rep, err = s.run("--preflight", "--providers", "codex", plan=False,
                         CS_CODEX_VERSION="0.181.0")
    check("F an unmeasured version warns and still runs",
          rc == 0 and any("differs from the measured" in w for w in rep["warnings"]), rep)
    rc, rep, _ = s.run("--providers", "codex", plan=False)
    check("F --providers without --preflight is refused", rc == 2)
    rc, rep, _ = s.run("--preflight", "--providers", "codex", plan=False,
                       CODEX_SANDBOX_NETWORK_DISABLED="1")
    check("F inside a sandbox without network: host-sandbox-blocked, with the way out",
          rc == 2 and rep["outcome"] == "host-sandbox-blocked" and "OUTSIDE" in rep["error"], rep)
    rc, rep, _ = s.run("--preflight", "--providers", "codex", plan=False, CS_CODEX_MODE="bwrap")
    check("F a sandbox that cannot start is named as such",
          rc == 2 and rep["outcome"] == "host-sandbox-blocked"
          and rep["error"].count("OUTSIDE") == 1, rep)
    rc, rep, _ = s.run("--set-reviewer", "codex", "--set-reviewer-priority", "codex,gemini",
                       plan=False)
    check("F the two reviewer settings cannot be combined", rc == 2 and not rep, rep)
    rc, rep, _ = s.run("--preflight", "--providers", "codex", plan=False, CS_CODEX_MODE="badmodel")
    check("F any other failure stays the provider's own",
          rc == 2 and rep["outcome"] == "preflight-failed", rep)
    if os.geteuid() != 0:
        d = s.home / ".countersign"
        d.chmod(0o500)
        rc, rep, _ = s.run("--preflight", plan=False)
        d.chmod(0o700)
        check("F ~/.countersign not writable: host-sandbox-blocked",
              rc == 2 and rep["outcome"] == "host-sandbox-blocked", rep)


def regressions(tmp: Path) -> None:
    print("scenario R: regressions and Codex failures")
    for who in ("codex", "gemini"):
        s = Scene(tmp, f"r-name-{who}", ("claude", who), repo_name="countersign")
        rc, rep, err = s.run("--step", "--drafter", "claude")
        cwd = s.calls(who)[0]["cwd"] if s.calls(who) else ""
        check(f"R {who} reviews a repository called countersign",
              rc == 7 and (Path(cwd) / "countersign-repo" / "README.md").is_file(),
              f"{rc} {rep} {err}")
        rc, rep, err = s.run("--end-review", "--conductor-reason", "enough", "--drafter", "claude")
        check("R --end-review removes its workspace and worktrees",
              rc == 0 and s.workspaces() == []
              and len(git(s.repo, "worktree", "list").splitlines()) == 1,
              f"{rc} {s.workspaces()} {git(s.repo, 'worktree', 'list')}")

    for host in ("codex", "gemini"):
        s = Scene(tmp, f"r-verify-{host}", (host, "claude"), CS_STUB_MATRIX="",
                  CS_CLAUDE_MODE="verifyonce", CS_AGY_MODE="approve")
        sid = f"seeded-claude-verify-{host}"
        s.seed_claude_transcript(sid)
        (s.repo / "work.txt").write_text("done by hand\n")
        rc, rep, err = s.run("--verify", "--drafter", host, "--implementer", host,
                             "--auditor", "claude", no_fork=False)
        fix = {"codex": "codex-verify-fix.txt", "gemini": "gemini-implemented.txt"}[host]
        files = git(s.repo, "show", "--name-only", "--format=", "HEAD").split()
        check(f"R --verify: {host} as host fixes in a copy, and the result is committed",
              rc == 0 and rep["outcome"] == "verify-clean" and {fix, "work.txt"} <= set(files)
              and {k for k, v in rep["usage"].items() if v} == {host, "claude"},
              f"{rc} {rep} {files} {err}")
        body = git(s.repo, "log", "-1", "--format=%B")
        check(f"R --verify ({host} host): the commit message has no local path",
              "countersign: verified" in body and str(tmp) not in body, body)
        check(f"R --verify ({host} host): ignores Claude transcript",
              rep["forked_from_session"] is None
              and all(sid not in c["args"] for c in s.calls()),
              f"{rep} {s.calls()}")
        check("R nothing is left of the copy", s.workspaces() == [], s.workspaces())

    for host in ("codex", "gemini"):
        s = Scene(tmp, f"r-loop-{host}", (host, "claude"))
        sid = f"seeded-claude-loop-{host}"
        s.seed_claude_transcript(sid)
        rc, rep, err = s.run("--drafter", host, no_fork=False)
        check(f"R looping review ({host} host): revises plan, reaches consensus, "
              "counts usage under host and claude",
              rc == 0 and rep["outcome"] == "consensus" and rep["reviewer"] == "claude"
              and "## Stub revision" in s.plan.read_text()
              and {k for k, v in rep["usage"].items() if v} == {host, "claude"},
              f"{rc} {rep} {err}")
        check(f"R looping review ({host} host): ignores Claude transcript",
              rep["forked_from_session"] is None
              and all(sid not in c["args"] for c in s.calls()),
              f"{rep} {s.calls()}")
        rc, rep, err = s.run("--stage", "implement", "--record-implement",
                             "--implementer", host, "--drafter", host, no_fork=False)
        impl_state = s.state("impl-state")
        check(f"R --record-implement ({host} host): impl-state session_id is None",
              rc == 0 and "session_id" in impl_state and impl_state["session_id"] is None,
              f"{rc} {rep} {impl_state} {err}")

    s = Scene(tmp, "r-transcript-control", ("claude", "codex"))
    sid = "seeded-claude-control-sid"
    s.seed_claude_transcript(sid)
    rc, rep, err = s.run("--stage", "implement", "--record-implement",
                         "--implementer", "claude", "--drafter", "claude", no_fork=False)
    check("R positive control: claude host discovers seeded Claude transcript",
          rc == 0 and s.state("impl-state").get("session_id") == sid,
          f"{rc} {rep} {s.state('impl-state')} {err}")

    s = Scene(tmp, "r-write", ("claude", "codex"), CS_CODEX_MODE="write")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("R a Codex review that changed its checkout is void",
          rc == 2 and "void" in rep["error"], f"{rc} {rep}")
    s = Scene(tmp, "r-badjson", ("claude", "codex"), CS_CODEX_MODE="badjson")
    rc, rep, _ = s.run("--step", "--drafter", "claude")
    check("R an unparseable reply is asked for again", rc == 7 and len(s.calls("codex")) == 2, rep)
    s = Scene(tmp, "r-lost", ("claude", "codex"))
    s.run("--step", "--drafter", "claude")
    rc, rep, err = s.run("--step", "--continue-review", "--drafter", "claude", CS_CODEX_MODE="lost")
    check("R a lost session starts fresh, with a note",
          rc == 0 and any("no longer has the session" in w for w in rep["warnings"]),
          f"{rc} {rep} {err}")
    for mode, words in (("gitfile", ".git file"), ("owner", "owner's checkout directly")):
        s = Scene(tmp, f"r-{mode}", ("claude", "codex"), CS_CODEX_MODE=mode)
        rc, rep, _ = s.run("--stage", "implement", "--implementer", "codex", "--drafter", "claude",
                           CS_OWNER_FILE=str(s.repo / "README.md"))
        check(f"R an edit pass that touches the {mode} counts for nothing",
              rc == 2 and words in rep["error"], f"{rc} {rep}")
        rc, rep, _ = s.run("--stage", "implement", "--apply-impl", "--drafter", "claude")
        check("R and cannot be applied", rc != 0, f"{rc} {rep}")
    s = Scene(tmp, "r-settings", ("claude", "codex"),
              config={"codex_model": "m-x", "codex_effort": "high"})
    s.run("--step", "--drafter", "claude")
    args = s.calls("codex")[0]["args"]
    check("R codex_model and codex_effort reach the call",
          args[args.index("--model") + 1] == "m-x" and args[args.index("--effort") + 1] == "high",
          args)


def main() -> None:
    only = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="cs-providers-e2e-") as td:
        for key, part in (("S", selection), ("P", priority), ("A", audits), ("F", preflights),
                          ("R", regressions), ("M", matrix)):
            if not only or key in only:
                part(Path(td))
        subprocess.run(["chmod", "-R", "u+w", td], check=False)
    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL PROVIDER SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
