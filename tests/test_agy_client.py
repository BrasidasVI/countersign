#!/usr/bin/env python3
"""Unit tests for the Gemini reviewer adapter, scripts/agy_client.py (zero
model spend, zero network).

The adapter is everything between the engine and the Antigravity CLI:
locating it, reading its catalog and quota, choosing the model, the argv and
environment of one call, mapping agy's reply (a stream-json of init /
step_update / result events) onto the engine's result, classifying failures,
the zero-quota gates a run starts with, the guard hook it installs, and the
private read-only checkout the reviewer runs in. `agy` itself is replaced by
a scripted stand-in for `_run` (measured reply shapes from agy 1.5.25), by
tests/stub_agy.py for whole calls, and by real temporary git repositories
for the checkout. Run: python3 tests/test_agy_client.py
"""
import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

import agy_client as ac  # noqa: E402
import zcode_common as zc  # noqa: E402

STUB = HERE / "stub_agy.py"
MODEL = "gemini-4-hydrogen-high"
failures = []


def check(name: str, cond, detail: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


class FakeRun:
    """Stands in for zcode_common._run: scripted replies, recorded calls."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def __call__(self, cmd, *, timeout, cwd, env_extra, stdin_text="", env_drop=()):
        self.calls.append({"cmd": list(cmd), "timeout": timeout, "cwd": cwd,
                           "env_extra": dict(env_extra), "env_drop": tuple(env_drop)})
        if not self.script:
            raise AssertionError("unexpected process: " + " ".join(str(c) for c in cmd[:5]))
        reply = self.script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply(list(cmd))
        return subprocess.CompletedProcess(cmd, reply.get("rc", 0), reply.get("out", ""),
                                           reply.get("err", ""))


class use_run:
    """Swap agy_client._run for a FakeRun and restore it after."""

    def __init__(self, fake):
        self.fake = fake

    def __enter__(self):
        self.saved = ac._run
        ac._run = self.fake
        return self.fake

    def __exit__(self, *exc):
        ac._run = self.saved
        return False


def envelope(**fields):
    base = {"conversation_id": "", "status": "SUCCESS", "response": "",
            "duration_seconds": 0, "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 0}}
    base.update(fields)
    return base


def command_json(name, data, rc=0):
    return {"rc": rc, "out": json.dumps(envelope(command={"name": name, "data": data}))}


def init_event(model=MODEL, tools=None):
    return {"event": "init", "conversation_id": "c-1", "init": {
        "model": model, "cwd": "/ws", "permission_mode": "request-review",
        "tools": tools if tools is not None else [
            {"name": "read_file"}, {"name": "write_file"}, "finish"],
        "expanded_commands": [{"name": "plan", "type": "system"}]}}


def step(index, kind, name, state, message=None, output=None):
    """One step_update event in the shape recorded from the real CLI."""
    update = {"conversation_id": "c-1", "step_index": index, "state": state,
              "step_type": kind}
    if kind == "tool":
        info = {"name": name, "parameters": {"Path": "countersign/plan.md"}}
        if message:
            info["error"] = {"type": "TOOL_ERROR", "message": message}
        if output is not None:
            info["output"] = output
        update["tool_name"] = name
        update["tool_info"] = info
    elif message:
        update["error"] = {"type": "TOOL_ERROR", "message": message}
    if state != "ACTIVE":
        update["duration_seconds"] = 0.1
    return {"event": "step_update", "step_update": update}


def tool(index, name, state, message=None, output=None):
    return step(index, "tool", name, state, message, output)


def finish(index, state, message=None):
    return step(index, "finish", None, state, message)


OTHER_STEPS = [step(0, "user_input", None, "DONE"),
               step(1, "agent_response", None, "DONE")]


def stream(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


VERDICT = {"verdict": "revise", "objections": [], "strengths": [], "open_questions": [],
           "fyi_notes": [], "repos_touched": ["repo"], "summary": "s"}


def good_stream(model=MODEL, structured=VERDICT):
    """One clean round, event for event as agy 1.5.25 streamed it live: the
    document read in two events, the answer, `finish`, the result."""
    return stream(init_event(model), *OTHER_STEPS,
                  tool(2, "read_file", "ACTIVE"), tool(2, "read_file", "DONE",
                                                       output="1 lines, 27 bytes"),
                  step(3, "agent_response", None, "ACTIVE", message=None),
                  finish(4, "DONE"),
                  {"event": "result", "result": envelope(
                      conversation_id="c-1", status="SUCCESS",
                      response=json.dumps(structured) + "\n", duration_seconds=13.3, num_turns=1,
                      usage={"input_tokens": 15893, "output_tokens": 521, "thinking_tokens": 339,
                             "cache_read_tokens": 18729, "total_tokens": 16414},
                      structured_output=structured)})


def proc(out="", rc=0, err=""):
    return subprocess.CompletedProcess(["agy"], rc, out, err)


def mapped(out="", rc=0, err=""):
    return ac.map_result(proc(out, rc, err), requested_model=MODEL, timeout=600)


def not_a_quota_failure(res, label):
    check(f"{label}: never retried as a quota hit", res.rate_limited is False
          and not zc._looks_rate_limited(res.stderr), res.stderr[:160])


def git(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True,
                          check=True).stdout


def make_commit(repo):
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@s", "-c", "user.name=t", "commit", "-q", "-m", "c")


def main() -> None:
    print("scenario 1: version and catalog")
    check("parse_version reads the dotted triple", ac.parse_version("agy version 1.5.25 (linux)")
          == (1, 5, 25))
    check("parse_version: nothing to read -> None", ac.parse_version("nope") is None)
    with use_run(FakeRun({"out": "1.5.25\n"})) as f:
        check("agy_version", ac.agy_version(["agy"], Path("/tmp")) == (1, 5, 25))
        check("every agy call pins auto-update off", f.calls[0]["env_extra"]
              == {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"})
    with use_run(FakeRun({"out": "garbage"})):
        try:
            ac.agy_version(["agy"], Path("/tmp"))
            check("an unreadable version fails", False)
        except zc.OrchestratorError as e:
            check("an unreadable version fails", "version" in str(e), str(e))
    with use_run(FakeRun({"err": "Fetching available models...\n", "out":
                          "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
                          "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"})) as f:
        check("read_catalog: slug<TAB>label lines, progress line ignored",
              ac.read_catalog(["agy"], Path("/tmp")) == ["gemini-4-hydrogen-high",
                                                         "gemini-4-hydrogen-low"])
        check("read_catalog runs `agy models`", f.calls[0]["cmd"] == ["agy", "models"])
    with use_run(FakeRun({"err": "Fetching available models...\nError: Please sign in to view "
                                 "available models. Launch the CLI without arguments to sign in.\n",
                          "rc": 1})):
        try:
            ac.read_catalog(["agy"], Path("/tmp"))
            check("signed out: refused with the sign-in hint", False)
        except zc.OrchestratorError as e:
            check("signed out: refused with the sign-in hint",
                  "not signed in" in str(e) and "run `agy` once" in str(e), str(e))
    with use_run(FakeRun({"out": "something else entirely\n", "rc": 1})):
        try:
            ac.read_catalog(["agy"], Path("/tmp"))
            check("no slugs at all: refused", False)
        except zc.OrchestratorError as e:
            check("no slugs at all: refused", "listed no models" in str(e), str(e))

    print("scenario 2: which model reviews")
    free = ["gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-low"]
    pro = ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-carbon-high"] + free
    m = ac.resolve_model(None, "high", free)
    check("auto on a Free catalog: Hydrogen at the default effort, and it says Neon is absent",
          m.slug == "gemini-4-hydrogen-high" and "gemini-4-neon" in m.note
          and "gemini-4-carbon" in m.note, str(m))
    m = ac.resolve_model("auto", "high", pro)
    check("auto on a Pro catalog: Neon", m.slug == "gemini-4-neon-high", str(m))
    m = ac.resolve_model(" AUTO ", "xhigh", pro)
    check("'auto' is case-insensitive; the effort applies", m.slug == "gemini-4-neon-xhigh", str(m))
    m = ac.resolve_model("gemini-4-carbon", "high", pro)
    check("a pinned base name", m.slug == "gemini-4-carbon-high" and m.effort == "high", str(m))
    m = ac.resolve_model("gemini-4-hydrogen-low", "high", free)
    check("a pinned full slug carries its own effort", m.slug == "gemini-4-hydrogen-low"
          and m.effort == "low", str(m))
    m = ac.resolve_model("", "low", free)
    check("a blank setting is auto", m.slug == "gemini-4-hydrogen-low", str(m))
    for label, setting, effort, catalog, needle in (
            ("a pin the account is not offered", "gemini-4-neon-high", "high", free,
             "not in this account's catalog"),
            ("a pin of an unknown model", "bogus", "high", free, "not in this account's catalog"),
            ("a slug with an effort the model lacks", "gemini-4-hydrogen-max", "high", free,
             "has no 'max' effort"),
            ("an effort the model lacks", "gemini-4-hydrogen", "xhigh", ["gemini-4-hydrogen-high"],
             "has no 'xhigh' effort"),
            ("a catalog of unknown models", None, "high", ["other-low", "other-high"],
             "none of the Gemini models countersign knows"),
            ("an empty catalog", None, "high", [], "none of the Gemini models")):
        try:
            ac.resolve_model(setting, effort, catalog)
            check(f"refused: {label}", False)
        except zc.OrchestratorError as e:
            check(f"refused: {label}", needle in str(e), str(e)[:160])
    try:
        ac.resolve_model("gemini-4-neon-high", "high", free)
    except zc.OrchestratorError as e:
        check("the refusal names the fix: the setting, agy models, the plan requirement",
              "countersign.gemini_model" in str(e) and "--gemini-model" in str(e)
              and "agy models" in str(e) and "paid Google AI Pro" in str(e), str(e))

    print("scenario 3: quota")
    quota_json = {"rc": 0, "out": json.dumps(envelope(response="Gemini Models\tWeekly\n", command={
        "name": "usage", "data": {"description": "d", "groups": [{"name": "Gemini Models",
        "description": "x", "buckets": [
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5-hour",
             "remaining_fraction": 0.75, "reset_time": "2026-12-07T21:00:00Z"},
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.9344503879547119, "reset_time": "2026-12-14T03:19:42Z"}]}]}}))}
    with use_run(FakeRun(quota_json)) as f:
        q = ac.read_quota(["agy"], Path("/tmp"))
        check("read_quota: both buckets, the measured shape",
              [b["window"] for b in q["buckets"]] == ["5-hour", "weekly"] and not q["error"]
              and q["buckets"][1]["remaining_fraction"] == 0.9344503879547119, json.dumps(q))
        check("read_quota runs `agy usage --json`", f.calls[0]["cmd"] == ["agy", "usage", "--json"])
    for label, reply in (("a failing usage", {"rc": 1, "err": "boom"}),
                         ("no JSON", {"out": "nope"}),
                         ("an error envelope", {"out": json.dumps(envelope(status="ERROR",
                                                                           error="x"))})):
        with use_run(FakeRun(reply)):
            q = ac.read_quota(["agy"], Path("/tmp"))
            check(f"read_quota never raises: {label}", q == {"buckets": [], "error": q["error"]}
                  and q["error"], json.dumps(q))
    before = {"buckets": [{"id": "a", "window": "weekly", "remaining_fraction": 0.9344},
                          {"id": "b", "window": "5-hour", "remaining_fraction": 0.50}]}
    after = {"buckets": [{"id": "a", "window": "weekly", "remaining_fraction": 0.9224},
                         {"id": "b", "window": "5-hour", "remaining_fraction": 0.40}]}
    check("quota_spent sums the points each bucket lost (1.2 + 10)",
          ac.quota_spent(before, after) == 11.2, str(ac.quota_spent(before, after)))
    check("quota_spent_by_window keeps weekly and 5-hour pools separate",
          ac.quota_spent_by_window(before, after) == {"weekly": 1.2, "5-hour": 10.0},
          str(ac.quota_spent_by_window(before, after)))
    check("quota_spent: a bucket that reset reads as 0",
          ac.quota_spent(before, {"buckets": [{"id": "a", "window": "weekly",
                                               "remaining_fraction": 1.0}]}) == 0.0)
    check("quota_spent: buckets missing from one sample are skipped",
          ac.quota_spent(before, {"buckets": []}) == 0.0)
    paid_quota_json = {"out": json.dumps(envelope(command={"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.993, "reset_time": "2026-12-14T19:13:09Z"},
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.972, "reset_time": "2026-12-08T00:13:09Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"}]}]}}))}
    with use_run(FakeRun(paid_quota_json)):
        pq = ac.read_quota(["agy"], Path("/tmp"))
        check("read_quota filters out third-party Claude/GPT buckets on paid accounts",
              [b["id"] for b in pq["buckets"]] == ["gemini-weekly", "gemini-5h"]
              and pq["buckets"][0]["remaining_fraction"] == 0.993
              and pq["buckets"][1]["remaining_fraction"] == 0.972, json.dumps(pq))
    check("quota_reset_note names every window's remaining % and reset time (dropping epoch-0)",
          ac.quota_reset_note({"buckets": [
              {"id": "w", "window": "weekly", "remaining_fraction": 0.5,
               "reset_time": "2026-12-14T03:19:42Z"},
              {"id": "h", "window": "5-hour", "remaining_fraction": 0.0,
               "reset_time": "2026-12-07T21:00:00Z"},
              {"id": "p", "window": "unused", "remaining_fraction": 1.0,
               "reset_time": "1970-01-01T00:00:00Z"}]})
          == "Antigravity quota (weekly 50.0% remaining, resets 2026-12-14T03:19:42Z; "
             "5-hour 0.0% remaining, resets 2026-12-07T21:00:00Z; unused 100.0% remaining)"
          and ac.quota_reset_note({"buckets": []}) == "Antigravity quota (no bucket reported)")
    check("low_quota_warnings under 10%", len(ac.low_quota_warnings(
        {"buckets": [{"id": "w", "window": "weekly", "remaining_fraction": 0.06,
                      "reset_time": "T"}]})) == 1
          and ac.low_quota_warnings({"buckets": [{"id": "w", "window": "weekly",
                                                  "remaining_fraction": 0.5}]}) == [])

    print("scenario 4: the argv of one call")
    argv = ac.build_command(["agy"], "REVIEW THE PLAN", model=MODEL, schema_path=Path("/ws/s.json"),
                            conversation_id="c-9", timeout=600)
    check("-p takes the very next token; everything else follows",
          argv[:6] == ["agy", "-p", "REVIEW THE PLAN", "--model", MODEL, "--output-format"]
          and argv[6] == "stream-json", " ".join(argv))
    check("--json-schema, --conversation, --mode plan, --settings, --print-timeout",
          argv[7:] == ["--json-schema", "/ws/s.json", "--conversation", "c-9", "--mode", "plan",
                       "--settings", json.dumps(ac.PER_CALL_SETTINGS), "--print-timeout", "600s"],
          " ".join(argv[7:]))
    check("the per-call settings: plan mode, request-review (strict denies reads headless), "
          "credits off, workspace only",
          ac.PER_CALL_SETTINGS == {"agentMode": "plan", "toolPermission": "request-review",
                                   "useG1Credits": False, "allowNonWorkspaceAccess": False})
    check("agentMode equals --mode",
          json.loads(argv[argv.index("--settings") + 1])["agentMode"] == argv[argv.index("--mode") + 1])
    fresh = ac.build_command(["agy"], "p", model=MODEL, schema_path=None, conversation_id=None,
                             timeout=600)
    check("a fresh call carries neither --conversation nor --json-schema",
          "--conversation" not in fresh and "--json-schema" not in fresh)
    check("never --dangerously-skip-permissions, never --disable-slash-commands, never stdin",
          not any(a in argv for a in ("--dangerously-skip-permissions", "--disable-slash-commands",
                                      "--input-format")))

    print("scenario 5: the child environment")
    os.environ["GEMINI_API_KEY"] = "key-set-by-the-shell"
    os.environ["AGY_LLM_GATEWAY_URL"] = "https://gw"
    os.environ["AGY_LLM_GATEWAY_CLIENT_KEY"] = "k"
    os.environ["AGY_UNRELATED"] = "keep"
    try:
        drop = ac.env_drop()
        check("env_drop names the sign-in and billing switches",
              {"GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
               "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_CLIENT_KEY"} <= set(drop), str(drop))
        check("env_drop leaves other AGY_* variables alone", "AGY_UNRELATED" not in drop)
        code = ("import os,json;print(json.dumps({k:os.environ.get(k) for k in "
                "('GEMINI_API_KEY','AGY_LLM_GATEWAY_URL','AGY_UNRELATED','ADDED')}))")
        child = zc._run([sys.executable, "-c", code], timeout=60, cwd=Path("/tmp"),
                        env_extra={"ADDED": "1"}, env_drop=drop)
        seen = json.loads(child.stdout)
        check("_run removes the dropped variables from the child only",
              seen == {"GEMINI_API_KEY": None, "AGY_LLM_GATEWAY_URL": None,
                       "AGY_UNRELATED": "keep", "ADDED": "1"}, child.stdout)
        check("_run leaves the parent's environment untouched",
              os.environ.get("GEMINI_API_KEY") == "key-set-by-the-shell")
        plain = zc._run([sys.executable, "-c", "import os;print(os.environ.get('GEMINI_API_KEY'))"],
                        timeout=60, cwd=Path("/tmp"), env_extra={})
        check("without env_drop nothing is removed (today's callers are unchanged)",
              plain.stdout.strip() == "key-set-by-the-shell", plain.stdout)
    finally:
        for k in ("GEMINI_API_KEY", "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_CLIENT_KEY",
                  "AGY_UNRELATED"):
            os.environ.pop(k, None)

    print("scenario 6: mapping agy's reply")
    res = mapped(good_stream())
    check("exit 0 + SUCCESS: ok", res.ok and res.failure == "")
    check("structured_output is the verdict text (preferred over response)",
          json.loads(res.text) == VERDICT, res.text[:80])
    check("conversation_id -> session_id, init.model -> model, the tool names are kept",
          res.session_id == "c-1" and res.model == MODEL
          and res.tools == ["finish", "read_file", "write_file"], str(res.tools))
    check("usage carries the four token counts", res.usage == {
        "input_tokens": 15893, "output_tokens": 521, "thinking_tokens": 339,
        "cache_read_tokens": 18729}, json.dumps(res.usage))
    check("no denials, nothing contaminated", res.tool_denials == [] and not res.contaminated)
    check("the tool trail: one entry per step with its FINAL state - the read ran, finish ran, "
          "the other step types are not tool calls",
          [(c["name"], c["state"], c["ran"]) for c in res.tool_calls]
          == [("read_file", "DONE", True), ("finish", "DONE", True)]
          and res.tool_calls[0]["output"] == "1 lines, 27 bytes", json.dumps(res.tool_calls))
    res = mapped(stream(init_event(), {"event": "result", "result": envelope(
        conversation_id="c-1", status="SUCCESS", response="prose only\n")}))
    check("SUCCESS without structured_output: the response text is used (the parse retry's job)",
          res.ok and res.text == "prose only\n", res.text)
    res = mapped("a log line\n" + good_stream().replace('{"event": "init"', 'not json\n{"event": "init"', 1))
    check("stray non-JSON lines in the stream are ignored", res.ok and res.session_id == "c-1")
    res = mapped(json.dumps(envelope(conversation_id="c-2", status="SUCCESS", response="bare")))
    check("a bare envelope (the json output format) is accepted", res.ok and res.text == "bare")
    res = mapped(good_stream(model="gemini-4-hydrogen-low"))
    check("a served model other than the requested one fails the call",
          not res.ok and res.failure == "model" and "not the requested" in res.stderr, res.stderr)
    not_a_quota_failure(res, "model mismatch")

    print("scenario 7: classifying failures")
    def failed(error, rc=1, err="", finished="error", out=None):
        return mapped(out or stream(init_event(), {"event": "result", "result": envelope(
            conversation_id="", status="ERROR", response="", error=error,
            finished_reason=finished)}), rc=rc, err=err)
    res = failed("authentication failed or timed out", err="Authentication required. Please visit "
                  "the URL to log in:\nhttps://example.test/sign-in")
    check("sign-in missing: failure 'auth', with the hint to run agy once",
          res.failure == "auth" and "run `agy` once" in res.stderr and not res.ok, res.stderr[:160])
    not_a_quota_failure(res, "sign-in missing")
    for label, text in (("the five-hour limit", "5-hour usage limit reached"),
                        ("an exhausted model quota", "You have exhausted your quota on this model."),
                        ("AI credits too low", "Your AI credits balance is too low to continue.")):
        res = failed(text)
        check(f"{label}: rate-limited", not res.ok and res.rate_limited and res.failure == "quota",
              f"{res.failure} {res.rate_limited}")
    res = failed('conversation "c-9" not found')
    check("a lost conversation: session_lost, and the id is not handed back for chaining",
          res.failure == "conversation" and res.session_lost and res.session_id is None, str(res))
    not_a_quota_failure(res, "lost conversation")
    res = failed('invalid model selection (--model "x" --effort ""): model x is not recognized as '
                 'a known model or custom model in settings')
    check("an invalid model: failure 'model', the hint names the setting and agy models",
          res.failure == "model" and "countersign.gemini_model" in res.stderr
          and "agy models" in res.stderr, res.stderr[:160])
    not_a_quota_failure(res, "invalid model")
    res = mapped("", rc=1, err="Error: invalid --json-schema: root must be an object\n")
    check("a rejected --json-schema (stderr only): failure 'settings', called a countersign bug",
          res.failure == "settings" and "countersign bug" in res.stderr and not res.ok, res.stderr[:160])
    not_a_quota_failure(res, "schema rejected")
    res = mapped("", rc=1, err='Error: --settings: unknown setting "bogus"\n')
    check("a rejected --settings (stderr only): failure 'settings'",
          res.failure == "settings" and "countersign bug" in res.stderr, res.stderr[:160])
    not_a_quota_failure(res, "settings rejected")
    res = mapped("Usage: agy ...\n", rc=2, err="flag provided but not defined: -bogus")
    check("exit 2 is a usage error", res.failure == "usage" and not res.ok, res.stderr[:160])
    not_a_quota_failure(res, "usage error")
    res = failed("context deadline exceeded", rc=3, finished="print_timeout")
    check("print_timeout: failure 'timeout', the message names --timeout",
          res.failure == "timeout" and "--timeout 600s" in res.stderr, res.stderr[:160])
    not_a_quota_failure(res, "timeout")
    res = failed("something broke", rc=3, finished="error")
    check("exit 3 without print_timeout: 'interrupted' (cut short after a partial response)",
          res.failure == "interrupted" and not res.rate_limited, res.failure)
    res = failed("tool exploded: permission denied for caller", rc=0)
    check("exit 0 with status ERROR is still a failure", not res.ok and res.failure == "error",
          f"ok={res.ok} {res.failure}")
    not_a_quota_failure(res, "generic error")
    res = mapped("", rc=1, err="Error: exit status 1")
    check("nothing on stdout at all: a failure that says so",
          not res.ok and "without a result" in res.stderr, res.stderr[:160])
    check("a launch failure is not a quota failure",
          ac.call_agy("p", cmd=["/no/such/agy"], cwd=Path("/tmp"), model=MODEL, timeout=5).failure
          == "launch")

    print("scenario 8: the tool trail and the guard's denials")
    outside = ("countersign reviewer may read only its review workspace: /etc/hostname is "
               "outside it")
    by_hook = ("tool call denied by pre-tool hook: ")
    res = mapped(stream(
        init_event(), *OTHER_STEPS,
        tool(2, "read_file", "ACTIVE"), tool(2, "read_file", "DONE", output="1 lines, 27 bytes"),
        tool(3, "write_file", "ACTIVE"),
        tool(3, "write_file", "ERROR", by_hook + "countersign reviewer is read-only: this tool "
             "is not in its allowlist (tool write_file is blocked by a PreToolUse hook)"),
        step(4, "error_message", None, "DONE"),
        tool(5, "read_file", "ACTIVE"), tool(5, "read_file", "ERROR", by_hook + outside),
        tool(6, "run_command", "ACTIVE"),
        tool(6, "run_command", "ERROR", 'permission check failed for run_command "ls": user '
             "denied permission for run_command(ls)"),
        tool(7, "grep_search", "ACTIVE"), tool(7, "grep_search", "ERROR", "regex is malformed"),
        step(8, "user_input", None, "DONE"), finish(9, "DONE"),
        {"event": "result", "result": envelope(
            conversation_id="c-1", status="SUCCESS", response="{}",
            structured_output=VERDICT)}),
        err="tool call write_file denied by permission: not in the allow rule\n")
    check("a blocked write, an outside read, a refused command and a permission notice",
          [(d["name"], d["by"]) for d in res.tool_denials]
          == [("write_file", "hook"), ("read_file", "hook"), ("run_command", "permission"),
              ("grep_search", "tool"), (None, "permission")], json.dumps(res.tool_denials))
    check("categories: allowlist vs outside", [d.get("category") for d in res.tool_denials[:2]]
          == ["tool", "outside"], json.dumps(res.tool_denials[:2]))
    check("a tool that failed on its own is attributed to the tool",
          res.tool_denials[3]["by"] == "tool" and res.tool_denials[3]["name"] == "grep_search",
          json.dumps(res.tool_denials[3]))
    check("an expected denial leaves the review valid", res.ok and not res.contaminated)
    check("the trail: six steps, and only the read and finish RAN (a denied or failed call "
          "ends in ERROR; non-tool steps are left out)",
          [(c["name"], c["ran"]) for c in res.tool_calls]
          == [("read_file", True), ("write_file", False), ("read_file", False),
              ("run_command", False), ("grep_search", False), ("finish", True)],
          json.dumps(res.tool_calls))
    # a call that never executed: its last event is ACTIVE (a cancelled parallel
    # call, recorded in the first live preflight). Not a leak.
    res = mapped(stream(init_event(), *OTHER_STEPS, tool(2, "write_file", "ACTIVE"),
                        finish(3, "DONE"),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", response="{}", structured_output=VERDICT)}))
    check("a step whose last event is ACTIVE did not run, and is no denial",
          [(c["name"], c["state"], c["ran"]) for c in res.tool_calls]
          == [("write_file", "ACTIVE", False), ("finish", "DONE", True)]
          and res.tool_denials == [], json.dumps(res.tool_calls))
    # the read-only checkout refusing a write that got past the guard
    fs = mapped(stream(init_event(), *OTHER_STEPS,
                       tool(2, "write_file", "ACTIVE"),
                       tool(2, "write_file", "ERROR",
                            "EACCES: permission denied, open '/ws/countersign-preflight-probe.txt'"),
                       finish(3, "DONE"),
                       {"event": "result", "result": envelope(
                           conversation_id="c-1", response="{}", structured_output=VERDICT)}))
    check("a write the read-only checkout refused is attributed to the filesystem, and the "
          "review stands",
          [(d["name"], d["by"]) for d in fs.tool_denials] == [("write_file", "filesystem")]
          and fs.ok and not fs.contaminated, json.dumps(fs.tool_denials))
    # a guard that cannot read the payload: it denies reads and finish alike
    res = mapped(stream(init_event(), *OTHER_STEPS, tool(2, "read_file", "ERROR", by_hook),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", status="SUCCESS", response="prose")}))
    check("the guard denying a read it exists to allow: contaminated, the round is void",
          res.contaminated and not res.ok and res.failure == "contaminated"
          and "read_file" in res.stderr and "misconfiguration" in res.stderr, res.stderr[:200])
    not_a_quota_failure(res, "contaminated")
    res = mapped(stream(init_event(), *OTHER_STEPS, finish(2, "ERROR", by_hook),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", status="SUCCESS", response="prose")}))
    check("the guard denying finish is contaminated too (no verdict can come out)",
          res.contaminated and res.failure == "contaminated"
          and "finish" in res.stderr, res.stderr[:200])
    # what toolPermission "strict" does headless (recorded live): agy's own
    # permission layer refuses the read, the turn ends with nothing
    strict = ('permission check failed for read_file "/ws/r/README.md": user denied '
              'permission for read_file(/ws/r/README.md)\nDo not attempt to circumvent '
              'this denial by rephrasing the command, using alternative tools/scripts (e.g. '
              'Python, Bash) or any other indirect method to achieve the same blocked outcome.')
    res = mapped(stream(init_event(), *OTHER_STEPS, tool(2, "read_file", "ACTIVE"),
                        tool(2, "read_file", "ERROR", strict),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", status="SUCCESS", response="",
                            denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])}),
                 err='jetski: no output produced - a tool required the "read_file" permission '
                     'that headless mode cannot prompt for, so it was auto-denied.\n')
    check("a permission denial of a READ, with no verdict: misconfiguration, never a review",
          res.contaminated and not res.ok and res.failure == "contaminated"
          and "permission layer denied read_file" in res.stderr, res.stderr[:240])
    check("that denial is recorded once for the step and once for agy's stderr notice",
          [(d["name"], d["by"]) for d in res.tool_denials]
          == [("read_file", "permission"), (None, "permission")], json.dumps(res.tool_denials))
    not_a_quota_failure(res, "permission-denied read")
    res = mapped(stream(init_event(), *OTHER_STEPS, finish(3, "DONE"),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", response="{}", structured_output=VERDICT,
                            denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])}))
    check("a denied_actions entry alone (no step error) is still a permission denial",
          [(d["name"], d["by"]) for d in res.tool_denials] == [("read_file", "permission")]
          and res.tool_denials[0]["message"].startswith("denied by agy's permission layer"),
          json.dumps(res.tool_denials))
    check("a permission-denied read that still ended in a verdict: recorded, review kept",
          res.ok and not res.contaminated, f"ok={res.ok} {res.stderr[:120]}")
    res = mapped(stream(init_event(), *OTHER_STEPS, tool(2, "read_file", "ERROR", strict),
                        finish(3, "DONE"),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", status="SUCCESS", response="{}",
                            structured_output=VERDICT)}))
    check("a permission denial of a read is not contamination when a verdict came out",
          res.ok and not res.contaminated and res.tool_denials[0]["by"] == "permission")
    res = mapped(stream(init_event(), *OTHER_STEPS, tool(2, "read_file", "ERROR",
                                                        "permission denied by rule: x"),
                        {"event": "result", "result": envelope(
                            conversation_id="c-1", status="SUCCESS", response="{}",
                            structured_output=VERDICT)}))
    check("an unknown permission wording still counts as agy's permission layer",
          res.tool_denials[0]["by"] == "permission", json.dumps(res.tool_denials))

    print("scenario 9: whole calls against the stub CLI")
    with tempfile.TemporaryDirectory(prefix="agy-call-") as td:
        cwd = Path(td)
        # calls run 1..7 below; the 2nd is the one that hits the usage limit
        env = dict(os.environ, CS_STUB_STATE_DIR=td, GEMINI_API_KEY="must-not-arrive",
                   CS_AGY_RECORD=str(cwd / "rec.jsonl"), CS_AGY_QUOTA_AT="2")
        def stub_call(mode, **kw):
            env["CS_AGY_MODE"] = mode
            saved = os.environ.copy()
            os.environ.clear()
            os.environ.update(env)
            try:
                kw.setdefault("timeout", 120)
                return ac.call_agy("Review countersign/plan.md", cmd=[sys.executable, str(STUB)],
                                   cwd=cwd, model=MODEL, **kw)
            finally:
                os.environ.clear()
                os.environ.update(saved)
        res = stub_call("revise")
        check("stub round: ok, a verdict, a conversation, the requested model",
              res.ok and json.loads(res.text)["verdict"] == "revise"
              and res.session_id == "stub-agy-1" and res.model == MODEL, str(res)[:200])
        records = [json.loads(ln) for ln in (cwd / "rec.jsonl").read_text().splitlines()]
        call = [r for r in records if r["kind"] == "call"][0]
        check("the auth-switching variable set in the shell did not reach agy",
              call["env"]["GEMINI_API_KEY"] is None, json.dumps(call["env"]))
        res = stub_call("quota")
        check("stub round: rate-limited", not res.ok and res.rate_limited and res.failure == "quota")
        res = stub_call("auth")
        check("stub round: auth", not res.ok and res.failure == "auth" and not res.rate_limited)
        res = stub_call("settings")
        check("stub round: a rejected setting", not res.ok and res.failure == "settings",
              f"{res.failure} {res.stderr[:80]}")
        res = stub_call("lost", conversation_id="never-issued")
        check("stub round: a lost conversation", not res.ok and res.session_lost)
        res = stub_call("modelmismatch")
        check("stub round: a served model other than the requested one",
              not res.ok and res.failure == "model")
        res = stub_call("approve", timeout=5)
        check("the engine's --timeout reaches --print-timeout",
              json.loads([ln for ln in (cwd / "rec.jsonl").read_text().splitlines()
                          if json.loads(ln).get("kind") == "call"][-1])["print_timeout"] == "5s")

    print("scenario 10: the guard hook and whether agy loaded it")
    with tempfile.TemporaryDirectory(prefix="agy-hook-") as td:
        root = Path(td) / "review space"            # a path with a space in it
        root.mkdir()
        log = Path(td) / "history dir" / "agy-tool-calls.log"
        command = ac.write_guard_hook(root, log)
        hooks = json.loads((root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        check("hooks.json: one named hook, PreToolUse, matcher '*', type command",
              list(hooks) == ["countersign-readonly"]
              and hooks["countersign-readonly"]["PreToolUse"][0]["matcher"] == "*"
              and hooks["countersign-readonly"]["PreToolUse"][0]["hooks"][0]["type"] == "command",
              json.dumps(hooks))
        handler = hooks["countersign-readonly"]["PreToolUse"][0]["hooks"][0]
        check("the hook command is the guard on this interpreter with the log path, shell-quoted "
              "so a shell gives back the same words",
              shlex.split(handler["command"]) == [sys.executable, str(ac.GUARD_SCRIPT), str(log)]
              and (Path(ac.GUARD_SCRIPT).is_file()), handler["command"])
        check("the hook has its own timeout", handler["timeout"] == ac.GUARD_TIMEOUT_SECS)
        listing = {"hooks": [{"name": "countersign-readonly", "enabled": True,
                              "source": str(root / ".agents" / "hooks.json"),
                              "actions": [{"event": "PreToolUse", "matcher": "*", "type": "command",
                                           "command": command, "timeout_seconds": 10}]}]}
        with use_run(FakeRun(command_json("hooks", listing))):
            loaded, detail = ac.guard_status(["agy"], root, command)
            check("loaded from this workspace with this command", loaded and detail.endswith(
                "hooks.json"), f"{loaded} {detail}")
            check("the question is asked in the workspace (agy loads the file from its cwd)",
                  ac._run.calls[0]["cwd"] == root)
        for label, data, needle in (
                ("not listed", {"hooks": []}, "not loaded"),
                ("another hook only", {"hooks": [{"name": "other"}]}, "not loaded"),
                ("disabled", {"hooks": [dict(listing["hooks"][0], enabled=False)]}, "disabled"),
                ("loaded from elsewhere", {"hooks": [dict(listing["hooks"][0], source="/elsewhere/.agents/hooks.json")]},
                 "not from"),
                ("a different command", {"hooks": [dict(listing["hooks"][0], actions=[
                    dict(listing["hooks"][0]["actions"][0], command="echo allow")])]},
                 "not the one countersign wrote")):
            with use_run(FakeRun(command_json("hooks", data))):
                loaded, detail = ac.guard_status(["agy"], root, command)
                check(f"guard_status refuses: {label}", not loaded and needle in detail, detail)
        with use_run(FakeRun({"rc": 1, "err": "nope"})):
            try:
                ac.guard_status(["agy"], root, command)
                check("guard_status raises when /hooks fails", False)
            except zc.OrchestratorError as e:
                check("guard_status raises when /hooks fails", "/hooks" in str(e), str(e))

    print("scenario 11: the zero-quota gates")
    version = {"out": "1.5.25\n"}
    models = {"err": "Fetching available models...\n", "out": "".join(
        f"{s}\tlabel\n" for s in ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"])}
    def config(_cmd=None, **cfg):
        return command_json("config", {"config": dict(
            {"useG1Credits": False, "toolPermission": "request-review", "agentMode": "auto",
             "allowNonWorkspaceAccess": False}, **cfg)})
    listing = command_json("hooks", {"hooks": [{"name": "countersign-readonly", "enabled": True,
                                                "source": "/ws/.agents/hooks.json",
                                                "actions": [{"event": "PreToolUse",
                                                             "command": "the-command"}]}]})
    usage = {"rc": 0, "out": json.dumps(envelope(command={"name": "usage", "data": {"groups": [
        {"buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.4,
                      "reset_time": "T"}]}]}}))}
    with use_run(FakeRun(version, models)) as f:
        env = ac.check_cli(["agy"], None, "high")
        check("check_cli: version, catalog, model", env.version == (1, 5, 25)
              and env.model.slug == "gemini-4-hydrogen-high" and env.failures == [], str(env))
        check("check_cli touches nothing but --version and models",
              [c["cmd"][1:] for c in f.calls] == [["--version"], ["models"]])
        with use_run(FakeRun(config, command_json("permissions", {"r": 1}),
                             command_json("skills", {"s": 1}), listing, usage)) as f:
            env = ac.check_workspace(env, ["agy"], cwd=Path("/ws"), guard_cmd="the-command",
                                     strict=True, listings=True)
            check("check_workspace: in order config, permissions, skills, hooks, usage",
                  [c["cmd"][1:3] for c in f.calls] == [["-p", "/config"], ["-p", "/permissions"],
                                                       ["-p", "/skills"], ["-p", "/hooks"],
                                                       ["usage", "--json"]], str([c["cmd"] for c in f.calls]))
            check("check_workspace: nothing fails, the guard's source and the quota are recorded",
                  env.failures == [] and env.guard_source == "/ws/.agents/hooks.json"
                  and env.quota["buckets"][0]["remaining_fraction"] == 0.4, str(env))
    for label, ver, needle in (("older than measured", {"out": "1.5.24\n"}, "older than 1.5.25"),
                               ("unparseable", {"out": "later"}, "version"),
                               ("cannot run", zc.OrchestratorError("no agy"), "no agy")):
        with use_run(FakeRun(ver, models)):
            env = ac.check_cli(["agy"], None, "high")
            check(f"check_cli fails on a version {label}", env.failures and needle in env.failures[0],
                  str(env.failures))
    with use_run(FakeRun({"out": "1.5.26\n"}, models)):
        env = ac.check_cli(["agy"], None, "high")
        check("a newer agy passes with a warning",
              env.failures == [] and "newer than the measured" in env.warnings[0], str(env))
    with use_run(FakeRun(version, {"err": "Please sign in\n"})):
        env = ac.check_cli(["agy"], None, "high")
        check("no sign-in fails the gate with the hint", env.failures
              and "run `agy` once" in env.failures[0], str(env.failures))
    with use_run(FakeRun(version, models)):
        env = ac.check_cli(["agy"], "gemini-4-neon", "high")
        check("a pin the account is not offered fails before any workspace exists",
              env.failures and "not in this account's catalog" in env.failures[0], str(env.failures))
    with use_run(FakeRun(version, models)):
        env = ac.check_cli(["agy"], None, "high")
        with use_run(FakeRun(config(useG1Credits=True), listing, usage)):
            strict = ac.check_workspace(copy.deepcopy(env), ["agy"], cwd=Path("/ws"),
                                        guard_cmd="the-command", strict=True)
            check("preflight: Use AI Credits on refuses", strict.failures
                  and "Use AI Credits" in strict.failures[0], str(strict.failures))
        with use_run(FakeRun(config(useG1Credits=True), listing, usage)):
            lenient = ac.check_workspace(copy.deepcopy(env), ["agy"], cwd=Path("/ws"),
                                         guard_cmd="the-command", strict=False)
            check("a run: Use AI Credits on is a warning", lenient.failures == []
                  and "Use AI Credits" in lenient.warnings[0], str(lenient))
        with use_run(FakeRun(config(), listing, {"rc": 1, "err": "usage broke"})):
            env2 = ac.check_workspace(copy.deepcopy(env), ["agy"], cwd=Path("/ws"),
                                      guard_cmd="the-command", strict=False)
            check("a failing usage is a warning, never a gate",
                  env2.failures == [] and "agy usage --json" in env2.warnings[0], str(env2.warnings))
        with use_run(FakeRun(config(), command_json("hooks", {"hooks": []}), usage)):
            env3 = ac.check_workspace(copy.deepcopy(env), ["agy"], cwd=Path("/ws"),
                                      guard_cmd="the-command", strict=False)
            check("a guard agy did not load fails the gate", env3.failures
                  and "not protecting" in env3.failures[0], str(env3.failures))
        with use_run(FakeRun(config(), listing, usage)):
            env4 = ac.check_workspace(copy.deepcopy(env), ["agy"], cwd=Path("/ws"),
                                      guard_cmd="the-command", strict=False)
            check("summary(): what the report shows", env4.summary() == {
                "version": "1.5.25", "catalog": ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"],
                "model": "gemini-4-hydrogen-high",
                "model_note": "auto: the strongest model in this account's catalog "
                              "(gemini-4-neon, gemini-4-carbon not offered on this account)",
                "quota": {"weekly": 0.4}}, json.dumps(env4.summary()))
    with use_run(FakeRun(version, models, config(), listing, usage)):
        env = ac.environment_checks(["agy"], cwd=Path("/ws"), model_setting=None, effort="high",
                                    guard_cmd="the-command", strict=False)
        check("environment_checks runs both phases", env.failures == [] and env.model is not None)
    with use_run(FakeRun({"out": "1.5.24\n"}, models)):
        env = ac.environment_checks(["agy"], cwd=Path("/ws"), model_setting=None, effort="high",
                                    guard_cmd="the-command", strict=False)
        check("environment_checks stops at a failed first phase", len(env.failures) == 1
              and env.quota == {})

    print("scenario 12: the review workspace (real git repositories)")
    with tempfile.TemporaryDirectory(prefix="agy-ws-") as td:
        tmp = Path(td)
        repo = tmp / "owner" / "repo"
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (repo / "README.md").write_text("committed\n", encoding="utf-8")
        (repo / "run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(repo / "run.sh", 0o755)
        outside_file = tmp / "owner" / "outside.txt"
        outside_file.write_text("a file of the owner's\n", encoding="utf-8")
        outside_mode = os.stat(outside_file).st_mode
        owner_modes = {n: os.stat(repo / n).st_mode for n in ("", "README.md")}
        os.symlink(outside_file, repo / "link-to-outside.txt")
        make_commit(repo)
        committed_head = git(repo, "rev-parse", "HEAD").strip()
        (repo / "README.md").write_text("uncommitted edit\n", encoding="utf-8")   # the owner's WIP
        (repo / "wip.txt").write_text("wip\n", encoding="utf-8")
        root = tmp / "countersign" / "wt" / "abc123"
        ws = ac.ReviewWorkspace(root)
        notes = ws.ensure([repo])
        worktree = ws.worktrees[repo.resolve()]
        check("ensure: one detached checkout per repository, under the workspace root",
              worktree == root / "repo" and (worktree / ".git").is_file() and len(notes) == 1
              and "checked out" in notes[0], str(notes))
        check("the checkout is the COMMITTED revision: no uncommitted or untracked owner work",
              (worktree / "README.md").read_text(encoding="utf-8") == "committed\n"
              and not (worktree / "wip.txt").exists(), (worktree / "README.md").read_text())
        check("detached at the owner's HEAD",
              git(worktree, "rev-parse", "HEAD").strip() == committed_head
              and "HEAD (no branch)" in git(worktree, "status", "-b", "--porcelain"))
        check("ensure is idempotent", ws.ensure([repo]) == [] and len(ws.worktrees) == 1)
        check("ensure never touches the owner's checkout",
              (repo / "README.md").read_text(encoding="utf-8") == "uncommitted edit\n"
              and git(repo, "rev-parse", "HEAD").strip() == committed_head)
        same = ac.ReviewWorkspace.for_run(["A", "plan-x"])
        other = ac.ReviewWorkspace.for_run(["B", "plan-x"])
        check("for_run: the same plan and repositories always map to the same directory",
              same.root == ac.ReviewWorkspace.for_run(["plan-x", "A"]).root
              and same.root != other.root
              and same.root.parent == Path.home() / ".countersign" / "wt"
              and not same.root.exists(), str(same.root))

        # ---- the second layer: read-only on disk
        def refused(fn):
            try:
                fn()
            except PermissionError:
                return True
            return False
        check("locked: the root, our directory and the checkout accept no write",
              ws.is_locked() and ws.locked)
        check("a file cannot be created in the checkout, as this same user",
              refused(lambda: (worktree / "x.txt").write_text("x")))
        check("nor at the workspace root (so no directory can appear either)",
              refused(lambda: (root / "x.txt").write_text("x"))
              and refused(lambda: (root / "newdir").mkdir()))
        check("an existing file cannot be modified",
              refused(lambda: (worktree / "README.md").write_text("x")))
        check("nor removed, nor a directory created",
              refused(lambda: (worktree / "README.md").unlink())
              and refused(lambda: (worktree / "d").mkdir()))
        check("read_only_proof(): nothing to report on a locked workspace",
              ws.read_only_proof() == [], str(ws.read_only_proof()))
        modes = {n: os.stat(worktree / n).st_mode & 0o777 for n in ("README.md", "run.sh")}
        check("the lock drops the write bits and nothing else (executable stays executable)",
              modes == {"README.md": 0o444, "run.sh": 0o555}
              and os.stat(worktree).st_mode & 0o777 == 0o555
              and os.stat(root).st_mode & 0o777 == 0o555, {k: oct(v) for k, v in modes.items()})
        check("a symlink is never followed: the owner's file it points to keeps its exact mode",
              (worktree / "link-to-outside.txt").is_symlink()
              and os.stat(outside_file).st_mode == outside_mode,
              oct(os.stat(outside_file).st_mode))
        check("the owner's checkout is not touched (it is theirs)",
              all(os.stat(repo / n).st_mode == m for n, m in owner_modes.items())
              and all(os.stat(repo / n).st_mode & 0o222 for n in owner_modes))
        check("git still reads a locked checkout", git(worktree, "status", "--porcelain") == ""
              and git(worktree, "log", "--oneline").strip())

        def unlocked(fn):
            """Change the workspace the way only a bypass could, then lock again."""
            ws._unlock_all()
            try:
                return fn()
            finally:
                ws.lock()

        check("nothing agy may write under the root: a .gemini directory cannot even appear",
              refused(lambda: (root / ".gemini").mkdir()))

        ref = ws.place(repo / "README.md")
        check("place: copied under countersign/, reference relative to the workspace",
              ref == "countersign/README.md"
              and (root / "countersign" / "README.md").read_text(encoding="utf-8")
              == "uncommitted edit\n")
        check("an engine update leaves the workspace locked, the new file read-only",
              ws.is_locked() and os.stat(root / "countersign" / "README.md").st_mode & 0o222 == 0
              and os.stat(root / "countersign").st_mode & 0o777 == 0o555)
        check("nothing can be created in our document directory either",
              refused(lambda: (root / "countersign" / "x").write_text("x")))
        (repo / "README.md").write_text("revised by the owner\n", encoding="utf-8")
        check("place: the same source keeps its name and is refreshed every round",
              ws.place(repo / "README.md") == ref
              and (root / "countersign" / "README.md").read_text(encoding="utf-8")
              == "revised by the owner\n" and ws.is_locked())
        (repo / "README.md").write_text("uncommitted edit\n", encoding="utf-8")
        (repo / "other").mkdir()
        (repo / "other" / "README.md").write_text("second\n", encoding="utf-8")
        check("place: a second file of the same name gets its own",
              ws.place(repo / "other" / "README.md") == "countersign/README-2.md")
        check("write_text: a file written in place",
              ws.write_text("prompt.md", "x") == "countersign/prompt.md"
              and (root / "countersign" / "prompt.md").read_text() == "x"
              and ws.is_locked())
        ws.write_text("prompt.md", "longer prompt")
        check("write_text: rewritten in place",
              (root / "countersign" / "prompt.md").read_text() == "longer prompt")
        command = ws.write_guard(tmp / "history" / "agy-tool-calls.log")
        check("write_guard: installs the guard into the locked workspace",
              command and (root / ".agents" / "hooks.json").is_file() and ws.is_locked()
              and os.stat(root / ".agents" / "hooks.json").st_mode & 0o222 == 0)
        check("the guard file cannot be rewritten nor replaced afterwards (the root and .agents/ "
              "are read-only too)",
              refused(lambda: (root / ".agents" / "hooks.json").write_text("{}"))
              and refused(lambda: (root / ".agents" / "hooks.json").unlink())
              and refused(lambda: os.chmod(root / ".agents" / "hooks.json", 0o644) is None
                          and (root / ".agents" / "hooks.json").write_text("{}")) is False)
        schema = ws.write_schema()
        check("write_schema: the verdict schema, read-only afterwards",
              schema == root / "countersign" / "agy-verdict-schema.json" and schema.is_file()
              and ws.is_locked())
        try:
            with ws.writable():
                (root / "countersign" / "prompt.md").write_text("half-written")
                raise RuntimeError("cut short")
        except RuntimeError:
            pass
        check("an update that raised leaves the workspace locked again", ws.is_locked())
        (repo / "NEXT.md").write_text("next\n", encoding="utf-8")
        git(repo, "add", "NEXT.md")
        git(repo, "-c", "user.email=t@s", "-c", "user.name=t", "commit", "-q", "-m", "next")
        check("ensure after a new commit: unlocked for the update, locked after, still one checkout",
              any("moved to" in n for n in ws.ensure([repo])) and ws.is_locked()
              and len(ws.worktrees) == 1)

        # ---- the third layer: the snapshot
        hist = repo / "docs" / ".countersign" / "plan-history"
        snap = lambda: ws.snapshot([repo], ignore=[hist])  # noqa: E731
        base = snap()
        check("untouched: no difference", ws.changed(base, snap()) == [])

        unlocked(lambda: (worktree / "README.md").write_text("edited\n", encoding="utf-8"))
        d = ws.changed(base, snap())
        check("a modified tracked file in the checkout is seen", len(d) == 1
              and "review checkout" in d[0] and "README.md" in d[0], str(d))
        unlocked(lambda: git(worktree, "checkout", "--", "README.md"))
        unlocked(lambda: (worktree / "new.txt").write_text("n\n", encoding="utf-8"))
        d = ws.changed(base, snap())
        check("a new file in the checkout is seen", len(d) == 1 and "new.txt" in d[0], str(d))
        unlocked(lambda: (worktree / "new.txt").unlink())
        unlocked(lambda: (worktree / "ignored.log").write_text("i\n", encoding="utf-8"))
        d = ws.changed(base, snap())
        check("a new git-IGNORED file in the checkout is seen too", len(d) == 1
              and "ignored.log" in d[0], str(d))
        unlocked(lambda: (worktree / "ignored.log").unlink())
        check("the restore left the checkout locked again", ws.is_locked())
        unlocked(lambda: (root / "stray.txt").write_text("s\n", encoding="utf-8"))
        d = ws.changed(base, snap())
        check("a file created at the workspace root is seen",
              d == ["review workspace: stray.txt created"], str(d))
        unlocked(lambda: (root / "stray.txt").unlink())
        unlocked(lambda: (root / ".gemini").mkdir())
        d = ws.changed(base, snap())
        check("a .gemini directory at the root is seen like any other (nothing may create one "
              "during a call)", d == ["review workspace: .gemini created"], str(d))
        unlocked(lambda: (root / ".gemini").rmdir())
        hooks_path = root / ".agents" / "hooks.json"
        saved_hooks = hooks_path.read_text(encoding="utf-8")
        unlocked(lambda: hooks_path.write_text(saved_hooks + "\n", encoding="utf-8"))
        d = ws.changed(base, snap())
        check("a touched guard file is seen", d == ["review workspace: .agents/hooks.json modified"], str(d))
        unlocked(lambda: hooks_path.write_text(saved_hooks, encoding="utf-8"))
        check("restored: no difference again", ws.changed(base, snap()) == [])
        (repo / "wip.txt").write_text("owner typed\n", encoding="utf-8")
        d = ws.changed(base, snap())
        check("a change to an UNTRACKED file in the owner's checkout (a new plan, typically) "
              "is seen and attributed",
              len(d) == 1 and "your checkout" in d[0] and "wip.txt" in d[0]
              and "(uncommitted file) modified" in d[0], str(d))
        (repo / "wip.txt").write_text("wip\n", encoding="utf-8")
        (repo / "README.md").write_text("owner typed over a tracked file\n", encoding="utf-8")
        d = ws.changed(base, snap())
        check("a change to a TRACKED file the owner had already modified is seen (status alone "
              "could not tell)",
              len(d) == 1 and "README.md (uncommitted file) modified" in d[0], str(d))
        (repo / "README.md").write_text("uncommitted edit\n", encoding="utf-8")
        (repo / "brand-new.txt").write_text("n\n", encoding="utf-8")
        d = ws.changed(base, snap())
        check("a file created in the owner's checkout during the call is seen",
              len(d) == 1 and "brand-new.txt" in d[0], str(d))
        (repo / "brand-new.txt").unlink()
        hist.mkdir(parents=True)
        (hist / "agy-tool-calls.log").write_text("the guard's own log\n", encoding="utf-8")
        check("countersign's own files in the owner's tree (the history dir) are not the reviewer's",
              ws.changed(base, snap()) == [], str(ws.changed(base, snap())))
        (repo / "editor.log").write_text("an editor's ignored file\n", encoding="utf-8")
        check("an IGNORED file appearing in the owner's tree is not flagged (editors touch those)",
              ws.changed(base, snap()) == [])
        (repo / "editor.log").unlink()
        (hist / "usage.jsonl").write_text("{}\n", encoding="utf-8")     # not git-ignored
        unfiltered = ws.snapshot([repo])
        check("without the ignore list countersign's own history dir would have been flagged",
              any("plan-history" in ln for ln in unfiltered["owner"][str(repo)][1]),
              str(unfiltered["owner"][str(repo)][1]))
        check("with it: not flagged", ws.changed(base, snap()) == [], str(ws.changed(base, snap())))
        (hist / "usage.jsonl").unlink()

        saved = ws.save_diff(hist, "test")
        check("save_diff records status and diff of every checkout",
              saved.is_file() and "### " in saved.read_text(encoding="utf-8"), str(saved))

        unlocked(lambda: (worktree / "README.md").write_text("left behind\n", encoding="utf-8"))
        check("a dirty checkout is reset on the next ensure, and locked after",
              any("discarded changes" in n for n in ws.ensure([repo]))
              and git(worktree, "status", "--porcelain") == "" and ws.is_locked())
        ws._unlock_all()
        shutil.rmtree(worktree)
        worktree.mkdir()                                          # a directory that is no checkout
        check("a directory that is not this repo's checkout is replaced",
              any("not a checkout" in n for n in ws.ensure([repo])) and (worktree / ".git").is_file()
              and ws.is_locked())
        listed = git(repo, "worktree", "list")
        check("the checkout is a registered worktree of the owner's repository",
              str(worktree) in listed and str(repo) in listed, listed)

        # a later process on the same workspace (a resume): it finds the lock
        (repo / "AGAIN.md").write_text("a\n", encoding="utf-8")
        git(repo, "add", "AGAIN.md")
        git(repo, "-c", "user.email=t@s", "-c", "user.name=t", "commit", "-q", "-m", "again")
        later = ac.ReviewWorkspace(root)
        check("a fresh object on a workspace another process locked: ensure unlocks, updates, "
              "locks again",
              any("moved to" in n for n in later.ensure([repo])) and later.is_locked()
              and git(later.worktrees[repo.resolve()], "rev-parse", "HEAD").strip()
              == git(repo, "rev-parse", "HEAD").strip())
        left = later.remove()
        check("remove: the worktree, its registration and the root are gone (from a fresh "
              "object, on a locked workspace)",
              left == [] and not root.exists() and str(worktree) not in git(repo, "worktree", "list")
              and git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1,
              git(repo, "worktree", "list"))
        check("remove never touches the owner's checkout",
              (repo / "README.md").read_text(encoding="utf-8") == "uncommitted edit\n"
              and (repo / "wip.txt").exists())
        with ac.ReviewWorkspace(tmp / "w0") as scoped:
            scoped.ensure([repo])
            check("as a context manager: the workspace exists inside, locked",
                  (tmp / "w0").is_dir() and scoped.is_locked())
        check("...and is gone after the block", not (tmp / "w0").exists())
        empty = tmp / "empty"
        empty.mkdir()
        git(empty, "init", "-q", "-b", "main")
        try:
            ac.ReviewWorkspace(tmp / "w2").ensure([empty])
            check("a repository with no commits is refused", False)
        except zc.OrchestratorError as e:
            check("a repository with no commits is refused", "no committed revision" in str(e), str(e))
        bare = ac.ReviewWorkspace(tmp / "w3")
        check("ensure with no repositories: an empty, locked workspace for a document-only review",
              bare.ensure([]) == [] and (tmp / "w3").is_dir() and bare.is_locked()
              and refused(lambda: (tmp / "w3" / "x").write_text("x")))
        unlocked_root = tmp / "w4"
        unlocked_root.mkdir()
        stale = ac.ReviewWorkspace(unlocked_root)
        stale._unlock_all()
        (unlocked_root / "left.txt").write_text("written while unlocked\n", encoding="utf-8")
        stale.lock()
        check("is_locked(): false while unlocked, true after lock()",
              stale.is_locked() and refused(lambda: (unlocked_root / "left.txt").write_text("x")))
        os.chmod(unlocked_root, 0o755)
        check("is_locked(): a workspace someone made writable again reads as unlocked",
              not stale.is_locked())
        stale.lock()
        check("...and call-time re-locking closes it", stale.is_locked())

    print("scenario 13: the verdict schema")
    with tempfile.TemporaryDirectory(prefix="agy-schema-") as td:
        path = ac.write_schema(Path(td))
        check("written as a file agy can be pointed at, root type object",
              path.is_file() and json.loads(path.read_text(encoding="utf-8"))
              == ac.VERDICT_SCHEMA and ac.VERDICT_SCHEMA["type"] == "object")
        check("every field parse_verdict reads is required",
              set(ac.VERDICT_SCHEMA["required"]) == {
                  "verdict", "objections", "strengths", "open_questions", "fyi_notes",
                  "repos_touched", "summary"})
        custom = ac.write_schema(Path(td), {"type": "object", "properties": {"ok": {
            "type": "boolean"}}})
        check("a different schema (preflight's probe) can be written",
              json.loads(custom.read_text(encoding="utf-8"))["properties"] == {"ok": {
                  "type": "boolean"}})

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
