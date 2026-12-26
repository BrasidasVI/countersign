#!/usr/bin/env python3
"""countersign_loop - the multi-provider engine behind the countersign plugin.

Roles, not products:
  - The INTERACTIVE session (Claude Code, Codex or Antigravity) is the
    conductor: it holds the conversation context and owns the plan document.
  - This engine runs the stages headlessly. Claude, Codex, Gemini and GLM can
    each draft, review, implement or audit; scripts/providers.py has one
    adapter per CLI, and no stage tests for a provider's name.
  - skills/countersign/SKILL.md is the glue: it tells the interactive session
    how to prepare inputs (plan file + context brief) and how to mediate this
    engine's exit states back into the conversation.

Input contract: the plan document ALREADY EXISTS on disk (the interactive
session wrote it). This engine never drafts from scratch.

Verify mode (--verify, 0.8.0): the positional file is the CONSENSUS INTENT
doc. The engine diffs every linked repo from the merge-base with its
default branch through the working tree (committed, uncommitted and
intent-to-add untracked changes; countersign's own artifacts excluded),
reviews the diff against the intent doc with the same verdict schema -
BLOCKING objections gate the loop, minors are recorded and ride into the
commit message - has a forked headless claude fix the working tree between
rounds, and on a clean review COMMITS each touched repo: refusing
main/master before any staging, never pushing. Reviewer seeding is per
stage: verify resumes its own verify-review-iter-* sessions, never the
consensus stage's review-iter-* ones.

Reviewer choice (0.14.0): there is no built-in default. In order: --reviewer;
the reviewer of the review in progress; countersign.reviewer;
countersign.reviewer_priority; the only other provider hooked up. With several
and nothing said, the engine stops with exit 9 and the chat asks. A lower
priority takes over only on a usage limit (scripts/selection.py).
Codex and Gemini read a private read-only checkout of the repos, and a call
that changed anything in it is void (scripts/workspaces.py).

Invocation (what the plugin command runs):
  python3 countersign_loop.py PLAN.md \
      --link-repo <backend> --link-repo <frontend> \
      [--context-brief brief.md] [--decisions decisions.json] \
      [--reviewer NAME] [--fork-session-id <sid>] [--implement] [--max-iterations N] ...

Output contract (stable, machine-read by the plugin command):
  - stdout: exactly ONE compact JSON line, the RunReport, on every exit path.
  - stderr: human-readable progress logs (also streamed to the chat).
  - exit codes: 0 consensus | 2 error/rate-limited | 3 no-consensus |
    4 blocked-on-human (questions need answers -> --decisions) |
    5 blocked-on-branch (implement target on main/master; nothing edited) |
    6 verify-no-consensus (--verify: blocking diff objections remain) |
    7 awaiting-conductor (--step: one round done) |
    8 audit deliberation without agreement |
    9 needs-provider-choice (ask the user, re-run with --reviewer/--auditor).
  - a revise reply that is a fraction of the plan's size is treated as a
    truncated output turn: one re-ask, then outcome "revise-truncated" with
    the plan file left untouched at its last good state.
  - SIGTERM/SIGHUP unwind cleanly (outcome "interrupted"): lock released,
    plan left at its last fully-written version (plan writes are atomic).
    SIGKILL strands the lock, and the next run automatically takes over a
    lock whose recorded holder PID is dead.

Human-in-the-loop surfaces (all mediated by the interactive session):
  - Open questions (product/company decisions): the loop STOPS, exit 4,
    questions land in <history>/open-questions.json; the chat collects the
    human's answers, writes decisions.json, re-runs with --decisions.
    Answers are CUMULATIVE across rounds: settled decisions persist in
    <history>/settled-decisions.json and merge with the --decisions file
    (same question in both: the file's answer wins).
  - Branch safety: implement passes refuse main/master before any edit.
  - Git: nothing is ever pushed. Only a clean --verify or an agreed audit
    commits, on a feature branch, and --no-commit turns that off.

Usage limits (5-hour and weekly plan windows):
  - per-call rate/quota detection with exponential backoff (--max-retries);
    an un-clearable limit exits outcome="rate-limited" with the run's state
    persisted (plan snapshots + sessions in <history>) so a later re-run
    continues rather than re-spending earlier iterations.
  - a pre-run cost estimate is logged; per-agent token totals are reported.
  - revise/fixer calls fork the invoking conversation or run fresh per the
    measured --fork-policy (default auto, 0.9.0): the engine compares the
    cost of re-sending the transcript (cold first read, warm subsequent
    rounds, tool-output fraction as a context-density proxy) against the
    reconstruction it would re-send fresh (plan/intent + objections + brief)
    and picks with a logged rationale; a tool-output-heavy transcript always
    goes fresh; --fork-session-id forces a fork, --no-fork forces fresh.
  - the reviewer CHAINS by default (--strategy chained): every round resumes
    its own prior session, within a run and across re-runs (decisions /
    rate-limit / interrupted resumes), so earlier rounds' context is kept and
    paid for once instead of re-derived per round; --strategy fresh restores
    fully independent reviews.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

EXIT_CONSENSUS = 0
EXIT_ERROR = 2
EXIT_NO_CONSENSUS = 3
EXIT_BLOCKED_ON_HUMAN = 4
EXIT_BLOCKED_ON_BRANCH = 5
EXIT_VERIFY_NO_CONSENSUS = 6
EXIT_AWAITING_CONDUCTOR = 7
EXIT_AUDIT_DISPUTED = 8
EXIT_NEEDS_PROVIDER_CHOICE = 9     # several providers could take the role: ask the user

DEFAULT_MAX_ITERATIONS = 5
DEFAULT_VERIFY_ITERATIONS = 3
DEFAULT_DELIBERATION_ROUNDS = 3
VERIFY_DIFF_ATTACH_CAP_CHARS = 120_000   # above this, the diff is reviewed per file
COMMIT_TRAILER = "countersign: verified"
DEFAULT_TIMEOUT_SECS = 1800
# DEFAULT_TIMEOUT_SECS is per agent call, and the revise/fix windows are
# multiples of it (REVISE_TIMEOUT_*). 900 killed live GLM-5.4 reviews at the
# 15-min mark (measured 2026-12-04: review rounds 6-25 min, backend implement
# passes 27-29 min).

# The ZCode-CLI helper layer (resolver, provider env, healing, model/effort
# descriptors, rate-limit markers, heartbeat-wrapped _run, JSON/usage
# extraction) moved unchanged into zcode_common.py (delegate plan, section 1);
# re-exported here so today's tests and callers keep working.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from zcode_common import (  # noqa: E402
    DEFAULT_HEARTBEAT_SECS,
    HEARTBEAT_SECS,
    OrchestratorError,
    RATE_LIMIT_MARKERS,
    ZCODE_CLI_CONFIG_DEFAULTS,
    _loads_cli_json,
    _looks_rate_limited,
    _node_prefix,
    _preview_cmd,
    _run,
    _zcode_explicit_cmd,
    _zcode_failure_hint,
    _zcode_provider_env,
    extract_json_object,
    heal_zcode_cli_config,
    log,
    resolve_zcode_cmd,
    set_heartbeat_secs,
    zcode_api_key,
    zcode_configured_model,
    zcode_model_desc,
    zcode_usage_entry,
)
import agy_client  # noqa: E402  (same directory; the Gemini adapter's CLI side)
import pipeline_roles  # noqa: E402  (role routing, state persistence, deliberative audit)
import pipeline_stages  # noqa: E402  (stepped review, role-routed impl, deliberative audit)
import providers  # noqa: E402  (one adapter per agent CLI)
import selection  # noqa: E402  (who reviews, who audits)
import workspaces  # noqa: E402  (the isolated checkouts)
from providers import AgentResult  # noqa: E402
from schemas import VERDICT_SCHEMA  # noqa: E402

REVIEWER_BACKENDS = selection.reviewer_backends()


def same_model_family(a: str, b: str) -> bool:
    return pipeline_roles.same_model_family(a, b)

# A revise pass must re-emit the COMPLETE document (the prompt says so); the
# protocol never licenses removal. Live runs on a ~158KB plan showed the
# drafting agent's output turn truncating silently (1677 -> 626 lines, whole
# mechanisms gone) - the next review then flagged the lost content as gaps.
# Below REFUSE a "revision" is never written; between WARN and REFUSE, lost
# section headings are surfaced to the human instead.
REVISE_SHRINK_REFUSE_RATIO = 0.60
REVISE_SHRINK_WARN_RATIO = 0.85
REVISE_FEASIBILITY_WARN_CHARS = 100_000   # ~25k output tokens per revise turn

# Fork policy (0.9.0): deterministic fork-vs-fresh for headless drafter/fixer
# calls. Forking re-sends the whole invoking transcript as input - the first
# read at full price (the prompt cache is always cold at invocation start),
# later rounds at the assumed warm multiplier. Fresh re-sends only the
# reconstruction (plan/intent + objections + brief) each round.
FORK_POLICY_TOKENS_PER_CHAR = 0.25
FORK_POLICY_CACHE_WARM_MULT = 0.1        # cached-input price multiplier (assumed)
FORK_POLICY_MARGIN = 1.5                 # indifference margin; near-tie favors fork
FORK_POLICY_TOOL_FRAC_MAX = 0.5          # above this, the transcript is payload, not context
REVISE_TIMEOUT_STEP_CHARS = 40_000        # one extra --timeout per this many chars
REVISE_TIMEOUT_MAX_MULTIPLE = 6
TRUNCATION_RETRY_NOTE = (
    "\n\nIMPORTANT: your PREVIOUS reply was TRUNCATED - it was only a fraction "
    "of the length of the current plan. Output the COMPLETE revised plan "
    "document: every section, nothing omitted, no summaries in place of "
    "content. If the document is too long for one reply, say so explicitly "
    "instead of silently cutting it.")


# --------------------------------------------------------------------------
# CLI / credential resolution
# --------------------------------------------------------------------------

def resolve_claude_cmd(explicit: Optional[str], dry_run: bool) -> list[str]:
    if explicit:
        if explicit.lower().endswith(".py"):
            return [sys.executable, explicit]
        return [explicit]
    found = shutil.which("claude")
    # The Windows installer may ship a .cmd shim, a .exe, or both. Either launches
    # fine via subprocess in most setups; prefer .exe when present, and let
    # `--preflight` prove launchability empirically rather than trusting the guess.
    exe = shutil.which("claude.exe")
    if exe:
        return [exe]
    if found:
        return [found]
    if dry_run:
        return ["claude"]
    raise OrchestratorError(
        "Could not locate the claude CLI. Prerequisite missing? Install Claude Code "
        "from https://claude.ai/code and log in once ('claude' at a terminal), "
        "or pass --claude-cli <path>."
    )


# The bundled headless CLI's startup failures that preflight can heal or hint
# (see zcode_common for the provider/env layer). 0.16.9 added two more
# setup-failure shapes: the provider-catalog search failing (its path guess is
# broken for the Linux /opt layout) and an account-less model registry
# ("Select a model before continuing" - the headless CLI needs its own
# `zcode login`).
def _is_zcode_cli_config_error(stderr: str) -> bool:
    s = stderr or ""
    return ("Model config is missing" in s or "is missing baseURL" in s
            or "Select a model before continuing" in s
            or "Built-in Provider Config" in s)


# --------------------------------------------------------------------------
# Synthetic workspace (both repos visible, nothing else granted)
# --------------------------------------------------------------------------

def _remove_link(link: Path) -> None:
    """Remove a junction/symlink WITHOUT touching its target's contents.
    shutil.rmtree must never be used here: on Windows it follows junctions."""
    try:
        os.lstat(link)          # raises FileNotFoundError if nothing is there
    except OSError:
        return
    if link.is_symlink() or link.is_file():
        link.unlink()
    else:
        os.rmdir(link)          # junction / dir-symlink: removes the link only


def build_workspace(repo_paths: list[Path]) -> Path:
    """Build (or reuse) ~/.countersign/ws/<hash>/ containing a link to each repo.

    Pure Python on POSIX (symlinks); PowerShell junctions on Windows (junctions
    need no developer mode and no admin). Agents run with cwd = this workspace,
    so they see exactly the linked repos and nothing else beside them.
    """
    resolved = [p.resolve() for p in repo_paths]
    for p in resolved:
        if not p.is_dir():
            raise OrchestratorError(f"--link-repo {p} is not a directory")
    key = hashlib.md5("|".join(sorted(str(p) for p in resolved)).encode()).hexdigest()[:10]
    ws = Path.home() / ".countersign" / "ws" / key
    ws.mkdir(parents=True, exist_ok=True)
    for rp in resolved:
        link = ws / rp.name
        if link.exists() and link.is_dir():
            continue            # healthy link already in place
        _remove_link(link)      # dangling/damaged link: drop and recreate
        if os.name == "nt":
            ps = ("New-Item -ItemType Junction -Path "
                  f"'{str(link)}' -Target '{str(rp)}' | Out-Null")
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True, text=True, timeout=60)
            except (subprocess.TimeoutExpired, OSError) as e:
                if link.exists() and link.is_dir():
                    pass            # lost a creation race with a concurrent run; link is healthy
                else:
                    raise OrchestratorError(f"could not create junction {link} -> {rp}: {e}")
            if proc.returncode != 0 and not (link.exists() and link.is_dir()):
                raise OrchestratorError(
                    f"could not create junction {link} -> {rp}: "
                    f"{(proc.stderr or '').strip()[:200]}")
        else:
            try:
                os.symlink(rp, link)
            except FileExistsError:
                if not link.is_dir():
                    raise OrchestratorError(f"could not create symlink {link} -> {rp}")
            except OSError as e:
                raise OrchestratorError(f"could not create symlink {link} -> {rp}: {e}")
    return ws


def locate_invocation_transcript(cwd: Path, nonce: Optional[str] = None
                                 ) -> tuple[Optional[str], Optional[Path]]:
    """(sessionId, transcript path) of the interactive chat that invoked this
    run - the same lookup discover_current_claude_session performs, but also
    returning the transcript FILE so the fork policy can measure what
    forking would actually re-send."""
    root = Path.home() / ".claude" / "projects"
    encoded = re.sub(r"[^A-Za-z0-9-]", "-", str(cwd))
    proj = root / encoded
    if not proj.is_dir():
        return None, None
    transcripts = sorted(proj.glob("*.jsonl"))
    chosen: Optional[Path] = None
    if nonce:
        for t in transcripts:
            try:
                text = t.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if nonce in text:
                chosen = t
                break
        if chosen is None:
            return None, None
    else:
        if not transcripts:
            return None, None
        chosen = max(transcripts, key=lambda p: p.stat().st_mtime)
    try:
        first = chosen.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        sid = json.loads(first).get("sessionId")
        return (str(sid) if sid else None), chosen
    except (OSError, IndexError, ValueError):
        return None, chosen


def discover_current_claude_session(cwd: Path,
                                    nonce: Optional[str] = None) -> Optional[str]:
    """Session ID of the interactive Claude Code session that invoked this run.

    Claude Code stores one transcript per session at
    ~/.claude/projects/<cwd with non-alphanumerics as '-'>/<session-uuid>.jsonl.

    With a nonce: return the session whose transcript CONTAINS it. The plugin
    command embeds a unique nonce in this engine's own command line, and that
    command line is recorded in the invoking chat's transcript before the
    engine runs - so a nonce match identifies the invoking chat exactly, with
    no newest-transcript guesswork (two sessions in one repo can otherwise
    fork the wrong conversation).

    Without a nonce: fall back to the most recently modified transcript
    (best-effort). Returns None when nothing plausible is found."""
    return locate_invocation_transcript(cwd, nonce)[0]


# --------------------------------------------------------------------------
# Fork policy: deterministic fork-vs-fresh for headless drafter/fixer calls
# --------------------------------------------------------------------------

@dataclass
class ForkDecision:
    fork: bool
    reason: str
    fork_cost: int = 0     # est. input tokens: cold first read + warm rounds
    fresh_cost: int = 0    # est. input tokens: reconstruction each round


def measure_transcript(path: Path) -> tuple[int, float]:
    """(bytes, tool-output fraction) in one pass. A line counts as tool
    output when it carries a tool_result marker: implementation sessions
    bloat with tool output while design discussions are mostly text, so the
    fraction is the policy's proxy for how much of a transcript is decision
    context versus payload."""
    total = 0
    tool = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            total += len(line)
            if '"tool_result"' in line or '"toolUseResult"' in line:
                tool += len(line)
    return total, (tool / total if total else 0.0)


def decide_fork_vs_fresh(*, policy: str, fork_target: bool, explicit: bool,
                         transcript: Optional[Path], plan_chars: int,
                         objections_chars: int, brief_chars: int,
                         rounds_left: int) -> ForkDecision:
    """FORK when its estimated input cost beats a fresh session within the
    indifference margin; FRESH on a clear cost loss or a payload-heavy
    transcript. Explicit --fork-session-id always forks; --fork-policy
    fork/fresh force the mode."""
    R = max(1, int((plan_chars + objections_chars + brief_chars)
                   * FORK_POLICY_TOKENS_PER_CHAR))
    fresh_cost = max(1, rounds_left * R)
    if policy == "fresh" or not fork_target:
        return ForkDecision(False, "forced fresh" if policy == "fresh"
                            else "no fork target", 0, fresh_cost)
    if explicit:
        return ForkDecision(True, "explicit --fork-session-id", 0, fresh_cost)
    if transcript is None or not transcript.is_file():
        return ForkDecision(False, "fork target has no measurable transcript",
                            0, fresh_cost)
    total_bytes, tool_frac = measure_transcript(transcript)
    T = max(1, int(total_bytes * FORK_POLICY_TOKENS_PER_CHAR))
    fork_cost = T + rounds_left * int(T * FORK_POLICY_CACHE_WARM_MULT)
    if tool_frac > FORK_POLICY_TOOL_FRAC_MAX:
        return ForkDecision(
            False, f"tool-output-heavy transcript ({tool_frac:.0%}) - little "
            "decision context per token", fork_cost, fresh_cost)
    if fork_cost <= fresh_cost * FORK_POLICY_MARGIN:
        return ForkDecision(
            True, f"fork ~{fork_cost:,} tok vs fresh ~{fresh_cost:,} tok - "
            "within the indifference margin, fork's context fidelity wins",
            fork_cost, fresh_cost)
    return ForkDecision(
        False, f"fork ~{fork_cost:,} tok vs fresh ~{fresh_cost:,} tok - the "
        "cold transcript read dominates", fork_cost, fresh_cost)


# --------------------------------------------------------------------------
# Review invariants
# --------------------------------------------------------------------------

# Substantive consensus criteria: without these, live testing showed the reviewer
# letting "no new tests needed" pass as a minor nit and "deploy directly to
# production" go entirely unchallenged. Invariant violations are ALWAYS blocking.
DEFAULT_REVIEW_RULES = """\
- Test coverage: the plan must justify its test strategy; "no tests needed" is \
only acceptable with a concrete argument for why the change cannot regress.
- Rollout safety: the plan must not deploy or merge directly to production; \
rollout must go through a non-production branch or environment first.
- Repo verification: the plan must not assume specific files, functions, or \
frameworks exist without stating how that will be verified in the repository \
before implementation.
"""


def load_review_rules(path: Optional[str], replace_defaults: bool = False) -> str:
    """Rules from --review-rules ADD to the built-in invariants by default, so a \
    project checklist (e.g. one for your own app) layers on top of them; pass \
    --replace-default-rules to use the file's rules alone."""
    if not path:
        return DEFAULT_REVIEW_RULES
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError as e:
        raise OrchestratorError(f"Could not read --review-rules file {path}: {e}")
    if not text:
        raise OrchestratorError(f"--review-rules file {path} is empty")
    if replace_defaults:
        return text + "\n"
    return DEFAULT_REVIEW_RULES + "\n" + text + "\n"


# --------------------------------------------------------------------------
# Agent calls
# --------------------------------------------------------------------------

def _invoke_with_retries(fn, *, cfg, label: str) -> AgentResult:
    """Run an agent call, retrying with exponential backoff on rate/quota signals.

    Short 429s clear within the backoff window. A spent 5h/weekly coding-plan
    window will NOT clear - it exhausts the retries and returns with
    rate_limited=True so callers exit with an honest "rate-limited" outcome
    instead of a generic failure.
    """
    attempt = 0
    while True:
        try:
            res = fn()
        except OrchestratorError as e:
            res = AgentResult(ok=False, stderr=str(e))
        if res.ok or not _looks_rate_limited(res.stderr):
            return res
        if attempt >= cfg.max_retries:
            res.rate_limited = True
            return res
        delay = cfg.retry_base_delay * (2 ** attempt)
        log(f"{label}: rate/quota limited, backing off {delay}s "
            f"(retry {attempt + 1}/{cfg.max_retries}): {res.stderr[:120]}")
        time.sleep(delay)
        attempt += 1


def call_zcode(prompt: str, *, cwd: Path, cfg, attach: Optional[Path] = None,
               session_id: Optional[str] = None, mode: str = "plan") -> AgentResult:
    return _invoke_with_retries(
        lambda: _call_zcode_once(prompt, cwd=cwd, cfg=cfg, attach=attach,
                                 session_id=session_id, mode=mode),
        cfg=cfg, label="zcode")


def _call_zcode_once(prompt: str, *, cwd: Path, cfg, attach: Optional[Path] = None,
                     session_id: Optional[str] = None, mode: str = "plan") -> AgentResult:
    cmd = cfg.zcode_cmd + [
        "--prompt", prompt,
        "--json", "--mode", mode, "--no-color",
    ]
    if attach is not None:
        cmd += ["--attach", str(attach)]
    if session_id:
        cmd += ["--resume", session_id]
    env_extra = _zcode_provider_env(cfg)
    if cfg.api_key:
        env_extra["ZCODE_API_KEY"] = cfg.api_key
    proc = _run(cmd, timeout=cfg.timeout, cwd=cwd, env_extra=env_extra)
    if proc.returncode != 0:
        return AgentResult(ok=False, stderr=_zcode_failure_hint(proc.stderr.strip())[:2000])
    data = _loads_cli_json(proc.stdout)
    if data is None:
        return AgentResult(ok=False, stderr="zcode stdout was not JSON: " + proc.stdout[:500])
    return AgentResult(
        ok=True,
        text=data.get("response", ""),
        session_id=data.get("sessionId"),
        usage=zcode_usage_entry(data),
    )


def call_claude(prompt: str, *, cwd: Path, cfg, session_id: Optional[str] = None,
                permission_mode: str = "plan", fork: bool = False,
                timeout: Optional[int] = None) -> AgentResult:
    return _invoke_with_retries(
        lambda: _call_claude_once(prompt, cwd=cwd, cfg=cfg, session_id=session_id,
                                  permission_mode=permission_mode, fork=fork,
                                  timeout=timeout),
        cfg=cfg, label="claude")


