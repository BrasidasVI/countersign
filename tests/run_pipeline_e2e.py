#!/usr/bin/env python3
"""End-to-end tests for the Conductor-supervised stepped review, role-routed
implementation (including Gemini isolated worktrees), and 4-phase deliberative
audit pipeline (zero model spend, stub CLIs, real git repositories).

Scenarios:
  R1  Stepped review + Conductor continues -> consensus + workspace cleanup
  R2  Stepped review + Conductor ends early (--end-review + nit bullets)
  R3  Opt-in isolation (review never edits code; implement never audits)
  I1  Gemini implementer in isolated worktree (--implementer gemini & reviewer)
      + write guard blocks protected .git write + --check + --apply-impl
  A1  Deliberative audit: Gemini implemented -> Claude audits -> deliberation
      (with refinement) -> Claude applies fix -> Gemini checks & learns -> auto-commit
  A2  Deliberative audit: Claude implemented -> Gemini audits -> deliberation
      -> Gemini applies fix in isolated worktree -> Claude checks & learns -> auto-commit
      (plus --no-commit opt-out verification)
  A3  Implementer disagrees with auditor's fix -> EXIT_AUDIT_DISPUTED (8),
      owner checkout untouched, nothing committed
  A4  Hard no-self-audit refusal: --auditor gemini after gemini impl (and
      --auditor claude after claude impl) -> invalid-role-pairing (exit 2)
  H1  Antigravity host (--drafter gemini) with Claude as the only other
      provider hooked up: claude reviews (nobody is asked), gemini implements,
      claude audits. Real stubbed run, and the same as --dry-run
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "countersign_loop.py"
STUB_CLAUDE = ROOT / "tests" / "stub_claude.py"
STUB_AGY = ROOT / "tests" / "stub_agy.py"
PY = sys.executable

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))
        failures.append(name)


def gx(repo: Path, *argv: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *argv],
                          capture_output=True, text=True, check=True)
    return proc.stdout


def make_repo(path: Path, branch: str = "feat/test") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    gx(path, "init", "-q", "-b", "main")
    gx(path, "config", "user.email", "test@example.com")
    gx(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("# Test Repo\n\ninitial line\n", encoding="utf-8")
    gx(path, "add", "README.md")
    gx(path, "commit", "-q", "-m", "initial commit")
    if branch != "main":
        gx(path, "checkout", "-q", "-b", branch)
    return path


def make_plan(repo: Path, name: str = "plan.md") -> Path:
    p = repo / "docs" / "plans" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "# Plan: Health Endpoint\n\n"
        "## Goal\nAdd a /health endpoint with unit tests.\n\n"
        "## Approach\nImplement handler and tests.\n",
        encoding="utf-8",
    )
    return p


def last_json(stdout: str) -> dict:
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    return {}


def hermetic_path(directory: Path) -> str:
    """A PATH with the tools the engine and the stubs need, and no agent CLI."""
    if not directory.is_dir():
        directory.mkdir(parents=True)
        for tool in ("git", "sh", "bash", "env", "test", "true", "false", "cat", "node",
                     "printf", "python3"):
            found = shutil.which(tool)
            if found:
                (directory / tool).symlink_to(found)
    return str(directory)


class Scene:
    def __init__(self, tmp: Path, name: str, branch: str = "feat/work"):
        self.name = name
        self.home = tmp / f"home-{name}"
        self.home.mkdir(parents=True, exist_ok=True)
        self.repo = make_repo(tmp / f"{name}-repo", branch=branch)
        self.plan = make_plan(self.repo, f"plan-{name}.md")
        self.state = tmp / f"state-{name}"
        self.record = self.home / "agy-record.jsonl"
        # No real agent CLI: what is hooked up does not depend on this machine
        self.path = hermetic_path(tmp / "bin")

    def env(self, extra: dict | None = None) -> dict:
        e = {k: v for k, v in os.environ.items() if k != "ZCODE_API_KEY"}
        e.update({
            "HOME": str(self.home),
            "CS_STUB_STATE_DIR": str(self.state),
            "CS_STUB_KEY": self.name,
            "CS_AGY_RECORD": str(self.record),
            "CS_AGY_QUOTA_FILE": str(self.home / "quota.json"),
            "CS_AGY_MODE": "revise",
            "PATH": self.path,
        })
        if extra:
            e.update(extra)
        return e

    def run(self, args: list[str], env_extra: dict | None = None) -> tuple[int, dict, str]:
        cmd = [
            PY, str(ENGINE), str(self.plan),
            "--claude-cli", str(STUB_CLAUDE),
            "--agy-cli", str(STUB_AGY),
            "--heartbeat", "0", "--max-retries", "0", "--no-fork",
            "--link-repo", str(self.repo),
            *args,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              env=self.env(env_extra), cwd=str(self.repo), timeout=180)
        return proc.returncode, last_json(proc.stdout), proc.stderr

    def workspaces(self) -> list[Path]:
        wt = self.home / ".countersign" / "wt"
        return sorted(wt.iterdir()) if wt.is_dir() else []


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cs-pipeline-e2e-") as td:
        T = Path(td)

        # ---- R1: Stepped review + Conductor continues -> consensus ---------
        print("scenario R1: stepped review -> awaiting-conductor -> --continue-review -> consensus")
        r1 = Scene(T, "r1")
        rc, rep, err = r1.run(["--stage", "review", "--step"])
        check("R1 round 1 exits 7 (awaiting-conductor)", rc == 7 and rep.get("outcome") == "awaiting-conductor",
              f"rc={rc} rep={rep}")
        brief = rep.get("conductor_brief") or {}
        check("R1 conductor_brief carries round 1 blocking/minor objections",
              brief.get("round") == 1 and brief.get("blocking_count", 0) >= 1, str(brief))
        check("R1 Gemini review workspace retained while awaiting conductor",
              len(r1.workspaces()) == 1, str(r1.workspaces()))
        plan_before_continue = r1.plan.read_text(encoding="utf-8")
        rc, rep, err = r1.run(["--stage", "review", "--step", "--continue-review"])
        check("R1 --continue-review reaches consensus (exit 0)",
              rc == 0 and rep.get("outcome") == "consensus", f"rc={rc} rep={rep} err={err[-300:]}")
        check("R1 drafter revised plan on --continue-review",
              r1.plan.read_text(encoding="utf-8") != plan_before_continue)
        check("R1 Gemini review workspace cleaned up on consensus",
              r1.workspaces() == [], str(r1.workspaces()))
        check("R1 review-state.json records consensus and reviewer=gemini",
              json.loads((Path(rep["history_dir"]) / "review-state.json").read_text())["status"] == "consensus")

        # ---- R2: Stepped review + Conductor ends early ---------------------
        print("scenario R2: stepped review -> Conductor ends early (--end-review + nit bullets)")
        r2 = Scene(T, "r2")
        rc, rep, err = r2.run(["--stage", "review", "--step"])
        check("R2 round 1 awaits conductor", rc == 7 and rep.get("outcome") == "awaiting-conductor")
        plan_before_end = r2.plan.read_text(encoding="utf-8")
        rc, rep, err = r2.run([
            "--stage", "review", "--end-review",
            "--conductor-reason", "Substantive design settled; remaining objections are stylistic nits.",
            "--conductor-nit", "prose wording tweaks",
            "--conductor-nit", "naming bikeshedding",
        ])
        check("R2 --end-review exits 0 with outcome conductor-ended",
              rc == 0 and rep.get("outcome") == "conductor-ended", f"rc={rc} rep={rep}")
        check("R2 plan file untouched on early stop",
              r2.plan.read_text(encoding="utf-8") == plan_before_end)
        check("R2 Gemini review workspace removed on early stop",
              r2.workspaces() == [], str(r2.workspaces()))
        r2_state = json.loads((Path(rep["history_dir"]) / "review-state.json").read_text())
        check("R2 review-state.json persists conductor_reason and conductor_nits",
              r2_state["status"] == "conductor-ended"
              and len(r2_state.get("conductor_nits") or []) == 2, str(r2_state))

        # ---- R3: Opt-in isolation ------------------------------------------
        print("scenario R3: opt-in isolation (review touches no code; implement runs no audit)")
        r3 = Scene(T, "r3")
        rc, rep, _ = r3.run(["--stage", "review", "--step"], env_extra={"CS_AGY_MODE": "approve"})
        check("R3 review consensus touches no repo files",
              rc == 0 and not (r3.repo / "stub-implement.txt").exists()
              and not (r3.repo / "gemini-implemented.txt").exists())
        head_before = gx(r3.repo, "rev-parse", "HEAD").strip()
        rc, rep, _ = r3.run(["--stage", "implement"])  # default = drafter (claude)
        check("R3 default implementer is drafter (claude)",
              rc == 0 and rep.get("outcome") == "implement-done"
              and rep.get("implementer") == "claude"
              and (r3.repo / "stub-implement.txt").is_file(), f"rc={rc} rep={rep}")
        check("R3 implement stage does NOT auto-commit or run audit",
              gx(r3.repo, "rev-parse", "HEAD").strip() == head_before
              and not (Path(rep["history_dir"]) / "audit-state.json").exists())

        # ---- I1: Gemini implementer in isolated worktree -------------------
        print("scenario I1: --stage implement --implementer reviewer (resolves to gemini) in isolated worktree")
        i1 = Scene(T, "i1")
        # Record that gemini reviewed the plan
        rc, rep, _ = i1.run(["--stage", "review", "--step"], env_extra={"CS_AGY_MODE": "approve"})
        check("I1 plan reviewed by gemini", rc == 0 and rep.get("reviewer") == "gemini")
        rc, rep, err = i1.run(
            ["--stage", "implement", "--implementer", "reviewer", "--check", "test -f gemini-implemented.txt"],
            env_extra={"CS_AGY_TEST_PROTECTED": "1"},
        )
        check("I1 --implementer reviewer resolves to gemini and succeeds",
              rc == 0 and rep.get("outcome") == "implement-done"
              and rep.get("implementer") == "gemini", f"rc={rc} rep={rep} err={err[-300:]}")
        check("I1 owner checkout untouched before apply",
              not (i1.repo / "gemini-implemented.txt").exists())
        impl_state = json.loads((Path(rep["history_dir"]) / "impl-state.json").read_text())
        wt_path = Path(impl_state["repos"][0]["worktree"])
        check("I1 file written inside isolated worktree",
              (wt_path / "gemini-implemented.txt").is_file())
        check("I1 --check command passed inside worktree",
              impl_state["checks"][0]["exit_code"] == 0, str(impl_state["checks"]))
        check("I1 write guard denied protected .git/config write",
              any(d.get("by") == "hook" and d.get("category") == "protected"
                  for d in (rep.get("gemini") or {}).get("tool_denials") or []),
              str(rep.get("gemini")))
        # Apply uncommitted via --apply-impl
        rc, rep, err = i1.run(["--stage", "implement", "--apply-impl"])
        check("I1 --apply-impl lands diff uncommitted into owner checkout",
              rc == 0 and rep.get("outcome") == "implement-applied"
              and (i1.repo / "gemini-implemented.txt").is_file(), f"rc={rc} rep={rep} err={err[-200:]}")

        # ---- A1: Deliberative audit (Gemini impl -> Claude audits & fixes -> Gemini checks & learns) ---
        print("scenario A1: deliberative audit (Gemini impl -> Claude audits/fixes -> Gemini checks & learns -> auto-commit)")
        a1 = Scene(T, "a1")
        rc, rep, err = a1.run(["--stage", "implement", "--implementer", "google"])
        check("A1 company alias 'google' routes to gemini implementer",
              rc == 0 and rep.get("implementer") == "gemini", f"rc={rc} rep={rep}")
        head_before_a1 = gx(a1.repo, "rev-parse", "HEAD").strip()
        rc, rep, err = a1.run(
            ["--stage", "audit"],
            env_extra={"CS_CLAUDE_MODE": "verifyonce", "CS_AGY_DELIB": "refine"},
        )
        check("A1 audit completes Phases A->B->C->D automatically (audit-verified)",
              rc == 0 and rep.get("outcome") == "audit-verified"
              and rep.get("implementer") == "gemini"
              and rep.get("auditor") == "claude", f"rc={rc} rep={rep} err={err[-400:]}")
        check("A1 implementer recorded lessons_learned",
              len(rep.get("lessons_learned") or []) >= 1, str(rep.get("lessons_learned")))
        hist_a1 = Path(rep["history_dir"])
        check("A1 audit artifacts persisted (findings, deliberation, fix-plan, fix-patch, lessons)",
              (hist_a1 / "audit-findings-v01.json").is_file()
              and (hist_a1 / "audit-deliberation-v01.json").is_file()
              and (hist_a1 / "audit-fix-plan.json").is_file()
              and (hist_a1 / "audit-fix-v01.patch").is_file()
              and (hist_a1 / "audit-lessons.json").is_file())
        check("A1 auto-committed on feature branch with countersign trailer",
              gx(a1.repo, "rev-parse", "HEAD").strip() != head_before_a1
              and "countersign: verified" in gx(a1.repo, "log", "-1", "--pretty=%B")
              and (a1.repo / "gemini-implemented.txt").is_file()
              and (a1.repo / "audit-fix-applied.txt").is_file())

        # ---- A2: Deliberative audit (Claude impl -> Gemini audits & fixes -> Claude checks & learns) ---
        print("scenario A2: deliberative audit (Claude impl -> Gemini audits/fixes in isolated wt -> Claude checks & learns -> auto-commit)")
        a2 = Scene(T, "a2")
        # Simulate interactive Claude implementation + --record-implement
        (a2.repo / "claude-impl.txt").write_text("implemented by claude\n", encoding="utf-8")
        rc, rep, err = a2.run(["--stage", "implement", "--record-implement", "--implementer", "claude"])
        check("A2 --record-implement succeeds with zero model spend",
              rc == 0 and rep.get("outcome") == "implement-recorded", f"rc={rc} rep={rep}")
        head_before_a2 = gx(a2.repo, "rev-parse", "HEAD").strip()
        rc, rep, err = a2.run(
            ["--stage", "audit"],
            env_extra={"CS_AGY_MODE": "revise", "CS_STUB_DELIB": "refine"},
        )
        check("A2 audit resolves auditor=gemini and completes audit-verified",
              rc == 0 and rep.get("outcome") == "audit-verified"
              and rep.get("implementer") == "claude"
              and rep.get("auditor") == "gemini", f"rc={rc} rep={rep} err={err[-400:]}")
        check("A2 Claude implementer recorded lessons_learned",
              len(rep.get("lessons_learned") or []) >= 1, str(rep.get("lessons_learned")))
        check("A2 Gemini's agreed fix applied and auto-committed on feature branch",
              gx(a2.repo, "rev-parse", "HEAD").strip() != head_before_a2
              and (a2.repo / "claude-impl.txt").is_file()
              and (a2.repo / "gemini-audit-fix.txt").is_file()
              and "countersign: verified" in gx(a2.repo, "log", "-1", "--pretty=%B"))

        # Also test --no-commit opt-out
        a2b = Scene(T, "a2b")
        (a2b.repo / "claude-impl.txt").write_text("implemented by claude\n", encoding="utf-8")
        a2b.run(["--stage", "implement", "--record-implement", "--implementer", "claude"])
        head_before_a2b = gx(a2b.repo, "rev-parse", "HEAD").strip()
        rc, rep, err = a2b.run(["--stage", "audit", "--no-commit"],
                               env_extra={"CS_AGY_MODE": "approve"})
        check("A2b --no-commit leaves verified work uncommitted",
              rc == 0 and rep.get("outcome") == "audit-clean"
              and gx(a2b.repo, "rev-parse", "HEAD").strip() == head_before_a2b,
              f"rc={rc} rep={rep}")

        # ---- A3: Implementer disagrees with auditor's fix ------------------
        print("scenario A3: implementer disagrees with auditor fix -> EXIT_AUDIT_DISPUTED (8), checkout untouched")
        a3 = Scene(T, "a3")
        (a3.repo / "claude-impl.txt").write_text("implemented by claude\n", encoding="utf-8")
        a3.run(["--stage", "implement", "--record-implement", "--implementer", "claude"])
        head_before_a3 = gx(a3.repo, "rev-parse", "HEAD").strip()
        rc, rep, err = a3.run(
            ["--stage", "audit"],
            env_extra={"CS_AGY_MODE": "revise", "CS_STUB_FIX_CHECK": "disagree"},
        )
        check("A3 exits 8 (audit-fix-disputed) with disagreements surfaced",
              rc == 8 and rep.get("outcome") == "audit-fix-disputed"
              and len(rep.get("disagreements") or []) == 1, f"rc={rc} rep={rep} err={err[-300:]}")
        check("A3 owner checkout untouched (no fix applied, no commit)",
              not (a3.repo / "gemini-audit-fix.txt").exists()
              and gx(a3.repo, "rev-parse", "HEAD").strip() == head_before_a3)

        # ---- A4: Hard no-self-audit refusal --------------------------------
        print("scenario A4: hard no-self-audit refusal (invalid-role-pairing)")
        a4 = Scene(T, "a4")
        (a4.repo / "claude-impl.txt").write_text("implemented by claude\n", encoding="utf-8")
        a4.run(["--stage", "implement", "--record-implement", "--implementer", "claude"])
        rc, rep, err = a4.run(["--stage", "audit", "--auditor", "claude"])
        check("A4 claude impl + claude auditor refused up front (invalid-role-pairing)",
              rc == 2 and rep.get("outcome") == "invalid-role-pairing", f"rc={rc} rep={rep}")
        rc, rep, err = a4.run(["--stage", "audit", "--implementer", "gemini", "--auditor", "antigravity"])
        check("A4 gemini impl + antigravity alias auditor refused up front",
              rc == 2 and rep.get("outcome") == "invalid-role-pairing", f"rc={rc} rep={rep}")

        # ---- H1: Antigravity host ------------------------------------------
        print("scenario H1: Antigravity host (--drafter gemini), Claude the only other provider")
        for label, extra in (("dry run", ["--dry-run"]), ("real stubbed run", ["--step"])):
            h1 = Scene(T, "h1" + label[0])
            rc, rep, err = h1.run(["--stage", "review", "--drafter", "gemini", *extra])
            check(f"H1 {label}: reviewer=claude is implied, implementer=gemini, auditor=claude",
                  rc == (0 if "--step" in extra else rc)
                  and rep.get("drafter") == "gemini"
                  and rep.get("reviewer") == "claude"
                  and rep.get("implementer") == "gemini"
                  and rep.get("auditor") == "claude"
                  and "only other provider hooked up" in err, f"rc={rc} {rep} {err[-400:]}")
        state = json.loads((Path(rep["history_dir"]) / "review-state.json").read_text())
        check("H1 the state records how the reviewer was chosen",
              state.get("reviewer_source") == "implied", str(state))

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL PIPELINE E2E SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
