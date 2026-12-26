#!/usr/bin/env python3
"""providers - one adapter per agent CLI, behind one interface.

Every role (drafter, reviewer, implementer, auditor) can be taken by every
provider. The stages in countersign_loop.py and pipeline_stages.py therefore
never ask WHICH provider they talk to; they ask this table for the adapter and
use what it offers:

  hooked_up()   installed and signed in? Costs no model usage.
  ready()       the gates a run starts with (CLI found, checkout prepared)
  prepare()     hand over the plan, brief or diff the way this CLI takes files
  read()        one call that cannot change anything
  edit()        one pass that may change only the checkouts it is given
  finish()      release what the run held, leave the tally in the report
  probe()       preflight's live check

An unknown backend raises; there is no catch-all branch, so a new provider can
never quietly run as another one.

`cl` is the countersign_loop module, passed in rather than imported: it may be
running as __main__, and importing it again would make a second copy.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_client  # noqa: E402
import codex_client  # noqa: E402
import workspaces  # noqa: E402
from schemas import (  # noqa: E402
    AUDIT_DELIBERATION_RESPONSE_SCHEMA,
    DELIBERATION_SCHEMA,
    FIX_CHECK_SCHEMA,
)
from zcode_common import (  # noqa: E402
    OrchestratorError,
    kill_tree,
    log,
    zcode_api_key,
)

HOOK_CHECK_TIMEOUT_SECS = 10
# After these nothing resumes from a review checkout, so it is removed.
TERMINAL_OUTCOMES = ("consensus", "conductor-ended", "verify-clean", "audit-clean",
                     "audit-verified", "implement-done", "replaced")


# --------------------------------------------------------------------------
# What the interface passes around
# --------------------------------------------------------------------------

@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    session_id: Optional[str] = None
    usage: dict = field(default_factory=dict)
    stderr: str = ""
    rate_limited: bool = False
    model: Optional[str] = None   # the model the CLI reported for the call
    tool_denials: list = field(default_factory=list)   # gemini: what the guard blocked
    quota_note: str = ""          # where the quota stands (rate-limited report)
    retries: Optional[int] = None # retries the call was actually given, when not cfg's
    reset_at: Optional[str] = None   # ISO time the limit clears, when the CLI says
    failure: str = ""             # the adapter's own name for what went wrong


@dataclass
class HookStatus:
    """Whether a provider is hooked up: its CLI is installed AND signed in."""
    installed: bool
    signed_in: bool
    reason: str

    @property
    def ok(self) -> bool:
        return self.installed and self.signed_in

    def as_dict(self) -> dict:
        return {"installed": self.installed, "signed_in": self.signed_in,
                "reason": self.reason}


@dataclass
class Prepared:
    """The documents of one call, handed over. A provider that works in its
    own checkout has them as files there (`refs`: source path -> the path the
    prompt should name); the others get `attach` attached or inlined."""
    refs: dict = field(default_factory=dict)
    attach: Optional[Path] = None
    attach_label: str = "DOCUMENT"

    def ref(self, source) -> Optional[str]:
        return self.refs.get(str(source))


def quick_run(cmd: list, *, timeout: float = HOOK_CHECK_TIMEOUT_SECS, env_drop=(),
              env_extra: Optional[dict] = None) -> tuple:
    """(exit code, stdout, stderr) of a short command, killed with everything
    it started when it overruns. Raises OrchestratorError when it cannot run."""
    env = {k: v for k, v in os.environ.items() if k not in set(env_drop)}
    env.update(env_extra or {})
    group = {"start_new_session": True} if os.name != "nt" else {}
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env,
            cwd=tempfile.gettempdir(), **group)
    except OSError as e:
        raise OrchestratorError(f"could not run {Path(cmd[0]).name}: {e}")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        raise OrchestratorError(f"no answer within {timeout:g}s")
    return proc.returncode, out or "", err or ""


# --------------------------------------------------------------------------
# A host's sandbox around the engine itself
# --------------------------------------------------------------------------

HOST_SANDBOX_ADVICE = (
    "a sandbox stopped it, not a sign-in problem: run the engine OUTSIDE the host's sandbox "
    "(in Codex, approve running this command outside the sandbox). If no host sandbox is "
    "involved, this Linux system forbids the unprivileged namespaces the CLI's own sandbox needs")

_CONFIG_DIRS = r"(?:\.claude|\.codex|\.gemini|\.antigravity|\.zcode|\.countersign|\.config)"
_HOST_SANDBOX_SIGNATURES = (
    re.compile(r"(?:EACCES|EROFS|read-only file system|permission denied)[^\n]{0,300}" + _CONFIG_DIRS, re.I),
    re.compile(_CONFIG_DIRS + r"[^\n]{0,300}(?:EACCES|EROFS|read-only file system|permission denied)", re.I),
    re.compile(r"\bENETUNREACH\b|\bEAI_AGAIN\b"),
    re.compile(r"\bbwrap\b|\blandlock\b|\bseccomp\b", re.I),
)


def host_sandbox_env() -> str:
    """The variable that says this engine runs inside a host's sandbox, or ""."""
    for name in ("CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_SANDBOX"):
        if os.environ.get(name, "").strip().lower() not in ("", "0", "false"):
            return name
    return ""


