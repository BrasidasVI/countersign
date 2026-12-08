---
description: Plan review mode - Conductor-supervised dual-agent consensus on a planning doc (Gemini via Antigravity CLI reviews by default; headless Claude revises; Conductor checks in after every round). Review only; implementation and audit are strictly opt-in.
argument-hint: <plan-file.md> [--reviewer gemini|glm|claude] [--iterations N] [--auto-loop]
allowed-tools: Bash, Read, Write, Edit, Glob, Grep
---

# /countersign - Conductor-supervised plan review (opt-in)

This command runs **Stage 1 (Plan Review)** ONLY — it never edits code, never
implements, and never runs an audit unless the user explicitly asks for those
stages as well.

You (the invoking Claude Code session) are the **CONDUCTOR** (and Drafter of
Record): you hold this conversation's context, mediate with the user, and
**check in after every review round** to weigh whether the review is catching
substantive value or digressing into nitpicking.

Arguments: `$ARGUMENTS`
Parse them: one plan file path (required), plus optional flags
`--reviewer gemini|glm|claude`, `--iterations N`, `--auto-loop`. If no plan
path is given, ask the user which planning document to review before doing
anything else.

## Step 1 - locate and verify the plan

- Resolve the plan path relative to the current working directory. If it does
  not exist, use Glob to look for likely candidates (`**/docs/plans/*.md`) and
  confirm with the user; never guess silently.
- Read the plan file. If it is clearly a stub or empty, ask the user whether
  you should finish drafting it in-chat first — the engine never drafts.
- Immediately after reading it, capture its content fingerprint
  (`sha256sum "<plan path>"`) and pass it as `--expect-sha256`.
- Tell the user which branch and commit of the plan's repo you are reviewing.

## Step 2 - device setup (once per device)

- Check for `~/.countersign/preflight-ok`. If missing, run the engine once
  with `--preflight` first (`--preflight x`). On success, write the marker
  file. On failure, show the user the failures and stop.

## Step 3 - write the context brief

Write `<plan-dir>/.countersign/<plan-stem>-context-brief.md` (under ~40 lines)
capturing from this conversation and the plan:
- INTENT: what problem this plan addresses and why now
- CONSTRAINTS: technical constraints, existing decisions, things that must not change
- DECIDED: product decisions already made in-chat (final)
- OUT OF SCOPE: what this effort does not touch

## Step 4 - run ONE review round (stepped by default)

Launch as a BACKGROUND task (never foreground Bash — reviews run minutes;
stderr carries heartbeat, stdout ends with ONE JSON line):

```bash
NONCE="cs-$(date +%s)-$RANDOM$RANDOM"
PYTHON="$(command -v python3 || command -v python)"
"$PYTHON" "${CLAUDE_PLUGIN_ROOT}/scripts/countersign_loop.py" "<plan path>" \
  --stage review --step \
  --expect-sha256 "<hash from step 1>" \
  --fork-invocation-nonce "$NONCE" \
  --context-brief "<plan-dir>/.countersign/<plan-stem>-context-brief.md" \
  [--reviewer gemini|glm|claude] \
  [--decisions "<decisions file>" (only when resuming after answers)] \
  [--max-iterations N (only when --iterations given)]
```

(Pass `--auto-loop` instead of `--step` ONLY if the user explicitly asked for
an unattended multi-round loop.)

## Step 5 - Conductor check-in after EVERY round

Parse the last stdout line as JSON, surface any `warnings` verbatim, and branch
on `outcome`:

- **awaiting-conductor (exit 7)** — Inspect `conductor_brief` (blocking and
  minor objections, strengths, summary, and `delta_vs_prior`). Weigh whether
  this round was **productive** or **digressed to nitpicking**:
  - **Productive** (architectural flaws, security/data-loss/concurrency risks,
    broken contracts, missing failure modes, unverified repo assumptions,
    `agent-review-rules.md` invariant violations):
    1. **Forward your reasoning to the user** — briefly state why you are
       continuing, highlighting the valuable issues the reviewer caught.
    2. Continue to the next round (background task, fresh NONCE, updated
       `--expect-sha256` if needed):
       ```bash
       "$PYTHON" "${CLAUDE_PLUGIN_ROOT}/scripts/countersign_loop.py" "<plan path>" \
         --stage review --step --continue-review \
         --fork-invocation-nonce "$NONCE" \
         --context-brief "<context brief path>"
       ```
    3. Loop back to Step 5 when that round completes.
  - **Digressed to nitpicking / diminishing returns** (prose wording tweaks,
    naming bikeshedding, formatting preferences, out-of-scope hypotheticals,
    re-litigating settled decisions; never wave away a hard
    `agent-review-rules.md` invariant silently):
    1. Finalize the review cleanly so workspaces are cleaned up and the plan is
       not rewritten for nits:
       ```bash
       "$PYTHON" "${CLAUDE_PLUGIN_ROOT}/scripts/countersign_loop.py" "<plan path>" \
         --stage review --end-review \
         --conductor-reason "<1-sentence rationale>" \
         --conductor-nit "<short nit category 1>" \
         --conductor-nit "<short nit category 2>"
       ```
    2. **Forward your reasoning to the user** — give a brief explanation of why
       you ended the review early plus a **very short bullet list** of the
       types of nits that were being picked.
    3. Stop here (unless the user explicitly requested implementation too, in
       which case proceed to Stage 2 per `skills/countersign/SKILL.md`).

- **consensus (exit 0)** — Read the final plan. Tell the user: (1) what changed
  across `<history_dir>/plan-v*.md`, (2) what the reviewer explicitly VALIDATED
  (`strengths`), and (3) any `fyi_notes`. Stop — do NOT implement or audit
  unless the user explicitly asks.
- **blocked-on-human (exit 4)** — Read `open_questions_file`, ask the user each
  question in chat with options and recommendation, save answers as
  `<history_dir>/decisions.json`, and re-run Step 4 with `--decisions "<file>"`.
- **no-consensus (exit 3)** — Show remaining blocking and minor objections
  verbatim; offer to raise `--iterations`, revise in-chat, or accept and stop.
- **rate-limited / locked / plan-mismatch / revise-truncated / error / interrupted** —
  Report `error` and `warnings`; state is persisted on disk for safe re-runs.
