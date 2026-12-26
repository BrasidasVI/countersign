#!/usr/bin/env python3
"""Unit tests for scripts/pipeline_roles.py (zero model spend).

Covers:
  - Model, company/tool, and role alias resolution (defaulting implementer to drafter)
  - Reviewer role resolution from recorded plan reviewer vs. config default
  - Hard no-self-audit enforcement (all 3 same-family pairings refused)
  - Auditor choice under every host (selection.py, with stubbed sign-in checks)
  - Conductor check-in brief & delta_vs_prior computation
  - Deliberation & implementer fix-check structured JSON parsers
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pipeline_roles as pr  # noqa: E402
import providers  # noqa: E402
import selection  # noqa: E402
from zcode_common import OrchestratorError  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))
        failures.append(name)


def must_fail(name: str, fn, needle: str = "") -> None:
    try:
        fn()
    except OrchestratorError as e:
        ok = (needle.lower() in str(e).lower()) if needle else True
        check(name, ok, str(e))
        return
    check(name, False, "did not raise OrchestratorError")


class Checks(providers.HookChecks):
    """Hooked-up checks with a fixed answer."""

    def __init__(self, *hooked_up):
        super().__init__(None)
        self.up = hooked_up

    def _one(self, name):
        return providers.HookStatus(name in self.up, name in self.up, "stubbed")


def auditor(flag, *, implementer, drafter, plan_reviewer, up=("claude", "gemini")):
    return selection.select_auditor(
        flag=flag, state={}, implementer=implementer, drafter=drafter, reviewer_flag=None,
        review_state={"reviewer": plan_reviewer, "reviewer_source": "explicit"}, section={},
        checks=Checks(*up)).name


def main() -> None:
    print("scenario 1: target alias resolution (models, companies, roles)")
    check("omitted implementer defaults to drafter (claude)",
          pr.resolve_backend_target(None, drafter="claude", reviewer="gemini") == "claude")
    check("omitted implementer defaults to drafter (gemini host)",
          pr.resolve_backend_target("", drafter="gemini", reviewer="claude") == "gemini")
    for alias, expected in (
        ("claude", "claude"), ("Claude-Code", "claude"), ("anthropic", "claude"),
        ("gemini", "gemini"), ("Google", "gemini"), ("antigravity", "gemini"), ("agy", "gemini"),
        ("glm", "glm"), ("zcode", "glm"), ("z.ai", "glm"), ("zai", "glm"),
        ("drafter", "claude"), ("author", "claude"), ("planner", "claude"),
        ("reviewer", "gemini"),
    ):
        got = pr.resolve_backend_target(alias, drafter="claude", reviewer="gemini")
        check(f"alias {alias!r} -> {expected}", got == expected, str(got))
    check("role 'reviewer' resolves to recorded GLM reviewer when GLM reviewed",
          pr.resolve_backend_target("reviewer", drafter="claude", reviewer="glm") == "glm")
    must_fail("role 'reviewer' without a recorded or configured reviewer is refused, not guessed",
              lambda: pr.resolve_backend_target("reviewer", drafter="gemini", reviewer=None),
              needle="names nobody yet")
    must_fail("unknown target raises clear error",
              lambda: pr.resolve_backend_target("mistral", drafter="claude"),
              needle="unknown target")
    must_fail("role alias rejected when allow_roles=False",
              lambda: pr.resolve_backend_target("reviewer", drafter="claude", allow_roles=False),
              needle="unknown target")

    print("scenario 2: auditor resolution & hard no-self-audit rule")
    check("claude implemented (gemini reviewed) -> gemini audits",
          auditor(None, implementer="claude", drafter="claude", plan_reviewer="gemini") == "gemini")
    check("claude implemented (glm reviewed) -> glm audits",
          auditor(None, implementer="claude", drafter="claude", plan_reviewer="glm") == "glm")
    check("gemini implemented (claude drafted) -> claude audits",
          auditor(None, implementer="gemini", drafter="claude", plan_reviewer="gemini") == "claude")
    check("glm implemented (claude drafted) -> claude audits",
          auditor(None, implementer="glm", drafter="claude", plan_reviewer="gemini") == "claude")
    check("agy host: gemini implemented -> claude audits",
          auditor(None, implementer="gemini", drafter="gemini", plan_reviewer="claude") == "claude")
    check("agy host: claude implemented -> gemini audits",
          auditor(None, implementer="claude", drafter="gemini", plan_reviewer="claude") == "gemini")
    check("explicit non-matching auditor alias ('anthropic') accepted for gemini impl",
          auditor("anthropic", implementer="gemini", drafter="claude", plan_reviewer="gemini") == "claude")
    check("claude implemented + claude self-reviewed -> falls back to non-claude auditor (gemini)",
          auditor(None, implementer="claude", drafter="claude", plan_reviewer="claude") == "gemini")
    for same in ("claude", "gemini", "glm"):
        must_fail(f"hard refusal when implementer == auditor ({same})",
                  lambda s=same: auditor(s, implementer=s, drafter="claude", plan_reviewer="gemini"),
                  needle="invalid role pairing")
    must_fail("hard refusal through company alias ('google' auditing 'gemini')",
              lambda: auditor("google", implementer="gemini", drafter="claude", plan_reviewer="gemini"),
              needle="invalid role pairing")

    print("scenario 3: Conductor check-in brief & delta_vs_prior")
    b1 = pr.build_conductor_brief(
        round_no=1, max_iterations=5, reviewer="gemini",
        verdict_dict={"approve": False, "blocking": [{"point": "A"}, {"point": "B"}],
                      "minor": [{"point": "m1"}], "strengths": ["s1"], "fyi_notes": [],
                      "summary": "two blocking flaws"})
    check("round 1 brief has counts and no delta",
          b1["blocking_count"] == 2 and b1["minor_count"] == 1 and "delta_vs_prior" not in b1)
    b2 = pr.build_conductor_brief(
        round_no=2, max_iterations=5, reviewer="gemini",
        verdict_dict={"approve": True, "blocking": [], "minor": [{"point": "wording nit"}],
                      "strengths": ["s1"], "fyi_notes": [], "summary": "only a wording nit"},
        prior_round={"round": 1, "blocking": [{"point": "A"}, {"point": "B"}],
                     "minor": [{"point": "m1"}], "summary": "two blocking flaws"})
    check("round 2 brief carries delta_vs_prior",
          b2["delta_vs_prior"]["blocking_delta"] == -2
          and b2["delta_vs_prior"]["minor_delta"] == 0, str(b2.get("delta_vs_prior")))

    print("scenario 4: deliberation & implementer fix-check parsers")
    ok, d = pr.parse_implementer_deliberation(json.dumps({
        "findings": [{"id": "F1", "stance": "refine", "rationale": "better", "proposed_fix": "fix X"}],
        "open_questions": [], "summary": "ok"}))
    check("parse_implementer_deliberation valid", ok and d["findings"][0]["stance"] == "refine")
    ok, _ = pr.parse_implementer_deliberation("not json")
    check("parse_implementer_deliberation rejects garbage", not ok)

    ok, a = pr.parse_auditor_deliberation(json.dumps({
        "resolved": True,
        "agreed_fixes": [{"id": "F1", "target_files": ["a.py"], "description": "fix X", "verification": "pytest"}],
        "unresolved": [{"id": "F2", "point": "still bad", "rationale": "x"}],
        "open_questions": [], "summary": "mixed"}))
    check("parse_auditor_deliberation forces resolved=False when unresolved is non-empty",
          ok and a["resolved"] is False)

    ok, c = pr.parse_fix_check(json.dumps({
        "verdict": "agree", "matches_fix_plan": True,
        "agreements": ["good"], "disagreements": [{"point": "x:1", "reason": "r", "suggested_resolution": "s"}],
        "lessons_learned": [], "summary": "contradictory"}))
    check("parse_fix_check forces disagree when disagreements list is non-empty",
          ok and c["verdict"] == "disagree")

    ok, c2 = pr.parse_fix_check(json.dumps({
        "verdict": "agree", "matches_fix_plan": True,
        "agreements": ["good"], "disagreements": [],
        "lessons_learned": ["validate empty input"], "summary": "agreed"}))
    check("parse_fix_check preserves lessons_learned on agree",
          ok and c2["verdict"] == "agree" and c2["lessons_learned"] == ["validate empty input"])

    print("scenario 5: state persistence round-trip")
    with tempfile.TemporaryDirectory(prefix="cs-roles-") as td:
        h = Path(td) / "hist"
        pr.save_review_state(h, {"reviewer": "gemini", "round": 2, "status": "conductor-ended"})
        pr.save_impl_state(h, {"implementer": "gemini", "mode": "worktree"})
        pr.save_audit_state(h, {"auditor": "claude", "phase": "verified"})
        pr.save_audit_lessons(h, {"lessons_learned": ["lesson 1"]})
        check("review-state round-trip", pr.load_review_state(h)["status"] == "conductor-ended")
        check("impl-state round-trip", pr.load_impl_state(h)["implementer"] == "gemini")
        check("audit-state round-trip", pr.load_audit_state(h)["phase"] == "verified")
        check("audit-lessons written", (h / "audit-lessons.json").is_file())

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
