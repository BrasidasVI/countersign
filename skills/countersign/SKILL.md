---
name: countersign
description: Plan review by a second AI provider, role-routed implementation, and deliberative audit. Claude, Codex, Gemini and GLM can each take any role, from Claude Code, Codex or Antigravity. Use ONLY for the stage(s) the user explicitly requests - review a plan (/countersign or a review request), implement a plan (the drafter does, unless a provider, company or role is named), or audit an implementation (never by its implementer; findings, deliberation, auditor fixes, implementer checks, auto-commit).
---

# countersign - opt-in stages, led by the host session

You, the interactive session, are the **host**: the **conductor** who mediates
with the user, and by default the **drafter** of the plan. The engine runs the
other providers headlessly. Every stage is **strictly opt-in**: never go on to
the next one unless the user asked for it.

| Stage | Runs when | Who does it |
|---|---|---|
| **1. Review** | the user asks for a review, or runs `/countersign` | the reviewer: another provider than you |
| **2. Implement** | the user asks to implement | you, unless the user names someone |
| **3. Audit** | the user asks for an audit | never the implementer |

## Your host

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| Pass this on **every** engine command | `--drafter claude` | `--drafter codex` | `--drafter gemini` |
| Running it | as a background task, never in the foreground | **request approval to run it outside the sandbox** (see below), with a long timeout or as a background terminal you poll | in the background, polling its status |
| Asking the user | the question tool, or in chat | in chat | in chat |
| Only here | `--fork-invocation-nonce "$NONCE"` (Stage 1, step 4) | | |

**The engine** is `scripts/countersign_loop.py` in this plugin:
`${CLAUDE_PLUGIN_ROOT}/scripts/countersign_loop.py`, or, when that variable is
not set, `../../scripts/countersign_loop.py` from the real directory of this
file (follow the link if the skill is linked in). Run it with `python3`.
Stderr is progress; the last line of stdout is one JSON report. A round takes
minutes, so do not stop it for being quiet.

**Codex: outside the sandbox.** Codex runs commands in a sandbox without
network. The engine needs the network, `~/.countersign` and the other CLIs'
sign-in files, so every engine command, the `--set-*` ones included, has to run
with escalated permissions: ask for approval of that one command and say why.
Never tell the user to switch the sandbox off globally. The outcome
`host-sandbox-blocked` means the command ran inside it: ask again. It is not a
sign-in problem.

---

## Stage 1 - Review

Input: a plan file, plus optionally a reviewer the user named, a number of
rounds, or an explicit wish for an unattended loop. No plan path: ask which
document to review.

### 1. Read the plan

- Resolve the path. If it does not exist, look for candidates
  (`**/docs/plans/*.md`) and confirm with the user; never guess silently.
- Read it. If it is a stub, ask whether you should finish drafting it first:
  the engine never drafts.
- Take its fingerprint (`sha256sum "<plan>"`) for `--expect-sha256`.
- Tell the user which branch and commit of the plan's repository you review.

### 2. Preflight, where it is needed

```bash
python3 "<engine>" --preflight --dry-run --drafter <host>
```

costs nothing and lists `providers_checked` (what is installed and signed in)
and `preflight_needed`. If you, or the reviewer when you already know who it
is, are in `preflight_needed`, run

```bash
python3 "<engine>" --preflight --providers <those names> --drafter <host>
```

once: a few tiny calls each. On failure show the user the error and stop. The
engine remembers what passed, per provider, version and host.

### 3. Write the context brief

`<plan-dir>/.countersign/<plan-stem>-context-brief.md`, under about 40 lines,
from this conversation and the plan. The reviewer has nothing else of it:

- INTENT: the problem and why now
- CONSTRAINTS: technical constraints, what must not change
- DECIDED: product decisions already made with the user (final)
- OUT OF SCOPE

### 4. Run one round

```bash
python3 "<engine>" "<plan>" --stage review --step --drafter <host> \
  --expect-sha256 "<hash>" \
  --context-brief "<brief>" \
  [--reviewer <name>]          # only when the user named one
  [--decisions "<file>"]       # only when resuming with answers
  [--max-iterations N]         # only when the user gave a number
```

- **Claude Code only:** first `NONCE="cs-$(date +%s)-$RANDOM$RANDOM"`, then add
  `--fork-invocation-nonce "$NONCE"`, new for every call. It lets revisions
  inherit this conversation.
- `--auto-loop` instead of `--step` only if the user asked for an unattended
  loop.
- Do not pick the reviewer yourself. With one other provider hooked up it is
  that one; tell the user who reviews. With more, the engine asks (exit 9).

### 5. Check in after every round

Parse the JSON report. Pass every entry of `warnings` on to the user, a change
of reviewer above all. Then act on `outcome`:

