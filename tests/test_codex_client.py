#!/usr/bin/env python3
"""Unit tests for scripts/codex_client.py against tests/stub_codex.py."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import codex_client as cc  # noqa: E402
import schemas  # noqa: E402
from zcode_common import OrchestratorError  # noqa: E402

STUB = ROOT / "tests" / "stub_codex.py"
failures: list = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def main() -> None:
    print("scenario 1: the command line")
    argv = cc.build_cmd(["codex"], sandbox="read-only", workspace=Path("/ws"),
                        reply=Path("/t/reply.txt"), schema=Path("/t/s.json"), session="abc",
                        model="m1", effort="high")
    check("the prompt comes from stdin, after the resumed id", argv[-3:] == ["resume", "abc", "-"])
    at = argv.index("resume")
    check("sandbox, -C and every other option come before resume",
          all(argv.index(f) < at for f in ("--sandbox", "-C", "--model", "--effort",
                                           "--output-schema", "-o", "--ignore-user-config",
                                           "--ignore-rules", "--web-search")))
    check("approvals are off", 'approval_policy="never"' in argv)
    check("no session is thrown away and none is guessed",
          "--ephemeral" not in argv and "--last" not in argv)
    for bad in ("danger-full-access", "", "none"):
        try:
            cc.build_cmd(["codex"], sandbox=bad, workspace=Path("/ws"), reply=Path("/t/r"))
            check(f"sandbox {bad!r} is refused", False)
        except OrchestratorError:
            check(f"sandbox {bad!r} is refused", True)
    plain = cc.build_cmd(["codex"], sandbox="workspace-write", workspace=Path("/ws"),
                         reply=Path("/t/r"))
    check("unset options are left out", not {"--model", "--effort", "--output-schema",
                                             "resume"} & set(plain))

    print("scenario 2: strict schemas")
    before = json.dumps(schemas.VERDICT_SCHEMA)
    for name in ("VERDICT_SCHEMA", "DELIBERATION_SCHEMA", "AUDIT_DELIBERATION_RESPONSE_SCHEMA",
                 "FIX_CHECK_SCHEMA"):
        def loose(s):
            if isinstance(s, list):
                return any(map(loose, s))
            if not isinstance(s, dict):
                return False
            if "properties" in s and (s.get("additionalProperties") is not False
                                      or set(s["required"]) != set(s["properties"])):
                return True
            return any(map(loose, s.values()))
        check(f"{name}: every object is closed and lists all its properties",
              not loose(cc.strict_schema(getattr(schemas, name))))
    check("the shared schema itself is unchanged", json.dumps(schemas.VERDICT_SCHEMA) == before)

    print("scenario 3: version, failures, reset times")
    check("same minor version: no warning", cc.version_warning("0.180.7") == "")
    check("another minor version warns", "differs" in cc.version_warning("0.181.0"))
    check("no version warns", "could not be read" in cc.version_warning(None))
    for text, want in (
            ("Not logged in. Run `codex login`", "signed-out"),
            ("unexpected status 401 Unauthorized", "signed-out"),
            ("no rollout found for thread id 123", "session-lost"),
            ("bwrap: No permissions to create a new namespace", "sandbox"),
            ("The model `x` does not exist or you do not have access to it.", "unknown-model"),
            ("Reconnecting... waiting for network", "network"),
            ("You've hit your usage limit. Try again later.", "rate-limit"),
            ("429 Too Many Requests", "rate-limit"),
            ("internal error", "")):
        check(f"{text[:44]!r} -> {want or 'unrecognised'}", cc.classify(text) == want,
              cc.classify(text))
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    for text, secs in (("Try again in 3 hours 20 minutes.", 12000), ("try again in 45s", 45),
                       ("Please try again in 1.5s.", 1.5), ("try again in 2 days and 1 hour", 176400),
                       ("resets_in_seconds: 90", 90), ("usage limit reached", None),
                       ("try again in a while", None)):
        got = cc.reset_time(text, now)
        check(f"reset time of {text!r}",
              (got - now).total_seconds() == secs if secs else got is None, str(got))
    local = now.astimezone()
    got = cc.reset_time(f"Try again at {(local + timedelta(hours=2)).strftime('%I:%M %p')}.", now)
    check("a clock time is the next such time, here", got == now + timedelta(hours=2), str(got))
    got = cc.reset_time("Try again at Dec 28th, 2026 3:45 PM.", now)
    check("a dated clock time", got is not None and got.astimezone().day == 28
          and got.astimezone().hour == 15, str(got))
    soon = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()
    late = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    check("a reset under a minute away is waited for",
          15 < cc.retry_delay(cc.CodexResult(False, reset_at=soon), 30) < 23)
    check("a later one is not", cc.retry_delay(cc.CodexResult(False, reset_at=late), 30) is None)
    check("an unknown one gets the base delay", cc.retry_delay(cc.CodexResult(False), 30) == 30)

    print("scenario 4: calls")
    with tempfile.TemporaryDirectory(prefix="cs-codex-") as td:
        ws = Path(td) / "ws"
        (ws / "countersign").mkdir(parents=True)
        os.environ.update(CS_STUB_STATE_DIR=td, OPENAI_API_KEY="k", CODEX_API_KEY="k",
                          OPENAI_BASE_URL="http://x", OPENAI_ORG_ID="o", OPENAI_PROJECT_ID="p")
        tmp_before = set(Path(tempfile.gettempdir()).glob("countersign-codex-*"))

        def call(mode="", **kw):
            os.environ["CS_CODEX_MODE"] = mode
            kw.setdefault("schema", schemas.VERDICT_SCHEMA)
            return cc.call_codex("review this", cmd=[sys.executable, str(STUB)], workspace=ws,
                                 sandbox="read-only", **kw)

        r = call()
        check("a turn succeeds, with the billing variables kept from it", r.ok, r.stderr)
        check("reply, session, usage and commands are read",
              json.loads(r.text)["verdict"] == "approve" and r.session_id == "stub-codex-1"
              and r.usage.get("input_tokens") == 1000 and r.commands == 1, str(r))
        check("the parent's environment is untouched", os.environ.get("OPENAI_API_KEY") == "k")
        r = call(session="stub-codex-1")
        check("a session is resumed", r.ok and r.session_id == "stub-codex-1", r.stderr)
        r = call("nothread", session="stub-codex-1")
        check("a resumed turn that names no session keeps the one passed in",
              r.ok and r.session_id == "stub-codex-1", str(r))
        for mode, failure, words in (
                ("signedout", "signed-out", "codex login"), ("limit", "rate-limit", "usage limit"),
                ("bwrap", "sandbox", "own sandbox"), ("badmodel", "unknown-model", "--codex-model"),
                ("noreply", "", "without a reply"), ("noturn", "", "without completing a turn")):
            r = call(mode)
            check(f"{mode}: fails as {failure or 'itself'}",
                  not r.ok and r.failure == failure and words in r.stderr, f"{r.failure}: {r.stderr}")
        r = call("limit")
        check("a usage limit carries its reset time", r.rate_limited and r.reset_at, str(r))
        r = call("lost", session="gone")
        check("an unknown session is recognised", r.failure == "session-lost", r.stderr)
        start = time.monotonic()
        r = call("nonet", timeout=60)
        check("no network stops the call early", r.failure == "network"
              and time.monotonic() - start < 15, r.stderr)
        start = time.monotonic()
        r = call("hang", timeout=2)
        check("a silent call ends at the timeout", r.failure == "timeout"
              and time.monotonic() - start < 15, r.stderr)
        check("no temporary directory is left behind",
              set(Path(tempfile.gettempdir()).glob("countersign-codex-*")) <= tmp_before)

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
