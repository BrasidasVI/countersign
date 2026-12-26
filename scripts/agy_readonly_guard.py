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

# Workspace file-edit tools allowed ONLY when invoked with `--mode write`
# (isolated Gemini implementer / auditor-fix worktrees). `run_command` and all
# network/browser/subagent/MCP tools remain denied: the engine runs `--check`
# commands itself after the edit turn finishes.
WRITE_TOOLS = READONLY_TOOLS | frozenset({
    "write_file", "write_to_file",
    "edit_file", "replace_file_content", "multi_replace_file_content",
    "delete_file",
})

GUARD_MODES = ("readonly", "write")

# Directory/file names that write-mode tools may NEVER modify inside a
# worktree: git internals, our hook/config metadata, and secret/env files.
PROTECTED_DIR_NAMES = frozenset({".git", ".agents", ".gemini", "countersign"})
PROTECTED_FILE_NAMES = frozenset({".git", ".env", "credentials.json"})
PROTECTED_FILE_SUFFIXES = (".pem", ".key")

# Argument keys whose values are filesystem locations. Deliberately narrow:
# a query string is never treated as a path, so "why does /usr/bin/x fail"
# as a search term is not mistaken for a read of /usr/bin/x.
PATH_KEY_MARKERS = ("path", "dir", "file", "folder")
GLOB_CHARS = "*?["
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
MAX_LOGGED_ARG_CHARS = 2000

DENY_PAYLOAD = "countersign reviewer hook received no usable tool call"
DENY_TOOL = "countersign reviewer is read-only: this tool is not in its allowlist"
DENY_TOOL_WRITE = "countersign write guard: this tool is not in its allowlist"
DENY_OUTSIDE = "countersign reviewer may read only its review workspace"
DENY_OUTSIDE_WRITE = "countersign write guard: target must stay inside the worktree"
DENY_PROTECTED = "countersign write guard: target is a protected metadata or secret path"
# agy's own permission layer refuses to read .git internals and, headless, cannot ask: the
# refusal ends the whole turn with no output (measured on agy 1.5.31 with a read of
# <workspace>/.git/HEAD, which this hook had allowed). A hook denial is only a tool error the
# model reads and works around, so the reviewer is stopped here instead. It never needs .git:
# the review is of the working files.
DENY_GIT = ("countersign reviewer: .git internals are not readable in this workspace "
            "(read the working files instead)")
ALLOW = "countersign reviewer: read-only tool allowed"
ALLOW_WRITE = "countersign write guard: workspace tool allowed"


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


def _resolved_path_args(args, base: str) -> list:
    """List of (raw_value, resolved_target_or_None) for path-like args."""
    if not isinstance(args, dict):
        return []
    out = []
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
            out.append((value, None))
            continue
        out.append((value, target))
    return out


def _paths_outside_workspace(args, roots: list, base: str) -> list:
    """Path-like argument values that resolve outside every workspace root.

    Relative values resolve against `base`, the session's working directory,
    the way the CLI's own tools resolve them."""
    if not isinstance(args, dict) or not roots:
        return []
    outside = []
    for value, target in _resolved_path_args(args, base):
        if target is None or not _inside_any(target, roots):
            outside.append(value)
    return outside


def _is_protected_path(target: str, roots: list) -> bool:
    """True when `target` hits .git, .agents, .gemini, countersign metadata,
    or secret/env files relative to its workspace root."""
    for root in roots:
        try:
            if os.path.commonpath((root, target)) != root:
                continue
        except ValueError:
            continue
        rel = os.path.relpath(target, root)
        if rel in (".", ""):
            return True             # never overwrite or delete the workspace root
        parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
        if not parts:
            return True
        if parts[0] in PROTECTED_DIR_NAMES or any(p == ".git" for p in parts):
            return True
        leaf = parts[-1].lower()
        if leaf in PROTECTED_FILE_NAMES or leaf.startswith(".env."):
            return True
        if any(leaf.endswith(s) for s in PROTECTED_FILE_SUFFIXES):
            return True
    return False


