# Plan: Codex as an equal provider, from any harness

**Status:** implemented on `feature/codex-backend` (0.14.0). Not yet verified with a signed-in Codex (§9.3). Written 2026-12-26 against `main`, including the `agy` 1.6.3 changes. Revised after review rounds 1 and 2. Code is referenced by function name, because line numbers go stale.

## 1. Goal

Countersign should work the same way whichever provider the user starts from and whichever others they have signed in to.

1. **Codex becomes a backend** with every power Claude and Gemini have: drafter, plan reviewer, implementer and auditor, including applying the agreed fix.
2. **Claude Code, Codex and Antigravity can each host a run.** Starting in Codex with Claude or Gemini as the second agent works the same as starting in Claude Code with Codex as the second agent.
3. **Only the providers a run uses need to be installed.** A Codex + Gemini user does not need Claude Code.

## 2. Decisions

**Final (owner, 2026-12-26):**

- Codex is not limited to particular roles. The choice of provider and the choice of role are independent.
- No provider is a built-in default reviewer. The engine's Claude and GLM fallbacks are removed.
- If the user names the reviewer, use it and never ask.
- With two providers hooked up in total, the host drafts and the other reviews, with no question. With three or more and none named, ask the user.
- Users with three or more providers can set a priority order. A lower entry is used only when the preferred reviewer has reached its usage limit (§7.2).
- "Hooked up" means installed and signed in, not just installed.
- The owner will not sign in to Codex on this machine. The support is for people who clone this open source repository, so the code and docs must not assume a maintainer account.
- An existing Codex adapter in another project is the reference. It is proven for sign-in, stdin prompts, schemas and model choice only.

**Defaults (confirmed by the owner):**

- Priority entries that are not hooked up are skipped, with a warning.
- A reviewer that was named explicitly (by flag or config) is never replaced on a usage limit.
- A replacement reviewer stays for the rest of that review. The auditor is not switched once it has reported findings.

## 3. Non-goals

- Any change to GLM's behaviour. It keeps its current roles and is not made a host. The standalone `delegate` skill is unchanged.
- Reading, copying or storing Codex credentials. Countersign runs the unmodified `codex` CLI with the user's own sign-in.
- Automatic failover for any reason other than a usage limit, or without a priority order the user set.
- Switching the drafter or the implementer on a usage limit.
- Forking the live host conversation from Codex or Antigravity (§6.5).
- Codex in isolated roles on Windows. Isolation depends on POSIX permissions; see §5.3.

## 4. What exists, and what is in the way

### 4.1 Reference adapter

An existing adapter in another project runs `codex exec` with these flags: the prompt on stdin, `--output-schema`, `-o <file>`, `--model`, `-c model_reasoning_effort=...`, `--ignore-user-config` and `--skip-git-repo-check`.

Its working use proves sign-in, stdin, schemas and model selection. It does not cover three things countersign needs, because the runner turns them off: resuming a session (it passes `--ephemeral`), reading a repository (`features.shell_tool=false`) and editing files (`--sandbox read-only`). Phase 0 checks how those three parse (§9.2). Whether they work needs the live check in §9.3.

### 4.2 Claude-as-host and three-provider assumptions in the engine

These were found by reading the code. Several of them already break a Gemini-hosted run, so they are fixed for every provider, not only Codex.

| # | Where | Problem |
|---|---|---|
| A | `main()`, `resolve_claude_cmd` | The Claude CLI is resolved on every run. Without it, every run except `--preflight` and `--dry-run` stops, even when no role uses Claude. |
| B | `preflight()` | Always runs live Claude probes and fails without Claude. It also ignores the drafter and the implementer. Replaced by §8.4. |
| C | `GeminiReviewer.call` | `schema or self.schema` means the drafter's `schema=None` still sends the verdict schema. A Gemini drafter is therefore asked for a review verdict instead of the revised plan. |
| D | `drafter()` | Ignores `mode` for Gemini. The legacy `--verify` fixer asks for edits but is given the read-only workspace. |
| E | `run_loop`, `run_verify` | Fork a discovered Claude session without checking that the drafter is Claude. The stepped review does check. |
| F | `run_loop`, `run_verify` | Drafter usage is always counted as `claude`. |
| G | `reviewer()`, `_call_backend_readonly`, `run_implement_stage`, `_auditor_apply_fix_in_worktree`, `review_verify_diff` | The final branch is a catch-all (GLM or Claude), so a new backend would silently run as the wrong provider. |
| H | `SKILL.md`, `commands/countersign.md` | Written for "the interactive Claude Code session". The full review procedure exists only in the Claude command file. |
| I | `ReviewWorkspace`, `WriteWorkspace` | Countersign's own files go in `<root>/countersign/`, the same path as the checkout of any repository named `countersign`. The Gemini reviewer then crashes with `PermissionError` before its first call (reproduced), so countersign cannot review itself. In the write workspace, the placed plan would land inside the checkout. |
| J | `main()` | `locate_invocation_transcript()` runs before the drafter is resolved. It can attach an unrelated Claude session to a Codex- or Gemini-hosted run, and `--record-implement` (`run_implement_stage`) then writes that session into `impl-state.json`. |
| K | `usage_by_agent` in `run_loop`, `run_verify` and the three stage functions | Hard-coded as `{"claude", "zcode", "gemini"}`. `accumulate()` in `run_loop` and `run_verify` indexes it directly, so a Codex call there would raise `KeyError: 'codex'`. `_accumulate` in `pipeline_stages.py` already uses `setdefault`. |
| L | `log_usage_estimate`, the startup log in `main()` | Name the three existing backends explicitly. |
| M | `--end-review` in `run_review_step`, the cleanup at the end of `run_audit_stage`, `main()`'s `finally` | Rebuild worktree paths as `ws.root / r.name`, which breaks once fix I renames a `countersign` checkout. They also finish and clean up only Gemini's workspace. |
| N | `main()` argument parser | `plan_file` is a required positional argument and `--preflight` is a plain switch. The new zero-spend commands (§7.4) and named preflight (§8.4) have no plan, so the parser must change without breaking existing calls such as `x --preflight` (`tests/run_gemini_e2e.py`, G12). |

