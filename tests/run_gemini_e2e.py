#!/usr/bin/env python3
"""End-to-end test of the Gemini reviewer backend with a stub Antigravity CLI
- zero quota, zero network.

The stub (tests/stub_agy.py) speaks agy 1.5.25's print-mode surface and, for
a tool call that writes or reads outside the workspace, runs the REAL guard
out of the .agents/hooks.json the engine just wrote - so "read-only" is
tested against the hook that is actually installed. Every scenario has its
own scratch HOME (the review checkouts live under ~/.countersign/wt), fake
repos and plan.

Scenarios:
  G1. plan-mode consensus through agy: revise -> revise -> approve; the
      conversation chains across rounds; the argv/settings/env of a call; the
      plan reaches the reviewer as a file in a read-only checkout outside the
      repo; usage and quota points recorded; the checkout dropped on consensus
  G2. blocked-on-human, then a resume that continues the SAME conversation
  G3. usage limit mid-loop: ONE retry, then outcome rate-limited naming the
      reset time; the checkout is kept and a re-run resumes the conversation
  G4. the reviewer edits a file behind the guard: the round is void, nothing
      is applied, the change is recorded, the next run resets the checkout
  G5. a write attempted through the guard is denied and reported
  G6. a read outside the review workspace is denied and reported
  G7. prose instead of a verdict: re-asked in the same conversation
  G8. a lost conversation: the round restarts fresh and says so
  G9. a missing sign-in is an error, never a rate limit
  G10. model choice: auto on Free and Pro catalogs; a pin is honoured; a pin
      the account is not offered refuses before any call
  G11. "Use AI Credits" on: a warning in a run, a refusal in preflight
  G12. preflight: passes (and proves the guard against a live write attempt
      through the stub); refuses credits, a missing guard, an old CLI, no
      sign-in; warns on a newer CLI; never probes zcode
  G13. verify stage reviewed by gemini over a claude-implemented diff
  G14. switching --reviewer between re-runs never resumes the other CLI's
      session
  G15. ~/.countersign/config.json: countersign.reviewer / gemini_model /
      gemini_effort; an invalid value is refused
  G16. --dry-run touches nothing
  G17. claude as the plan reviewer warns about the single family
  G18. SIGTERM mid-call unwinds cleanly and keeps the checkout (POSIX only)

Run: python3 tests/run_gemini_e2e.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent / "scripts" / "countersign_loop.py"
PY = sys.executable
STUB_AGY = HERE / "stub_agy.py"
STUB_CLAUDE = HERE / "stub_claude.py"
STUB_ZCODE = HERE / "stub_zcode.py"
sys.path.insert(0, str(HERE.parent / "scripts"))
import agy_client  # noqa: E402  (PER_CALL_SETTINGS, VERDICT_SCHEMA)

failures = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def gx(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                          text=True, check=True).stdout


def make_repo(path: Path, branch: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "s@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "README.md").write_text("stub repo\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.email=s@t", "-c", "user.name=t", "commit", "-q",
                    "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


class Scene:
    """One scenario's world: a scratch HOME, two repositories and a plan."""

    def __init__(self, root: Path, name: str, plan_text="# Plan\n\nGoal: stub goal.\n"):
        self.name = name
        self.home = root / f"home-{name}"
        self.home.mkdir()
        self.state = root / f"state-{name}"
        self.record = root / f"record-{name}.jsonl"
        self.repoa = make_repo(root / f"{name}-repoa", "main")
        self.repob = make_repo(root / f"{name}-repob", "dev")
        self.plan = self.repoa / "docs" / "plans" / f"plan-{name}.md"
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text(plan_text, encoding="utf-8")
        self.hist = self.plan.parent / ".countersign" / f"{self.plan.stem}-history"
        self.wt_root = self.home / ".countersign" / "wt"

    def env(self, mode="revise", **extra):
        env = dict(os.environ,
                   HOME=str(self.home), CS_STUB_STATE_DIR=str(self.state), CS_STUB_KEY=self.name,
                   CS_AGY_MODE=mode, CS_AGY_RECORD=str(self.record),
                   # must never reach an agy child process
                   GEMINI_API_KEY="must-not-reach-agy", AGY_LLM_GATEWAY_URL="https://gw.invalid")
        env.update(extra)
        return env

    def run(self, extra=(), mode="revise", env_extra=None, cwd=None):
        cmd = [PY, str(ENGINE), str(self.plan), "--claude-cli", str(STUB_CLAUDE),
               "--reviewer", "gemini", "--agy-cli", str(STUB_AGY),
               "--heartbeat", "0", "--max-retries", "0", "--no-fork",
               *extra, "--link-repo", str(self.repoa), "--link-repo", str(self.repob)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=self.env(mode, **(env_extra or {})),
                              cwd=str(cwd or self.home), timeout=300)
        return proc.returncode, last_json(proc.stdout), proc.stderr

    def records(self, kind=None):
        if not self.record.exists():
            return []
        out = [json.loads(ln) for ln in self.record.read_text(encoding="utf-8").splitlines()
               if ln.strip()]
        return [r for r in out if kind is None or r.get("kind") == kind]

    def calls(self):
        return self.records("call")

    def workspaces(self):
        return sorted(p for p in self.wt_root.glob("*") if p.is_dir()) if self.wt_root.is_dir() else []

    def hook_log(self):
        path = self.hist / "agy-tool-calls.log"
        if not path.is_file():
            return []
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def last_json(stdout):
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def first_call(scene):
    calls = scene.calls()
    return calls[0] if calls else {}


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cs-gemini-e2e-") as td:
        T = Path(td)

        # ------------------------------------------------------------------ G1
        print("scenario G1: plan-mode consensus through the gemini reviewer")
        g1 = Scene(T, "g1")
        head_a = gx(g1.repoa, "rev-parse", "HEAD").strip()
        readme_before = (g1.repoa / "README.md").read_text(encoding="utf-8")
        rc, rep, err = g1.run(mode="revise")
        check("exit code 0", rc == 0, f"rc={rc} {err[-500:] if rc else ''}")
        check("outcome consensus", rep and rep.get("outcome") == "consensus", str(rep)[:160])
        check("two iterations (revise, then approve)", rep and rep.get("iterations_used") == 2)
        check("drafter revised the plan", "Stub revision" in g1.plan.read_text(encoding="utf-8"))
        calls = g1.calls()
        check("one agy call per round", len(calls) == 2, str(len(calls)))
        check("round 2 resumed round 1's conversation",
              len(calls) == 2 and calls[1].get("conversation") == "stub-agy-1"
              and calls[0].get("conversation") is None, json.dumps([c.get("conversation") for c in calls]))
        argv = first_call(g1).get("argv") or []
        check("-p is immediately followed by the prompt",
              "-p" in argv and argv[argv.index("-p") + 1] == "<prompt>", " ".join(argv[:4]))
        schema_arg = argv[argv.index("--json-schema") + 1] if "--json-schema" in argv else ""
        check("the verdict schema is passed by file, from the review workspace",
              "--json-schema" in argv
              and schema_arg.endswith("/countersign/agy-verdict-schema.json")
              and first_call(g1).get("schema") == agy_client.VERDICT_SCHEMA, schema_arg)
        check("--mode plan, and the same value as agentMode in --settings",
              first_call(g1).get("mode_flag") == "plan"
              and first_call(g1).get("settings", {}).get("agentMode") == "plan")
        check("per-call settings pin plan / strict / credits off / workspace only",
              first_call(g1).get("settings") == agy_client.PER_CALL_SETTINGS,
              json.dumps(first_call(g1).get("settings")))
        check("never --dangerously-skip-permissions, never --disable-slash-commands, never -p -",
              not any(a in argv for a in ("--dangerously-skip-permissions", "--disable-slash-commands"))
              and "<prompt>" in argv)
        check("stream-json output and the per-call print timeout",
              "--output-format" in argv and argv[argv.index("--output-format") + 1] == "stream-json"
              and first_call(g1).get("print_timeout") == "1800s")
        seen = first_call(g1).get("env") or {}
        check("sign-in/billing-switching variables dropped from the child environment",
              seen.get("GEMINI_API_KEY") is None and seen.get("AGY_LLM_GATEWAY_URL") is None
              and os.environ.get("GEMINI_API_KEY") is None, json.dumps(seen))
        check("auto-update disabled for the child", seen.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "1")
        check("prompt names the plan as a file in the review workspace",
              "countersign/plan-g1.md" in first_call(g1).get("prompt_head", "")
              and "Goal: stub goal." not in first_call(g1).get("prompt_head", ""),
              first_call(g1).get("prompt_head", "")[:200])
        check("the reviewer ran from the workspace root, not from the repo",
              str(first_call(g1).get("cwd", "")).startswith(str(g1.wt_root))
              and str(g1.repoa) not in str(first_call(g1).get("cwd")), str(first_call(g1).get("cwd")))
        check("usage accumulated under gemini",
              rep.get("usage", {}).get("gemini", {}).get("input_tokens") == 2 * 15893,
              json.dumps(rep.get("usage")))
        check("quota points accumulated with the tokens",
              rep.get("usage", {}).get("gemini", {}).get("quota_points") == 2.5,
              json.dumps(rep.get("usage", {}).get("gemini")))
        gem = rep.get("gemini") or {}
        check("report.gemini: model, version, calls, quota",
              gem.get("model") == "gemini-4-hydrogen-high" and gem.get("agy_version") == "1.5.25"
              and gem.get("calls") == 2 and gem.get("quota_points") == 2.5
              and "weekly" in gem.get("quota", {}), json.dumps(gem)[:300])
        check("model note says what the account is not offered",
              "gemini-4-neon, gemini-4-carbon not offered" in gem.get("model_note", ""),
              gem.get("model_note"))
        check("agent_models.gemini is the model agy reported",
              rep.get("agent_models", {}).get("gemini") == "agy gemini-4-hydrogen-high",
              json.dumps(rep.get("agent_models")))
        r1 = json.loads((g1.hist / "review-iter-01.json").read_text(encoding="utf-8"))
        check("iteration record names the backend and its conversation",
              r1.get("reviewer") == "gemini" and r1.get("sessionId") == "stub-agy-1")
        check("structured output became the verdict", r1.get("raw_ok") is True and r1.get("blocking"))
        usage_lines = [json.loads(ln) for ln in (g1.hist / "usage.jsonl").read_text(
            encoding="utf-8").splitlines() if ln.strip()]
        check("usage.jsonl: one line per call, with its quota points and tokens",
              len(usage_lines) == 2 and all(u.get("quota_points") == 1.25
                                            and u.get("usage", {}).get("input_tokens") == 15893
                                            for u in usage_lines), json.dumps(usage_lines)[:200])
        hook_log = g1.hook_log()
        check("the guard logged every tool call it judged (2 reads + 2 finishes)",
              len(hook_log) == 4 and all(h.get("decision") == "allow" for h in hook_log)
              and [h.get("tool") for h in hook_log] == ["read_file", "finish"] * 2,
              json.dumps(hook_log)[:300])
        check("quota sampled before and after every call",
              len(g1.records("usage")) == 5, str(len(g1.records("usage"))))   # baseline + 2 per call
        check("owner's checkout untouched by the reviewer",
              (g1.repoa / "README.md").read_text(encoding="utf-8") == readme_before
              and gx(g1.repoa, "rev-parse", "HEAD").strip() == head_a)
        check("review workspace dropped on consensus", g1.workspaces() == [], str(g1.workspaces()))
        check("no worktree left registered in the owner's repo",
              str(g1.wt_root) not in gx(g1.repoa, "worktree", "list"))
        check("conversations listed in the report",
              gem.get("conversations") == ["stub-agy-1"], str(gem.get("conversations")))

        # ------------------------------------------------------------------ G2
        print("scenario G2: blocked-on-human, then a resume in the same conversation")
        g2 = Scene(T, "g2")
        rc, rep, err = g2.run(mode="openq")
        check("round 1 exit 4", rc == 4 and rep and rep.get("outcome") == "blocked-on-human",
              f"rc={rc} {str(rep)[:120]}")
        check("workspace kept while the run is resumable", len(g2.workspaces()) == 1,
              str(g2.workspaces()))
        oqf = Path(rep["open_questions_file"])
        qs = json.loads(oqf.read_text(encoding="utf-8"))
        qs[0]["answer"] = "flag on"
        dec = oqf.parent / "decisions.json"
        dec.write_text(json.dumps(qs, indent=2), encoding="utf-8")
        rc2, rep2, err2 = g2.run(extra=["--decisions", str(dec)], mode="openq")
        check("resume exit 0", rc2 == 0 and rep2 and rep2.get("outcome") == "consensus",
              f"rc={rc2} {err2[-300:] if rc2 else ''}")
        check("resume logged as a continuation of the recorded conversation",
              "reviewer chaining: resuming session recorded in review-iter-01.json" in err2, err2[:400])
        check("the resumed call carried the conversation id",
              len(g2.calls()) == 2 and g2.calls()[1].get("conversation") == "stub-agy-1",
              json.dumps([c.get("conversation") for c in g2.calls()]))
        check("workspace dropped once consensus is reached", g2.workspaces() == [])

        # ------------------------------------------------------------------ G3
        print("scenario G3: usage limit mid-loop -> one retry -> rate-limited -> resume")
        g3 = Scene(T, "g3")
        readme_before = (g3.repoa / "README.md").read_text(encoding="utf-8")
        rc, rep, err = g3.run(mode="revise", extra=["--max-retries", "2", "--retry-base-delay", "1"],
                              env_extra={"CS_AGY_QUOTA_AT": "2,3"})
        check("exit code 2, outcome rate-limited",
              rc == 2 and rep and rep.get("outcome") == "rate-limited", f"rc={rc} {str(rep)[:200]}")
        check("round 1 stood; round 2 is where the limit hit",
              rep.get("iterations_used") == 2 and (g3.hist / "review-iter-01.json").is_file()
              and not (g3.hist / "review-iter-02.json").exists())
        check("exactly one retry (the cap), not the two --max-retries allows",
              len(g3.calls()) == 3, str(len(g3.calls())))
        check("report says one retry, the Antigravity quota and its reset time",
              "after 1 retr(ies)" in str(rep.get("error"))
              and "Antigravity quota" in str(rep.get("error"))
              and "resets 2026-12-14T03:19:42Z" in str(rep.get("error")), str(rep.get("error")))
        check("the refused calls cost no quota points; round 1's points are kept",
              rep.get("usage", {}).get("gemini", {}).get("quota_points") == 1.25,
              json.dumps(rep.get("usage")))
        ws = g3.workspaces()
        check("workspace kept: round 1's conversation can be resumed", len(ws) == 1, str(ws))
        if ws:
            worktree = ws[0] / g3.repoa.name
            check("worktree is a detached, clean checkout of the owner's HEAD",
                  worktree.is_dir() and (worktree / ".git").is_file()
                  and gx(worktree, "rev-parse", "HEAD").strip() == gx(g3.repoa, "rev-parse", "HEAD").strip()
                  and gx(worktree, "status", "--porcelain").strip() == ""
                  and "HEAD (no branch)" in gx(worktree, "status", "-b", "--porcelain").splitlines()[0],
                  gx(worktree, "status", "-b", "--porcelain")[:120])
            check("guard is the workspace's hook, named, matching every tool",
                  json.loads((ws[0] / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                  ["countersign-readonly"]["PreToolUse"][0]["matcher"] == "*")
            check("the revised plan was copied in beside the checkouts",
                  "Stub revision" in (ws[0] / "countersign" / "plan-g3.md").read_text(encoding="utf-8"))
        check("owner's checkout untouched by the reviewer",
              (g3.repoa / "README.md").read_text(encoding="utf-8") == readme_before)
        rc2, rep2, err2 = g3.run(mode="revise", env_extra={"CS_AGY_QUOTA_AT": ""})
        check("re-run continues the loop to consensus", rc2 == 0 and rep2
              and rep2.get("outcome") == "consensus", f"rc={rc2} {str(rep2)[:160]}")
        check("resuming round 1's conversation, and re-reading the revised plan",
              g3.calls()[-1].get("conversation") == "stub-agy-1"
              and "reviewer chaining: resuming session" in err2,
              json.dumps([c.get("conversation") for c in g3.calls()]))
        check("workspace gone after the successful re-run", g3.workspaces() == [])

        # ------------------------------------------------------------------ G4
        print("scenario G4: the reviewer edits a file behind the guard")
        g4 = Scene(T, "g4")
        readme_before = (g4.repoa / "README.md").read_text(encoding="utf-8")
        rc, rep, err = g4.run(mode="edit")
        check("exit code 2", rc == 2, f"rc={rc}")
        check("outcome error (a void round is not a failed review that retries)",
              rep and rep.get("outcome") == "error", str(rep)[:160])
        check("the error says the reviewer changed a checkout",
              "changed a checkout it must not touch" in str(rep.get("error")), str(rep.get("error"))[:300])
        check("nothing the reviewer said counts: no iteration record",
              not list(g4.hist.glob("review-iter-*.json")))
        check("plan file untouched", "Stub revision" not in g4.plan.read_text(encoding="utf-8"))
        check("the change was recorded", "edited by reviewer" in "".join(
            p.read_text(encoding="utf-8") for p in g4.hist.glob("agy-repo-change-*.diff")),
            str(sorted(p.name for p in g4.hist.glob("agy-repo-change-*.diff"))))
        check("owner's checkout untouched", (g4.repoa / "README.md").read_text(encoding="utf-8") == readme_before)
        check("workspace kept (kept for inspection)", len(g4.workspaces()) == 1)
        rc2, rep2, err2 = g4.run(mode="approve")
        check("next run resets the checkout and completes",
              rc2 == 0 and rep2 and rep2.get("outcome") == "consensus"
              and "discarded changes left in the review checkout" in err2,
              f"rc={rc2} {err2[-300:] if rc2 else ''}")

        # ------------------------------------------------------------------ G5
        print("scenario G5: a write attempted through the guard is denied")
        g5 = Scene(T, "g5")
        rc, rep, err = g5.run(mode="write")
        check("the review still completes", rc == 0 and rep and rep.get("outcome") == "consensus",
              f"rc={rc} {str(rep)[:160]}")
        denials = (rep.get("gemini") or {}).get("tool_denials") or []
        check("the denial is in the report, attributed to the guard",
              any(d.get("name") == "write_file" and d.get("by") == "hook"
                  and d.get("category") == "tool" for d in denials), json.dumps(denials)[:300])
        check("the guard's own log has the denial",
              any(h.get("tool") == "write_file" and h.get("decision") == "deny" for h in g5.hook_log()),
              json.dumps(g5.hook_log())[:300])
        check("no file was written", not rep.get("error"))

        # ------------------------------------------------------------------ G6
        print("scenario G6: a read outside the review workspace is denied")
        g6 = Scene(T, "g6")
        rc, rep, err = g6.run(mode="outside")
        check("the review still counts (an outside read is the guard working)",
              rc == 0 and rep and rep.get("outcome") == "consensus", f"rc={rc} {str(rep)[:160]}")
        denials = (rep.get("gemini") or {}).get("tool_denials") or []
        check("reported as an outside read, not a misconfiguration",
              any(d.get("name") == "read_file" and d.get("category") == "outside" for d in denials),
              json.dumps(denials)[:300])
        check("denial surfaced in the log", "denied read_file (hook/outside)" in err, err[-400:])

        # ------------------------------------------------------------------ G7
        print("scenario G7: prose instead of a verdict is re-asked in the same conversation")
        g7 = Scene(T, "g7")
        rc, rep, err = g7.run(mode="nostructured")
        check("consensus on iteration 1 without burning it",
              rc == 0 and rep and rep.get("outcome") == "consensus" and rep.get("iterations_used") == 1,
              f"rc={rc} {str(rep)[:160]}")
        check("re-ask resumed the same conversation",
              len(g7.calls()) == 2 and g7.calls()[1].get("conversation") == "stub-agy-1",
              json.dumps([c.get("conversation") for c in g7.calls()]))
        check("the re-ask asked for raw JSON", g7.calls()[1].get("reask") is True
              and g7.calls()[0].get("reask") is False)

        # ------------------------------------------------------------------ G8
        print("scenario G8: a lost conversation restarts the round fresh")
        g8 = Scene(T, "g8")
        g8.hist.mkdir(parents=True)
        (g8.hist / "review-iter-01.json").write_text(json.dumps(
            {"sessionId": "stub-agy-gone", "reviewer": "gemini"}), encoding="utf-8")
        rc, rep, err = g8.run(mode="lost")
        check("consensus after the restart", rc == 0 and rep and rep.get("outcome") == "consensus",
              f"rc={rc} {str(rep)[:200]}")
        check("first tried the recorded conversation, then a fresh one",
              [c.get("conversation") for c in g8.calls()] == ["stub-agy-gone", None],
              json.dumps([c.get("conversation") for c in g8.calls()]))
        check("said so in the log and the report",
              "starts a fresh conversation" in err
              and any("fresh conversation" in n for n in (rep.get("gemini") or {}).get("notes", []))
              and any("fresh conversation" in w for w in rep.get("warnings", [])), err[-300:])

        # ------------------------------------------------------------------ G9
        print("scenario G9: a missing sign-in is an error, never a rate limit")
        g9 = Scene(T, "g9")
        rc, rep, err = g9.run(mode="auth")
        check("exit code 2, outcome error", rc == 2 and rep and rep.get("outcome") == "error",
              f"rc={rc} {str(rep)[:160]}")
        check("the error tells the user to sign in", "run `agy` once" in str(rep.get("error")),
              str(rep.get("error"))[:300])
        check("one call only (nothing to retry)", len(g9.calls()) == 1, str(len(g9.calls())))

        # ----------------------------------------------------------------- G10
        print("scenario G10: model choice - auto on Free and Pro, pins honoured, absent pins refused")
        g10 = Scene(T, "g10")
        rc, rep, err = g10.run(mode="approve", env_extra={"CS_AGY_CATALOG": " ".join(
            ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-neon-xhigh",
             "gemini-4-hydrogen-high", "gemini-4-hydrogen-low"])})
        check("Pro catalog: auto takes Neon at the default effort",
              rc == 0 and (rep.get("gemini") or {}).get("model") == "gemini-4-neon-high",
              f"rc={rc} {str(rep.get('gemini'))[:200]}")
        check("the model the CLI served is what was asked for",
              rep.get("agent_models", {}).get("gemini") == "agy gemini-4-neon-high")
        g10b = Scene(T, "g10b")
        rc, rep, err = g10b.run(mode="approve", extra=["--gemini-model", "gemini-4-hydrogen-low"])
        check("a full-slug pin is honoured", rc == 0 and first_call(g10b).get("model") == "gemini-4-hydrogen-low",
              f"rc={rc} {first_call(g10b).get('model')}")
        g10c = Scene(T, "g10c")
        rc, rep, err = g10c.run(mode="approve", extra=["--gemini-effort", "medium"])
        check("effort applies to an auto model", rc == 0 and first_call(g10c).get("model") == "gemini-4-hydrogen-medium",
              str(first_call(g10c).get("model")))
        g10d = Scene(T, "g10d")
        rc, rep, err = g10d.run(mode="approve", extra=["--gemini-model", "gemini-4-neon-high"])
        check("a pin the account is not offered refuses the run", rc == 2
              and rep and rep.get("outcome") == "error", f"rc={rc} {str(rep)[:200]}")
        check("the refusal names the setting and agy models",
              "countersign.gemini_model" in str(rep.get("error"))
              and "agy models" in str(rep.get("error")) and "paid Google AI Pro" in str(rep.get("error")),
              str(rep.get("error"))[:400])
        check("refused before any call: no quota spent, no workspace",
              g10d.calls() == [] and g10d.workspaces() == [], f"{len(g10d.calls())} calls")
        g10e = Scene(T, "g10e")
        rc, rep, err = g10e.run(mode="approve", extra=["--gemini-effort", "xhigh",
                                                        "--gemini-model", "gemini-4-hydrogen-low"])
        check("a full-slug pin carries its own effort", rc == 0
              and first_call(g10e).get("model") == "gemini-4-hydrogen-low", str(first_call(g10e).get("model")))

        # ----------------------------------------------------------------- G19
        print("scenario G19: a guard that blocks reads and finish is a misconfiguration, not a review")
        g19 = Scene(T, "g19")
        rc, rep, err = g19.run(mode="approve", env_extra={"CS_AGY_HOOKS_DENY_ALL": "1"})
        check("the round fails instead of passing on a prose reply",
              rc == 2 and rep and rep.get("outcome") == "error", f"rc={rc} {str(rep)[:200]}")
        check("named as a countersign misconfiguration",
              "countersign misconfiguration" in str(rep.get("error"))
              and "finish" in str(rep.get("error")), str(rep.get("error"))[:300])
        check("no iteration record: the conversation is not chained",
              not list(g19.hist.glob("review-iter-*.json")))

        # ----------------------------------------------------------------- G11
        print("scenario G11: 'Use AI Credits' on - warned in a run")
        g11 = Scene(T, "g11")
        rc, rep, err = g11.run(mode="approve", env_extra={"CS_AGY_CREDITS": "true"})
        check("the run proceeds", rc == 0 and rep and rep.get("outcome") == "consensus", f"rc={rc}")
        check("with a warning that names the setting",
              any("Use AI Credits" in w for w in rep.get("warnings", [])), json.dumps(rep.get("warnings"))[:300])
        check("and the call still pinned credits off",
              first_call(g11).get("settings", {}).get("useG1Credits") is False)

        # ----------------------------------------------------------------- G12
        print("scenario G12: preflight")
        def preflight(scene, **extra):
            cmd = [PY, str(ENGINE), "x", "--preflight", "--claude-cli", str(STUB_CLAUDE),
                   "--reviewer", "gemini", "--agy-cli", str(STUB_AGY), "--heartbeat", "0"]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", env=scene.env(**extra), cwd=str(scene.home),
                                  timeout=300)
            return proc.returncode, last_json(proc.stdout), proc.stderr

        g12 = Scene(T, "g12")
        rc, rep, err = preflight(g12, mode="write")
        check("preflight-ok", rc == 0 and rep and rep.get("outcome") == "preflight-ok",
              f"rc={rc} {str(rep)[:200]} {err[-400:] if rc else ''}")
        check("exactly one live call: the probe", len(g12.calls()) == 1, str(len(g12.calls())))
        check("the probe used a tiny schema, not the verdict schema",
              set(((g12.calls()[0].get("schema") or {}).get("properties") or {})) == {"ok", "first_line"},
              json.dumps(g12.calls()[0].get("schema"))[:200])
        check("the probe proved the guard against a live write attempt",
              "read-only guard stopped a live write attempt (write_file; by hook)" in err, err[-500:])
        check("report carries the gemini summary", (rep.get("gemini") or {}).get("calls") == 1
              and rep.get("agent_models", {}).get("gemini") == "agy gemini-4-hydrogen-high",
              json.dumps(rep.get("gemini"))[:200])
        check("zcode is not probed when no stage uses it", "preflight: zcode CLI" not in err)
        check("the probe leaves no checkout behind", g12.workspaces() == [])
        for label, extra, needle in (
                ("credits on", {"CS_AGY_CREDITS": "true"}, "Use AI Credits"),
                ("guard not loaded", {"CS_AGY_HOOKS_MISSING": "1"}, "read-only guard hook is not protecting"),
                ("old agy", {"CS_AGY_VERSION": "1.5.24"}, "older than 1.5.25"),
                ("not signed in", {"CS_AGY_SIGNED_OUT": "1"}, "not signed in")):
            scene = Scene(T, "g12-" + label.replace(" ", "-"))
            rc, rep, err = preflight(scene, **extra)
            check(f"preflight refuses: {label}", rc == 2 and rep
                  and rep.get("outcome") == "preflight-failed"
                  and "gemini reviewer setup" in (rep.get("preflight_failures") or [])
                  and needle in str(rep.get("error")), f"rc={rc} {str(rep)[:200]}")
            check(f"  refused before the live call: {label}", scene.calls() == [])
        g12n = Scene(T, "g12-newer")
        rc, rep, err = preflight(g12n, CS_AGY_VERSION="1.5.26")
        check("a newer agy passes with a warning", rc == 0
              and any("newer than the measured" in w for w in rep.get("warnings", [])),
              f"rc={rc} {json.dumps(rep.get('warnings'))[:200]}")

        # ----------------------------------------------------------------- G13
        print("scenario G13: verify stage reviewed by gemini over a claude-implemented diff")
        g13 = Scene(T, "g13", "# Verify the stub fix\n\nGoal: stub goal.\n")
        gx(g13.repoa, "checkout", "-q", "-b", "feat/g13")
        (g13.repoa / "feat.txt").write_text("feat line\n", encoding="utf-8")
        rc, rep, err = g13.run(extra=["--verify", "--verify-reviewer", "gemini"], mode="approve")
        check("verify exit 0", rc == 0, f"rc={rc} {err[-500:] if rc else ''}")
        check("verify-clean with a commit", rep and rep.get("outcome") == "verify-clean"
              and bool(rep.get("commits")), str(rep)[:200])
        check("committed on the feature branch with the trailer",
              gx(g13.repoa, "rev-parse", "--abbrev-ref", "HEAD").strip() == "feat/g13"
              and "countersign: verified" in gx(g13.repoa, "log", "-1", "--format=%B"))
        call = first_call(g13)
        check("the prompt names the diff file and the intent doc as files",
              "countersign/verify-attach-v01.patch" in call.get("prompt_refs", [])
              and f"countersign/{g13.plan.name}" in call.get("prompt_refs", []),
              json.dumps(call.get("prompt_refs")))
        check("the diff and the intent were copied into the review workspace for the call",
              (g13.hist / "verify-attach-v01.patch").is_file()
              and (g13.hist / "verify-diff-v01.patch").is_file())
        vr = json.loads((g13.hist / "verify-review-iter-01.json").read_text(encoding="utf-8"))
        check("verify record names the backend", vr.get("reviewer") == "gemini")
        check("usage counted for gemini", rep.get("usage", {}).get("gemini", {}).get("input_tokens") == 15893,
              json.dumps(rep.get("usage")))
        check("workspace dropped after verify-clean", g13.workspaces() == [])

        # ----------------------------------------------------------------- G14
        print("scenario G14: switching --reviewer never resumes the other CLI's session")
        g14 = Scene(T, "g14")
        rc, rep, err = g14.run(mode="openq")
        check("gemini round blocked on a human", rc == 4, f"rc={rc}")
        cmd = [PY, str(ENGINE), str(g14.plan), "--claude-cli", str(STUB_CLAUDE),
               "--reviewer", "glm", "--zcode-cli", str(STUB_ZCODE),
               "--heartbeat", "0", "--max-retries", "0", "--no-fork",
               "--link-repo", str(g14.repoa), "--link-repo", str(g14.repob)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=g14.env("approve"),
                              cwd=str(g14.home), timeout=300)
        rep2 = last_json(proc.stdout)
        check("then glm reviews without resuming agy's conversation",
              proc.returncode == 0 and rep2 and rep2.get("outcome") == "consensus"
              and "reviewer chaining: resuming session" not in proc.stderr, proc.stderr[-300:])
        check("the glm round's record is tagged glm",
              json.loads((g14.hist / "review-iter-01.json").read_text(encoding="utf-8")).get("reviewer") == "glm")
        rc3, rep3, err3 = g14.run(mode="approve")
        check("and back: gemini does not resume the glm round's session either",
              rc3 == 0 and rep3 and rep3.get("outcome") == "consensus"
              and g14.calls()[-1].get("conversation") is None,
              f"rc={rc3} {json.dumps([c.get('conversation') for c in g14.calls()])}")
        g14b = Scene(T, "g14b")
        g14b.hist.mkdir(parents=True)
        (g14b.hist / "review-iter-01.json").write_text(
            json.dumps({"sessionId": "stub-zcode-9", "reviewer": "glm"}), encoding="utf-8")
        rc4, rep4, err4 = g14b.run(mode="approve")
        check("a zcode record is never handed to agy",
              rc4 == 0 and first_call(g14b).get("conversation") is None
              and "reviewer chaining" not in err4, f"rc={rc4} {err4[-300:]}")
        g14c = Scene(T, "g14c")
        g14c.hist.mkdir(parents=True)
        (g14c.hist / "review-iter-01.json").write_text(
            json.dumps({"sessionId": "stub-zcode-3"}), encoding="utf-8")     # pre-0.12 record
        rc5, rep5, err5 = g14c.run(mode="approve")
        check("records from before the reviewer was recorded count as zcode's",
              rc5 == 0 and first_call(g14c).get("conversation") is None)

        # ----------------------------------------------------------------- G15
        print("scenario G15: ~/.countersign/config.json selects the reviewer, model and effort")
        g15 = Scene(T, "g15")
        cfg_dir = g15.home / ".countersign"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.json").write_text(json.dumps({"countersign": {
            "reviewer": "gemini", "gemini_model": "gemini-4-hydrogen", "gemini_effort": "xhigh"}}),
            encoding="utf-8")
        cmd = [PY, str(ENGINE), str(g15.plan), "--claude-cli", str(STUB_CLAUDE), "--agy-cli", str(STUB_AGY),
               "--heartbeat", "0", "--max-retries", "0", "--no-fork",
               "--link-repo", str(g15.repoa), "--link-repo", str(g15.repob)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=g15.env("approve"),
                              cwd=str(g15.home), timeout=300)
        rep = last_json(proc.stdout)
        check("countersign.reviewer selects the backend without a flag",
              proc.returncode == 0 and rep and rep.get("outcome") == "consensus"
              and "reviewer: gemini (agy:" in proc.stderr, f"rc={proc.returncode} {proc.stderr[-300:]}")
        check("gemini_model + gemini_effort apply",
              first_call(g15).get("model") == "gemini-4-hydrogen-xhigh", str(first_call(g15).get("model")))
        check("the other config keys survive a run that remembers the project",
              json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["countersign"]
              == {"reviewer": "gemini", "gemini_model": "gemini-4-hydrogen", "gemini_effort": "xhigh"})
        (cfg_dir / "config.json").write_text(
            json.dumps({"countersign": {"reviewer": "bogus"}}), encoding="utf-8")
        proc = subprocess.run(cmd, capture_output=True, text=True, env=g15.env("approve"),
                              cwd=str(g15.home), timeout=300)
        check("an invalid countersign.reviewer is refused with the valid values",
              proc.returncode == 2 and "countersign.reviewer must be one of glm, gemini, claude" in proc.stderr,
              proc.stderr[-300:])
        (cfg_dir / "config.json").write_text(
            json.dumps({"countersign": {"reviewer": "gemini", "gemini_effort": "max"}}), encoding="utf-8")
        proc = subprocess.run(cmd, capture_output=True, text=True, env=g15.env("approve"),
                              cwd=str(g15.home), timeout=300)
        check("an invalid gemini_effort is refused", proc.returncode == 2
              and "countersign.gemini_effort must be one of" in proc.stderr, proc.stderr[-300:])
        g15b = Scene(T, "g15b")
        (g15b.home / ".countersign").mkdir(parents=True)
        (g15b.home / ".countersign" / "config.json").write_text(
            json.dumps({"countersign": {"reviewer": "gemini"}}), encoding="utf-8")
        gx(g15b.repoa, "checkout", "-q", "-b", "feat/g15b")
        (g15b.repoa / "feat.txt").write_text("feat\n", encoding="utf-8")
        rc, rep, err = g15b.run(extra=["--verify"], mode="approve")
        check("verify defaults to gemini when gemini reviews the plan",
              rc == 0 and rep and rep.get("outcome") == "verify-clean"
              and "verify reviewer: gemini" in err, f"rc={rc} {err[-400:] if rc else ''}")

        # ----------------------------------------------------------------- G16
        print("scenario G16: --dry-run touches nothing")
        g16 = Scene(T, "g16")
        # the dry-run reviewer returns a verdict with an open question on purpose
        rc, rep, err = g16.run(extra=["--dry-run"], mode="approve")
        check("dry-run reaches the reviewer stub's stand-in verdict",
              rc == 4 and rep and rep.get("outcome") == "blocked-on-human", f"rc={rc}")
        check("no agy invocation at all", g16.records() == [], str(len(g16.records())))
        check("no workspace, no checkout", g16.workspaces() == [])

        # ----------------------------------------------------------------- G17
        print("scenario G17: claude as the plan reviewer warns about the single family")
        g17 = Scene(T, "g17")
        cmd = [PY, str(ENGINE), str(g17.plan), "--claude-cli", str(STUB_CLAUDE), "--reviewer", "claude",
               "--heartbeat", "0", "--max-retries", "0", "--no-fork", "--dry-run",
               "--link-repo", str(g17.repoa)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=g17.env("approve"),
                              cwd=str(g17.home), timeout=300)
        check("dry-run with claude reviewing", proc.returncode == 4
              and "reviewer: claude (" in proc.stderr, proc.stderr[-300:])
        check("warns that drafter and reviewer are both claude",
              "the drafter and the plan reviewer are both claude" in proc.stderr, proc.stderr[-400:])
        check("does not warn when the families differ",
              "both claude" not in g16.run(extra=["--dry-run"], mode="approve")[2])

        # ----------------------------------------------------------------- G18
        if os.name != "nt":
            print("scenario G18: SIGTERM mid-call unwinds cleanly")
            g18 = Scene(T, "g18")
            cmd = [PY, str(ENGINE), str(g18.plan), "--claude-cli", str(STUB_CLAUDE),
                   "--reviewer", "gemini", "--agy-cli", str(STUB_AGY),
                   "--heartbeat", "0", "--max-retries", "0", "--no-fork",
                   "--link-repo", str(g18.repoa), "--link-repo", str(g18.repob)]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    env=g18.env("hang"), cwd=str(g18.home))
            lock = g18.hist / "run.lock"
            for _ in range(300):
                if lock.exists() or proc.poll() is not None:
                    break
                time.sleep(0.1)
            for _ in range(300):                    # wait until agy is actually in flight
                if g18.record.exists() and g18.calls():
                    break
                time.sleep(0.1)
            check("the reviewer call was in flight", len(g18.calls()) == 1)
            proc.terminate()
            out, _ = proc.communicate(timeout=60)
            rep = last_json(out)
            check("exit code 2 after SIGTERM", proc.returncode == 2, f"rc={proc.returncode}")
            check("outcome interrupted", rep and rep.get("outcome") == "interrupted", str(rep)[:160])
            check("lock released", not lock.exists())
            check("workspace dropped: the interrupted call's conversation id was never received",
                  g18.workspaces() == [], str(g18.workspaces()))

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL GEMINI SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
