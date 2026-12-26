#!/usr/bin/env python3
"""codex_client - one headless `codex exec` call, and what it takes to read it.

Codex takes the prompt on stdin, streams JSON Lines on stdout and writes the
final reply to a file (-o). Its own sandbox enforces read-only and
workspace-only access; the engine adds a checkout nobody can write to and
compares snapshots around every call (providers.CodexProvider).

Measured on codex-cli 0.180.0, signed out (docs/plans/codex-backend.md, 9.2);
tests/live_codex.py is the check that needs an account.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zcode_common  # noqa: E402
from zcode_common import (  # noqa: E402
    OrchestratorError,
    _looks_rate_limited,
    kill_group,
    log,
)

MEASURED_VERSION = "0.180.0"
# A usage limit is a five-hour or weekly window: one short retry, as for Gemini.
CODEX_MAX_RETRIES = 1
# The longest announced reset that is worth waiting out inside a run.
SHORT_RESET_SECS = 60
# Variables that would move a run off the user's own Codex sign-in. codex exec
# bills CODEX_API_KEY when it is set, even while `codex login status` says
# signed out; the others were ignored and are dropped all the same.
# CODEX_ACCESS_TOKEN is a sign-in of its own, honoured by both: it stays.
AUTH_SWITCH_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL",
                   "OPENAI_ORG_ID", "OPENAI_PROJECT_ID")
SANDBOXES = ("read-only", "workspace-write")
# With no network codex repeats this message instead of giving up
NETWORK_WAIT = re.compile(r"Reconnecting\.\.\. waiting for network", re.I)
NETWORK_WAIT_MAX = 3

FAILURES = (
    ("signed-out", re.compile(r"not logged in|please (?:log|sign) in|401 Unauthorized|"
                              r"token (?:has )?expired|refresh token", re.I)),
    ("session-lost", re.compile(r"no rollout found for thread id|(?:thread|session|conversation) "
                                r"(?:\S+ )?not found", re.I)),
    ("sandbox", re.compile(r"\bbwrap: |\blandlock\b|\bseccomp\b|sandbox[^\n]{0,40}(?:unavailable|"
                           r"not supported|failed to (?:start|initialize))", re.I)),
    ("unknown-model", re.compile(r"model[^\n]{0,80}(?:does not exist|not found|not supported|"
                                 r"unknown|invalid|not available)|unknown model", re.I)),
    ("network", NETWORK_WAIT),
)
ADVICE = {
    "signed-out": "Codex is not signed in - run `codex login`",
    "sandbox": "Codex could not start its own sandbox, and countersign never runs it without one",
    "unknown-model": "Codex does not offer this model to the signed-in account - check "
                     "--codex-model / countersign.codex_model",
    "network": "Codex has no network connection",
}


@dataclass
class CodexResult:
    ok: bool
    text: str = ""
    session_id: Optional[str] = None
    usage: dict = field(default_factory=dict)
    stderr: str = ""
    failure: str = ""                # "" or a name from FAILURES, "rate-limit", "timeout", ...
    reset_at: Optional[str] = None
    commands: int = 0                # shell commands the model ran
    seconds: float = 0.0
    rate_limited: bool = False


def env_drop() -> tuple:
    return AUTH_SWITCH_ENV


def resolve_codex_cmd(explicit: Optional[str], dry_run: bool = False) -> list:
    if explicit:
        return [sys.executable, explicit] if explicit.lower().endswith(".py") else [explicit]
    found = shutil.which("codex")
    if found:
        return [found]
    if dry_run:
        return ["codex"]
    raise OrchestratorError(
        "Could not locate the Codex CLI. Install it (https://developers.openai.com/codex/cli) "
        "and run `codex login`, or pass --codex-cli <path>.")


def version_warning(version: Optional[str]) -> str:
    """Major and minor decide whether the flags are the measured ones."""
    if not version:
        return f"codex --version could not be read (measured on {MEASURED_VERSION})"
    if version.split(".")[:2] != MEASURED_VERSION.split(".")[:2]:
        return (f"codex {version} differs from the measured {MEASURED_VERSION}: its flags or "
                "output may have changed")
    return ""


def strict_schema(schema):
    """A copy with `additionalProperties: false` on every object, which Codex
    requires. The shared schemas list every property as required already."""
    if isinstance(schema, list):
        return [strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict_schema(v) for k, v in schema.items()}
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
    return out


def build_cmd(cmd: list, *, sandbox: str, workspace: Path, reply: Path,
              schema: Optional[Path] = None, session: Optional[str] = None,
              model: Optional[str] = None, effort: Optional[str] = None) -> list:
    """The argument list; the prompt goes to stdin ("-"). Every option comes
    before `resume`: --sandbox and -C are rejected after it."""
    if sandbox not in SANDBOXES:
        raise OrchestratorError(f"countersign does not run codex with sandbox {sandbox!r}")
    out = [*cmd, "exec", "--json", "--sandbox", sandbox, "-C", str(workspace),
           "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
           "-c", 'approval_policy="never"', "--web-search", "disabled"]
    if model:
        out += ["--model", model]
    if effort:
        out += ["--effort", effort]
    if schema is not None:
        out += ["--output-schema", str(schema)]
    out += ["-o", str(reply)]
    if session:
        out += ["resume", session]
    return out + ["-"]


# --------------------------------------------------------------------------
# Reading the stream
# --------------------------------------------------------------------------

class Stream:
    """What the JSON Lines said so far."""

    def __init__(self):
        self.session_id: Optional[str] = None
        self.usage: dict = {}
        self.completed = 0
        self.errors: list = []
        self.turn_error = ""
        self.sandbox_error = ""
        self.commands = 0
        self.network_waits = 0       # in a row

    def feed(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "error":
            message = _message(event)
            self.errors.append(message)
            self.network_waits = self.network_waits + 1 if NETWORK_WAIT.search(message) else 0
            return
        self.network_waits = 0
        if kind == "thread.started":
            self.session_id = event.get("thread_id") or self.session_id
        elif kind == "turn.completed":
            self.completed += 1
            for k, v in (event.get("usage") or {}).items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    self.usage[k] = self.usage.get(k, 0) + v
        elif kind == "turn.failed":
            self.turn_error = _message(event.get("error") or event) or "the turn failed"
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "command_execution":
                self.commands += 1
                output = str(item.get("aggregated_output") or "").lstrip()
                # Its sandbox failing looks like the command failing. Only the
                # sandbox's own message counts, not a file that mentions it.
                if item.get("exit_code") not in (0, None) and output.startswith("bwrap: "):
                    self.sandbox_error = output.splitlines()[0]


def _message(event) -> str:
    if isinstance(event, str):
        return event.strip()
    return str((event or {}).get("message") or "").strip()


def classify(text: str) -> str:
    """The name of a failure; "" when it is none we know."""
    for name, pattern in FAILURES:
        if pattern.search(text or ""):
            return name
    return "rate-limit" if _looks_rate_limited(text) else ""


_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def reset_time(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """When a usage limit clears, from the message; None when it does not say."""
    now = now or datetime.now(timezone.utc)
    m = re.search(r"resets?_(?:in|after)_seconds\W{1,3}(\d+)", text)
    if m:
        return now + timedelta(seconds=int(m.group(1)))
    m = re.search(r"resets?_at\W{1,3}(\d{10})\b", text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc)
    m = re.search(r"(?:try again|resets?)\s+(?:in|after)\s+((?:\d+(?:\.\d+)?\s*[a-z]+[\s,]*(?:and\s+)?)+)",
                  text, re.I)
    if m:
        secs = sum(float(n) * _UNITS[u[0].lower()] for n, u in re.findall(
            r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)\b",
            m.group(1), re.I))
        return now + timedelta(seconds=secs) if secs else None
    m = re.search(r"(?:try again|resets?)\s+at\s+(?:([A-Z][a-z]{2})[a-z]*\.? (\d{1,2})(?:st|nd|rd|th)?,? "
                  r"(\d{4}),? )?(\d{1,2}):(\d{2})\s*([AP]M)?", text, re.I)
    if m:
        month, day, year, hour, minute, half = m.groups()
        hour = int(hour) % 12 + (12 if half.upper() == "PM" else 0) if half else int(hour)
        local = now.astimezone()
        try:
            t = local.replace(hour=hour, minute=int(minute), second=0, microsecond=0)
            if month:
                t = t.replace(year=int(year), day=int(day),
                              month=datetime.strptime(month.title(), "%b").month)
            elif t <= local:
                t += timedelta(days=1)
        except ValueError:
            return None
        return t.astimezone(timezone.utc)
    return None


# --------------------------------------------------------------------------
# The call
# --------------------------------------------------------------------------

def _reader(pipe, sink, name: str) -> None:
    for line in pipe:
        sink.put((name, line))
    sink.put((name, None))


def _feed_stdin(pipe, text: str) -> None:
    try:
        pipe.write(text)
        pipe.close()
    except OSError:
        pass                          # it exited first; its error says why


def run_codex(argv: list, prompt: str, *, timeout: int) -> tuple:
    """(exit code, Stream, stderr, why it was stopped: "" | "timeout" |
    "network"). Nothing it started survives this call."""
    env = {k: v for k, v in os.environ.items() if k not in AUTH_SWITCH_ENV}
    group = {"start_new_session": True} if os.name != "nt" else {}
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", env=env, **group)
    except OSError as e:
        raise OrchestratorError(f"could not run {argv[0]}: {e}")
    lines: queue.Queue = queue.Queue()
    for args in ((_reader, (proc.stdout, lines, "out")), (_reader, (proc.stderr, lines, "err")),
                 (_feed_stdin, (proc.stdin, prompt))):
        threading.Thread(target=args[0], args=args[1], daemon=True).start()
    stream, stderr, stopped, open_pipes = Stream(), [], "", 2
    start = time.monotonic()
    beat = zcode_common.HEARTBEAT_SECS
    next_beat = start + max(5, beat)
    try:
        while open_pipes:
            now = time.monotonic()
            if now - start > timeout:
                stopped = "timeout"
                break
            if beat and now >= next_beat:
                log(f"... in flight: codex exec ({now - start:.0f}s elapsed)")
                next_beat = now + max(5, beat)
            try:
                name, line = lines.get(timeout=0.5)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    break             # gone; a leftover child may hold the pipes open
                continue
            if line is None:
                open_pipes -= 1
            elif name == "err":
                stderr.append(line)
            else:
                stream.feed(line)
                if stream.network_waits >= NETWORK_WAIT_MAX:
                    stopped = "network"
                    break
        if not stopped:
            try:
                proc.wait(timeout=max(1.0, timeout - (time.monotonic() - start)))
            except subprocess.TimeoutExpired:
                stopped = "timeout"
    finally:
        kill_group(proc)              # also what it left running in its group
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    return proc.returncode, stream, "".join(stderr), stopped


def call_codex(prompt: str, *, cmd: list, workspace: Path, sandbox: str,
               schema: Optional[dict] = None, session: Optional[str] = None,
               model: Optional[str] = None, effort: Optional[str] = None,
               timeout: int = 900) -> CodexResult:
    """One turn. The reply and the schema live in a directory of their own,
    outside the workspace, so they are never mistaken for the agent's work."""
    start = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="countersign-codex-"))
    try:
        schema_path = None
        if schema is not None:
            schema_path = tmp / "schema.json"
            schema_path.write_text(json.dumps(strict_schema(schema)), encoding="utf-8")
        reply = tmp / "reply.txt"
        rc, stream, stderr, stopped = run_codex(
            build_cmd(cmd, sandbox=sandbox, workspace=workspace, reply=reply,
                      schema=schema_path, session=session, model=model, effort=effort),
            prompt, timeout=timeout)
        try:
            text = reply.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    res = CodexResult(ok=False, text=text, session_id=stream.session_id or session,
                      usage=stream.usage, commands=stream.commands,
                      seconds=time.monotonic() - start)
    if stopped == "timeout":
        res.failure, res.stderr = "timeout", f"codex exec timed out after {timeout}s"
        return res
    if (rc == 0 and stream.completed and text and not stream.turn_error
            and not stream.sandbox_error and not stopped):
        res.ok = True
        return res
    detail = (stream.sandbox_error or stream.turn_error
              or (stream.errors[-1] if stream.errors else "") or stderr.strip()[-1500:])
    if not detail:
        detail = ("it ended without a reply" if stream.completed else
                  "it ended without completing a turn") + f" (exit code {rc})"
    res.failure = ("sandbox" if stream.sandbox_error else "network" if stopped else
                   classify(detail) or classify(stderr))
    if res.failure == "rate-limit":
        res.rate_limited = True
        t = reset_time(detail)
        res.reset_at = t.isoformat(timespec="seconds") if t else None
    advice = ADVICE.get(res.failure)
    if res.failure == "signed-out" and "CODEX_API_KEY" in detail:
        detail = "not logged in"      # its other suggestion never reaches it from here
    res.stderr = (f"{advice}: {detail}" if advice else detail)[:2000]
    return res


def retry_delay(res: CodexResult, base_delay: int) -> Optional[float]:
    """Seconds to wait before one more try at a rate limit, or None when the
    reset is known to be too far away for that."""
    if not res.reset_at:
        return base_delay
    left = (datetime.fromisoformat(res.reset_at) - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, left) + 1 if left < SHORT_RESET_SECS else None
