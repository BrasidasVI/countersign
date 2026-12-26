#!/usr/bin/env python3
"""agy_client - the Gemini reviewer adapter: the Antigravity CLI (`agy`), headless.

The reviewer backend that runs Gemini through the unmodified Antigravity CLI
as a full agent that reads the repository itself - never as a text-only API
call, and never with its sign-in reused anywhere else. Calling the vendor's
own CLI headlessly from another harness is permitted by the Antigravity FAQ
("running the unmodified Antigravity CLI in headless mode (agy -p) - including
calling it as a tool or subagent from another harness - is permitted", checked
2026-12-07); extracting its credentials or driving it as a model proxy is not,
and nothing here does either.

What lives here (measured against agy 1.5.25 unless a comment says otherwise):

  resolve_agy_cmd / agy_version   locating the CLI, pinning the measured version
  read_catalog / resolve_model    `agy models`, and which slug reviews
  read_quota                      `agy usage --json`, sampled around every call
  environment_checks              the zero-quota gates a run starts with
  write_guard_hook / guard_status the read-only guard (agy_readonly_guard.py)
  ReviewWorkspace                 the private read-only checkout the reviewer
                                  runs in, plus the before/after snapshot that
                                  proves it changed nothing
  call_agy                        one review round = one `agy -p` call

Which model reviews. Slugs are `<model>-<effort>`. Which models an account is
offered depends on its plan: Gemini 4 Hydrogen is on every plan including Free;
Neon and Carbon need a paid Google AI Pro or Ultra plan (antigravity.google/
docs/models). The default is therefore not a fixed slug but the strongest
model the signed-in account's catalog actually lists, in the order
MODEL_PREFERENCE - said out loud on every run. An explicit pin
(countersign.gemini_model) is different: a catalog that does not list it
refuses the run up front rather than quietly reviewing with another model.

Billing cannot move under a run: every call passes its own settings
(plan mode, strict tool permission, AI credits off, non-workspace access off),
and the child environment loses the variables that would switch `agy` to an
API key or a gateway.

Sign-in costs a minute when it is missing (an unauthenticated call waits 60 s,
then exits 1 with "authentication failed or timed out"), so `agy models` is
checked first: it answers in about a second and says "Please sign in" when
there is no sign-in at all.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_readonly_guard import (  # noqa: E402
    DENY_OUTSIDE,
    DENY_OUTSIDE_WRITE,
    DENY_PROTECTED,
    DENY_TOOL,
    DENY_TOOL_WRITE,
    READONLY_TOOLS,
    WRITE_TOOLS,
)
from zcode_common import (  # noqa: E402
    OrchestratorError,
    _loads_cli_json,
    _looks_rate_limited,
    _run,
    log,
)

# Older than AGY_MIN_VERSION is refused (hook failure handling changed in
# 1.5.25; the default agent mode in 1.5.7). Newer than MEASURED_VERSION is
# warned about, because `agy` updates itself in the background. Raise
# MEASURED_VERSION only after the test suite and a live `--preflight` pass on
# that version (1.6.3: 2026-12-23, live write attempt denied by the hook).
AGY_MIN_VERSION = (1, 5, 25)
MEASURED_VERSION = "1.6.3"

DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh")
# Strongest first. Neon and Carbon are the top tier on the plans that include
# them; Hydrogen is the fast model and the only one on Free, AI Plus and trial
# accounts (a Free sign-in lists `gemini-4-hydrogen` alone, measured 2026-12-07).
MODEL_PREFERENCE = ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen")
AUTO_MODEL = "auto"

# Passed with --settings on every call, so nothing depends on the owner's
# global settings.json. agentMode is also sent as --mode: an invalid --mode is
# only a warning and the run proceeds, an invalid agentMode here is a hard
# error before any model call. With neither set a headless run starts in Auto,
# which edits files without asking.
#
# toolPermission is request-review, agy's normal setting, and NOT strict.
# Measured 2026-12-07: strict asks for every tool call, reads included, and a
# headless ask is auto-denied ("a tool required the "read_file" permission
# that headless mode cannot prompt for"), so under strict the reviewer cannot
# open a file; a hook's allow or auto_approve does not satisfy that ask.
# request-review lets reads run. It is not what keeps the reviewer read-only -
# plan mode plus request-review let a write through when no hook was loaded,
# and a per-call permissions.deny list changed nothing (both measured). What
# does: the guard hook, and the review checkout being read-only on disk.
PER_CALL_SETTINGS = {
    "agentMode": "plan",
    "toolPermission": "request-review",
    "useG1Credits": False,             # a countersign call can never spend AI credits
    "allowNonWorkspaceAccess": False,
}

# Measured against agy 1.5.26 (`agy -p /config --mode accept-edits --settings ...`):
# accept-edits with request-review permits workspace edits that the write-scoped
# PreToolUse hook approves, while keeping AI credits and non-workspace access off
# and never using --dangerously-skip-permissions.
PER_CALL_WRITE_SETTINGS = {
    "agentMode": "accept-edits",
    "toolPermission": "request-review",
    "useG1Credits": False,
    "allowNonWorkspaceAccess": False,
}

# What a session's tool list (init.tools) calls the tools the model names the
# legacy way in its tool calls. Only for comparing the two.
LEGACY_TOOL_NAMES = {"read_file": "view_file", "write_file": "write_to_file",
                     "edit_file": "replace_file_content"}

# Inherited variables that would switch `agy` to another sign-in or billing
# path (a Gemini API key, Application Default Credentials, an enterprise
# gateway) are removed from the child environment.
AUTH_SWITCH_ENV = ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH")
AUTH_SWITCH_ENV_PREFIX = "AGY_LLM_GATEWAY_"
AGY_ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}

GUARD_HOOK_NAME = "countersign-readonly"
GUARD_WRITE_HOOK_NAME = "countersign-write"
GUARD_TIMEOUT_SECS = 10
# `--print-timeout` ends the turn as a classified failure with its partial
# response; the kill timeout is the backstop for a CLI that ignores it.
KILL_GRACE_SECS = 60
CHECK_TIMEOUT_SECS = 120
LOW_QUOTA_FRACTION = 0.10
PROMPT_MAX_ARG_BYTES = 90_000       # Linux caps one argument at 128 KiB

SIGN_IN_HINT = ("run `agy` once in a terminal and sign in (there is no "
                "`agy login`: sign-in is the interactive first run)")
MODELS_DOC = "https://antigravity.google/docs/models"


# --------------------------------------------------------------------------
# Locating the CLI
# --------------------------------------------------------------------------

def resolve_agy_cmd(explicit: Optional[str], dry_run: bool) -> list:
    """The command that launches the Antigravity CLI, e.g. [/home/u/.local/bin/agy].

    The curl installer puts it at ~/.local/bin/agy, which is often not on the
    PATH of a non-interactive shell, so that file is preferred over whatever
    `agy` a PATH lookup finds. A .py path runs on this interpreter (keeps stub
    tests free of wrapper quoting).
    """
    if explicit:
        if explicit.lower().endswith(".py"):
            return [sys.executable, explicit]
        return [explicit]
    installed = Path.home() / ".local" / "bin" / "agy"
    if installed.is_file():
        return [str(installed)]
    found = shutil.which("agy")
    if found:
        return [found]
    if dry_run:
        return ["agy"]
    raise OrchestratorError(
        "Could not locate the Antigravity CLI (agy). Prerequisite missing? "
        "Install it from https://antigravity.google and " + SIGN_IN_HINT +
        ", or pass --agy-cli <path to agy>.")


def env_drop() -> tuple:
    """Inherited variables removed from every agy child process."""
    return AUTH_SWITCH_ENV + tuple(
        sorted(k for k in os.environ if k.startswith(AUTH_SWITCH_ENV_PREFIX)))


def parse_version(text: str) -> Optional[tuple]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def agy_version(cmd: list, cwd: Path) -> tuple:
    proc = _run(cmd + ["--version"], timeout=60, cwd=cwd, env_extra=dict(AGY_ENV))
    version = parse_version(f"{proc.stdout or ''} {proc.stderr or ''}")
    if version is None or proc.returncode != 0:
        raise OrchestratorError(
            "could not read the Antigravity CLI's version "
            f"(exit {proc.returncode}: {(proc.stdout or proc.stderr or '').strip()[:120]!r})")
    return version


# --------------------------------------------------------------------------
# Catalog and model
# --------------------------------------------------------------------------

def read_catalog(cmd: list, cwd: Path) -> list:
    """The slugs `agy models` lists, in its order. Costs no quota.

    The catalog is also the cheap sign-in check: with no sign-in `agy` either
    says so outright ("Please sign in to view available models", measured
    2026-12-07) or - per an earlier measurement - answers with the
    Hydrogen-only list. Only a live call tells those two apart, which is what
    preflight's probe is for.
    """
    proc = _run(cmd + ["models"], timeout=CHECK_TIMEOUT_SECS, cwd=cwd,
                env_extra=dict(AGY_ENV))
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    slugs = []
    for line in text.splitlines():
        head, sep, tail = line.partition("\t")
        if sep and tail.strip() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", head.strip()):
            slugs.append(head.strip())
    if slugs:
        return slugs
    low = text.lower()
    if any(m in low for m in ("sign in", "log in", "not logged", "authenticat")):
        raise OrchestratorError(
            "the Antigravity CLI is not signed in "
            f"({text.strip()[:160]}) - {SIGN_IN_HINT}")
    raise OrchestratorError(
        f"`agy models` listed no models (exit {proc.returncode}): {text.strip()[:200]}")


@dataclass
class ModelChoice:
    slug: str          # what --model receives, e.g. gemini-4-hydrogen-high
    base: str          # the model without its effort suffix
    effort: str
    note: str = ""     # how it was chosen, for the log and the report


def base_of(slug: str) -> str:
    return slug.rsplit("-", 1)[0]


def resolve_model(setting: Optional[str], effort: str, catalog: list) -> ModelChoice:
    """Which slug reviews.

    setting is unset, "auto" or blank: the first model in MODEL_PREFERENCE the
    catalog lists, at `effort`. Anything else is a pin - a base name
    (gemini-4-hydrogen) or a full slug (gemini-4-hydrogen-xhigh) - and a pin
    the catalog does not list refuses: a run never reviews with a model other
    than the one it was asked for.
    """
    listed = list(catalog)

    def offered(base: str) -> list:
        return sorted(s for s in listed if base_of(s) == base)

    def pick(base: str, eff: str) -> str:
        slug = f"{base}-{eff}"
        if slug in listed:
            return slug
        raise OrchestratorError(
            f"{base} has no '{eff}' effort on this account: agy models offers "
            f"{', '.join(offered(base))}. Set countersign.gemini_effort / "
            "--gemini-effort to one of those.")

    setting = (setting or "").strip()
    if setting and setting.lower() != AUTO_MODEL:
        offered_bases = {base_of(s) for s in listed}
        if setting in listed:                       # a full slug: its effort wins
            return ModelChoice(setting, base_of(setting), setting.rsplit("-", 1)[1],
                               "model and effort pinned by countersign.gemini_model")
        if setting in offered_bases:                # a base name: the effort applies
            return ModelChoice(pick(setting, effort), setting, effort,
                               "model pinned by countersign.gemini_model")
        base, _, eff = setting.rpartition("-")
        if base in offered_bases and eff:           # a slug with an unoffered effort
            return ModelChoice(pick(base, eff), base, eff,
                               "model and effort pinned by countersign.gemini_model")
        raise OrchestratorError(
            f"gemini model {setting!r} is not in this account's catalog. `agy models` "
            f"lists: {', '.join(listed) or 'nothing'}. Gemini 4 Neon and Carbon need "
            f"a paid Google AI Pro or Ultra plan; Hydrogen is on every plan ({MODELS_DOC}). "
            "Set countersign.gemini_model / --gemini-model to a listed model, or to "
            f"'{AUTO_MODEL}' to take the strongest one the account has.")

    missing = [b for b in MODEL_PREFERENCE if not offered(b)]
    for base in MODEL_PREFERENCE:
        if offered(base):
            note = "auto: the strongest model in this account's catalog"
            if missing:
                note += f" ({', '.join(missing)} not offered on this account)"
            return ModelChoice(pick(base, effort), base, effort, note)
    raise OrchestratorError(
        "the account's catalog lists none of the Gemini models countersign knows "
        f"({', '.join(MODEL_PREFERENCE)}): `agy models` lists {', '.join(listed)}. "
        "Set countersign.gemini_model / --gemini-model to one of them explicitly.")


# --------------------------------------------------------------------------
# Quota
# --------------------------------------------------------------------------

def _is_gemini_group(group: dict) -> bool:
    """True when a usage group from `agy usage --json` is the Gemini pool
    (paid accounts also return a separate "Claude and GPT models" group with
    its own weekly/5h buckets, which would otherwise overwrite Gemini's)."""
    name = str(group.get("name") or "").lower()
    if "gemini" in name:
        return True
    for b in group.get("buckets") or []:
        if isinstance(b, dict) and str(b.get("id") or "").lower().startswith("gemini"):
            return True
    return False


def _valid_reset_time(reset_time: str) -> str:
    """Drop epoch-0 placeholders (`1970-01-01T00:00:00Z`) that agy emits for
    untouched buckets."""
    t = (reset_time or "").strip()
    return "" if not t or t.startswith("1970-01-01") else t


def read_quota(cmd: list, cwd: Path) -> dict:
    """`agy usage --json`: {"buckets": [...], "error": ""}. Never raises.

    Costs no quota and leaves no conversation behind. It is NOT a sign-in
    check: signed out it answers SUCCESS with 100% weekly remaining (measured).
    Each bucket is its own 100-point pool; a Free account has only the weekly
    one, paid plans also a five-hour one AND a separate third-party (Claude/GPT)
    group. When a Gemini group is present, only its buckets are kept so
    third-party pools never overwrite or dilute Gemini's quota readings.
    """
    empty = {"buckets": [], "error": ""}
    try:
        proc = _run(cmd + ["usage", "--json"], timeout=CHECK_TIMEOUT_SECS, cwd=cwd,
                    env_extra=dict(AGY_ENV))
    except OrchestratorError as e:
        return {**empty, "error": str(e)}
    data = _loads_cli_json(proc.stdout or "")
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        return {**empty, "error": str((data or {}).get("error")
                                      or (proc.stderr or "").strip()[:200]
                                      or f"exit {proc.returncode}")}
    raw_groups = [g for g in (((data.get("command") or {}).get("data") or {}).get("groups") or [])
                  if isinstance(g, dict)]
    gemini_groups = [g for g in raw_groups if _is_gemini_group(g)]
    groups = gemini_groups or raw_groups
    buckets = []
    for group in groups:
        for b in group.get("buckets") or []:
            if isinstance(b, dict) and b.get("window"):
                buckets.append({
                    "id": b.get("id") or b.get("window"),
                    "name": b.get("name") or b.get("window"),
                    "window": b.get("window"),
                    "remaining_fraction": float(b.get("remaining_fraction", 1.0)),
                    "reset_time": _valid_reset_time(b.get("reset_time") or ""),
                })
    return {"buckets": buckets, "error": ""}


def quota_spent_by_window(before: dict, after: dict) -> dict:
    """Points consumed between two samples, per window (e.g. {"weekly": 0.4,
    "5h": 1.6}). Keeping pools separate prevents mixing weekly and 5-hour
    percentage points into one ambiguous scalar. A bucket that reset in
    between reads as 0.0."""
    by_window: dict = {}
    later = {b["id"]: b for b in after.get("buckets") or []}
    for b in before.get("buckets") or []:
        a = later.get(b["id"])
        if a:
            delta = round(max(0.0, b["remaining_fraction"] - a["remaining_fraction"]) * 100.0, 3)
            key = b["window"] if b["window"] not in by_window else b["id"]
            by_window[key] = delta
    return by_window


def quota_spent(before: dict, after: dict) -> float:
    """Points consumed between two samples, summed over the buckets both
    samples have. A bucket that reset in between reads as 0."""
    return round(sum(quota_spent_by_window(before, after).values()), 3)


def quota_reset_note(quota: dict) -> str:
    parts = []
    for b in quota.get("buckets") or []:
        rem = f"{b['remaining_fraction']:.1%} remaining" if "remaining_fraction" in b else ""
        rt = _valid_reset_time(b.get("reset_time") or "")
        if rem and rt:
            parts.append(f"{b['window']} {rem}, resets {rt}")
        elif rt:
            parts.append(f"{b['window']} resets {rt}")
        elif rem:
            parts.append(f"{b['window']} {rem}")
    return "Antigravity quota (" + ("; ".join(parts) or "no bucket reported") + ")"


def low_quota_warnings(quota: dict) -> list:
    out = []
    for b in quota.get("buckets") or []:
        if b["remaining_fraction"] < LOW_QUOTA_FRACTION:
            out.append(f"Antigravity {b['window']} quota is nearly spent "
                       f"({b['remaining_fraction']:.1%} remaining"
                       + (f", resets {b['reset_time']}" if b.get("reset_time") else "")
                       + ") - a long loop may stop resumable")
    return out


# --------------------------------------------------------------------------
# Zero-quota commands: the print-mode slash commands answer without a model call
# --------------------------------------------------------------------------

def run_slash(cmd: list, name: str, cwd: Path) -> dict:
    """`agy -p /<name> --output-format json` -> its command.data object."""
    proc = _run(cmd + ["-p", f"/{name}", "--output-format", "json"],
                timeout=CHECK_TIMEOUT_SECS, cwd=cwd, env_extra=dict(AGY_ENV))
    data = _loads_cli_json(proc.stdout or "")
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        raise OrchestratorError(
            f"`agy -p /{name}` failed: "
            f"{str((data or {}).get('error') or (proc.stderr or proc.stdout or '').strip()[:200])}")
    return (data.get("command") or {}).get("data") or {}


def effective_config(cmd: list, cwd: Path) -> dict:
    """Every effective setting, as data (`/config`)."""
    config = run_slash(cmd, "config", cwd).get("config")
    return config if isinstance(config, dict) else {}


# --------------------------------------------------------------------------
# The read-only guard
# --------------------------------------------------------------------------

GUARD_SCRIPT = Path(__file__).resolve().parent / "agy_readonly_guard.py"


def guard_command(log_path: Path, mode: str = "readonly") -> str:
    """The one-line command in hooks.json: the guard, on this interpreter."""
    parts = [sys.executable, str(GUARD_SCRIPT)]
    if mode != "readonly":
        parts += ["--mode", mode]
    parts.append(str(log_path))
    return " ".join(shlex.quote(p) for p in parts)


def write_guard_hook(root: Path, log_path: Path, mode: str = "readonly") -> str:
    """Write <root>/.agents/hooks.json with the guard as its one hook and
    return the command it carries. `agy` loads the file from its working
    directory (measured: a git root or a plain directory both work, a nested
    checkout does not), which is why the agent's cwd is always `root`."""
    command = guard_command(log_path, mode=mode)
    hook_name = GUARD_WRITE_HOOK_NAME if mode == "write" else GUARD_HOOK_NAME
    hooks = {hook_name: {"PreToolUse": [{
        "matcher": "*",
        "hooks": [{"type": "command", "timeout": GUARD_TIMEOUT_SECS, "command": command}],
    }]}}
    (root / ".agents").mkdir(parents=True, exist_ok=True)
    (root / ".agents" / "hooks.json").write_text(
        json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
    return command


def guard_status(cmd: list, cwd: Path, expected_command: str,
                 hook_name: str = GUARD_HOOK_NAME) -> tuple:
    """(loaded, detail) from `agy -p /hooks`, run in the workspace.

    The hook must be listed, enabled, loaded from THIS workspace's
    .agents/hooks.json, and carrying the command countersign wrote - a hook
    that fails to execute stops protecting (hooks fail open since 1.5.25), so
    its presence is asserted rather than assumed on every run.
    """
    hooks = run_slash(cmd, "hooks", cwd).get("hooks") or []
    wanted = (Path(cwd) / ".agents" / "hooks.json").resolve()
    for h in hooks if isinstance(hooks, list) else []:
        if not isinstance(h, dict) or h.get("name") != hook_name:
            continue
        if not h.get("enabled", True):
            return False, "it is disabled"
        source = h.get("source")
        if not source or Path(source).resolve() != wanted:
            return False, f"it is loaded from {source}, not from {wanted}"
        commands = [a.get("command") for a in h.get("actions") or []
                    if isinstance(a, dict) and a.get("event") == "PreToolUse"]
        if expected_command not in commands:
            return False, "its command is not the one countersign wrote"
        return True, str(source)
    listed = ", ".join(str(h.get("name")) for h in hooks if isinstance(h, dict)) or "none"
    return False, f"it is not loaded (agy -p /hooks lists: {listed})"


# --------------------------------------------------------------------------
# Environment checks: what a run starts with, all at no quota
# --------------------------------------------------------------------------

@dataclass
class AgyEnv:
    version: Optional[tuple] = None
    catalog: list = field(default_factory=list)
    model: Optional[ModelChoice] = None
    config: dict = field(default_factory=dict)
    guard_source: str = ""
    permissions: Optional[dict] = None
    skills: Optional[dict] = None
    quota: dict = field(default_factory=dict)
    failures: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "version": ".".join(str(n) for n in self.version) if self.version else None,
            "catalog": list(self.catalog),
            "model": self.model.slug if self.model else None,
            "model_note": self.model.note if self.model else "",
            "quota": {b["window"]: round(b["remaining_fraction"], 4)
                      for b in self.quota.get("buckets") or []},
        }


def check_cli(cmd: list, model_setting: Optional[str], effort: str,
              cwd: Optional[Path] = None) -> AgyEnv:
    """The gates that need no workspace: the CLI's version, the account's
    catalog, and the model it resolves to. Run before anything is created on
    disk, so a refused model leaves no empty checkout behind."""
    env = AgyEnv()
    cwd = Path(cwd) if cwd is not None else Path(tempfile.gettempdir())
    try:
        env.version = agy_version(cmd, cwd)
        if env.version < AGY_MIN_VERSION:
            env.failures.append(
                f"agy {'.'.join(map(str, env.version))} is older than "
                f"{'.'.join(map(str, AGY_MIN_VERSION))}, the oldest version countersign supports "
                "(hook failure handling and the default agent mode changed) - update it (`agy update`)")
        elif env.version > tuple(map(int, MEASURED_VERSION.split("."))):
            env.warnings.append(
                f"agy {'.'.join(map(str, env.version))} is newer than the measured "
                f"{MEASURED_VERSION}: behaviours the Gemini reviewer relies on may have changed")
    except OrchestratorError as e:
        env.failures.append(str(e))
    try:
        env.catalog = read_catalog(cmd, cwd)
        env.model = resolve_model(model_setting, effort, env.catalog)
    except OrchestratorError as e:
        env.failures.append(str(e))
    return env


def check_workspace(env: AgyEnv, cmd: list, *, cwd: Path, guard_cmd: str,
                    strict: bool, listings: bool = False,
                    hook_name: str = GUARD_HOOK_NAME) -> AgyEnv:
    """The gates that need the review workspace: the effective settings,
    the guard loaded from it, and the quota baseline.

    `strict` is preflight: "Use AI Credits" switched on refuses the run. In a
    normal run it is a warning, because every call passes
    useG1Credits:false for its own session anyway. `listings` adds the
    /permissions and /skills dumps preflight records."""
    try:
        env.config = effective_config(cmd, cwd)
    except OrchestratorError as e:
        env.failures.append(str(e))
    if env.config.get("useG1Credits") is True:
        text = ('"Use AI Credits" is switched on in agy (the /config row): countersign '
                "calls still pass useG1Credits:false, but your own agy sessions can spend "
                "paid credits - switch it off")
        (env.failures if strict else env.warnings).append(text)
    if listings:
        for name in ("permissions", "skills"):
            try:
                setattr(env, name, run_slash(cmd, name, cwd))
            except OrchestratorError as e:
                env.warnings.append(f"`agy -p /{name}` failed: {e}")
    try:
        loaded, detail = guard_status(cmd, cwd, guard_cmd, hook_name=hook_name)
        if loaded:
            env.guard_source = detail
        else:
            label = ("read-only guard hook" if hook_name == GUARD_HOOK_NAME
                     else f"write guard hook ({hook_name})")
            env.failures.append(
                f"the {label} is not protecting this review workspace: "
                f"{detail}. Without it nothing stops a tool call before it "
                "runs, so the run refuses; re-run to rewrite .agents/hooks.json")
    except OrchestratorError as e:
        env.failures.append(f"could not ask agy which hooks are loaded: {e}")
    env.quota = read_quota(cmd, cwd)
    if env.quota["error"]:
        env.warnings.append(f"`agy usage --json` failed: {env.quota['error']} "
                            "(quota points will not be recorded)")
    env.warnings += low_quota_warnings(env.quota)
    return env


def environment_checks(cmd: list, *, cwd: Path, model_setting: Optional[str], effort: str,
                       guard_cmd: str, strict: bool, listings: bool = False) -> AgyEnv:
    """Both phases at once, for a workspace that already exists."""
    env = check_cli(cmd, model_setting, effort, cwd=cwd)
    if env.failures:
        return env
    return check_workspace(env, cmd, cwd=cwd, guard_cmd=guard_cmd, strict=strict,
                           listings=listings)


# --------------------------------------------------------------------------
# The review workspace
# --------------------------------------------------------------------------

def _git(repo: Path, *argv: str, check: bool = True) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise OrchestratorError(f"git -C {repo} {' '.join(argv[:2])} failed: {e}")
    if check and proc.returncode != 0:
        raise OrchestratorError(
            f"git -C {repo} {' '.join(argv[:2])} failed: "
            f"{(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout


def _git_common_dir(repo: Path) -> Optional[str]:
    try:
        out = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir",
                   check=False).strip()
        return str(Path(out).resolve()) if out else None
    except OrchestratorError:
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class _Writable:
    """`with ws.writable():` - our corner unlocked on entry, read-only again
    on exit, including on an exception."""

    def __init__(self, ws: "ReviewWorkspace"):
        self.ws = ws

    def __enter__(self):
        self.ws._chmod_ours(True)
        return self.ws

    def __exit__(self, *exc):
        self.ws.lock()
        return False


class ReviewWorkspace:
    """The reviewer's private, read-only checkout.

    <root>/.agents/hooks.json   the guard (agy loads it from its cwd = root)
    <root>/countersign/<name>   the plan, or the patch for verify, copied in
    <root>/<repo name>/         one detached git worktree per linked repository
    The root lives OUTSIDE the owner's checkout (~/.countersign/wt/<key>), so
    it is never crawled by another agent's search tools and never shows up as
    an embedded repository. Read-only twice: the guard hook decides what the
    reviewer's tools may do, and the files themselves carry no write
    permission (lock()), so a tool that runs anyway cannot change them. (agy
    itself writes nothing under the root during a call - measured over the
    live checks of 2026-12-07 - which is what allows the whole root to be
    locked.) What the reviewer must leave untouched beyond that: the owner's
    checkouts (HEAD + status + the content of every locally changed file).
    snapshot() before a call and snapshot() after; any difference means the
    reviewer changed something.
    """

    OWN_DIR = "countersign"

    def __init__(self, root: Path):
        self.root = Path(root)
        self.worktrees: dict = {}     # resolved repo path -> its worktree path
        self._placed: dict = {}       # source path -> name under countersign/
        self.locked = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.root.exists():
            self.remove()
        return False

    @classmethod
    def for_run(cls, key_parts: list) -> "ReviewWorkspace":
        """The workspace for one plan in one set of repositories, keyed the way
        ~/.countersign/ws/<hash> is: the same plan and repos always map to the
        same directory, so a resumed conversation finds its files where it
        left them."""
        key = hashlib.md5("|".join(sorted(key_parts)).encode()).hexdigest()[:10]
        return cls(Path.home() / ".countersign" / "wt" / key)

    def ref(self, name: str) -> str:
        """A placed file's path as the reviewer sees it (relative to its cwd)."""
        return f"{self.OWN_DIR}/{name}"

    def ensure(self, repos: list) -> list:
        """Create or reuse the worktrees, each detached at its repo's HEAD and
        clean. Returns what it did, for the log."""
        if os.name == "nt":
            raise OrchestratorError(
                "the Gemini reviewer is not supported on Windows yet: its read-only "
                "guard is a POSIX-shell hook. Use --reviewer glm or claude there.")
        self.root.mkdir(parents=True, exist_ok=True)
        self._unlock_all()            # a previous run, or a crash mid-update, left it locked
        notes = []
        taken: dict = {}
        for repo in repos:
            repo = Path(repo).resolve()
            common = _git_common_dir(repo)
            # --verify: a bare `rev-parse HEAD` echoes "HEAD" on failure
            head = (_git(repo, "rev-parse", "--verify", "HEAD", check=False).strip()
                    if common else "")
            if not head:
                raise OrchestratorError(
                    f"{repo} has no committed revision: the Gemini reviewer checks one "
                    "out to read (commit first, or review with --reviewer glm)")
            name, n = repo.name, 2
            while name in taken and taken[name] != repo:
                name, n = f"{repo.name}-{n}", n + 1
            taken[name] = repo
            worktree = self.root / name
            if worktree.is_symlink():
                worktree.unlink()
            if worktree.exists() and _git_common_dir(worktree) != common:
                notes.append(f"removed {worktree}: it was not a checkout of {repo}")
                shutil.rmtree(worktree, ignore_errors=True)
            if not worktree.exists():
                _git(repo, "worktree", "add", "--force", "--detach", str(worktree), head)
                notes.append(f"{name}: checked out {repo.name}@{head[:10]} "
                             "(detached, read-only)")
            elif _git(worktree, "rev-parse", "HEAD").strip() != head:
                _git(worktree, "checkout", "--detach", head)
                notes.append(f"{name}: moved to {repo.name}@{head[:10]}")
            if _git(worktree, "status", "--porcelain").strip():
                _git(worktree, "checkout", "--", ".")
                _git(worktree, "clean", "-fdx")
                notes.append(f"{name}: discarded changes left in the review checkout")
            self.worktrees[repo] = worktree
        self.lock()
        return notes

    # -- read-only on disk -------------------------------------------------
    # The second layer behind the guard, needing no cooperation from agy: the
    # whole workspace - the checkouts, the document copies, the guard file -
    # is stripped of write permission, so a write from inside a reviewer
    # session fails with "permission denied" even when no hook is loaded (a
    # hook that fails to execute protects nothing, 1.5.25). The engine opens
    # only its own corner (writable()) around its updates, and everything
    # before it deletes anything. A symlink is never followed: a checkout may
    # link to the owner's files, and those are not ours to touch.

    @staticmethod
    def _chmod(path: Path, writable: bool) -> None:
        if path.is_symlink():
            return
        try:
            mode = path.stat().st_mode & 0o7777
            new = (mode | 0o200) if writable else (mode & ~0o222)
            if new != mode:
                path.chmod(new)
        except FileNotFoundError:
            return                     # gone while we walked: nothing left to change
        except OSError as e:
            raise OrchestratorError(
                f"could not make the review workspace {'writable' if writable else 'read-only'} "
                f"({path}: {e}) - the Gemini reviewer needs a filesystem that supports "
                "file permissions")

    def _chmod_tree(self, top: Path, writable: bool) -> None:
        """top and everything below it (top itself, when it is a file)."""
        if top.is_symlink():
            return
        if not top.is_dir():
            self._chmod(top, writable)
            return
        for dirpath, dirnames, filenames in os.walk(top, topdown=True):
            here = Path(dirpath)
            self._chmod(here, writable)
            for name in filenames:
                if not (here / name).is_symlink():
                    self._chmod(here / name, writable)
            dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]

    def _chmod_ours(self, writable: bool) -> None:
        """The root directory itself and everything in it that is not a
        checkout: the guard file and the document copies. A handful of files,
        however large the repositories are."""
        skip = {w.resolve() for w in self.worktrees.values()}
        self._chmod(self.root, writable)
        for entry in self.root.iterdir():
            if entry.resolve() not in skip:
                self._chmod_tree(entry, writable)

    def _unlock_all(self) -> None:
        self._chmod_tree(self.root, True)

    def lock(self) -> None:
        self._chmod_ours(False)
        for worktree in self.worktrees.values():
            self._chmod_tree(worktree, False)
        self.locked = True

    def is_locked(self) -> bool:
        """False when any part of the workspace accepts a write - a crash
        between two engine updates, or a filesystem that ignores the mode."""
        paths = [self.root, self.root / self.OWN_DIR, *self.worktrees.values()]
        try:
            return not any(p.exists() and os.stat(p).st_mode & 0o222 for p in paths)
        except OSError:
            return False

    def writable(self):
        """Context manager: our corner writable inside, read-only again
        after, including on an exception."""
        return _Writable(self)

    def read_only_proof(self) -> list:
        """Try, as this same user, to create a file at the root, in our
        document directory and in every checkout, and to append to the guard
        file. Returns where that SUCCEEDED - empty means the workspace really
        is read-only on disk (root ignores file modes: then nothing is)."""
        leaked = []
        targets = [self.root / "countersign-write-probe",
                   self.root / self.OWN_DIR / "countersign-write-probe"]
        targets += [w / "countersign-write-probe" for w in self.worktrees.values()]
        for target in targets:
            try:
                target.write_text("probe", encoding="utf-8")
            except OSError:
                continue
            leaked.append(str(target))
            try:
                target.unlink()
            except OSError:
                pass
        hook = self.root / ".agents" / "hooks.json"
        try:
            with hook.open("a", encoding="utf-8"):
                leaked.append(f"{hook} (writable)")
        except OSError:
            pass
        return leaked

    def place(self, source: Path, name: Optional[str] = None) -> str:
        """Copy a file of ours in (the plan, an intent doc, a patch) and return
        its workspace-relative reference. The same source keeps its name."""
        source = Path(source)
        if name is None:
            name = self._placed.get(source)
        if name is None:
            name, n = source.name, 2
            while name in self._placed.values():
                name, n = f"{source.stem}-{n}{source.suffix}", n + 1
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        self._placed[source] = name
        return self.ref(name)

    def write_text(self, name: str, text: str) -> str:
        """A file of ours written in place (not copied); returns its
        workspace-relative reference."""
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        return self.ref(name)

    def write_guard(self, log_path: Path) -> str:
        """Install the guard (the first thing written into a workspace), and
        return the command it carries."""
        with self.writable():
            return write_guard_hook(self.root, log_path)

    def write_schema(self, schema: Optional[dict] = None) -> Path:
        with self.writable():
            return write_schema(self.root / self.OWN_DIR, schema)

    def _own_state(self) -> dict:
        """Everything under the root except the worktrees, as path -> content
        hash ("dir" for a directory, "link:<target>" for a symlink)."""
        state = {}
        skip = {w.resolve() for w in self.worktrees.values()}

        def walk(directory: Path, prefix: str) -> None:
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                return
            for entry in entries:
                rel = prefix + entry.name
                try:
                    if entry.is_symlink():
                        state[rel] = "link:" + os.readlink(entry)
                    elif entry.is_dir():
                        if entry.resolve() in skip:
                            continue
                        state[rel] = "dir"
                        walk(entry, rel + "/")
                    elif entry.is_file():
                        state[rel] = _sha256(entry)
                except OSError:
                    state[rel] = "unreadable"

        walk(self.root, "")
        return state

    def snapshot(self, owner_repos: list, ignore: list = ()) -> dict:
        """What the reviewer must leave alone: per worktree HEAD and every
        status entry (untracked and ignored included); the same minus ignored
        entries for the owner's checkouts (an editor may touch those), plus the
        content hash of every file git lists as changed there; and our own
        files under the root.

        `ignore` lists directories of OURS inside an owner's checkout (the
        plan's history dir: the guard's audit log lands there while the
        reviewer runs) - their status entries are left out, or countersign
        would flag its own bookkeeping as the reviewer's doing."""
        snap = {"worktree": {}, "owner": {}, "own": self._own_state()}
        for worktree in self.worktrees.values():
            snap["worktree"][str(worktree)] = (
                _git(worktree, "rev-parse", "HEAD").strip(),
                frozenset(_git(worktree, "status", "--porcelain", "-uall",
                               "--ignored").splitlines()))
        for repo in owner_repos:
            repo = Path(repo)
            prefixes = []
            for d in ignore:
                try:
                    rel = Path(d).resolve().relative_to(repo.resolve()).as_posix()
                except ValueError:
                    continue
                prefixes.append(rel + "/")
            lines = _git(repo, "status", "--porcelain", "-uall", check=False).splitlines()
            kept = [ln for ln in lines
                    if not any(ln[3:].strip('"').startswith(p) for p in prefixes)]
            # The status line of a locally changed file reads the same however
            # its content changes (" M" or "??"), and a new plan is usually an
            # untracked file: hash everything git lists, or a rewrite of one of
            # them during the call would be invisible.
            local = {}
            for ln in kept:
                name = ln[3:].strip('"')
                if " -> " in name:                      # a staged rename: "old -> new"
                    name = name.split(" -> ")[-1]
                try:
                    path = repo / name
                    local[name] = _sha256(path) if path.is_file() else "gone"
                except OSError:
                    local[name] = "unreadable"
            snap["owner"][str(repo)] = (
                _git(repo, "rev-parse", "--verify", "HEAD", check=False).strip(),
                frozenset(kept), local)
        return snap

    @staticmethod
    def changed(before: dict, after: dict) -> list:
        """Differences between two snapshots, as readable lines."""
        diffs = []
        for area, label in (("worktree", "review checkout"), ("owner", "your checkout")):
            b, a = before.get(area) or {}, after.get(area) or {}
            for path, (head, status, *rest) in b.items():
                if path not in a:
                    diffs.append(f"{label} {path}: gone")
                    continue
                new_head, new_status, *new_rest = a[path]
                if new_head != head:
                    diffs.append(f"{label} {path}: HEAD moved {head[:10]} -> {new_head[:10]}")
                fresh = sorted(new_status - status)
                diffs += [f"{label} {path}: {line.strip()}" for line in fresh]
                # content changes of files that were already listed above
                appeared = {ln[3:].strip('"').split(" -> ")[-1] for ln in fresh}
                old_hashes, new_hashes = (rest or [{}])[0], (new_rest or [{}])[0]
                for name in sorted(set(old_hashes) | set(new_hashes)):
                    if name in appeared or old_hashes.get(name) == new_hashes.get(name):
                        continue
                    what = ("modified" if name in old_hashes and name in new_hashes
                            else "created" if name in new_hashes else "removed")
                    diffs.append(f"{label} {path}: {name} (uncommitted file) {what}")
        b, a = before.get("own") or {}, after.get("own") or {}
        for path in sorted(set(b) | set(a)):
            if b.get(path) == a.get(path):
                continue
            what = "created" if path not in b else "removed" if path not in a else "modified"
            diffs.append(f"review workspace: {path} {what}")
        return diffs

    def save_diff(self, history_dir: Path, label: str) -> Optional[Path]:
        """The worktrees' status, working-tree diff and new files: the record
        of what a misbehaving reviewer did."""
        parts = []
        for worktree in self.worktrees.values():
            parts += [f"### {worktree}\n",
                      _git(worktree, "status", "--porcelain", "-uall", check=False),
                      _git(worktree, "diff", check=False)]
            for f in _git(worktree, "ls-files", "--others", "--exclude-standard",
                          check=False).split():
                path = worktree / f
                parts.append(f"\n--- new file: {f} ---\n")
                if path.is_file() and path.stat().st_size < 200_000:
                    parts.append(path.read_text(encoding="utf-8", errors="replace"))
        history_dir.mkdir(parents=True, exist_ok=True)
        out = history_dir / f"agy-repo-change-{label}.diff"
        out.write_text("\n".join(parts) if parts else "(no worktree)\n", encoding="utf-8")
        return out

    def remove(self) -> list:
        """Drop the worktrees and the root. Only for a workspace nothing will
        resume from; what could not be removed comes back as notes."""
        notes = []
        try:
            self._unlock_all()            # nothing can be deleted while read-only
        except OrchestratorError as e:
            notes.append(str(e))
        for repo, worktree in list(self.worktrees.items()):
            if Path(repo).is_dir():
                if worktree.exists():
                    _git(repo, "worktree", "remove", "--force", str(worktree), check=False)
                _git(repo, "worktree", "prune", check=False)
        shutil.rmtree(self.root, ignore_errors=True)
        if self.root.exists():
            notes.append(f"could not remove the review workspace {self.root}")
        self.worktrees.clear()
        return notes