def _git_internal_paths(args, roots: list, base: str) -> list:
    """Path-like argument values that point at or inside a .git directory or file."""
    if not isinstance(args, dict) or not roots:
        return []
    hits = []
    for value, target in _resolved_path_args(args, base):
        if target is None:
            continue
        for root in roots:
            try:
                if os.path.commonpath((root, target)) != root:
                    continue
            except ValueError:
                continue
            rel = os.path.relpath(target, root).replace("\\", "/")
            if any(part == ".git" for part in rel.split("/")):
                hits.append(value)
                break
    return hits


def _protected_write_paths(args, roots: list, base: str) -> list:
    if not isinstance(args, dict) or not roots:
        return []
    blocked = []
    for value, target in _resolved_path_args(args, base):
        if target is None or _is_protected_path(target, roots):
            blocked.append(value)
    return blocked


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


def decide(raw: bytes, cwd: "str | None" = None, mode: str = "readonly") -> tuple:
    """(decision, reason, category, tool_name, toolCall) for one payload.

    Pure: no logging, no output. category is one of "allow", "tool",
    "outside", "protected", "payload", "error" - agy_client.py reads it from
    the log to tell an expected denial (a write, a shell command, an outside
    read) from a countersign misconfiguration (payload).
    """
    name = None
    call = None
    write_mode = mode == "write"
    allowlist = WRITE_TOOLS if write_mode else READONLY_TOOLS
    try:
        if mode not in GUARD_MODES:
            return "deny", f"{DENY_PAYLOAD} (invalid guard mode: {mode!r})", \
                "payload", None, None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            return "deny", DENY_PAYLOAD, "payload", name, call
        call = payload.get("toolCall")
        if isinstance(call, dict):
            name = call.get("name")
        if not isinstance(name, str) or not name:
            return "deny", DENY_PAYLOAD, "payload", None, call
        if name not in allowlist:
            prefix = DENY_TOOL_WRITE if write_mode else DENY_TOOL
            return "deny", f"{prefix} (tool {name} is blocked by a PreToolUse hook)", \
                "tool", name, call
        roots = _workspace_roots(payload, cwd)
        outside = _paths_outside_workspace(call.get("args"), roots, roots[0])
        if outside:
            shown = ", ".join(outside[:3]) + ("..." if len(outside) > 3 else "")
            prefix = DENY_OUTSIDE_WRITE if write_mode else DENY_OUTSIDE
            return "deny", f"{prefix}: {shown} is outside it", \
                "outside", name, call
        if not write_mode:
            git = _git_internal_paths(call.get("args"), roots, roots[0])
            if git:
                shown = ", ".join(git[:3]) + ("..." if len(git) > 3 else "")
                return "deny", f"{DENY_GIT}: {shown}", "protected", name, call
        if write_mode and name not in READONLY_TOOLS:
            protected = _protected_write_paths(call.get("args"), roots, roots[0])
            if protected:
                shown = ", ".join(protected[:3]) + ("..." if len(protected) > 3 else "")
                return "deny", f"{DENY_PROTECTED}: {shown}", \
                    "protected", name, call
        allow_msg = ALLOW_WRITE if write_mode else ALLOW
        return "allow", f"{allow_msg} (tool {name})", "allow", name, call
    except Exception as e:          # noqa: BLE001 - a hook must answer, never crash
        return "deny", f"{DENY_PAYLOAD} (hook error: {type(e).__name__})", \
            "error" if name else "payload", name, call


def main(argv: "list | None" = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = "readonly"
    log_path = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1]
            i += 2
        elif tok.startswith("--mode="):
            mode = tok.split("=", 1)[1]
            i += 1
        elif log_path is None:
            log_path = tok
            i += 1
        else:
            i += 1
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        oversized = len(raw) > MAX_PAYLOAD_BYTES
        if oversized:
            raw = b""
    except OSError:
        raw = b""
    decision, reason, category, name, call = decide(raw, mode=mode)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "tool": name, "decision": decision, "category": category,
        "reason": reason,
        "id": (call or {}).get("id") if isinstance(call, dict) else None,
        "args": _clamp((call or {}).get("args") if isinstance(call, dict) else None),
    }
    if mode != "readonly":
        entry["mode"] = mode
    _log(log_path, entry)
    print(json.dumps({"decision": decision, "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
