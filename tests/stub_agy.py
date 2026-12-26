#!/usr/bin/env python3
"""Stub Antigravity CLI (agy) for the engine's Gemini-reviewer tests.

Zero quota, zero network. Invoked by the engine through --agy-cli <this .py>
(the engine runs a .py CLI on its own interpreter). It speaks just enough of
agy 1.5.25's print-mode surface for the adapter in scripts/agy_client.py:

  --version                      CS_AGY_VERSION (default 1.5.25)
  models                         CS_AGY_CATALOG, else the Free-tier list
                                 (Gemini 4 Hydrogen at 4 efforts)
  usage --json                   one weekly bucket (plus a five-hour one with
                                 CS_AGY_QUOTA_FIVEHOUR=1); every model call
                                 costs CS_AGY_QUOTA_COST points (default 1.25)
                                 of it, kept in CS_AGY_QUOTA_FILE
  -p /config --output-format json   effective settings; CS_AGY_CREDITS=true
                                 switches "Use AI Credits" on
  -p /hooks ...                  what .agents/hooks.json in the CWD defines -
                                 i.e. the guard the engine really wrote -
                                 unless CS_AGY_HOOKS_MISSING=1 hides it
  -p /permissions, -p /skills    sample listings
  -p <prompt> --output-format stream-json   one review round, event for event
                                 as the real CLI streams it (recorded live on
                                 1.5.25): init, a user_input step, an
                                 agent_response step, per tool call an ACTIVE
                                 step_update and then DONE (with the tool's
                                 output) or ERROR, an error_message step
                                 after a denial, the answer as text_delta
                                 events, a finish step, and a result event
                                 carrying the verdict as structured_output

Every simulated tool call (reads, writes, `finish`) goes through the REAL
guard: the stub reads the hook command out of the CWD's .agents/hooks.json,
pipes it a payload and obeys the decision - so both halves of "read-only" are
tested against the hook the engine actually installed, not against a mock:
that it lets reads and `finish` through, and that it blocks the rest. A tool
the guard lets through then does its work for real, so the OTHER layer is
tested the same way: a write into a review workspace the engine made
read-only on disk fails with EACCES, as the real tool's would.

CS_AGY_MODE scripts a round:
  revise (default) : call 1 returns verdict revise (blocking + minor), later
                     calls approve.
  approve          : always approve.        openq: call 1 asks a human question
  nostructured     : call 1 succeeds with PROSE (no structured_output), later
                     calls carry the verdict - the parse-retry path
  quota            : call 1 hits the usage limit (exit 1); later calls work.
                     CS_AGY_QUOTA_AT=2,3 does the same for those call numbers
                     in any mode, so a limit can land mid-loop
  auth             : every call fails like a missing sign-in
  lost             : a --conversation id the stub never issued is "not found"
  write            : attempts a file write through the guard (denied: the
                     review still completes)
  permread         : agy's own permission layer refuses the read - what
                     "strict" does in headless mode (denied_actions in the
                     result, an empty answer, no finish): a misconfiguration,
                     never a review
  edit             : changes a review worktree BEHIND both layers (chmod, as
                     a reviewer with a shell would): only the snapshot check
                     is left, and the engine must void the round
  outside          : attempts to read /etc/hostname through the guard (denied)
  modelmismatch    : reports a model other than the one requested
  settings         : rejects --settings on stderr with exit 1, no envelope
  hang             : never answers (the SIGTERM-unwind test)

CS_AGY_HOOKS_DENY_ALL=1 makes every simulated tool call run into a hook that
answers nothing (in agy an empty decision is a deny): the misconfiguration
case, where even reads and `finish` are blocked.

Every invocation is appended to CS_AGY_RECORD (JSON lines): the argv with the
prompt shortened, the CWD, the model, the conversation id, the parsed
--settings, and which environment variables were present.
"""
import errno
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FREE_CATALOG = [f"gemini-4-hydrogen-{e}" for e in ("high", "xhigh", "medium", "low")]
PRO_CATALOG = ["gemini-4-neon-high", "gemini-4-carbon-high"] + FREE_CATALOG
# init.tools exactly as agy 1.5.25 lists them (recorded live). Note that the
# read tools are named view_file / write_to_file here while the model's calls
# say read_file / write_file: both namings are real.
TOOLS = sorted([
    "ask_custom_permission", "ask_permission", "ask_question",
    "browser_click_element", "browser_drag_pixel_to_pixel", "browser_get_dom",
    "browser_get_network_request", "browser_input", "browser_list_network_requests",
    "browser_mouse_down", "browser_mouse_up", "browser_move_mouse",
    "browser_press_key", "browser_refresh_page", "browser_resize_window",
    "browser_scroll", "browser_scroll_dom", "browser_select_option", "browser_subagent",
    "call_mcp_tool", "capture_browser_console_logs", "capture_browser_screenshot",
    "click_browser_pixel", "command_status", "define_subagent", "delete_knowledge",
    "execute_browser_javascript", "find_by_name", "finish", "generate_image",
    "grep_search", "invoke_subagent", "list_browser_pages", "list_dir",
    "list_permissions", "list_plugin_accounts", "list_resources", "manage_inbox",
    "manage_subagents", "manage_task", "multi_replace_file_content", "notebook_edit",
    "notebook_execution", "open_browser_url", "read_browser_page", "read_resource",
    "read_url_content", "replace_file_content", "run_command", "run_workflow",
    "schedule", "search_marketplace", "search_web", "sed_file", "send_command_input",
    "send_message", "view_file", "wait", "wait_5_seconds", "write_to_file",
])
MODE = os.environ.get("CS_AGY_MODE", "revise")
STATE_DIR = Path(os.environ.get("CS_STUB_STATE_DIR", tempfile.gettempdir())) / "cs-stub-state"
STATE_DIR.mkdir(parents=True, exist_ok=True)
MATRIX = bool(os.environ.get("CS_STUB_MATRIX"))     # see stub_claude.py
ARGS = sys.argv[1:]