def looks_host_sandbox_blocked(text: str) -> bool:
    return any(p.search(text or "") for p in _HOST_SANDBOX_SIGNATURES)


# --------------------------------------------------------------------------
# The adapters
# --------------------------------------------------------------------------

class Provider:
    """The contract, with the behaviour of a CLI that works directly in the
    directory it is started in and takes documents as attachments."""

    name = ""
    label = ""                       # how messages name it
    family = ""                      # same family = not a second opinion
    aliases: tuple = ()
    usage_key = ""                   # the report's key for its tokens
    max_rate_limit_retries: Optional[int] = None    # None: --max-retries as given
    # Works in checkouts of its own (workspaces.py): documents are files
    # there, and an edit pass needs a WriteWorkspace.
    isolated = False
    # Implements through delegate.py, which keeps its own worktrees.
    delegated = False
    # Its sessions, the host's own chat included, can be forked.
    forks = False
    # Can edit the user's checkout directly (the legacy --verify fixer).
    edits_in_place = False
    # The session recorded by its implement pass can be resumed for the audit.
    resumes_implement_session = True

    def __init__(self, cl, cfg):
        self.cl = cl
        self.cfg = cfg

    # -- finding the CLI ---------------------------------------------------
    @classmethod
    def locate(cls, cl, override: Optional[str], dry_run: bool = False) -> list:
        raise NotImplementedError

    @classmethod
    def hooked_up(cls, cl, override: Optional[str] = None) -> HookStatus:
        raise NotImplementedError

    def override(self) -> Optional[str]:
        return (self.cfg.cli_paths or {}).get(self.name)

    @property
    def cmd(self) -> list:
        raise NotImplementedError

    def resolve(self) -> list:
        """The command, located on first use."""
        raise NotImplementedError

    def version(self) -> Optional[str]:
        try:
            rc, out, err = quick_run(self.resolve() + ["--version"])
        except OrchestratorError:
            return None
        m = re.search(r"\d+\.\d+\.\d+", f"{out} {err}")
        return m.group(0) if m and rc == 0 else None

    # -- what the startup log and the estimate say -------------------------
    def describe(self) -> str:
        return f"{self.name} ({' '.join(self.cmd)})"

    def estimate(self, role: str, rounds: int) -> str:
        return f"{self.usage_key} ~{rounds * 15_000:,} in / ~{rounds * 1_500:,} out (rough)"

    def estimate_note(self) -> str:
        return ""

    def note_model(self, report, res: AgentResult, role: str) -> None:
        if res.model and role not in report.agent_models:
            report.agent_models[role] = f"{self.name} (model: {res.model})"
            log(f"{role} model: {res.model}")

    # -- the calls ---------------------------------------------------------
    def ready(self, report) -> None:
        """What must hold before anything is spent or locked."""
        self.resolve()

    def prepare(self, docs: list = (), attach: Optional[Path] = None,
                attach_label: str = "DOCUMENT") -> Prepared:
        return Prepared(attach=attach, attach_label=attach_label)

    def read(self, prompt: str, *, cwd: Optional[Path] = None, session: Optional[str] = None,
             prepared: Optional[Prepared] = None, schema: Optional[dict] = None,
             timeout: Optional[int] = None, fork: bool = False) -> AgentResult:
        raise NotImplementedError

    def _edit_one(self, prompt: str, cwd: Path, timeout: Optional[int]) -> AgentResult:
        raise NotImplementedError

    def edit(self, prompt, *, worktrees: dict, workspace=None, session: Optional[str] = None,
             timeout: Optional[int] = None, kind: str = "impl", report=None) -> AgentResult:
        """One pass per checkout, each with that checkout as its directory."""
        texts, usage, last = [], {}, None
        for repo, wt in worktrees.items():
            res = self._edit_one(prompt, Path(wt), timeout)
            for k, v in (res.usage or {}).items():
                if isinstance(v, (int, float)):
                    usage[k] = usage.get(k, 0) + v
            if not res.ok:
                res.usage = usage
                res.stderr = f"{Path(repo).name}: {res.stderr or 'empty response'}"
                return res
            texts.append(res.text.strip()[:1000])
            last = res
        return AgentResult(ok=True, text="\n".join(texts), usage=usage,
                           session_id=last.session_id if last else None,
                           model=last.model if last else None)

    def finish(self, report, outcome: str) -> None:
        pass

    def cleanup_review(self) -> None:
        """Drop a review checkout an earlier process of this plan kept."""

    def checkout_names(self) -> dict:
        """{directory name in this provider's checkout: repository name}, in
        lower case, as a verdict's repos_touched is."""
        return {}

    def probe(self, report, probe_dir: Path) -> list:
        """Preflight's live check; returns the failures."""
        raise NotImplementedError


