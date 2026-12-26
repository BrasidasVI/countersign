#!/usr/bin/env python3
"""selection - which provider reviews and which one audits.

There is no built-in favourite. A name the user gave wins; a review in
progress keeps its reviewer; then the saved settings; then what is actually
hooked up: one other provider means the roles are implied, several mean the
user is asked (the engine stops with exit 9 before any model call), none
means there is nobody to ask for a second opinion.

A saved priority order also allows ONE reason to change provider mid-review:
its usage limit. Nothing else moves to the next entry.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_roles  # noqa: E402
from pipeline_roles import same_model_family  # noqa: E402
from providers import ADAPTERS, HookChecks  # noqa: E402
from zcode_common import OrchestratorError, log  # noqa: E402

# review-state.json: nothing resumes from these, so a new run on the same plan
# is a new review and starts from the settings again.
REVIEW_DONE = ("consensus", "conductor-ended")
AUDIT_DONE = ("verified", "clean")


@dataclass
class Choice:
    """Who takes a role, and what allows it to change."""
    name: str
    source: str                       # explicit | config | priority | implied | inherited | host
    pinned: bool = True               # an auditor that may not be replaced
    exhausted: list = field(default_factory=list)    # [{name, at, reset_at}]
    history: list = field(default_factory=list)      # [{from, to, reason, at}]
    switched: bool = False            # differs from the recorded one: fresh session
    warnings: list = field(default_factory=list)


class NoChoice(Exception):
    """The run cannot start: ask the user, or nobody can take the role."""

    def __init__(self, outcome: str, role: str, message: str, candidates: list = ()):
        super().__init__(message)
        self.outcome, self.role = outcome, role
        self.candidates = list(candidates)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_time(text) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def parse_priority(value) -> list:
    """The order as backend names. Unknown names and duplicates are refused:
    a typo must not silently shorten the list."""
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise OrchestratorError("countersign.reviewer_priority must be a list of providers, "
                                f"not {value!r}")
    names: list = []
    for item in items:
        if not str(item).strip():
            continue
        name = pipeline_roles.resolve_backend_target(str(item), drafter="", allow_roles=False)
        if name in names:
            raise OrchestratorError(f"countersign.reviewer_priority names {name} twice")
        names.append(name)
    if not names:
        raise OrchestratorError("countersign.reviewer_priority is empty")
    return names


def configured_priority(section: dict) -> list:
    value = section.get("reviewer_priority")
    return parse_priority(value) if value else []


def configured_reviewer(section: dict) -> Optional[str]:
    value = section.get("reviewer")
    return backend_setting(value) if value else None


def backend_setting(value: str) -> str:
    try:
        return pipeline_roles.resolve_backend_target(str(value), drafter="", allow_roles=False)
    except OrchestratorError:
        raise OrchestratorError(
            f"countersign.reviewer must be one of {', '.join(reviewer_backends())} "
            f"(or a company alias like google/antigravity/anthropic/openai/z.ai), "
            f"not {value!r}")


def reviewer_backends() -> tuple:
    return tuple(ADAPTERS)


# --------------------------------------------------------------------------
# The two ways to pick from what is hooked up
# --------------------------------------------------------------------------

def next_by_priority(order: list, excluded: str, checks: HookChecks,
                     exhausted: list = ()) -> tuple:
    """(first usable entry or None, warnings). `excluded` is the provider
    whose family may not take the role."""
    warnings, spent = [], {e.get("name") for e in exhausted}
    usable = [n for n in order if not same_model_family(n, excluded)]
    status = checks.run(usable)
    for name in usable:
        if name in spent:
            continue
        if status[name].ok:
            return name, warnings
        warnings.append(f"reviewer priority: {name} is skipped, it is not hooked up "
                        f"({status[name].reason})")
    return None, warnings


def by_count(role: str, excluded: str, checks: HookChecks) -> str:
    """One other provider: implied. Several: ask. None: nobody to take it."""
    status = checks.run()
    found = [n for n, s in status.items() if s.ok and not same_model_family(n, excluded)]
    if len(found) == 1:
        return found[0]
    if found:
        raise NoChoice(
            "needs-provider-choice", role,
            f"several providers could be the {role}: {', '.join(found)}. Ask the user which "
            f"one, then re-run with --{role} <choice>. Nothing has been spent.", found)
    lines = "; ".join(f"{n}: {s.reason}" for n, s in status.items()
                      if not same_model_family(n, excluded))
    raise NoChoice(
        "no-provider", role,
        f"no provider is hooked up that could be the {role} (it must differ from "
        f"{excluded}): {lines}. Install one of them and sign in, or name one with --{role}.")


# --------------------------------------------------------------------------
# Usage limits
# --------------------------------------------------------------------------

def mark_exhausted(entries: list, name: str, reset_at: Optional[str]) -> list:
    return [e for e in entries if e.get("name") != name] + [
        {"name": name, "at": now(), "reset_at": reset_at}]


def still_exhausted(entries: list) -> list:
    """Without the entries whose known reset time has passed."""
    out = []
    for e in entries or []:
        t = parse_time(e.get("reset_at")) if e.get("reset_at") else None
        if t is None or t > datetime.now(timezone.utc):
            out.append(e)
    return out


def limits_text(entries: list) -> str:
    return ", ".join(f"{e['name']} (" + (f"resets {e['reset_at']}" if e.get("reset_at")
                                         else "reset time unknown") + ")" for e in entries)


def resume_from_limits(role: str, current: str, entries: list, order: list, excluded: str,
                       checks: HookChecks) -> tuple:
    """(provider, exhausted, warnings) for a re-run of a review or audit that
    stopped on usage limits. The recorded provider keeps the role unless it
    is still at its limit; when every entry is, one with no known reset time
    is worth trying again, and otherwise the run stops with the times."""
    entries = still_exhausted(entries)
    if current not in {e["name"] for e in entries}:
        return current, entries, []
    name, warnings = next_by_priority(order, excluded, checks, entries)
    if name:
        return name, entries, warnings
    unknown = [e["name"] for e in entries if not e.get("reset_at")]
    if unknown:
        retry = current if current in unknown else unknown[0]
        return retry, [e for e in entries if e["name"] != retry], warnings
    raise NoChoice("rate-limited", role,
                   f"every {role} in the priority order is at its usage limit: "
                   f"{limits_text(entries)}. State is saved; re-run after a reset.")


# --------------------------------------------------------------------------
# The roles
# --------------------------------------------------------------------------

def review_in_progress(state: dict) -> bool:
    return bool(state.get("reviewer")) and state.get("status") not in REVIEW_DONE


def known_reviewer(flag: Optional[str], state: dict, section: dict) -> Optional[str]:
    """The reviewer when nothing has to be checked to know it (for stages
    that only mention it)."""
    if flag:
        return backend_setting(flag)
    if state.get("reviewer") in ADAPTERS:
        return state["reviewer"]
    return configured_reviewer(section)


def select_reviewer(*, flag: Optional[str], state: dict, section: dict, drafter: str,
                    checks: HookChecks) -> Choice:
    recorded = state.get("reviewer") if review_in_progress(state) else None
    if recorded and recorded not in ADAPTERS:
        recorded = None
    history = list(state.get("reviewer_history") or []) if recorded else []
    fixed, order = configured_reviewer(section), configured_priority(section)

    if flag:
        name = backend_setting(flag)
        choice = Choice(name, "explicit", history=history)
        if recorded and recorded != name:
            choice.switched = True
            choice.history.append({"from": recorded, "to": name, "at": now(),
                                   "reason": "named with --reviewer"})
            log(f"reviewer changes from {recorded} to {name} (--reviewer): "
                "this round starts a fresh session")
        return choice
    if recorded:
        # Records from before the source was kept cannot tell whether the user
        # named the reviewer: treat it as named, which never replaces it.
        source = state.get("reviewer_source") or "explicit"
        choice = Choice(recorded, source, history=history)
        entries = state.get("exhausted_reviewers") or []
        if source == "priority" and entries:
            name, choice.exhausted, choice.warnings = resume_from_limits(
                "reviewer", recorded, entries, order or [recorded], drafter, checks)
            if name != recorded:
                choice.name, choice.switched = name, True
                choice.history.append({"from": recorded, "to": name, "at": now(),
                                       "reason": "usage limit"})
        return choice
    if fixed:
        choice = Choice(fixed, "config")
        if order:
            choice.warnings.append(
                f"both countersign.reviewer ({fixed}) and countersign.reviewer_priority "
                f"({', '.join(order)}) are set: the fixed reviewer takes precedence and the "
                "priority order is not used for reviews")
        return choice
    if order:
        name, warnings = next_by_priority(order, drafter, checks)
        if name:
            return Choice(name, "priority", warnings=warnings)
        choice = Choice(by_count("reviewer", drafter, checks), "implied", warnings=warnings)
        return choice
    return Choice(by_count("reviewer", drafter, checks), "implied")


def select_auditor(*, flag: Optional[str], state: dict, implementer: str, drafter: str,
                   reviewer_flag: Optional[str], review_state: dict, section: dict,
                   checks: HookChecks) -> Choice:
    """Never the implementer's family. An explicit violation raises; any
    other candidate of that family is passed over."""
    order = configured_priority(section)
    plan_reviewer = known_reviewer(reviewer_flag, review_state, {})
    if flag:
        name = pipeline_roles.resolve_backend_target(
            flag, drafter=drafter, reviewer=plan_reviewer or configured_reviewer(section))
        pipeline_roles.enforce_no_self_audit(implementer, name)
        return Choice(name, "explicit",
                      switched=bool(state.get("auditor")) and state["auditor"] != name)

    def allowed(name: Optional[str]) -> bool:
        return name in ADAPTERS and not same_model_family(name, implementer)

    recorded = state.get("auditor") if state.get("phase") not in (None, "", *AUDIT_DONE) else None
    if allowed(recorded):
        choice = Choice(recorded, state.get("auditor_source") or "explicit",
                        pinned=bool(state.get("auditor_pinned", True)),
                        history=list(state.get("auditor_history") or []))
        entries = state.get("exhausted_auditors") or []
        if entries and order and not choice.pinned and not state.get("findings"):
            name, choice.exhausted, choice.warnings = resume_from_limits(
                "auditor", recorded, entries, order, implementer, checks)
            if name != recorded:
                choice.name, choice.switched = name, True
                choice.history.append({"from": recorded, "to": name, "at": now(),
                                       "reason": "usage limit"})
        return choice
    if allowed(drafter):
        return Choice(drafter, "host")
    if allowed(plan_reviewer):
        source = ("explicit" if reviewer_flag
                  else review_state.get("reviewer_source") or "explicit")
        return Choice(plan_reviewer, "inherited", pinned=source in ("explicit", "config"))
    fixed = configured_reviewer(section)
    if allowed(fixed):
        return Choice(fixed, "config")
    warnings: list = []
    if order:
        name, warnings = next_by_priority(order, implementer, checks)
        if name:
            return Choice(name, "priority", pinned=False, warnings=warnings)
    return Choice(by_count("auditor", implementer, checks), "implied", pinned=False,
                  warnings=warnings)


def fail_over(role: str, choice: Choice, *, order: list, excluded: str, checks: HookChecks,
              reset_at: Optional[str]) -> bool:
    """`choice.name` hit its usage limit: move to the next entry. False when
    there is none (choice.exhausted then lists every limit)."""
    choice.exhausted = mark_exhausted(choice.exhausted, choice.name, reset_at)
    name, warnings = next_by_priority(order, excluded, checks, choice.exhausted)
    choice.warnings += [w for w in warnings if w not in choice.warnings]
    if not name:
        return False
    old, choice.name = choice.name, name
    choice.history.append({"from": old, "to": name, "at": now(), "reason": "usage limit"})
    choice.warnings.append(
        f"{role}: {old} reached its usage limit"
        + (f" (resets {reset_at})" if reset_at else " (reset time unknown)")
        + f" - {name} took over in a fresh session (countersign.reviewer_priority)")
    log(f"WARNING: {choice.warnings[-1]}")
    return True
