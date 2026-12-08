# Plan: Conductor-Gated Review, Role-Routed Implementation, and Deliberative Audit

**Status:** implemented on `feature/conductor-role-pipeline` (2026-12-08; built against HEAD `d0652c1`, verified on `agy 1.5.26`).

## 1. Goal

Restructure countersign's workflow and orchestration engine around **three strictly opt-in stages** (**Review**, **Implement**, **Audit**) supervised by an interactive **Conductor**, with clean role separation and flexible backend routing:

1. **Opt-in stage independence.** Review, implementation, and audit each run **only** when explicitly requested by the user. No stage silently chains into the next.
2. **Conductor check-in on every review round.** After every review round, control returns to the invoking session (**Conductor**), which weighs whether the review is producing substantive value or has digressed into nitpicking. The Conductor can continue or end the review early, and always forwards its reasoning to the user (valuable findings caught when continuing; a short bullet list of nit types when ending early).
3. **Role-routed implementation (`claude` | `gemini` | `glm`).** Implementation defaults to the **Drafter** (whoever wrote the plan — Claude Code by default). To have another backend or the reviewer implement, the user specifies the model, company/tool, or role (e.g., `gemini`, `google`, `antigravity`, `reviewer`, `glm`). Includes Phase 2 from `docs/plans/gemini-reviewer.md` (§10): Gemini (`agy -p`) as an isolated-worktree implementer.
4. **Deliberative audit with hard no-self-audit and implementer learning.** Audit only runs when requested. Who audits is determined strictly by who implemented, and **the implementer can never also be the auditor** (hard refusal, not a warning). An audit follows four explicit phases:
   - **Report** findings first (read-only),
   - **Deliberate** between auditor and implementer until consensus on the fix,
   - **Auditor applies the fix** (only after fix consensus),
   - **Implementer checks the fix** to confirm agreement and record what it learned.
5. **Claude Code first, Antigravity CLI ready.** Assume Claude Code as the primary invoking host (`drafter=claude`), while structuring the Python engine around host-agnostic roles (`drafter`, `reviewer`, `implementer`, `auditor`) so calling the same scripts from Antigravity CLI (`agy`) in the future requires only a role flip and a thin skill wrapper.

## 2. Non-goals

- Removing ZCode/GLM support or changing standalone `scripts/delegate.py` behavior.
- Automating `git push` or committing to `main`/`master` (existing safety invariants stay intact).
- Using `--dangerously-skip-permissions` on `agy` or `claude` outside a container.
- Building the Antigravity CLI interactive skill/command wrapper in this first pass (we design the clean engine boundary now; the `agy` host wrapper is a small follow-up).
- Extracting or reusing Antigravity OAuth tokens outside unmodified `agy -p`.

## 3. Role Model & Target Resolution

### 3.1 Five Roles

| Role | Responsibility | Default (Claude Code host) | Future default (`agy` host) |
|---|---|---|---|
| **Conductor** | The interactive session that invoked countersign. Mediates with the user, inspects every review round, decides continue vs. end-early, routes opt-in stages, and mediates audit deliberation. | Interactive Claude Code session | Interactive Antigravity CLI session |
| **Drafter** | Authored the plan and performs headless plan revisions during Review. | `claude` | `gemini` |
| **Reviewer** | Second-opinion backend that critiques the plan during Review. | `gemini` (`agy -p`) | `claude` (`claude -p`) |
| **Implementer** | Writes code during the opt-in Implement stage. | `drafter` (`claude`) unless user names a model, company, or role | `drafter` (`gemini`) unless user specifies otherwise |
| **Auditor** | Audits the implementation during the opt-in Audit stage and applies agreed fixes after deliberation. | Determined by Implementer (never the same model family) | Determined by Implementer (never the same model family) |

*Naming note:* The invoking session is named **Conductor** to distinguish it from the headless Python engine (`countersign_loop.py`, which already uses `OrchestratorError`).

### 3.2 Target Alias Resolution

Whenever the user specifies an implementer (or reviewer/auditor) via CLI flags or natural language mediated by the Conductor, the engine resolves aliases through one pure function `resolve_backend_target(spec, *, drafter, reviewer)` before any work starts:

| User input (case-insensitive) | Resolves to |
|---|---|
| *(omitted / empty)* for Implement | `drafter` (the agent that wrote the plan) |
| `drafter`, `author`, `planner` | `drafter` |
| `reviewer` | Recorded plan reviewer from `<history_dir>/review-state.json`, else configured `countersign.reviewer` |
| `claude`, `claude-code`, `anthropic` | `claude` |
| `gemini`, `google`, `antigravity`, `agy` | `gemini` |
| `glm`, `zcode`, `z.ai`, `zai` | `glm` |

Unknown values fail fast with a clear error listing accepted models, companies, and roles.

### 3.3 Auditor Selection & Hard No-Self-Audit Invariant

Who audits is derived strictly from **who implemented** (read from `<history_dir>/impl-state.json` when present, or explicit `--implementer`):

