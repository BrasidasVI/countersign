#!/usr/bin/env python3
"""schemas - the structured replies countersign asks for, shared by every
provider whose CLI can enforce a JSON schema (agy --json-schema, codex
--output-schema). Every object lists all of its properties as required; Codex
additionally wants `additionalProperties: false`, which its adapter adds to a
copy (codex_client.strict_schema).
"""
from __future__ import annotations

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