The existing Gemini-host test (H1 in `tests/run_pipeline_e2e.py`) runs with `--dry-run`, which is why C went unnoticed.

## 5. Design: one capability interface

### 5.1 Adapter contract

Provider `if` chains are replaced by a table of adapters (`scripts/providers.py`). Each adapter supplies the following:

- `family`, `aliases`, `usage_key`, `max_rate_limit_retries`.
- `hooked_up(cli_override) -> HookStatus(installed, signed_in, reason)`: spends no model usage (§7.3).
- `prepare(docs, *, workspace) -> Prepared`: places or attaches the plan, brief and other documents the way this provider needs.
  - Gemini uses `place()` into its workspace.
  - Claude and GLM inline or attach them as they do today.
  - Codex places them in its workspace, written before the snapshot.

  The return value carries the attachment arguments and a provider-specific `workspace_note()`. Gemini's note keeps the current `agy`-specific wording. Codex's note says it may run read-only shell commands inside the checkout and must not change files. This replaces the direct `g.place(...)` calls in `countersign_loop.py` and `pipeline_stages.py`, and `GeminiReviewer.workspace_note()`.
- `read(prompt, *, cwd, session, prepared, schema, timeout, fork=False) -> AgentResult`: cannot change anything. Used for review, plan revision (which returns text), the audit report, deliberation and fix checks. Only Claude honours `fork`; the others ignore it, so callers stop branching on `fork_this`.
- `edit(prompt, *, repos, session, timeout) -> AgentResult`: may edit only the isolated copies it is given. The adapter declares how it handles several repositories:
  - Gemini and Codex run once at the `WriteWorkspace.root` that holds every repository's worktree.
  - Claude runs with each worktree as `cwd`, as today.
  - GLM keeps its `delegate.py` path.
- `finish(report, outcome)`: releases locks, removes worktrees and records provider fields in the report. It is called for every adapter that was used: in `main()`'s `finally`, by `--end-review`, by audit cleanup and on failover (fixes M).

Rules:

- An unknown backend raises `OrchestratorError`. There is no catch-all branch (fixes G).
- `schema=None` means no schema. Callers that want a verdict pass `VERDICT_SCHEMA` (fixes C).
- The adapter owns every provider difference: attachments, the session flag, strict schemas and the workspace note. Stages do not test for provider names.
- `usage_by_agent` is built from the adapter table, and `accumulate()` uses `setdefault`. `log_usage_estimate` and the startup log iterate over the adapters (fixes K and L).
- The Claude transcript is discovered only when the resolved drafter is `claude`. Otherwise no session is attached or recorded (fixes J and E).
- Drafter usage is counted under the drafter's own `usage_key` (fixes F).
- Existing Claude, Gemini and GLM command lines stay the same, except where §4.2 is being fixed. The current test suites guard this.

### 5.2 Legacy `--verify` fixer (row D)

When the drafter is not Claude, the `--verify` fix step uses `edit()` in a `WriteWorkspace`. The resulting diff goes back to the user's checkout through the same fix check and apply path as `_auditor_apply_fix_in_worktree`. A Claude drafter keeps its current in-place behaviour.

### 5.3 Workspaces

The provider-neutral parts of `ReviewWorkspace` and `WriteWorkspace` (worktrees, placing files, locking, snapshots) move out of `agy_client.py` into `scripts/workspaces.py`. The `agy` hook stays with `agy`.