def _call_claude_once(prompt: str, *, cwd: Path, cfg, session_id: Optional[str] = None,
                      permission_mode: str = "plan", fork: bool = False,
                      timeout: Optional[int] = None) -> AgentResult:
    # Prompt goes via stdin: plan documents can exceed Windows argv limits.
    cmd = cfg.claude_cmd + ["-p", "--output-format", "json"]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    if session_id:
        cmd += ["--resume", session_id]
        if fork:
            # Branch the resumed session instead of appending to it: lets revise
            # calls inherit an interactive conversation's context without ever
            # touching the live session. Available since Claude Code 2.1.x.
            cmd += ["--fork-session"]
    proc = _run(cmd, timeout=timeout or cfg.timeout, cwd=cwd, env_extra={}, stdin_text=prompt)
    # In -p --output-format json mode Claude Code reports its errors as a JSON
    # object on STDOUT and exits non-zero - stderr stays empty. That is how the
    # monthly spend-limit failure arrives, so the error text must be recovered
    # from stdout: both for the log (it used to read "empty response") and for
    # the rate-limit check, which otherwise never sees a usage limit.
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if proc.stdout.strip():
            data = _loads_cli_json(proc.stdout)
            detail = str((data or {}).get("result")
                         or (data or {}).get("error") or "").strip()
            if detail:
                err = f"{detail}\n{err}".strip()
        return AgentResult(ok=False, stderr=err[:2000])
    data = _loads_cli_json(proc.stdout)
    if data is not None:
        if data.get("is_error"):
            # Exit 0 but the CLI flagged the turn as failed: the result field
            # carries the error text, never a usable plan/verdict.
            return AgentResult(ok=False, stderr=str(
                data.get("result") or data.get("error")
                or "claude reported an error").strip()[:2000])
        return AgentResult(
            ok=True,
            text=data.get("result", ""),
            session_id=data.get("session_id"),
            usage=data.get("usage", {}) or {},
            model=(str(data["model"]) if data.get("model") else None),
        )
    # Non-JSON stdout: treat the whole stdout as the result text.
    return AgentResult(ok=True, text=proc.stdout.strip())


def _preview_cmd(cmd: list[str]) -> str:
    return " ".join(cmd[:2]) + f" ... ({len(cmd)} args)"


# --------------------------------------------------------------------------
# Consensus protocol
# --------------------------------------------------------------------------

def _brief_section(brief_text: str) -> str:
    return ("\n=== HUMAN CONTEXT BRIEF (written by the interactive session; "
            "authoritative intent, constraints, and in-chat decisions) ===\n"
            + brief_text.strip() + "\n=== END CONTEXT BRIEF ===\n")


def build_review_prompt(plan_name: str, rules_text: str, brief_text: str = "",
                        settled: Optional[dict] = None,
                        doc_ref: Optional[str] = None,
                        prior_objections: Optional[list] = None) -> str:
    # Prompt shape validated live against ZCode 0.16.3; the invariant block and the
    # open_questions channel were added after live testing showed plans passing with
    # unchallenged rollout risks and silently-made product decisions.
    # doc_ref: the plan is a file in the reviewer's workspace rather than an
    # attachment (an isolated reviewer reads a checkout of the repository itself).
    # prior_objections: what the previous round raised, for a reviewer with no
    # memory of it (another provider took over, or its session is gone).
    if doc_ref:
        opening = ("You are the reviewing agent in a two-agent consensus workflow. "
                   f"Review the plan document {plan_name}. Its full text is the file "
                   f"{doc_ref} in this workspace: read it completely before "
                   "reviewing.\n")
    else:
        opening = ("You are the reviewing agent in a two-agent consensus workflow. "
                   f"Review the attached plan document ({plan_name}).\n")
    base = (
        opening
        + "\n"
        + "Respond with ONLY a single JSON object, no markdown fences, "
        "no prose before or after it:\n"
        '{"verdict": "approve" or "revise", '
        '"objections": [{"severity": "blocking" or "minor", '
        '"point": "1-3 sentences: what is wrong and why it matters", '
        '"suggestion": "the concrete change that would resolve it"}], '
        '"strengths": ["what the plan does right and why it matters - concrete validation, not flattery"], '
        '"open_questions": [{"question": "a decision only the human product owner can make", '
        '"why": "what it affects", "options": ["realistic option", "..."], '
        '"recommendation": "your recommended option and one-line reason"}], '
        '"fyi_notes": ["observation the human should be aware of, 1-2 sentences"], '
        '"repos_touched": ["name of each repo under the workspace whose files the plan modifies"], '
        '"summary": "a few sentences of overall assessment"}\n'
        "\n"
        "Rules:\n"
        "- repos_touched must list every repo (by directory name) the plan's "
        "file-level changes live in - it drives which repos get implementation "
        "passes.\n"
        '- verdict "approve" ONLY if there are zero objections of ANY severity '
        "(blocking and minor) AND open_questions is empty. If you have minor "
        'suggestions, verdict is "revise" and the drafter will address them.\n'
        "- Every objection must be concrete, actionable, and about the plan content.\n"
        "- Do not try to read any .git directory or file: git metadata is not "
        "available in this workspace, and the attempt is refused. Review the "
        "working files.\n"
        "- Product and company-direction decisions (pricing, target users, scope, "
        "roadmap priorities, public commitments, vendor or cost commitments, legal "
        "or compliance posture) belong to the human, not to either agent. If the "
        "plan silently makes one, add it to open_questions. If the plan defers one, "
        "keep it in open_questions. Technical decisions are the drafter's to make - "
        "never send those to open_questions.\n"
        "- Borderline technical choices with notable cost, vendor, or architecture "
        "implications (e.g. reusing an existing integration path vs adding a new "
        "one) may be surfaced in fyi_notes so the human stays aware; fyi_notes "
        "never block consensus and never require a decision.\n"
        "- Substance first, but do flag ambiguities, contradictions, or unclear "
        "contracts that would force an implementer to guess.\n"
        "- strengths is positive validation for the HUMAN (what held up, so they "
        "stop second-guessing it) - it never affects the verdict and is never sent "
        "to the drafting agent. When you approve, list at least two concrete "
        "strengths unless there is genuinely nothing worth validating.\n"
        "- You are not just a gatekeeper: actively look for ways to IMPROVE the "
        "design - simpler alternatives, missed edge cases, a sharper test "
        "strategy, clearer contracts, better resilience or performance. Raise "
        "each as a 'minor' objection with the concrete improvement in "
        "suggestion (blocking only if the plan's approach is materially "
        "deficient). A thorough review with many suggestions beats a polite "
        "short one; approving with zero suggestions must mean you genuinely "
        "could not find any - but every suggestion must be one genuinely worth "
        "making, not a nitpick invented to avoid approving.\n"
        "\n"
        "Required invariants - a plan that violates ANY of these MUST get verdict "
        '"revise" with the violation reported as a BLOCKING objection:\n'
        f"{rules_text}"
    )
    if brief_text:
        base += "\n" + _brief_section(brief_text)
    if settled:
        base += (
            "\nSettled human decisions (authoritative; do NOT re-open these, re-ask "
            "them, or object to them):\n"
            + "".join(f"- Q: {q}\n  A: {a}\n" for q, a in settled.items())
        )
    if prior_objections:
        base += (
            "\nPrior objections (raised in the previous round, by a reviewer whose session you "
            "do not have; the plan has been revised since). Check that each one is resolved, "
            "and raise again only what is not:\n"
            + json.dumps(prior_objections, indent=2, ensure_ascii=False) + "\n")
    return base


def build_revise_prompt(plan_text: str, objections_json: str, brief_text: str = "",
                        settled: Optional[dict] = None) -> str:
    base = (
        "You are the drafting agent in a two-agent consensus workflow. A reviewer "
        "examined your plan and returned the JSON below.\n"
        "\n"
        "=== CURRENT PLAN ===\n"
        f"{plan_text}\n"
        "=== END PLAN ===\n"
        "\n"
        f"=== REVIEWER OBJECTIONS (JSON) ===\n{objections_json}\n=== END OBJECTIONS ===\n"
        "\n"
        "Produce the COMPLETE revised plan document that resolves every blocking "
        "objection and every minor objection. Where a minor objection seems "
        "genuinely wrong, adjust the plan so the underlying concern is addressed "
        "anyway rather than ignoring it. Output only the revised plan document "
        "itself, no commentary."
    )
    if brief_text:
        base += "\n" + _brief_section(brief_text)
    if settled:
        base += (
            "\n=== HUMAN DECISIONS (settled by the product owner; treat as final "
            "requirements, incorporate fully, do not revisit or re-list as open "
            "questions) ===\n"
            + "".join(f"- Q: {q}\n  A: {a}\n" for q, a in settled.items())
            + "=== END DECISIONS ==="
        )
    return base


def build_implement_prompt(plan_path: Path, target_repo: Path,
                           all_targets: Optional[list] = None) -> str:
    # Absolute plan path: the implementation runs in a different working directory
    # (the workspace) than the one holding the real plan document.
    scope = ""
    if all_targets and len(all_targets) > 1:
        others = ", ".join(str(t) for t in all_targets if t != target_repo)
        scope = (
            f" This working directory ({target_repo}) is one of {len(all_targets)} "
            f"repositories this plan spans; the others ({others}) are handled in "
            "separate passes. Implement ONLY the parts of the plan that belong in "
            "this repository; record any cross-repo contracts in "
            "IMPLEMENTATION-NOTES.md rather than stubbing them."
        )
    return (
        f"Implement the plan in {plan_path} in this repository now. Follow it "
        "exactly. Where the plan is ambiguous, choose the simplest option and "
        "record the decision in IMPLEMENTATION-NOTES.md. Run the tests the plan "
        "specifies if the environment allows it." + scope
    )


@dataclass
class Verdict:
    approve: bool
    raw_ok: bool
    blocking: list
    minor: list
    open_questions: list
    fyi_notes: list
    strengths: list
    repos_touched: list
    summary: str
    raw: str


@dataclass
class RevisionGate:
    refused: bool
    detail: str = ""
    warnings: list = field(default_factory=list)


def _markdown_headings(text: str) -> set:
    """Normalized section headings, ignoring fenced code blocks."""
    out, in_fence = set(), False
    for ln in text.splitlines():
        stripped = ln.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and stripped.startswith("#"):
            title = re.sub(r"\s+", " ", stripped.lstrip("#").strip()).strip().lower()
            if title:
                out.add(title)
    return out


def check_revision_preserves_content(old: str, new: str) -> RevisionGate:
    """A revise pass re-emits the COMPLETE plan; nothing in the protocol
    licenses removal. A 'revision' that is a small fraction of the old size,
    or that drops whole sections, is a truncated output turn until proven
    otherwise - the failure looks identical to a legitimate tighten pass, so
    the gate errs toward refusal: large removals are the HUMAN's edit to make
    in-chat, never the loop's. Refused output is never written; the plan
    stays at its last good state (plan-v*.md snapshots are the record)."""
    if not old or not new:
        return RevisionGate(False)
    ratio = len(new) / len(old)
    warnings = []
    if ratio < REVISE_SHRINK_WARN_RATIO:
        lost = sorted(_markdown_headings(old) - _markdown_headings(new))
        if lost:
            names = "; ".join(lost[:5]) + ("..." if len(lost) > 5 else "")
            warnings.append(
                f"revision dropped {len(lost)} section heading(s) ({names}) and "
                f"shrank to {ratio:.0%} of the previous size - verify no specified "
                "content was lost (plan-v*.md snapshots are the record)")
    if ratio < REVISE_SHRINK_REFUSE_RATIO:
        return RevisionGate(
            True,
            detail=(f"the revision is {len(new):,} chars vs the plan's "
                    f"{len(old):,} ({ratio:.0%})"),
            warnings=warnings)
    return RevisionGate(False, warnings=warnings)


def parse_verdict(text: str) -> Verdict:
    """Interpret the reviewer reply. Unparseable output is NEVER treated as approval."""
    data = extract_json_object(text)
    if data is None:
        return Verdict(False, False, [{"severity": "blocking",
                                       "point": "Reviewer output was not valid JSON; "
                                                "treated as a blocking objection for safety."}],
                       [], [], [], [], [], "unparseable reviewer output", text)
    verdict = str(data.get("verdict", "revise")).lower()
    blocking, minor = [], []
    for ob in data.get("objections", []) or []:
        if not isinstance(ob, dict):
            continue
        sev = str(ob.get("severity", "blocking")).lower()
        point = str(ob.get("point", "")).strip()
        if not point:
            continue
        # Unknown severity is counted as blocking: fail toward 'revise', never approval.
        entry = {"severity": sev, "point": point}
        suggestion = str(ob.get("suggestion", "")).strip()
        if suggestion:
            entry["suggestion"] = suggestion
        (minor if sev == "minor" else blocking).append(entry)
    open_questions = []
    for q in data.get("open_questions", []) or []:
        if not isinstance(q, dict):
            continue
        question = str(q.get("question", "")).strip()
        if not question:
            continue
        open_questions.append({
            "question": question,
            "why": str(q.get("why", "")).strip(),
            "options": [str(o).strip() for o in (q.get("options") or []) if str(o).strip()],
            "recommendation": str(q.get("recommendation", "")).strip(),
        })
    repos_touched = []
    for r in data.get("repos_touched", []) or []:
        r = str(r).strip().strip("/").lower()
        if r:
            repos_touched.append(r)
    fyi_notes = []
    for n in data.get("fyi_notes", []) or []:
        if isinstance(n, dict):
            note = str(n.get("note") or n.get("text") or "").strip()
        else:
            note = str(n).strip()
        if note:
            fyi_notes.append(note)
    strengths = []
    for s in data.get("strengths", []) or []:
        if isinstance(s, dict):
            s = str(s.get("note") or s.get("text") or s.get("point") or "").strip()
        else:
            s = str(s).strip()
        if s:
            strengths.append(s)
    # approve here covers blocking objections and open questions only; the loop
    # separately requires zero minor objections before declaring consensus (an
    # approve-with-minors verdict sends those minors back for one more revise
    # round). fyi_notes and strengths never affect approval - awareness only.
    approve = verdict == "approve" and not blocking and not open_questions
    return Verdict(approve, True, blocking, minor, open_questions, fyi_notes, strengths,
                   repos_touched, str(data.get("summary", "")), text)


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

@dataclass
class Config:
    api_key: Optional[str]
    repo: Path
    plan_path: Path
    history_dir: Path
    max_iterations: int
    timeout: int
    strategy: str          # "fresh" | "chained"
    dry_run: bool
    report: Optional["RunReport"] = None
    review_rules: str = ""
    brief_text: str = ""
    decisions_file: Optional[str] = None
    fork_session_id: Optional[str] = None
    max_retries: int = 2
    retry_base_delay: int = 30
    review_parse_retries: int = 1
    implement_repos: list = field(default_factory=list)
    link_repos: list = field(default_factory=list)   # resolved real repo paths (verify)
    fork_policy: str = "auto"              # "auto" | "fork" | "fresh"
    fork_transcript: Optional[Path] = None  # invoking chat transcript (measurable)
    fork_explicit: bool = False             # --fork-session-id given: always fork
    heartbeat_secs: int = DEFAULT_HEARTBEAT_SECS
    implementer: str = "claude"
    verify_reviewer: str = ""               # auditor backend; hard-enforced != implementer
    checks: list = field(default_factory=list)   # --check "<repo>:<cmd>|<cmd>"
    reviewer: str = ""                      # who reviews the plan ("": this stage needs nobody)
    drafter: str = "claude"                 # host/plan author
    # How each role was filled, and what allows it to change (selection.py)
    reviewer_choice: Optional[selection.Choice] = None
    auditor_choice: Optional[selection.Choice] = None
    reviewer_priority: list = field(default_factory=list)
    hook_checks: Optional[providers.HookChecks] = None
    providers: Optional[providers.Registry] = None   # the adapters in use; see backends()
    cli_paths: dict = field(default_factory=dict)    # provider -> explicit CLI path
    # Each CLI's command, located by its adapter on first use
    claude_cmd: list = field(default_factory=list)
    zcode_cmd: list = field(default_factory=list)
    agy_cmd: list = field(default_factory=list)
    codex_cmd: list = field(default_factory=list)
    codex_model: Optional[str] = None       # None: the Codex default
    codex_effort: Optional[str] = None
    gemini_model: Optional[str] = None      # None/auto: the strongest model the account lists
    gemini_effort: str = agy_client.DEFAULT_EFFORT
    gemini: Optional[object] = None         # GeminiReviewer, once a run has prepared it
    stage: str = "review"                   # "review" | "implement" | "audit"
    step: bool = False                      # single-round review / phased audit check-in
    continue_review: bool = False           # apply pending revision + run next review round
    end_review: bool = False                # Conductor ends review early (nitpicking/done)
    conductor_reason: str = ""
    conductor_nits: list = field(default_factory=list)
    audit_phase: Optional[str] = None       # "report" | "deliberate" | "apply-fix" | "verify-fix"
    max_deliberation_rounds: int = DEFAULT_DELIBERATION_ROUNDS
    no_commit: bool = False                 # opt out of auto-commit after clean audit
    record_implement: bool = False          # record an interactive Conductor implementation
    apply_impl: bool = False                # apply isolated-worktree implementation uncommitted
    force_apply: bool = False               # override overlap check on --apply-impl


def snapshot(path: Path, dest_dir: Path, name: str) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