class ClaudeProvider(Provider):
    name = "claude"
    label = "Claude"
    family = "anthropic"
    aliases = ("claude", "claude-code", "claudecode", "anthropic")
    usage_key = "claude"
    edits_in_place = True
    forks = True

    @classmethod
    def locate(cls, cl, override, dry_run=False):
        return cl.resolve_claude_cmd(override, dry_run)

    @classmethod
    def hooked_up(cls, cl, override=None):
        try:
            cmd = cls.locate(cl, override)
        except OrchestratorError:
            return HookStatus(False, False, "the claude CLI is not installed (https://claude.ai/code)")
        rc, out, err = quick_run(cmd + ["auth", "status"])
        data = cl._loads_cli_json(out) if out.strip() else None
        if rc == 0 and (not isinstance(data, dict) or data.get("loggedIn") is True):
            return HookStatus(True, True, "signed in")
        return HookStatus(True, False, "installed, not signed in - run `claude` and sign in")

    @property
    def cmd(self):
        return self.cfg.claude_cmd

    def resolve(self):
        if not self.cfg.claude_cmd:
            self.cfg.claude_cmd = self.locate(self.cl, self.override(), self.cfg.dry_run)
        return self.cfg.claude_cmd

    def read(self, prompt, *, cwd=None, session=None, prepared=None, schema=None,
             timeout=None, fork=False):
        self.resolve()
        if prepared is not None and prepared.attach is not None:
            # no attach mechanism: the document goes into the prompt
            label = prepared.attach_label
            prompt = (f"{prompt}\n\n=== ATTACHED {label} ===\n"
                      + Path(prepared.attach).read_text(encoding="utf-8")
                      + f"\n=== END {label.split(' (')[0]} ===")
        return self.cl.call_claude(prompt, cwd=cwd or self.cfg.repo, cfg=self.cfg,
                                   session_id=session, permission_mode="plan", fork=fork,
                                   timeout=timeout)

    def _edit_one(self, prompt, cwd, timeout):
        self.resolve()
        return self.cl.call_claude(prompt, cwd=cwd, cfg=self.cfg, session_id=None,
                                   permission_mode="acceptEdits", timeout=timeout)

    def edit_in_place(self, prompt: str, *, session: Optional[str], fork: bool,
                      timeout: Optional[int]) -> AgentResult:
        self.resolve()
        return self.cl.call_claude(prompt, cwd=self.cfg.repo, cfg=self.cfg, session_id=session,
                                   permission_mode="acceptEdits", fork=fork, timeout=timeout)

    def probe(self, report, probe_dir):
        return self.cl.claude_preflight(self.cfg, report, probe_dir)


