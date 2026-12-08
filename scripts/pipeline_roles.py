#!/usr/bin/env python3
"""pipeline_roles - role routing, state persistence, and deliberative audit
contracts for the countersign orchestration engine.

Keeps role/target resolution, Conductor check-in briefs, implementation
provenance, and deliberative audit prompts/parsers in one small, testable
module shared by `countersign_loop.py`.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from zcode_common import OrchestratorError, extract_json_object  # noqa: E402

ALL_BACKENDS = ("claude", "gemini", "glm")
MODEL_FAMILY = {"glm": "zai", "gemini": "google", "claude": "anthropic"}

# Accepts model names, company/tool names, or role names.
BACKEND_ALIASES = {
    "claude": "claude",
    "claude-code": "claude",
    "claudecode": "claude",
    "anthropic": "claude",
    "gemini": "gemini",
    "google": "gemini",
    "antigravity": "gemini",
    "agy": "gemini",
    "glm": "glm",
    "zcode": "glm",
    "z.ai": "glm",
    "zai": "glm",
}

ROLE_ALIASES = {
    "drafter": "drafter",
    "author": "drafter",
    "planner": "drafter",
    "reviewer": "reviewer",
}


def same_model_family(a: str, b: str) -> bool:
    return MODEL_FAMILY.get(a, a) == MODEL_FAMILY.get(b, b)


def default_reviewer_for(drafter: str) -> str:
    """Second-opinion default reviewer when none is explicitly configured."""
    return "claude" if drafter == "gemini" else "gemini"


def resolve_backend_target(spec: Optional[str], *, drafter: str,
                           reviewer: Optional[str] = None,
                           default_role: str = "drafter",
                           allow_roles: bool = True) -> str:
    """Resolve a user-supplied model, company/tool, or role string to a
    canonical backend ('claude' | 'gemini' | 'glm').

    When `spec` is None or blank, resolves via `default_role` ('drafter' for
    implementation; 'reviewer' for review).
    """
    raw = (spec or "").strip().lower()
    if not raw:
        if default_role == "reviewer":
            return reviewer or default_reviewer_for(drafter)
        return drafter
    if raw in BACKEND_ALIASES:
        return BACKEND_ALIASES[raw]
    if allow_roles and raw in ROLE_ALIASES:
        role = ROLE_ALIASES[raw]
        if role == "drafter":
            return drafter
        return reviewer or default_reviewer_for(drafter)
    accepted = ("models: claude, gemini, glm; "
                "companies/tools: anthropic, google, antigravity, agy, z.ai, zcode")
    if allow_roles:
        accepted += "; roles: drafter, reviewer"
    raise OrchestratorError(
        f"unknown target {spec!r} - expected one of ({accepted})")


def resolve_auditor(explicit_auditor: Optional[str], *,
                    implementer: str, drafter: str,
                    plan_reviewer: Optional[str] = None) -> str:
    """Determine who audits the implementation, and enforce the hard
    no-self-audit invariant: the implementer can NEVER also be the auditor.

    Rules:
      - If an explicit auditor target is provided, resolve it and refuse if it
        is in the same model family as `implementer`.
      - Otherwise:
          * When `implementer == drafter` (e.g. Claude implemented), default to
            the plan reviewer (if it is not the same family as implementer),
            else the first non-matching backend in preference order.
          * When `implementer != drafter` (e.g. Gemini or GLM implemented),
            default to `drafter` (e.g. Claude Code).
    """
    if explicit_auditor:
        auditor = resolve_backend_target(
            explicit_auditor, drafter=drafter, reviewer=plan_reviewer,
            allow_roles=True)
    else:
        if same_model_family(implementer, drafter):
            candidate = plan_reviewer or default_reviewer_for(drafter)
            if not same_model_family(candidate, implementer):
                auditor = candidate
            else:
                auditor = next(b for b in ("gemini", "claude", "glm")
                               if not same_model_family(b, implementer))
        else:
            auditor = drafter

    enforce_no_self_audit(implementer, auditor)
    return auditor


def enforce_no_self_audit(implementer: str, auditor: str) -> None:
    """Hard invariant: the implementer cannot audit its own implementation."""
    if same_model_family(implementer, auditor):
        raise OrchestratorError(
            f"invalid role pairing: implementer ({implementer}) and auditor "
            f"({auditor}) are the same model family ({MODEL_FAMILY.get(implementer, implementer)}). "
            "The implementer cannot also audit its own implementation - choose a "
            "different auditor with --auditor / --verify-reviewer.")


# --------------------------------------------------------------------------
# Persisted stage state files (under <history_dir>/)
# --------------------------------------------------------------------------

def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".cs-tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def review_state_path(history_dir: Path) -> Path:
    return history_dir / "review-state.json"


def load_review_state(history_dir: Path) -> Optional[dict]:
    return _read_json(review_state_path(history_dir))


def save_review_state(history_dir: Path, state: dict) -> Path:
    p = review_state_path(history_dir)
    state = {**state, "updated_at": datetime.now(timezone.utc).isoformat()}
    _atomic_write_json(p, state)
    return p


def impl_state_path(history_dir: Path) -> Path:
    return history_dir / "impl-state.json"


def load_impl_state(history_dir: Path) -> Optional[dict]:
    return _read_json(impl_state_path(history_dir))


def save_impl_state(history_dir: Path, state: dict) -> Path:
    p = impl_state_path(history_dir)
    state = {**state, "updated_at": datetime.now(timezone.utc).isoformat()}
    _atomic_write_json(p, state)
    return p


def audit_state_path(history_dir: Path) -> Path:
    return history_dir / "audit-state.json"


def load_audit_state(history_dir: Path) -> Optional[dict]:
    return _read_json(audit_state_path(history_dir))


def save_audit_state(history_dir: Path, state: dict) -> Path:
    p = audit_state_path(history_dir)
    state = {**state, "updated_at": datetime.now(timezone.utc).isoformat()}
    _atomic_write_json(p, state)
    return p


def audit_lessons_path(history_dir: Path) -> Path:
    return history_dir / "audit-lessons.json"


def save_audit_lessons(history_dir: Path, payload: dict) -> Path:
    p = audit_lessons_path(history_dir)
    payload = {**payload, "recorded_at": datetime.now(timezone.utc).isoformat()}
    _atomic_write_json(p, payload)
    return p


# --------------------------------------------------------------------------
# Conductor check-in brief (built after each stepped review round)
# --------------------------------------------------------------------------

def build_conductor_brief(*, round_no: int, max_iterations: int, reviewer: str,
                          verdict_dict: dict, prior_round: Optional[dict] = None) -> dict:
    """Compact, high-signal progress summary returned to the Conductor after
    each review round so it can judge productivity vs. nitpicking."""
    blocking = list(verdict_dict.get("blocking") or [])
    minor = list(verdict_dict.get("minor") or [])
    brief = {
        "round": round_no,
        "max_iterations": max_iterations,
        "reviewer": reviewer,
        "verdict_approve": bool(verdict_dict.get("approve")),
        "blocking_count": len(blocking),
        "minor_count": len(minor),
        "blocking": blocking,
        "minor": minor,
        "strengths": list(verdict_dict.get("strengths") or []),
        "fyi_notes": list(verdict_dict.get("fyi_notes") or []),
        "summary": str(verdict_dict.get("summary") or ""),
    }
    if prior_round:
        prev_b = len(prior_round.get("blocking") or [])
        prev_m = len(prior_round.get("minor") or [])
        brief["delta_vs_prior"] = {
            "prior_round": prior_round.get("round"),
            "prior_blocking": prev_b,
            "prior_minor": prev_m,
            "blocking_delta": len(blocking) - prev_b,
            "minor_delta": len(minor) - prev_m,
            "prior_summary": str(prior_round.get("summary") or "")[:300],
        }
    return brief


# --------------------------------------------------------------------------
# Deliberative audit prompts & structured response parsers (Phases B, C, D)
# --------------------------------------------------------------------------

def number_findings(blocking: list, minor: list) -> list:
    """Assign stable IDs (F1, F2, ...) to blocking findings for deliberation."""
    out = []
    for idx, ob in enumerate(blocking, 1):
        out.append({
            "id": f"F{idx}",
            "severity": "blocking",
            "point": str(ob.get("point", "")).strip(),
            "suggestion": str(ob.get("suggestion", "")).strip(),
        })
    return out


def build_implementer_deliberation_prompt(plan_text: str, findings: list,
                                          prior_deliberation: list,
                                          settled: dict,
                                          diff_ref: Optional[str] = None) -> str:
    """Phase B: Implementer evaluates the auditor's findings (READ-ONLY)."""
    findings_json = json.dumps(findings, indent=2, ensure_ascii=False)
    diff_note = (f"\nThe audited git diff is at {diff_ref} in this workspace.\n"
                 if diff_ref else "")
    prompt = (
        "COUNTERSIGN AUDIT - PHASE B (DELIBERATION). You are the IMPLEMENTER who "
        "wrote the code under audit. The Auditor (a different model) reviewed your "
        "implementation against the agreed plan and raised the blocking findings below. "
        "Do NOT edit any files right now: deliberate first so both agents reach "
        "consensus on the exact fix before the Auditor applies it.\n"
        + diff_note + "\n"
        "Respond with ONLY a single JSON object, no markdown fences, no prose:\n"
        '{"findings": [{"id": "F1", "stance": "agree" | "dispute" | "refine", '
        '"rationale": "concise technical reasoning", '
        '"proposed_fix": "concrete agreed/refined fix (empty only if disputing as invalid)"}], '
        '"open_questions": [{"question": "product/direction decision only the human can make", '
        '"why": "impact", "options": ["..."], "recommendation": "..."}], '
        '"summary": "2-3 sentences overall"}\n\n'
        "Rules:\n"
        "- Address EVERY finding ID listed below.\n"
        "- Use 'agree' when the finding is valid and the suggested fix is sound.\n"
        "- Use 'refine' when the finding is valid but you propose a cleaner or safer fix.\n"
        "- Use 'dispute' ONLY with concrete evidence from the code or agreed plan.\n"
        "- Never invent product changes; put product ambiguity in open_questions.\n\n"
        f"=== AGREED PLAN / INTENT ===\n{plan_text}\n=== END PLAN ===\n\n"
        f"=== AUDITOR FINDINGS (JSON) ===\n{findings_json}\n=== END FINDINGS ==="
    )
    if prior_deliberation:
        prompt += ("\n\n=== PRIOR DELIBERATION ROUNDS ===\n"
                   + json.dumps(prior_deliberation, indent=2, ensure_ascii=False)
                   + "\n=== END PRIOR DELIBERATION ===")
    if settled:
        prompt += ("\n\nSettled human decisions:\n"
                   + "".join(f"- Q: {q}\n  A: {a}\n" for q, a in settled.items()))
    return prompt