class WriteWorkspace:
    """Isolated writable worktree workspace for Gemini implementation and
    Gemini audit-fix passes.

    <root>/.agents/hooks.json   write-scoped guard (locked read-only on disk)
    <root>/countersign/<name>   placed plan / fix-plan files (locked read-only)
    <root>/<repo name>/         writable detached git worktree per target repo
    The owner's checkout is NEVER edited while Gemini runs; only explicit
    apply (or a verified audit) lands changes into the owner's tree.
    """

    OWN_DIR = "countersign"

    def __init__(self, root: Path):
        self.root = Path(root)
        self.worktrees: dict = {}     # resolved owner repo -> worktree path
        self.bases: dict = {}         # resolved owner repo -> base commit sha
        self._placed: dict = {}

    @classmethod
    def for_run(cls, prefix: str, key_parts: list) -> "WriteWorkspace":
        key = hashlib.md5("|".join(sorted(key_parts)).encode()).hexdigest()[:10]
        return cls(Path.home() / ".countersign" / "wt" / f"{prefix}-{key}")

    def ref(self, name: str) -> str:
        return f"{self.OWN_DIR}/{name}"

    def _chmod_ours(self, writable: bool) -> None:
        skip = {w.resolve() for w in self.worktrees.values()}
        for name in (".agents", self.OWN_DIR):
            p = self.root / name
            if p.exists() and p.resolve() not in skip:
                ReviewWorkspace._chmod_tree(ReviewWorkspace(self.root), p, writable)

    def ensure(self, repos: list, *, reset: bool = False,
               seed_diffs: Optional[dict] = None) -> list:
        """Create or reuse writable detached worktrees for `repos`.

        When `seed_diffs` maps resolved repo -> git diff text (e.g. Claude's
        uncommitted working-tree changes before Gemini applies an audit fix),
        the diff is applied onto a clean checkout and recorded as a temporary
        snapshot commit so `diff_since_base()` isolates the auditor's fix.
        """
        if os.name == "nt":
            raise OrchestratorError(
                "Gemini write workspace is not supported on Windows yet "
                "(POSIX hook). Use --implementer claude or glm there.")
        self.root.mkdir(parents=True, exist_ok=True)
        self._chmod_ours(True)
        notes = []
        taken: dict = {}
        for repo in repos:
            repo = Path(repo).resolve()
            common = _git_common_dir(repo)
            head = (_git(repo, "rev-parse", "--verify", "HEAD", check=False).strip()
                    if common else "")
            if not head:
                raise OrchestratorError(
                    f"{repo} has no committed revision: Gemini needs a committed "
                    "HEAD to branch a worktree from")
            name, n = repo.name, 2
            while name in taken and taken[name] != repo:
                name, n = f"{repo.name}-{n}", n + 1
            taken[name] = repo
            wt = self.root / name
            if wt.is_symlink():
                wt.unlink()
            if wt.exists() and _git_common_dir(wt) != common:
                shutil.rmtree(wt, ignore_errors=True)
            if not wt.exists():
                _git(repo, "worktree", "add", "--force", "--detach", str(wt), head)
                notes.append(f"{name}: checked out {repo.name}@{head[:10]} (writable worktree)")
            elif reset:
                _git(wt, "checkout", "--detach", head)
                _git(wt, "checkout", "--", ".")
                _git(wt, "clean", "-fdx")
                notes.append(f"{name}: reset worktree to {repo.name}@{head[:10]}")
            base_sha = _git(wt, "rev-parse", "HEAD").strip()
            if seed_diffs and repo in seed_diffs and seed_diffs[repo].strip():
                proc = subprocess.run(
                    ["git", "-C", str(wt), "apply", "--whitespace=nowarn", "-"],
                    input=seed_diffs[repo], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60,
                )
                if proc.returncode != 0:
                    raise OrchestratorError(
                        f"could not seed audit-fix worktree for {repo.name}: "
                        f"{(proc.stderr or proc.stdout).strip()[:300]}")
                _git(wt, "add", "-A")
                _git(wt, "-c", "user.name=countersign-temp",
                     "-c", "user.email=countersign@local",
                     "commit", "--allow-empty", "--no-verify",
                     "-m", "countersign pre-fix baseline")
                base_sha = _git(wt, "rev-parse", "HEAD").strip()
                notes.append(f"{name}: seeded uncommitted working-tree state as pre-fix base {base_sha[:10]}")
            self.worktrees[repo] = wt
            self.bases[repo] = base_sha
        return notes

    def write_guard(self, log_path: Path) -> str:
        self._chmod_ours(True)
        cmd = write_guard_hook(self.root, log_path, mode="write")
        self._chmod_ours(False)
        return cmd

    def place(self, source: Path, name: Optional[str] = None) -> str:
        source = Path(source)
        if name is None:
            name = self._placed.get(source) or source.name
        dest = self.root / self.OWN_DIR / name
        self._chmod_ours(True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        self._chmod_ours(False)
        self._placed[source] = name
        return self.ref(name)

    def write_text(self, name: str, text: str) -> str:
        dest = self.root / self.OWN_DIR / name
        self._chmod_ours(True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        self._chmod_ours(False)
        return self.ref(name)

    def collect_diffs(self) -> list:
        """Per-repo base..working-tree diff across all worktrees."""
        out = []
        for repo, wt in self.worktrees.items():
            base = self.bases.get(repo) or _git(wt, "rev-parse", "HEAD").strip()
            _git(wt, "add", "-A", "-N", "--", ".")
            diff = _git(wt, "diff", "--binary", base, "--", ".")
            names = [ln.strip() for ln in _git(
                wt, "diff", "--name-only", base, "--", ".").splitlines() if ln.strip()]
            out.append({
                "repo": repo, "worktree": wt, "base": base,
                "diff": diff, "paths": names,
            })
        return out

    def remove(self) -> list:
        notes = []
        try:
            self._chmod_ours(True)
        except OrchestratorError as e:
            notes.append(str(e))
        for repo, wt in list(self.worktrees.items()):
            if Path(repo).is_dir():
                if wt.exists():
                    _git(repo, "worktree", "remove", "--force", str(wt), check=False)
                _git(repo, "worktree", "prune", check=False)
        shutil.rmtree(self.root, ignore_errors=True)
        if self.root.exists():
            notes.append(f"could not remove write workspace {self.root}")
        self.worktrees.clear()
        self.bases.clear()
        return notes


# --------------------------------------------------------------------------
# Verdict & audit schemas: what `finish` must return
# --------------------------------------------------------------------------

# The fields parse_verdict reads, nothing more. The root must be
# "type": "object" (agy rejects anything else since 1.2.14).
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "revise"]},
        "objections": {"type": "array", "items": {"type": "object", "properties": {
            "severity": {"type": "string", "enum": ["blocking", "minor"]},
            "point": {"type": "string"},
            "suggestion": {"type": "string"},
        }, "required": ["severity", "point", "suggestion"]}},
        "strengths": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "object", "properties": {
            "question": {"type": "string"},
            "why": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "recommendation": {"type": "string"},
        }, "required": ["question", "why", "options", "recommendation"]}},
        "fyi_notes": {"type": "array", "items": {"type": "string"}},
        "repos_touched": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "objections", "strengths", "open_questions",
                 "fyi_notes", "repos_touched", "summary"],
}