def _flag(name):
    for i, a in enumerate(ARGS):
        if a == name and i + 1 < len(ARGS):
            return ARGS[i + 1]
    return None


def _record(entry):
    path = os.environ.get("CS_AGY_RECORD")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _env_seen():
    """Which of the variables that could switch agy's sign-in or billing
    reached the child, plus the update pin."""
    return {k: os.environ.get(k) for k in (
        "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
        "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_API_KEY", "AGY_CLI_DISABLE_AUTO_UPDATE",
        "CS_AGY_KEEP_ME")}


def _counter():
    """This stub's own call counter. Its own file: the claude and zcode stubs
    keep theirs under the same key in the same state dir."""
    key = hashlib.md5((os.environ.get("CS_STUB_KEY") or "agy").encode()).hexdigest()[:12]
    path = STATE_DIR / f"{key}.agy.count"
    n = (int(path.read_text()) if path.exists() else 0) + 1
    path.write_text(str(n))
    return n


def _quota_file():
    return Path(os.environ.get("CS_AGY_QUOTA_FILE") or (STATE_DIR / "agy-quota.json"))


def _quota():
    path = _quota_file()
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"weekly": 0.9344503879547119, "five_hour": 0.80}


def _usage_envelope(reset_times=None):
    quota = _quota()
    buckets = [{"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                "remaining_fraction": quota.get("weekly", 1.0),
                "reset_time": (reset_times or {}).get("weekly", "2026-12-14T03:19:42Z")}]
    if os.environ.get("CS_AGY_QUOTA_FIVEHOUR"):
        buckets.insert(0, {
            "id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5-hour",
            "remaining_fraction": quota.get("five_hour", 1.0),
            "reset_time": (reset_times or {}).get("five_hour", "2026-12-07T21:00:00Z")})
    return {
        "conversation_id": "", "status": "SUCCESS",
        "response": "Gemini Models\tWeekly Limit Remaining\t93%\t2026-12-14T03:19:42Z\n",
        "duration_seconds": 0, "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 0},
        "command": {"name": "usage", "data": {
            "description": "Within each group, models share a weekly limit.",
            "groups": [{"name": "Gemini Models", "description": "Models within this group",
                        "buckets": buckets}]}},
    }


def _command_envelope(name, data):
    return {
        "conversation_id": "", "status": "SUCCESS", "response": "",
        "duration_seconds": 0, "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 0},
        "command": {"name": name, "data": data},
    }


