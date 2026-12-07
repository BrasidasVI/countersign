#!/usr/bin/env python3
"""agy_readonly_guard - the PreToolUse hook that keeps the Gemini reviewer read-only.

The reviewer is a full agent (the Antigravity CLI, `agy -p`) that reads the
repository itself, so "it never changes anything" has to be enforced, not
hoped for. Plan mode only steers the model; this hook decides. It is the one
hook in the review workspace's .agents/hooks.json (written by agy_client.py),
matches every tool call, and answers with ONE JSON line on stdout:

    {"decision": "allow", "reason": "..."}   tool is read-only AND stays
                                            inside the review workspace
    {"decision": "deny",  "reason": "..."}   everything else, including
                                            every failure mode below

Rule: an ALLOWLIST. The stock tool surface is broad (60 tools in one `init`
event: run_command, sixteen browser_* tools, search_web, invoke_subagent,
call_mcp_tool, ...), so a deny-list would have to anticipate all of them and
whatever the next release adds. `finish` must be allowed: it is how `agy`
delivers structured output, and a hook that denies it yields a prose reply
instead of a verdict.

The hook is the enforcement, not the agent mode: measured on 1.5.25, plan
mode with agy's normal permission setting does not stop a write by itself
(the file is created and the step reports DONE), "strict" stops reads too,
and a per-call permissions.deny list stopped nothing. Behind this hook sits
a second layer that needs no cooperation from agy: agy_client.py makes the
review checkout read-only on disk.

Failure direction: deny. A payload that is not JSON, has no toolCall, or
names no tool is denied; so is any internal error. An empty or unparseable
hook output is itself treated as a deny by `agy` (measured 1.5.25), so a
decision this script fails to produce still blocks the call. What it cannot
cover is the hook not running at all: hooks that fail to execute protect
nothing (1.5.25), which is the case the read-only checkout is for.

The payload (agy 1.5.25, docs + measured) is a JSON object with `toolCall`
{args, id, name}, `cwd`, `workspacePaths`, and `lastUserInput` - the whole
prompt. Because arbitrary text arrives in the same payload, the tool name is
read from the parsed object, never pattern-matched out of the raw line: a
prompt or a plan that merely contains `"toolCall": {"name": "read_file"}`
cannot turn a run_command into an allowed read.

Reads are also confined to the review workspace. `agy`'s own
"Non-Workspace Access" setting should make a read outside it ask (and a
headless ask is denied), but that is a setting; this is a check. A path-like
argument (a key naming a path, dir or file) that resolves outside the
workspace roots is denied - so a reviewed document that talks the reviewer
into reading ~/.ssh, or the owner's real checkout, gets nowhere. Symlinks are
resolved before the test.

Usage (stdin: the hook payload):
    agy_readonly_guard.py [LOGFILE]
LOGFILE, when given, receives one JSON line per tool call (name, decision,
reason category, arguments capped) - the audit trail agy_client.py reports
from. A log that cannot be written changes nothing about the decision.
Exit status is always 0: the decision travels on stdout.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

# Read-only tools, under both names agy uses: the ones in a session's tool
# list (init.tools, 60 names on 1.5.25: view_file, list_dir, find_by_name,
# grep_search, finish) and the legacy names the model actually calls them by
# (read_file for view_file). `finish` is the structured-output exit. Measured
# 2026-12-07; there is no codebase_search, global_file_search or
# view_file_outline in this CLI.
READONLY_TOOLS = frozenset({
    "finish",
    "read_file", "view_file",
    "list_dir", "find_by_name", "grep_search",
})

# Argument keys whose values are filesystem locations. Deliberately narrow:
# a query string is never treated as a path, so "why does /usr/bin/x fail"
# as a search term is not mistaken for a read of /usr/bin/x.
PATH_KEY_MARKERS = ("path", "dir", "file", "folder")
GLOB_CHARS = "*?["
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
MAX_LOGGED_ARG_CHARS = 2000

DENY_PAYLOAD = "countersign reviewer hook received no usable tool call"
DENY_TOOL = "countersign reviewer is read-only: this tool is not in its allowlist"
DENY_OUTSIDE = "countersign reviewer may read only its review workspace"
ALLOW = "countersign reviewer: read-only tool allowed"


def _inside_any(target: str, roots: list) -> bool:
    for root in roots:
        try:
            if os.path.commonpath((root, target)) == root:
                return True
        except ValueError:          # different drives, or not paths at all
            continue
    return False


def _workspace_roots(payload: dict, cwd: "str | None" = None) -> list:
    """Real paths of the session's working directory and its workspace
    folders. The first entry is always the working directory (the review
    workspace root), which relative argument paths resolve against."""
    roots = []
    candidates = [cwd, payload.get("cwd")]
    paths = payload.get("workspacePaths")
    if isinstance(paths, list):
        candidates += [p for p in paths if isinstance(p, str)]
    candidates.append(os.getcwd())
    for c in candidates:
        if not isinstance(c, str) or not c:
            continue
        try:
            real = os.path.realpath(os.path.expanduser(c))
        except (OSError, ValueError):
            continue
        if real not in roots:
            roots.append(real)
    return roots


def _paths_outside_workspace(args, roots: list, base: str) -> list:
    """Path-like argument values that resolve outside every workspace root.

    Relative values resolve against `base`, the session's working directory,
    the way the CLI's own tools resolve them."""
    if not isinstance(args, dict) or not roots:
        return []
    outside = []
    for key, value in args.items():
        if not isinstance(value, str) or not value.strip():
            continue
        if not any(m in str(key).lower() for m in PATH_KEY_MARKERS):
            continue
        if any(ch in value for ch in GLOB_CHARS):
            continue                # a pattern, not a location
        try:
            expanded = os.path.expanduser(value)
            if not os.path.isabs(expanded):
                expanded = os.path.join(base, expanded)
            target = os.path.realpath(expanded)
        except (OSError, ValueError):
            outside.append(value)
            continue
        if not _inside_any(target, roots):
            outside.append(value)
    return outside