- **Reserved names:** `OWN_DIR` (`countersign`) and `.agents`. A checkout whose name would collide gets a suffix, for example `countersign-repo`. The actual name of each worktree is stored in the workspace's state file. `--end-review` and audit cleanup read that stored name instead of rebuilding `ws.root / r.name` (fixes I and M).
- **Windows:** the `os.name == "nt"` refusal (both `ensure()` methods in `agy_client.py`) stays in `agy_client.py`, because it concerns the POSIX hook. `workspaces.py` relies on `chmod` to make the read workspace read-only, which does not protect anything on Windows. On Windows, `workspaces.py` therefore refuses isolated read and edit roles with a clear error. The README states that Gemini and Codex roles are POSIX-only for now.

### 5.4 Command line (row N)

- `plan_file` becomes optional (`nargs="?"`):
  - required for review, `--continue-review`, `--decisions`, `--verify`, implement and audit, with the current error message when it is missing;
  - not needed for `--preflight`, `--set-reviewer-priority` and `--set-reviewer`. If one is given to those, it is accepted and ignored. This keeps `x --preflight` (G12) and the command file's existing preflight call working.
- `--preflight` stays a plain switch.
- A new `--providers codex,gemini` (comma-separated, validated against the adapter table) names the providers to probe live. It is valid only with `--preflight`.
- Every existing flag keeps its meaning.

## 6. Codex adapter: `scripts/codex_client.py`

### 6.1 Command

```text
codex exec --json --sandbox <read-only|workspace-write> -C <workspace>
  --skip-git-repo-check --ignore-user-config --ignore-rules
  -c approval_policy="never" --web-search disabled
  [--model M] [--effort E]
  [--output-schema <tmp>/schema.json] -o <tmp>/reply.txt
  [resume <SESSION_ID>] -
```

- **The prompt always goes through stdin**, so there is no argument-length limit to work around.
- **No `--ephemeral`:** later rounds resume the saved session.
- **Flag order:** `-C` and `--sandbox` come before `resume`, as the docs require. Phase 0 checks the position of the other flags on a resumed call against the real CLI. Sessions are always resumed by ID, never with `--last`.
- **Never** `danger-full-access` or `--dangerously-bypass-approvals-and-sandbox`.
- **Model and effort:** `--ignore-user-config` keeps a user's MCP servers and settings out of the run, but it also drops their model choice. Model and effort are therefore countersign settings: `--codex-model` and `--codex-effort`, or `countersign.codex_model` and `codex_effort` in config. Unset means the Codex default.
- **Output files:** `<tmp>` is a per-call directory made with `tempfile.mkdtemp(prefix="countersign-codex-")`, outside `ws.root` and outside every worktree. The `codex` process writes `-o` itself, outside its tool sandbox, so neither the read-only `ws.root` nor the snapshot check (`lock()`, `_own_state()`) is affected. The directory is removed after the reply is read.
- **Environment:** the child process runs with these variables removed: `OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID`.
  - It uses the same `env_drop()` pattern as `agy_client.AUTH_SWITCH_ENV`. Without it, a key left in a developer's shell could silently move billing away from their own Codex sign-in.
  - Phase 0 confirms which variables `codex login status` and `codex exec` honour, and the list is set from that.
  - The hooked-up check runs with the same environment, so it agrees with real calls.
  - A user who wants to sign in with an API key does so with `codex login --with-api-key`, which the CLI stores itself. The README documents all of this.
- **Version:** `codex --version` is read once per run and recorded in the report. If its major or minor number differs from the measured version, the run logs a warning but still runs.

### 6.2 Phase 0 contingencies for `resume`

The rule is that sandboxing is never dropped to make `resume` work.

- If `codex exec resume` rejects `--sandbox` or `-C` in every position, or ignores them, Codex does not resume. Every round is a fresh session given the current plan, the context brief, the settled decisions and the previous round's objections (the same package as failover, §7.2). The report notes `codex_sessions: fresh`.
- If only `--output-schema` is rejected on `resume`, resumed rounds run without a schema and rely on `parse_verdict` and `--review-parse-retries`. If parsing still fails, that round falls back to a fresh session with the schema.
- If a resumed turn does not emit `thread.started`, the session ID that was passed in is kept.

### 6.3 Results

The adapter parses the JSON Lines stream: `thread.started` gives the session ID, `turn.completed` the token usage, and `turn.failed` and `error` the failure. The reply comes from the `-o` file. An exit code of 0 with no completed turn or no reply counts as a failure.

Failures map to the existing outcomes:

- signed out: tell the user to run `codex login`;
- usage limit: `rate_limited`;
- unknown session: start that round fresh and note it, as Gemini does;
- sandbox unavailable;
- unknown model;
- an error matching the host-sandbox signatures in §8.4: `host-sandbox-blocked`.

Unrecognised errors are reported as they are. Codex retries a rate-limited call at most once (`CODEX_MAX_RETRIES = 1`, matching `GEMINI_MAX_RETRIES`), and honours the reset time if it is under 60 s. After that it returns `rate_limited`, and §7.2 decides what happens next.

### 6.4 Schemas