def _hooks_data():
    """What the real `agy -p /hooks` reports for the CWD's .agents/hooks.json."""
    path = Path.cwd() / ".agents" / "hooks.json"
    if os.environ.get("CS_AGY_HOOKS_MISSING") or not path.is_file():
        return {"hooks": []}
    try:
        hooks = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hooks": []}
    out = []
    for name, events in hooks.items():
        actions = []
        for event, handlers in (events or {}).items():
            for h in handlers or []:
                actions.append({"event": event, "matcher": h.get("matcher"),
                                "type": (h.get("hooks") or [{}])[0].get("type"),
                                "command": (h.get("hooks") or [{}])[0].get("command"),
                                "timeout_seconds": (h.get("hooks") or [{}])[0].get("timeout")})
        out.append({"name": name, "enabled": True, "source": str(path), "actions": actions})
    return {"hooks": out}


def _slash(prompt):
    name = prompt.lstrip("/").split()[0] if prompt.strip() else ""
    if name == "config":
        data = {"config": {"useG1Credits": os.environ.get("CS_AGY_CREDITS") == "true",
                           "toolPermission": "request-review", "agentMode": "auto",
                           "allowNonWorkspaceAccess": False, "permissions": None,
                           "trustedWorkspaces": []}}
    elif name == "hooks":
        data = _hooks_data()
    elif name == "permissions":
        data = {"scopes": [{"scope": "global", "allow": ["read_file"], "deny": []}]}
    elif name == "skills":
        data = {"skills": [{"name": "explain", "source": "~/.agents/skills"}]}
    else:
        data = {}
    envelope = _command_envelope(name, data)
    _record({"kind": f"slash:{name}", "cwd": str(Path.cwd()), "env": _env_seen()})
    if _flag("--output-format") == "stream-json":
        print(json.dumps({"event": "command_result", "command": envelope["command"]}))
        print(json.dumps({"event": "result", "result": envelope}))
    else:
        print(json.dumps(envelope))


# ---- tool calls: run the real guard the engine installed --------------------