class GeminiProvider(Provider):
    name = "gemini"
    label = "Gemini"
    family = "google"
    aliases = ("gemini", "google", "antigravity", "agy")
    usage_key = "gemini"
    # A quota hit is a five-hour or weekly window: one short retry (a
    # transient limit clears, a spent window does not), never the exponential
    # backoff a per-minute 429 deserves.
    max_rate_limit_retries = 1
    isolated = True

    SCHEMA_FILES = ((DELIBERATION_SCHEMA, "agy-deliberation-schema.json"),
                    (AUDIT_DELIBERATION_RESPONSE_SCHEMA, "agy-audit-delib-response-schema.json"),
                    (FIX_CHECK_SCHEMA, "agy-fix-check-schema.json"))

    @classmethod
    def locate(cls, cl, override, dry_run=False):
        return agy_client.resolve_agy_cmd(override, dry_run)

    @classmethod
    def hooked_up(cls, cl, override=None):
        try:
            cmd = cls.locate(cl, override)
        except OrchestratorError:
            return HookStatus(False, False, "the Antigravity CLI (agy) is not installed "
                                            "(https://antigravity.google)")
        rc, out, err = quick_run(cmd + ["models"], env_drop=agy_client.env_drop(),
                                 env_extra=agy_client.AGY_ENV)
        if agy_client.parse_catalog(f"{out}\n{err}"):
            return HookStatus(True, True, "signed in")
        return HookStatus(True, False, "installed, not signed in - run `agy` once and sign in")

    @property
    def cmd(self):
        return self.cfg.agy_cmd

    def resolve(self):
        if not self.cfg.agy_cmd:
            self.cfg.agy_cmd = self.locate(self.cl, self.override(), self.cfg.dry_run)
        return self.cfg.agy_cmd

    def describe(self):
        return f"gemini (agy: {' '.join(self.cmd)})"

    def estimate(self, role, rounds):
        return "gemini - Antigravity quota points, not tokens (recorded per call)"

    def estimate_note(self):
        return ("gemini: billed to the Antigravity quota, not to tokens - a one-step call "
                "measured 1.2-1.8 points of the weekly bucket on a Free account (2026-12-06). "
                f"Points per call are recorded in {self.cfg.history_dir}/usage.jsonl")

    def note_model(self, report, res, role):
        pass                           # GeminiReviewer._record does, per call

    def _agent(self, report=None):
        """The run's one read-only Gemini, prepared on first use."""
        if self.cfg.gemini is None:
            self.resolve()
            self.cfg.gemini = self.cl.GeminiReviewer.create(
                self.cfg, self.cl.checkout_repos(self.cfg))
        report = report or self.cfg.report
        if report is not None:
            self.cfg.gemini.report = report
        return self.cfg.gemini

    def ready(self, report):
        self._agent(report)

    def prepare(self, docs=(), attach=None, attach_label="DOCUMENT"):
        if self.cfg.dry_run:
            return Prepared()
        g = self._agent()
        files = [*docs, *([attach] if attach is not None else [])]
        return Prepared(refs={str(f): g.place(f) for f in files})

    def read(self, prompt, *, cwd=None, session=None, prepared=None, schema=None,
             timeout=None, fork=False):
        g = self._agent()
        path = None
        if schema is not None:
            name = next((n for s, n in self.SCHEMA_FILES if s is schema),
                        "agy-verdict-schema.json")
            path = g.ws.write_schema(schema, filename=name)
        return g.review(prompt, session, schema=path, timeout=timeout)

    def write_workspace(self, prefix: str, key_parts: list):
        return agy_client.WriteWorkspace.for_run(prefix, key_parts)

    def edit(self, prompt, *, worktrees, workspace=None, session=None, timeout=None,
             kind="impl", report=None):
        """One pass at the workspace root, which holds every checkout, behind
        the write-scoped guard (never --dangerously-skip-permissions)."""
        if workspace is None:
            raise OrchestratorError("a Gemini edit pass requires an isolated WriteWorkspace")
        cfg, cmd = self.cfg, self.resolve()
        env = agy_client.check_cli(cmd, cfg.gemini_model, cfg.gemini_effort)
        if not env.failures:
            guard_cmd = workspace.write_guard(cfg.history_dir / f"agy-{kind}-tool-calls.log")
            env = agy_client.check_workspace(
                env, cmd, cwd=workspace.root, guard_cmd=guard_cmd, strict=False,
                hook_name=agy_client.GUARD_WRITE_HOOK_NAME)
        for w in env.warnings:
            if report is not None and w not in report.warnings:
                report.warnings.append(w)
        if env.failures:
            raise OrchestratorError("; ".join(env.failures))
        quota_before = agy_client.read_quota(cmd, workspace.root)
        res = agy_client.call_agy(
            prompt, cmd=cmd, cwd=workspace.root, model=env.model.slug, schema_path=None,
            conversation_id=session, timeout=timeout or cfg.timeout, mode="accept-edits")
        quota_after = agy_client.read_quota(cmd, workspace.root)
        if report is not None:
            report.gemini = {
                "model": res.model or env.model.slug,
                "workspace": str(workspace.root),
                "tool_calls": len(res.tool_calls),
                "tool_denials": list(res.tool_denials),
                "quota_spent": dict(agy_client.quota_spent_by_window(quota_before, quota_after)),
            }
        return AgentResult(
            ok=res.ok, text=res.text, session_id=res.session_id, usage=res.usage,
            stderr=res.stderr, rate_limited=res.rate_limited, model=res.model or env.model.slug,
            tool_denials=res.tool_denials, retries=0, failure=res.failure,
            quota_note=agy_client.quota_reset_note(quota_after) if res.rate_limited else "",
            reset_at=agy_client.quota_reset_at(quota_after) if res.rate_limited else None)

    def finish(self, report, outcome):
        if self.cfg.gemini is not None:
            self.cfg.gemini.finish(report, outcome)
            self.cfg.gemini = None

    def cleanup_review(self):
        ws = agy_client.ReviewWorkspace.for_run(self.cl.checkout_key(self.cfg))
        _drop_kept_checkout(ws, self.name, self.cl.checkout_repos(self.cfg))

    def checkout_names(self):
        g = self.cfg.gemini
        return _checkout_names(g.ws) if g else {}

    def probe(self, report, probe_dir):
        return self.cl.gemini_preflight(self.cfg, report, probe_dir)


