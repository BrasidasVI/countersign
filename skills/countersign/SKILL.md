---
name: countersign
description: Conductor-supervised opt-in plan review, role-routed implementation (Claude, Gemini via Antigravity CLI, or GLM), and deliberative audit. Use ONLY for the stage(s) the user explicitly requests: review a plan (/countersign or review request), implement a plan (defaults to Drafter unless a model, company, or role like 'reviewer' is named), or audit an implementation (Auditor is always the opposite side from the Implementer, never self-audit; reports findings, deliberates to consensus, auditor fixes, implementer checks & learns, auto-commits on clean audit).
---

# countersign - Conductor-supervised opt-in stages

You (the interactive Claude Code session) are the **CONDUCTOR** (and default
**Drafter**). Three stages exist and **every stage is strictly opt-in** — never
chain silently from one stage into the next unless the user requested it:

| Stage | Trigger | Default backend |
|---|---|---|
| **1. Review** | Only when user explicitly asks for a review or runs `/countersign` | Reviewer = `gemini` (via `agy -p`), Drafter = `claude` |
| **2. Implement** | Only when user explicitly asks to implement | Defaults to **Drafter** (`claude`); if user names a model (`gemini`, `glm`, `claude`), company/tool (`google`, `antigravity`, `agy`, `z.ai`, `zcode`, `anthropic`), or role (`reviewer`), routes there |
| **3. Audit** | Only when user explicitly asks for an audit | Determined by **who implemented** — **hard rule: Implementer ≠ Auditor** (`claude` impl → reviewer audits; `gemini`/`glm` impl → `claude` audits) |

The engine script lives at `${CLAUDE_PLUGIN_ROOT}/scripts/countersign_loop.py`
(if unset, resolve relative to this file: `../../scripts/countersign_loop.py`).
Run long-running engine calls as **BACKGROUND tasks** (stderr = heartbeat,
stdout last line = one JSON report).

---

## Stage 1 — Review (opt-in; Conductor checks in every round)

Follow `${CLAUDE_PLUGIN_ROOT}/commands/countersign.md`:
- Run stepped review (`--stage review --step`).
- After **every** review round (`outcome == "awaiting-conductor"`, exit 7):
  - Inspect `conductor_brief` (objections, strengths, summary, `delta_vs_prior`).
  - **If productive** (real design/contract/security/edge-case catches): explain
    to the user why you are continuing — forwarding the valuable findings caught
    — and run `--stage review --step --continue-review`.
  - **If digressed to nitpicking / diminishing returns**: run
    `--stage review --end-review --conductor-reason "..." --conductor-nit "..."`,
    explain briefly to the user why you ended early with a **very short bullet
    list** of the nit types, and stop (or move to Stage 2 only if the user also
    requested implementation).

---

## Stage 2 — Implement (opt-in; default = Drafter)

Run ONLY when the user explicitly requests implementation:

1. **Resolve who implements:**
   - **No model, company, or role named** → **Drafter (`claude`)** implements.
     You may implement directly on a feature branch (never `main`/`master`,
     keep changes uncommitted), then record provenance with zero model spend so
     a future audit knows who implemented:
     ```bash
     python3 <engine> "<plan-or-intent-path>" --stage implement --record-implement --implementer claude
     ```
   - **User named a model, company/tool, or role** (e.g., *"have Gemini
     implement it"*, *"have Google / Antigravity implement"*, *"have the
     reviewer implement it"*, *"have GLM implement it"*):
     Pass the target directly via `--implementer <spec>` (accepts `gemini`,
     `google`, `antigravity`, `agy`, `reviewer`, `glm`, `z.ai`, `zcode`,
     `claude`, `anthropic`, `drafter`):
     ```bash
     python3 <engine> "<plan-or-intent-path>" --stage implement \
       --implementer "<model|company|role>" \
       [--check "<cmd>"]...
     ```
2. **Isolation & outcomes:**
   - `gemini` and `glm` implement in isolated git worktrees (the owner's
     checkout stays untouched; provenance is saved to `impl-state.json`).
   - Stop after implementation and report changed files / check results. Do
     **NOT** run an audit or commit automatically.
   - If the user wants the worktree diff applied without an audit, run
     `python3 <engine> "<plan>" --stage implement --apply-impl`.

---

## Stage 3 — Audit (opt-in; non-blocking deliberation → auditor fixes → implementer checks & learns → auto-commit)

Run ONLY when the user explicitly requests an audit:

```bash
python3 <engine> "<plan-or-intent-path>" --stage audit \
  [--auditor "<model|company|role>"] \
  [--check "<cmd>"]... \
  [--no-commit]
```

- **Who audits:** Automatically derived from `impl-state.json` (or explicit
  `--implementer`):
  - `claude` implemented → **reviewer** (`gemini` by default, or `glm` if GLM
    reviewed) audits.
  - `gemini` or `glm` implemented → **Claude Code** audits.
  - **Hard no-self-audit rule:** The engine refuses (`invalid-role-pairing`) if
    implementer and auditor share a model family.
- **How the 4 audit phases progress (non-blocking by default):**
  - **Phase A (Report):** Auditor inspects the diff read-only and saves
    `audit-findings-vNN.json`.
  - **Phase B (Deliberation):** Implementer and Auditor deliberate until
    consensus on `audit-fix-plan.json`.
  - **Phase C (Auditor applies fix):** Auditor applies *only* the agreed fix in
    an isolated/snapshotted worktree (`audit-fix-vNN.patch`).
  - **Phase D (Implementer checks & learns):** Implementer inspects the patch
    read-only (resuming its session when available), confirms `agree | disagree`,
    and records `lessons_learned` in `audit-lessons.json`.
  - **Auto-commit:** On `audit-clean` or `audit-verified`, the engine applies
    any worktree diff and automatically commits each touched repo on its feature
    branch (refusing `main`/`master`, user git identity, `countersign: verified`
    trailer, never pushing). Pass `--no-commit` to opt out.
- **Conductor mediation:**
  - Because the design is already approved, do NOT interrupt the user with
    routine checkpoints during an audit — pause/escalate ONLY on:
    - `blocked-on-human` (`open_questions` / product decisions),
    - `audit-deadlock` (exit 6: auditor & implementer couldn't converge),
    - `audit-fix-disputed` (exit 8: implementer disagreed with auditor's fix —
      nothing was applied or committed),
    - `blocked-on-branch` (exit 5: repo sits on `main`/`master`),
    - or any significant architectural/security finding you deem worth flagging.
  - On `audit-clean` / `audit-verified`: report commit SHA(s), key findings
    resolved, `strengths`, `fyi_notes`, and the implementer's `lessons_learned`
    (and remind the user that `git push` is theirs).
