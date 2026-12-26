#!/usr/bin/env python3
"""End-to-end engine test with stub agents - zero model spend.

Scenarios (sequential, each with its own plan file and fake repos):
  A. happy loop        : revise -> revise -> approve => consensus, exit 0
  B. open questions    : approve+question => exit 4; --decisions rerun => consensus
  C. branch block      : approve + --implement, repo on main => exit 5, no edits
  D. implement         : same but repo on feature branch => exit 0, file lands
                         in the REAL repo through the junction workspace
  F. plan lock         : a lock whose holder PID is dead (killed run) is
                         taken over automatically; a LIVE holder still
                         refuses (exit 2, outcome locked)
  P. SIGTERM unwind    : engine signalled mid-review-call => exit 2 with
                         outcome "interrupted", lock released, one JSON
                         line still on stdout (POSIX only)
  I. approve-with-minors: approve + minor suggestion => NOT consensus yet, one
                         more revise round, then consensus; the suggestion
                         reaches the drafter and the review artifact
  J. absent plan repo   : plan's repo not among --link-repos => run continues
                         but a loud warning lands in the report (stale-config
                         guard; implement would otherwise target the wrong repos)
  K. cumulative decisions: round 1 asks Q1+Q2; round 2's decisions.json is a
                         DELTA answering only Q1; reviewer re-asks both; round
                         3 answers only Q2 => engine must still hold Q1 settled,
                         reach a revise that bakes BOTH into the plan, consensus
  L. truncation recovery : first revise reply is a tiny prefix of the plan =>
                         refused, re-asked once, full revision accepted; content
                         preserved; consensus
  M. hard truncation    : EVERY revise reply truncated => outcome
                         revise-truncated, plan file byte-identical to the
                         original, nothing snapshotted as a revision
  N. fork plumbing      : --fork-session-id (now the default mode) => first
                         revise call forks, session chains, fork recorded in
                         the report and stderr; consensus still reached
  O. nonce fork target  : --fork-invocation-nonce => the engine forks the
                         transcript CONTAINING the nonce, even when a
                         different (newer-mtime) transcript exists in the
                         same project directory
  R. stdout error JSON  : claude exits non-zero with the error as JSON on
                         stdout (spend limit; stderr empty) => the message
                         reaches the report and the outcome is rate-limited,
                         not "error"/"empty response"
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent / "scripts" / "countersign_loop.py"
PY = sys.executable

failures = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def run_engine(plan, repos, extra=(), stub_mode="revise", no_fork=True,
               env_extra=None):
    env = dict(os.environ,
               CS_STUB_MODE=stub_mode,
               CS_STUB_STATE_DIR=str(STATE_DIR),
               CS_DISABLE_POWERSHELL_JUNCTION="1")  # unused; placeholder symmetry
    env.update(env_extra or {})
    cmd = [PY, str(ENGINE), str(plan),
           "--reviewer", "glm",
           "--claude-cli", str(STUB_CLAUDE), "--zcode-cli", str(STUB_ZCODE),
           "--heartbeat", "0", "--max-retries", "0"]
    if no_fork:
        # keeps the suite hermetic: the engine's fork-by-default would
        # otherwise auto-discover REAL session transcripts on this machine
        cmd += ["--no-fork"]
    cmd += list(extra)
    for r in repos:
        cmd += ["--link-repo", str(r)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=300)
    report = None
    for line in reversed(proc.stdout.strip().splitlines()):
        try:
            report = json.loads(line)
            break
        except ValueError:
            continue
    return proc.returncode, report, proc.stderr


def make_repo(path, branch):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True,
                   capture_output=True)
    # repo-local identity: the ENGINE commits in verify mode, and a bare CI
    # environment has no global git identity for it to inherit
    subprocess.run(["git", "config", "user.email", "s@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "README.md").write_text("stub repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.email=s@t", "-c", "user.name=t",
                    "commit", "-q", "-m", "init"], cwd=path, check=True,
                   capture_output=True)


def make_plan(repo, name, text):
    p = repo / "docs" / "plans" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


with tempfile.TemporaryDirectory(prefix="cs-e2e-") as td:
    T = Path(td)
    STATE_DIR = T / "stub-state"

    # .py stubs are invoked directly via sys.executable (the engine supports
    # .py paths for both CLIs) - no cmd.exe wrapper quoting in the loop.
    STUB_CLAUDE = HERE / "stub_claude.py"
    STUB_ZCODE = HERE / "stub_zcode.py"

    repoA = T / "repoa"          # starts on main (branch-block scenario), switched later
    repoB = T / "repob"

    def stub_resumes(plan):
        """Resume sessionIds the stub zcode recorded for this plan's attach key."""
        key = hashlib.md5(str(plan).encode()).hexdigest()[:12]
        f = STATE_DIR / "cs-stub-state" / f"{key}.resumes"
        return f.read_text(encoding="utf-8").split() if f.exists() else []

    make_repo(repoA, "main")
    make_repo(repoB, "dev")

    print("scenario A: happy consensus loop")
    planA = make_plan(repoA, "plan-a.md", "# Plan A\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planA, [repoA, repoB], stub_mode="revise")
    check("exit code 0", rc == 0, f"rc={rc}")
    check("outcome consensus", rep and rep.get("outcome") == "consensus", str(rep)[:120])
    check("iterations_used == 2", rep and rep.get("iterations_used") == 2)
    check("no objections remain on consensus",
          rep.get("blocking_remaining") == [] and rep.get("minor_remaining") == [],
          str(rep)[:160])
    check("plan rewritten in place", "Stub revision" in planA.read_text(encoding="utf-8"))
    hist = Path(rep["history_dir"])
    check("snapshot plan-v01.md", (hist / "plan-v01.md").is_file())
    check("review-iter-01.json", (hist / "review-iter-01.json").is_file())
    check("fyi surfaced (cumulative)",
          rep.get("fyi_notes") == ["stub fyi note from iteration 1",
                                   "stub fyi: everything looks fine"])
    check("strengths cumulative in report",
          rep.get("strengths") == ["stub strength: test strategy covers the crash",
                                   "stub strength: rollback path is concrete"],
          str(rep.get("strengths")))
    check("strengths NOT sent to drafter (revise prompt has objections only)",
          "strength" not in planA.read_text(encoding="utf-8").lower())
    check("usage accumulated",
          rep.get("usage", {}).get("zcode", {}).get("input_tokens") == 2000,
          json.dumps(rep.get("usage", {})))
    check("reviewer chains within a run (round 2 resumed round 1's session)",
          stub_resumes(planA) == ["stub-zcode-1"], str(stub_resumes(planA)))

    print("scenario B: blocked-on-human then decisions resume")
    planB = make_plan(repoA, "plan-b.md", "# Plan B\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planB, [repoA, repoB], stub_mode="openq")
    check("exit code 4", rc == 4, f"rc={rc}")
    check("outcome blocked-on-human", rep and rep.get("outcome") == "blocked-on-human")
    oqf = Path(rep["open_questions_file"])
    check("open-questions.json written", oqf.is_file())
    qs = json.loads(oqf.read_text(encoding="utf-8"))
    qs[0]["answer"] = "flag on"
    dec = oqf.parent / "decisions.json"
    dec.write_text(json.dumps(qs, indent=2), encoding="utf-8")
    rc2, rep2, err2 = run_engine(planB, [repoA, repoB], extra=["--decisions", str(dec)],
                                 stub_mode="openq")
    check("resume exit 0", rc2 == 0, f"rc={rc2}")
    check("resume consensus", rep2 and rep2.get("outcome") == "consensus")
    check("decision recorded", rep2.get("decisions", {}).get(
        "Ship the stub feature behind a flag?") == "flag on")
    check("reviewer session resumed across invocations (seeded from review-iter)",
          "reviewer chaining: resuming session" in err2, err2[-200:])
    check("resumed call carried the recorded sessionId",
          stub_resumes(planB) == ["stub-zcode-1"], str(stub_resumes(planB)))

    print("scenario C: implement blocked on main")
    planC = make_plan(repoA, "plan-c.md", "# Plan C\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planC, [repoA, repoB], extra=["--implement"],
                              stub_mode="approve")
    check("exit code 5", rc == 5, f"rc={rc}")
    check("outcome blocked-on-branch", rep and rep.get("outcome") == "blocked-on-branch")
    check("nothing edited", not (repoA / "stub-implement.txt").exists())
    check("blocked repo named", rep and rep.get("branch_blocked_repos"), str(rep)[:120])

    print("scenario D: implement through the junction")
    subprocess.run(["git", "checkout", "-q", "-b", "feature/stub"], cwd=repoA,
                   check=True, capture_output=True)
    planD = make_plan(repoA, "plan-d.md", "# Plan D\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planD, [repoA, repoB], extra=["--implement"],
                              stub_mode="approve")
    check("exit code 0", rc == 0, f"rc={rc}")
    check("outcome consensus+implement", rep and rep.get("outcome") == "consensus"
          and rep.get("implement_attempted") is True)
    check("file landed in REAL repo", (repoA / "stub-implement.txt").is_file())
    check("agents chose repoa", "repoa" in " ".join(rep.get("repos_touched", [])))

    print("scenario E: unparseable review re-asked, not treated as plan defect")
    planE = make_plan(repoA, "plan-e.md", "# Plan E\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planE, [repoA, repoB], stub_mode="badjson")
    check("exit code 0", rc == 0, f"rc={rc}")
    check("consensus on iteration 1 (retry did not burn it)",
          rep and rep.get("outcome") == "consensus" and rep.get("iterations_used") == 1,
          str(rep)[:120])
    check("reviewer called twice (retry happened)",
          rep.get("usage", {}).get("zcode", {}).get("input_tokens") == 2000,
          json.dumps(rep.get("usage", {})))
    check("plan untouched (no nonsense objection sent to drafter)",
          "Stub revision" not in planE.read_text(encoding="utf-8"))
    rj = json.loads((Path(rep["history_dir"]) / "review-iter-01.json").read_text(encoding="utf-8"))
    check("raw verdict persisted", "raw" in rj and rj["raw"].startswith("{"))
    check("raw persisted untruncated (>4000 chars)",
          len(rj["raw"]) > 4000, str(len(rj["raw"])))

    print("scenario F: plan lock - dead holder taken over, live holder refused")
    planF = make_plan(repoA, "plan-f.md", "# Plan F\n\nGoal: stub goal.\n")
    histF = planA.parent / ".countersign" / "plan-f-history"
    histF.mkdir(parents=True, exist_ok=True)
    dead = subprocess.Popen([PY, "-c", "pass"])
    dead.wait()   # a pid guaranteed not to exist: the debris of a killed run
    (histF / "run.lock").write_text(
        f"pid={dead.pid} started=2020-01-01T00:00:00+00:00\n", encoding="utf-8")
    rc, rep, err = run_engine(planF, [repoA, repoB], stub_mode="approve")
    check("dead-PID lock taken over",
          rc == 0 and rep and rep.get("outcome") == "consensus", f"rc={rc}")
    check("takeover logged", "is dead" in err, err[-160:])
    check("lock released after run", not (histF / "run.lock").exists())
    (histF / "run.lock").write_text(          # live holder: this test process
        f"pid={os.getpid()} started=2020-01-01T00:00:00+00:00\n", encoding="utf-8")
    rc, rep, err = run_engine(planF, [repoA, repoB], stub_mode="approve")
    check("live-PID lock refused",
          rc == 2 and rep and rep.get("outcome") == "locked", f"rc={rc}")
    (histF / "run.lock").unlink()

    if os.name != "nt":
        # Windows terminate() is a hard kill (no signal delivery), so the
        # SIGTERM-unwind behavior is only provable on POSIX.
        print("scenario P: SIGTERM mid-review unwinds cleanly")
        planP = make_plan(repoA, "plan-p.md", "# Plan P\n\nGoal: stub goal.\n")
        histP = planA.parent / ".countersign" / "plan-p-history"
        envP = dict(os.environ, CS_STUB_MODE="hang",
                    CS_STUB_STATE_DIR=str(STATE_DIR))
        cmdP = [PY, str(ENGINE), str(planP),
                "--claude-cli", str(STUB_CLAUDE), "--zcode-cli", str(STUB_ZCODE),
                "--reviewer", "glm",
                "--heartbeat", "0", "--max-retries", "0", "--no-fork",
                "--link-repo", str(repoA), "--link-repo", str(repoB)]
        proc = subprocess.Popen(cmdP, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace",
                                env=envP)
        lockP = histP / "run.lock"
        for _ in range(150):                    # wait until the lock is held
            if lockP.exists() or proc.poll() is not None:
                break
            time.sleep(0.1)
        check("lock observed held mid-run", lockP.exists())
        proc.terminate()                        # SIGTERM the engine
        outP, _ = proc.communicate(timeout=30)
        check("exit code 2 after SIGTERM",
              proc.returncode == 2, f"rc={proc.returncode}")
        rep = None
        for line in reversed(outP.strip().splitlines()):
            try:
                rep = json.loads(line)
                break
            except ValueError:
                continue
        check("outcome interrupted",
              rep and rep.get("outcome") == "interrupted", str(rep)[:120])
        check("lock released by unwind", not lockP.exists())

    print("scenario G: stale/wrong-branch plan refused via --expect-sha256")
    planG = make_plan(repoA, "plan-g.md", "# Plan G\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planG, [repoA, repoB], extra=["--expect-sha256", "0" * 64],
                              stub_mode="approve")
    check("exit code 2", rc == 2, f"rc={rc}")
    check("outcome plan-mismatch", rep and rep.get("outcome") == "plan-mismatch",
          str(rep)[:120])
    check("no review performed", rep.get("iterations_used") == 0)
    import hashlib as _h
    good = _h.sha256(planG.read_bytes()).hexdigest()
    rc, rep, err = run_engine(planG, [repoA, repoB], extra=["--expect-sha256", good],
                              stub_mode="approve")
    check("correct hash runs", rc == 0 and rep.get("outcome") == "consensus")
    check("hash + git context in report",
          rep.get("plan_sha256") == good and rep.get("plan_branch") in ("main", "dev", "feature/stub"))

    print("scenario H: plan in a stale worktree of a linked repo warns")
    import subprocess as _sp
    wh = T / "wh-main"
    wh.mkdir()
    _sp.run(["git", "init", "-q", "-b", "dev"], cwd=wh, check=True, capture_output=True)
    (wh / "p.md").write_text("# v1\n", encoding="utf-8")
    (wh / "README.md").write_text("x\n", encoding="utf-8")
    _sp.run(["git", "add", "-A"], cwd=wh, check=True, capture_output=True)
    _sp.run(["git", "-c", "user.email=s@t", "-c", "user.name=t", "commit", "-q", "-m", "v1"],
            cwd=wh, check=True, capture_output=True)
    (wh / "p.md").write_text("# v2 with more content\n", encoding="utf-8")
    _sp.run(["git", "-c", "user.email=s@t", "-c", "user.name=t", "commit", "-q", "-am", "v2"],
            cwd=wh, check=True, capture_output=True)
    wt = T / "wh-old"
    _sp.run(["git", "-C", str(wh), "worktree", "add", "-q", "--detach", str(wt), "HEAD~1"],
            check=True, capture_output=True)
    stale_plan = wt / "p.md"                       # v1, content INTENTIONALLY matches the hash guard
    import hashlib as _h2
    good = _h2.sha256(stale_plan.read_bytes()).hexdigest()
    rc, rep, err = run_engine(stale_plan, [wh, repoB],
                              extra=["--expect-sha256", good], stub_mode="approve")
    check("runs (warning, not block)", rc == 0 and rep.get("outcome") == "consensus",
          f"rc={rc}")
    check("worktree mismatch warned",
          any("different checkouts" in w for w in rep.get("warnings", [])),
          str(rep.get("warnings"))[:160])

    print("scenario I: approve-with-minors gets one more revise round")
    planI = make_plan(repoA, "plan-i.md", "# Plan I\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planI, [repoA, repoB], stub_mode="approveminors")
    check("exit code 0", rc == 0, f"rc={rc}")
    check("approve-with-minors did not end the loop (consensus on iteration 2)",
          rep and rep.get("outcome") == "consensus" and rep.get("iterations_used") == 2,
          str(rep)[:160])
    check("no minors remain on consensus", rep.get("minor_remaining") == [])
    check("reviewer suggestion reached the drafter",
          "spell out the retry policy" in planI.read_text(encoding="utf-8"))
    rj1 = json.loads((Path(rep["history_dir"]) / "review-iter-01.json").read_text(encoding="utf-8"))
    check("suggestion persisted in review artifact",
          rj1["minor"][0].get("suggestion") == "stub suggestion: spell out the retry policy",
          json.dumps(rj1["minor"]))

    print("scenario J: plan repo absent from the workspace warns (stale config guard)")
    repoC = T / "repoc"
    make_repo(repoC, "dev")
    planJ = make_plan(repoC, "plan-j.md", "# Plan J\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planJ, [repoA, repoB], stub_mode="approve")
    check("still runs (warning, not block)",
          rc == 0 and rep.get("outcome") == "consensus", f"rc={rc}")
    check("absence warned",
          any("plan repo not in workspace" in w for w in rep.get("warnings", [])),
          str(rep.get("warnings"))[:160])

    print("scenario K: decisions accumulate across blocked-on-human rounds")
    planK = make_plan(repoA, "plan-k.md", "# Plan K\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planK, [repoA, repoB], stub_mode="openq2")
    check("round 1 blocked", rc == 4 and rep.get("outcome") == "blocked-on-human",
          f"rc={rc}")
    qs = json.loads(Path(rep["open_questions_file"]).read_text(encoding="utf-8"))
    check("round 1 asked both questions", len(qs) == 2, str(len(qs)))
    # Round 2: the session answers ONLY Q1 (decisions.json as a delta); the
    # reviewer returns BOTH questions again - the engine must filter Q1 as
    # settled and block with just Q2, without forgetting Q1.
    qs[0]["answer"] = "free tier"
    dec1 = Path(rep["history_dir"]) / "decisions.json"
    dec1.write_text(json.dumps(qs[:1], indent=2), encoding="utf-8")
    rc, rep, err = run_engine(planK, [repoA, repoB],
                              extra=["--decisions", str(dec1)], stub_mode="openq2")
    check("round 2 blocked", rc == 4 and rep.get("outcome") == "blocked-on-human",
          f"rc={rc}")
    qs2 = json.loads(Path(rep["open_questions_file"]).read_text(encoding="utf-8"))
    check("settled question NOT re-asked",
          len(qs2) == 1 and "Q2" in qs2[0]["question"], json.dumps(qs2)[:120])
    check("round 1 answer still settled",
          rep.get("decisions", {}).get("Q1: ship the stub feature free or Pro-only?")
          == "free tier",
          json.dumps(rep.get("decisions"))[:160])
    # Round 3: the session answers ONLY Q2 as a fresh delta file - the exact
    # spot where the old engine lost Q1. Merge must hold BOTH; the revise pass
    # then bakes them into the plan before consensus.
    qs2[0]["answer"] = "dark mode ships"
    dec2 = Path(rep["history_dir"]) / "decisions-2.json"
    dec2.write_text(json.dumps(qs2, indent=2), encoding="utf-8")
    rc, rep, err = run_engine(planK, [repoA, repoB],
                              extra=["--decisions", str(dec2)], stub_mode="openq2")
    check("round 3 consensus after revise", rc == 0
          and rep.get("outcome") == "consensus" and rep.get("iterations_used") == 2,
          f"rc={rc}")
    check("decisions cumulative in report", len(rep.get("decisions", {})) == 2,
          json.dumps(rep.get("decisions"))[:200])
    check("plan revised with BOTH decisions",
          "free tier" in planK.read_text(encoding="utf-8")
          and "dark mode ships" in planK.read_text(encoding="utf-8"))
    settled_file = json.loads((Path(rep["history_dir"]) / "settled-decisions.json")
                              .read_text(encoding="utf-8"))
    check("settled-decisions.json persisted with both answers",
          len(settled_file) == 2, json.dumps(settled_file)[:160])

    print("scenario L: truncated revise reply refused, re-ask recovers")
    planL = make_plan(repoA, "plan-l.md", "# Plan L\n\nGoal: stub goal.\n")
    planL_text = planL.read_text(encoding="utf-8")
    rc, rep, err = run_engine(planL, [repoA, repoB], stub_mode="truncate")
    check("consensus after truncation recovery", rc == 0
          and rep.get("outcome") == "consensus" and rep.get("iterations_used") == 2,
          f"rc={rc}")
    finalL = planL.read_text(encoding="utf-8")
    check("full revision accepted on re-ask", "Stub revision" in finalL)
    check("original content preserved (no silent shrink)",
          all(ln in finalL for ln in planL_text.strip().splitlines()))
    check("drafter called twice (refused reply + re-ask)",
          rep.get("usage", {}).get("claude", {}).get("input_tokens") == 1000,
          json.dumps(rep.get("usage", {})))

    print("scenario M: persistent truncation refuses without corrupting")
    planM = make_plan(repoA, "plan-m.md", "# Plan M\n\nGoal: stub goal.\n")
    planM_text = planM.read_text(encoding="utf-8")
    rc, rep, err = run_engine(planM, [repoA, repoB], stub_mode="truncate2")
    check("exit code 2", rc == 2, f"rc={rc}")
    check("outcome revise-truncated", rep and rep.get("outcome") == "revise-truncated",
          str(rep)[:120])
    check("error names the truncation", "truncat" in str(rep.get("error", "")).lower())
    check("plan file byte-identical (not corrupted)",
          planM.read_text(encoding="utf-8") == planM_text)
    check("no revision snapshot written",
          not list(Path(rep["history_dir"]).glob("plan-v*.md")))

    print("scenario N: forked-conversation revise calls (default mode plumbing)")
    planN = make_plan(repoA, "plan-n.md", "# Plan N\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planN, [repoA, repoB],
                              extra=["--fork-session-id", "sess-fork-abc123"],
                              stub_mode="revise", no_fork=False)
    check("fork run reaches consensus", rc == 0 and rep.get("outcome") == "consensus",
          f"rc={rc}")
    check("fork recorded in report", rep.get("forked_from_session") == "sess-fork-abc123",
          str(rep.get("forked_from_session")))
    check("fork logged on stderr", "forked from" in err)
    check("plan revised through the fork",
          "Stub revision" in planN.read_text(encoding="utf-8"))

    print("scenario O: fork target derived from invocation nonce, not mtime")
    fake_home = T / "fakehome"
    proj = (fake_home / ".claude" / "projects"
            / re.sub(r"[^A-Za-z0-9-]", "-", str(Path.cwd())))
    proj.mkdir(parents=True, exist_ok=True)
    current = proj / "bbbb-current.jsonl"     # the chat that invoked the run
    current.write_text(
        json.dumps({"sessionId": "sess-NONCE-0002"}) + "\n"
        + json.dumps({"tool_use": "countersign --fork-invocation-nonce cs-nonce-42"}) + "\n",
        encoding="utf-8")
    import time as _time
    old = _time.time() - 3600
    os.utime(current, (old, old))            # older: mtime alone would NOT pick it
    stale = proj / "aaaa-stale.jsonl"        # newest by mtime, but NOT the invoker
    stale.write_text(json.dumps({"sessionId": "sess-STALE-0001"}) + "\n",
                     encoding="utf-8")
    planO = make_plan(repoA, "plan-o.md", "# Plan O\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planO, [repoA, repoB],
                              extra=["--fork-invocation-nonce", "cs-nonce-42"],
                              stub_mode="revise", no_fork=False,
                              env_extra={"HOME": str(fake_home)})
    check("nonce run reaches consensus", rc == 0
          and rep.get("outcome") == "consensus", f"rc={rc}")
    check("forked the NONCE session (not the newest transcript)",
          rep.get("forked_from_session") == "sess-NONCE-0002",
          str(rep.get("forked_from_session")))
    check("nonce match logged", "nonce" in err.lower())

    # ---------------- verify mode: diff review + commit gate ----------------

    def gx(repo, *argv, check=True):
        return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                              text=True, check=check)

    def stub_key_state(key, suffix):
        h = hashlib.md5(key.encode()).hexdigest()[:12]
        return STATE_DIR / "cs-stub-state" / f"{h}.{suffix}"

    def feature_work(repo, branch, name, content):
        gx(repo, "checkout", "-q", "-b", branch)
        (repo / name).write_text(content, encoding="utf-8")

    print("scenario V1: verify-clean reviews the working tree and commits")
    planV1 = make_plan(repoA, "plan-v1.md",
                       "# Verify the stub fix\n\nGoal: stub goal.\n")
    feature_work(repoA, "feat/v1", "feat.txt", "feat line 1\n")
    gx(repoA, "add", "feat.txt")
    gx(repoA, "commit", "-m", "committed work")
    (repoA / "feat.txt").write_text("feat line 1\nfeat line 2\n",
                                    encoding="utf-8")            # uncommitted
    (repoA / "untracked.txt").write_text("brand new\n", encoding="utf-8")
    rc, rep, err = run_engine(planV1, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyclean",
                              env_extra={"CS_STUB_KEY": "v1"})
    check("verify exit 0", rc == 0, f"rc={rc} {err[-300:] if rc else ''}")
    check("outcome verify-clean", rep and rep.get("outcome") == "verify-clean",
          str(rep)[:200])
    check("still on the feature branch",
          gx(repoA, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feat/v1")
    head_msg = gx(repoA, "log", "-1", "--format=%B").stdout
    check("commit message carries intent title",
          "Verify the stub fix" in head_msg, head_msg)
    check("commit message carries trailer", "countersign: verified" in head_msg)
    committed = gx(repoA, "show", "--name-only", "--format=").stdout.split()
    check("committed change in the commit", "feat.txt" in committed, str(committed))
    check("untracked file in the commit", "untracked.txt" in committed,
          str(committed))
    check("countersign artifacts NOT committed",
          not any(".countersign" in f for f in committed), str(committed))
    check("report carries commit sha",
          bool(rep.get("commits")) and bool(rep["commits"][0].get("sha")),
          json.dumps(rep.get("commits")))
    v1hist = Path(rep["history_dir"])
    v1diff = (v1hist / "verify-diff-v01.patch").read_text(encoding="utf-8")
    check("diff snapshot written", (v1hist / "verify-diff-v01.patch").is_file())
    check("diff covers committed + uncommitted + untracked",
          "feat.txt" in v1diff and "untracked.txt" in v1diff)
    check("diff excludes countersign artifacts", ".countersign" not in v1diff)
    check("run summary persisted",
          json.loads((v1hist / "run-summary.json").read_text(encoding="utf-8")
                     )["outcome"] == "verify-clean")

    print("scenario V2: blocking objection -> fixer -> clean -> commit")
    planV2 = make_plan(repoA, "plan-v2.md", "# Plan V2\n\nGoal: stub goal.\n")
    feature_work(repoA, "feat/v2", "v2.txt", "v2\n")
    rc, rep, err = run_engine(planV2, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyonce",
                              env_extra={"CS_STUB_KEY": "v2",
                                         "CS_STUB_RECORD_PROMPT": "1"})
    check("fix-loop exit 0", rc == 0, f"rc={rc}")
    check("fix-loop verify-clean", rep and rep.get("outcome") == "verify-clean")
    v2hist = Path(rep["history_dir"])
    check("two diff snapshots (pre- and post-fix)",
          (v2hist / "verify-diff-v01.patch").is_file()
          and (v2hist / "verify-diff-v02.patch").is_file())
    check("fixer ran against the workspace",
          any((p / "verify-fix-applied.txt").is_file()
              for p in Path.home().joinpath(".countersign", "ws").glob("*")
              if p.is_dir()))
    lastprompt = stub_key_state("v2", "lastprompt")
    check("round-2 review saw the fixer's summary",
          lastprompt.is_file() and "stub fix round 1" in lastprompt.read_text(
              encoding="utf-8"))
    check("round-2 review saw the round-1 blocking objection",
          "empty input crashes" in lastprompt.read_text(encoding="utf-8"))
    check("verify reviewer chained within the stage",
          stub_key_state("v2", "resumes").read_text().split() == ["stub-zcode-1"],
          stub_key_state("v2", "resumes").read_text() if
          stub_key_state("v2", "resumes").exists() else "(none)")
    check("fix-loop commit landed on the feature branch",
          gx(repoA, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feat/v2"
          and "countersign: verified" in gx(repoA, "log", "-1", "--format=%B").stdout)

    print("scenario V3: minors approve without another round, ride the message")
    planV3 = make_plan(repoA, "plan-v3.md", "# Plan V3\n\nGoal: stub goal.\n")
    feature_work(repoA, "feat/v3", "v3.txt", "v3\n")
    rc, rep, err = run_engine(planV3, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyminors",
                              env_extra={"CS_STUB_KEY": "v3"})
    check("minors exit 0", rc == 0, f"rc={rc}")
    check("minors outcome verify-clean",
          rep and rep.get("outcome") == "verify-clean")
    check("minors did NOT keep the loop alive (one reviewer call)",
          stub_key_state("v3", "count").read_text().strip() == "1",
          stub_key_state("v3", "count").read_text().strip())
    check("minor note carried into the commit message",
          "extract the retry" in gx(repoA, "log", "-1", "--format=%B").stdout)

    print("scenario V4: persistent blockers -> verify-no-consensus, no commit")
    planV4 = make_plan(repoA, "plan-v4.md", "# Plan V4\n\nGoal: stub goal.\n")
    feature_work(repoA, "feat/v4", "v4.txt", "v4\n")
    commits_before = gx(repoA, "rev-list", "--count", "HEAD").stdout.strip()
    rc, rep, err = run_engine(planV4, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyblock",
                              env_extra={"CS_STUB_KEY": "v4"})
    check("cap exit 6", rc == 6, f"rc={rc}")
    check("outcome verify-no-consensus",
          rep and rep.get("outcome") == "verify-no-consensus", str(rep)[:160])
    check("blocking objections remain in the report",
          bool(rep.get("blocking_remaining")), str(rep.get("blocking_remaining"))[:120])
    check("no commit made",
          gx(repoA, "rev-list", "--count", "HEAD").stdout.strip() == commits_before)
    check("working tree left with the last fix round",
          "v4.txt" in gx(repoA, "status", "--porcelain").stdout)

    print("scenario V5: commit gate refuses main/master before staging")
    planV5 = make_plan(repoA, "plan-v5.md", "# Plan V5\n\nGoal: stub goal.\n")
    gx(repoA, "checkout", "-q", "main")
    (repoA / "README.md").write_text("dirty on main\n", encoding="utf-8")
    commits_before = gx(repoA, "rev-list", "--count", "HEAD").stdout.strip()
    rc, rep, err = run_engine(planV5, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyclean",
                              env_extra={"CS_STUB_KEY": "v5"})
    check("guard exit 5", rc == 5, f"rc={rc}")
    check("outcome blocked-on-branch",
          rep and rep.get("outcome") == "blocked-on-branch", str(rep)[:160])
    check("branch-blocked repo named",
          bool(rep.get("branch_blocked_repos")), str(rep.get("branch_blocked_repos")))
    check("no commit on main",
          gx(repoA, "rev-list", "--count", "HEAD").stdout.strip() == commits_before)
    check("nothing staged (change still unstaged)",
          " M README.md" in gx(repoA, "status", "--porcelain").stdout)

    print("scenario V7: open question mid-verify stops, decisions resume")
    planV7 = make_plan(repoA, "plan-v7.md", "# Plan V7\n\nGoal: stub goal.\n")
    feature_work(repoA, "feat/v7", "v7.txt", "v7\n")
    rc, rep, err = run_engine(planV7, [repoA, repoB], extra=["--verify"],
                              stub_mode="verifyopenq",
                              env_extra={"CS_STUB_KEY": "v7"})
    check("verify openq exit 4", rc == 4, f"rc={rc}")
    check("verify openq blocked-on-human",
          rep and rep.get("outcome") == "blocked-on-human")
    oqf = Path(rep["open_questions_file"])
    qs = json.loads(oqf.read_text(encoding="utf-8"))
    qs[0]["answer"] = "flag on"
    dec = oqf.parent / "decisions.json"
    dec.write_text(json.dumps(qs, indent=2), encoding="utf-8")
    rc2, rep2, err2 = run_engine(planV7, [repoA, repoB],
                                 extra=["--verify", "--decisions", str(dec)],
                                 stub_mode="verifyopenq",
                                 env_extra={"CS_STUB_KEY": "v7"})
    check("decisions resume exit 0", rc2 == 0, f"rc={rc2}")
    check("decisions resume verify-clean",
          rep2 and rep2.get("outcome") == "verify-clean")
    check("decision recorded in report",
          rep2.get("decisions", {}).get("Ship the verified fix behind a flag?")
          == "flag on")
    check("resumed reviewer chains across verify invocations",
          stub_key_state("v7", "resumes").read_text().split() == ["stub-zcode-1"])
    check("resume commit landed",
          "countersign: verified" in gx(repoA, "log", "-1", "--format=%B").stdout)

    # ------------- fork policy: deterministic fork-vs-fresh decisions --------

    def fake_transcript(home: Path, name: str, sid: str, nonce: str,
                        pad_lines: list[str]) -> None:
        proj = (home / ".claude" / "projects"
                / re.sub(r"[^A-Za-z0-9-]", "-", str(Path.cwd())))
        proj.mkdir(parents=True, exist_ok=True)
        body = (json.dumps({"sessionId": sid}) + "\n"
                + json.dumps({"tool_use": f"countersign --fork-invocation-nonce {nonce}"})
                + "\n" + "\n".join(pad_lines) + "\n")
        (proj / name).write_text(body, encoding="utf-8")

    print("scenario F1: small text transcript -> FORK (within indifference margin)")
    fh1 = T / "fakehome-f1"
    fake_transcript(fh1, "f1.jsonl", "sess-F1", "cs-f1",
                    ["x" * 100] * 10)                     # ~1KB, no tool markers
    planF1 = make_plan(repoA, "plan-f1.md", "# Plan F1\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planF1, [repoA, repoB],
                              extra=["--fork-invocation-nonce", "cs-f1"],
                              stub_mode="revise", no_fork=False,
                              env_extra={"HOME": str(fh1)})
    check("F1 consensus", rc == 0 and rep.get("outcome") == "consensus", f"rc={rc}")
    check("F1 decision logged FORK", "FORK" in err, err[-200:])
    check("F1 report rationale says fork",
          str(rep.get("fork_decision", "")).startswith("fork:"),
          str(rep.get("fork_decision")))
    check("F1 forked the nonce session",
          rep.get("forked_from_session") == "sess-F1",
          str(rep.get("forked_from_session")))

    print("scenario F2: tool-output-heavy transcript -> FRESH regardless of size")
    fh2 = T / "fakehome-f2"
    fake_transcript(fh2, "f2.jsonl", "sess-F2", "cs-f2",
                    ['{"tool_result": "' + "x" * 200 + '"}'] * 20)
    planF2 = make_plan(repoA, "plan-f2.md", "# Plan F2\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planF2, [repoA, repoB],
                              extra=["--fork-invocation-nonce", "cs-f2"],
                              stub_mode="revise", no_fork=False,
                              env_extra={"HOME": str(fh2)})
    check("F2 consensus", rc == 0 and rep.get("outcome") == "consensus", f"rc={rc}")
    check("F2 decision logged FRESH", "FRESH" in err, err[-200:])
    check("F2 rationale names the tool-output hedge",
          "tool-output-heavy" in str(rep.get("fork_decision")),
          str(rep.get("fork_decision")))
    check("F2 ran fresh (no fork recorded)",
          rep.get("forked_from_session") is None,
          str(rep.get("forked_from_session")))

    print("scenario F3: oversized transcript, tiny plan -> FRESH (cold read dominates)")
    fh3 = T / "fakehome-f3"
    fake_transcript(fh3, "f3.jsonl", "sess-F3", "cs-f3",
                    ["y" * 8000] * 50)                    # ~400KB of pure text
    planF3 = make_plan(repoA, "plan-f3.md", "# Plan F3\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planF3, [repoA, repoB],
                              extra=["--fork-invocation-nonce", "cs-f3"],
                              stub_mode="revise", no_fork=False,
                              env_extra={"HOME": str(fh3)})
    check("F3 consensus", rc == 0 and rep.get("outcome") == "consensus", f"rc={rc}")
    check("F3 decision logged FRESH", "FRESH" in err, err[-200:])
    check("F3 rationale cites the cost comparison",
          "tok" in str(rep.get("fork_decision"))
          and str(rep.get("fork_decision")).startswith("fresh:"),
          str(rep.get("fork_decision")))
    check("F3 ran fresh (no fork recorded)",
          rep.get("forked_from_session") is None,
          str(rep.get("forked_from_session")))

    # ------------- glm implementer: delegate does the work (section 5) -------

    def glm_home(name):
        h = T / f"fakehome-{name}"
        h.mkdir(parents=True, exist_ok=True)
        return h

    def glm_env(h, claude_mode=None, stub_mode=None):
        """env_extra for glm-implementer runs: isolated HOME (delegate writes
        the zcode config there) + isolated stub state + optional claude mode."""
        env = {"HOME": str(h), "CS_STUB_STATE_DIR": str(h / "stub-state")}
        if claude_mode:
            env["CS_CLAUDE_MODE"] = claude_mode
        return env

    print("scenario W1: --implementer glm -> delegate implements, claude reviews")
    fh_w1 = glm_home("w1")
    gx(repoA, "checkout", "-q", "-b", "feat/w1")
    planW1 = make_plan(repoA, "plan-w1.md", "# Plan W1\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planW1, [repoA, repoB],
                              extra=["--implement", "--implementer", "glm"],
                              stub_mode="approve",
                              env_extra=glm_env(fh_w1))
    check("W1 implement exit 0", rc == 0, f"rc={rc} {err[-400:] if rc else ''}")
    check("W1 consensus + implement attempted",
          rep and rep.get("outcome") == "consensus"
          and rep.get("implement_attempted") is True, str(rep)[:160])
    check("W1 delegate run id in report", bool(rep.get("delegate_run_id")),
          str(rep.get("delegate_run_id")))
    check("W1 caller tree untouched by the implement pass",
          "delegated line" not in (repoA / "README.md").read_text(encoding="utf-8")
          and not (repoA / "glm-new-file.txt").exists())
    run_w1 = rep["delegate_run_id"]
    wt_w1 = Path(str(repoA) + f"-glm-{run_w1}")
    check("W1 delegate worktree holds the work",
          wt_w1.is_dir() and "delegated line" in (wt_w1 / "README.md")
          .read_text(encoding="utf-8"))
    # The human's own parallel edit, never part of the delegate diff: verify
    # must not commit it.
    (repoA / "owner-notes.txt").write_text("owner's own edit\n", encoding="utf-8")
    rc, rep, err = run_engine(planW1, [repoA, repoB],
                              extra=["--verify", "--implementer", "glm"],
                              stub_mode="approve",
                              env_extra=glm_env(fh_w1))
    check("W1 verify exit 0", rc == 0, f"rc={rc} {err[-400:] if rc else ''}")
    check("W1 verify-clean with a commit",
          rep and rep.get("outcome") == "verify-clean" and bool(rep.get("commits")),
          str(rep)[:200])
    check("W1 work landed in the caller tree",
          "delegated line" in (repoA / "README.md").read_text(encoding="utf-8")
          and (repoA / "glm-new-file.txt").is_file())
    head_w1 = gx(repoA, "log", "-1", "--format=%B").stdout
    check("W1 commit carries the trailer", "countersign: verified" in head_w1,
          head_w1[:200])
    committed_w1 = gx(repoA, "show", "--name-only", "--format=").stdout.split()
    check("W1 new file committed unasked-for paths excluded",
          "glm-new-file.txt" in committed_w1
          and not any(".countersign" in f for f in committed_w1),
          str(committed_w1))
    check("W1 the owner's unrelated edit is left uncommitted",
          "owner-notes.txt" not in committed_w1
          and (repoA / "owner-notes.txt").is_file()
          and "owner-notes.txt" not in gx(repoA, "ls-tree", "-r", "--name-only", "HEAD").stdout,
          f"{committed_w1} exists={(repoA / 'owner-notes.txt').is_file()} "
          f"status={gx(repoA, 'status', '--porcelain').stdout!r}")
    (repoA / "owner-notes.txt").unlink(missing_ok=True)
    check("W1 worktree + glm branch cleaned",
          not wt_w1.exists()
          and f"glm/{run_w1}" not in gx(repoA, "branch", "--list").stdout)
    check("W1 agent models recorded",
          "implementer" in rep.get("agent_models", {})
          and "reviewer" in rep.get("agent_models", {}),
          json.dumps(rep.get("agent_models"))[:200])

    print("scenario W2: claude-reviewer blocking -> GLM fix round -> clean")
    fh_w2 = glm_home("w2")
    gx(repoA, "checkout", "-q", "-b", "feat/w2")
    planW2 = make_plan(repoA, "plan-w2.md", "# Plan W2\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planW2, [repoA, repoB],
                              extra=["--implement", "--implementer", "glm"],
                              stub_mode="approve",
                              env_extra=glm_env(fh_w2))
    check("W2 implement exit 0", rc == 0, f"rc={rc}")
    run_w2 = rep["delegate_run_id"]
    hist_w2 = Path(rep["history_dir"])
    rc, rep, err = run_engine(planW2, [repoA, repoB],
                              extra=["--verify", "--implementer", "glm"],
                              stub_mode="approve",
                              env_extra=dict(glm_env(fh_w2, "verifyonce"),
                                         CS_STUB_KEY="w2fix"))
    check("W2 fix-loop exit 0", rc == 0, f"rc={rc} {err[-400:] if rc else ''}")
    check("W2 fix-loop verify-clean", rep and rep.get("outcome") == "verify-clean",
          str(rep)[:200])
    check("W2 two review rounds (objection then approval)",
          rep.get("iterations_used") == 2, str(rep.get("iterations_used")))
    committed_w2 = gx(repoA, "show", "--name-only", "--format=").stdout.split()
    check("W2 GLM fix landed and was committed",
          "delegate-fix-applied.txt" in committed_w2
          and "README.md" in committed_w2, str(committed_w2))
    resumes_w2 = (fh_w2 / "stub-state" / "cs-stub-state" / "cs-stub-state")
    resumes_w2 = fh_w2 / "stub-state" / "cs-stub-state"
    all_resumes_w2 = " ".join(f.read_text(encoding="utf-8")
                              for f in resumes_w2.glob("*.resumes"))
    check("W2 blocking objections reached a RESUMED GLM session",
          "stub-zcode-1" in all_resumes_w2, all_resumes_w2[:160])
    check("W2 three diff snapshots (impl, post-fix)",
          (hist_w2 / "verify-diff-v01.patch").is_file()
          and (hist_w2 / "verify-diff-v02.patch").is_file())
    check("W2 worktree cleaned after commit",
          not Path(str(repoA) + f"-glm-{run_w2}").exists())

    print("scenario W3: rate-limited delegate -> engine rate-limited; re-run resumes")
    fh_w3 = glm_home("w3")
    gx(repoA, "checkout", "-q", "-b", "feat/w3")
    planW3 = make_plan(repoA, "plan-w3.md", "# Plan W3\n\nGoal: stub goal.\n")
    readme_w3_before = (repoA / "README.md").read_text(encoding="utf-8")
    rc, rep, err = run_engine(planW3, [repoA, repoB],
                              extra=["--implement", "--implementer", "glm"],
                              stub_mode="delegate_limit",
                              env_extra=glm_env(fh_w3))
    check("W3 engine outcome rate-limited", rc == 2
          and rep and rep.get("outcome") == "rate-limited", f"rc={rc} {str(rep)[:160]}")
    check("W3 delegate run id recorded for the resume",
          bool(rep.get("delegate_run_id")), str(rep.get("delegate_run_id")))
    hist_w3 = Path(rep["history_dir"])
    check("W3 delegate-run.json persisted",
          json.loads((hist_w3 / "delegate-run.json").read_text(encoding="utf-8"))
          .get("outcome") == "rate-limited")
    check("W3 caller tree untouched",
          (repoA / "README.md").read_text(encoding="utf-8") == readme_w3_before)
    rc, rep, err = run_engine(planW3, [repoA, repoB],
                              extra=["--implement", "--implementer", "glm"],
                              stub_mode="delegate_limit",
                              env_extra=glm_env(fh_w3))
    check("W3 re-run resumes instead of restarting",
          rc == 0 and rep.get("outcome") == "consensus"
          and rep.get("delegate_run_id") == json.loads(
              (hist_w3 / "delegate-run.json").read_text(encoding="utf-8"))
          ["run_id"], f"rc={rc} {str(rep)[:200]}")
    wt_w3 = Path(str(repoA) + f"-glm-{rep['delegate_run_id']}")
    check("W3 resumed delegate did the work in the worktree (caller intact)",
          (repoA / "README.md").read_text(encoding="utf-8") == readme_w3_before
          and wt_w3.is_dir()
          and (wt_w3 / "README.md").read_text(encoding="utf-8").count(
              "delegated line") > readme_w3_before.count("delegated line"))
    resumes_w3 = fh_w3 / "stub-state" / "cs-stub-state"
    all_resumes_w3 = " ".join(f.read_text(encoding="utf-8")
                              for f in resumes_w3.glob("*.resumes"))
    check("W3 the limited session was resumed", "stub-zcode-1" in all_resumes_w3,
          all_resumes_w3[:160])

    print("scenario W4: --implementer glm on main refused exactly as today")
    gx(repoA, "checkout", "-q", "main")
    planW4 = make_plan(repoA, "plan-w4.md", "# Plan W4\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planW4, [repoA, repoB],
                              extra=["--implement", "--implementer", "glm"],
                              stub_mode="approve",
                              env_extra=glm_env(glm_home("w4")))
    check("W4 guard exit 5", rc == 5, f"rc={rc}")
    check("W4 outcome blocked-on-branch",
          rep and rep.get("outcome") == "blocked-on-branch", str(rep)[:160])
    check("W4 no delegate run started",
          not (Path(rep["history_dir"]) / "delegate-run.json").exists()
          and not (repoA / "README.md").read_text(encoding="utf-8")
          .startswith("delegated"))
    gx(repoA, "checkout", "-q", "feat/w1")   # leave the repo on a feature branch

    print("scenario R: claude's stdout-JSON spend-limit error is diagnosed")
    planR = make_plan(repoA, "plan-r.md", "# Plan R\n\nGoal: stub goal.\n")
    rc, rep, err = run_engine(planR, [repoA, repoB], stub_mode="spendlimit")
    check("exit code 2", rc == 2, f"rc={rc}")
    check("outcome rate-limited (recognized, not generic error)",
          rep and rep.get("outcome") == "rate-limited", str(rep)[:160])
    check("error carries claude's stdout JSON text",
          "monthly spend limit" in str(rep.get("error", "")), str(rep.get("error"))[:200])
    check("not the old 'empty response' dead end",
          "empty response" not in str(rep.get("error", "")))

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL SCENARIOS PASS")
    sys.exit(1 if failures else 0)