def build_auditor_deliberation_prompt(plan_text: str, findings: list,
                                      impl_response: dict,
                                      settled: dict) -> str:
    """Phase B: Auditor responds to implementer disputes/refinements (READ-ONLY)
    and produces the consensus fix plan if resolved."""
    prompt = (
        "COUNTERSIGN AUDIT - PHASE B (AUDITOR DELIBERATION RESPONSE). You are the "
        "AUDITOR. The Implementer responded to your blocking findings below. "
        "Do NOT edit any files yet: review the Implementer's rationale and decide "
        "whether you now have consensus on the exact fix plan.\n\n"
        "Respond with ONLY a single JSON object, no markdown fences, no prose:\n"
        '{"resolved": true | false, '
        '"agreed_fixes": [{"id": "F1", "target_files": ["path/to/file"], '
        '"description": "exact change to apply", '
        '"verification": "how to verify the fix"}], '
        '"unresolved": [{"id": "F2", "point": "remaining technical disagreement", '
        '"rationale": "why this still blocks"}], '
        '"open_questions": [{"question": "...", "why": "...", "options": ["..."], "recommendation": "..."}], '
        '"summary": "2-3 sentences"}\n\n'
        "Rules:\n"
        "- Set resolved=true iff unresolved is empty and open_questions is empty.\n"
        "- Withdraw false positives cleanly (omit them from agreed_fixes and unresolved).\n"
        "- Incorporate valid implementer refinements into agreed_fixes.\n"
        "- Avoid nitpicking: focus only on correctness, safety, contracts, and plan compliance.\n\n"
        f"=== AGREED PLAN / INTENT ===\n{plan_text}\n=== END PLAN ===\n\n"
        f"=== ORIGINAL FINDINGS ===\n{json.dumps(findings, indent=2, ensure_ascii=False)}\n=== END FINDINGS ===\n\n"
        f"=== IMPLEMENTER RESPONSE ===\n{json.dumps(impl_response, indent=2, ensure_ascii=False)}\n=== END RESPONSE ==="
    )
    if settled:
        prompt += ("\n\nSettled human decisions:\n"
                   + "".join(f"- Q: {q}\n  A: {a}\n" for q, a in settled.items()))
    return prompt