class GlmProvider(Provider):
    name = "glm"
    label = "GLM"
    family = "zai"
    aliases = ("glm", "zcode", "z.ai", "zai")
    # The usage report is keyed by the CLI that spent the tokens, and that
    # contract predates the reviewer choice: glm's tokens are "zcode".
    usage_key = "zcode"
    delegated = True
    resumes_implement_session = False     # a delegate run id, not a session

    @classmethod
    def locate(cls, cl, override, dry_run=False):
        return cl.resolve_zcode_cmd(override, dry_run)

    @classmethod
    def hooked_up(cls, cl, override=None):
        try:
            cmd = cls.locate(cl, override)
        except OrchestratorError as e:
            if "node is required" in str(e):
                return HookStatus(True, False, "node is needed to run zcode.cjs and is not on PATH")
            return HookStatus(False, False, "the ZCode CLI is not installed (https://z.ai)")
        if len(cmd) == 1:
            # resolve_zcode_cmd's last resort, the Electron desktop binary, or
            # an explicit wrapper: only the latter can answer headless prompts
            if not override:
                return HookStatus(False, False, "only the ZCode desktop app was found; its "
                                                "headless zcode.cjs bundle is missing")
        v2 = Path.home() / ".zcode" / "v2"
        if (zcode_api_key() or (v2 / "credentials.json").is_file()
                or (v2 / "provider_config.json").is_file()):
            return HookStatus(True, True, "credentials present")
        return HookStatus(True, False, "installed, not signed in - run `zcode login`")

    @property
    def cmd(self):
        return self.cfg.zcode_cmd

    def resolve(self):
        if not self.cfg.zcode_cmd:
            self.cfg.zcode_cmd = self.locate(self.cl, self.override(), self.cfg.dry_run)
        return self.cfg.zcode_cmd

    def version(self):
        return None                    # the bundle reports none headlessly

    def estimate(self, role, rounds):
        return f"zcode ~{rounds * 13_000:,} in / ~{rounds * 1_000:,} out (measured basis)"

    def note_model(self, report, res, role):
        self.cl.note_reviewer_model(report, res.session_id)

    def ready(self, report):
        self.resolve()
        if self.cfg.dry_run:
            return
        pin = self.cl.zcode_configured_model()
        log(f"glm model pin (from ~/.zcode/cli/config.json): {pin}" if pin else
            "glm model pin: unset (CLI default; the actual model is logged after the first call)")
        if not self.cfg.api_key:
            log("WARNING: no ZCODE_API_KEY found (env or ~/.zcode/v2/config.json); "
                "glm calls will likely fail.")

    def read(self, prompt, *, cwd=None, session=None, prepared=None, schema=None,
             timeout=None, fork=False):
        self.resolve()
        return self.cl.call_zcode(prompt, cwd=cwd or self.cfg.repo, cfg=self.cfg,
                                  attach=prepared.attach if prepared else None,
                                  session_id=session, mode="plan")

    def _edit_one(self, prompt, cwd, timeout):
        self.resolve()
        return self.cl.call_zcode(prompt, cwd=cwd, cfg=self.cfg, mode="yolo")

    def probe(self, report, probe_dir):
        return self.cl.zcode_preflight(self.cfg, report, probe_dir)