1. If `implementer == drafter` (e.g., Claude implemented):
   - Default `auditor` = **the Reviewer** (recorded plan reviewer from `review-state.json`, else `countersign.reviewer`, which defaults to `gemini`).
   - Edge case: if the plan was never reviewed with a second model or the recorded reviewer shares a model family with `implementer`, fall back to the first non-matching configured/available backend (`gemini` for `claude`; `claude` for `gemini`/`glm`) and log why.
2. If `implementer != drafter` (e.g., Gemini or GLM implemented):
   - Default `auditor` = **`drafter`** (`claude` under Claude Code host).
3. **Hard invariant (`same_model_family(implementer, auditor)`):**
   - Today (`scripts/countersign_loop.py:2102`, `:3629`), a matching implementer and verify-reviewer only logs a warning and continues.
   - Under this plan, **the engine refuses up front** with outcome `invalid-role-pairing` (`EXIT_ERROR`) whenever `same_model_family(implementer, auditor)` is true — whether derived from config or passed via explicit `--auditor` / `--verify-reviewer`. The implementer can never audit its own work.

## 4. Stage Independence (Opt-In Pipeline)

```mermaid
flowchart LR
    Plan["Plan / Intent Doc (authored by Drafter)"]
    Plan -->|"Only if user requests review (/countersign or explicit request)"| Review["Stage 1: Review (Conductor checks in every round)"]
    Plan -->|"Only if user requests implement"| Impl["Stage 2: Implement (default: Drafter; else named model/company/role)"]
    Review -.->|"User may then request implement (or Conductor proceeds if user requested both)"| Impl
    Impl -.->|"Only if user requests audit"| Audit["Stage 3: Audit (Auditor != Implementer)"]
    Audit --> Report["A. Report findings (read-only)"]
    Report --> Delib["B. Deliberate to fix consensus"]
    Delib --> Fix["C. Auditor applies agreed fix"]
    Fix --> Check["D. Implementer checks fix & learns"]
```

- **No silent chaining:**
  - Asking for a **review** ends with the reviewed plan (no code edited, no audit run).
  - Asking for **implementation** implements the plan (or intent doc) and stops with uncommitted changes (or worktree changes for non-drafter implementers) — no automatic audit or commit unless the user also asked for an audit.
  - Asking for an **audit** runs the audit on the current implementation (working tree or isolated implementer worktree) against the plan/intent doc.
- **Explicit combined requests:** If the user explicitly asks for multiple stages in one turn (e.g., *"review this plan and then have Gemini implement it"*), the Conductor runs Review first (still checking in after each round) and, once review concludes (by consensus or Conductor early stop), proceeds to the explicitly requested Implement stage.
- **Skill routing update (`skills/countersign/SKILL.md` and `commands/countersign.md`):**
  - Update the default skill flow so it no longer auto-triggers Review or Audit when the user only requested one stage. Each stage maps cleanly to what the user actually asked for.

## 5. Stage 1 — Review with Per-Round Conductor Check-In

### 5.1 Why Stepped Execution

Currently `run_loop()` (`scripts/countersign_loop.py:1263`) runs rounds `1..max_iterations` inside a single headless process, so the invoking Claude Code session cannot inspect progress until the loop terminates. To let the **Conductor** genuinely inspect every round, communicate with the user mid-review, and stop early when feedback turns into nitpicking, the engine gains a **round-stepped mode** (`--step`, used by default by the skill/command; `--auto-loop` preserves unattended multi-round execution).

### 5.2 Stepped State Machine

State is persisted in `<history_dir>/review-state.json` (plan path, drafter, reviewer, current round number, reviewer session ID, drafter session ID, round history summaries, terminal status).

1. **Start Review (`--stage review --step`):**
   - Runs **Review Round 1** (single reviewer call, read-only).
   - Outcomes:
     - Zero blocking and zero minor objections, no open questions → `consensus` (terminal; cleans up Gemini `ReviewWorkspace`).
     - Unanswered `open_questions` → `blocked-on-human` (Conductor collects answers from user in chat, resumes with `--decisions`).
     - Any objections (blocking or minor) → persists `review-iter-01.json` and `review-state.json`, keeps Gemini `ReviewWorkspace` alive (existing `GeminiReviewer.finish` retention rule at `countersign_loop.py:2973`), and exits with **`EXIT_AWAITING_CONDUCTOR` (new exit code `7`)** and `outcome: "awaiting-conductor"`.