- **needs-provider-choice (exit 9)**: nothing was spent. Ask the user which of
  `provider_candidates` takes the role in `provider_choice_role`; do not choose
  for them. Run the same command again with `--reviewer <choice>` or
  `--auditor <choice>`, whichever role it says. You may offer to remember it,
  and only if they agree save it:
  - an order of preference, where the next one takes over only when the
    preferred one has reached its usage limit:
    `python3 "<engine>" --set-reviewer-priority <a,b,c>`
  - one fixed reviewer: `python3 "<engine>" --set-reviewer <name>`
- **awaiting-conductor (exit 7)**: weigh `conductor_brief` (objections,
  strengths, summary, `delta_vs_prior`).
  - *Productive* (design flaws, security, data loss, concurrency, broken
    contracts, missing failure modes, unverified assumptions, violations of
    `agent-review-rules.md`): tell the user what valuable points came up and
    why you go on, then run step 4 again with `--continue-review` added, and
    without `--expect-sha256` or with the current hash.
  - *Down to nitpicking* (wording, naming, formatting, out-of-scope
    hypotheticals, settled decisions again; never wave away a rule of
    `agent-review-rules.md` silently): end it, so that the plan is not
    rewritten for nits and the workspaces are removed:
    ```bash
    python3 "<engine>" "<plan>" --stage review --end-review --drafter <host> \
      --conductor-reason "<one sentence>" \
      --conductor-nit "<kind of nit>" [--conductor-nit "<another>"]
    ```
    Tell the user why, with a very short list of the kinds of nits.
- **consensus (exit 0)**: read the final plan. Report what changed across
  `<history_dir>/plan-v*.md`, what the reviewer validated (`strengths`) and any
  `fyi_notes`. Stop there.
- **blocked-on-human (exit 4)**: ask the user each question in
  `open_questions_file` with its options and recommendation, save the file with
  the answers as `<history_dir>/decisions.json`, and run step 4 again with
  `--decisions`.
- **no-consensus (exit 3)**: show the remaining objections verbatim; offer more
  rounds, revising in chat, or accepting the plan as it is.
- **no-provider**: show what is missing for each provider (`error`).
- **rate-limited**: say whose limit it is and when it resets, if known. State is
  saved; the same command continues later. The user can also name another
  reviewer.
- **anything else** (locked, plan-mismatch, revise-truncated,
  host-sandbox-blocked, error, interrupted): report `error` and `warnings`. A
  re-run is safe.

---

## Stage 2 - Implement

Only when the user asks.

- **Nobody named**: you implement, on a feature branch (never `main` or
  `master`), and leave the changes uncommitted. Then record who did it, at no
  cost, so that an audit knows:
  ```bash
  python3 "<engine>" "<plan>" --stage implement --record-implement \
    --implementer <host> --drafter <host>
  ```
- **A provider, company or role named** ("have Codex implement it", "let the
  reviewer do it"):
  ```bash
  python3 "<engine>" "<plan>" --stage implement --drafter <host> \
    --implementer "<name>" [--check "<cmd>"]...
  ```
  Names: `claude`, `codex`, `gemini`, `glm`, their companies and tools
  (`anthropic`, `openai`, `google`, `antigravity`, `z.ai`), `reviewer`,
  `drafter`.
- Codex, Gemini and GLM work in isolated git worktrees: the user's checkout is
  untouched. A headless Claude edits the checkout itself, uncommitted.
- Then stop and report the changed files and check results. No audit and no
  commit on your own. If the user wants a worktree's changes without an audit:
  `--stage implement --apply-impl`.

---

## Stage 3 - Audit

Only when the user asks.

```bash
python3 "<engine>" "<plan>" --stage audit --drafter <host> \
  [--auditor "<name>"] [--check "<cmd>"]... [--no-commit]
```

- **Who audits**: someone else implemented: you, headlessly. You implemented:
  the plan's reviewer. If that settles nothing, the saved settings, then the one
  other provider hooked up, else exit 9 with `provider_choice_role: "auditor"`
  (handled as in Stage 1, step 5). An auditor of the implementer's own family is
  refused (`invalid-role-pairing`).
- **Phases**, without stopping in between:
  A. the auditor reports findings, read-only (`audit-findings-vNN.json`);
  B. both deliberate to an agreed fix (`audit-fix-plan.json`);
  C. the auditor applies only that, in an isolated worktree
  (`audit-fix-vNN.patch`);
  D. the implementer checks the fix and records `lessons_learned`.
- **Commit**: on `audit-clean` or `audit-verified` the engine applies and
  commits on the feature branch, as the user, with a `countersign: verified`
  trailer. Never on `main` or `master`, never pushed. `--no-commit` leaves it
  uncommitted.
- The design is approved already, so interrupt the user only for
  `blocked-on-human`, `audit-deadlock` (exit 6), `audit-fix-disputed` (exit 8,
  nothing applied), `blocked-on-branch` (exit 5), a provider choice, or a
  finding you judge significant.
- At the end report the commits, the findings that were resolved, `strengths`,
  `fyi_notes` and `lessons_learned`, and that `git push` is theirs.