class CodexProvider(Provider):
    name = "codex"
    label = "Codex"
    family = "openai"
    aliases = ("codex", "codex-cli", "openai", "gpt", "chatgpt")
    usage_key = "codex"
    max_rate_limit_retries = codex_client.CODEX_MAX_RETRIES
    isolated = True

    def __init__(self, cl, cfg):
        super().__init__(cl, cfg)
        self.ws = None               # the review checkout, once prepared
        self.repos: list = []
        self.owned = True
        self.calls = self.commands = 0
        self.sessions: list = []
        self.sandboxes: list = []
        self.notes: list = []
        self.edit_root: Optional[str] = None
        self._version: Optional[str] = None

    @classmethod
    def locate(cls, cl, override, dry_run=False):
        return codex_client.resolve_codex_cmd(override, dry_run)

    @classmethod
    def hooked_up(cls, cl, override=None):
        try:
            cmd = cls.locate(cl, override)
        except OrchestratorError:
            return HookStatus(False, False, "the Codex CLI is not installed "
                                            "(https://developers.openai.com/codex/cli)")
        rc, out, err = quick_run(cmd + ["login", "status"], env_drop=codex_client.env_drop())
        if rc == 0:
            return HookStatus(True, True, "signed in")
        if looks_host_sandbox_blocked(f"{out}\n{err}"):
            return HookStatus(True, False, f"the sign-in check failed: {HOST_SANDBOX_ADVICE}")
        return HookStatus(True, False, "installed, not signed in - run `codex login`")

    @property
    def cmd(self):
        return self.cfg.codex_cmd

    def resolve(self):
        if not self.cfg.codex_cmd:
            self.cfg.codex_cmd = self.locate(self.cl, self.override(), self.cfg.dry_run)
        return self.cfg.codex_cmd

    def _note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)
            log(f"codex: {text}")

    def _check_version(self) -> None:
        if self._version is None:
            self._version = self.version() or ""
            log(f"codex: version {self._version or 'unknown'} "
                f"(measured on {codex_client.MEASURED_VERSION})")
            warning = codex_client.version_warning(self._version)
            if warning:
                self._note(warning)

    def open(self, repos: list, root: Optional[Path] = None) -> None:
        """Check the CLI out, then the repositories. No model usage."""
        if self.ws is not None:
            return
        status = self.hooked_up(self.cl, self.override())
        if not status.ok:
            raise OrchestratorError(f"Codex cannot run: {status.reason}")
        self._check_version()
        self.repos = [Path(r).resolve() for r in repos]
        self.owned = root is None
        ws = (workspaces.ReviewWorkspace(root) if root is not None else
              workspaces.ReviewWorkspace.for_run(self.cl.checkout_key(self.cfg), prefix="codex"))
        ws.RECORD_PREFIX = "codex"
        self.ws = ws
        for note in ws.ensure(self.repos):
            log(f"codex review workspace: {note}")
        leaked = ws.read_only_proof()
        if leaked:
            raise OrchestratorError(
                "the Codex review workspace is not read-only on disk - a write succeeded at "
                + ", ".join(leaked)
                + " (a filesystem that ignores permissions, or countersign running as root)")

    def ready(self, report):
        self.open(self.cl.checkout_repos(self.cfg))

    def prepare(self, docs=(), attach=None, attach_label="DOCUMENT"):
        if self.cfg.dry_run:
            return Prepared()
        self.ready(None)
        files = [*docs, *([attach] if attach is not None else [])]
        return Prepared(refs={str(f): self.ws.place(f) for f in files})

    def _workspace_note(self) -> str:
        names = ", ".join(w.name for w in self.ws.worktrees.values())
        where = (f"The repositories are checked out here under their own names ({names}) at "
                 "their committed revision: check the document's assumptions against the code and "
                 "cite file:line. " if names else
                 "It holds only the documents named above, no repository. ")
        return ("\n\nWorkspace: this directory is a read-only checkout prepared for this task. "
                + where + "Paths named above are relative to this directory. You may run "
                "read-only shell commands inside it (ls, rg, sed -n, git-free reads). Do not try to "
                "change, create or delete any file, and do not look outside this directory.")

    def _call(self, prompt: str, *, sandbox: str, workspace: Path, session: Optional[str],
              schema: Optional[dict], timeout: Optional[int], guard=None) -> AgentResult:
        """A turn, with one retry of a short rate limit and a fresh session
        when the recorded one is gone. `guard` runs it between snapshots."""
        cfg = self.cfg
        retries = min(cfg.max_retries, self.max_rate_limit_retries)
        attempt = 0
        while True:
            def turn():
                return codex_client.call_codex(
                    prompt, cmd=self.resolve(), workspace=workspace, sandbox=sandbox,
                    schema=schema, session=session, model=cfg.codex_model,
                    effort=cfg.codex_effort, timeout=timeout or cfg.timeout)
            self.calls += 1
            res = guard(turn) if guard else turn()
            self.commands += res.commands
            if res.session_id and res.session_id not in self.sessions and res.ok:
                self.sessions.append(res.session_id)
            if sandbox not in self.sandboxes:
                self.sandboxes.append(sandbox)
            u = res.usage
            log(f"codex: {u.get('input_tokens', 0):,} in / {u.get('output_tokens', 0):,} out; "
                f"{res.commands} command(s) in {res.seconds:.0f}s"
                + (f" [{res.failure or 'failed'}]" if not res.ok else ""))
            if not res.ok and res.failure == "session-lost" and session:
                self._note(f"Codex no longer has the session {session}: this round starts a "
                           "fresh one")
                session = None
                continue
            if not (res.rate_limited and attempt < retries):
                break
            delay = codex_client.retry_delay(res, cfg.retry_base_delay)
            if delay is None:
                break
            attempt += 1
            log(f"codex: rate/quota limited, waiting {delay:.0f}s (retry {attempt}/{retries})")
            time.sleep(delay)
        if not res.ok and (res.failure == "sandbox" or (
                host_sandbox_env() and (res.failure == "network"
                                        or looks_host_sandbox_blocked(res.stderr)))):
            res.stderr = f"{res.stderr} - {HOST_SANDBOX_ADVICE}"
            res.failure = "host-sandbox-blocked"
        return AgentResult(
            ok=res.ok, text=res.text, session_id=res.session_id, usage=res.usage,
            stderr=res.stderr, rate_limited=res.rate_limited, retries=attempt,
            model=cfg.codex_model, failure=res.failure, reset_at=res.reset_at,
            quota_note=((f"the ChatGPT plan's Codex windows (resets {res.reset_at})"
                         if res.reset_at else "the ChatGPT plan's Codex windows")
                        if res.rate_limited else ""))

    def read(self, prompt, *, cwd=None, session=None, prepared=None, schema=None,
             timeout=None, fork=False):
        self.ready(None)
        ignore = [self.cfg.history_dir]

        def guarded(turn):
            if not self.ws.is_locked():
                self.ws.lock()
            before = self.ws.snapshot(self.repos, ignore=ignore)
            res = turn()
            moved = self.ws.changed(before, self.ws.snapshot(self.repos, ignore=ignore))
            if moved:
                saved = self.ws.save_diff(self.cfg.history_dir, f"call{self.calls:02d}")
                res.ok, res.rate_limited, res.failure = False, False, "repo-change"
                res.stderr = ("Codex changed a checkout it must not touch - this round is void "
                              "and nothing it said counts: " + "; ".join(moved[:8])
                              + (f" (record: {saved})" if saved else ""))
            return res

        return self._call(prompt + self._workspace_note(), sandbox="read-only",
                          workspace=self.ws.root, session=session, schema=schema,
                          timeout=timeout, guard=guarded)

    def write_workspace(self, prefix: str, key_parts: list):
        return workspaces.WriteWorkspace.for_run(f"codex-{prefix}", key_parts)

    def edit(self, prompt, *, worktrees, workspace=None, session=None, timeout=None,
             kind="impl", report=None):
        """One pass at the workspace root, which holds every checkout. The
        sandbox confines writes to it and keeps the network off; the caller
        (pipeline_stages._run_isolated_edit) proves the owner's side untouched."""
        if workspace is None:
            raise OrchestratorError("a Codex edit pass requires an isolated WriteWorkspace")
        self._check_version()
        self.edit_root = str(workspace.root)
        workspace.lock()
        return self._call(prompt, sandbox="workspace-write", workspace=workspace.root,
                          session=session, schema=None, timeout=timeout)

    def finish(self, report, outcome):
        for note in self.notes:
            if note not in report.warnings:
                report.warnings.append(note)
        kept = None
        if self.ws is not None and self.owned and self.ws.root.exists():
            # only a session that can be resumed is worth keeping a checkout for
            if self.sessions and outcome not in TERMINAL_OUTCOMES:
                kept = str(self.ws.root)
                log(f"codex review workspace kept at {kept} (a re-run resumes the session "
                    "there; delete the directory if you will not re-run)")
            else:
                left = self.ws.remove()
                log("codex review workspace removed" + (f" ({'; '.join(left)})" if left else ""))
        if self.calls or self._version is not None:
            model = self.cfg.codex_model or "Codex default"
            report.codex = {
                "version": self._version or None, "model": self.cfg.codex_model,
                "effort": self.cfg.codex_effort,
                "session": self.sessions[-1] if self.sessions else None,
                "sessions": list(self.sessions), "sandbox": list(self.sandboxes),
                "workspace": kept or self.edit_root, "calls": self.calls,
                "commands": self.commands, "notes": list(self.notes)}
            report.agent_models.setdefault("codex", f"codex (model: {model})")
        self.ws = None

    def cleanup_review(self):
        ws = workspaces.ReviewWorkspace.for_run(self.cl.checkout_key(self.cfg), prefix="codex")
        _drop_kept_checkout(ws, self.name, self.cl.checkout_repos(self.cfg))

    def checkout_names(self):
        return _checkout_names(self.ws) if self.ws else {}

    def probe(self, report, probe_dir):
        return self.cl.codex_preflight(self.cfg, report, probe_dir)