Codex requires strict schemas. A helper adds `additionalProperties: false` to every object at call time. All four shared schemas already list every property as required. The shared schemas themselves do not change, so Gemini's requests do not change either. The strict copy is written to `<tmp>`.

### 6.5 Isolation and sessions

- **Read:** the locked checkout, the `read-only` sandbox and the snapshot check. A round that changed anything is void, as for Gemini.
- **Edit:** a detached worktree with the `workspace-write` sandbox and the network off. The user's checkout changes only on apply or commit.
- **Known limit:** the read-only sandbox prevents writes, but it should not be assumed to stop Codex reading files outside the workspace. This is documented. A Codex permissions profile could narrow it later.
- **Codex as host:** it gets a fresh drafter session plus the context brief. This is the path Claude already takes when the fork policy picks "fresh", so the only thing lost is the option of inheriting the whole chat.

## 7. Roles and defaults

Add backend `codex`, family `openai`, with aliases `codex`, `codex-cli`, `openai`, `gpt` and `chatgpt`. The rule that an implementer cannot audit its own family then applies unchanged.

**Drafter:** `--drafter`, then config, then `claude`. Each host's instructions always pass `--drafter <host>`, so the host is stated and never guessed from environment variables.

### 7.1 Reviewer

There is no built-in favourite. The engine uses the first of these that applies:

1. **`--reviewer` on the command line.** It is never questioned. If it differs from the reviewer in `review-state.json`, the review switches to it in a fresh session, and the switch is recorded.
2. **An in-progress `review-state.json`:** the recorded reviewer. This is what keeps `--continue-review` and `--decisions` resumes on the same reviewer, because the command file does not pass `--reviewer` again (`commands/countersign.md`, Step 5).
3. **`countersign.reviewer` in config.**
4. **`countersign.reviewer_priority` in config:** the highest entry that is hooked up and not in the host's own family (§7.2).
5. **The number of hooked-up providers,** leaving out the host's own family:
   - **One** (two in total): the roles are implied. The host drafts and the other reviews. Do not ask; just say so.
   - **Several** (three or more in total): ask the user (§7.4).
   - **None:** stop with `EXIT_ERROR` and outcome `no-provider`, listing each provider's check result and what could be installed or signed in to.

If both `countersign.reviewer` and `countersign.reviewer_priority` are set, the engine warns that the fixed reviewer takes precedence and the priority order is not used for reviews. It is still used for audits when the fixed reviewer is in the implementer's family (§7.5).

`review-state.json` gains these fields:

- `reviewer_source`: one of `explicit`, `config`, `priority` or `implied`;
- `exhausted_reviewers`: a list of `{name, at, reset_at}`;
- `reviewer_history`: each switch, with its reason.

Resumed and stepped rounds read these to decide whether failover is allowed and which entries are already spent.

| Host | Hooked up besides the host | Result |
|---|---|---|
| Claude Code | Gemini | Gemini |
| Claude Code | Codex | Codex |
| Claude Code | Gemini, Codex | Ask |
| Codex | Claude | Claude |
| Codex | Claude, Gemini | Ask |
| Antigravity | Claude, Codex | Ask |

### 7.2 Priority order and usage limits

```json
{"countersign": {"reviewer_priority": ["gemini", "codex", "glm"]}}
```

- Unknown names and duplicates are refused. Entries from the host's own family are skipped, so one list works from every host. Entries that are not hooked up are skipped with a warning that names them.
- **Only a usage limit moves to the next entry.** That means the adapter returned `rate_limited` after its own retries, so a brief per-minute limit does not cause a switch. Sign-in errors, timeouts, crashes and bad replies stop the run, as they do today.
- **Failover for reviews is allowed only when `reviewer_source` is `priority`.** A reviewer from `--reviewer` or `countersign.reviewer` is never replaced: on a limit, the run stops and the user decides. An `implied` reviewer has no list to fall back on, so it stops too.
- **What the replacement gets.** The failed round is re-run in a fresh session with the next entry that is not in `exhausted_reviewers`. It is given:
  - the current plan;
  - the context brief;
  - the settled decisions;
  - a new **prior objections** section. `build_review_prompt` gains a `prior_objections` argument, filled from `pending_objections` in `review-state.json` or, failing that, from the latest `review-iter-*.json`.

  The prompt is always rebuilt from scratch, so a JSON parse-retry prompt is never forwarded to the replacement. Session IDs are never shared between providers.