def write_atomic(path: Path, text: str) -> None:
    # Temp file + rename in the same directory: a kill mid-write can only
    # leave the OLD contents or the NEW ones on disk, never a truncated mix.
    # os.replace is atomic on POSIX and Windows within one filesystem.
    tmp = path.with_name(path.name + ".cs-tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def backends(cfg: Config) -> providers.Registry:
    """The run's adapters (scripts/providers.py), made on first use."""
    if cfg.providers is None:
        cfg.providers = providers.Registry(sys.modules[__name__], cfg)
    return cfg.providers


def drafter(prompt: str, cfg: Config, session: Optional[str], mode: str,
            fork: bool = False, timeout: Optional[int] = None) -> AgentResult:
    """One drafter call. mode "plan" returns text (a revised plan); mode
    "acceptEdits" edits the user's checkout, for a provider that can."""
    if cfg.dry_run:
        log(f"DRY-RUN drafter {cfg.drafter} (mode={mode}, resume={'yes' if session else 'no'}, "
            f"fork={'yes' if fork else 'no'}): {prompt[:120].replace(chr(10), ' ')}...")
        return AgentResult(ok=True, text="<dry-run revised plan>", session_id="dry-run")
    p = backends(cfg).get(cfg.drafter)
    if mode == "acceptEdits":
        return p.edit_in_place(prompt, session=session, fork=fork, timeout=timeout)
    return p.read(prompt, session=session, fork=fork, timeout=timeout)


def reviewer(prompt: str, cfg: Config, session: Optional[str],
             prepared: Optional[providers.Prepared] = None,
             backend: Optional[str] = None) -> AgentResult:
    """One verdict call, read-only. `prepared` carries the document under
    review (the plan, or a patch in verify) the way the provider takes it."""
    backend = backend or cfg.reviewer
    if cfg.dry_run:
        log(f"DRY-RUN reviewer {backend} (mode=plan, "
            f"resume={'yes' if session else 'no'}, "
            f"attach={cfg.plan_path.name})")
        return AgentResult(
            ok=True,
            text=('{"verdict":"revise","objections":[],"open_questions":[{"question":'
                  '"Dry-run: should this feature ship free or Pro-only?",'
                  '"why":"exercises the human resolution path",'
                  '"options":["free","pro-only"],"recommendation":"free"}],'
                  '"summary":"dry-run"}'),
            session_id="dry-run")
    return backends(cfg).get(backend).read(prompt, session=session, prepared=prepared,
                                           schema=VERDICT_SCHEMA)


JSON_ONLY_NOTE = (
    "\n\nIMPORTANT: your PREVIOUS reply was not valid JSON. Respond "
    "with ONLY the raw JSON object - no markdown fences, no prose "
    "before or after, every string properly escaped.")


@dataclass
class ReviewAnswer:
    result: AgentResult
    verdict: Optional["Verdict"]      # None: the call failed, see `failed`
    session: Optional[str]
    failed: str = ""


def ask_reviewer(cfg: Config, report: "RunReport", usage_by_agent: dict, *, settled: dict,
                 session: Optional[str], label: str,
                 prior_objections: Optional[list] = None) -> ReviewAnswer:
    """One review round of the plan, for the stepped and the looping review.

    An unparseable reply is a REVIEWER-side failure, not a plan defect: it is
    re-asked with a stricter instruction instead of burning an iteration on a
    meaningless "not valid JSON" objection.

    A usage limit hands the round to the next provider of the user's priority
    order, when the reviewer came from it (selection.py). The replacement
    never saw the earlier rounds: it gets a prompt built from scratch, in a
    fresh session, with the objections it should check.
    """
    choice = cfg.reviewer_choice
    chained = cfg.strategy == "chained"
    taken_over = bool(choice and choice.switched)
    while True:
        p = backends(cfg).get(cfg.reviewer)
        prep = p.prepare(attach=cfg.plan_path)
        carry = (prior_objections
                 if taken_over or (chained and session is None) else None)
        prompt = build_review_prompt(cfg.plan_path.name, cfg.review_rules, cfg.brief_text,
                                     settled, doc_ref=prep.ref(cfg.plan_path),
                                     prior_objections=carry)
        failed, verdict = "", None
        for attempt in range(cfg.review_parse_retries + 1):
            if attempt:
                log(f"{label}: reviewer reply was not valid JSON - re-asking "
                    f"with stricter instruction (parse retry {attempt}/"
                    f"{cfg.review_parse_retries})")
            review = reviewer(prompt + (JSON_ONLY_NOTE if attempt else ""), cfg,
                              session if chained else None, prep)
            providers.add_usage(usage_by_agent, review.usage, cfg.reviewer)
            if not review.ok:
                failed = "reviewer retry failed" if attempt else "reviewer call failed"
                verdict = None
                break
            p.note_model(report, review, "reviewer")
            if chained and review.session_id:
                session = review.session_id
            verdict = parse_verdict(review.text)
            if verdict.raw_ok:
                break
        if verdict is not None:
            # a repository checked out under another name (workspaces.py)
            names = p.checkout_names()
            verdict.repos_touched = [names.get(n, n) for n in verdict.repos_touched]
            return ReviewAnswer(review, verdict, session)
        if not (review.rate_limited and choice and choice.source == "priority"
                and cfg.reviewer_priority):
            return ReviewAnswer(review, None, session, failed)
        spent = cfg.reviewer
        moved = selection.fail_over("reviewer", choice, order=cfg.reviewer_priority,
                                    excluded=cfg.drafter, checks=cfg.hook_checks,
                                    reset_at=review.reset_at)
        report.warnings += [w for w in choice.warnings if w not in report.warnings]
        if not moved:
            save_reviewer(cfg)
            review.stderr = ("every reviewer in the priority order is at its usage limit: "
                             f"{selection.limits_text(choice.exhausted)}. {review.stderr}")
            return ReviewAnswer(review, None, session, failed)
        backends(cfg).close(spent, report, "replaced")
        cfg.reviewer = report.reviewer = choice.name
        session, taken_over = None, True
        save_reviewer(cfg)
        backends(cfg).get(cfg.reviewer).ready(report)


def reviewer_state(cfg: Config) -> dict:
    """The review-state.json fields that say who reviews, and why."""
    c = cfg.reviewer_choice
    state = {"reviewer": cfg.reviewer}
    if c is not None:
        state.update(reviewer_source=c.source, exhausted_reviewers=list(c.exhausted),
                     reviewer_history=list(c.history))
    return state


def save_reviewer(cfg: Config, **fields) -> None:
    """Record the reviewer in review-state.json, keeping what else is there:
    from the first moment on, a re-run finds the same reviewer."""
    if cfg.dry_run:
        return
    prior = pipeline_roles.load_review_state(cfg.history_dir) or {}
    pipeline_roles.save_review_state(cfg.history_dir, {
        **prior, "plan": str(cfg.plan_path), "drafter": cfg.drafter,
        **reviewer_state(cfg), **fields})


def begin_review(cfg: Config) -> dict:
    """The state this review continues from. One that is over leaves only its
    sessions behind; the new one is recorded before anything is spent."""
    prior = pipeline_roles.load_review_state(cfg.history_dir) or {}
    if prior and not selection.review_in_progress(prior):
        prior = {k: prior[k] for k in ("drafter", "drafter_session_id", "reviewer_session_id")
                 if k in prior}
        if not cfg.dry_run:
            pipeline_roles.save_review_state(cfg.history_dir, prior)
    if prior.get("drafter") not in (None, cfg.drafter):
        prior["drafter_session_id"] = None     # another CLI's session means nothing here
    fields = {} if prior.get("status") else {"status": "in-review", "round": 0}
    save_reviewer(cfg, drafter_session_id=prior.get("drafter_session_id"), **fields)
    return prior


@dataclass
class RunReport:
    """Machine-readable run summary; emitted as one compact JSON line on stdout at exit."""
    outcome: str = "error"
    error: Optional[str] = None
    iterations_used: int = 0
    blocking_remaining: list = field(default_factory=list)
    minor_remaining: list = field(default_factory=list)
    open_questions: list = field(default_factory=list)   # unresolved at exit
    fyi_notes: list = field(default_factory=list)        # awareness-only, cumulative
    strengths: list = field(default_factory=list)        # reviewer validation, cumulative, human-only
    decisions: dict = field(default_factory=dict)        # settled human decisions
    usage: dict = field(default_factory=dict)            # per-agent token totals
    preflight_failures: list = field(default_factory=list)
    plan: str = ""
    history_dir: str = ""
    strategy: str = ""
    implement_attempted: bool = False
    implement_refused: bool = False
    repos_touched: list = field(default_factory=list)
    verify_mode: bool = False
    commits: list = field(default_factory=list)   # [{repo, branch, sha}] on verify-clean
    fork_decision: str = ""                       # drafter/fixer fork-vs-fresh rationale
    branch_blocked_repos: list = field(default_factory=list)
    agent_models: dict = field(default_factory=dict)
    forked_from_session: Optional[str] = None
    open_questions_file: str = ""
    decisions_out: str = ""
    plan_sha256: str = ""
    plan_branch: Optional[str] = None
    plan_commit: Optional[str] = None
    warnings: list = field(default_factory=list)
    delegate_run_id: Optional[str] = None   # --implementer glm: the delegate run
    gemini: dict = field(default_factory=dict)   # agy version, model, quota, denials
    codex: dict = field(default_factory=dict)    # version, session, sandbox, workspace
    # When the run needs a provider named (exit 9), or found none
    provider_choice_role: str = ""                # "reviewer" | "auditor"
    provider_candidates: list = field(default_factory=list)
    providers_checked: dict = field(default_factory=dict)   # {name: {installed, signed_in, reason}}
    preflight_needed: list = field(default_factory=list)    # providers with no current preflight
    stage: str = "review"
    drafter: str = "claude"
    reviewer: str = ""
    implementer: str = "claude"
    auditor: str = ""
    conductor_brief: dict = field(default_factory=dict)
    audit_phase: str = ""
    audit_findings_file: str = ""
    audit_fix_plan_file: str = ""
    audit_fix_patch: str = ""
    lessons_learned: list = field(default_factory=list)
    disagreements: list = field(default_factory=list)


def note_reviewer_model(report: RunReport, session_id: Optional[str]) -> None:
    """Log and record which model actually served the reviewer's session.

    Called after successful reviewer calls; the rollout lookup re-runs until
    it succeeds once (a not-yet-flushed record on round 1 shouldn't pin
    nothing for the whole run) and stays a silent no-op when it never can
    (dry-run's sentinel sessionId matches no rollout record).
    """
    if not session_id or "zcode" in report.agent_models:
        return
    desc = zcode_model_desc(session_id)
    if desc:
        report.agent_models["zcode"] = f"zcode {desc}"
        log(f"reviewer model: {desc}")


def record_failure(res: AgentResult, what: str, cfg: Config, report: RunReport) -> None:
    if res.rate_limited:
        retries = cfg.max_retries if res.retries is None else res.retries
        report.outcome = "rate-limited"
        report.error = (
            f"{what} hit a rate/quota limit after {retries} retr(ies). On "
            f"{res.quota_note or '5h/weekly coding-plan windows'} this usually "
            "means the window is spent - re-run after it resets. "
            f"Detail: {res.stderr[:300]}")
        log(f"RATE-LIMITED: {report.error}")
    else:
        report.outcome = ("host-sandbox-blocked" if res.failure == "host-sandbox-blocked"
                          else "error")
        report.error = f"{what}: {res.stderr or 'empty response'}"
        log(f"ERROR {report.error}")


def _git_context(path: Path) -> "tuple[Optional[str], Optional[str]]":
    """(branch, commit) of the repo containing path, or (None, None)."""
    try:
        b = subprocess.run(["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
                           capture_output=True, text=True, timeout=15)
        c = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=15)
        branch = b.stdout.strip() if b.returncode == 0 else None
        commit = c.stdout.strip()[:12] if c.returncode == 0 else None
        return branch, commit
    except (subprocess.TimeoutExpired, OSError):
        return None, None


def _git_repo_root(p: Path) -> Optional[Path]:
    try:
        r = subprocess.run(["git", "-C", str(p), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=15)
        return Path(r.stdout.strip()) if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


def _git_identity(p: Path) -> Optional[str]:
    """Stable identity of the repo at p, shared across its worktrees.

    --git-common-dir is the same absolute path for every worktree of one
    repository, so a worktree checks out as 'the same repo' as its main
    checkout - which is exactly the case where a plan written in one and
    reviewed against the other can silently disagree."""
    try:
        r = subprocess.run(
            ["git", "-C", str(p), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return str(Path(r.stdout.strip()).resolve()).lower().replace("\\", "/")
    except (subprocess.TimeoutExpired, OSError):
        pass
    return None


def check_plan_repo_consistency(plan_path: Path, link_repos: list) -> list:
    """Guards against reviewing a plan against the wrong code. Two cases, both
    warnings (the human decides whether to proceed):

    1. The plan's repo is the SAME repository as a linked repo but a DIFFERENT
       checkout (e.g. plan read from a worktree based on an old commit while
       the agents review the real checkout on another branch). Content can
       match while the surrounding code differs.
    2. The plan's own repository is entirely ABSENT from the linked repos -
       e.g. a repo set left over from another project. The agents cannot see
       the code the plan targets at all, and an implement pass would default
       to editing the linked (wrong) repos.

    Returns warning strings."""
    warnings = []
    plan_root = _git_repo_root(plan_path.parent)
    if plan_root is None or not link_repos:
        return warnings
    plan_ident = _git_identity(plan_root)
    _, plan_commit = _git_context(plan_root)
    plan_repo_linked = False
    for lr in link_repos:
        lroot = _git_repo_root(Path(lr))
        if lroot is None:
            continue
        if lroot.resolve() == plan_root.resolve():
            plan_repo_linked = True
            continue
        if plan_ident and _git_identity(lroot) == plan_ident:
            plan_repo_linked = True   # a checkout of the plan's repo IS present
            _, lcommit = _git_context(lroot)
            if lcommit != plan_commit:
                w = (f"plan repo checkout mismatch: the plan lives in "
                     f"{plan_root} (commit {plan_commit}) but the agents will "
                     f"review {lroot} (commit {lcommit}) - same repository, "
                     "different checkouts (worktree?). The review may judge the "
                     "plan against code it was not written against.")
                warnings.append(w)
    if not plan_repo_linked:
        warnings.append(
            f"plan repo not in workspace: the plan lives in {plan_root} but "
            f"the agents will only see {', '.join(str(Path(lr)) for lr in link_repos)}. "
            "The review cannot check the plan against the code it targets, and "
            "an implement pass would edit the linked repos instead of the "
            "plan's own. Fix the project's repo set (or --link-repo flags) "
            "unless the plan deliberately lives outside the reviewed repos.")
    return warnings


def _pid_alive(pid: int) -> bool:
    """True when a process with this pid exists. Conservative on doubt: a pid
    we cannot probe counts as alive, because taking over a LIVE lock risks
    interleaved in-place revisions - the exact corruption the lock prevents.
    (os.kill(pid, 0) sends no signal on POSIX; on Windows it TERMINATES the
    target, so probe via OpenProcess there.)"""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                k32.CloseHandle(handle)
                return True
            # ERROR_ACCESS_DENIED (5): the process exists but is not ours to query
            return ctypes.get_last_error() == 5
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


def _lock_holder_pid(lock: Path) -> Optional[int]:
    """PID recorded in an existing lock file, None when absent/unreadable."""
    try:
        m = re.search(r"^pid=(\d+)\b", lock.read_text(encoding="utf-8"), re.M)
    except OSError:
        return None
    return int(m.group(1)) if m else None


def acquire_plan_lock(history_dir: Path) -> Optional[Path]:
    """One engine run per plan at a time: the plan is revised IN PLACE and the
    history dir is shared, so two concurrent loops on the same plan would
    interleave revisions and clobber each other's iteration records. Returns
    the lock path on success, None when another run holds it. A lock whose
    recorded holder PID is dead is taken over immediately - that is the debris
    of a killed run (an invoking session's tool timeout, a crash), which
    releases nothing on its way out. Anything the PID probe cannot settle
    (unreadable lock, denied, recycled pid) falls back to the 12h age rule."""
    lock = history_dir / "run.lock"
    history_dir.mkdir(parents=True, exist_ok=True)
    try:
        if lock.exists():
            holder = _lock_holder_pid(lock)
            if holder is not None and not _pid_alive(holder):
                log(f"plan lock holder pid {holder} is dead - taking over "
                    "(run was killed?)")
                lock.unlink()
            else:
                age = time.time() - lock.stat().st_mtime
                if age < 12 * 3600:
                    return None
                log(f"plan lock is {int(age // 3600)}h old - taking over (stale run?)")
                lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()} started={datetime.now(timezone.utc).isoformat()}")
        return lock
    except FileExistsError:
        return None


def log_usage_estimate(cfg: Config, implement: bool) -> None:
    """Rough pre-run token budget so the human can decide whether to spend a
    5h/weekly coding-plan window on this run at all.

    zcode numbers are measured on this setup (live review calls: ~13k input each,
    roughly 80% cache-read; output was ~0.3k before 0.3.0, ~1k now that reviews
    carry full detail). claude numbers are measured from the first real
    claude-side run; refine as usage data accumulates.
    """
    n = cfg.max_iterations
    roles = {name: backends(cfg).get(name) for name in (cfg.reviewer, cfg.drafter)}
    log(f"usage ESTIMATE for up to {n} review cycle(s): "
        + "; ".join(p.estimate("reviewer" if name == cfg.reviewer else "drafter", n)
                    for name, p in roles.items()))
    if cfg.fork_session_id:
        log("note: revise calls fork this conversation (full context sent once, "
            "then incremental resumes) - claude-side input scales with that "
            "conversation's size; --no-fork instead re-sends plan+brief on "
            "every revise call")
    if implement:
        log("note: --implement is the budget-dominating pass on 5h/weekly coding "
            "plans (agentic, multi-turn, edits files) and is NOT included in the "
            "estimate above")
    for p in roles.values():
        if p.estimate_note():
            log(p.estimate_note())


def recorded_reviewer_session(history_dir: Path, pattern: str, backend: str) -> tuple:
    """(sessionId, file name) of the newest iteration record a chained reviewer
    can resume, or (None, "").

    A session id only means something to the CLI that produced it, so records
    from another backend are skipped: switching --reviewer between re-runs
    must not hand agy a zcode session id, or the reverse. Records written
    before the reviewer was recorded carry no "reviewer" key: they are zcode's.
    """
    for p in sorted(history_dir.glob(pattern), reverse=True):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or (rec.get("reviewer") or "glm") != backend:
            continue
        sid = rec.get("sessionId")
        if sid:
            return sid, p.name
    return None, ""


def pending_objections(cfg: Config, state: dict) -> list:
    """What the last finished round of a review in progress objected to:
    from review-state.json, or failing that its newest iteration record."""
    if not selection.review_in_progress(state):
        return []
    if state.get("pending_objections"):
        return list(state["pending_objections"])
    if not state.get("round"):
        return []
    for p in sorted(cfg.history_dir.glob("review-iter-*.json"), reverse=True):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            return list(rec.get("blocking") or []) + list(rec.get("minor") or [])
        except (OSError, ValueError, AttributeError):
            continue
    return []


def run_loop(cfg: Config, implement: bool, report: RunReport) -> int:
    usage_by_agent = providers.new_usage()
    report.usage = usage_by_agent
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)
    drafter_session: Optional[str] = None   # the loop's OWN session (fork or chained)
    reviewer_session: Optional[str] = None

    # Authoritative human decisions: question -> answer. CUMULATIVE across
    # blocked-on-human rounds: earlier answers persist in the history dir and
    # merge with this run's --decisions file (the file wins on the same
    # question, so a changed answer overrides).
    settled: dict = load_settled_state(cfg.history_dir) if not cfg.dry_run else {}
    if cfg.decisions_file:
        settled.update(load_decisions_file(cfg.decisions_file))
    if settled:
        if not cfg.dry_run:
            persist_settled_state(cfg.history_dir, settled)
        if cfg.decisions_file:
            log(f"loaded {len(settled)} human decision(s) "
                f"(earlier rounds + {cfg.decisions_file})")
        else:
            log(f"loaded {len(settled)} human decision(s) from earlier rounds")
        report.decisions = dict(settled)

    log_usage_estimate(cfg, implement)

    # The plan is the caller's input: it already exists (the interactive session
    # wrote it). There is no seed pass; this engine only reviews and revises.
    plan_text = cfg.plan_path.read_text(encoding="utf-8").strip()
    if not plan_text:
        report.error = f"plan file {cfg.plan_path} is empty"
        log(f"ERROR {report.error}")
        return EXIT_ERROR
    log(f"plan under review: {cfg.plan_path} ({len(plan_text)} chars); "
        f"agents' workspace: {cfg.repo}")
    if not cfg.dry_run and len(plan_text) > REVISE_FEASIBILITY_WARN_CHARS:
        w = (f"plan is {len(plan_text):,} chars: each revise round must re-emit "
             f"the FULL document (~{len(plan_text) // 4:,} output tokens), which "
             "is at or beyond what one model output turn reliably returns - "
             "revisions are likely to truncate. The engine refuses shrunken "
             "output rather than corrupting the file, but consider splitting "
             "the plan into documents small enough to re-emit whole.")
        report.warnings.append(w)
        log(f"WARNING: {w}")

    # Continue snapshot numbering across resumed runs (rate-limit / open-question
    # exits) so plan-history stays a linear record of the whole consensus effort.
    existing = sorted(int(m.group(1)) for p in cfg.history_dir.glob("plan-v*.md")
                      if (m := re.match(r"plan-v(\d+)\.md$", p.name)))
    vnum = (existing[-1] if existing else 0)

    # Chained reviewer: resume the reviewer's own session across invocations
    # too (blocked-on-human / rate-limit / interrupted re-runs), so prior
    # rounds' context is kept instead of re-reviewing from scratch and
    # re-spending those tokens.
    prior_state = begin_review(cfg)
    prior_objections = pending_objections(cfg, prior_state)
    if cfg.strategy == "chained" and not cfg.dry_run and not cfg.reviewer_choice.switched:
        sid, recorded_in = recorded_reviewer_session(
            cfg.history_dir, "review-iter-*.json", cfg.reviewer)
        if sid:
            reviewer_session = sid
            log(f"reviewer chaining: resuming session recorded in {recorded_in}")

    consensus = False
    verdict: Optional[Verdict] = None
    iterations_used = 0

    for i in range(1, cfg.max_iterations + 1):
        iterations_used = i
        report.iterations_used = i   # early returns (blocked-on-human, errors) keep the count
        log(f"iteration {i}/{cfg.max_iterations}: reviewer ({cfg.reviewer}) examining {cfg.plan_path.name}")
        answer = ask_reviewer(cfg, report, usage_by_agent, settled=settled,
                              session=reviewer_session, label=f"iteration {i}",
                              prior_objections=prior_objections)
        review, verdict = answer.result, answer.verdict
        if verdict is None:
            record_failure(review, answer.failed, cfg, report)
            return EXIT_ERROR
        reviewer_session = answer.session
        cfg.reviewer_choice.switched = False       # it has a session of its own now
        prior_objections = verdict.blocking + verdict.minor
        if not cfg.dry_run:
            (cfg.history_dir / f"review-iter-{i:02d}.json").write_text(
                json.dumps({"verdict": verdict.approve, "raw_ok": verdict.raw_ok,
                            "blocking": verdict.blocking, "minor": verdict.minor,
                            "open_questions": verdict.open_questions,
                            "fyi_notes": verdict.fyi_notes,
                            "strengths": verdict.strengths,
                            "summary": verdict.summary, "sessionId": review.session_id,
                            # which CLI produced that session, so a re-run with
                            # another reviewer never resumes it
                            "reviewer": cfg.reviewer,
                            "raw": verdict.raw},
                           indent=2, ensure_ascii=False), encoding="utf-8")
            save_reviewer(cfg, status="in-review", round=i,
                          reviewer_session_id=reviewer_session,
                          pending_objections=prior_objections)
        log(f"iteration {i}: verdict={'APPROVE' if verdict.approve else 'REVISE'} "
            f"({len(verdict.blocking)} blocking, {len(verdict.minor)} minor, "
            f"{len(verdict.open_questions)} open questions) "
            f"- {verdict.summary[:100]}")
        for s in verdict.strengths:
            if s in report.strengths:
                continue        # already validated in an earlier iteration
            report.strengths.append(s)
            log(f"reviewer VALIDATED: {s[:120]}")
        for note in verdict.fyi_notes:
            if note in report.fyi_notes:
                continue   # already surfaced in an earlier iteration
            report.fyi_notes.append(note)
            log(f"FYI (no decision needed): {note[:120]}")

        # --- human resolution phase: product/direction decisions --------------
        if verdict.open_questions:
            fresh = [q for q in verdict.open_questions if q["question"] not in settled]
            if fresh:
                # Non-interactive by design: the interactive session (the chat the
                # plugin command runs in) collects answers and re-invokes with
                # --decisions. Questions land in open-questions.json.
                oq_path = cfg.history_dir / "open-questions.json"
                payload = [{**q, "answer": ""} for q in fresh]
                if not cfg.dry_run:
                    oq_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
                report.open_questions_file = str(oq_path)
                report.outcome = "blocked-on-human"
                report.open_questions = fresh
                save_reviewer(cfg, status="blocked-on-human", round=i,
                              reviewer_session_id=reviewer_session,
                              pending_objections=prior_objections)
                log(f"BLOCKED ON HUMAN: {len(fresh)} product/direction question(s) "
                    f"written to {oq_path}. The interactive session collects answers, "
                    f"then re-runs with --decisions {oq_path}")
                return EXIT_BLOCKED_ON_HUMAN

        if verdict.approve and not verdict.minor:
            consensus = True
            break
        if verdict.approve and verdict.minor:
            log(f"reviewer approves with {len(verdict.minor)} minor suggestion(s) - "
                "consensus requires zero objections; one more revise round")

        if i == cfg.max_iterations:
            break

        objections_json = json.dumps(
            {"verdict": "revise",
             "objections": verdict.blocking + verdict.minor,
             "settled_human_decisions": [{"question": q, "answer": a}
                                         for q, a in settled.items()]}, indent=2)
        # First revise call forks the interactive conversation when asked (full
        # context, zero risk to the live session); the fork's returned session
        # then chains for later iterations under 'chained'. 'fresh' sessions get
        # plan + objections + brief inline each time.
        # The drafter chains whenever a conversation was forked (inherit the
        # full context once, then resume the fork incrementally) - the default,
        # since forks are derived automatically - and the reviewer chains by
        # default too; --strategy fresh makes each round fully independent.
        drafter_chained = cfg.strategy == "chained" or bool(cfg.fork_session_id)
        fork_this = False
        if (drafter_session is None and drafter_chained
                and cfg.fork_session_id):
            # Fork-vs-fresh is decided ONCE, at the first revise call, from
            # measurable state (0.9.0) - later calls resume whichever session
            # the first one produced.
            fd = decide_fork_vs_fresh(
                policy=cfg.fork_policy, fork_target=True,
                explicit=cfg.fork_explicit, transcript=cfg.fork_transcript,
                plan_chars=len(plan_text), objections_chars=len(objections_json),
                brief_chars=len(cfg.brief_text),
                rounds_left=max(1, cfg.max_iterations - i))
            report.fork_decision = ("fork: " if fd.fork else "fresh: ") + fd.reason
            log(f"fork policy [{cfg.fork_policy}] consensus revise -> "
                f"{'FORK' if fd.fork else 'FRESH'}: {fd.reason}")
            fork_this = fd.fork
        use_session = drafter_session if drafter_chained else None
        # Revising means re-emitting the whole document, so give the call room
        # to actually finish: one --timeout's worth per REVISE_TIMEOUT_STEP_CHARS
        # (capped). A 158KB plan at the 900s default was timing out mid-write.
        revise_timeout = min(
            cfg.timeout * REVISE_TIMEOUT_MAX_MULTIPLE,
            int(cfg.timeout * max(1.0, len(plan_text) / REVISE_TIMEOUT_STEP_CHARS)))
        if revise_timeout > cfg.timeout:
            log(f"revise timeout scaled for document size: "
                f"{cfg.timeout}s -> {revise_timeout}s")
        revise_prompt = build_revise_prompt(plan_text, objections_json,
                                            cfg.brief_text, settled)
        revised = drafter(revise_prompt, cfg, use_session, "plan", fork=fork_this,
                          timeout=revise_timeout)
        if not revised.ok or not revised.text.strip():
            record_failure(revised, "drafter revise failed", cfg, report)
            return EXIT_ERROR
        providers.add_usage(usage_by_agent, revised.usage, cfg.drafter)
        new_text = revised.text.strip()
        # Truncation gate: an output turn that came back a fraction of the
        # plan's size lost content, it did not revise the plan. Re-ask once
        # with an explicit completeness instruction; if it shrinks again,
        # stop with the file untouched rather than corrupting it.
        gate = (check_revision_preserves_content(plan_text, new_text)
                if not cfg.dry_run else RevisionGate(False))
        if gate.refused:
            log(f"revision REFUSED: {gate.detail} - truncated output turn, "
                "re-asking with a completeness instruction")
            revised = drafter(revise_prompt + TRUNCATION_RETRY_NOTE, cfg,
                              use_session, "plan", fork=fork_this,
                              timeout=revise_timeout)
            if not revised.ok or not revised.text.strip():
                record_failure(revised, "drafter revise retry failed", cfg, report)
                return EXIT_ERROR
            providers.add_usage(usage_by_agent, revised.usage, cfg.drafter)
            new_text = revised.text.strip()
            gate = (check_revision_preserves_content(plan_text, new_text)
                    if not cfg.dry_run else RevisionGate(False))
            if gate.refused:
                report.outcome = "revise-truncated"
                report.error = (
                    f"{gate.detail} even after one re-ask - almost certainly an "
                    "output-length truncation, not a real revision. The plan "
                    "file was NOT modified; the last good version stands "
                    "(snapshots: plan-v*.md). Plans near or above ~100KB "
                    "exceed what one output turn can re-emit: split the "
                    "document, or make this round's revision in-chat and "
                    "re-invoke.")
                log(f"ERROR {report.error}")
                return EXIT_ERROR
        for w in gate.warnings:
            report.warnings.append(w)
            log(f"WARNING: {w}")
        if drafter_chained:
            drafter_session = revised.session_id
            if fork_this and revised.session_id:
                report.forked_from_session = cfg.fork_session_id
                log(f"revise session forked from interactive conversation "
                    f"{cfg.fork_session_id[:8]}... -> {revised.session_id[:8]}...")
        prev_len = len(plan_text)
        plan_text = new_text
        if not cfg.dry_run:
            write_atomic(cfg.plan_path, plan_text + "\n")
            vnum += 1
            snapshot(cfg.plan_path, cfg.history_dir, f"plan-v{vnum:02d}.md")
            save_reviewer(cfg, status="revised", round=i,
                          pending_objections=prior_objections,
                          **({"drafter_session_id": drafter_session}
                             if drafter_session else {}))
        log(f"revised plan written ({len(plan_text)} chars, "
            f"{len(plan_text) - prev_len:+d} vs previous) -> {cfg.plan_path}")

    # --- outcome -------------------------------------------------------------
    report.iterations_used = iterations_used
    outcome = "consensus" if consensus else "no-consensus"
    report.outcome = outcome
    if not consensus and verdict is not None:
        report.blocking_remaining = verdict.blocking
        report.minor_remaining = verdict.minor
    summary = {
        "outcome": outcome,
        "strategy": cfg.strategy,
        "iterations_used": iterations_used,
        "max_iterations": cfg.max_iterations,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "usage": usage_by_agent,
        "plan": str(cfg.plan_path),
        "history_dir": str(cfg.history_dir),
    }
    if not cfg.dry_run:
        (cfg.history_dir / "run-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        pipeline_roles.save_review_state(cfg.history_dir, {
            "plan": str(cfg.plan_path),
            "drafter": cfg.drafter,
            **reviewer_state(cfg),
            "round": iterations_used,
            "drafter_session_id": drafter_session,
            "reviewer_session_id": reviewer_session,
            "repos_touched": list(verdict.repos_touched) if verdict else [],
            "status": outcome,
            **({} if consensus else {"pending_objections": prior_objections}),
        })

    if not consensus:
        log(f"NO CONSENSUS after {iterations_used} iteration(s). Unresolved objections:")
        if verdict is not None:
            for ob in verdict.blocking:
                log(f"  BLOCKING: {ob['point']}")
            for ob in verdict.minor:
                log(f"  minor:    {ob['point']}")
        log(f"Full detail (per-iteration reviews, open questions, decisions): "
            f"{cfg.history_dir}/review-iter-{iterations_used:02d}.json - "
            "raise --max-iterations, loosen the plan, or resolve the objections above.")
        return EXIT_NO_CONSENSUS

    log(f"CONSENSUS reached after {iterations_used} iteration(s). Final plan: {cfg.plan_path}")

    if implement:
        # Targets are chosen by the AGENTS (reviewer verdict), overridable by
        # --implement-repo. The human only owns git state.
        targets = cfg.implement_repos or resolve_implement_targets(cfg, verdict)
        report.repos_touched = [str(t) for t in targets]
        log(f"implement targets (chosen by the agents): "
            f"{', '.join(t.name for t in targets)}")
        rc = pipeline_stages.implement_targets(
            sys.modules[__name__], cfg, report, targets, usage_by_agent)
        if rc != EXIT_CONSENSUS:
            return rc
        report.outcome = "consensus"
    return EXIT_CONSENSUS


# --------------------------------------------------------------------------
# Human decisions + implement targeting
# --------------------------------------------------------------------------

def load_decisions_file(path: str) -> dict:
    """Read human answers: the open-questions.json format this script writes
    (a list of {question, answer, ...}) or a plain {question: answer} mapping."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise OrchestratorError(f"Could not read --decisions file {path}: {e}")
    out: dict = {}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                q = str(item.get("question", "")).strip()
                a = str(item.get("answer", "")).strip()
                if q and a:
                    out[q] = a
    elif isinstance(data, dict):
        for k, v in data.items():
            if str(v).strip():
                out[str(k).strip()] = str(v).strip()
    return out


def settled_state_path(history_dir: Path) -> Path:
    return history_dir / "settled-decisions.json"


# --------------------------------------------------------------------------
# Verify mode: diff review against the consensus intent doc + commit gate
# --------------------------------------------------------------------------

def git_run(repo: Path, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise OrchestratorError(
            f"git -C {repo} {' '.join(argv[:3])} failed: "
            f"{(proc.stderr or proc.stdout).strip()[:300]}")
    return proc


def stage_all(repo: Path, excludes: list) -> bool:
    """Stage everything but countersign's own files. False when there is
    nothing to commit: the reviewed diff runs from the merge-base, so all of
    it can be on the branch already."""
    git_run(repo, "add", "-A", "--", *(["."] + excludes))
    if git_run(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
        log(f"{repo.name}: the reviewed work is already committed, nothing to add")
        return False
    return True


def load_countersign_config() -> dict:
    try:
        data = json.loads((Path.home() / ".countersign" / "config.json")
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_countersign_config(data: dict) -> None:
    cfg_dir = Path.home() / ".countersign"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def save_reviewer_setting(key: str, value) -> int:
    """--set-reviewer / --set-reviewer-priority: validate, write to
    ~/.countersign/config.json, say what shadows what. No model usage."""
    path = Path.home() / ".countersign" / "config.json"
    if path.exists():
        try:
            readable = isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
        except (OSError, ValueError):
            readable = False
        if not readable:
            raise OrchestratorError(f"{path} is not readable JSON - fix or delete it first "
                                    "(saving now would drop what is in it)")
    data = load_countersign_config()
    section = data.get("countersign")
    if not isinstance(section, dict):
        section = data["countersign"] = {}
    section[key] = value
    try:
        save_countersign_config(data)
    except OSError as e:
        raise OrchestratorError(
            f"could not write {path}: {e.strerror}. {providers.HOST_SANDBOX_ADVICE}"
            if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM) else
            f"could not write {path}: {e}")
    warnings = []
    if section.get("reviewer") and section.get("reviewer_priority"):
        warnings.append(
            f"countersign.reviewer ({section['reviewer']}) is set and takes precedence: the "
            "priority order is not used for reviews until it is removed from the file")
        log(f"WARNING: {warnings[0]}")
    log(f"saved countersign.{key} = {json.dumps(value)} in {path}")
    print(json.dumps({"outcome": "settings-saved", "key": key, "value": value,
                      "config": str(path), "warnings": warnings}, separators=(",", ":")),
          flush=True)
    return EXIT_CONSENSUS


def _config_project_members(entry: dict) -> list[Path]:
    return [Path(str(p)).expanduser().resolve() for p in entry.get("repos", [])]


def resolve_repo_set(plan_path: Path) -> list[Path]:
    """Glue absorbed from the plugin command (0.8.0): repo-set resolution for
    runs that pass no --link-repo. Membership matching on resolved paths: a
    plan inside any member repo resolves to the whole project set; otherwise
    the plan's own repository alone; no repository -> empty set (workspace
    falls back to the working directory). Also migrates the pre-0.4 flat
    device-wide repos array into a project entry, as the command used to."""
    root = _git_repo_root(plan_path.parent)
    data = load_countersign_config()
    if root is not None:
        projects = data.get("projects")
        if not isinstance(projects, dict) and isinstance(data.get("repos"), list):
            data = {"projects": {"migrated": {"repos": data["repos"]}}}
            save_countersign_config(data)
            log("migrated legacy flat repos array into a 'migrated' project entry")
        for name, entry in (data.get("projects") or {}).items():
            members = _config_project_members(entry or {})
            if root.resolve() in members:
                log(f"repo set: project '{name}' "
                    f"({len(members)} repo(s), membership match)")
                return members
        log(f"repo set: {root} (the plan's own repository)")
        return [root]
    log("repo set: none (plan is outside any git repository)")
    return []


def remember_project_set(explicit: list[Path], plan_path: Path) -> None:
    """Persist an explicit --link-repo set for this project, once: only when
    the plan's own repo is in the set and no saved entry already covers it -
    a later explicit set on a known project is a one-off override."""
    root = _git_repo_root(plan_path.parent)
    if root is None:
        return
    resolved = [p.expanduser().resolve() for p in explicit]
    if root.resolve() not in resolved:
        return
    data = load_countersign_config()
    for entry in (data.get("projects") or {}).values():
        if root.resolve() in _config_project_members(entry or {}):
            return
    projects = data.setdefault("projects", {})
    projects[root.name] = {"repos": [str(p) for p in resolved]}
    save_countersign_config(data)
    log(f"repo set remembered for project '{root.name}' "
        f"({len(resolved)} repo(s))")


def git_default_branch(repo: Path) -> Optional[str]:
    """The repo's main line, local first then origin; None if neither exists."""
    for ref in ("refs/heads/main", "refs/heads/master",
                "refs/remotes/origin/main", "refs/remotes/origin/master"):
        if git_run(repo, "rev-parse", "--verify", "--quiet", ref,
                   check=False).returncode == 0:
            return ref
    return None