def build_auditor_fix_prompt(plan_text: str, fix_plan: dict) -> str:
    """Phase C: Auditor applies ONLY the consensus fix plan in the isolated
    or snapshotted worktree."""
    return (
        "COUNTERSIGN AUDIT - PHASE C (AUDITOR APPLIES AGREED FIX). You are the "
        "AUDITOR. You and the Implementer reached consensus on the fix plan below. "
        "Apply ONLY the agreed fixes to the working tree now.\n\n"
        "Rules:\n"
        "- Edit ONLY what the agreed_fixes below specify plus direct test updates.\n"
        "- Do NOT refactor unrelated code or deviate from the agreed fix plan.\n"
        "- Do NOT run git commit, git push, or branch operations.\n"
        "- Reply with a concise summary (<= 10 lines) listing every file edited and "
        "how each agreed fix ID was resolved.\n\n"
        f"=== AGREED PLAN / INTENT ===\n{plan_text}\n=== END PLAN ===\n\n"
        f"=== CONSENSUS FIX PLAN (JSON) ===\n{json.dumps(fix_plan, indent=2, ensure_ascii=False)}\n=== END FIX PLAN ==="
    )


def build_implementer_fix_check_prompt(plan_text: str, fix_plan: dict,
                                       fix_patch: str, auditor_summary: str,
                                       checks: list,
                                       patch_ref: Optional[str] = None) -> str:
    """Phase D: Implementer inspects the auditor's fix patch (READ-ONLY) to
    confirm agreement and record what it learned."""
    patch_block = (
        f"The auditor's exact fix diff is at {patch_ref} in this workspace: read it completely."
        if patch_ref else
        f"=== AUDITOR FIX PATCH (git diff) ===\n{fix_patch}\n=== END PATCH ==="
    )
    checks_block = (
        "\n=== POST-FIX CHECKS ===\n"
        + json.dumps(checks, indent=2, ensure_ascii=False)
        + "\n=== END CHECKS ===\n"
        if checks else ""
    )
    return (
        "COUNTERSIGN AUDIT - PHASE D (IMPLEMENTER CHECKS FIX & LEARNS). You are the "
        "IMPLEMENTER who originally wrote this code. Following deliberation and "
        "consensus, the Auditor applied the fix patch below. Inspect the patch "
        "in READ-ONLY mode (do NOT edit files) to:\n"
        "1. Verify whether you AGREE with the auditor's fix (matches the agreed fix "
        "plan, preserves intent, introduces no regressions), and\n"
        "2. Articulate what the fix was and what you LEARNED so you avoid this class "
        "of issue going forward.\n\n"
        "Respond with ONLY a single JSON object, no markdown fences, no prose:\n"
        '{"verdict": "agree" | "disagree", "matches_fix_plan": true | false, '
        '"agreements": ["what the fix resolved properly"], '
        '"disagreements": [{"point": "file:line issue if disagreeing", '
        '"reason": "why it breaks intent or regresses", '
        '"suggested_resolution": "how to fix it"}], '
        '"lessons_learned": ["concise lesson: what was wrong, why the fix works, what to check next time"], '
        '"summary": "2-3 sentences"}\n\n'
        "Rules:\n"
        "- verdict 'agree' iff disagreements is empty.\n"
        "- lessons_learned must contain at least one concrete technical takeaway when you agree.\n\n"
        f"=== AGREED PLAN / INTENT ===\n{plan_text}\n=== END PLAN ===\n\n"
        f"=== CONSENSUS FIX PLAN ===\n{json.dumps(fix_plan, indent=2, ensure_ascii=False)}\n=== END FIX PLAN ===\n\n"
        f"=== AUDITOR FIX SUMMARY ===\n{auditor_summary}\n=== END SUMMARY ===\n"
        + checks_block + "\n" + patch_block
    )