DELIBERATION_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "stance": {"type": "string", "enum": ["agree", "dispute", "refine"]},
            "rationale": {"type": "string"},
            "proposed_fix": {"type": "string"},
        }, "required": ["id", "stance", "rationale", "proposed_fix"]}},
        "open_questions": {"type": "array", "items": {"type": "object", "properties": {
            "question": {"type": "string"},
            "why": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "recommendation": {"type": "string"},
        }, "required": ["question", "why", "options", "recommendation"]}},
        "summary": {"type": "string"},
    },
    "required": ["findings", "open_questions", "summary"],
}

AUDIT_DELIBERATION_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "resolved": {"type": "boolean"},
        "agreed_fixes": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "target_files": {"type": "array", "items": {"type": "string"}},
            "description": {"type": "string"},
            "verification": {"type": "string"},
        }, "required": ["id", "target_files", "description", "verification"]}},
        "unresolved": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "point": {"type": "string"},
            "rationale": {"type": "string"},
        }, "required": ["id", "point", "rationale"]}},
        "open_questions": {"type": "array", "items": {"type": "object", "properties": {
            "question": {"type": "string"},
            "why": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
            "recommendation": {"type": "string"},
        }, "required": ["question", "why", "options", "recommendation"]}},
        "summary": {"type": "string"},
    },
    "required": ["resolved", "agreed_fixes", "unresolved", "open_questions", "summary"],
}

