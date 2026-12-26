#!/usr/bin/env python3
"""Stub Codex CLI for the engine's tests: no network, no account.

Speaks the part of codex-cli 0.180.0 that scripts/codex_client.py uses:
`--version`, `login status`, and `exec --json ... [resume ID] -` with the
prompt on stdin, JSON Lines on stdout and the reply in the -o file. It is
strict where the real CLI is, and where a mistake would be costly:
  - an unknown flag, or a flag after `resume ID`, exits 2
  - so do a missing trailing "-", a missing required flag and a sandbox that
    is neither read-only nor workspace-write
  - a schema whose objects lack additionalProperties: false or do not list
    every property as required fails the turn, as the API does
  - an -o path inside the workspace, or any of the billing variables in the
    environment, exits 3 (login status checks the environment as well)

CS_STUB_MATRIX=1 scripts verdicts as in stub_claude.py. CS_CODEX_MODE:
  signedout  login status exits 1, exec prints "Not logged in"
  limit      turn.failed with a usage limit; CS_CODEX_LIMIT_AT=1,2 does it for
             those calls only; CS_CODEX_LIMIT_TEXT is the message
  lost       a resumed session the stub never issued: no rollout found
  bwrap      the sandbox cannot start (a failing command item)
  nonet      repeats "Reconnecting... waiting for network" and hangs
  noreply    exit 0, turn completed, empty -o file
  noturn     exit 0 with a reply but no completed turn
  badmodel   the model does not exist
  write      changes a review checkout behind the lock
  badjson    call 1 answers prose
  hang       never answers
  nothread   no thread.started event
CS_CODEX_VERSION sets the version. Calls go to calls.jsonl in the state dir.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ARGS = sys.argv[1:]
MODE = os.environ.get("CS_CODEX_MODE", "")
MATRIX = bool(os.environ.get("CS_STUB_MATRIX"))
STATE_DIR = Path(os.environ.get("CS_STUB_STATE_DIR", tempfile.gettempdir())) / "cs-stub-state"
STATE_DIR.mkdir(parents=True, exist_ok=True)
BILLING = [v for v in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID",
                       "OPENAI_PROJECT_ID") if v in os.environ]


def die(code, text):
    sys.stderr.write(text + "\n")
    sys.exit(code)


def emit(event):
    print(json.dumps(event), flush=True)


def non_strict(schema, where="$"):
    """The first object that Codex would refuse, or None."""
    if isinstance(schema, dict):
        if schema.get("type") == "object" or "properties" in schema:
            if schema.get("additionalProperties") is not False:
                return f"{where}: additionalProperties must be false"
            if sorted(schema.get("required") or []) != sorted(schema.get("properties") or {}):
                return f"{where}: every property must be required"
        for k, v in schema.items():
            found = non_strict(v, f"{where}.{k}")
            if found:
                return found
    elif isinstance(schema, list):
        for v in schema:
            found = non_strict(v, where)
            if found:
                return found
    return None


def parse(argv):
    values = {"--sandbox", "-C", "-c", "--web-search", "--model", "--effort",
              "--output-schema", "-o"}
    switches = {"--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"}
    opts, i = {}, 0
    while i < len(argv):
        a = argv[i]
        if a in values:
            if i + 1 >= len(argv):
                die(2, f"error: a value is required for '{a}'")
            opts[a] = argv[i + 1]
            i += 2
        elif a in switches:
            opts[a] = True
            i += 1
        elif a == "resume":
            rest = argv[i + 1:]
            if len(rest) != 2 or rest[0].startswith("-") or rest[1] != "-":
                die(2, f"error: unexpected argument after resume: {rest}")
            opts["resume"] = rest[0]
            return opts
        elif a == "-":
            if i != len(argv) - 1:
                die(2, "error: '-' must come last")
            return opts
        else:
            die(2, f"error: unexpected argument '{a}' found")
    die(2, "error: no prompt: '-' is missing")


def verdict(prompt):
    verify = "VERIFY stage" in prompt
    revised = any("## Stub revision" in p.read_text(encoding="utf-8", errors="replace")
                  for p in (WS / "countersign").glob("*.md"))
    out = {"verdict": "approve", "objections": [], "strengths": ["stub codex strength"],
           "open_questions": [], "fyi_notes": [],
           "repos_touched": [p.name for p in WS.iterdir() if (p / ".git").exists()],
           "summary": "stub codex approves"}
    if MATRIX and (verify or not revised):
        out.update(verdict="revise", summary="stub codex wants a change", objections=[
            {"severity": "blocking", "point": "codex objection: empty input is not handled",
             "suggestion": "guard it"}])
    return out


def answer(prompt, schema):
    if "PHASE B (DELIBERATION)" in prompt:
        return {"findings": [{"id": "F1", "stance": "refine" if MATRIX else "agree",
                              "rationale": "valid", "proposed_fix": "guard empty input"}],
                "open_questions": [], "summary": "codex implementer answers"}
    if "PHASE B (AUDITOR DELIBERATION RESPONSE)" in prompt:
        return {"resolved": True, "agreed_fixes": [
                    {"id": "F1", "target_files": ["README.md"], "description": "guard empty input",
                     "verification": "tests"}],
                "unresolved": [], "open_questions": [], "summary": "codex auditor agrees"}
    if "PHASE D (IMPLEMENTER CHECKS FIX" in prompt:
        return {"verdict": "agree", "matches_fix_plan": True, "agreements": ["ok"],
                "disagreements": [], "lessons_learned": ["codex lesson: check empty input"],
                "summary": "codex implementer agrees"}
    if schema and "first_line" in schema.get("properties", {}):
        readme = next(WS.glob("*/README.md"))
        return {"ok": True, "first_line": readme.read_text(encoding="utf-8").splitlines()[0]}
    if schema is None and "REVIEWER OBJECTIONS" in prompt:
        plan = re.search(r"=== CURRENT PLAN ===\n(.*?)\n=== END PLAN ===", prompt, re.DOTALL)
        return (plan.group(1).strip() if plan else "STUB PLAN") + (
            "\n\n## Stub revision\n\nAll reviewer objections addressed by codex.\n")
    return verdict(prompt)


if ARGS == ["--version"]:
    print("codex-cli " + os.environ.get("CS_CODEX_VERSION", "0.180.0"))
    sys.exit(0)
if ARGS == ["login", "status"]:
    if BILLING:
        die(3, f"stub: {BILLING} reached codex login status")
    if MODE == "signedout":
        die(1, "Not logged in")
    die(0, "Logged in using ChatGPT")
if ARGS[:1] != ["exec"]:
    die(2, f"error: unrecognized subcommand {ARGS[:1]}")

opts = parse(ARGS[1:])
for needed in ("--json", "--sandbox", "-C", "--skip-git-repo-check", "--ignore-user-config",
               "--ignore-rules", "-o"):
    if needed not in opts:
        die(2, f"stub: countersign must pass {needed}")
if opts["--sandbox"] not in ("read-only", "workspace-write"):
    die(2, f"stub: refused sandbox {opts['--sandbox']}")
if opts.get("-c") != 'approval_policy="never"' or opts.get("--web-search") != "disabled":
    die(2, "stub: approval policy or web search is not pinned")
if BILLING:
    die(3, f"stub: {BILLING} reached codex exec")
WS, OUT = Path(opts["-C"]).resolve(), Path(opts["-o"]).resolve()
if WS in OUT.parents:
    die(3, f"stub: the reply file {OUT} is inside the workspace")
prompt = sys.stdin.read()
schema = json.loads(Path(opts["--output-schema"]).read_text()) if "--output-schema" in opts else None

key = hashlib.md5((os.environ.get("CS_STUB_KEY") or "codex").encode()).hexdigest()[:12]
counter = STATE_DIR / f"{key}.codex.count"
n = (int(counter.read_text()) if counter.exists() else 0) + 1
counter.write_text(str(n))
with (STATE_DIR / "calls.jsonl").open("a", encoding="utf-8") as f:
    f.write(json.dumps({"provider": "codex", "n": n, "args": ARGS, "prompt": prompt,
                        "schema": schema, "cwd": str(WS)}) + "\n")

session = opts.get("resume")
if MODE == "signedout":
    die(1, "Not logged in. Run `codex login`")
if MODE == "lost" and session:
    die(1, f"Error: no rollout found for thread id {session}")
if MODE == "hang":
    time.sleep(600)
thread = session or f"stub-codex-{n}"
if MODE != "nothread":
    emit({"type": "thread.started", "thread_id": thread})
emit({"type": "turn.started"})


def fail(message):
    emit({"type": "error", "message": message})
    emit({"type": "turn.failed", "error": {"message": message}})
    sys.exit(1)


if schema is not None and non_strict(schema):
    fail(f"Invalid schema for response_format: {non_strict(schema)}")
if MODE == "limit" or str(n) in os.environ.get("CS_CODEX_LIMIT_AT", "").split(","):
    fail(os.environ.get("CS_CODEX_LIMIT_TEXT",
                        "You've hit your usage limit. Try again in 3 hours 20 minutes."))
if MODE == "badmodel":
    fail(f"The model `{opts.get('--model')}` does not exist or you do not have access to it.")
if MODE == "nonet":
    for _ in range(20):
        emit({"type": "error", "message": "Reconnecting... waiting for network"})
        time.sleep(0.05)
    time.sleep(600)


def command(text, output, code):
    emit({"type": "item.completed", "item": {
        "id": "item_1", "type": "command_execution", "command": text,
        "aggregated_output": output, "exit_code": code,
        "status": "completed" if code == 0 else "failed"}})


if MODE == "bwrap":
    command("ls", "bwrap: No permissions to create a new namespace\n", 1)
else:
    # a file that merely mentions the sandbox's message is not a failure
    command("cat notes", "docs: `bwrap: No permissions to create a new namespace`\n", 0)
if MODE == "write":
    readme = next(WS.glob("*/README.md"))
    os.chmod(readme, 0o644)
    readme.write_text(readme.read_text(encoding="utf-8") + "edited by codex\n", encoding="utf-8")

if opts["--sandbox"] == "workspace-write":
    target = next(p for p in sorted(WS.iterdir()) if (p / ".git").is_file())
    if "PHASE C" in prompt:
        (target / "codex-audit-fix.txt").write_text("fixed by codex\n", encoding="utf-8")
    elif "VERIFY FIX" in prompt:
        (target / "codex-verify-fix.txt").write_text("fixed by codex\n", encoding="utf-8")
    else:
        (target / "codex-implemented.txt").write_text("implemented by codex\n", encoding="utf-8")
    if MODE == "gitfile":
        (target / ".git").write_text("gitdir: /tmp/elsewhere\n", encoding="utf-8")
    if MODE == "owner":
        Path(os.environ["CS_OWNER_FILE"]).write_text("codex was here\n", encoding="utf-8")
    reply = f"codex edited {target.name}"
elif MODE == "badjson" and n == 1:
    reply = "I think the plan is fine."
else:
    reply = answer(prompt, schema)
if not isinstance(reply, str):
    reply = json.dumps(reply)
OUT.write_text("" if MODE == "noreply" else reply, encoding="utf-8")
emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": reply}})
if MODE != "noturn":
    emit({"type": "turn.completed", "usage": {
        "input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50}})