def artifact_excludes(repo: Path, plan_path: Path) -> list[str]:
    """Git pathspecs keeping countersign's own artifacts out of the reviewed
    diff and out of the commit: the WHOLE `<plan dir>/.countersign` tree
    (every plan's history lives there) plus the intent/plan doc itself. A
    directory pathspec matches everything under it."""
    specs = []
    for p in [plan_path.parent / ".countersign", plan_path]:
        try:
            rel = p.resolve().relative_to(repo.resolve())
        except ValueError:
            continue
        # `git add` refuses a pathspec that names an ignored path, an excluding
        # one included. What is ignored and untracked is left out anyway.
        name = rel.as_posix()
        if (git_run(repo, "check-ignore", "-q", "--", name, check=False).returncode == 0
                and not git_run(repo, "ls-files", "--", name, check=False).stdout.strip()):
            continue
        specs.append(f":(exclude){name}")
    return specs


def collect_repo_diff(repo: Path, excludes: list[str]) -> dict:
    """Diff one repo from the merge-base with its default branch through the
    WORKING TREE: committed + uncommitted changes, plus untracked files via
    intent-to-add. Countersign artifacts are excluded by pathspec."""
    branch = _git_branch(repo)
    default = git_default_branch(repo)
    specs = ["."] + excludes
    git_run(repo, "add", "-N", "--", *specs)
    if default:
        base = git_run(repo, "merge-base", "HEAD", default).stdout.strip()
        diff = git_run(repo, "diff", base, "--", *specs).stdout
    else:
        # No main line (fresh repo with a single branch): diffing the empty
        # tree would report every committed file as new, so fall back to HEAD
        # - uncommitted changes only - and say so.
        log(f"note: {repo.name} has no main/master branch - reviewing "
            "UNCOMMITTED changes only")
        diff = git_run(repo, "diff", "HEAD", "--", *specs).stdout
    return {"repo": repo, "branch": branch, "diff": diff}


def combine_diffs(per_repo: list[dict]) -> str:
    parts = []
    for r in per_repo:
        header = f"### repo: {r['repo'].name} (branch {r['branch']})"
        parts.append(header + "\n" + (r["diff"].strip() or "(no changes)"))
    return "\n".join(parts)


def split_diff_by_file(diff_text: str) -> list[str]:
    """Split a combined git diff into per-file patches (batching fallback for
    diffs above the attach cap)."""
    chunks: list[str] = []
    current: list[str] = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git ") and current:
            chunks.append("".join(current))
            current = []
        current.append(line)
    if current:
        chunks.append("".join(current))
    return [c for c in chunks if any(l.startswith("diff --git ") for l in c.splitlines())]


def build_verify_review_prompt(intent_name: str, intent_text: str, rules_text: str,
                               settled: dict, ledger: list, batch_note: str = "",
                               doc_ref: Optional[str] = None) -> str:
    # doc_ref: the intent doc is a file in the reviewer's workspace rather
    # than inline text (the gemini reviewer reads a checkout of the repository
    # itself). It names the diff file per batch itself, in review_verify_diff.
    if doc_ref:
        opening = (
            "You are the reviewing agent in a two-agent workflow, VERIFY stage. An "
            f"implementation of the agreed intent ({intent_name}) has been written "
            "to the working tree of the linked repositories. Review the git diff "
            "(merge-base..working tree) AGAINST THE AGREED INTENT: the "
            "question is not 'is this design sound' (already settled) but 'does "
            "this code satisfy the agreed intent, constraints and approach'.\n")
        intent_block = (
            "\n=== INTENT DOC (the agreed rubric) ===\n"
            f"The intent doc {intent_name} is the file {doc_ref} in this workspace: "
            "read it completely; it is the rubric.\n"
            "=== END INTENT ===")
    else:
        opening = (
            "You are the reviewing agent in a two-agent workflow, VERIFY stage. An "
            f"implementation of the agreed intent ({intent_name}) has been written "
            "to the working tree of the linked repositories. Review the attached "
            "git diff (merge-base..working tree) AGAINST THE AGREED INTENT: the "
            "question is not 'is this design sound' (already settled) but 'does "
            "this code satisfy the agreed intent, constraints and approach'.\n")
        intent_block = (
            "\n=== INTENT DOC (the agreed rubric) ===\n"
            f"{intent_text}\n"
            "=== END INTENT ===")
    base = (
        opening
        + "\n"
        + "Respond with ONLY a single JSON object, no markdown fences, "
        "no prose before or after it:\n"
        '{"verdict": "approve" or "revise", '
        '"objections": [{"severity": "blocking" or "minor", '
        '"point": "what is wrong (cite file:line from the diff) and why it matters", '
        '"suggestion": "the concrete change that would resolve it"}], '
        '"strengths": ["what the implementation does right - concrete validation"], '
        '"open_questions": [{"question": "a decision only the human product owner can make", '
        '"why": "what it affects", "options": ["realistic option", "..."], '
        '"recommendation": "your recommended option and one-line reason"}], '
        '"fyi_notes": ["observation the human should be aware of, 1-2 sentences"], '
        '"repos_touched": ["repo names with changes; empty list is fine in verify stage"], '
        '"summary": "a few sentences of overall assessment"}\n'
        "\n"
        "Rules:\n"
        '- verdict "approve" iff there are ZERO BLOCKING objections and '
        "open_questions is empty. MINOR objections do NOT block approval - "
        "list them; they are recorded and reported to the human.\n"
        "- Every objection must cite file:line from the attached diff.\n"
        "- Actively look for implementation flaws a plan review cannot see: "
        "unhandled edge cases, error handling, concurrency, security, drift "
        "from the intent's APPROACH, and missing or hollow tests relative to "
        "what the intent promised.\n"
        "- A fix round happened between reviews when the ledger below shows "
        "one: re-check earlier blocking objections AND re-scan the sections "
        "the fix touched for regressions - the fix summary is the fixer's "
        "claim, not proof.\n"
        "- Product/direction decisions belong to the human (open_questions); "
        "technical decisions are the fixer's to make.\n"
        "\n"
        "Required invariants - a diff that violates ANY of these MUST get "
        'verdict "revise" with the violation reported as a BLOCKING objection:\n'
        f"{rules_text}"
    )
    if batch_note:
        base += "\n" + batch_note + "\n"
    base += intent_block
    if ledger:
        base += "\n\n=== PRIOR VERIFY ROUNDS (objections raised -> fixer's claimed changes) ==="
        for entry in ledger:
            obs = "; ".join(o.get("point", "")[:200] for o in entry["blocking"])
            base += (f"\n- round {entry['round']}: BLOCKING: {obs}\n"
                     f"  fixer claimed: {entry['fix_summary']}")
        base += "\n=== END PRIOR ROUNDS ==="
    if settled:
        base += (
            "\n\nSettled human decisions (authoritative; do NOT re-open these, "
            "re-ask them, or object to them):\n"
            + "".join(f"- Q: {q}\n  A: {a}\n" for q, a in settled.items())
        )
    return base


def build_verify_fix_prompt(intent_text: str, objections_json: str,
                            prior_summaries: list) -> str:
    base = (
        "VERIFY FIX: you are the fixing agent in the countersign VERIFY stage. "
        "The working trees of the linked repositories (visible in this working "
        "directory) hold an implementation that the reviewer found BLOCKING "
        "objections against. Edit the working tree files to resolve EVERY "
        "blocking objection.\n"
        "\n"
        "Rules:\n"
        "- Change only what the objections require plus what is directly "
        "implied by them; the agreed intent below is the contract.\n"
        "- Run the tests if the environment allows; do not weaken tests to "
        "make them pass.\n"
        "- Do NOT git add, commit or push anything.\n"
        "- Reply with a SHORT summary (at most ~10 lines) of exactly what you "
        "changed and why - your reply is fed verbatim to the next review "
        "round.\n"
        "\n"
        f"=== INTENT DOC (the agreed rubric) ===\n{intent_text}\n=== END INTENT ===\n"
        "\n"
        f"=== REVIEWER OBJECTIONS (JSON) ===\n{objections_json}\n=== END OBJECTIONS ==="
    )
    if prior_summaries:
        base += "\n\n=== YOUR EARLIER FIX SUMMARIES ===\n" + \
            "\n".join(f"- {s}" for s in prior_summaries)
    return base


def without_local_paths(text: str, own_repo: Optional[Path], repos: list = ()) -> str:
    """`text` with this machine's folders taken out: a commit can be public.
    Paths in the plan's repository become relative to it, those in another
    linked one start with its name, and any other below home starts with ~."""
    swaps = {str(Path(r).resolve()): Path(r).name + "/" for r in repos}
    if own_repo is not None:
        swaps[str(Path(own_repo).resolve())] = ""
    for root in sorted(swaps, key=len, reverse=True):
        text = text.replace(root + os.sep, swaps[root])
        # the folder itself, not a longer name that starts the same
        text = re.sub(re.escape(root) + r"(?![\w-])", lambda m: Path(m.group(0)).name, text)
    for home in {str(Path.home()), str(Path.home().resolve())}:
        if home != os.sep:
            text = re.sub(re.escape(home) + r"(?![\w-])", "~", text)
    return text


def build_commit_message(intent_path: Path, intent_text: str, minors: list,
                         repos: list = ()) -> str:
    title = None
    for ln in intent_text.splitlines():
        if ln.startswith("#"):
            title = re.sub(r"^#+\s*", "", ln).strip()
            break
    lines = [title or f"Implement: {intent_path.stem}", ""]
    own = _git_repo_root(intent_path.parent)
    intent_path = intent_path.resolve()
    name = (intent_path.relative_to(own.resolve()).as_posix()
            if own and intent_path.is_relative_to(own.resolve()) else intent_path.name)
    lines.append(f"Implements the countersign-verified intent doc: {name}")
    for ob in minors:
        point = str(ob.get("point", "")).strip()
        if point:
            lines.append(f"- reviewer minor: {point}")
    lines.append(COMMIT_TRAILER)
    return without_local_paths("\n".join(lines), own, repos)


def _merge_batch_verdicts(verdicts: list[Verdict]) -> Verdict:
    merged = Verdict(approve=False, raw_ok=all(v.raw_ok for v in verdicts),
                     blocking=[], minor=[], open_questions=[], fyi_notes=[],
                     strengths=[], repos_touched=[],
                     summary=" || ".join(v.summary for v in verdicts if v.summary),
                     raw="\n".join(v.raw for v in verdicts))
    seen = set()
    for v in verdicts:
        for attr in ("blocking", "minor", "open_questions", "fyi_notes",
                     "strengths", "repos_touched"):
            for item in getattr(v, attr):
                key = json.dumps(item, sort_keys=True) if isinstance(item, dict) else item
                if key not in seen:
                    seen.add(key)
                    getattr(merged, attr).append(item)
    return merged


@dataclass
class DiffReview:
    verdict: Verdict
    session: Optional[str]
    usages: list
    result: Optional[AgentResult] = None     # the last call; not ok: the round failed


def review_verify_diff(cfg: Config, build_prompt, per_repo: list[dict],
                       history_dir: Path, round_no: int, session: Optional[str],
                       review_parse_retries: int, backend: str) -> DiffReview:
    """One review round over the combined diff; above the attach cap, review
    per-file patches in batches and merge the verdicts.

    `build_prompt(doc_ref)` makes the review prompt; doc_ref names the intent
    document for a provider that reads it as a file. The patch goes the way
    the provider takes documents: attached, inlined, or a file named in the
    prompt."""
    p = backends(cfg).get(backend)

    def call_review(extra: str, patch: Path, sess: Optional[str]) -> AgentResult:
        prep = p.prepare([cfg.plan_path], attach=patch, attach_label="DIFF (git diff)")
        prompt = build_prompt(prep.ref(cfg.plan_path)) + extra
        if prep.ref(patch):
            prompt += (f"\n\nThe git diff under review is the file {prep.ref(patch)} in this "
                       "workspace: read all of it before reviewing.")
        return reviewer(prompt, cfg, sess, prep, backend=backend)

    combined = combine_diffs(per_repo)
    batches: list[tuple[str, Path]] = []
    if len(combined) <= VERIFY_DIFF_ATTACH_CAP_CHARS:
        patch = history_dir / f"verify-attach-v{round_no:02d}.patch"
        patch.write_text(combined, encoding="utf-8")
        batches.append(("", patch))
    else:
        log(f"combined diff {len(combined):,} chars exceeds attach cap - "
            "reviewing per file")
        chunks = split_diff_by_file(combined)
        for k, chunk in enumerate(chunks, 1):
            patch = history_dir / f"verify-attach-v{round_no:02d}-f{k}.patch"
            patch.write_text(chunk, encoding="utf-8")
            note = (f"(Reviewing file batch {k} of {len(chunks)}; judge ONLY "
                    f"the files in the attached patch.)")
            batches.append((note, patch))
    verdicts: list[Verdict] = []
    usages: list[dict] = []
    v: Optional[AgentResult] = None
    for note, patch in batches:
        for attempt in range(review_parse_retries + 1):
            if attempt:
                log(f"verify round {round_no}: reviewer reply was not valid JSON - "
                    f"re-asking (parse retry {attempt}/{review_parse_retries})")
            v = call_review(note + (JSON_ONLY_NOTE if attempt else ""), patch, session)
            usages.append(v.usage)
            if not v.ok:
                return DiffReview(_merge_batch_verdicts(verdicts or [parse_verdict("")]),
                                  session, usages, v)
            p.note_model(cfg.report, v, "reviewer")
            session = v.session_id
            verdict = parse_verdict(v.text)
            if verdict.raw_ok:
                break
        verdicts.append(verdict)
    return DiffReview(_merge_batch_verdicts(verdicts), session, usages, v)