- **Counting.** A round that hit the limit does not count towards `--max-iterations`.
- **How long it lasts.** The replacement stays for the rest of that review and is recorded in `review-state.json` with the reason. The workspace of the provider that hit its limit is closed with `finish()`. A new plan starts again from the top of the list.
- **Reporting.** Every switch adds a warning to the report, which the host passes on to the user: who hit the limit, when it resets if known, and who took over.
- **All at their limit.** If every entry is at its limit, stop with `rate-limited` and the known reset times. State is saved, so a re-run continues. On that re-run, an entry whose `reset_at` has passed is removed from `exhausted_reviewers`.
- **Audit.**
  - Auditor failover is allowed only when all three of these hold:
    - `countersign.reviewer_priority` is configured;
    - the auditor is not pinned (§7.5);
    - the auditor has not yet reported findings.
  - It then moves to the next priority entry that is outside the implementer's family and not in `exhausted_auditors`.
  - This includes an auditor inherited from a plan reviewer chosen by priority or implied.
  - `audit-state.json` records `auditor_source`, `auditor_pinned`, `exhausted_auditors` and `auditor_history`, so a resumed audit applies the same rule.
  - Once an auditor has reported findings, it is not replaced, because it must deliberate on and fix its own findings. A limit after that stops the audit, and the audit resumes later with the same auditor.
- The drafter and implementer are never switched.

### 7.3 Hooked-up checks

"Hooked up" means the CLI is installed and signed in, checked without spending any model usage.

| Provider | Check |
|---|---|
| Claude | `claude auth status`. Signed in when the exit code is 0 and, if the output is JSON, `loggedIn` is true. Phase 1 pins the exact output format against the installed version. |
| Codex | `codex login status`, run with the §6.1 environment. Exit code 0 means signed in. |
| Gemini | `agy models` lists models (the existing gate). |
| GLM | Both a headless `zcode.cjs` bundle and `node` are found, and a credential is present: `~/.zcode/v2/credentials.json` or `provider_config.json`, or `zcode_api_key()` returns a key. The Electron `zcode` binary that `resolve_zcode_cmd` (`zcode_common.py`) falls back to cannot run headless, so it does not count. |

- **Paths.** Checks honour the explicit `--claude-cli`, `--codex-cli`, `--agy-cli` and `--zcode-cli` paths, and otherwise only `PATH`. This keeps the stub tests hermetic.
- **Timing.** The checks run concurrently, each with a 10 s timeout. One that errors or times out counts as not hooked up, and the reason is shown.
- **When.** They run only when a choice is needed, not when the reviewer is already known.
- **What they prove.** They show that credentials exist, not that quota remains. If the chosen provider then fails, the run stops with its error. The only exception is a usage limit with a priority order set (§7.2).
- **`--dry-run`** runs the same selection, since the checks are free. It reports the provider it would choose, or `needs-provider-choice`, so a dry run previews real behaviour.

### 7.4 Asking the user

The engine is headless, so it never prompts. Before any model call, it exits with:

- the constant `EXIT_NEEDS_PROVIDER_CHOICE = 9`, which follows the existing 0 and 2–8;
- outcome `needs-provider-choice`;
- these `RunReport` fields:
  - `provider_choice_role`: `"reviewer"` or `"auditor"`;
  - `provider_candidates`: a list of backend names;
  - `providers_checked`: for each provider, `{installed, signed_in, reason}`.

`RunReport` also gains `codex: {}`, mirroring `gemini` (version, session, sandbox, workspace).

The host asks the user, then re-runs with `--reviewer <choice>` or `--auditor <choice>`, according to `provider_choice_role`. The host must not choose for them. It may offer to save a priority order with the choice first, but saves it only if the user agrees.

Two new engine flags save these settings. Neither spends model usage or needs a plan file (§5.4):

- `--set-reviewer-priority a,b,c` validates the names, writes `~/.countersign/config.json`, and warns if `countersign.reviewer` would shadow the order.
- `--set-reviewer x` validates the name and writes it as the fixed reviewer, with the same shadowing warning.

This lets every host save the setting the same way, including a sandboxed Codex host (§8.3).

### 7.5 Auditor and implementer

**Auditor:** never in the implementer's family. The engine uses the first of these that applies:

1. `--auditor`, if given. Source `explicit`; pinned.
2. An in-progress `audit-state.json`: the recorded auditor, with its recorded source and pin.
3. Someone other than the host implemented: the host audits, as today. Source `host`; pinned, since it is the user's own session.
4. The host implemented: the plan's recorded reviewer audits, since the user already chose it. Source `inherited`. It is pinned if the reviewer's `reviewer_source` was `explicit` or `config`, and unpinned if it was `priority` or `implied`.
5. `countersign.reviewer`, if it is outside the implementer's family. Source `config`; pinned.
6. `countersign.reviewer_priority`, excluding the implementer's family. Source `priority`; unpinned.
7. Otherwise, the one / several / none rule of §7.1 step 5, with `provider_choice_role: "auditor"` when the user must be asked. Source `implied` (unpinned) or `explicit` once the user has answered.

A candidate from steps 2 to 6 that is in the implementer's family is skipped, and the next step applies.

**Implementer:** the drafter by default, or whichever provider is named. A headless Codex implementer uses an isolated worktree, like Gemini. A host may still implement in chat and record it with `--record-implement --implementer <host>`.

## 8. Hosts

### 8.1 One set of instructions

The full procedure moves into `skills/countersign/SKILL.md`, written for "the host". It opens with a short table giving, for each host:

- the `--drafter` value;
- how to run a long command, and, for Codex, how to request approval to run outside the sandbox;
- how to ask the user, covering `needs-provider-choice` for both roles and saving with `--set-reviewer-priority`.

`commands/countersign.md` becomes a thin Claude Code entry point to the skill. When no plugin variable is set, the engine path is resolved relative to the skill, as today. Only Claude Code passes the nonce and fork flags.

### 8.2 Installing

- **Codex:** its docs say it reads `.claude-plugin/marketplace.json` for compatibility and supports a `plugin.json` at the root or in `.codex-plugin/`. Try the existing files first, and add a Codex manifest only if needed.
- **Antigravity:** `agy plugin validate .` rejects the repository today. It wants a `plugin.json` at the root, in `.antigravity-plugin/` or in `.gemini-plugin/`, and it says `agy plugin install` converts Claude Code plugins. A root `plugin.json` might serve both Antigravity and Codex; test that first.
- **Claude Code compatibility:** any new root or vendor manifest is tested in the same throwaway container: install the plugin in Claude Code and load `/countersign`, to confirm that the Claude loader still works. If a root `plugin.json` confuses it, use the vendor directories (`.codex-plugin/`, `.antigravity-plugin/`) instead.
- **Fallback for both:** link the skill folder into `~/.agents/skills/`.

### 8.3 Running inside a host's sandbox

Codex runs commands in a sandbox with the network off by default. The engine needs three things that sandbox does not allow:

- the network;
- write access to `~/.countersign`;
- the other CLIs' sign-in files.

It also starts a second sandbox when Codex has a role. The skill therefore has a Codex host request approval to run the engine, including the `--set-*` flags, **outside** its sandbox. The host must not be told to turn its sandbox off globally.

### 8.4 Preflight

- **`--preflight` without `--providers`:**
  - runs the hooked-up check for every provider and lists the results;
  - runs the sandbox-block checks below;
  - runs live probes only for the providers that configuration or flags assign to a role (drafter, reviewer, implementer, priority entries);
  - never exits `needs-provider-choice`.
- **`--preflight --providers codex`** (any comma-separated list) runs the live probes for the named providers.
- **Codex probe:** `codex --version`, compared with the measured version; `codex login status`; then one minimal `read()` with a schema in a temporary read workspace, which spends a few tokens.
- **Sandbox-block checks, before any probe.** These involve no network traffic, so they behave the same offline, behind a proxy and with stubs:
  - a write probe in `~/.countersign`, where `EACCES` or `EROFS` means blocked;
  - the `CODEX_SANDBOX` and `CODEX_SANDBOX_NETWORK_DISABLED` environment variables in the engine's own environment, whose names Phase 0 confirms.
- **Sandbox-block classification, after a probe fails.** No separate network test is made; the engine reads the real CLI's own failure instead. A probe failure counts as `host-sandbox-blocked` when it matches one of these signatures:
  - `EACCES` or `EROFS` on the CLI's own config or sign-in files;
  - `ENETUNREACH` or `EAI_AGAIN`;
  - a `bwrap`, `landlock` or `seccomp` error message;

  and the engine is in a host sandbox according to the environment variables above, or the same CLI's hooked-up check succeeded. Anything else is reported as the provider's own error.

  Proxies are respected, because only the CLIs make network calls. Stub runs are not blocked, because stubs do not produce these signatures. Every `host-sandbox-blocked` result carries the message "run the engine outside the host sandbox", rather than a sign-in failure.
- **Markers:** the flat `~/.countersign/preflight-ok` is replaced by `~/.countersign/preflight-ok.json`, which records `{provider: {version, host, passed_at}}` for each provider.
  - The skill re-runs preflight once, with `--providers`, for any provider in the run that has no entry, a different version or a different host. Adding Codex or switching host therefore triggers preflight for just that provider.
  - An existing flat marker is read as Claude and Gemini having passed under Claude Code.

## 9. Tests

### 9.1 Automated, no account needed

- **`tests/stub_codex.py`** imitates the JSON stream, `-o`, `resume`, schemas, `login status`, and every failure in §6.3, including a `bwrap` sandbox error. It rejects:
  - unknown flags, and flags in the wrong position on `resume`;
  - non-strict schemas;
  - an `-o` path inside the workspace;
  - the presence of any dropped environment variable.
- **`tests/test_codex_client.py`:** command building, parsing, failure mapping, schema conversion, the environment drop, the version warning and each contingency in §6.2.
- **Provider matrix:** every ordered pair of different providers among Claude, Codex and Gemini, through review with a revision, implement, and audit with a fix. These are real engine runs against stubs, not `--dry-run`. This is the test of "equal powers".
- **Missing third CLI:** each pair also runs with the third provider's CLI absent from `PATH`.
- **Regressions:** one test per row A to N of §4.2, except H, which is a documentation change. They include:
  - a repository named `countersign` reviewed by Gemini and by Codex;
  - `--end-review` after the rename;
  - `finally` cleaning up every adapter used;
  - `x --preflight`, a bare `--preflight`, `--preflight --providers codex`, and `--set-reviewer*` without a plan path;
  - a review with no plan path still failing as it does today.