def parse_implementer_deliberation(raw_text: str) -> tuple[bool, dict]:
    data = extract_json_object(raw_text or "")
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return False, {"raw": raw_text}
    findings = []
    for item in data["findings"]:
        if not isinstance(item, dict):
            continue
        stance = str(item.get("stance", "")).strip().lower()
        if stance not in ("agree", "dispute", "refine"):
            stance = "refine"
        findings.append({
            "id": str(item.get("id", "")).strip(),
            "stance": stance,
            "rationale": str(item.get("rationale", "")).strip(),
            "proposed_fix": str(item.get("proposed_fix", "")).strip(),
        })
    oqs = [q for q in (data.get("open_questions") or [])
           if isinstance(q, dict) and str(q.get("question", "")).strip()]
    return True, {
        "findings": findings,
        "open_questions": oqs,
        "summary": str(data.get("summary", "")).strip(),
    }


def parse_auditor_deliberation(raw_text: str) -> tuple[bool, dict]:
    data = extract_json_object(raw_text or "")
    if not isinstance(data, dict) or "resolved" not in data:
        return False, {"raw": raw_text}
    agreed = []
    for item in (data.get("agreed_fixes") or []):
        if isinstance(item, dict):
            agreed.append({
                "id": str(item.get("id", "")).strip(),
                "target_files": [str(f) for f in (item.get("target_files") or [])],
                "description": str(item.get("description", "")).strip(),
                "verification": str(item.get("verification", "")).strip(),
            })
    unresolved = [u for u in (data.get("unresolved") or []) if isinstance(u, dict)]
    oqs = [q for q in (data.get("open_questions") or [])
           if isinstance(q, dict) and str(q.get("question", "")).strip()]
    resolved = bool(data.get("resolved")) and not unresolved and not oqs
    return True, {
        "resolved": resolved,
        "agreed_fixes": agreed,
        "unresolved": unresolved,
        "open_questions": oqs,
        "summary": str(data.get("summary", "")).strip(),
    }


def parse_fix_check(raw_text: str) -> tuple[bool, dict]:
    data = extract_json_object(raw_text or "")
    if not isinstance(data, dict) or str(data.get("verdict", "")).lower() not in ("agree", "disagree"):
        return False, {"raw": raw_text}
    disagreements = [d for d in (data.get("disagreements") or []) if isinstance(d, dict)]
    verdict = str(data.get("verdict", "")).lower()
    if disagreements:
        verdict = "disagree"
    return True, {
        "verdict": verdict,
        "matches_fix_plan": bool(data.get("matches_fix_plan", verdict == "agree")),
        "agreements": [str(a).strip() for a in (data.get("agreements") or []) if str(a).strip()],
        "disagreements": disagreements,
        "lessons_learned": [str(l).strip() for l in (data.get("lessons_learned") or []) if str(l).strip()],
        "summary": str(data.get("summary", "")).strip(),
    }