def _log(log_path, entry: dict) -> None:
    if not log_path:
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass                        # the audit log never decides anything


def _clamp(value):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= MAX_LOGGED_ARG_CHARS else text[:MAX_LOGGED_ARG_CHARS] + "..."


def decide(raw: bytes, cwd: "str | None" = None) -> tuple:
    """(decision, reason, category, tool_name, toolCall) for one payload.

    Pure: no logging, no output. category is one of "allow", "tool",
    "outside", "payload", "error" - agy_client.py reads it from the log to
    tell an expected denial (a write, a shell command, an outside read) from
    a countersign misconfiguration (payload).
    """
    name = None
    call = None
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            return "deny", DENY_PAYLOAD, "payload", name, call
        call = payload.get("toolCall")
        if isinstance(call, dict):
            name = call.get("name")
        if not isinstance(name, str) or not name:
            return "deny", DENY_PAYLOAD, "payload", None, call
        if name not in READONLY_TOOLS:
            return "deny", f"{DENY_TOOL} (tool {name} is blocked by a PreToolUse hook)", \
                "tool", name, call
        roots = _workspace_roots(payload, cwd)
        outside = _paths_outside_workspace(call.get("args"), roots, roots[0])
        if outside:
            shown = ", ".join(outside[:3]) + ("..." if len(outside) > 3 else "")
            return "deny", f"{DENY_OUTSIDE}: {shown} is outside it", \
                "outside", name, call
        return "allow", f"{ALLOW} (tool {name})", "allow", name, call
    except Exception as e:          # noqa: BLE001 - a hook must answer, never crash
        return "deny", f"{DENY_PAYLOAD} (hook error: {type(e).__name__})", \
            "error" if name else "payload", name, call


def main(argv: "list | None" = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    log_path = argv[0] if argv else None
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        oversized = len(raw) > MAX_PAYLOAD_BYTES
        if oversized:
            raw = b""
    except OSError:
        raw = b""
    decision, reason, category, name, call = decide(raw)
    _log(log_path, {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "tool": name, "decision": decision, "category": category, "reason": reason,
        "id": (call or {}).get("id") if isinstance(call, dict) else None,
        "args": _clamp((call or {}).get("args") if isinstance(call, dict) else None),
    })
    print(json.dumps({"decision": decision, "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