- **Selection tests:**
  - every row of the §7.1 table;
  - none hooked up (`no-provider`);
  - installed but signed out;
  - a check that times out;
  - the GLM Electron-only false positive;
  - `--reviewer`, `countersign.reviewer` and a resume each skipping the question;
  - `--reviewer` on round 1 surviving a `--continue-review` and a `--decisions` resume when `countersign.reviewer` names someone else;
  - the warning when both reviewer settings are present;
  - exit code 9 with the §7.4 fields, for the reviewer and for the auditor;
  - no model call made before the user answers;
  - `--dry-run` previewing the choice;
  - `--set-reviewer-priority` validation;
  - each step of §7.5, including `countersign.reviewer` chosen as auditor when no review state exists and skipped when it is in the implementer's family.
- **Priority tests:**
  - the order is respected;
  - the host's family and missing providers are skipped;
  - a limit moves on, and other failures do not;
  - a brief limit that clears does not;
  - the replacement gets a fresh session, a rebuilt prompt with `prior_objections`, and never a parse-retry prompt;
  - `reviewer_source` and `exhausted_reviewers` survive a resume;
  - no failover for `explicit`, `config` or `implied`;
  - all entries at their limit, then a re-run after `reset_at`;
  - auditor failover before findings for an unpinned auditor, including one inherited from a priority-chosen reviewer;
  - no auditor failover for a pinned auditor;
  - no switch after audit findings;
  - `auditor_source` and `exhausted_auditors` surviving a resumed audit.
- **Preflight tests:**
  - a bare preflight never asks;
  - the write probe and the environment-variable checks;
  - CLI errors classified as `host-sandbox-blocked` and as not;
  - G12 and the other stub preflights passing with no network;
  - per-provider markers triggering exactly the missing provider.
- **Self-audit refusal for Codex.**
- **Existing suites:** they stay green, apart from these intentional updates, made in the same phase as the behaviour change:
  - `tests/test_role_routing.py` currently asserts that `"openai"` raises "unknown target". It changes to resolve to `codex`.
  - Other cases in `tests/test_role_routing.py` assert the built-in fallback reviewers. They change to assert the §7.1 rule against stubbed hooked-up checks.
  - `tests/run_pipeline_e2e.py` scenarios R1–R3, I1 and A1–A3 omit `--reviewer` and `--auditor` and inherit the host's `PATH`. They gain an explicit `--reviewer`/`--auditor` or a hermetic `PATH` of stubs, so the results do not depend on what is installed on the test machine.
  - H1 (`--drafter gemini --dry-run`, expecting `reviewer == "claude"`) becomes a real stubbed run with Claude as the only other provider hooked up. It expects `claude` through the "one hooked up" rule. A dry-run variant is added.
  - Every other assertion is unchanged, including G12's `x --preflight` call.

### 9.2 Phase 0: the real CLI, signed out

This runs in a throwaway container, so nothing is installed on the workstation. Confirm:

- that every flag in §6.1 parses, including each candidate position on `resume`; choose the §6.2 branch from the result;
- what a signed-out `codex exec` and `codex login status` print and return;
- which of `OPENAI_API_KEY`, `CODEX_API_KEY` and `OPENAI_BASE_URL` each command reads;
- the names of the sandbox environment variables;
- the error text `codex exec` produces when its own sandbox cannot start, and when it runs with no network, to seed the §8.4 signatures;
- that the plugin installs in Codex and in Antigravity, and still loads in Claude Code.

Record the version tested as the measured version (0.180.0 is current).

**Results (2026-12-26, `codex-cli 0.180.0`, Linux container, signed out):**

- **Resume:** every §6.1 flag parses when placed before `resume`. `--sandbox` and `-C` are rejected after it. The first two §6.2 contingencies are therefore not needed for parsing; whether the sandbox is enforced on a resumed turn still needs §9.3.
- **Deprecated:** `-c web_search` and `-c model_reasoning_effort` print warnings. §6.1 uses `--web-search` and `--effort` instead.
- **Signed out:** `codex login status` prints `Not logged in` and exits 1. `codex exec` exits 1 with `Not logged in. Run `codex login`` on stderr, with no JSON events, and leaves an empty `-o` file. An empty reply file must count as no reply.
- **Environment:** `codex exec` uses `CODEX_API_KEY` if it is set, although `codex login status` still says signed out. Dropping it is what prevents surprise billing. `OPENAI_API_KEY` and `OPENAI_BASE_URL` were ignored; dropping them is harmless. `CODEX_ACCESS_TOKEN` is a supported sign-in read by both, so it is kept.
- **Unknown session:** `no rollout found for thread id`, exit 1, before any model call.
- **Bad credentials:** `turn.failed` with `401 Unauthorized`, after five reconnect attempts.
- **No network:** repeated `Reconnecting... waiting for network` errors with no quick exit, so the adapter must stop on this message rather than wait for the full timeout.
- **Sandbox cannot start:** `bwrap: No permissions to create a new namespace`.
- **Sandbox working:** a write is refused with `Read-only file system`. `CODEX_SANDBOX_NETWORK_DISABLED=1` is set inside it. `CODEX_SANDBOX` was not set on Linux.
- **Plugin:** Codex installs the repository's existing `.claude-plugin` marketplace unchanged, including the skills and scripts. No Codex manifest is needed to install.
- **Manifests (checked in phase 3, in containers):** `agy` validates and installs both skills and the scripts with `.antigravity-plugin/plugin.json`. Claude Code still validates, installs and lists the plugin. Codex needs no manifest of its own.