2. **Conductor Check-In (in the invoking interactive session):**
   - The JSON report carries a compact `conductor_brief`:
     - `round`, `max_iterations`, `reviewer`, `verdict_summary`,
     - `blocking` and `minor` objections (point + suggestion),
     - `strengths` and `fyi_notes`,
     - `delta_vs_prior` (for rounds `>= 2`: counts of blocking/minor in previous vs. current round, plus previous round's summary so stagnation/nit-drift is immediately visible).
   - The Conductor evaluates whether the review is **productive** or **digressing to nitpicking**:
     - **Productive (continue):** catches architectural/design flaws, security/data-loss/concurrency risks, missing failure modes, broken contracts, unverified repository assumptions, missing critical test coverage, or project `agent-review-rules.md` violations.
     - **Nitpicking / diminishing returns (end early):** prose/style/formatting preferences, naming bikeshedding, hypothetical out-of-scope concerns, re-litigating settled decisions, or low-value polish after substantive concerns are resolved.
     - **Rule guardrail:** If an objection explicitly cites a hard invariant from `agent-review-rules.md`, the Conductor must not silently wave it away as a nit — it either continues to fix it or explicitly names the rule to the user when explaining its decision.
3. **Mandatory User-Facing Decision Report (every round):**
   - **If continuing:** The Conductor sends a concise update to the user explaining *why* it is continuing — specifically forwarding the valuable issues the reviewer caught — then invokes:
     ```bash
     python3 scripts/countersign_loop.py "<plan>" --stage review --step --continue-review ...
     ```
     The engine runs **Revise k** (applying round `k`'s objections using the persisted/forked drafter session, snapshotting `plan-v{k}.md`), then runs **Review k+1** (resuming the chained reviewer session), and returns `consensus` / `blocked-on-human` / `awaiting-conductor` (or `no-consensus` if `k+1 == max_iterations` and objections remain).
   - **If ending early:** The Conductor invokes:
     ```bash
     python3 scripts/countersign_loop.py "<plan>" --stage review --end-review \
       --conductor-reason "<1-sentence rationale>" \
       --conductor-nit "<short nit category 1>" \
       --conductor-nit "<short nit category 2>"
     ```
     The engine records `outcome: "conductor-ended"` in `review-state.json` and `run-summary.json`, leaves the current plan version untouched (not rewriting it for nits), and removes the temporary Gemini `ReviewWorkspace`. The Conductor then tells the user briefly why it ended early, with a **very short bullet list** of the nit types that were being picked (e.g., 2–4 short bullets).
   - If the user had also requested implementation in the same workflow, the Conductor may now move straight into Stage 2 (Implement); otherwise it stops and presents the finalized plan.

### 5.3 Preserving Session Chaining Across Steps

- Reviewer chaining already works across invocations via `recorded_reviewer_session()` (`scripts/countersign_loop.py:1241`).
- Drafter chaining across stepped invocations is added by persisting `drafter_session_id` (and `drafter_backend`) in `review-state.json`: round 1's revise runs the existing measured fork policy once (`decide_fork_vs_fresh`), saves the resulting forked/fresh session ID, and subsequent `--continue-review` calls resume that session instead of re-forking.
- On `conductor-ended`, `GeminiReviewer.finish` treats `"conductor-ended"` as terminal alongside `"consensus"` and `"verify-clean"`, deleting `~/.countersign/wt/<key>/` cleanly.

## 6. Stage 2 — Role-Routed Implementation (including `--implementer gemini`)

### 6.1 Routing & Persisted Provenance

- Invoked only on explicit request (`--stage implement`, or `--implement` when combined with review).
- Target resolution uses `resolve_backend_target()` (§3.2):
  - Unspecified → `drafter` (`claude` by default).
  - Named model / company / role (`gemini`, `google`, `antigravity`, `reviewer`, `glm`, `z.ai`, etc.) → resolved canonical backend.
- Every implementation run writes `<history_dir>/impl-state.json`:
  ```json
  {
    "implementer": "gemini",
    "drafter": "claude",
    "plan_reviewer": "gemini",
    "model_served": "gemini-4-neon-high",
    "session_id": "<conversation or session id>",
    "mode": "worktree | working-tree",
    "repos": [
      {"repo": "/abs/repo", "branch": "feat/...", "worktree": "/abs/wt", "base": "<sha>"}
    ],
    "plan_sha256": "<sha>",
    "checks": [],
    "outcome": "done",
    "finished_at": "2026-12-08T..."
  }
  ```
- This provenance file is the **single source of truth** when the user later asks for an audit: Stage 3 reads `impl-state.json` to know who implemented, where the diff lives, and which session to resume for deliberation and post-fix learning.
- **Interactive drafter implementation:** When the Conductor itself (interactive Claude Code) implements directly on a feature branch (rather than calling headless `--stage implement`), the skill calls a tiny engine helper `--record-implement --implementer claude` (zero model spend) so `impl-state.json` is recorded consistently for a later audit.

### 6.2 Implementer Backends

1. **`claude` (Drafter default):**
   - Interactive session edits directly on a feature branch (never `main`/`master`), OR headless `countersign_loop.py --stage implement --implementer claude` runs `call_claude(..., permission_mode="acceptEdits")` per target repo (existing behavior at `countersign_loop.py:1610`), leaving changes uncommitted and recording `impl-state.json`.
2. **`glm` (existing delegate path):**
   - Uses `delegate_implement()` (`scripts/countersign_loop.py:2488`) in isolated worktrees via `scripts/delegate.py`, and mirrors the result into `impl-state.json`.
3. **`gemini` (NEW — Phase 2 of `docs/plans/gemini-reviewer.md`):**
   - Runs unmodified `agy -p` in an **isolated git worktree** per target repo (`~/.countersign/wt/impl-<run-id>/<repo-name>`, branch `agy/<run-id>`, leaving the caller's tree untouched until applied).
   - **Write-scoped PreToolUse guard (`scripts/agy_workspace_guard.py`, or mode-parameterized `scripts/agy_readonly_guard.py`):**
     - Extends the proven allowlist architecture from `scripts/agy_readonly_guard.py`:
       - **Read-only mode (`--mode readonly`):** existing `READONLY_TOOLS` allowlist.
       - **Write-scoped mode (`--mode write`):** `READONLY_TOOLS` + workspace file-edit tools (`write_file`, `write_to_file`, `edit_file`, `replace_file_content`, `multi_replace_file_content`, `delete_file` — exact names verified against `agy 1.5.25` in Step 0).
       - **Strict containment:** every path argument resolves via `os.path.realpath` inside the worktree roots; explicitly denies `.git/`, `.agents/hooks.json`, `.gemini/`, `.env*`, and key/secret paths.
       - **No arbitrary shell by default:** `run_command` stays denied inside `agy` by default; the engine runs caller-supplied `--check "<cmd>"` commands in the worktree after Gemini finishes (the `delegate.py` pattern). Never `--dangerously-skip-permissions`.
   - **Per-call settings:** `useG1Credits: False`, `allowNonWorkspaceAccess: False`, plus the verified headless write mode (`agentMode` / `toolPermission` confirmed in Step 0 §11). Auth-switch env vars (`GEMINI_API_KEY`, `AGY_ADC_AUTH`, `AGY_LLM_GATEWAY_*`) remain stripped via `agy_client.env_drop()`.
   - **Owner checkout snapshot:** Before/after snapshot on the owner's checkout still asserts the owner's tree was never modified.
   - **Worktree lifecycle:**
     - Changes stay in the worktree after `--stage implement --implementer gemini` finishes (with diffstat, check results, `model_served`, and quota spent reported in JSON).
     - Applying to the caller's tree happens via `--apply-impl` (explicit user/Conductor action, refusing overlapping uncommitted changes and `main`/`master`) or after a clean Audit if the user requests an audit first.
     - Rate-limit/interruption saves the `conversation_id` in `impl-state.json` so re-running resumes the same `agy` session instead of starting over.

## 7. Stage 3 — Deliberative Audit (Report → Deliberate → Auditor Fixes → Implementer Checks & Learns)

Invoked **only** when the user explicitly requests an audit (`--stage audit`, with `--verify` retained as a backwards-compatible flag alias).

```mermaid
sequenceDiagram
    participant U as User
    participant C as Conductor
    participant A as Auditor (≠ Implementer)
    participant I as Implementer

    U->>C: Request audit
    C->>A: Phase A: Audit diff vs plan (READ-ONLY)
    A-->>C: Structured findings (file:line, severity, suggestions)
    C->>U: Forward findings summary (non-blocking unless significant/product issue)

    alt Zero blocking findings
        C->>U: Auto-commit (branch-guarded) & report audit clean
    else Blocking findings exist
        loop Phase B: Deliberation (Conductor checks in each round)
            C->>I: Share findings; ask for agree / dispute / refinement
            I-->>C: Structured response (agreements, disputes, refinements)
            opt Disputes or refinements exist
                C->>A: Share implementer response (chained session)
                A-->>C: Revised findings / agreed fix spec
            end
            C->>U: Brief status update (pause ONLY on product decisions / major findings / deadlock)
        end

        Note over C,A: Fix consensus reached (proceed automatically)
        C->>A: Phase C: Apply agreed fix ONLY (isolated worktree / write guard)
        A-->>C: audit-fix-vN.patch + fix summary

        C->>I: Phase D: Check audit-fix-vN.patch (READ-ONLY, resumed session)
        I-->>C: {verdict: agree|disagree, disagreements[], lessons_learned[]}

        alt Implementer agrees
            C->>U: Auto-commit (branch-guarded); report fix + implementer's lessons learned
        else Implementer disagrees
            C->>U: Escalate disagreement to user (no overwrite / no commit)
        end
    end
```

### 7.1 Phase A — Read-Only Audit & Reporting Findings First

- Engine resolves `implementer` (from `impl-state.json` or `--implementer`) and `auditor` (§3.3), enforcing **`not same_model_family(implementer, auditor)`**.
- Collects the diff:
  - If `impl-state.json` points to isolated worktree(s) (`gemini` / `glm`), diffs each worktree (`base..working tree`, including untracked files via `git add -N`).
  - Otherwise diffs the linked repo(s) (`merge-base(HEAD, default_branch)..working tree`, excluding `.countersign/` artifacts).
- Runs **Auditor in read-only mode** (`claude --permission-mode plan`, `agy` with `readonly` guard + locked checkout, or `zcode --mode plan`) with the plan/intent doc as rubric.
- Outputs structured findings (`audit-findings-v{n}.json`) using the existing `Verdict` schema (requiring `file:line` citations).
- **Branches:**
  - Zero blocking findings and zero `open_questions` → applies any isolated worktree diff, **auto-commits** each touched repo through the branch-guarded commit gate (unless `--no-commit`), and exits with `outcome: "audit-clean"`.
  - Unanswered `open_questions` → `outcome: "blocked-on-human"`.
  - Blocking findings present → persists `audit-state.json` (`phase: "findings-reported"`) and exits with `outcome: "audit-findings"`. The **Conductor forwards a concise summary of the findings to the user (non-blocking)** and immediately proceeds to Phase B unless a finding is a significant architectural/risk issue or product decision that the Conductor deems worth pausing to confirm with the user.

### 7.2 Phase B — Deliberation to Fix Consensus

- Invoked after findings are reported (`--stage audit --audit-phase deliberate`), stepped per round so the Conductor oversees deliberation too:
  1. **Implementer responds** (read-only, resuming `impl-state.json`'s `session_id` when available, else forked/fresh):
     ```json
     {
       "findings": [
         {
           "id": "F1",
           "stance": "agree" | "dispute" | "refine",
           "rationale": "why this is valid, invalid, or needs adjustment",
           "proposed_fix": "concrete agreed/refined fix (required for agree/refine)"
         }
       ],
       "open_questions": [],
       "summary": "short overview"
     }
     ```
  2. If every blocking finding is `agree` with no conflicts → **Fix Consensus** is reached immediately (`audit-fix-plan.json` written, `outcome: "fix-consensus"`).
  3. If any finding is `dispute` or `refine` → **Auditor responds** (chained audit session, read-only), either accepting the refinement, withdrawing a false positive, or maintaining the finding with rebuttal.
  4. **Conductor check-in (non-blocking by default):**
     - Same productivity vs. nitpicking judgment applies to deliberation rounds (capped by `--max-deliberation-rounds`, default `3`).
     - If Auditor and Implementer converge → `outcome: "fix-consensus"`; Conductor forwards a brief summary of the agreed fix plan to the user and proceeds directly to Phase C without blocking for user approval (pausing only if the Conductor flags a significant finding or product decision).
     - If they deadlock after the cap or hit a product question → `outcome: "audit-deadlock"` / `"blocked-on-human"`, Conductor escalates to the user.

### 7.3 Phase C — Auditor Applies the Agreed Fix

- Runs **only** once `audit-fix-plan.json` has reached consensus (`--stage audit --audit-phase apply-fix`).
- **Workspace safety (no unreviewed mutation of the owner's tree before Phase D):**
  - **When Implementer used an isolated worktree (`gemini` or `glm`):**
    - Snapshot the worktree pre-fix state (e.g., temporary ref/commit `countersign/pre-audit-fix-{n}` inside the worktree branch) so the auditor's exact patch is recoverable and cleanly revertible if disputed.
    - **Claude (Auditor)** runs `call_claude(..., cwd=worktree, permission_mode="acceptEdits")` with a strict prompt: apply **only** `audit-fix-plan.json`, do not commit/push, summarize exact changes.
    - Engine captures `audit-fix-v{n}.patch` (`git diff pre-fix..working tree`).
  - **When Implementer edited the owner's working tree (`claude`):**
    - Engine creates a temporary audit-fix worktree initialized to `HEAD` plus the owner's current uncommitted diff (`~/.countersign/wt/audit-fix-<key>/`), snapshots pre-fix state, and runs **Gemini (Auditor)** there under the write-scoped guard (§6.2) — or **GLM** via `delegate.py` — to apply **only** `audit-fix-plan.json`.
    - Engine captures `audit-fix-v{n}.patch`. The owner's working tree is **still untouched** until Phase D succeeds!
- Engine runs configured `--check` commands in the fix worktree and records results.

### 7.4 Phase D — Implementer Checks the Audit Fix & Learns

- Invoked immediately after Phase C (or stepped via `--stage audit --audit-phase verify-fix`):
- **Implementer** runs in **read-only mode** (resuming `impl-state.json`'s `session_id` whenever available, so the learning genuinely lands in the implementer's active context!) and receives:
  - The agreed `audit-fix-plan.json`,
  - The exact diff `audit-fix-v{n}.patch`,
  - The auditor's fix summary and check results.
- Implementer returns structured JSON:
  ```json
  {
    "verdict": "agree" | "disagree",
    "matches_fix_plan": true,
    "agreements": ["concrete confirmation of each fix"],
    "disagreements": [
      {
        "point": "what is wrong or unexpected in the auditor's fix (cite file:line)",
        "reason": "why it breaks intent or introduces a regression",
        "suggested_resolution": "how to resolve it"
      }
    ],
    "lessons_learned": [
      "What the defect was, why the fix works, and what pattern/check to apply in future work"
    ],
    "summary": "2-3 sentence wrap-up"
  }
  ```
- **Outcomes:**
  - **`verdict == "agree"`:**
    - Persist `lessons_learned` to `<history_dir>/audit-lessons.json` and include them in the JSON report so the Conductor relays them to the user.
    - Apply the verified patch/worktree diff into the owner's feature-branch checkout (refusing `main`/`master` and conflicting parallel edits).
    - **Auto-commit gate (default on clean audit):** Unless `--no-commit` is passed, the engine automatically commits each touched repo on its feature branch (refusing `main`/`master`, as the user's git identity with no agent attribution, carrying minor notes and the `countersign: verified` trailer). Git push is never automated.
    - Outcome = `audit-verified` (clean up temporary worktrees).
  - **`verdict == "disagree"`:**
    - Do **not** apply the fix patch to the owner's working tree (and if applied in an isolated implementer worktree, keep the pre-fix snapshot ref so rollback is trivial).
    - Persist disagreements in `audit-state.json` and return `outcome: "audit-fix-disputed"` (`EXIT_AUDIT_DISPUTED = 8`).
    - Conductor presents the implementer's objections to the user, who can either trigger one more targeted deliberation + re-fix round or resolve in-chat.

## 8. Host Abstraction & Future Antigravity CLI Portability

Primary host is **Claude Code**, but the engine avoids hardcoding Claude as drafter:

1. **Role-parameterized CLI & config:**
   - `--drafter claude|gemini|glm` (default `claude`; config `countersign.drafter`).
   - Default `reviewer` = `"gemini"` if `drafter == "claude"` else `"claude"` (overridable by `--reviewer` / `countersign.reviewer`).
   - All prompts and dispatchers accept `(role, backend)` rather than assuming `"drafter == claude"`.
2. **Backend adapter symmetry:**
   - Every backend (`claude`, `gemini`, `glm`) exposes uniform capabilities through a small adapter dispatch table:
     - `call_readonly(prompt, *, cwd, session_id, schema, attach)`
     - `call_edit(prompt, *, worktree, session_id, checks)`
   - Claude-specific transcript forking (`--fork-invocation-nonce`, `locate_invocation_transcript`) activates only when `drafter == "claude"`; when `drafter == "gemini"`, session chaining uses `agy --conversation <id>`.
3. **Future Antigravity CLI entry point (out of scope for this pass, enabled by this design):**
   - Adding `.agents/skills/countersign/SKILL.md` for `agy` later simply invokes `countersign_loop.py --drafter gemini --reviewer claude --step ...` using the exact same JSON stdout contract and exit codes.

## 9. State Files, CLI Interface & Exit Codes

### 9.1 Persisted State under `<plan-dir>/.countersign/<plan-stem>-history/`

| File | Purpose |
|---|---|
| `review-state.json` | Stepped review state: `drafter`, `reviewer`, `round`, `drafter_session_id`, `reviewer_session_id`, `status` (`in-progress` / `consensus` / `conductor-ended` / `no-consensus`), conductor rationale + nit bullets. |
| `review-iter-NN.json` | Existing per-round review verdicts (unchanged schema). |
| `plan-vNN.md` | Existing per-round plan snapshots (unchanged). |
| `impl-state.json` | Implementation provenance: `implementer`, `model_served`, `session_id`, `mode`, `repos[]` (branch, worktree, base SHA), `checks`, `outcome`. |
| `audit-state.json` | Audit state machine: `implementer`, `auditor`, `phase`, `auditor_session_id`, `implementer_session_id`, round counters, pre-fix snapshot refs. |
| `audit-findings-vNN.json` | Phase A structured audit findings. |
| `audit-deliberation-vNN.json` | Phase B implementer responses & auditor rebuttals. |
| `audit-fix-plan.json` | Phase B consensus fix specification handed to the auditor. |
| `audit-fix-vNN.patch` | Phase C exact git diff produced by the auditor. |
| `audit-lessons.json` | Phase D implementer check verdict + `lessons_learned[]`. |

### 9.2 CLI Flags (Backwards-Compatible)

- `--stage review|implement|audit` (default: `review`, or `audit` when legacy `--verify` is passed).
- `--step` (single-round review / phased audit returning control to the Conductor) vs. `--auto-loop` (unattended multi-round review).
- `--continue-review` (apply pending round's revision and run the next review round).
- `--end-review` + `--conductor-reason <text>` + repeatable `--conductor-nit <text>` (finalize review early and clean up workspace).
- `--drafter <model|company>` (default `claude`).
- `--reviewer <model|company>` (default `gemini` when drafter is `claude`, else `claude`).
- `--implementer <model|company|role>` (default `drafter`; supports `reviewer`, `gemini`, `google`, `antigravity`, `agy`, `glm`, `zcode`, `z.ai`, `claude`, `anthropic`).
- `--record-implement` (zero-spend helper recording an interactive Conductor implementation in `impl-state.json`).
- `--apply-impl` (apply an isolated-worktree implementation into the caller's checkout uncommitted).
- `--auditor <model|company|role>` (alias `--verify-reviewer`; default derived from `impl-state.json`; hard-refuses `same_model_family(implementer, auditor)`).
- `--audit-phase report|deliberate|apply-fix|verify-fix` (lets Conductor step cleanly through Phases A–D; default advances from the current persisted phase).
- `--max-deliberation-rounds N` (default `3`).
- `--no-commit` (opt-out flag; by default, `audit-clean` and `audit-verified` auto-commit each touched repo through the branch-guarded commit gate, never pushing).

### 9.3 Exit Codes

| Code | Constant | Meaning |
|---|---|---|
| `0` | `EXIT_CONSENSUS` | Terminal success (`consensus`, `conductor-ended`, `implement-done`, `audit-clean`, `audit-verified`). |
| `2` | `EXIT_ERROR` | Error, `invalid-role-pairing`, `rate-limited`, `locked`, `plan-mismatch`, `revise-truncated`. |
| `3` | `EXIT_NO_CONSENSUS` | Plan review reached `--max-iterations` without consensus. |
| `4` | `EXIT_BLOCKED_ON_HUMAN` | Unanswered product/direction `open_questions`. |
| `5` | `EXIT_BLOCKED_ON_BRANCH` | Target repo sits on `main`/`master`. |
| `6` | `EXIT_VERIFY_NO_CONSENSUS` | Audit deliberation deadlocked (`audit-deadlock`). |
| `7` | `EXIT_AWAITING_CONDUCTOR` | Review round finished (`awaiting-conductor`) or audit phase checkpoint (`audit-findings`, `fix-consensus`, `audit-fix-applied`). |
| `8` | `EXIT_AUDIT_DISPUTED` | Implementer disagreed with the auditor's applied fix (`audit-fix-disputed`). |

## 10. Changes by File

| File | Planned Changes |
|---|---|
| `scripts/agy_readonly_guard.py` | Add `--mode readonly|write` (default `readonly` for backwards compatibility). In `write` mode, allow workspace file-edit tools confined via `realpath` to worktree roots while explicitly blocking `.git/`, `.agents/`, `.gemini/`, `.env*`, and `run_command`. |
| `scripts/agy_client.py` | Factor shared `AgyWorktree` / `GeminiImplementer` alongside `ReviewWorkspace`; support write-scoped guard installation, headless write settings (per Step 0), `apply`/`clean`/`snapshot` helpers, and structured output schemas for deliberation and implementer-fix-check. |
| `scripts/countersign_loop.py` | Add role target alias resolver (`resolve_backend_target`), hard no-self-audit check, `--drafter` parameterization, `--stage review|implement|audit`, stepped review (`--step`, `--continue-review`, `--end-review`, `review-state.json`, `drafter_session` persistence), `--implementer gemini` + `impl-state.json` + `--record-implement` + `--apply-impl`, and 4-phase deliberative audit (`audit-state.json`, Phases A–D, `audit-lessons.json`). |
| `commands/countersign.md` | Document opt-in plan review with Conductor per-round check-in protocol (exact reporting rules for continuing vs. ending early with short nit bullets), updated backend defaults (Gemini via `agy`), and explicit opt-in triggers for implementation and audit. |
| `skills/countersign/SKILL.md` | Restructure around the 3 opt-in stages (never auto-review, never auto-implement, never auto-audit), target parsing (default drafter vs. named model/company/role), Conductor check-in rubric, and deliberative audit mediation (report findings first → deliberate → auditor fixes → surface implementer agreement & lessons learned). |
| `README.md` & `.claude-plugin/plugin.json` | Update architecture diagram, role table, opt-in stage rules, Gemini implementer docs, Conductor check-in docs, and deliberative audit workflow; bump version to `0.13.0` (after `0.12.0` Gemini reviewer). |
| `tests/` | Add unit & zero-spend E2E suites (see §12). |

## 11. Step 0 Measurements & Open Decisions Before Coding

### 11.1 Mandatory `agy 1.5.25` Measurements (Zero/Minimal Quota, Throwaway Repo)

Mirroring `docs/plans/gemini-reviewer.md` §11, verify these three concrete CLI behaviors on the installed `agy` binary before implementing Gemini write mode:

1. **Headless write settings:** Measure which `--mode` + `--settings` combination (`agentMode` + `toolPermission`, without `--dangerously-skip-permissions`) allows workspace file-edit tools (`write_file`/`edit_file`) to execute headlessly while `PreToolUse` hook still fires on every call.
2. **Exact edit tool names:** Confirm the exact names `agy` sends in `PreToolUse` `toolCall.name` (both legacy and current names, e.g., `write_file` vs `write_to_file`, `edit_file` vs `replace_file_content`, `multi_replace_file_content`) and verify path parameter keys (`Path`, `TargetFile`, etc.) match `PATH_KEY_MARKERS` in `agy_readonly_guard.py`.
3. **Structured output during edit turns:** Verify whether `--json-schema` (`finish` tool) composes cleanly with file edits in a single `agy -p` turn, or whether edit calls should omit `--json-schema` and parse the final summary text (while using `--json-schema` on read-only review/audit/deliberation/check turns).

### 11.2 Resolved Decisions

1. **Auto-commit after a clean audit.** Once an audit finishes cleanly (`audit-clean` or `audit-verified`), the engine applies any isolated worktree diff and automatically commits each touched repo on its feature branch (refusing `main`/`master`, user git identity, `countersign: verified` trailer, never pushing). `--no-commit` opts out when desired.
2. **Non-blocking audit progression.** Because the design is already approved before implementation, the audit runs Phases A → B → C → D without mandatory human approval gates between phases. The Conductor still forwards findings and status updates to the user, and pauses/escalates **only** when there are significant findings, product/direction decisions (`open_questions`), or unresolved disputes/deadlocks that the Conductor deems worth user attention.

## 12. Testing Plan (Zero Model Spend)

All automated tests run against stub CLIs (`stub_claude.py`, `stub_agy.py`, `stub_zcode.py`) and real local git repositories:

### Unit Tests
- **Role & alias resolution (`test_role_routing.py`):**
  - Default implementer = drafter (`claude` under Claude host; `gemini` under `agy` host).
  - Model, company, and role aliases (`google`, `antigravity`, `agy`, `z.ai`, `anthropic`, `reviewer`, `drafter`) resolve deterministically; `reviewer` resolves from `review-state.json` before config fallback.
  - Hard no-self-audit enforcement: `(claude, claude)`, `(gemini, gemini)`, `(glm, glm)` all return `invalid-role-pairing` and invoke zero agents.
  - Auto auditor flip: `claude` impl → `gemini` (or `glm` if GLM reviewed); `gemini` impl → `claude`; `glm` impl → `claude`.
- **Write-scoped guard (`test_agy_hook.py` additions):**
  - `--mode readonly` remains unchanged (blocks all edit tools).
  - `--mode write` allows edit tools inside worktree; denies edits to `.git/`, `.agents/hooks.json`, `.gemini/`, `.env`, symlink escapes, paths outside worktree, and `run_command`.

### E2E Tests (`tests/run_pipeline_e2e.py`)
- **R1 — Stepped review + Conductor continues:** Round 1 returns blocking flaw → `EXIT_AWAITING_CONDUCTOR` with `conductor_brief`; `--continue-review` revises plan, chains both sessions, runs Round 2 → `consensus`; workspace cleaned up.
- **R2 — Stepped review + Conductor ends early:** Round 1 productive → continue; Round 2 returns nits → `--end-review --conductor-reason ... --conductor-nit ...` records `conductor-ended`, preserves plan without nit rewrites, cleans up Gemini workspace.
- **R3 — Opt-in isolation:** Review never edits code; Implement never runs audit; Audit refuses if no implementation diff exists.
- **I1 — Gemini implementer in isolated worktree:** `--stage implement --implementer gemini` (and `--implementer reviewer`) edits isolated worktree, runs `--check`, leaves owner checkout untouched, writes `impl-state.json`; `--apply-impl` lands diff uncommitted.
- **A1 — Deliberative audit (Gemini implemented → Claude audits & fixes → Gemini checks & learns):**
  - Phase A reports findings (`audit-findings`, worktree unmodified).
  - Phase B deliberates (1 dispute resolved to refined fix spec → `fix-consensus`).
  - Phase C Claude applies agreed fix in worktree → `audit-fix-v01.patch`.
  - Phase D Gemini resumes its impl session (read-only), agrees, returns `lessons_learned` → persisted in `audit-lessons.json`, worktree diff applied and auto-committed on feature branch (`countersign: verified` trailer), outcome `audit-verified`.
- **A2 — Deliberative audit (Claude implemented → Gemini audits & fixes → Claude checks & learns):**
  - Phase A Gemini reports findings (read-only).
  - Phase B consensus on fix plan.
  - Phase C Gemini applies agreed fix in isolated audit-fix worktree (owner tree still untouched!).
  - Phase D Claude checks `audit-fix-v01.patch`, agrees, records `lessons_learned` → patch applied and auto-committed on owner feature branch (`--no-commit` tested separately to leave uncommitted).
- **A3 — Implementer disagrees with audit fix:** Phase D returns `verdict: "disagree"` → `EXIT_AUDIT_DISPUTED`, owner checkout untouched, disagreements surfaced in report.
- **A4 — Self-audit refusal:** Passing `--auditor gemini` when `impl-state.json` records `implementer: "gemini"` (or `--auditor claude` when Claude implemented) fails immediately with `invalid-role-pairing`.
- **H1 — Future Antigravity host smoke test:** `--drafter gemini` flips default reviewer to `claude`, default implementer to `gemini`, and default auditor to `claude` with zero code changes.

## 13. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| **`agy` headless write behavior differs from assumptions** | Gated by Step 0 measurements (§11.1) before writing Gemini edit code; never falls back to `--dangerously-skip-permissions`. |
| **Stepped review loses drafter fork context between CLI calls** | Persist `drafter_session_id` in `review-state.json` after Round 1's measured fork decision and resume it on `--continue-review`. |
| **Conductor dismisses a real bug as a "nit"** | Conductor must explicitly list dismissed nit categories to the user in a short bullet list and is forbidden from dismissing `agent-review-rules.md` invariant violations silently; user can immediately tell the Conductor to run another round. |
| **Auditor's fix breaks implementer's intent or touches out-of-scope files** | Auditor applies fixes only in an isolated/snapshotted worktree against the explicit `audit-fix-plan.json`; Phase D implementer check gates applying the patch to the owner's checkout. |
| **Orphaned worktrees on early stop or crash** | `conductor-ended` and `audit-verified` clean up workspaces automatically; `impl-state.json` / `audit-state.json` record worktree paths so `--clean` or re-runs reclaim them cleanly. |
| **Backwards compatibility with existing scripts/tests** | Keep `--verify`, `--implement`, `--verify-reviewer`, and `--auto-loop` working so existing tests (`run_e2e.py`, `run_gemini_e2e.py`) stay green throughout migration. |
