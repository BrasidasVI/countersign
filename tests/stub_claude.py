#!/usr/bin/env python3
"""Stub claude CLI for engine tests. Invoked by the engine via a .cmd wrapper.

Behavior is driven by the prompt it receives on stdin (plus CS_STUB_MODE /
CS_CLAUDE_MODE):
- "VERIFY FIX"          -> verify-stage fixer: touches a file in cwd and
  replies with the fix summary the next review round must see.
- "VERIFY stage"        -> verify-stage REVIEWER (claude as --verify-reviewer
  claude, or the glm-implementer path): replies a verdict JSON. Modes (from
  CS_CLAUDE_MODE, falling back to CS_STUB_MODE): "verifyonce" blocks on the
  first review call then approves (exercises the fix loop); anything else
  approves. The per-key call count persists in CS_STUB_STATE_DIR so re-runs
  see call 2.
- "Implement the plan"  -> writes stub-implement.txt into CWD (proves the
  implement pass runs scoped to the target repo, junction-mapped), replies
  with short commentary.
- "REVIEWER OBJECTIONS" -> revises: extracts the CURRENT PLAN section and
  appends a revision section (proves the revise loop writes back).
  With CS_STUB_MODE=truncate, the FIRST revise reply is only the first line
  of the plan (a truncated output turn, far under the engine's shrink gate);
  the re-ask (recognized by the TRUNCATED marker the engine appends) gets
  the full revision. CS_STUB_MODE=truncate2 truncates every reply.
  CS_STUB_MODE=spendlimit fails every call like the real CLI's monthly
  spend-limit error: JSON on stdout, exit 1, empty stderr.
- "reviewing agent"      -> plan REVIEWER: approves. CS_STUB_MATRIX=1 (shared
  by all stubs) makes a reviewer ask for a revision until the plan carries
  one, and an auditor always report one finding.
- anything else          -> replies "OK".
`auth status` and `--version` answer like the real CLI; CS_CLAUDE_SIGNED_OUT=1
signs it out. CS_CLAUDE_LIMIT_AT=2,3 makes those model calls hit a usage limit
(CS_CLAUDE_FAIL_AT: any other error). Every model call is appended to
calls.jsonl in the state dir: provider, arguments and the full prompt.
Output: claude -p --output-format json shape {"result", "session_id", "usage"}.
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

if sys.argv[1:3] == ["auth", "status"]:
    signed_in = not os.environ.get("CS_CLAUDE_SIGNED_OUT")
    print(json.dumps({"loggedIn": signed_in, "authMethod": "claude.ai"}))
    sys.exit(0 if signed_in else 1)
if sys.argv[1:] == ["--version"]:
    print("2.1.0 (Claude Code)")
    sys.exit(0)

prompt = sys.stdin.read()
MATRIX = bool(os.environ.get("CS_STUB_MATRIX"))
mode = os.environ.get("CS_STUB_MODE", "")
claude_mode = os.environ.get("CS_CLAUDE_MODE", "") or mode
state_dir = Path(os.environ.get("CS_STUB_STATE_DIR",
                                os.path.join(os.environ.get("TMPDIR", "/tmp"),
                                             "cs-claude-state"))) / "cs-stub-state"
state_dir.mkdir(parents=True, exist_ok=True)
key_source = os.environ.get("CS_STUB_KEY") or "claude"
key = hashlib.md5(key_source.encode()).hexdigest()[:12]
counter = state_dir / f"{key}.count"
n = (int(counter.read_text()) if counter.exists() else 0) + 1
counter.write_text(str(n))
with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as f:
    f.write(json.dumps({"provider": "claude", "n": n, "args": sys.argv[1:], "prompt": prompt,
                        "cwd": os.getcwd()}) + "\n")
if str(n) in os.environ.get("CS_CLAUDE_LIMIT_AT", "").split(","):
    print(json.dumps({"is_error": True, "result": "Claude usage limit reached"}))
    sys.exit(1)
if str(n) in os.environ.get("CS_CLAUDE_FAIL_AT", "").split(","):
    print(json.dumps({"is_error": True, "result": "internal server error"}))
    sys.exit(1)

if mode == "spendlimit":
    # The real claude CLI in -p --output-format json mode writes its errors as
    # JSON on STDOUT and exits non-zero; stderr stays empty. Reproduce that
    # exact shape (monthly spend limit) for the engine's error-recovery test.
    print(json.dumps({
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": ("You've hit your monthly spend limit · raise it at "
                   "claude.ai/settings/usage. Your limit resets 1:20am."),
        "session_id": "stub-claude-err",
    }))
    sys.exit(1)

model = "claude-stub-4.5"


def verdict_reply(verdict):
    print(json.dumps({
        "result": json.dumps(verdict),
        "session_id": f"stub-claude-{n}",
        "model": model,
        "usage": {"input_tokens": 500, "output_tokens": 100},
    }))


if "COUNTERSIGN AUDIT - PHASE B (DELIBERATION)" in prompt:
    delib_mode = os.environ.get("CS_STUB_DELIB", "agree")
    if delib_mode == "refine" and "PRIOR DELIBERATION" not in prompt:
        verdict_reply({
            "findings": [{"id": "F1", "stance": "refine",
                          "rationale": "agree empty input needs a guard, prefer returning 400",
                          "proposed_fix": "guard empty input and return 400 with unit test"}],
            "open_questions": [],
            "summary": "refined F1 fix approach",
        })
    elif delib_mode == "deadlock":
        verdict_reply({
            "findings": [{"id": "F1", "stance": "dispute",
                          "rationale": "disagree with audit finding F1",
                          "proposed_fix": ""}],
            "open_questions": [],
            "summary": "disputing F1",
        })
    else:
        verdict_reply({
            "findings": [{"id": "F1", "stance": "agree",
                          "rationale": "valid bug in handler",
                          "proposed_fix": "guard empty input in handler"}],
            "open_questions": [],
            "summary": "agreed to all audit findings",
        })
    sys.exit(0)
elif "COUNTERSIGN AUDIT - PHASE B (AUDITOR DELIBERATION RESPONSE)" in prompt:
    if os.environ.get("CS_STUB_DELIB") == "deadlock":
        verdict_reply({
            "resolved": False,
            "agreed_fixes": [],
            "unresolved": [{"id": "F1", "point": "still blocking", "rationale": "must guard empty input"}],
            "open_questions": [],
            "summary": "unresolved dispute on F1",
        })
    else:
        verdict_reply({
            "resolved": True,
            "agreed_fixes": [{"id": "F1", "target_files": ["README.md"],
                              "description": "guard empty input and return 400 with unit test",
                              "verification": "run tests"}],
            "unresolved": [],
            "open_questions": [],
            "summary": "consensus reached incorporating implementer refinement",
        })
    sys.exit(0)
elif "COUNTERSIGN AUDIT - PHASE C (AUDITOR APPLIES AGREED FIX)" in prompt:
    target = Path.cwd() / "audit-fix-applied.txt"
    target.write_text("fixed by claude auditor per agreed fix plan\n", encoding="utf-8")
    result = "Claude auditor applied F1 in audit-fix-applied.txt"
elif "COUNTERSIGN AUDIT - PHASE D (IMPLEMENTER CHECKS FIX & LEARNS)" in prompt:
    if os.environ.get("CS_STUB_FIX_CHECK") == "disagree":
        verdict_reply({
            "verdict": "disagree",
            "matches_fix_plan": False,
            "agreements": [],
            "disagreements": [{"point": "audit-fix-applied.txt:1",
                               "reason": "changes error code expected by callers",
                               "suggested_resolution": "keep 422 status code"}],
            "lessons_learned": [],
            "summary": "disagree with auditor fix",
        })
    else:
        verdict_reply({
            "verdict": "agree",
            "matches_fix_plan": True,
            "agreements": ["F1 guard matches the agreed fix plan"],
            "disagreements": [],
            "lessons_learned": ["Always validate empty input before dispatch and cover it with a regression test."],
            "summary": "implementer agrees with auditor fix and recorded lesson",
        })
    sys.exit(0)
elif "VERIFY FIX" in prompt:
    # verify-stage fixer: touch a file in cwd (proves it ran against the
    # workspace) and reply with the fix summary the next review round must see
    marker = Path.cwd() / "verify-fix-applied.txt"
    count = int(marker.read_text().strip() or 0) + 1 if marker.exists() else 1
    marker.write_text(str(count), encoding="utf-8")
    result = (f"stub fix round {count}: guarded the empty-input case in "
              "src/handler.py and added a regression test")
elif "VERIFY stage" in prompt:
    # verify-stage REVIEWER (claude reviewing the diff): same verdict schema
    # the GLM reviewer gets, so parse_verdict is exercised unchanged.
    if MATRIX or (claude_mode == "verifyonce" and n == 1
                  and "PRIOR VERIFY ROUNDS" not in prompt):
        verdict_reply({
            "verdict": "revise",
            "objections": [{"severity": "blocking",
                            "point": "stub claude blocking: the delegated "
                                     "handler never guards empty input "
                                     "(README.md:1)",
                            "suggestion": "stub suggestion: guard it and add "
                                          "a regression test"}],
            "open_questions": [],
            "fyi_notes": [],
            "repos_touched": ["repoa"],
            "strengths": ["stub strength: the diff matches the intent"],
            "summary": "stub claude reviewer wants a fix round",
        })
    else:
        verdict_reply({
            "verdict": "approve",
            "objections": [],
            "open_questions": [],
            "fyi_notes": ["stub verify fyi: everything looks fine"],
            "repos_touched": ["repoa"],
            "strengths": ["stub strength: implementation satisfies the intent"],
            "summary": "stub claude reviewer approval",
        })
    sys.exit(0)
elif "Implement the plan" in prompt:
    (Path.cwd() / "stub-implement.txt").write_text("implemented by stub\n", encoding="utf-8")
    result = "stub implement pass done"
elif "REVIEWER OBJECTIONS" in prompt:
    m = re.search(r"=== CURRENT PLAN ===\n(.*?)\n=== END PLAN ===", prompt, re.DOTALL)
    base = m.group(1).strip() if m else "STUB PLAN"
    o = re.search(r"=== REVIEWER OBJECTIONS \(JSON\) ===\n(.*?)\n=== END OBJECTIONS ===",
                  prompt, re.DOTALL)
    objections = o.group(1).strip() if o else "(none received)"
    result = (base + "\n\n## Stub revision\n\nAll reviewer objections addressed.\n\n"
              "### Objections received\n\n" + objections + "\n")
    truncated = "\n".join(base.splitlines()[:1]) or "(truncated)"
    if mode == "truncate2" or (mode == "truncate"
                               and "PREVIOUS reply was TRUNCATED" not in prompt):
        result = truncated
elif "You are the reviewing agent" in prompt:
    if MATRIX and "## Stub revision" not in prompt:
        verdict_reply({
            "verdict": "revise",
            "objections": [{"severity": "blocking", "point": "claude objection: no rollback",
                            "suggestion": "describe the rollback"}],
            "open_questions": [], "fyi_notes": [], "repos_touched": [],
            "strengths": [], "summary": "stub claude wants a revision"})
    else:
        verdict_reply({
            "verdict": "approve", "objections": [], "open_questions": [], "fyi_notes": [],
            "repos_touched": [], "strengths": ["stub claude strength"],
            "summary": "stub claude approves the plan"})
    sys.exit(0)
else:
    result = "OK"
print(json.dumps({
    "result": result,
    "session_id": "stub-claude-1",
    "model": model,
    "usage": {"input_tokens": 500, "output_tokens": 100},
}))