### 9.2.1 Notes from the implementation

- **Paths (§7.3).** `agy` is also looked for at `~/.local/bin/agy`, its installer's location, and ZCode in its usual install folders. Neither is necessarily on `PATH`.
- **Workspace state file (§5.3).** It is kept beside the workspaces, in `wt-state/`, so it is never part of a snapshot.
- **Unfinished implementations.** A failed implementation pass can no longer be applied or audited.
- **Ignored artifacts.** Audits failed in a repository that git-ignores `.countersign/`, such as this one. Fixed.
- **Audit (2026-12-26, Gemini audited, Claude implemented).** Two blocking findings, both fixed and agreed: a looping review lost its open objections when it stopped mid-loop, and some tests promised in §9.1 were missing. The minor findings are fixed too, including a disputed audit fix staying in the implementer's worktree. A separate read-through found that a clean audit of already committed work ended in an error.
- **Not checked:** the skill being followed by an interactive Codex or Antigravity session.

### 9.3 Live check by a signed-in user

Add an opt-in script, `tests/live_codex.py`, that prints a short pass/fail report with no personal data. It covers:

- a schema reply;
- a resumed session, including a refused write on the resumed turn;
- reading a file;
- a refused write in read mode;
- an edit in a worktree.

After that comes one small review hosted in Codex.

This needs someone with a Codex account. Until it passes, the README says: "Codex support is tested against a stub and has not yet been verified live."

## 10. Order of work

0. **Branch and check the CLI.** Branch from `main` and run §9.2. Record the measured version, the resume branch, the environment list, the sandbox variable names and the error signatures.
1. **Refactor with no new provider:**
   - `providers.py` with the adapter contract (§5.1), and `workspaces.py` with reserved names and stored worktree names;
   - fixes A to N, including the command-line changes in §5.4;
   - the `--verify` path for non-Claude drafters (§5.2);
   - the hooked-up checks, with the Claude format pinned and the GLM headless check;
   - selection precedence for reviewer and auditor, the new state fields, exit code 9, the report fields, `--set-reviewer*`, and the priority order with `prior_objections` and auditor failover;
   - per-provider preflight with the offline sandbox checks;
   - the test updates in §9.1 and the Claude/Gemini half of the matrix.
2. **Codex backend:**
   - the adapter, with temporary output files, the environment drop and the version check;
   - the roles;
   - the sign-in check;
   - the Codex preflight probe;
   - the stub;
   - the full matrix.
3. **Hosts:** the shared skill, the thin command, and the Codex and Antigravity installs, with the Claude Code compatibility check.
4. **Docs and release:**
   - the README: the provider table, per-host setup, the environment-variable note, the Windows status and the live-verification status;
   - every manifest and every piece of metadata set consistently to version 0.14.0:
     - `.claude-plugin/plugin.json`;
     - `.claude-plugin/marketplace.json`, including its outdated GLM-only description;
     - any new root or vendor `plugin.json`;
     - the `commands/countersign.md` frontmatter (`argument-hint`);
     - the `skills/countersign/SKILL.md` frontmatter description;
   - the live-check script.

Each phase leaves the suites green and can be committed on its own. Phase 1 is the largest risk, because it touches paths that work today.

## 11. Done when

- Every pair in the matrix passes all three stages, with the unused provider's CLI absent.
- A user in any of the three hosts can follow the README to a first review without editing code.
- A Claude Code user with only Gemini hooked up sees no change.
- A Claude Code user who also has GLM or Codex hooked up is asked once per new plan, unless they have saved a reviewer or a priority order.
- A resumed review never asks again. It changes reviewer only through `--reviewer`, or on a usage limit when a priority order is set (§7.2).
- Preflight passes offline against stubs and behind a proxy against real CLIs.
- The README states accurately whether Codex has been verified live.

## Sources

- [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive): JSON events, resume, schemas, sandbox, sign-in
- [Codex manual](https://developers.openai.com/codex/codex-manual.md): `codex exec` flags, skills, plugin compatibility, Linux sandbox
- `docs/plans/conductor-and-role-pipeline.md` §8: the host abstraction this plan completes