FIX_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["agree", "disagree"]},
        "matches_fix_plan": {"type": "boolean"},
        "agreements": {"type": "array", "items": {"type": "string"}},
        "disagreements": {"type": "array", "items": {"type": "object", "properties": {
            "point": {"type": "string"},
            "reason": {"type": "string"},
            "suggested_resolution": {"type": "string"},
        }, "required": ["point", "reason", "suggested_resolution"]}},
        "lessons_learned": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "matches_fix_plan", "agreements", "disagreements",
                 "lessons_learned", "summary"],
}


def write_schema(directory: Path, schema: Optional[dict] = None,
                 filename: str = "agy-verdict-schema.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(schema or VERDICT_SCHEMA, indent=1) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# One call
# --------------------------------------------------------------------------

@dataclass
class AgyResult:
    """What one `agy -p` call produced. The first seven fields are the
    engine's AgentResult contract; the rest only this adapter knows."""
    ok: bool = False
    text: str = ""
    session_id: Optional[str] = None
    usage: dict = field(default_factory=dict)
    stderr: str = ""
    rate_limited: bool = False
    model: Optional[str] = None
    tool_calls: list = field(default_factory=list)     # [{name, state, ran, output, error?}]: one per tool step
    tool_denials: list = field(default_factory=list)   # [{name, by, category, message}]
    tools: list = field(default_factory=list)           # every tool the session was offered
    contaminated: bool = False     # the guard denied a read-only tool: not a review
    session_lost: bool = False     # the conversation id was unknown: not chainable
    failure: str = ""              # auth, quota, model, conversation, settings, timeout, ...
    seconds: float = 0.0


def build_command(cmd: list, prompt: str, *, model: str, schema_path: Optional[Path],
                  conversation_id: Optional[str], timeout: int,
                  settings: Optional[dict] = None, mode: str = "plan") -> list:
    """The argv of one `agy -p` call.

    `-p` takes the very next token as its prompt (and never reads stdin:
    `-p -` sends a one-character prompt), so the prompt follows it directly
    and every other flag comes after. stream-json rather than json: its init
    event carries the model that served the call, and its step_update events
    the tool trail. --mode is sent twice, as itself and as agentMode.
    Never --dangerously-skip-permissions, never --disable-slash-commands (plan
    mode is a slash-command expansion).
    """
    argv = list(cmd) + ["-p", prompt, "--model", model, "--output-format", "stream-json"]
    if schema_path is not None:
        argv += ["--json-schema", str(schema_path)]
    if conversation_id:
        argv += ["--conversation", conversation_id]
    default_settings = PER_CALL_WRITE_SETTINGS if mode == "accept-edits" else PER_CALL_SETTINGS
    argv += ["--mode", mode,
             "--settings", json.dumps(settings or default_settings),
             "--print-timeout", f"{int(timeout)}s"]
    return argv


def parse_stream(stdout: str) -> list:
    """The NDJSON events in a stream-json reply; anything else is dropped."""
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


AUTH_MARKERS = ("authentication failed", "authentication required",
                "authentication expired", "please sign in", "not logged in")
# agy's own quota errors (its changelog: 1.5.25, 1.5.17, 1.2.15). The shared
# markers catch the first two through "usage limit" and "quota"; the credits
# one matches none of them, so all three are named here.
AGY_QUOTA_MARKERS = ("usage limit reached", "exhausted your quota",
                     "credits balance is too low")


def agy_failure_hint(text: str) -> str:
    """Prepend the actionable cause to agy's own error text. The hints carry
    none of the rate-limit markers (_looks_rate_limited), so a sign-in or
    model failure is never retried as a quota hit."""
    s = text or ""
    low = s.lower()
    if any(m in low for m in AUTH_MARKERS):
        return f"the Antigravity CLI is not signed in, or the sign-in expired - {SIGN_IN_HINT}: {s}"
    if "invalid model selection" in low or "not recognized as a known model" in low:
        return ("agy refused the reviewer model: this account's catalog does not list it "
                f"(`agy models`; {MODELS_DOC}). Set countersign.gemini_model / "
                f"--gemini-model to a listed model or '{AUTO_MODEL}': {s}")
    if "invalid --json-schema" in s or "invalid settings" in low or "--settings:" in low:
        return ("agy rejected a flag countersign passed (--settings or --json-schema) - a "
                f"countersign bug on agy {MEASURED_VERSION} or newer, please report it: {s}")
    return s


def classify(error_text: str, stderr_text: str, returncode: int,
             finished_reason: str) -> tuple:
    """(failure, rate_limited, session_lost) for a failed call."""
    whole = f"{error_text}\n{stderr_text}"
    low = whole.lower()
    if any(m in low for m in AUTH_MARKERS):
        return "auth", False, False        # a sign-in failure is never a quota hit
    if re.search(r'conversation "[^"]*" not found', low):
        return "conversation", False, True
    if "invalid model selection" in low or "not recognized as a known model" in low:
        return "model", False, False
    if "invalid --json-schema" in whole or "invalid settings" in low or "--settings:" in low:
        return "settings", False, False
    if finished_reason == "print_timeout":
        return "timeout", False, False
    if any(m in low for m in AGY_QUOTA_MARKERS) or _looks_rate_limited(whole):
        return "quota", True, False        # 5-hour / weekly limit, or AI credits too low
    if returncode == 3:
        return "interrupted", False, False     # AGY_ERROR: cut short after a partial response
    return "error", False, False


def _denial_category(message: str) -> str:
    if DENY_PROTECTED in message:
        return "protected"
    if DENY_OUTSIDE in message or DENY_OUTSIDE_WRITE in message:
        return "outside"
    if DENY_TOOL in message or DENY_TOOL_WRITE in message:
        return "tool"
    return "payload"           # the guard could not read the call: misconfiguration


def map_result(proc, *, requested_model: str, timeout: int,
               allowed_tools=READONLY_TOOLS) -> AgyResult:
    """Turn a finished process into an AgyResult (the envelope mapping)."""
    res = AgyResult()
    events = parse_stream(proc.stdout)
    init = next((e.get("init") for e in events
                 if e.get("event") == "init" and isinstance(e.get("init"), dict)), {})
    result = next((e["result"] for e in reversed(events)
                   if e.get("event") == "result" and isinstance(e.get("result"), dict)), None)
    if result is None:
        # a bare envelope on stdout (the --output-format json shape)
        single = _loads_cli_json(proc.stdout or "")
        if isinstance(single, dict) and ("status" in single or "response" in single):
            result = single
    stderr_text = (proc.stderr or "").strip()
    if result is None:
        # no envelope: a usage error (exit 2), or a flag agy rejected before
        # anything ran (--settings / --json-schema problems are stderr-only)
        res.failure = "usage" if proc.returncode == 2 else \
            classify("", stderr_text, proc.returncode, "")[0]
        res.stderr = agy_failure_hint(
            f"agy exited {proc.returncode} without a result: "
            f"{stderr_text[:600] or (proc.stdout or '').strip()[:600]}")
        return res

    error = str(result.get("error") or "").strip()
    res.ok = proc.returncode == 0 and result.get("status") == "SUCCESS"
    res.session_id = (result.get("conversation_id") or init.get("conversation_id")
                      or "") or None
    res.model = init.get("model") or None
    res.tools = sorted(str(t.get("name") if isinstance(t, dict) else t)
                       for t in init.get("tools") or [])
    usage = result.get("usage") or {}
    res.usage = {k: usage[k] for k in ("input_tokens", "output_tokens", "thinking_tokens",
                                       "cache_read_tokens")
                 if isinstance(usage.get(k), (int, float))}
    res.seconds = float(result.get("duration_seconds") or 0.0)

    # The tool trail. A tool step arrives as several step_update events
    # (ACTIVE, then DONE when it ran or ERROR when it did not; a call that
    # was never executed ends in neither - measured), so the LAST state of a
    # step is the truth: only DONE means the tool ran.
    # `finish` is its own step type (measured) but goes through the PreToolUse
    # hook like any call, so it gets an entry too: a guard that denies it must
    # show up here.
    steps: dict = {}
    for e in events:
        update = e.get("step_update") or {}
        kind = update.get("step_type")
        if e.get("event") != "step_update" or kind not in ("tool", "finish"):
            continue
        info = update.get("tool_info") or {}
        index = update.get("step_index")
        entry = steps.setdefault(index, {"name": update.get("tool_name") or info.get("name") or kind,
                                         "state": None, "ran": False, "output": ""})
        entry["state"] = update.get("state")
        entry["ran"] = update.get("state") == "DONE"
        if info.get("output"):
            entry["output"] = str(info.get("output"))[:200]
        message = str(((info.get("error") or {}).get("message"))
                      or ((update.get("error") or {}).get("message")) or "")
        if update.get("state") == "ERROR" and message:
            entry["error"] = message
    res.tool_calls = list(steps.values())
    for entry in res.tool_calls:
        message = entry.get("error", "")
        if not message:
            continue
        name = entry.get("name")
        denial = {"name": name, "message": message[:300]}
        if "pre-tool hook" in message:
            denial.update(by="hook", category=_denial_category(message))
        elif re.search(r"permission check failed|user denied permission", message, re.I):
            denial["by"] = "permission"       # agy's own layer (what "strict" does headless)
        elif re.search(r"\bEACCES\b|\bEPERM\b|read-only file system|os error 13\b",
                       message):
            denial["by"] = "filesystem"       # the read-only checkout refused the write
        elif re.search(r"denied|not permitted|permission", message, re.I):
            denial["by"] = "permission"
        else:
            denial["by"] = "tool"             # the tool itself failed
        res.tool_denials.append(denial)
    # agy's permission layer records what it refused in the result itself
    # (measured: a strict-mode read denial), and a permission notice on stderr
    for action in result.get("denied_actions") or []:
        name = action.get("action") if isinstance(action, dict) else action
        if not any(d["by"] == "permission" and d.get("name") == name
                   for d in res.tool_denials):
            res.tool_denials.append({"name": str(name) if name else None, "by": "permission",
                                     "message": "denied by agy's permission layer "
                                                "(headless mode cannot prompt for one)"})
    for line in stderr_text.splitlines():
        if re.search(r"denied|not permitted", line, re.I):
            res.tool_denials.append({"name": None, "by": "permission", "message": line[:300]})

    structured = result.get("structured_output")
    # A review is void as a misconfiguration (never chained) when the reviewer
    # could not use a read-only tool it needs: the guard denied one for a
    # reason that is neither "not in the allowlist" nor "outside the
    # workspace" (it could not read the payload), or agy's permission layer
    # denied one and no verdict came out of the turn.
    unreadable = sorted({str(d.get("name")) for d in res.tool_denials
                         if d.get("name") in allowed_tools
                         and ((d["by"] == "hook" and d.get("category") == "payload")
                              or d["by"] == "permission")})
    res.contaminated = any(
        d["by"] == "hook" and d.get("name") in allowed_tools
        and d.get("category") == "payload" for d in res.tool_denials) or (
        bool(unreadable) and not isinstance(structured, dict))

    if res.ok and res.model and res.model != requested_model:
        res.ok, res.failure = False, "model"
        res.stderr = (f"agy served model {res.model}, not the requested {requested_model}: "
                      "the review is not the one that was asked for")
        return res
    if res.contaminated:
        res.ok, res.failure = False, "contaminated"
        blocked_by = [str(d.get("name")) for d in res.tool_denials
                      if d["by"] == "hook" and d.get("category") == "payload"
                      and d.get("name") in allowed_tools]
        if blocked_by:
            text = ("the read-only guard denied " + ", ".join(sorted(set(blocked_by)))
                    + ", a tool it exists to allow")
        else:
            text = ("agy's permission layer denied " + ", ".join(unreadable)
                    + ", a read-only tool the reviewer needs")
        res.stderr = (text + ": countersign misconfiguration, not a review (check that this "
                      "agy version still accepts the per-call settings). The conversation "
                      "is not chained; the next round starts fresh.")
        return res

    if isinstance(structured, dict):
        res.text = json.dumps(structured, ensure_ascii=False)   # the verdict, preferred
    else:
        res.text = str(result.get("response") or "")            # prose when finish did not run
    if res.ok:
        return res

    res.failure, res.rate_limited, res.session_lost = classify(
        error, stderr_text, proc.returncode, str(result.get("finished_reason") or ""))
    detail = error or stderr_text[:800] or f"exit {proc.returncode}"
    if res.failure == "conversation":
        res.stderr = f"agy no longer has this reviewer conversation ({detail[:200]})"
        res.session_id = None
    elif res.failure == "timeout":
        res.stderr = (f"the Gemini reviewer's turn was cut off at the per-call timeout "
                      f"(--timeout {timeout}s): {detail[:400]}")
    else:
        res.stderr = agy_failure_hint(detail[:1500])
    return res


def call_agy(prompt: str, *, cmd: list, cwd: Path, model: str,
             schema_path: Optional[Path] = None, conversation_id: Optional[str] = None,
             timeout: int, settings: Optional[dict] = None,
             mode: str = "plan") -> AgyResult:
    """One `agy -p` call with the whole task."""
    argv = build_command(cmd, prompt, model=model, schema_path=schema_path,
                         conversation_id=conversation_id, timeout=timeout,
                         settings=settings, mode=mode)
    try:
        proc = _run(argv, timeout=timeout + KILL_GRACE_SECS, cwd=cwd,
                    env_extra=dict(AGY_ENV), stdin_text="", env_drop=env_drop())
    except OrchestratorError as e:
        killed = "timed out" in str(e)
        return AgyResult(
            stderr=(f"agy did not stop at --print-timeout and was killed after "
                    f"{timeout + KILL_GRACE_SECS}s" if killed else
                    f"could not run the Antigravity CLI: {e}"),
            failure="timeout" if killed else "launch")
    allowed = WRITE_TOOLS if mode == "accept-edits" else READONLY_TOOLS
    return map_result(proc, requested_model=model, timeout=timeout, allowed_tools=allowed)