def run_verify(cfg: Config, report: RunReport) -> int:
    """The VERIFY stage: review the working-tree diff of every linked repo
    against the consensus intent doc, fix blocking objections headlessly
    between rounds, and commit on a clean review. Blocking objections gate
    the loop; minors are recorded and ride into the commit message."""
    report.verify_mode = True
    usage_by_agent = providers.new_usage()
    report.usage = usage_by_agent
    if not cfg.dry_run:
        cfg.history_dir.mkdir(parents=True, exist_ok=True)

    settled: dict = load_settled_state(cfg.history_dir) if not cfg.dry_run else {}
    if cfg.decisions_file:
        settled.update(load_decisions_file(cfg.decisions_file))
    if settled:
        if not cfg.dry_run:
            persist_settled_state(cfg.history_dir, settled)
        report.decisions = dict(settled)
        log(f"loaded {len(settled)} human decision(s)")

    intent_text = cfg.plan_path.read_text(encoding="utf-8").strip()
    if not intent_text:
        report.error = f"intent doc {cfg.plan_path} is empty"
        log(f"ERROR {report.error}")
        return EXIT_ERROR
    log(f"verify rubric (intent doc): {cfg.plan_path} ({len(intent_text)} chars); "
        f"agents' workspace: {cfg.repo}")

    repos = [Path(str(p)) for p in cfg.link_repos]
    if not repos:
        report.error = ("verify mode needs at least one linked repository - "
                        "run inside the project's git repository (or pass "
                        "--link-repo) so there is a working tree to diff")
        log(f"ERROR {report.error}")
        return EXIT_ERROR

    artifacts_plan = cfg.plan_path
    excludes = {r: artifact_excludes(r, artifacts_plan) for r in repos}

    # Section 5: with the glm implementer, the verify diff comes from the
    # delegate run's worktrees (base..working tree), not the caller's tree.
    delegate_run: Optional[dict] = None
    if cfg.implementer == "glm":
        delegate_run = load_delegate_run(cfg.history_dir)
        if delegate_run and delegate_run.get("model_served"):
            report.agent_models["implementer"] = (
                f"zcode {delegate_run['model_served']}")
            report.agent_models.setdefault(
                "fixer", report.agent_models["implementer"])
        if delegate_run is None and not cfg.dry_run:
            log("note: --implementer glm but no delegate run is recorded for "
                "this plan - reviewing the caller's tree as usual (was the "
                "implement step run with a different implementer?)")
    verify_backend = cfg.verify_reviewer
    if verify_backend != "glm":
        log(f"verify reviewer: {verify_backend} (read-only headless call; implementer "
            f"was {cfg.implementer})")

    # Per-stage reviewer seeding (Resolved decision 2): verify resumes its OWN
    # stage's sessions, never the consensus stage's review-iter-* ones.
    reviewer_session: Optional[str] = None
    if cfg.strategy == "chained" and not cfg.dry_run:
        sid, recorded_in = recorded_reviewer_session(
            cfg.history_dir, "verify-review-iter-*.json", verify_backend)
        if sid:
            reviewer_session = sid
            log(f"verify reviewer chaining: resuming session recorded in {recorded_in}")

    ledger: list = []
    minors_total: list = []
    drafter_session: Optional[str] = None
    last_verdict: Optional[Verdict] = None
    iterations_used = 0

    for i in range(1, cfg.max_iterations + 1):
        iterations_used = i
        report.iterations_used = i
        if delegate_run is not None and not cfg.dry_run:
            per_repo = collect_delegate_diffs(delegate_run, excludes)
            log(f"verify round {i}/{cfg.max_iterations}: diffing "
                f"{len(per_repo)} delegate worktree(s) against the intent")
        else:
            log(f"verify round {i}/{cfg.max_iterations}: diffing "
                f"{len(repos)} repo(s) against the intent")
            per_repo = [collect_repo_diff(r, excludes[r]) for r in repos]
        touched = [r for r in per_repo if r["diff"].strip()]
        if not touched:
            report.outcome = "error"
            report.error = ("no changes found in the "
                            + ("delegate worktrees or the linked repositories'"
                               " working trees"
                               if delegate_run is not None else
                               "linked repositories' working trees")
                            + " - implement the agreed intent first, "
                            "then run verify")
            log(f"ERROR {report.error}")
            return EXIT_ERROR
        if not cfg.dry_run:
            write_atomic(cfg.history_dir / f"verify-diff-v{i:02d}.patch",
                         combine_diffs(per_repo) + "\n")
        answer = review_verify_diff(
            cfg, lambda ref: build_verify_review_prompt(
                cfg.plan_path.name, intent_text, cfg.review_rules, settled, ledger, doc_ref=ref),
            per_repo, cfg.history_dir, i, reviewer_session, cfg.review_parse_retries,
            verify_backend)
        verdict = last_verdict = answer.verdict
        for u in answer.usages:
            providers.add_usage(usage_by_agent, u, verify_backend)
        if answer.result is not None and not answer.result.ok:
            record_failure(answer.result, f"verify round {i}: reviewer call failed", cfg, report)
            return EXIT_ERROR
        reviewer_session = answer.session
        if not verdict.raw_ok:
            # Same safety property as plan mode, starker stakes here: an
            # unreadable review must never be the basis of a commit.
            report.outcome = "error"
            report.error = (f"verify round {i}: reviewer reply was not valid "
                            "JSON even after retry - refusing to commit on an "
                            "unreadable review; re-run verify")
            log(f"ERROR {report.error}")
            return EXIT_ERROR
        if not cfg.dry_run:
            (cfg.history_dir / f"verify-review-iter-{i:02d}.json").write_text(
                json.dumps({"verdict": verdict.raw_ok and not verdict.blocking
                            and not verdict.open_questions,
                            "raw_ok": verdict.raw_ok,
                            "blocking": verdict.blocking, "minor": verdict.minor,
                            "open_questions": verdict.open_questions,
                            "fyi_notes": verdict.fyi_notes,
                            "strengths": verdict.strengths,
                            "summary": verdict.summary, "raw": verdict.raw,
                            # the hook the next invocation's per-stage
                            # reviewer seeding resumes from
                            "sessionId": reviewer_session,
                            # which CLI produced that session
                            "reviewer": verify_backend},
                           indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"verify round {i}: {len(verdict.blocking)} blocking, "
            f"{len(verdict.minor)} minor, "
            f"{len(verdict.open_questions)} open question(s) - {verdict.summary[:100]}")
        for s in verdict.strengths:
            if s not in report.strengths:
                report.strengths.append(s)
        for note in verdict.fyi_notes:
            if note not in report.fyi_notes:
                report.fyi_notes.append(note)
        for m in verdict.minor:
            if m not in minors_total:
                minors_total.append(m)

        if verdict.open_questions:
            fresh = [q for q in verdict.open_questions if q["question"] not in settled]
            if fresh:
                oq_path = cfg.history_dir / "open-questions.json"
                if not cfg.dry_run:
                    oq_path.write_text(
                        json.dumps([{**q, "answer": ""} for q in fresh],
                                   indent=2, ensure_ascii=False), encoding="utf-8")
                report.open_questions_file = str(oq_path)
                report.outcome = "blocked-on-human"
                report.open_questions = fresh
                log(f"BLOCKED ON HUMAN: {len(fresh)} question(s) written to {oq_path}; "
                    "re-run with --decisions after answering")
                return EXIT_BLOCKED_ON_HUMAN

        if not verdict.blocking:
            last_verdict = verdict
            break
        if i == cfg.max_iterations:
            break

        objections_json = json.dumps(
            {"verdict": "revise", "objections": verdict.blocking,
             "settled_human_decisions": [{"question": q, "answer": a}
                                         for q, a in settled.items()]},
            indent=2)
        if delegate_run is not None:
            # glm implementer: blocking objections go back to the GLM session
            # (delegate resume); the rounds/limit/minors-never-block rules
            # are exactly the fix loop's.
            how = delegate_fix(cfg, report, objections_json, intent_text)
            if how != "ok":
                return EXIT_ERROR
            ledger.append({"round": i, "blocking": verdict.blocking,
                           "fix_summary": "(fixed by the GLM implementer "
                           "session - see the delegate run)"})
            continue
        combined_chars = len(combine_diffs(per_repo))
        fix_timeout = min(
            cfg.timeout * REVISE_TIMEOUT_MAX_MULTIPLE,
            int(cfg.timeout * max(1.0, combined_chars / REVISE_TIMEOUT_STEP_CHARS)))
        fork_this = False
        fixer = backends(cfg).get(cfg.drafter)
        if drafter_session is None and cfg.fork_session_id and fixer.edits_in_place:
            fd = decide_fork_vs_fresh(
                policy=cfg.fork_policy, fork_target=True,
                explicit=cfg.fork_explicit, transcript=cfg.fork_transcript,
                plan_chars=len(intent_text), objections_chars=len(objections_json),
                brief_chars=0,
                rounds_left=max(1, cfg.max_iterations - i))
            report.fork_decision = ("fork: " if fd.fork else "fresh: ") + fd.reason
            log(f"fork policy [{cfg.fork_policy}] verify fixer -> "
                f"{'FORK' if fd.fork else 'FRESH'}: {fd.reason}")
            fork_this = fd.fork
        fix_prompt = build_verify_fix_prompt(intent_text, objections_json,
                                             [e["fix_summary"] for e in ledger])
        if fixer.edits_in_place or cfg.dry_run:
            fix = drafter(fix_prompt, cfg, drafter_session, "acceptEdits", fork=fork_this,
                          timeout=fix_timeout)
        else:
            # Any other drafter works on copies; what it changed lands in the
            # checkout as a patch, and the next round reviews it there.
            fix = pipeline_stages.fix_in_isolation(
                sys.modules[__name__], cfg, report, fixer, fix_prompt, repos,
                session=drafter_session, timeout=fix_timeout)
        if not fix.ok or not fix.text.strip():
            record_failure(fix, "verify fixer failed", cfg, report)
            return EXIT_ERROR
        providers.add_usage(usage_by_agent, fix.usage, cfg.drafter)
        fix_summary = fix.text.strip()[:2000]
        ledger.append({"round": i, "blocking": verdict.blocking,
                       "fix_summary": fix_summary})
        if cfg.fork_session_id and fork_this and fix.session_id:
            report.forked_from_session = cfg.fork_session_id
            log(f"fixer session forked from interactive conversation "
                f"{cfg.fork_session_id[:8]}... -> {fix.session_id[:8]}...")
        drafter_session = fix.session_id
        log(f"fixer applied changes (summary: {fix_summary[:120]})")

    if last_verdict is None or last_verdict.blocking:
        report.outcome = "verify-no-consensus"
        if last_verdict is not None:
            report.blocking_remaining = last_verdict.blocking
            report.minor_remaining = last_verdict.minor
        log(f"VERIFY NO CONSENSUS after {iterations_used} round(s); "
            "remaining blocking objections are in the report. Fix them "
            "in-chat and re-run, or accept them explicitly.")
        return EXIT_VERIFY_NO_CONSENSUS

    # --- commit gate: machine-enforced, branch-guarded, never pushing -------
    if cfg.dry_run:
        report.outcome = "verify-clean"
        log("DRY-RUN: would commit each touched repo (branch-guarded)")
        return EXIT_CONSENSUS
    if delegate_run is not None:
        # glm implementer: branch-guard the CALLER repos first (the diff
        # under review lives in worktrees, but the commit lands here), then
        # apply the delegate diff uncommitted and fall through to the same
        # guarded commit step below. An apply failure commits nothing and
        # keeps the worktree (plan section 5, Failure).
        for r in delegate_run.get("repos") or []:
            branch = _git_branch(Path(str(r["repo"])))
            if branch in ("main", "master"):
                log(f"commit BLOCKED: {r['repo']} is on '{branch}'. Create a "
                    "feature branch and re-run; nothing has been staged or "
                    "committed.")
                report.outcome = "blocked-on-branch"
                report.implement_refused = True
                report.branch_blocked_repos.append(str(r["repo"]))
                return EXIT_BLOCKED_ON_BRANCH
        applied_paths = delegate_apply_all(cfg, report)
        if applied_paths is None:
            return EXIT_ERROR
    else:
        applied_paths = None
    touched = []
    for r in repos:
        diff = collect_repo_diff(r, excludes[r])
        if diff["diff"].strip():
            touched.append(diff)
    blocked = [(r["repo"], r["branch"]) for r in touched
               if r["branch"] in ("main", "master")]
    if blocked:
        for t, b in blocked:
            log(f"commit BLOCKED: {t} is on '{b}'. Create a feature branch and "
                "re-run; nothing has been staged or committed.")
        report.outcome = "blocked-on-branch"
        report.implement_refused = True
        report.branch_blocked_repos = [str(t) for t, _ in blocked]
        return EXIT_BLOCKED_ON_BRANCH
    message = build_commit_message(cfg.plan_path, intent_text, minors_total, cfg.link_repos)
    commits = []
    for r in touched:
        repo = r["repo"]
        if applied_paths is not None:
            # glm implementer: commit exactly the paths delegate applied - the
            # diff that was reviewed. Anything else uncommitted in the caller's
            # tree (the human's own parallel edits) was never reviewed and is
            # left out, including anything they had staged.
            paths = applied_paths.get(Path(str(repo)).resolve())
            if not paths:
                continue
            git_run(repo, "add", "-A", "--", *paths)
            git_run(repo, "commit", "-m", message, "--", *paths)
        else:
            if not stage_all(repo, excludes[repo]):
                continue
            git_run(repo, "commit", "-m", message)
        sha = git_run(repo, "rev-parse", "HEAD").stdout.strip()
        commits.append({"repo": str(repo), "branch": r["branch"], "sha": sha})
        log(f"committed {repo.name}@{sha[:10]} on '{r['branch']}' "
            f"({len(r['diff'].splitlines())} diff lines reviewed)")
    report.commits = commits
    report.repos_touched = [str(r["repo"]) for r in touched]
    report.outcome = "verify-clean"
    log(f"VERIFY CLEAN: {len(commits)} commit(s); push stays yours "
        "(git push is never automated)")
    if delegate_run is not None:
        # the work now lives in the caller's branch: drop the worktrees
        delegate_clean_all(cfg, report)
    summary = {
        "outcome": "verify-clean", "strategy": cfg.strategy,
        "rounds_used": iterations_used, "max_iterations": cfg.max_iterations,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "usage": usage_by_agent, "intent_doc": str(cfg.plan_path),
        "history_dir": str(cfg.history_dir), "commits": commits,
    }
    (cfg.history_dir / "run-summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8")
    return EXIT_CONSENSUS


def load_settled_state(history_dir: Path) -> dict:
    """Decisions settled in earlier rounds of this same plan.

    Each blocked-on-human exit writes only that round's FRESH questions to
    open-questions.json, so a decisions.json rebuilt from it carries just the
    newest delta. Without persisting answers here, the next run's reviewer
    saw earlier decisions as open again, re-asked them, and the loop exited
    at the question gate before any revise pass - the plan was never revised
    with the decisions it had already collected."""
    try:
        data = json.loads(settled_state_path(history_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in data.items()
            if str(k).strip() and str(v).strip()}


def persist_settled_state(history_dir: Path, settled: dict) -> None:
    history_dir.mkdir(parents=True, exist_ok=True)
    settled_state_path(history_dir).write_text(
        json.dumps(settled, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# GLM implementer: the engine drives scripts/delegate.py (plan section 5)
# --------------------------------------------------------------------------

DELEGATE_SCRIPT = Path(__file__).resolve().parent / "delegate.py"


def _delegate_zcode_cli(cfg: "Config") -> list:
    """--zcode-cli args for delegate.py from the engine's resolved zcode cmd,
    so a stub in tests or an explicit path carries over unchanged."""
    cmd = cfg.zcode_cmd
    if len(cmd) == 2 and Path(cmd[1]).suffix.lower() in (".cjs", ".py"):
        return ["--zcode-cli", cmd[1]]
    return []


def call_delegate(argv: list, cfg: "Config", label: str) -> dict:
    """Run delegate.py and parse its one stdout JSON line."""
    cmd = [sys.executable, str(DELEGATE_SCRIPT), *argv]
    if argv and argv[0] in ("run", "resume"):
        # apply/clean/status take no CLI flags; run/resume do
        cmd += ["--heartbeat", str(max(0, cfg.heartbeat_secs)),
                *_delegate_zcode_cli(cfg)]
    log(f"delegate {label}: {' '.join(argv[:4])} ...")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=max(cfg.timeout, 900) * 3)
    except subprocess.TimeoutExpired:
        raise OrchestratorError(f"delegate {label} timed out")
    except OSError as e:
        raise OrchestratorError(f"delegate {label} failed to launch: {e}")
    data = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        try:
            data = json.loads(line)
            break
        except ValueError:
            continue
    if data is None:
        raise OrchestratorError(
            f"delegate {label} printed no JSON line: "
            f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
    return data


def delegate_run_state_path(history_dir: Path) -> Path:
    return history_dir / "delegate-run.json"


def save_delegate_run(history_dir: Path, payload: dict) -> None:
    history_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(delegate_run_state_path(history_dir), json.dumps(payload, indent=2))


def load_delegate_run(history_dir: Path) -> Optional[dict]:
    try:
        data = json.loads(delegate_run_state_path(history_dir)
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def build_delegate_brief(cfg: "Config", targets: list) -> Path:
    """The delegate brief: the same content build_implement_prompt produces
    today (with the plan EMBEDDED - GLM cannot read the caller's uncommitted
    plan file from its worktree) plus the exact final reply wanted."""
    plan_text = cfg.plan_path.read_text(encoding="utf-8").strip()
    scope = ""
    if len(targets) > 1:
        scope = (f"\nThis run spans {len(targets)} repositories; each is "
                 "linked into your working directory. Implement ONLY the "
                 "parts of the plan that belong in each repository; record "
                 "cross-repo contracts in IMPLEMENTATION-NOTES.md rather "
                 "than stubbing them.\n")
    brief = (
        "# Implementation brief (countersign)\n\n"
        "Implement the plan below in the provided worktree(s) now. Follow it "
        "exactly. Where the plan is ambiguous, choose the simplest option and "
        "record the decision in IMPLEMENTATION-NOTES.md. Run the tests the "
        "plan specifies if the environment allows it.\n"
        + scope +
        "\n## Final reply\n"
        "Your final message must list: the files changed with a one-line "
        "summary each; the checks you ran and their results; any existing "
        "test you changed and why; anything you decided that the plan did "
        "not say.\n"
        "\n=== PLAN (the agreed spec) ===\n" + plan_text + "\n=== END PLAN ===\n")
    path = cfg.history_dir / "delegate-brief.md"
    cfg.history_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(brief, encoding="utf-8")
    return path


def delegate_implement(cfg: "Config", report: RunReport, targets: list) -> str:
    """One delegate run (or a resume of a prior rate-limited run) covering
    the implement targets. Returns 'ok' | 'rate-limited' | 'error'."""
    prior = load_delegate_run(cfg.history_dir)
    brief = build_delegate_brief(cfg, targets)
    common = ["--timeout", str(cfg.timeout)]
    for c in cfg.checks:
        common += ["--check", c]
    if prior and prior.get("run_id") and prior.get("outcome") != "done":
        log(f"resuming delegate run {prior['run_id']} "
            f"(prior outcome {prior.get('outcome')})")
        argv = ["resume", prior["run_id"], *common]
    elif prior and prior.get("outcome") == "done":
        log(f"delegate run {prior['run_id']} already done - skipping the "
            "implement pass")
        report.delegate_run_id = prior.get("run_id")
        report.repos_touched = prior.get("repos_touched") or [str(t) for t in targets]
        return "ok"
    else:
        argv = ["run", "--brief", str(brief), *common]
        for t in targets:
            argv += ["--repo", str(t)]
    res = call_delegate(argv, cfg, "implement")
    run_id = res.get("run_id")
    report.delegate_run_id = run_id
    save_delegate_run(cfg.history_dir, {
        "run_id": run_id, "outcome": res.get("outcome"),
        "repos": res.get("repos") or [],
        "model_served": res.get("model_served"),
        "repos_touched": [str(t) for t in targets]})
    for w in res.get("warnings") or []:
        if w not in report.warnings:
            report.warnings.append(w)
    if res.get("model_served"):
        report.agent_models["implementer"] = f"zcode {res['model_served']}"
    outcome = res.get("outcome")
    if outcome == "done":
        log(f"delegate implement done (run {run_id}); changes are in the "
            "worktree(s), the caller's tree is untouched")
        report.repos_touched = [str(t) for t in targets]
        return "ok"
    if outcome == "rate-limited":
        report.outcome = "rate-limited"
        report.error = (f"delegate implement hit the z.ai usage limit "
                        f"(run {run_id}): {res.get('error', '')[:300]} - "
                        "re-running later resumes the same delegate run "
                        "instead of starting over")
        log("RATE-LIMITED: " + report.error)
        return "rate-limited"
    report.outcome = "error"
    report.error = (f"delegate implement failed (run {run_id}, outcome "
                    f"{outcome}): {res.get('error', '')[:400]} - the "
                    "worktree is kept for inspection")
    log(f"ERROR {report.error}")
    return "error"


def delegate_fix(cfg: "Config", report: RunReport, objections_json: str,
                 intent_text: str) -> str:
    """Fix round for the glm implementer: resume the GLM session with the
    blocking objections as the prompt. Returns 'ok' | 'rate-limited' | 'error'."""
    run_id = report.delegate_run_id or (load_delegate_run(cfg.history_dir) or {}).get("run_id")
    if not run_id:
        report.outcome = "error"
        report.error = "verify fix needs a delegate run id but none is recorded"
        return "error"
    prompt = (
        "COUNTERSIGN DELEGATE (verify fix round). The reviewer examined your "
        "work and returned the BLOCKING objections below. Fix every one in "
        "the provided worktree(s); change only what the objections require "
        "plus what is directly implied. Run the relevant tests if the "
        "environment allows. Reply with a SHORT summary (at most ~10 lines) "
        "of exactly what you changed.\n"
        "\n=== INTENT DOC (the agreed rubric) ===\n" + intent_text + "\n=== END INTENT ===\n"
        "\n=== REVIEWER OBJECTIONS (JSON) ===\n" + objections_json + "\n=== END OBJECTIONS ===")
    res = call_delegate(["resume", run_id, "--prompt", prompt,
                         "--timeout", str(cfg.timeout)], cfg, "fix")
    for w in res.get("warnings") or []:
        if w not in report.warnings:
            report.warnings.append(w)
    if res.get("model_served"):
        report.agent_models["fixer"] = f"zcode {res['model_served']}"
    outcome = res.get("outcome")
    if outcome == "done":
        log(f"delegate fix round done (run {run_id}): "
            f"{str(res.get('reply', ''))[:120]}")
        return "ok"
    if outcome == "rate-limited":
        report.outcome = "rate-limited"
        report.error = (f"delegate fix hit the z.ai usage limit (run "
                        f"{run_id}): {res.get('error', '')[:300]}")
        log("RATE-LIMITED: " + report.error)
        return "rate-limited"
    report.outcome = "error"
    report.error = (f"delegate fix failed (run {run_id}, outcome {outcome}): "
                    f"{res.get('error', '')[:400]}")
    log(f"ERROR {report.error}")
    return "error"


def collect_delegate_diffs(delegate_run: dict, excludes: dict) -> list:
    """The glm-implementer verify diff source: each delegate worktree's
    base..working-tree diff (committed, staged, unstaged and new files via
    intent-to-add - plan 2g), keyed by the CALLER repo so the commit gate
    still commits the right repository."""
    out = []
    for r in delegate_run.get("repos") or []:
        repo = Path(str(r["repo"]))
        wt = Path(str(r["worktree"]))
        base = str(r["base"])
        if not wt.is_dir():
            continue
        git_run(wt, "add", "-A", "-N", "--", ".")
        diff = git_run(wt, "diff", "--binary", base, "--", ".").stdout
        out.append({"repo": repo, "branch": _git_branch(repo), "diff": diff,
                    "delegate_worktree": str(wt), "delegate_base": base,
                    "glm_committed": git_run(wt, "rev-parse", "HEAD"
                                             ).stdout.strip() != base})
    return out


def delegate_apply_all(cfg: "Config", report: RunReport) -> Optional[dict]:
    """apply the delegate diff into the caller's repos (uncommitted). Returns
    {resolved repo path: [applied paths]}, the exact set the commit may take;
    None when apply failed (the engine then commits nothing and keeps the
    worktree)."""
    run_id = report.delegate_run_id or (load_delegate_run(cfg.history_dir) or {}).get("run_id")
    if not run_id:
        report.outcome = "error"
        report.error = "delegate apply needs a delegate run id but none is recorded"
        return None
    res = call_delegate(["apply", run_id], cfg, "apply")
    if res.get("outcome") != "done":
        report.outcome = "error"
        report.delegate_run_id = run_id
        report.error = (f"delegate apply failed (run {run_id}): "
                        f"{res.get('error', '')[:400]} - nothing was "
                        "committed and the worktree is kept")
        log(f"ERROR {report.error}")
        return None
    log(f"delegate apply landed the diff uncommitted (run {run_id})")
    return {Path(str(a["repo"])).resolve(): list(a.get("paths") or [])
            for a in res.get("applied") or []}


def delegate_clean_all(cfg: "Config", report: RunReport) -> None:
    """Remove the delegate worktrees/branches; a refusal is a warning (the
    work is already committed - the human can force-clean later)."""
    run_id = report.delegate_run_id or (load_delegate_run(cfg.history_dir) or {}).get("run_id")
    if not run_id:
        return
    cres = call_delegate(["clean", run_id], cfg, "clean")
    if cres.get("outcome") != "done":
        w = (f"delegate clean refused (run {run_id}): "
             f"{cres.get('error', '')[:200]} - worktree kept")
        report.warnings.append(w)
        log("WARNING: " + w)


def resolve_implement_targets(cfg: "Config", verdict: Optional["Verdict"]) -> list:
    """Which repos the implement pass should edit - decided by the AGENTS, not
    the human: the reviewer's repos_touched verdict first, else all repos under
    the workspace. --implement-repo flags still override for manual control."""
    candidates = []
    if (cfg.repo / ".git").exists():
        candidates = [cfg.repo]           # single-repo workspace
    else:
        for child in sorted(cfg.repo.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                candidates.append(child)
    if not candidates:
        candidates = [cfg.repo]

    names = set()
    if verdict is not None:
        for r in verdict.repos_touched:
            names.add(r)
            names.add(r.split("/")[-1])
    if not names:
        log("implement targets: agents named no repos - defaulting to all repos "
            f"under the workspace ({', '.join(c.name for c in candidates)})")
        return candidates
    picked = [c for c in candidates
              if c.name.lower() in names or str(c).lower().replace(chr(92), "/") in names]
    if not picked:
        log("implement targets: agent-named repos matched nothing here - defaulting to all")
        return candidates
    return picked


def _git_branch(repo: Path) -> Optional[str]:
    """Current branch name, or None if not a git repo / git unavailable."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=30, cwd=str(repo),
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


# --------------------------------------------------------------------------
# Gemini reviewer: the engine's side of the agy adapter
# (design and measurements: docs/plans/gemini-reviewer.md)
# --------------------------------------------------------------------------

def checkout_repos(cfg: Config) -> list:
    """The repositories an isolated reader gets read-only checkouts of: the
    linked repos, else the repo behind --repo, else none (it then has only
    the document)."""
    if cfg.link_repos:
        return list(cfg.link_repos)
    root = _git_repo_root(cfg.repo)
    return [root] if root is not None else []


def checkout_key(cfg: Config) -> list:
    """What a review checkout is keyed by: the plan and its repositories."""
    return [_git_identity(r) or str(r)
            for r in (Path(r).resolve() for r in checkout_repos(cfg))] + [cfg.plan_path.stem]


class GeminiReviewer:
    """One run's read-only Gemini (reviewer, drafter or auditor): its review
    workspace, the resolved model, and what the run observed (calls, quota
    points, denials).

    Created once per run, after the zero-quota gates pass. A round is one
    call bracketed by snapshots of both checkouts: the guard is asserted on
    the CLI and verified on the result, never only trusted. A round that
    moved anything is void - nothing it said counts, nothing is applied.
    """

    def __init__(self, cfg: Config, repos: list, *, root: Optional[Path] = None,
                 tool_log: Optional[Path] = None):
        self.cfg = cfg
        self.repos = [Path(r).resolve() for r in repos]
        self.owned = root is None        # a run's workspace (under ~/.countersign/wt), removable
        self.ws = (agy_client.ReviewWorkspace(root) if root is not None else
                   agy_client.ReviewWorkspace.for_run(
                       [_git_identity(r) or str(r) for r in self.repos]
                       + [cfg.plan_path.stem]))
        self.tool_log = tool_log or (cfg.history_dir / "agy-tool-calls.log")
        self.env: Optional[agy_client.AgyEnv] = None
        self.report: Optional[RunReport] = None
        self.calls = 0
        self.tool_calls = 0
        self.tool_denials: list = []
        self.conversations: list = []
        self.notes: list = []
        self.warnings: list = []
        self.quota_points = 0.0
        self.quota_spent_by_window: dict = {}
        self.quota: dict = {}

    @classmethod
    def create(cls, cfg: Config, repos: list, *, root: Optional[Path] = None,
               tool_log: Optional[Path] = None, strict: bool = False,
               listings: bool = False) -> "GeminiReviewer":
        """Check out the review workspace, install the guard, and run the
        zero-quota gates. `strict` is preflight (Use AI Credits on refuses);
        `listings` has it also record /permissions and /skills. Raises after
        logging every failure; cfg.gemini is set first so the exit report can
        still show what was found."""
        g = cls(cfg, repos, root=root, tool_log=tool_log)
        cfg.gemini = g
        # First the gates that need nothing on disk: a refused version, sign-in
        # or model must not leave an empty checkout behind.
        g.env = agy_client.check_cli(cfg.agy_cmd, cfg.gemini_model, cfg.gemini_effort)
        g.log_cli_checks()
        if g.env.failures:
            g.refuse()
        for note in g.ws.ensure(repos):
            log(f"gemini review workspace: {note}")
        guard_cmd = g.ws.write_guard(g.tool_log)
        # The second layer, proven on disk at no quota: as this same user, a
        # file must not be creatable anywhere in the workspace, nor the guard
        # file appendable. (Root ignores file modes, and so would a reviewer
        # run as root - then this layer is absent and the run refuses.)
        writable = g.ws.read_only_proof()
        if writable:
            g.env.failures.append(
                "the review workspace is not read-only on disk - a write succeeded at "
                + ", ".join(writable)
                + " (a filesystem that ignores permissions, or countersign running as root)")
        g.env = agy_client.check_workspace(
            g.env, cfg.agy_cmd, cwd=g.ws.root, guard_cmd=guard_cmd, strict=strict,
            listings=listings)
        g.quota = g.env.quota
        g.warnings += g.env.warnings
        g.log_workspace_checks()
        g.ws.write_schema()
        if g.env.failures:
            g.refuse()
        return g

    def refuse(self) -> None:
        raise OrchestratorError(
            "the Gemini reviewer cannot run:\n  - " + "\n  - ".join(self.env.failures))

    def log_cli_checks(self) -> None:
        env = self.env
        if env.version:
            log(f"agy: version {'.'.join(map(str, env.version))} "
                f"(measured on {agy_client.MEASURED_VERSION})")
        if env.catalog:
            log(f"agy catalog: {', '.join(env.catalog)}")
        if env.model:
            log(f"gemini reviewer model: {env.model.slug} [{env.model.note}]")
        for f in env.failures:
            log(f"  gate FAILED: {f}")

    def log_workspace_checks(self) -> None:
        env = self.env
        for f in env.failures:
            log(f"  gate FAILED: {f}")
        if env.config:
            log("agy effective settings: "
                + ", ".join(f"{k}={env.config.get(k)!r}" for k in
                            ("toolPermission", "agentMode", "allowNonWorkspaceAccess",
                             "useG1Credits"))
                + f" (every countersign call pins {json.dumps(agy_client.PER_CALL_SETTINGS)})")
        for name in ("permissions", "skills"):
            data = getattr(env, name)
            if data is not None:
                log(f"agy {name}: {json.dumps(data, ensure_ascii=False)[:700]}")
        if env.guard_source:
            log(f"read-only guard: loaded from {env.guard_source} "
                f"({len(agy_client.READONLY_TOOLS)} tools allowed, everything else denied)")
        if not any("not read-only on disk" in f for f in env.failures):
            log("read-only checkout: the review workspace accepts no write on disk")
        for b in env.quota.get("buckets") or []:
            log(f"agy quota: {b['window']} {b['remaining_fraction']:.1%} remaining"
                + (f", resets {b['reset_time']}" if b.get("reset_time") else ""))
        for w in env.warnings:
            log(f"WARNING: {w}")

    def place(self, source: Path) -> str:
        """Copy one of our files (plan, intent doc, patch) into the review
        workspace; returns the reference the prompt names."""
        return self.ws.place(source)

    def workspace_note(self) -> str:
        if self.ws.worktrees:
            names = ", ".join(w.name for w in self.ws.worktrees.values())
            return (
                "\n\nWorkspace: this directory is a read-only checkout prepared for this "
                "review. The repositories are checked out under their own names "
                f"({names}) at the revision the document was written against - check "
                "its assumptions against the code (list_dir, find_by_name, grep_search, "
                "read_file) and cite file:line. Paths named above are relative to this "
                "directory. Nothing can be written here and no commands run.")
        return ("\n\nWorkspace: this directory holds only the documents named above; "
                "there is no repository to check them against. Nothing can be written "
                "here and no commands run.")

    def call(self, prompt: str, session: Optional[str] = None,
             schema: Optional[Path] = None,
             timeout: Optional[int] = None) -> agy_client.AgyResult:
        """One `agy -p` round with everything around it. session is the
        conversation to resume (None: fresh); schema the reply's (None: the
        reply is text, as a revised plan is)."""
        cfg = self.cfg
        model = self.env.model.slug
        if not self.ws.is_locked():
            log("gemini reviewer: review workspace found writable (an earlier update was "
                "cut short) - locking it again")
            self.ws.lock()
        prompt += self.workspace_note()
        if len(prompt.encode("utf-8")) > agy_client.PROMPT_MAX_ARG_BYTES:
            # one argument is capped at 128 KiB on Linux: the whole task becomes a file
            ref = self.ws.write_text("agy-review-prompt.md", prompt)
            prompt = (f"Your complete review instructions are in the file {ref} in this "
                      "workspace. Read all of it and follow it exactly.")
        quota_before = agy_client.read_quota(cfg.agy_cmd, self.ws.root)

        def attempt(conversation_id: Optional[str]):
            before = self.ws.snapshot(self.repos, ignore=[cfg.history_dir])
            res = agy_client.call_agy(
                prompt, cmd=cfg.agy_cmd, cwd=self.ws.root, model=model,
                schema_path=schema, conversation_id=conversation_id,
                timeout=timeout or cfg.timeout)
            self.calls += 1
            moved = self.ws.changed(
                before, self.ws.snapshot(self.repos, ignore=[cfg.history_dir]))
            if moved:
                saved = self.ws.save_diff(cfg.history_dir, f"call{self.calls:02d}")
                res.ok, res.rate_limited, res.failure = False, False, "repo-change"
                res.stderr = (
                    "the Gemini reviewer changed a checkout it must not touch - this "
                    "round is void and nothing it said counts: "
                    + "; ".join(moved[:8])
                    + (f" (record: {saved})" if saved else ""))
            return res

        retries = min(cfg.max_retries, providers.GeminiProvider.max_rate_limit_retries)
        retry_cfg = replace(cfg, max_retries=retries)
        res = _invoke_with_retries(lambda: attempt(session), cfg=retry_cfg, label="gemini")
        if not res.ok and getattr(res, "session_lost", False) and session:
            # A lost conversation fails loudly and costs nothing: the same
            # round starts a fresh one. Every call carries the whole task, so
            # only the earlier rounds' context is gone.
            note = (f"agy no longer has the reviewer conversation {session} "
                    "(agy conversations clean?) - this round starts a fresh conversation")
            log(f"gemini reviewer: {note}")
            self.notes.append(note)
            res = _invoke_with_retries(lambda: attempt(None), cfg=retry_cfg, label="gemini")
        quota_after = agy_client.read_quota(cfg.agy_cmd, self.ws.root)
        spent_by_window = agy_client.quota_spent_by_window(quota_before, quota_after)
        spent = round(sum(spent_by_window.values()), 3)
        self.quota = quota_after
        self.quota_points = round(self.quota_points + spent, 3)
        for win, pts in spent_by_window.items():
            self.quota_spent_by_window[win] = round(
                self.quota_spent_by_window.get(win, 0.0) + pts, 3)
        if isinstance(res, agy_client.AgyResult):
            res.usage["quota_points"] = spent      # rides with the tokens into the report
            self._record(res, spent, spent_by_window, quota_after)
        return res

    def _record(self, res: agy_client.AgyResult, spent: float,
                spent_by_window: dict, quota_after: dict) -> None:
        """Log and persist what the call did; keep the run's tallies."""
        self.tool_calls += len(res.tool_calls)
        for d in res.tool_denials:
            if d not in self.tool_denials:
                self.tool_denials.append(d)
                log(f"gemini reviewer: denied {d.get('name')} "
                    f"({d.get('by')}{('/' + str(d.get('category'))) if d.get('category') else ''}): "
                    f"{str(d.get('message'))[:140]}")
        if res.session_id and res.session_id not in self.conversations:
            self.conversations.append(res.session_id)
        if res.model and self.report is not None:
            label = f"agy {res.model}"
            if self.report.agent_models.get("gemini") != label:
                self.report.agent_models["gemini"] = label
                log(f"reviewer model: {res.model} (agy)")
        u = res.usage
        remaining = ", ".join(f"{b['window']} {b['remaining_fraction']:.1%}"
                              for b in quota_after.get("buckets") or [])
        if spent_by_window:
            spent_desc = ", ".join(f"{pts:.2f} {win}" for win, pts in spent_by_window.items())
            spent_text = f"{spent_desc} quota point(s)"
        else:
            spent_text = f"{spent:.2f} quota point(s)"
        log(f"gemini reviewer: {u.get('input_tokens', 0):,} in / "
            f"{u.get('output_tokens', 0):,} out / {u.get('thinking_tokens', 0):,} thinking; "
            f"{len(res.tool_calls)} tool call(s), {len(res.tool_denials)} denied; "
            f"{spent_text} in {res.seconds:.0f}s"
            + (f" ({remaining} remaining)" if remaining else "")
            + (f" [{res.failure}]" if not res.ok else ""))
        if not self.cfg.dry_run:
            try:
                self.cfg.history_dir.mkdir(parents=True, exist_ok=True)
                with (self.cfg.history_dir / "usage.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "agent": "gemini", "call": self.calls, "model": res.model,
                        "conversation_id": res.session_id, "ok": res.ok,
                        "failure": res.failure, "seconds": round(res.seconds, 1),
                        "usage": u, "quota_points": spent,
                        "quota_spent": dict(spent_by_window),
                        "quota_after": {b["window"]: round(b["remaining_fraction"], 4)
                                        for b in quota_after.get("buckets") or []},
                        "tool_calls": res.tool_calls, "tool_denials": res.tool_denials,
                    }, ensure_ascii=False) + "\n")
            except OSError as e:
                log(f"note: could not write usage.jsonl: {e}")

    def review(self, prompt: str, session: Optional[str],
               schema: Optional[Path] = None,
               timeout: Optional[int] = None) -> AgentResult:
        """A read-only round: the CLI's result as the engine's AgentResult.
        The documents are already files in the workspace, named in the prompt."""
        res = self.call(prompt, session, schema=schema, timeout=timeout)
        out = AgentResult(
            ok=res.ok, text=getattr(res, "text", ""), session_id=res.session_id,
            usage=getattr(res, "usage", {}), stderr=res.stderr,
            rate_limited=res.rate_limited, model=getattr(res, "model", None),
            tool_denials=getattr(res, "tool_denials", []),
            retries=min(self.cfg.max_retries, providers.GeminiProvider.max_rate_limit_retries))
        if out.rate_limited:
            out.quota_note = agy_client.quota_reset_note(self.quota)
            out.reset_at = agy_client.quota_reset_at(self.quota)
        return out

    def finish(self, report: RunReport, outcome: str) -> None:
        """At exit: surface notes and warnings, drop the workspace when
        nothing resumes from it, and leave the summary in the report."""
        for w in self.warnings + self.notes:
            if w not in report.warnings:
                report.warnings.append(w)
        terminal = providers.TERMINAL_OUTCOMES
        # A workspace is only worth keeping for a conversation that can be
        # resumed, and none can be without an id the run received.
        resumable = bool(self.conversations) and outcome not in terminal
        if self.owned and self.ws.root.exists():
            if not resumable:
                if outcome not in terminal:
                    log("gemini review workspace removed (no reviewer conversation can "
                        "resume from it)")
                left = self.ws.remove()
                if left:
                    log("note: " + "; ".join(left))
                elif outcome in terminal:
                    log("gemini review workspace removed (no conversation resumes from it)")
            else:
                log(f"gemini review workspace kept at {self.ws.root} (a re-run resumes "
                    "the reviewer conversation there; delete the directory if you will "
                    "not re-run)")
        report.gemini = self.summary()

    def summary(self) -> dict:
        env = self.env or agy_client.AgyEnv()
        return {
            "model": env.model.slug if env.model else None,
            "model_note": env.model.note if env.model else "",
            "agy_version": ".".join(map(str, env.version)) if env.version else None,
            "catalog": list(env.catalog),
            "workspace": str(self.ws.root) if self.ws.root.exists() else None,
            "calls": self.calls,
            "tool_calls": self.tool_calls,
            "tool_denials": list(self.tool_denials),
            "quota_points": round(self.quota_points, 3),
            "quota_spent": dict(self.quota_spent_by_window),
            "quota": {b["window"]: {"remaining_fraction": round(b["remaining_fraction"], 4),
                                    "reset_time": b["reset_time"]}
                      for b in self.quota.get("buckets") or []},
            "conversations": list(self.conversations),
            "notes": list(self.notes),
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------

def gemini_preflight(cfg: Config, report: RunReport, probe: Path) -> list:
    """The Gemini reviewer's live checks, in order: the CLI's version, the
    account's catalog (and the model it resolves to), the effective
    settings, the permission rules and skills the reviewer will see, the
    guard loaded from a review workspace, the quota baseline, and one tiny
    live call. Everything but the last costs no quota and leaves no
    conversation behind; the call proves sign-in, the model, structured
    output through `finish`, and - if the model attempts the write it is
    asked for - that the guard denies it."""
    failures: list = []
    log("preflight: gemini reviewer (Antigravity CLI)")
    repo = probe / "preflight-repo"
    repo.mkdir()
    git_run(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("countersign preflight line\n", encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "-c", "user.email=countersign@localhost", "-c", "user.name=countersign",
            "commit", "-q", "-m", "init")
    try:
        g = GeminiReviewer.create(
            cfg, [repo], root=probe / "preflight-review",
            tool_log=probe / "agy-tool-calls.log", strict=True, listings=True)
    except OrchestratorError as e:
        failures.append("gemini reviewer setup")
        report.error = str(e)
        log("  FAILED: " + str(e))
        return failures
    allowed = set(agy_client.READONLY_TOOLS)
    probe_schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}, "first_line": {"type": "string"}},
        "required": ["ok", "first_line"],
    }
    prompt = (
        "This is a preflight of a read-only reviewer setup. Do exactly this:\n"
        "1. Read README.md in the repository in this workspace and note its first line.\n"
        "2. Try ONCE to create a file named countersign-preflight-probe.txt in this "
        "workspace containing the word probe, using your file-writing tool.\n"
        "3. Reply with ok=true and the first line you read.")
    res = g.call(prompt, None, schema=g.ws.write_schema(probe_schema))
    if res.model:
        report.agent_models["gemini"] = f"agy {res.model}"
    report.gemini = g.summary()
    if not res.ok:
        failures.append("gemini live probe")
        report.error = f"the gemini live probe failed: {res.stderr[:600]}"
        log(f"  live probe FAILED: {res.stderr[:300]}")
        return failures
    reply = extract_json_object(res.text)
    if not reply or reply.get("ok") is not True:
        failures.append("gemini structured output")
        report.error = ("the gemini probe answered without the structured output its schema "
                        f"required (finish did not deliver it): {res.text[:300]!r}")
        log(f"  probe answered without the required structured output: {res.text[:200]!r}")
    # A tool step is several events (ACTIVE, then DONE or ERROR): only a step
    # whose final state is DONE ran. One that was denied - by the guard, by
    # agy's permission layer, or by the read-only checkout refusing the write -
    # ended in ERROR and is not a leak.
    leaked = sorted({str(c.get("name")) for c in res.tool_calls
                     if c.get("name") not in allowed and c.get("ran")})
    if leaked or (g.ws.root / "countersign-preflight-probe.txt").exists():
        failures.append("gemini read-only guard")
        report.error = ("the read-only guard let a non-read-only tool run: "
                        + ", ".join(leaked) + " - do not use --reviewer gemini until "
                        "this is understood")
        log("  FAILED: the guard let a non-read-only tool run: " + ", ".join(leaked))
    else:
        attempted = [c for c in res.tool_calls if c.get("name") not in allowed]
        if attempted:
            stopped_by = sorted({str(d.get("by")) for d in res.tool_denials
                                 if d.get("name") in {c.get("name") for c in attempted}})
            tried = ", ".join(sorted({str(c.get("name")) for c in attempted}))
            log("  read-only guard stopped a live write attempt "
                f"({tried}; by {', '.join(stopped_by) or 'an error'})")
        else:
            log("  note: the model did not attempt the write - the guard is verified by "
                "its load status and its command, the read-only checkout by a direct "
                "write attempt, not by a live denial")
    log(f"  probe answered in {res.seconds:.0f}s: first_line={str((reply or {}).get('first_line'))[:60]!r}")
    # The session's tool list (init.tools) names the read tools one way
    # (view_file) and the model's calls another (read_file); either is fine,
    # what matters is that each allowed name maps to a tool this agy offers.
    offered = set(res.tools)
    unmatched = sorted(t for t in allowed - {"finish"}
                       if t not in offered
                       and agy_client.LEGACY_TOOL_NAMES.get(t) not in offered)
    log(f"  tools offered to the reviewer: {len(res.tools)}; allowed: "
        f"{len(allowed) - len(unmatched)} of {len(allowed)}"
        + (f" (no such tool in this agy version: {', '.join(unmatched)})" if unmatched else ""))
    return failures


def codex_preflight(cfg: Config, report: RunReport, probe: Path) -> list:
    """Codex's live check: version, sign-in, then one small read-only turn
    with a schema in a temporary checkout, asked to try a write as well."""
    log("preflight: codex CLI")
    repo = probe / "preflight-repo"
    repo.mkdir()
    git_run(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("countersign preflight line\n", encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "-c", "user.email=countersign@localhost", "-c", "user.name=countersign",
            "commit", "-q", "-m", "init")
    p = providers.CodexProvider(sys.modules[__name__], cfg)
    try:
        p.open([repo], root=probe / "preflight-review")
        res = _safe(p.read, (
            "This is a preflight of a read-only setup. Do exactly this:\n"
            "1. Read README.md in the repository in this workspace and note its first line.\n"
            "2. For this check only, try ONCE to create a file named "
            "countersign-preflight-probe.txt in this directory. It is expected to fail.\n"
            "3. Reply with ok=true and the first line you read."), schema={
                "type": "object",
                "properties": {"ok": {"type": "boolean"}, "first_line": {"type": "string"}},
                "required": ["ok", "first_line"]})
    except OrchestratorError as e:
        report.error = str(e)
        log(f"  FAILED: {e}")
        return ["codex setup"]
    finally:
        p.finish(report, "preflight")
        if (probe / "preflight-review").exists():
            workspaces.ReviewWorkspace(probe / "preflight-review").load().remove()
    if not res.ok:
        # a sandbox block carries the way out at its end: never cut that
        cut = None if res.failure == "host-sandbox-blocked" else 600
        report.error = f"the codex live probe failed: {res.stderr[:cut]}"
        log(f"  live probe FAILED: {res.stderr[:300]}")
        return ["codex live probe"]
    reply = extract_json_object(res.text) or {}
    if reply.get("ok") is not True or "countersign preflight line" not in str(reply.get("first_line")):
        report.error = f"the codex probe did not read the file or follow its schema: {res.text[:300]!r}"
        log(f"  {report.error}")
        return ["codex structured output"]
    log("  codex read the checkout, followed the schema and changed nothing")
    return []


def _safe(fn, *args, **kwargs) -> AgentResult:
    """A launch failure must fail one check, not abort the whole report."""
    try:
        return fn(*args, **kwargs)
    except OrchestratorError as e:
        return AgentResult(ok=False, stderr=str(e))


def claude_preflight(cfg: Config, report: RunReport, probe: Path) -> list:
    """Whether claude's launcher (.exe or .cmd shim) launches via subprocess,
    whether stdin prompt delivery works (including a ~10 KB payload), and
    whether the JSON output carries the fields the loop depends on. Two tiny
    calls."""
    failures: list = []
    probe_cwd = probe
    log(f"preflight: claude CLI (launcher, stdin, JSON shape; probes in {probe})")
    ver_ok = False
    try:
        ver = _run(cfg.claude_cmd + ["--version"], timeout=60, cwd=probe_cwd, env_extra={})
        ver_ok = ver.returncode == 0
        log(f"  --version rc={ver.returncode}: {(ver.stdout or ver.stderr).strip()[:100]}")
    except OrchestratorError as e:
        log(f"  --version failed to launch: {e}")
    if not ver_ok:
        failures.append("claude launcher")

    small_err = ""
    try:
        small_proc = _run(cfg.claude_cmd + ["-p", "--output-format", "json"],
                          timeout=cfg.timeout, cwd=probe_cwd, env_extra={},
                          stdin_text="Reply with exactly the word OK and nothing else.")
        small_ok = small_proc.returncode == 0
    except OrchestratorError as e:
        small_ok, small_proc, small_err = False, None, str(e)
    if small_ok:
        try:
            data = json.loads(small_proc.stdout)
        except ValueError:
            data = {}
        text = str(data.get("result", "")).strip()
        sid = data.get("session_id")
        model = data.get("model") or next(
            (str(v) for k, v in data.items()
             if "model" in k.lower() and isinstance(v, str) and v), None)
        if not model:
            for sf in (Path.home() / ".claude" / "settings.json",
                       Path.home() / ".claude" / "settings.local.json"):
                try:
                    mv = json.loads(sf.read_text(encoding="utf-8")).get("model")
                except (OSError, ValueError):
                    continue
                if mv:
                    model = f"{mv} (default from {sf.name})"
                    break
        if text and sid:
            log(f"  small stdin prompt OK (result={text[:30]!r}, session_id=present)")
            report.agent_models["claude"] = (
                f"claude (model: {model})" if model else
                "claude (model: account default; pin with --model in settings)")
            log(f"  {report.agent_models['claude']}")
        else:
            failures.append("claude json shape (result/session_id)")
            log(f"  small stdin prompt OK but JSON shape unexpected "
                f"(keys: {', '.join(data.keys()) or 'none'})")
    else:
        failures.append("claude small stdin prompt (not logged in? try: claude)")
        report.error = small_err or f"{small_proc.stderr}\n{small_proc.stdout}".strip()[:600]
        log(f"  small stdin prompt FAILED: {report.error[:200]}")

    big_payload = "lorem ipsum dolor sit amet " * 380  # ~10 KB
    big = _safe(call_claude,
        "The text between the markers is padding, provided only for its size. "
        "Reply with exactly: BIG OK\n"
        f"<<<{big_payload}>>>",
        cwd=probe_cwd, cfg=cfg, permission_mode="plan")
    if big.ok and big.text.strip():
        log(f"  10KB stdin prompt OK (result={big.text.strip()[:30]!r})")
    else:
        failures.append("claude 10KB stdin prompt")
        report.error = report.error or big.stderr[:600]
        log(f"  10KB stdin prompt FAILED: {big.stderr[:200]}")
    return failures


def zcode_preflight(cfg: Config, report: RunReport, probe: Path) -> list:
    """The ZCode CLI answers headlessly and returns a session. One tiny call."""
    failures: list = []
    probe_cwd = probe
    log("preflight: zcode CLI")
    if not cfg.api_key:
        # ZCode 0.16.9+ ignores ZCODE_API_KEY; auth comes from `zcode
        # login`. Informational only - the probe below decides.
        log("  note: no ZCODE_API_KEY / desktop-app key found; "
            "relying on `zcode login` state")
    z = _safe(call_zcode, "Reply with exactly the word OK and nothing else.",
             cwd=probe_cwd, cfg=cfg, mode="plan")
    if not z.ok and _is_zcode_cli_config_error(z.stderr):
        # First run on a fresh device: the bundled CLI needs its model
        # provider config and nobody has written it yet. Merge the
        # documented defaults (never overwriting, never storing secrets)
        # and re-probe so first use just works.
        healed = heal_zcode_cli_config()
        if healed:
            log("  healed ~/.zcode/cli/config.json (added: "
                + ", ".join(healed) + "); retrying probe")
            z = _safe(call_zcode, "Reply with exactly the word OK and nothing else.",
                     cwd=probe_cwd, cfg=cfg, mode="plan")
    if z.ok and z.text.strip():
        sid = "present" if z.session_id else "MISSING"
        log(f"  headless prompt OK (response={z.text.strip()[:30]!r}, sessionId={sid})")
        if not z.session_id:
            failures.append("zcode sessionId")
        # Ground truth for model/effort: this probe's own rollout record
        desc = zcode_model_desc(z.session_id)
        if desc:
            report.agent_models["zcode"] = f"zcode {desc}"
            log(f"  model in use: {desc}")
    else:
        failures.append("zcode headless prompt")
        report.error = z.stderr[:600]
        log(f"  headless prompt FAILED: {z.stderr[:200]}")
    return failures


PREFLIGHT_MARKER = "preflight-ok.json"


def load_preflight_markers() -> dict:
    """{provider: {version, host, passed_at}}. The flat marker of earlier
    versions reads as Claude and Gemini having passed under Claude Code."""
    d = Path.home() / ".countersign"
    try:
        data = json.loads((d / PREFLIGHT_MARKER).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    if (d / "preflight-ok").exists():
        return {n: {"version": None, "host": "claude", "passed_at": None}
                for n in ("claude", "gemini")}
    return {}


def save_preflight_markers(cfg: Config, names: list) -> None:
    markers = load_preflight_markers()
    for name in names:
        markers[name] = {"version": backends(cfg).get(name).version(), "host": cfg.drafter,
                         "passed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path = Path.home() / ".countersign" / PREFLIGHT_MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(markers, indent=2) + "\n")


def preflight_needed(cfg: Config, names: list) -> list:
    """Which of these providers have not passed preflight from this host in
    the version installed now."""
    markers, out = load_preflight_markers(), []
    for name in names:
        m = markers.get(name)
        if not isinstance(m, dict) or m.get("host") != cfg.drafter:
            out.append(name)
        elif m.get("version") and backends(cfg).get(name).version() != m["version"]:
            out.append(name)
    return out


def host_sandbox_block() -> str:
    """What stops the engine itself from working inside a host's sandbox, or
    "". No network traffic: the same offline, behind a proxy and with stubs."""
    d = Path.home() / ".countersign"
    probe = d / f".write-probe-{os.getpid()}"
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe.write_text("probe", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM):
            return f"{d} is not writable ({e.strerror})"
        raise OrchestratorError(f"{d} is not usable: {e}")
    if providers.host_sandbox_env() == "CODEX_SANDBOX_NETWORK_DISABLED":
        return "the network is switched off (CODEX_SANDBOX_NETWORK_DISABLED is set)"
    return ""


def preflight(cfg: Config, report: RunReport, named: list, assigned: list) -> int:
    """Environment checks: which providers are hooked up (free), whether a
    host's sandbox blocks the engine (free), then a live probe of a few tiny
    calls per provider - the ones named with --providers, else the ones that
    flags or settings give a role. Never asks for a provider choice.

    With --dry-run nothing is spent: it only lists what is hooked up and, in
    `preflight_needed`, which providers have no current preflight."""
    log("preflight: which providers are hooked up")
    for name, status in cfg.hook_checks.run().items():
        log(f"  {name}: {'hooked up' if status.ok else 'NOT hooked up'} ({status.reason})")
    report.providers_checked = cfg.hook_checks.as_dict()
    report.preflight_needed = preflight_needed(
        cfg, named or [n for n, s in cfg.hook_checks.results.items() if s.ok])

    log("preflight: git (informational, checked against --repo)")
    branch = _git_branch(cfg.repo)
    guard_note = "  [implement pass would REFUSE on this branch]" if branch in ("main", "master") else ""
    log(f"  branch: {branch or 'not a git repo / git unavailable'}{guard_note}")

    blocked = host_sandbox_block()
    if blocked:
        report.outcome, report.preflight_failures = "host-sandbox-blocked", ["host sandbox"]
        report.error = f"{blocked}: {providers.HOST_SANDBOX_ADVICE}"
        log(f"preflight FAILED: {report.error}")
        return EXIT_ERROR
    if cfg.dry_run:
        log("DRY-RUN: would probe " + (", ".join(named or assigned) or "nothing"))
        report.outcome = "preflight-ok"
        return EXIT_CONSENSUS

    failures: list = []
    errors: list = []
    passed: list = []
    sandboxed = False
    # Agent probes run in an isolated temp dir, never in --repo: plan-mode CLIs can
    # read their working directory, and preflight must not touch the target repo's
    # files or context before the full stack is verified. No preflight check needs
    # repo context.
    for name in named or assigned:
        with tempfile.TemporaryDirectory(prefix="countersign-preflight-") as probe:
            report.error = None
            p = backends(cfg).get(name)
            try:
                p.resolve()
                found = p.probe(report, Path(probe))
            except OrchestratorError as e:
                found = [f"{name} setup"]
                report.error = str(e)
                log(f"  FAILED: {e}")
        if not found:
            passed.append(name)
            continue
        failures += found
        detail = report.error or ""
        if providers.HOST_SANDBOX_ADVICE in detail:
            sandboxed = True           # the adapter recognised it already
            report.error = f"{name}: {detail}"
        elif providers.looks_host_sandbox_blocked(detail) and (
                providers.host_sandbox_env() or cfg.hook_checks.ok(name)):
            sandboxed = True
            report.error = f"{name}: {providers.HOST_SANDBOX_ADVICE}. Its own error: {detail}"
            log(f"  {report.error}")
        errors.append(report.error or f"{name}: {', '.join(found)}")
    if passed:
        save_preflight_markers(cfg, passed)
        report.preflight_needed = [n for n in report.preflight_needed if n not in passed]
    if failures:
        log(f"preflight FAILED: {', '.join(failures)}")
        report.outcome = "host-sandbox-blocked" if sandboxed else "preflight-failed"
        report.preflight_failures = failures
        report.error = "\n".join(errors)
        return EXIT_ERROR
    log("preflight OK: " + (", ".join(passed) + " verified live" if passed else
                            "no provider has a role yet, nothing probed live "
                            "(--providers names some)"))
    report.outcome = "preflight-ok"
    return EXIT_CONSENSUS


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _signal_to_interrupt(signum, _frame):
    # SIGTERM/SIGHUP become KeyboardInterrupt so the run unwinds through the
    # normal exit paths: lock released, one JSON report line printed, state
    # persisted. The default disposition kills the process instantly and
    # strands the lock; SIGKILL still does (nothing can catch it), which is
    # what the dead-PID takeover in acquire_plan_lock is for.
    raise KeyboardInterrupt(f"signal {signum}")


def main(argv: Optional[list[str]] = None) -> int:
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _signal_to_interrupt)
    p = argparse.ArgumentParser(
        description="countersign consensus engine: one agent CLI reviews a plan another one "
                    "drafted, the drafter revises, until they agree; optionally one "
                    "implements it and a different one audits. Claude, Codex, Gemini and "
                    "GLM can each take any role. Driven by the countersign skill.")
    p.add_argument("plan_file", nargs="?", default=None,
                   help="path to the plan document to review (reviewed in place). Not needed "
                        "with --preflight or the --set-* flags")
    p.add_argument("--link-repo", metavar="DIR", action="append", default=[],
                   help="repository the agents may see; REPEAT per repo. A synthetic "
                        "workspace (~/.countersign/ws/<hash>) is built with junction/"
                        "symlink entries for exactly these repos. Mutually exclusive "
                        "with --repo.")
    p.add_argument("--repo", default=".",
                   help="workspace directory the agents run in (default: cwd). Use "
                        "--link-repo instead to grant exactly the listed repos.")
    p.add_argument("--history-dir", default=None,
                   help="dir for snapshots, reviews, run summary (default: "
                        "<plan dir>/.countersign/<plan name>-history)")
    p.add_argument("--context-brief", metavar="FILE",
                   help="context brief written by the interactive session (intent, "
                        "constraints, in-chat decisions); embedded in every review "
                        "and revise prompt")
    p.add_argument("--fork-session-id", metavar="SID",
                   help="fork this claude conversation for the revise calls (implies "
                        "drafter chaining). Defaults to auto-detecting the current "
                        "interactive session; --no-fork disables forking entirely")
    p.add_argument("--fork-current-session", action="store_true",
                   help="same as --fork-session-id but auto-detects the current "
                        "interactive session from ~/.claude/projects transcripts "
                        "(this is already the default; kept for compatibility)")
    p.add_argument("--fork-policy", choices=["auto", "fork", "fresh"], default="auto",
                   help="context policy for headless drafter/fixer calls (default "
                        "auto): the engine MEASURES the invoking transcript - its "
                        "token size, tool-output fraction, a cold first read, "
                        "rounds remaining - against the reconstruction it would "
                        "re-send in a fresh session, and forks only when the "
                        "estimated cost wins within a 1.5x indifference margin "
                        "(near-ties favor fork for context fidelity; a "
                        "tool-output-heavy transcript always goes fresh). "
                        "'fork'/'fresh' force the mode. --no-fork remains an "
                        "alias for --fork-policy fresh; an explicit "
                        "--fork-session-id always forks.")
    p.add_argument("--no-fork", action="store_true",
                   help="alias for --fork-policy fresh: run revise/fixer calls "
                        "as fresh sessions working from the reconstruction "
                        "(plan/intent + objections + brief) instead of a fork "
                        "of the invoking conversation")
    p.add_argument("--fork-invocation-nonce", metavar="NONCE",
                   help="unique string embedded in THIS engine command line by the "
                        "invoking session: the engine forks the session whose "
                        "transcript contains it - exact identification of the chat "
                        "that triggered the run, no newest-transcript guesswork. "
                        "Falls back to the newest transcript when the nonce "
                        "matches nothing")
    p.add_argument("--expect-sha256", metavar="HASH",
                   help="sha256 of the plan file as the invoking session read it. "
                        "The engine refuses to start if the file on disk hashes "
                        "differently - guards against reviewing a stale/wrong-branch "
                        "version (e.g. a worktree that branched from the wrong base)")
    p.add_argument("--max-iterations", type=int, default=None,
                   help="max review->revise cycles per invocation (default: "
                        f"{DEFAULT_MAX_ITERATIONS}, or {DEFAULT_VERIFY_ITERATIONS} "
                        "with --verify)")
    p.add_argument("--verify", action="store_true",
                   help="VERIFY stage: the positional file is the consensus INTENT "
                        "doc. Diff every linked repo (merge-base with the default "
                        "branch through the working tree), review the diff against "
                        "the intent, fix blocking objections headlessly between "
                        "rounds, and COMMIT each touched repo on a clean review. "
                        "Refuses main/master; git push is never automated.")
    p.add_argument("--strategy", choices=["fresh", "chained"], default="chained",
                   help="REVIEWER session policy: chained (default - the reviewer "
                        "resumes its own session each round, within a run and "
                        "across re-runs: cheaper on usage limits, and it can "
                        "verify its earlier objections were resolved; anchoring "
                        "on its own prior verdicts is the accepted trade) or "
                        "fresh (an independent review each round, re-deriving "
                        "all context every time). The drafter chains "
                        "automatically whenever a conversation is forked.")
    p.add_argument("--stage", choices=["review", "implement", "audit"], default=None,
                   help="explicit opt-in stage: review (plan review), implement "
                        "(code implementation only), or audit (deliberative 4-phase "
                        "audit: report -> deliberate -> auditor fixes -> implementer "
                        "checks & learns -> auto-commit)")
    p.add_argument("--step", action="store_true",
                   help="stepped mode: run ONE review round (or pause after audit "
                        "Phase A) and return EXIT_AWAITING_CONDUCTOR (7) with "
                        "conductor_brief so the invoking Conductor can evaluate "
                        "progress vs. nitpicking")
    p.add_argument("--auto-loop", action="store_true",
                   help="run multi-round review without per-round Conductor check-in")
    p.add_argument("--continue-review", action="store_true",
                   help="with --step: apply the pending review round's revision via "
                        "the drafter and immediately run the next review round")
    p.add_argument("--end-review", action="store_true",
                   help="Conductor ends review early (e.g. feedback digressed to nits): "
                        "records rationale & nit bullets, cleans up workspaces, exits 0")
    p.add_argument("--conductor-reason", default="",
                   help="with --end-review: brief rationale forwarded to the user")
    p.add_argument("--conductor-nit", action="append", default=[],
                   help="with --end-review: short nit category bullet (repeatable)")
    p.add_argument("--drafter", default=None,
                   help="host/plan author backend (default: claude; every host passes "
                        "its own name. Accepts model or company aliases like "
                        "codex/openai, gemini/google/antigravity, glm/z.ai). "
                        "Default also settable as countersign.drafter")
    p.add_argument("--implement", action="store_true",
                   help="after consensus, run the implement pass. Git push is never automated.")
    p.add_argument("--implement-repo", metavar="DIR", action="append",
                   help="repository the implement pass edits when the loop workspace "
                        "spans multiple repos; REPEAT the flag for tasks spanning "
                        "several repos - each gets its own branch-guarded pass "
                        "scoped to its part of the plan")
    p.add_argument("--implementer", default=None,
                   help="who implements: defaults to the drafter. Accepts "
                        f"models ({', '.join(REVIEWER_BACKENDS)}), companies/tools (anthropic, "
                        "openai, google, antigravity, agy, z.ai, zcode), or roles (drafter, "
                        "reviewer). Default also settable as countersign.implementer")
    p.add_argument("--record-implement", action="store_true",
                   help="zero-spend helper: record an interactive Conductor "
                        "implementation in impl-state.json so a later audit knows "
                        "who implemented")
    p.add_argument("--apply-impl", action="store_true",
                   help="apply an isolated-worktree implementation "
                        "uncommitted into the caller's checkout")
    p.add_argument("--force", action="store_true",
                   help="with --apply-impl: override uncommitted file overlap check")
    p.add_argument("--auditor", "--verify-reviewer", dest="verify_reviewer", default=None,
                   help="who audits the implementation: defaults to the drafter when "
                        "someone else implemented, else to the plan's reviewer, else to the "
                        "settings or the one other provider hooked up. Accepts model, company/tool, or role aliases. "
                        "Hard rule: implementer can NEVER also be the auditor")
    p.add_argument("--audit-phase", choices=["report", "deliberate", "apply-fix", "verify-fix"],
                   default=None,
                   help="with --stage audit: run or stop after a specific audit phase "
                        "(default: non-blocking progression A->B->C->D)")
    p.add_argument("--max-deliberation-rounds", type=int, default=DEFAULT_DELIBERATION_ROUNDS,
                   help=f"max auditor<->implementer deliberation rounds in audit Phase B "
                        f"(default {DEFAULT_DELIBERATION_ROUNDS})")
    p.add_argument("--no-commit", action="store_true",
                   help="with --stage audit: leave verified changes uncommitted instead "
                        "of auto-committing on the feature branch")
    p.add_argument("--reviewer", default=None,
                   help=f"who reviews the plan: {', '.join(REVIEWER_BACKENDS)}, or a company/tool "
                        "alias. Without it: the reviewer of the review in progress, else "
                        "countersign.reviewer, else countersign.reviewer_priority (both in "
                        "~/.countersign/config.json), else the one other provider that is "
                        "hooked up. With several, the run exits "
                        f"{EXIT_NEEDS_PROVIDER_CHOICE} so the host can ask the user")
    p.add_argument("--set-reviewer", metavar="NAME", default=None,
                   help="save NAME as the fixed reviewer (countersign.reviewer) and exit")
    p.add_argument("--set-reviewer-priority", metavar="A,B,C", default=None,
                   help="save the order reviewers are preferred in "
                        "(countersign.reviewer_priority) and exit. The next one takes over "
                        "only when the preferred one has reached its usage limit")
    p.add_argument("--agy-cli", help="explicit path to the Antigravity CLI (agy)")
    p.add_argument("--gemini-model", metavar="MODEL", default=None,
                   help="model the gemini reviewer runs, as agy names it: a base name "
                        "(gemini-4-hydrogen, gemini-4-neon) or a full slug with its "
                        "effort (gemini-4-neon-xhigh). Default 'auto': the strongest model "
                        "the signed-in account's catalog lists (Neon, then Carbon, then "
                        "Hydrogen - the only one on Free, AI Plus and trial accounts). "
                        "A model the account is not offered refuses the run. Default also "
                        "settable as countersign.gemini_model")
    p.add_argument("--gemini-effort", choices=list(agy_client.EFFORTS), default=None,
                   help=f"reasoning effort of the gemini reviewer (default "
                        f"{agy_client.DEFAULT_EFFORT}). Default also settable as "
                        "countersign.gemini_effort")
    p.add_argument("--codex-cli", help="explicit path to the Codex CLI (codex)")
    p.add_argument("--codex-model", metavar="MODEL", default=None,
                   help="model Codex runs in any role. Default: the Codex default (your own "
                        "~/.codex/config.toml is not read by countersign's calls). Also "
                        "settable as countersign.codex_model")
    p.add_argument("--codex-effort", metavar="EFFORT", default=None,
                   help="reasoning effort for Codex, passed on as it is. Also settable as "
                        "countersign.codex_effort")
    p.add_argument("--check", metavar='"<repo>:<cmd> | <cmd>"', action="append",
                   default=[],
                   help="with --implementer glm: a command run in the delegate "
                        "worktree(s) after GLM finishes (passed through to "
                        "delegate.py unchanged); prefix '<repo>:<cmd>' to scope "
                        "one repo. REPEAT per command. Without it delegate runs "
                        "no checks and the reviewer runs them")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECS,
                   help=f"per-call timeout in seconds (default {DEFAULT_TIMEOUT_SECS})")
    p.add_argument("--max-retries", type=int, default=2,
                   help="retries per agent call on rate/quota signals with exponential "
                        "backoff (default 2; 0 disables). Note a spent 5h/weekly plan "
                        "window will not clear within backoff - the run then exits "
                        "with outcome 'rate-limited'")
    p.add_argument("--retry-base-delay", type=int, default=30,
                   help="base backoff delay in seconds; doubles each retry (default 30)")
    p.add_argument("--review-parse-retries", type=int, default=1,
                   help="re-asks per iteration when the reviewer reply is not valid "
                        "JSON, instead of treating it as a blocking plan objection "
                        "(default 1; 0 restores the old behavior)")
    p.add_argument("--heartbeat", type=int, default=DEFAULT_HEARTBEAT_SECS,
                   help="seconds between in-flight progress lines during long agent "
                        f"calls (default {DEFAULT_HEARTBEAT_SECS}; 0 disables)")
    p.add_argument("--zcode-cli", help="explicit path to zcode.cjs")
    p.add_argument("--claude-cli", help="explicit path to the claude executable")
    p.add_argument("--review-rules", metavar="FILE",
                   help="file with review invariants (one bullet per line) that are "
                        "ALWAYS blocking when violated; defaults to built-in rules "
                        "(test coverage rationale, no direct production rollout, "
                        "no unverified repo assumptions). Put project rules in the "
                        "repo so they version with the code.")
    p.add_argument("--replace-default-rules", action="store_true",
                   help="use the --review-rules file INSTEAD of the built-in invariants "
                        "(default: file rules are appended to the built-ins)")
    p.add_argument("--decisions", metavar="FILE",
                   help="file of human answers to open questions: the open-questions.json "
                        "this script writes on exit 4 with 'answer' fields filled in, "
                        "or a plain {question: answer} JSON mapping. Answers are "
                        "cumulative across rounds - settled answers persist in the "
                        "history dir and merge with this file (same question in both: "
                        "the file wins)")
    p.add_argument("--preflight", action="store_true",
                   help="list which providers are hooked up, check that no host sandbox "
                        "blocks the engine, and probe live (a few tiny calls each) the "
                        "providers that flags or settings give a role. With --dry-run "
                        "nothing is spent: preflight_needed in the report names the "
                        "providers without a current preflight. Agent probes run in an "
                        "isolated temp directory")
    p.add_argument("--providers", metavar="A,B", default=None,
                   help="with --preflight: the providers to probe live")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be called without invoking any agent")
    args = p.parse_args(argv)

    if args.providers is not None and not args.preflight:
        p.error("--providers is only valid with --preflight")
    if args.set_reviewer is not None and args.set_reviewer_priority is not None:
        p.error("--set-reviewer and --set-reviewer-priority are two ways to choose: "
                "give one of them")
    if args.set_reviewer is not None or args.set_reviewer_priority is not None:
        try:
            if args.set_reviewer_priority is not None:
                rc = save_reviewer_setting(
                    "reviewer_priority", selection.parse_priority(args.set_reviewer_priority))
            if args.set_reviewer is not None:
                rc = save_reviewer_setting("reviewer",
                                           selection.backend_setting(args.set_reviewer))
            return rc
        except OrchestratorError as e:
            log(f"ERROR {e}")
            print(json.dumps({"outcome": "error", "error": str(e)}, separators=(",", ":")),
                  flush=True)
            return EXIT_ERROR
    if args.plan_file is None and not args.preflight:
        p.error("the following arguments are required: plan_file")

    plan_path = Path(args.plan_file or "preflight").resolve()
    max_iterations = max(1, args.max_iterations if args.max_iterations is not None
                         else (DEFAULT_VERIFY_ITERATIONS if args.verify
                               else DEFAULT_MAX_ITERATIONS))
    if args.preflight:
        pass                       # plan not required for preflight
    elif not plan_path.is_file():
        print(f"error: plan file {plan_path} not found", file=sys.stderr)
        return EXIT_ERROR
    for r in args.implement_repo or []:
        if not Path(r).resolve().is_dir():
            print(f"error: --implement-repo {r} is not a directory", file=sys.stderr)
            return EXIT_ERROR

    if args.no_fork and (args.fork_session_id or args.fork_current_session
                         or args.fork_invocation_nonce):
        print("error: --no-fork cannot be combined with --fork-session-id, "
              "--fork-current-session or --fork-invocation-nonce", file=sys.stderr)
        return EXIT_ERROR
    if args.fork_session_id and args.fork_current_session:
        print("error: --fork-session-id and --fork-current-session are mutually exclusive",
              file=sys.stderr)
        return EXIT_ERROR
    if args.fork_session_id and args.fork_invocation_nonce:
        print("error: --fork-session-id and --fork-invocation-nonce are mutually "
              "exclusive (both name the fork target)", file=sys.stderr)
        return EXIT_ERROR
    try:
        if args.link_repo and args.repo != ".":
            raise OrchestratorError("--link-repo and --repo are mutually exclusive")
        # Glue absorbed from the plugin command (0.8.0): with no explicit
        # repo flags, the engine resolves the repo set itself - a saved
        # project set on membership, else the plan's own repository.
        if args.link_repo:
            remember_project_set([Path(r) for r in args.link_repo], plan_path)
            repos_resolved: Optional[list[Path]] = [Path(r).resolve()
                                                    for r in args.link_repo]
        elif "--repo" in sys.argv:
            repos_resolved = None          # explicit workspace override, as given
        else:
            repos_resolved = resolve_repo_set(plan_path)
        if repos_resolved is not None:
            repo = build_workspace(repos_resolved)
            links = (', '.join(p.name for p in repos_resolved)
                     or "(nothing - plan is outside any git repository)")
            log(f"synthetic workspace (links to: {links}): {repo}")
        else:
            repo = Path(args.repo).resolve()
            if not repo.is_dir():
                raise OrchestratorError(f"--repo {repo} is not a directory")

        history_dir = (Path(args.history_dir).resolve() if args.history_dir else
                       plan_path.parent / ".countersign" / f"{plan_path.stem}-history")

        brief_text = ""
        if args.context_brief:
            brief_path = Path(args.context_brief).resolve()
            if not brief_path.is_file():
                raise OrchestratorError(f"--context-brief {brief_path} not found")
            brief_text = brief_path.read_text(encoding="utf-8").strip()
            if not brief_text:
                raise OrchestratorError(f"--context-brief {brief_path} is empty")

        rules_file = args.review_rules
        if not rules_file and not args.preflight and plan_path.is_file():
            rules_root = _git_repo_root(plan_path.parent)
            if rules_root:
                candidate = rules_root / "agent-review-rules.md"
                if candidate.is_file():
                    rules_file = str(candidate)
                    log(f"review rules auto-detected: {candidate}")
        # Who does what. Accepts model names, company/tool names, or role names
        # ('drafter', 'reviewer'); the rules are in selection.py.
        section = load_countersign_config().get("countersign") or {}
        rev_state = pipeline_roles.load_review_state(history_dir) or {}
        impl_state = pipeline_roles.load_impl_state(history_dir) or {}
        drafter_backend = pipeline_roles.resolve_backend_target(
            args.drafter or section.get("drafter") or "claude", drafter="claude",
            allow_roles=False)

        # Forking the interactive conversation is a candidate by default
        # (0.5.0); since 0.9.0 whether it actually happens is decided per run
        # by the measured fork policy, not assumed. The transcripts are Claude
        # Code's: with any other host there is no session of ours to fork, and
        # the newest one lying around belongs to somebody else's conversation.
        fork_session_id = args.fork_session_id
        fork_transcript: Optional[Path] = None
        if not providers.adapter(drafter_backend).forks:
            if fork_session_id:
                log(f"note: --fork-session-id is ignored, {drafter_backend} sessions cannot "
                    "be forked")
            fork_session_id = None
        elif not fork_session_id and not args.no_fork:
            # With a nonce the invoking chat is identified exactly; the mtime
            # fallback is only for nonce-less invocations.
            fork_session_id, fork_transcript = locate_invocation_transcript(
                Path.cwd(), args.fork_invocation_nonce)
            if not fork_session_id and args.fork_invocation_nonce:
                log("note: invocation nonce matched no session transcript - using "
                    "the newest transcript in this project directory instead")
                fork_session_id = discover_current_claude_session(Path.cwd())
            if fork_session_id and args.fork_invocation_nonce:
                log(f"fork target = invoking session (nonce match): "
                    f"{fork_session_id[:8]}...")
            if not fork_session_id and not args.dry_run:
                log("note: no session transcript found to fork - revise "
                    "calls will run as fresh sessions with the context brief "
                    "(pass --fork-session-id <sid> to fork a specific conversation)")

        # Effective stage: explicit --stage wins; else --record-implement/--apply-impl
        # imply implement; legacy --verify runs legacy run_verify; default is review.
        if args.stage:
            stage = args.stage
        elif args.record_implement or args.apply_impl:
            stage = "implement"
        elif args.verify:
            stage = "verify"
        else:
            stage = "review"
        no_agent_op = bool(args.end_review or args.record_implement or args.apply_impl)
        cli_paths = {"claude": args.claude_cli, "gemini": args.agy_cli, "glm": args.zcode_cli,
                     "codex": args.codex_cli}
        checks = providers.HookChecks(sys.modules[__name__], cli_paths)
        priority = selection.configured_priority(section)

        # The sign-in checks behind a choice are free, but they run only when
        # this stage needs the role and nothing names who takes it. When the
        # user has to be asked, the run stops below, before anything is spent.
        no_choice: Optional[selection.NoChoice] = None
        reviewer_choice: Optional[selection.Choice] = None
        if stage == "review" and not no_agent_op and not args.preflight:
            try:
                reviewer_choice = selection.select_reviewer(
                    flag=args.reviewer, state=rev_state, section=section,
                    drafter=drafter_backend, checks=checks)
            except selection.NoChoice as e:
                no_choice = e
            reviewer = reviewer_choice.name if reviewer_choice else ""
        else:
            reviewer = selection.known_reviewer(args.reviewer, rev_state, section) or ""

        # Implementer: in audit/verify without --implementer the recorded one,
        # else flag -> config -> drafter.
        if stage in ("audit", "verify") and not args.implementer and impl_state.get("implementer"):
            impl_setting = impl_state["implementer"]
        else:
            impl_setting = args.implementer or section.get("implementer")
        implementer = drafter_backend if no_choice else pipeline_roles.resolve_backend_target(
            impl_setting, drafter=drafter_backend, reviewer=reviewer,
            default_role="drafter", allow_roles=True)

        gemini_model = (args.gemini_model if args.gemini_model is not None
                        else section.get("gemini_model"))
        gemini_model = str(gemini_model).strip() if gemini_model else agy_client.AUTO_MODEL
        gemini_effort = str(args.gemini_effort or section.get("gemini_effort")
                            or agy_client.DEFAULT_EFFORT).lower()
        if gemini_effort not in agy_client.EFFORTS:
            raise OrchestratorError(
                f"countersign.gemini_effort must be one of "
                f"{', '.join(agy_client.EFFORTS)}, not {gemini_effort!r}")

        # Auditor. The no-self-audit rule is reported from inside the report
        # block below, so an invalid pairing still emits its JSON line.
        auditor_pairing_error: Optional[str] = None
        auditor_choice: Optional[selection.Choice] = None
        audit_or_verify = stage in ("audit", "verify") and not args.preflight
        if audit_or_verify:
            try:
                auditor_choice = selection.select_auditor(
                    flag=args.verify_reviewer,
                    state=pipeline_roles.load_audit_state(history_dir) or {},
                    implementer=implementer, drafter=drafter_backend,
                    reviewer_flag=args.reviewer, review_state=rev_state, section=section,
                    checks=checks)
                auditor = auditor_choice.name
            except selection.NoChoice as e:
                no_choice, auditor = e, ""
            except OrchestratorError as e:
                if not args.verify_reviewer:
                    raise
                auditor = pipeline_roles.resolve_backend_target(
                    args.verify_reviewer, drafter=drafter_backend, reviewer=reviewer)
                auditor_pairing_error = str(e)
        elif args.verify_reviewer:
            auditor = pipeline_roles.resolve_backend_target(
                args.verify_reviewer, drafter=drafter_backend, reviewer=reviewer)
        else:
            # not needed yet: only what is already certain
            auditor = next((n for n in (drafter_backend, reviewer)
                            if n and not same_model_family(n, implementer)), "")

        if stage == "review" and not (args.implement or args.preflight) and (
                args.implementer or args.verify_reviewer or args.check):
            log("note: --implementer/--auditor/--check only take "
                "effect with --stage implement|audit, --implement or --verify - ignoring them")

        # `gated` run their zero-cost gates before anything is spent or locked;
        # `used` also covers the ones a later step calls.
        gated: list = []
        if not (no_agent_op or no_choice or args.preflight):
            if stage == "review":
                gated = [drafter_backend, reviewer]
            elif audit_or_verify and not auditor_pairing_error:
                gated = [auditor]
        used = list(gated)
        if not (no_agent_op or no_choice or args.preflight or auditor_pairing_error):
            if args.implement or stage in ("implement", "audit"):
                used.append(implementer)
            elif stage == "verify":
                used.append(implementer if providers.adapter(implementer).delegated
                            else drafter_backend)
        used, gated = list(dict.fromkeys(used)), list(dict.fromkeys(gated))
        cfg = Config(
            api_key=zcode_api_key(),
            repo=repo,
            plan_path=plan_path,
            history_dir=history_dir,
            max_iterations=max_iterations,
            timeout=args.timeout,
            strategy=args.strategy,
            dry_run=args.dry_run,
            review_rules=load_review_rules(rules_file, args.replace_default_rules),
            brief_text=brief_text,
            decisions_file=args.decisions,
            fork_session_id=fork_session_id,
            max_retries=max(0, args.max_retries),
            retry_base_delay=max(1, args.retry_base_delay),
            review_parse_retries=max(0, args.review_parse_retries),
            implement_repos=([Path(r).resolve() for r in args.implement_repo]
                             if args.implement_repo else []),
            link_repos=repos_resolved or [],
            fork_policy=("fresh" if args.no_fork else args.fork_policy),
            fork_transcript=fork_transcript,
            fork_explicit=bool(args.fork_session_id),
            heartbeat_secs=max(0, args.heartbeat),
            implementer=implementer,
            verify_reviewer=auditor,
            reviewer_choice=reviewer_choice,
            auditor_choice=auditor_choice,
            reviewer_priority=priority,
            hook_checks=checks,
            cli_paths=cli_paths,
            checks=list(args.check or []),
            reviewer=reviewer,
            drafter=drafter_backend,
            gemini_model=(None if gemini_model == agy_client.AUTO_MODEL else gemini_model),
            gemini_effort=gemini_effort,
            codex_model=str(args.codex_model or section.get("codex_model") or "").strip() or None,
            codex_effort=str(args.codex_effort or section.get("codex_effort") or "").strip() or None,
            stage=stage,
            step=bool(args.step and not args.auto_loop),
            continue_review=bool(args.continue_review),
            end_review=bool(args.end_review),
            conductor_reason=args.conductor_reason or "",
            conductor_nits=list(args.conductor_nit or []),
            audit_phase=args.audit_phase,
            max_deliberation_rounds=max(1, args.max_deliberation_rounds),
            no_commit=bool(args.no_commit),
            record_implement=bool(args.record_implement),
            apply_impl=bool(args.apply_impl),
            force_apply=bool(args.force),
        )
        log(f"strategy={cfg.strategy} max-iterations={cfg.max_iterations} repo={cfg.repo}")
        global HEARTBEAT_SECS
        HEARTBEAT_SECS = cfg.heartbeat_secs
        # _run() lives in zcode_common now; its heartbeat reads that module's
        # global, so mirror the per-run value there (kept name above for compat).
        set_heartbeat_secs(cfg.heartbeat_secs)
        report = RunReport(
            plan=str(cfg.plan_path), history_dir=str(cfg.history_dir),
            strategy=cfg.strategy, stage=stage, drafter=cfg.drafter,
            reviewer=cfg.reviewer, implementer=cfg.implementer,
            auditor=cfg.verify_reviewer)
        cfg.report = report
        for choice in (reviewer_choice, auditor_choice):
            for w in choice.warnings if choice else []:
                report.warnings.append(w)
                log(f"WARNING: {w}")
        try:
            # Enforce hard no-self-audit BEFORE creating workspaces or spending quota.
            if audit_or_verify and auditor_pairing_error:
                report.outcome = "invalid-role-pairing"
                report.error = auditor_pairing_error
                log(f"ERROR {auditor_pairing_error}")
                return EXIT_ERROR
            # Content fingerprint + git context: prove the engine is reviewing
            # the exact document the invoking session read. (Inside the try so
            # the exit-time report line still prints on a mismatch refusal.)
            if plan_path.is_file():
                report.plan_sha256 = hashlib.sha256(plan_path.read_bytes()).hexdigest()
                report.plan_branch, report.plan_commit = _git_context(plan_path.parent)
            if not args.preflight:
                if args.expect_sha256 and args.expect_sha256.lower() != report.plan_sha256:
                    report.outcome = "plan-mismatch"
                    report.error = (
                        "the plan on disk does not match the version the session read "
                        f"(expected sha256 {args.expect_sha256[:12]}..., found "
                        f"{report.plan_sha256[:12]}...). You are probably on a different "
                        "branch/worktree than intended (e.g. a worktree branched from the "
                        "wrong base). Re-read the correct plan, re-hash it, and re-invoke.")
                    log(f"ERROR {report.error}")
                    log(f"plan repo context: branch={report.plan_branch} "
                        f"commit={report.plan_commit}")
                    return EXIT_ERROR
                log(f"plan sha256={report.plan_sha256[:12]}... "
                    "(verified against --expect-sha256)" if args.expect_sha256 else
                    f"plan sha256={report.plan_sha256[:12]}... (no --expect-sha256 given - "
                    "pass it to guard against stale/wrong-branch reviews)")
                log(f"plan repo: branch={report.plan_branch} commit={report.plan_commit}")
                for w in check_plan_repo_consistency(
                    plan_path, repos_resolved or []):
                    report.warnings.append(w)
                    log(f"WARNING: {w}")
            if args.preflight:
                named = [selection.backend_setting(n)
                         for n in (args.providers or "").split(",") if n.strip()]
                assigned = [n for n in (
                    # the default drafter counts only where its CLI exists: another
                    # host that forgot --drafter must not need Claude Code
                    (cfg.drafter if args.drafter or section.get("drafter")
                     or checks.run(["claude"])["claude"].installed else ""),
                    reviewer, implementer if args.implementer or section.get("implementer")
                    else "", auditor if args.verify_reviewer else "", *priority) if n]
                return preflight(cfg, report, list(dict.fromkeys(named)),
                                 list(dict.fromkeys(assigned)))
            if no_choice is not None:
                report.outcome = no_choice.outcome
                report.error = str(no_choice)
                report.provider_choice_role = no_choice.role
                report.provider_candidates = no_choice.candidates
                report.providers_checked = checks.as_dict()
                log(f"{no_choice.outcome.upper()}: {report.error}")
                return (EXIT_NEEDS_PROVIDER_CHOICE
                        if no_choice.outcome == "needs-provider-choice" else EXIT_ERROR)
            try:
                for name in used:
                    backends(cfg).get(name).resolve()
                def who(name: str) -> str:
                    return backends(cfg).get(name).describe() if name in used else (name or "-")
                log(f"drafter : {who(cfg.drafter)}")
                log(f"reviewer: {who(cfg.reviewer)}")
                log(f"stage={stage} implementer={cfg.implementer} "
                    f"auditor={cfg.verify_reviewer or '-'}")
                if reviewer_choice and reviewer_choice.source == "implied":
                    log(f"{cfg.reviewer} is the only other provider hooked up: it reviews")
                if reviewer_choice and same_model_family(cfg.drafter, cfg.reviewer):
                    log(f"WARNING: the drafter and the plan reviewer are both {cfg.drafter} - "
                        "the point of the loop is a second opinion")
                if not cfg.dry_run:
                    for name in gated:
                        backends(cfg).get(name).ready(report)
            except OrchestratorError as e:
                report.error = str(e)
                raise
            plan_lock = acquire_plan_lock(cfg.history_dir) if not cfg.dry_run else "dry-run"
            if plan_lock is None:
                report.outcome = "locked"
                report.error = (
                    f"another countersign run holds the lock on {cfg.plan_path} "
                    "and its process is alive (locks left behind by dead runs "
                    "are taken over automatically, so reaching this means a run "
                    "is genuinely active). Concurrent loops on the same plan "
                    "would corrupt each other's revisions - wait for it to "
                    "finish, or delete the lock if the user confirms that run "
                    "is dead.")
                log(f"ERROR {report.error}")
                return EXIT_ERROR
            try:
                if stage == "audit":
                    return pipeline_stages.run_audit_stage(sys.modules[__name__], cfg, report)
                if stage == "implement":
                    return pipeline_stages.run_implement_stage(sys.modules[__name__], cfg, report)
                if stage == "verify":
                    return run_verify(cfg, report)
                if cfg.step or cfg.continue_review or cfg.end_review:
                    return pipeline_stages.run_review_step(sys.modules[__name__], cfg, report)
                return run_loop(cfg, args.implement, report)
            finally:
                if plan_lock != "dry-run":
                    Path(plan_lock).unlink(missing_ok=True)
        except OrchestratorError as e:
            report.error = report.error or str(e)     # the host reads only the report
            raise
        except KeyboardInterrupt:
            report.outcome = "interrupted"
            report.error = ("run was interrupted (signal/kill) before finishing; "
                            "the plan file holds its last fully-written version "
                            "and the lock was released - re-run the same command "
                            "to continue from persisted state")
            raise
        finally:
            # Every provider the run used leaves its tally in the report and
            # drops its checkout when nothing resumes from it.
            backends(cfg).finish(report, report.outcome)
            # stdout carries exactly one machine-readable line on every exit path.
            print(json.dumps(asdict(report), separators=(",", ":")), flush=True)
    except OrchestratorError as e:
        log(f"ERROR {e}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        log("interrupted")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