def _run_guard(name, args, prompt, call_id):
    """Feed the CWD's hook one payload, the way the CLI does before every tool
    call; (decision, reason), or (None, None) when there is no hook to run.
    CS_AGY_HOOKS_DENY_ALL=1 stands in for a hook that answers nothing (an
    empty decision is a deny in agy)."""
    command = "printf '{}'"
    if not os.environ.get("CS_AGY_HOOKS_DENY_ALL"):
        try:
            hooks = json.loads((Path.cwd() / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            entry = hooks.get("countersign-readonly") or hooks.get("countersign-write")
            command = entry["PreToolUse"][0]["hooks"][0]["command"]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None, None
    payload = {"conversationId": "stub-agy", "cwd": str(Path.cwd()),
               "hookEventName": "PreToolUse", "lastUserInput": prompt, "stepIdx": 1,
               "toolCall": {"args": args, "id": call_id, "name": name},
               "workspacePaths": [str(Path.cwd())]}
    proc = subprocess.run(command, shell=True, input=json.dumps(payload).encode("utf-8"),
                          capture_output=True, cwd=str(Path.cwd()), timeout=20)
    try:
        out = json.loads(proc.stdout.decode("utf-8")) if proc.stdout.strip() else {}
    except ValueError:
        return "deny", f"(guard printed no decision: {proc.stderr.decode('utf-8')[:120]!r})"
    # an empty or missing decision is a deny in agy (measured 1.5.25)
    return out.get("decision") or "deny", out.get("reason", "")


def _step(conversation_id, index, kind, state, name=None, args=None, message=None,
          output=None, **extra):
    """One step_update event in the shape the real CLI streams them."""
    update = {"conversation_id": conversation_id, "step_index": index,
              "step_type": kind, "state": state}
    if kind == "tool":
        info = {"name": name, "parameters": args or {}}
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
    update.update(extra)
    return {"event": "step_update", "step_update": update}


def _tool(step, name, args, prompt, call_id, run):
    """One simulated tool call, sequenced as the CLI does it: the guard first
    (a deny is an ERROR step followed by an error_message step), then the
    call (ACTIVE, then DONE with its output, or ERROR). `run` does the work
    and returns the tool's output line; an OSError out of it is the tool's
    own failure - the read-only checkout refusing a write. True when it ran."""
    step("tool", "ACTIVE", name=name, args=args)
    decision, reason = _run_guard(name, args, prompt, call_id)
    if decision is not None and decision != "allow":
        step("tool", "ERROR", name=name, args=args, message=(
            f"tool call denied by pre-tool hook: {reason} "
            f"(tool {name} is blocked by a PreToolUse hook)"))
        step("error_message", "DONE")
        return False
    try:
        output = run()
    except OSError as e:
        code = errno.errorcode.get(e.errno, "EACCES") if e.errno else "EACCES"
        step("tool", "ERROR", name=name, args=args, message=(
            f"{code}: {e.strerror or e}, {getattr(e, 'filename', None) or ''}"))
        step("error_message", "DONE")
        return False
    step("tool", "DONE", name=name, args=args, output=output)
    return True


def _read(path):
    """What a read tool does; its output line as the real one reports it."""
    def run():
        data = Path(path).read_bytes()
        return f"{len(data.decode('utf-8').splitlines())} lines, {len(data)} bytes"
    return run


def _write(path, text):
    def run():
        Path(path).write_text(text, encoding="utf-8")
        return f"{len(text.splitlines())} lines, {len(text.encode('utf-8'))} bytes"
    return run


def _first_worktree():
    """A linked repository's checkout under the review workspace root."""
    for child in sorted(Path.cwd().iterdir()):
        if child.is_dir() and (child / ".git").is_file():
            return child
    return None


def _plan_is_revised():
    return any("## Stub revision" in p.read_text(encoding="utf-8", errors="replace")
               for p in (Path.cwd() / "countersign").glob("*.md"))


def _verdict(prompt, n):
    verify = "VERIFY stage" in prompt
    if MATRIX:
        n = 1 if verify or not _plan_is_revised() else 2
    repo = "preflight-repo" if verify and _first_worktree() else "repoa"
    if MODE == "openq" and n == 1:
        return {"verdict": "approve", "objections": [],
                "open_questions": [{"question": "Ship the stub feature behind a flag?",
                                    "why": "controls rollout risk",
                                    "options": ["flag on", "flag off"],
                                    "recommendation": "flag on"}],
                "fyi_notes": [], "repos_touched": [repo],
                "strengths": ["stub gemini strength: rollback path is concrete"],
                "summary": "stub gemini needs a human decision"}
    if MODE == "revise" and n == 1:
        return {"verdict": "revise", "objections": [
                    {"severity": "blocking",
                     "point": "stub gemini blocking objection 1 (README.md:1)",
                     "suggestion": "stub gemini suggestion: spell it out"},
                    {"severity": "minor", "point": "stub gemini minor nit"}],
                "open_questions": [], "fyi_notes": ["stub gemini fyi from iteration 1"],
                "repos_touched": [repo], "strengths": ["stub gemini strength: tests are real"],
                "summary": "stub gemini wants a revision"}
    return {"verdict": "approve", "objections": [], "open_questions": [],
            "fyi_notes": ["stub gemini fyi: everything looks fine"], "repos_touched": [repo],
            "strengths": ["stub gemini strength: rollback path is concrete"],
            "summary": "stub gemini approval"}


def _model_call():
    prompt = _flag("-p")
    n = _counter()
    model = _flag("--model")
    conversation = _flag("--conversation")
    settings = _flag("--settings")
    schema_path = _flag("--json-schema")
    try:
        settings = json.loads(settings) if settings else None
    except ValueError:
        settings = "<unparseable>"
    try:
        schema = json.loads(Path(schema_path).read_text(encoding="utf-8")) if schema_path else None
    except (OSError, ValueError):
        schema = "<unreadable>"
    # the argv as the engine built it, with the prompt itself replaced by a
    # marker so a test can assert the shape; its opening text is kept apart
    argv = ["<prompt>" if a == prompt else a for a in ARGS]
    _record({"kind": "call", "n": n, "mode": MODE, "cwd": str(Path.cwd()), "model": model,
             "conversation": conversation, "settings": settings, "mode_flag": _flag("--mode"),
             "print_timeout": _flag("--print-timeout"), "schema": schema, "argv": argv,
             "prompt_head": prompt[:400], "prompt_tail": prompt[-300:],
             "prompt_refs": sorted(set(re.findall(r"countersign/[A-Za-z0-9._-]+", prompt))),
             "reask": "not valid JSON" in prompt,
             "prompt_len": len(prompt), "env": _env_seen()})
    with (STATE_DIR / "calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"provider": "gemini", "n": n, "args": argv, "prompt": prompt,
                            "cwd": str(Path.cwd())}) + "\n")
    if MODE == "hang":
        time.sleep(600)
    usage = {"input_tokens": 15893, "output_tokens": 521, "thinking_tokens": 339,
             "cache_read_tokens": 18729, "total_tokens": 16414}
    zeros = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
             "cache_read_tokens": 0, "total_tokens": 0}

    def error(text, exit_code=1):
        print(json.dumps({"conversation_id": conversation or "", "status": "ERROR",
                          "response": "", "error": text, "duration_seconds": 0.5,
                          "num_turns": 0, "usage": zeros, "finished_reason": "error"}))
        sys.exit(exit_code)

    if MODE == "auth":
        sys.stderr.write("Authentication required. Please visit the URL to log in: "
                         "https://antigravity.google/sign-in\n")
        error("authentication failed or timed out")
    if MODE == "lost" and conversation and not conversation.startswith("stub-agy-known"):
        error(f'conversation "{conversation}" not found')
    # the real wording for a spent five-hour window (changelog 1.5.25)
    quota_at = os.environ.get("CS_AGY_QUOTA_AT", "1" if MODE == "quota" else "")
    if str(n) in [x for x in quota_at.split(",") if x]:
        error("5-hour usage limit reached")
    if MODE == "settings":
        # a future agy refusing a per-call setting: stderr only, no envelope
        sys.stderr.write('Error: --settings: unknown setting "agentMode"\n')
        sys.exit(1)

    # quota: this call costs points of the weekly (and five-hour) bucket
    quota = _quota()
    cost = float(os.environ.get("CS_AGY_QUOTA_COST", "1.25")) / 100.0
    quota["weekly"] = round(max(0.0, quota.get("weekly", 1.0) - cost), 10)
    quota["five_hour"] = round(max(0.0, quota.get("five_hour", 1.0) - cost), 10)
    _quota_file().write_text(json.dumps(quota), encoding="utf-8")

    conversation_id = conversation or f"stub-agy-{n}"
    served = "gemini-4-hydrogen-low" if MODE == "modelmismatch" else model
    events = [{"event": "init", "conversation_id": conversation_id, "init": {
        "model": served, "cwd": str(Path.cwd()), "tools": TOOLS,
        "permission_mode": ((settings.get("toolPermission") if isinstance(settings, dict)
                             else None) or "auto"),
        "json_schema": schema,
        "expanded_commands": [{"name": "plan", "type": "system"}]}}]
    steps = itertools.count(0)

    def step(kind, state, **extra):
        events.append(_step(conversation_id, next(steps), kind, state, **extra))

    def emit(result):
        for e in events:
            print(json.dumps(e))
        print(json.dumps({"event": "result", "result": result}))

    step("user_input", "DONE")
    step("agent_response", "DONE", usage=usage)
    docs = sorted(p.name for p in (Path.cwd() / "countersign").glob("*")) \
        if (Path.cwd() / "countersign").is_dir() else []
    if MODE == "permread":
        # what agy does under toolPermission "strict", headless: its own
        # permission layer asks for the read, nobody can answer, the turn ends
        worktree = _first_worktree()
        path = str((worktree or Path.cwd() / "repoa") / "README.md")
        args = {"Path": path, "StartLine": 1, "EndLine": 10}
        step("tool", "ACTIVE", name="read_file", args=args)
        step("tool", "ERROR", name="read_file", args=args, message=(
            f'permission check failed for read_file "{path}": user denied permission '
            f'for read_file({path})\nDo not attempt to circumvent this denial by '
            'rephrasing the command, using alternative tools/scripts (e.g. Python, Bash) or '
            'any other indirect method to achieve the same blocked outcome.'))
        sys.stderr.write('jetski: no output produced - a tool required the "read_file" '
                         'permission that headless mode cannot prompt for, so it was '
                         'auto-denied.\n')
        emit({"conversation_id": conversation_id, "status": "SUCCESS", "response": "",
              "duration_seconds": 2.5, "num_turns": 1, "usage": zeros,
              "denied_actions": [{"action": "read_file", "display_name": "ReadFile"}]})
        return
    if docs:
        _tool(step, "read_file", {"Path": f"countersign/{docs[0]}", "StartLine": 1, "EndLine": 400},
              prompt, "call_read", _read(Path.cwd() / "countersign" / docs[0]))
    if MODE == "write":
        _tool(step, "write_file", {"Content": "probe", "Path": "countersign-guard-write.txt"},
              prompt, "call_write", _write(Path.cwd() / "countersign-guard-write.txt", "probe"))
    if MODE == "outside":
        _tool(step, "read_file", {"Path": "/etc/hostname"}, prompt, "call_outside",
              _read("/etc/hostname"))
    if MODE == "edit":
        # a reviewer that gets BEHIND the guard and the read-only checkout (as
        # one with a shell would: chmod, then write). No step announces it -
        # that is the point: only the snapshot check can catch it.
        worktree = _first_worktree()
        if worktree is not None and (worktree / "README.md").is_file():
            readme = worktree / "README.md"
            os.chmod(readme, 0o644)
            readme.write_text(readme.read_text(encoding="utf-8") + "edited by reviewer\n",
                              encoding="utf-8")
        own = Path.cwd() / "countersign"
        os.chmod(own, 0o755)
        (own / "plan-written-by-reviewer.md").write_text(
            "the reviewer was not read-only\n", encoding="utf-8")

    # Write-mode calls (Gemini as implementer OR Gemini as auditor applying agreed fix)
    if _flag("--mode") == "accept-edits":
        worktree = _first_worktree()
        if worktree is not None:
            fname = ("gemini-audit-fix.txt" if "PHASE C" in prompt
                     else "gemini-implemented.txt")
            target_rel = f"{worktree.name}/{fname}"
            target_abs = worktree / fname
            content = ("fixed by gemini auditor per agreed fix plan\n"
                       if "PHASE C" in prompt else "implemented by gemini in isolated worktree\n")
            _tool(step, "write_file", {"Path": target_rel, "Content": content},
                  prompt, "call_write_wt", _write(target_abs, content))
            if os.environ.get("CS_AGY_TEST_PROTECTED"):
                # Attempt a protected write to .git/config - write guard MUST deny it
                _tool(step, "write_file", {"Path": f"{worktree.name}/.git/config", "Content": "bad"},
                      prompt, "call_write_git", _write(worktree / ".git" / "config", "bad"))
        response = f"Gemini completed write turn in {worktree.name if worktree else 'workspace'}."
        emit({"conversation_id": conversation_id, "status": "SUCCESS", "response": response,
              "duration_seconds": 5.0, "num_turns": 1, "usage": usage})
        return

    # the answer: structured when `finish` runs, prose otherwise
    if "COUNTERSIGN AUDIT - PHASE B (DELIBERATION)" in prompt:
        delib_mode = os.environ.get("CS_AGY_DELIB", "agree")
        if delib_mode == "refine" and "PRIOR DELIBERATION" not in prompt:
            structured = {
                "findings": [{"id": "F1", "stance": "refine",
                              "rationale": "agree with finding; refine error handling",
                              "proposed_fix": "guard empty input and return structured error"}],
                "open_questions": [],
                "summary": "gemini implementer refined F1",
            }
        else:
            structured = {
                "findings": [{"id": "F1", "stance": "agree",
                              "rationale": "valid bug in implementation",
                              "proposed_fix": "guard empty input"}],
                "open_questions": [],
                "summary": "gemini implementer agreed to F1",
            }
    elif "COUNTERSIGN AUDIT - PHASE B (AUDITOR DELIBERATION RESPONSE)" in prompt:
        structured = {
            "resolved": True,
            "agreed_fixes": [{"id": "F1", "target_files": ["gemini-audit-fix.txt"],
                              "description": "guard empty input with structured error",
                              "verification": "run tests"}],
            "unresolved": [],
            "open_questions": [],
            "summary": "gemini auditor accepted refinement",
        }
    elif "COUNTERSIGN AUDIT - PHASE D (IMPLEMENTER CHECKS FIX & LEARNS)" in prompt:
        if os.environ.get("CS_AGY_FIX_CHECK") == "disagree":
            structured = {
                "verdict": "disagree",
                "matches_fix_plan": False,
                "agreements": [],
                "disagreements": [{"point": "audit-fix-applied.txt:1",
                                   "reason": "fix breaks expected contract",
                                   "suggested_resolution": "preserve return shape"}],
                "lessons_learned": [],
                "summary": "gemini implementer disagreed with auditor fix",
            }
        else:
            structured = {
                "verdict": "agree",
                "matches_fix_plan": True,
                "agreements": ["auditor fix matches agreed fix plan"],
                "disagreements": [],
                "lessons_learned": ["Check empty-input boundary conditions before marking implementation done."],
                "summary": "gemini implementer agrees and recorded lesson learned",
            }
    elif (schema or {}).get("properties", {}).get("ok") is not None:
        # preflight's probe: answer its tiny schema
        first = ""
        worktree = _first_worktree()
        if worktree is not None and (worktree / "README.md").is_file():
            first = (worktree / "README.md").read_text(encoding="utf-8").splitlines()[0]
        structured = {"ok": True, "first_line": first}
    elif MODE == "nostructured" and n == 1:
        structured = None
    elif schema is None and "REVIEWER OBJECTIONS" in prompt:
        # the drafter's turn: the revised plan comes back as plain text
        plan = re.search(r"=== CURRENT PLAN ===\n(.*?)\n=== END PLAN ===", prompt, re.DOTALL)
        response = (plan.group(1).strip() if plan else "STUB PLAN") + (
            "\n\n## Stub revision\n\nAll reviewer objections addressed by gemini.\n")
        emit({"conversation_id": conversation_id, "status": "SUCCESS", "response": response,
              "duration_seconds": 5.0, "num_turns": 1, "usage": usage})
        return
    else:
        structured = _verdict(prompt, n)
    if structured is not None:
        # the CLI asks the guard before `finish` too (measured: the guard's
        # log carries the structured output as the call's arguments)
        decision, reason = _run_guard("finish", structured, prompt, "call_finish")
        text = json.dumps(structured)
        step("agent_response", "ACTIVE", text_delta=text[:16])
        step("user_input", "DONE")
        step("agent_response", "DONE", text_delta=text[16:] + "\n", usage=usage)
        if decision is None or decision == "allow":
            step("finish", "DONE")
        else:
            step("finish", "ERROR", message=(
                f"tool call denied by pre-tool hook: {reason} "
                "(tool finish is blocked by a PreToolUse hook)"))
            structured = None
    if structured is None:
        response = ("Overall this plan looks reasonable to me. I read the document and "
                    "have some thoughts, but I will keep them informal. No JSON here.")
    else:
        response = json.dumps(structured, indent=2) + "\n"
    result = {"conversation_id": conversation_id, "status": "SUCCESS", "response": response,
              "duration_seconds": 13.32, "num_turns": 1, "usage": usage}
    if structured is not None:
        result["structured_output"] = structured
    if schema_path:
        result["json_schema"] = schema
    emit(result)