def _checkout_names(ws) -> dict:
    return {w.name.lower(): Path(r).name.lower() for r, w in ws.worktrees.items()}


def _drop_kept_checkout(ws, name: str, repos: list) -> None:
    if not ws.root.exists():
        return
    ws.load()
    if not ws.worktrees:
        # made before the names were stored: they were the repositories' own
        ws.worktrees = {Path(r).resolve(): ws.root / Path(r).name for r in repos
                        if (ws.root / Path(r).name / ".git").exists()}
    notes = ws.remove()
    log(f"{name} review workspace removed" + (f" ({'; '.join(notes)})" if notes else ""))


# The table, in the order messages list the providers.
ADAPTERS = {p.name: p for p in (GlmProvider, GeminiProvider, ClaudeProvider, CodexProvider)}


def adapter(name: str):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise OrchestratorError(
            f"unknown provider {name!r} - expected one of {', '.join(ADAPTERS)}")


def new_usage() -> dict:
    """The report's per-CLI usage buckets."""
    return {p.usage_key: {} for p in ADAPTERS.values()}


def add_usage(usage_by_agent: dict, usage: dict, backend: str) -> None:
    bucket = usage_by_agent.setdefault(adapter(backend).usage_key, {})
    for k, v in (usage or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            bucket[k] = bucket.get(k, 0) + v


class Registry:
    """The adapters one run uses, made on first use and finished together."""

    def __init__(self, cl, cfg):
        self.cl, self.cfg = cl, cfg
        self._made: dict = {}

    def get(self, name: str) -> Provider:
        if name not in self._made:
            self._made[name] = adapter(name)(self.cl, self.cfg)
        return self._made[name]

    def close(self, name: str, report, outcome: str) -> None:
        """Finish one provider early (failover): nothing resumes from it."""
        p = self._made.pop(name, None)
        if p is not None:
            p.finish(report, outcome)

    def finish(self, report, outcome: str) -> None:
        """Every adapter the run used; one that fails must not keep the
        others' checkouts locked."""
        for name, p in list(self._made.items()):
            try:
                p.finish(report, outcome)
            except (OrchestratorError, OSError) as e:
                log(f"WARNING: could not finish {name}: {e}")

    def cleanup_reviews(self) -> None:
        for name in ADAPTERS:
            self.get(name).cleanup_review()


# --------------------------------------------------------------------------
# Hooked-up checks
# --------------------------------------------------------------------------

class HookChecks:
    """Runs the checks concurrently, once per provider and run. One that
    errors or times out counts as not hooked up, with the reason."""

    def __init__(self, cl, cli_paths: Optional[dict] = None):
        self.cl, self.cli_paths = cl, cli_paths or {}
        self.results: dict = {}

    def _one(self, name: str) -> HookStatus:
        try:
            return adapter(name).hooked_up(self.cl, self.cli_paths.get(name))
        except Exception as e:                   # noqa: BLE001 - a check never stops a run
            return HookStatus(True, False, f"the sign-in check failed: {e}")

    def run(self, names=None) -> dict:
        names = list(ADAPTERS if names is None else names)
        todo = [n for n in names if n not in self.results]
        if todo:
            with ThreadPoolExecutor(max_workers=len(todo)) as pool:
                self.results.update(zip(todo, pool.map(self._one, todo)))
        return {n: self.results[n] for n in names}

    def ok(self, name: str) -> bool:
        return self.run([name])[name].ok

    def as_dict(self) -> dict:
        return {n: s.as_dict() for n, s in self.results.items()}