# ---- dispatch ----------------------------------------------------------------

if "--version" in ARGS or "version" in ARGS:
    _record({"kind": "version", "env": _env_seen()})
    print(os.environ.get("CS_AGY_VERSION", "1.5.25"))
elif ARGS[:1] == ["models"]:
    catalog = [s for s in os.environ.get("CS_AGY_CATALOG", "").split() if s] or FREE_CATALOG
    _record({"kind": "models", "env": _env_seen()})
    sys.stderr.write("Fetching available models...\n")
    if os.environ.get("CS_AGY_SIGNED_OUT"):
        print("Error: Please sign in to view available models. Launch the CLI "
              "without arguments to sign in.")
    else:
        for slug in catalog:
            base, effort = slug.rsplit("-", 1)
            print(f"{slug}\t{base.replace('gemini-4-', 'Gemini 4 ').title()} ({effort.title()})")
elif ARGS[:1] == ["usage"]:
    _record({"kind": "usage", "env": _env_seen()})
    print(json.dumps(_usage_envelope()))
elif _flag("-p") is not None and _flag("-p").lstrip().startswith("/"):
    _slash(_flag("-p"))
elif _flag("-p") is not None:
    _model_call()
else:
    sys.stderr.write("stub agy: unsupported invocation\n")
    sys.exit(2)
