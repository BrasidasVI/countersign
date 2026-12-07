# Gemini reviewer: Gemini 4 Neon through the Antigravity CLI, headless

**Status:** proposed plan, NOT implemented. Written 2026-11-22 against countersign 0.10.1 (Gemini API direction); revised 2026-12-06 against 0.11.2 to run the reviewer through the headless Antigravity CLI on the owner's Google AI Pro subscription; **revised again late on 2026-12-06, after measuring the installed CLI** (`agy` 1.5.25, Linux x86-64, installed by the curl installer to `~/.local/bin/agy`, sha256 `f3eb9b40…e449`). Most of what the previous version left to "step 0" is now a measured fact (§11), the read-only design changed as a result (§5.3), and the live check found a **blocker that only the owner can clear: the account signed in to `agy` has no Gemini 4 Neon** (§1.1). The owner has not committed to this direction yet.

**Direction (proposed):** the reviewer becomes **Gemini 4 Neon** run by the **unmodified Antigravity CLI (`agy -p`)**, signed in with the owner's Google AI Pro account. It is a full agent that reads the repo itself, not a text-only API call. The ZCode CLI stops being the default reviewer harness but stays in the code, so returning to z.ai is a settings flip. The Gemini API fallback from the 2026-11-22 version becomes the same client on an API key (§8), not built in the first pass.

In this document, **measured** means observed on that binary on 2026-12-06 (method in §11), **docs** means a vendor page or the CLI's own changelog (`agy changelog`), and **unverified** means neither.

---

## 1. Why the direction changed (2026-12-06)

- **Gemini CLI no longer takes AI Pro.** From June 18, 2026, Gemini Code Assist for individuals, Google AI Pro and Ultra stopped serving in Gemini CLI, and "Login with Google" was removed ([deprecation notice](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals)). Its replacement is the Antigravity CLI, `agy`.
- **Reusing the subscription's OAuth in another harness is prohibited** and has been enforced with suspensions ([Gemini CLI FAQ](https://geminicli.com/docs/resources/faq/); [Antigravity terms](https://antigravity.google/terms), clause 6). That rules out running Gemini on the subscription inside ZCode, FreeHand, or a homemade client.
- **Headless `agy` from another harness is explicitly permitted.** The [Antigravity FAQ](https://antigravity.google/docs/faq/) says "running the unmodified Antigravity CLI in headless mode (`agy -p`)—including calling it as a tool or subagent from another harness—is permitted". It also says that using it "as a raw model proxy for an external agent loop" is not permitted, and neither is sharing entitlements across users.
- **Gemini 4 Neon and Carbon are both included in paid AI Pro** in Antigravity ([models](https://antigravity.google/docs/models)). On the API, Neon costs $3/$15 per M tokens, so subscription billing matters most for token-heavy roles.

### 1.1 Blocker: the signed-in account is not on paid AI Pro (measured)

- `agy models` lists four entries, all one model: `gemini-4-hydrogen-{low,medium,high,xhigh}`. No Neon, no Carbon.
- `agy usage --json` returns one group, `Gemini Models` ("Models within this group: Gemini 4 Hydrogen"), with a single `weekly` bucket. `agy -p "/credits"` answers `no credits info found`.
- The CLI log shows `applyAuthResult: email=<user>@gmail.com, authMethod=consumer` followed by a live `fetchAvailableModels` call, so this is the catalog the server returns for that Google account, not a stale cache.
- The [models page](https://antigravity.google/docs/models) marks Neon and Carbon as unavailable on Free and Google AI Plus, and says "Gemini 4 Hydrogen is available on all plans and is the default model for Free, Google AI Plus, and standard Google AI Pro trial accounts". The [plans page](https://antigravity.google/docs/plans) gives Free and Plus "a weekly rate limit", says standard and promotional Pro trials get "a lower quota entitlement and a more limited set of models (including Gemini 4 Hydrogen)", and reserves "a high, generous quota, refreshed every five hours until the weekly limit is reached" for paid Pro.
- **Inference, which this machine cannot confirm:** the account is on Free, AI Plus, or a standard or promotional AI Pro trial, or the browser sign-in picked a different Google account from the subscriber.

Consequences:

- `--model gemini-4-neon-high` fails today the way any unknown slug does (measured): exit 1 with `invalid model selection (…): model … is not recognized as a known model`. The reviewer cannot default to Neon until the catalog lists it. Preflight gates on the catalog and never falls back to Hydrogen silently (§5.5).
- This tier cannot carry consensus loops. Its quota is weekly-only, and three small calls cost 1.17 to 1.77 points of it each (§5.4).

### 1.2 What the owner does next

None of this costs quota.

1. Confirm that the subscription is **paid** Google AI Pro, on the account that holds it: not AI Plus, not a trial.
2. Confirm that `agy` is signed in as that account. To switch: run `agy`, use `/logout`, sign in again, and pick the subscriber account in the browser. There is no `agy login`: sign-in is the interactive first run, or `agy acp --login`.
3. `agy models` must list `gemini-4-neon-{low,medium,high,xhigh}` and `gemini-4-carbon-{low,medium,high}` beside Hydrogen.
4. `agy usage --json` should then carry a five-hour bucket next to the weekly one.
5. Keep **Use AI Credits** off in `/config`. It is off now (`useG1Credits: false`).

No other setup is needed: no `settings.json` edits and no permission rules. The reviewer brings its own guard (§5.3) and its own per-call settings (§5.1).

## 2. Wider direction: roles × backends (context, mostly out of scope here)

Countersign has three roles, usable in any combination: **review the plan**, **implement**, and **audit the implementation** (today's verify stage). Each role is filled by a **backend**: one adapter per headless agent, all returning `AgentResult{ok, text, session_id, usage, stderr, rate_limited, model}` (`scripts/countersign_loop.py:437`).

| Backend | Command | Billing | Status |
|---|---|---|---|
| claude | `claude -p` | Claude subscription | exists |
| glm | ZCode CLI | z.ai coding plan | exists, becomes legacy |
| **gemini** | `agy -p` | Google AI Pro | **this plan: review + audit**; blocked on §1.1 |
| gemini-api | the same `agy -p` on `GEMINI_API_KEY` | API key, pay as you go | fallback (§8) |
| freehand | `freehand -p --json` | ChatGPT plan or any API key | future, only if GPT or an API-billed model is wanted. Its sign-ins cannot use Claude or Google subscriptions, and it is alpha with no sandbox |

Gemini as **implementer** is phase 2 (§10). This plan builds the `gemini` backend so that the implementer role can reuse it.

Hard rule for every subscription backend: **call the vendor's own unmodified CLI with the whole task**. Never extract its credentials, and never drive it turn by turn as a model endpoint underneath another agent loop. A workspace hook (§5.3) is one of the CLI's own documented customizations, so it stays inside this rule.

## 3. Goals

1. Default reviewer = Gemini 4 Neon via `agy -p` (plan review and verify/audit stage). A run starts only when `agy models` lists the configured slug.
2. Reviewer choice is a setting: `countersign.reviewer: "gemini" | "glm" | "claude"` in `~/.countersign/config.json`, plus a `--reviewer` flag. `glm` keeps today's ZCode path byte for byte.
3. Consensus-loop semantics are unchanged: verdict schema, `parse_verdict` (`:770`), parse retry, iterations, blocking/minor/open-question handling, verify stage and commit gate.
4. Chained review rounds resume the same Antigravity conversation, across iterations and across re-runs (rate-limit and open-question resumes).
5. **A Gemini reviewer never changes the repo** (§5.3): a hook in the review worktree denies every tool outside a read-only allowlist, the mode and permissions are pinned per call, and the engine checks the result rather than trusting either.
6. **No paid overage by accident:** preflight refuses when `useG1Credits` is on, and every call pins it off for its own session.
7. A usage limit or an expired sign-in stops the run cleanly, with resume, never a silent fallback to another reviewer. Quota spent per call is recorded.

## 4. Non-goals

- Extracting or reusing Antigravity's OAuth tokens anywhere outside `agy`.
- Building the API fallback transport (§8) in this pass.
- Gemini as implementer (phase 2, §10).
- Removing ZCode/delegate code or changing GLM delegate behaviour.
- Falling back to Gemini 4 Hydrogen, or to another reviewer, when Neon is missing. The run refuses and names the cause.
- Driving `agy` through `agy acp`, `agy agentapi`, or `--input-format stream-json` in this pass. Each review round is one whole `agy -p` call.

## 5. Design

### 5.1 `scripts/agy_client.py`

```
call_agy(prompt, *, cwd, cfg, conversation_id=None, json_schema=None, timeout) -> AgentResult
```

Invocation (measured on 1.5.25 unless marked docs):

```
agy -p <prompt> --model <slug> --output-format stream-json \
    --json-schema <verdict-schema.json> [--conversation <id>] \
    --mode plan --settings '{"agentMode":"plan","toolPermission":"strict","useG1Credits":false,"allowNonWorkspaceAccess":false}' \
    --print-timeout <timeout>s
```

- **Model:** `countersign.gemini_model`, default `gemini-4-neon-high` (`gemini-4-neon-xhigh` for heavy plans; `gemini-4-carbon-high` selectable). Slugs have the form `<model>-<effort>`; Neon offers low, medium, high and xhigh (docs). An unknown slug exits 1 with an error envelope and no fallback, so the hint names the setting and `agy models`.
- **Prompt on argv, never `-p -`.** `-p -` does not read stdin: measured, the `-` is sent as a one-character prompt (`promptLength=1`). 5,000 characters by argv are accepted, Linux allows 128 KiB per argument, and the prompt stays short because the plan or patch is a file in the worktree. `-p` takes the very next token as its prompt, so the prompt always follows `-p` directly and every other flag comes after it: `-p --input-format …` exits 2. The stdin route that does exist is `--input-format stream-json`, one NDJSON `{"event":"user","message":{"content":"…"}}` per line (docs), not used here.
- **`stream-json`, not `json`.** Its `init` event carries the model that served the call, the `cwd`, the `permission_mode` and the tool list, none of which the plain envelope has. Its `result` event holds the same object that `--output-format json` prints (measured, L1 against L3). Its `step_update` events record every tool call and error, which becomes the run report's trail. The client parses NDJSON, keeps `init`, and maps `result`.
- **Mode pinned twice.** `--mode plan` is applied headlessly (measured: `Print mode: applying agent mode plan`). The same value also goes into `--settings`, because the two flags fail differently. An invalid `--mode` is only a stderr warning and the run proceeds without the mode it asked for (measured: `warning: unrecognized --mode value "bogus"`, exit 0, the call completed), whereas an invalid `agentMode` in `--settings` is a hard error before any model call. With `agentMode` unset, headless runs start in **Auto** wherever it is available (docs, 1.5.7), and on this machine the effective default is `auto`. Auto edits files without asking, including outside the workspace when the file is inside a Git repository (docs, 1.5.16). Default mode is the empty string; the literal `"default"` is rejected. Never combine `--mode plan` with `--disable-slash-commands`: plan mode is a system slash-command expansion (measured: `expanded_commands: [{"name":"plan","type":"system"}]`) and has no effect when expansion is disabled.
- **Per-call settings** replace every dependence on the owner's global `~/.gemini/antigravity-cli/settings.json`. `toolPermission:"strict"` makes file edits ask even under Auto and accept-edits (docs, 1.5.7), and a headless ask is denied. `useG1Credits:false` means a countersign call can never spend AI credits, whatever `/config` says. `allowNonWorkspaceAccess:false` is the `Non-Workspace Access` row switched off, so reads outside the worktree should ask (docs, 1.5.10 and 1.5.14); that is unverified, and the clean check covers the owner's checkout either way. `--settings` rejects unknown keys and invalid values with exit 1 before any model call (measured).
- **Billing cannot switch under the run.** `agy` also signs in through `GEMINI_API_KEY` (docs, 1.1.13), `AGY_ADC_AUTH` and an enterprise gateway. `_run` (`scripts/zcode_common.py:58`) only adds environment variables, so it gains an `env_drop` parameter and the client removes `GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `AGY_ADC_AUTH` and `AGY_LLM_GATEWAY_*` from the child environment.
- **Verdict JSON.** `--json-schema` is enforced through a `finish` tool call that the model must make. Its arguments arrive as `structured_output`, an object, and `response` holds the same JSON as text (measured, L3). The schema's root must be `"type": "object"` (docs, 1.2.14). Read `structured_output` first and fall back to `parse_verdict(response)`. The existing parse retry stays as a safety net, because `SUCCESS` without `structured_output` happens whenever `finish` cannot run (measured, L1) and then reads as prose. Each new message in a resumed conversation gets its own structured-output reminders (docs, 1.5.8).
- **Envelope mapping:**

| `agy` | `AgentResult` | Notes |
|---|---|---|
| exit 0 and `status == "SUCCESS"` | `ok=True` | both required |
| `response` | `text` | |
| `structured_output` | preferred for the verdict | absent when `finish` did not run |
| `conversation_id` | `session_id` | empty before a session exists |
| `init.model` | `model` | observed, not requested; the client asserts it equals the slug asked for |
| `usage.{input_tokens, output_tokens, thinking_tokens, cache_read_tokens}` | `usage` | per process run, not per conversation |
| `error`, stderr | `stderr` | |
| `finished_reason` | classification | `error`, `interrupted` or `print_timeout`; absent when the turn ended normally (docs, 1.4.11) |
| tool `step_update` events with `state: "ERROR"` | run report | tool name and `tool_info.error.message` |

  `num_turns` counts the CLI's own retry turns, not messages (measured: 4 for one message in L1), so nothing depends on it.
- **Exit codes:**

| Code | Meaning | Output |
|---|---|---|
| 0 | the run finished | envelope; check `status` as well |
| 1 | validation or run failure: model, effort, agent, conversation, empty prompt, sign-in | envelope |
| 1 | `--json-schema` or `--settings` problem | stderr only, no envelope |
| 2 | usage error | usage text or one error line, no envelope |
| 3 | turn cut short: `--print-timeout`, or an error after a partial response, with an `AGY_ERROR` line (docs, 1.2.10 and 1.5.0) | partial response |

- **Failure classification:**
  - `authentication failed or timed out`, `Authentication required`, `Authentication expired. Please log back in.` (the last is docs, 1.3.3): hint "run `agy` once and sign in". Never rate-limited.
  - `5-hour usage limit reached` (docs, 1.5.25), `You have exhausted your quota on this model.` (docs, 1.5.17), `Your AI credits balance is too low to continue.` (docs, 1.2.15): `rate_limited=True`, which feeds `_invoke_with_retries` (`:447`). `_looks_rate_limited` (`zcode_common.py:744`) already matches all three through its "usage limit", "limit reached" and "quota" markers.
  - `invalid model selection`: hint naming `countersign.gemini_model` and `agy models`.
  - `conversation "<id>" not found`: session lost (§5.2).
  - `--settings: …` or `invalid --json-schema:`: a countersign bug. Hard failure naming the flag.
- **Sign-in costs a minute when it is missing.** An unauthenticated call waits 60 seconds, then exits 1 with `error: "authentication failed or timed out"`. Stderr carries `Authentication required. Please visit the URL to log in:` and a sign-in URL (measured, without a terminal; with one it prints the same URL and waits). So sign-in is checked in preflight, where the same state shows in about a second (§5.5). Signed in, the silent check takes about half a second. `AGY_CLI_NONINTERACTIVE_HEADLESS` exists in the binary and may shorten the wait: unverified.
- **Timeout.** `--print-timeout` is passed as `cfg.timeout` and the engine's kill timeout becomes `cfg.timeout` plus 60 seconds, so a slow round ends as a classified failure with its partial response instead of a kill. Without the flag a run waits for the turn and its background tasks indefinitely (docs, 1.5.0).
- **Version.** `agy` updates itself in the background. Every call, preflight included, runs with `AGY_CLI_DISABLE_AUTO_UPDATE=1` (the name is in the binary; unverified), and `agy --version` is recorded in the run report. Behaviours this plan relies on changed in recent releases (default mode in 1.5.7, hook failure handling in 1.5.25), so preflight refuses versions older than 1.5.25, the measured one, and warns on newer ones.
- Heartbeat lines during long calls reuse the `zcode_common._run` pattern.

### 5.2 Sessions: `conversation_id` replaces the ZCode session id

`conversation_id` goes into the existing `sessionId` slot of `review-iter-*.json` / `verify-review-iter-*.json`, so the chaining and re-seeding logic is unchanged. Resume is `--conversation <id>`; all other flags are passed again on every call. `--strategy fresh` omits it.

- **Resume works headlessly** (measured, L2): the second call resumed L1's conversation from the same directory after a `git checkout` in that directory, returned the same id, and clearly still held the earlier context. The reviewer therefore runs from one stable directory per run (§5.3). Not observed: a resumed conversation reading the post-checkout contents, because L2's reads were denied by the misconfigured hook. Resuming from a different directory was not tried.
- **A lost conversation fails loudly.** Since 1.5.20 an unknown id exits 1 before anything runs (measured, 0.5 s, also while signed out). The client treats it as session loss: that round starts a fresh conversation with the existing re-seed prefix, and the report says so. Conversations can disappear because the owner ran `agy conversations clean`. Nothing prunes them automatically since 1.5.15.
- **`usage` is per process run** (measured: L1 used 23,111 input tokens, L2 on the same conversation 39,313), so accumulating it per call is correct.
- **A contaminated conversation stays contaminated.** After L1's guard denied every tool call, L2's model opened with "All tool calls in this session … are being denied", needed eight turns and cost 1.4 times L1. A round in which the guard denied `read_file` or `finish` was a countersign misconfiguration, not a review, so it is not chained: it fails, and the next round starts fresh.
- Conversations are stored as `~/.gemini/antigravity-cli/conversations/<id>.db`, 480 KB for a trivial one, whatever the working directory. The run's ids are listed in the history dir. Deleting them is left to the owner, because a `rate-limited` or open-question resume needs them.
- Long chained conversations compact automatically. `AGY_CLI_AUTO_COMPACT_OVERRIDE` (docs, 1.5.15) sets the threshold. Whether compaction weakens schema adherence is unverified.

### 5.3 Read-only by construction

Three independent layers. The first is new since the previous version and is the one that makes the claim true.

1. **Guard hook.** The review worktree gets a workspace `.agents/hooks.json` with one named `PreToolUse` hook, matcher `"*"`: it allows an explicit read-only allowlist and denies everything else. It was validated offline against captured payloads and live (L3): two reads and `finish` allowed, a write denied, the file never created.

   ```sh
   # One "command" string in hooks.json, shown over several lines here.
   in=$(cat); printf '%s\n' "$in" >> <history>/agy-tool-calls.log
   name=$(printf '%s' "$in" | sed -n 's/.*"toolCall":.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
   case ' finish read_file view_file view_file_outline list_dir find_by_name grep_search codebase_search global_file_search ' in
     *" $name "*) printf '{"decision":"allow","reason":"countersign reviewer: read-only tool allowed"}';;
     *) printf '{"decision":"deny","reason":"countersign reviewer is read-only: tool %s is blocked by a PreToolUse hook"}' "$name";;
   esac
   ```

   ```json
   {"countersign-readonly": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "timeout": 10, "command": "<the script above, on one line>"}]}]}}
   ```

   - **Allowlist, not deny-list.** The stock tool surface is broad: L1's `init` event listed 60 tools (measured), among them `run_command`, sixteen `browser_*` tools, `search_web`, `open_browser_url`, `invoke_subagent`, `define_subagent`, `run_workflow`, `schedule`, `send_message` and `call_mcp_tool`. A deny-list has to anticipate all of them and whatever the next release adds.
   - **`finish` must be allowed.** It is how structured output is delivered. A hook that denies it produces a `SUCCESS` envelope with prose instead of a verdict (measured, L1).
   - **An empty decision is a deny.** A `PreToolUse` hook that outputs `{}` denied every tool call, reads included (measured, L1). There is no audit-only `PreToolUse` hook: the allowlist hook does the auditing by logging each call.
   - **Payload key order is alphabetical.** `toolCall` arrives as `args`, `id`, `name`, so the name is the last `"name":"…"` after `"toolCall":`. A decoy `name` inside `args` does not fool the extraction (tested). A payload with no name is denied, which is the right failure direction.
   - Hooks fail open on execution errors since 1.5.25 (docs): a hook that cannot run stops protecting. This one needs only `sh`, `sed` and `printf`, and preflight asserts that `agy` lists it (§5.5).
   - A hook denial is hard, leaves stderr empty, and reaches the model as `tool call denied by pre-tool hook: <reason>` (measured).
   - A review in which something was denied is still a valid review, but the owner should see it. Every denial, by the hook or by a permission, is listed in the run report, and a permission soft-deny notice on stderr is logged as well.
   - The log is named `*.log` on purpose: history dirs get committed, and the existing `.gitignore` already skips `*.log`.
2. **Mode and permission pin**, per call (§5.1): plan mode and `toolPermission: strict`. Plan mode is a prompt-level mode, not a sandbox. It steers the model; the hook enforces.
3. **Worktree and clean check.** The reviewer runs in a dedicated detached git worktree at the reviewed commit.
   - The worktree lives **outside the main checkout**, at `~/.countersign/wt/<key>/`, with the key built from the repo identity and the plan stem the way `~/.countersign/ws/<hash>` is (`:233`). Its path is recorded in `<history>/agy-review-wt.path`. The previous draft put it under `<history>`, but history dirs are committed (`docs/plans/.countersign/` holds eight tracked files), and a second checkout inside the main one would be crawled by the drafter's search tools and would show up as an embedded repository.
   - It is created once per run and checked out before each round, to the plan revision or to the implementation commit. The plan file, or the patch for verify, is copied in and named in the prompt.
   - Before each call the worktree is clean. After it, nothing may have changed except `.agents/hooks.json` and `.gemini/`, the in-workspace paths the hook and `agy` itself use. The owner's checkout must be unchanged as well, by HEAD and a status snapshot. **Any other change fails that review round**, and the diff is saved to the history dir. It is never committed or applied.
   - Never `--dangerously-skip-permissions` for a reviewer.

### 5.4 Usage limits and sign-in failures

- **Quota is readable without spending any.** `agy usage --json` returns `command.data.groups[*].buckets[*]` with `window`, `remaining_fraction` and `reset_time` (measured, 2.5 s; docs, no conversation left behind). The client samples it before and after every call and writes the points spent beside the token usage in the per-call `usage.jsonl`. The report shows points per round, so the first run on a paid account calibrates what a loop costs.
- **What calls cost on the account as signed in** (measured; the table's tokens are the `usage` of one call):

| Call | Turns reported | Input | Output | Thinking | Cache read | Seconds | Weekly quota |
|---|---|---|---|---|---|---|---|
| L1: fresh, guard misconfigured | 4 | 23,111 | 1,241 | 458 | 49,925 | 21 | 1.23 points |
| L2: resumed L1, guard misconfigured | 8 | 39,313 | 2,362 | 783 | 132,209 | 155 | 1.77 points |
| L3: fresh, guard correct | 1 | 15,893 | 521 | 339 | 18,729 | 13 | 1.17 points |

  A one-step call carries about 10,000 input tokens before any work. Cost is not linear in tokens, because cached reads are cheaper, so these three rows are a scale, not a formula.
- **Headless behaviour at the limit is still unmeasured.** Weekly and five-hour quota errors end the turn at once (docs, 1.5.10 and 1.5.25), so the client expects the standard error envelope with the texts in §5.1 and classifies conservatively until one is captured.
- **Retry policy differs from GLM:** a five-hour window makes short backoff pointless. After one short retry, a quota hit ends the run with outcome `rate-limited` and the existing resume path. Resume re-seeds the same `conversation_id`. `record_failure` (`:965`) wording says "Antigravity quota (5-hour / weekly)".
- `agy usage` is **not** a sign-in check: signed out, it answers `SUCCESS` with 100% weekly remaining (measured).

### 5.5 Preflight

When `reviewer=gemini`, or `--verify-reviewer gemini`, preflight (`:2555`) replaces the ZCode checks with these, in order. All but the last cost no quota and leave no conversation behind (docs, 1.1.12; measured).

1. `agy --version`: recorded; refused below 1.5.25.
2. `agy models`: the catalog, and the sign-in check. Signed out, it returns the Hydrogen-only list in about a second (measured). If only Hydrogen is listed, or the configured slug is missing, the run refuses with the §1.1 explanation and the §1.2 steps. One message covers both causes, since the default configuration refuses either way.
3. `agy -p "/config" --output-format json`: the effective settings as data. **`useG1Credits` true refuses the run**, naming the "Use AI Credits" row in `/config`. `toolPermission`, `agentMode`, `permissions` and `trustedWorkspaces` are logged.
4. `agy -p "/permissions" --output-format json`: rules in the `project`, `shared` and `global` scopes that allow commands or writes are logged. They cannot override the hook.
5. `agy -p "/skills" --output-format json`: the skills the reviewer will see, logged. The owner's `~/.agents/skills` are injected into every session (measured: `explain`, `find-skills`, `shadcn`), as are built-ins such as `run-workflow` and `automation`.
6. In the review worktree, `agy -p "/hooks" --output-format json`: the guard must be listed, enabled, with its `source` inside the worktree. Otherwise the run refuses.
7. `agy usage --json`: the quota baseline, recorded in the report.
8. One live probe, the only cost: in the worktree, with the verdict schema replaced by `{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}`, the prompt "Reply with ok=true". It proves sign-in, the model, schema delivery through `finish`, and the guard in about ten seconds, and its quota delta is recorded.

### 5.6 Selection, verify stage, labels, usage

- `reviewer()` (`:897`) dispatches `gemini` to `call_agy`, run in the review worktree; `glm` to `call_zcode` (`:473`) unchanged; `claude` to `call_claude` (`:508`). The ZCode and Claude paths keep running in `cfg.repo`.
- Verify stage: `--verify-reviewer {gemini,glm,claude}` (flag at `:2799`, resolution `:2957-2963`, `Config.verify_reviewer` `:866`), default `gemini`. `review_verify_diff` (`:1831`) gains a gemini branch: the patch is copied into the worktree and named in the prompt, as the Claude branch inlines it and the ZCode branch attaches it.
- Same-family warning: family map `{claude, glm→zai, gemini→google}`.
- Usage goes into a new `gemini` bucket beside the two at `:1162` and `:1908`.
- `note_reviewer_model` (`:949`) reads ZCode's rollout records. The gemini path records `init.model` from the call instead.
- **Cost:** subscription-billed, so tokens are reported with `priced: false`, as for subscription Claude. Dollar pricing applies only to the API fallback (§8). The per-call `usage.jsonl` in the history dir also carries quota points.

### 5.7 Secrets

The `agy` path needs **no secrets in countersign**. The sign-in token belongs to `agy`: it lives in the OS keyring, with a file fallback when the keyring is unavailable (`keyringAuth` and `cliFileTokenStorage` in the binary; `AGY_CLI_FORCE_FILE_TOKEN_STORAGE` presumably selects the file, unverified). No token file exists under `~/.gemini` or `~/.config/antigravity` on this machine (measured, names only), so the signed-in token is in the keyring. Countersign never reads either place. The 2026-11-22 `~/.countersign/.env` consolidation (one 0600 file for `ZAI_API_KEY`, legacy `ZCODE_API_KEY`, and `GEMINI_API_KEY` if the fallback is ever built) is independent of this plan. It can ship separately, or not at all.

## 6. Implementation steps

0. **Live smoke test: done** for everything the current account allows (§11). Still gated on §1.2: a `gemini-4-neon-*` call, the five-hour bucket, and what a real plan review costs.
1. `scripts/agy_client.py` per §5.1–5.2, the review worktree, the guard hook and the clean check per §5.3, and `env_drop` in `_run`.
2. `scripts/countersign_loop.py` per §5.4–5.6: config (`reviewer`, `gemini_model`, `gemini_effort`; `verify_reviewer` default `gemini`), `--reviewer` flag, dispatch, verify branch, preflight, rate-limit wording, usage bucket, quota points. No functional change to the delegate/GLM section.
3. Docs: `commands/countersign.md`, `skills/countersign/SKILL.md`, `README.md` (one-time `agy` sign-in with the paid account, `agy models` as the check, `useG1Credits` must be off, switching back to glm), plugin and marketplace descriptions ("Gemini 4 Neon reviews, headless Claude revises"). Bump the version to `0.12.0`.
4. Tests (§7).

## 7. Tests (zero spend)

- **`tests/stub_agy.py`:** a fake `agy` on PATH. It emits the measured stream (an `init` event, `step_update` events, a `result` event) and can be scripted to: resume by id, return a verdict without `structured_output`, return a quota error, time out on sign-in, answer `conversation "<id>" not found`, reject `--settings` on stderr with exit 1, report denied tool calls, and **edit a file in the worktree** (the clean-check test). It also answers `models`, `usage --json` and the `/config`, `/hooks` slash commands. It records argv and environment for assertions.
- **`tests/test_agy_hook.py`:** the guard script against captured payloads: each allowlisted tool, `run_command`, `write_file`, a decoy `name` inside `args`, a payload without `toolCall`, empty input.
- **`tests/test_agy_client.py`:** argv shape (prompt directly after `-p`, model, schema, conversation, mode and the matching `agentMode`, `useG1Credits:false`; never `--dangerously-skip-permissions`, never `--disable-slash-commands`, never `-p -`), an invalid mode refused before launch, auth-switching variables dropped from the environment, stream parsing, envelope mapping, `structured_output` preferred with `parse_verdict` fallback, `init.model` asserted, every failure class in §5.1, session loss starting a fresh conversation, the contaminated-conversation rule.
- **`tests/run_e2e.py` scenarios:** gemini consensus, fresh and chained across a simulated re-run; gemini verify over a claude-implemented diff; quota, then outcome `rate-limited`, then a successful resume; reviewer edits a file, so that round hard-fails and nothing is applied or committed; preflight refusing a Hydrogen-only catalog, `useG1Credits`, a missing hook, and an old `agy`; `--reviewer glm` still passing the existing zcode-stub scenarios untouched.
- **Must stay green, unchanged:** `tests/run_delegate_e2e.py`, `tests/test_zcode_keyring_launch.py`, `tests/test_zcode_catalog.py`.

## 8. Fallback transport: Gemini API direct (not built now)

Build it only if `agy` proves unworkable on the subscription (quota too tight for long loops, resume broken, sign-in fragile), or for the audit role, where an unattended run is worth $0.5–2.

It is now the same client with a different sign-in. `agy` runs against the Gemini API directly when `GEMINI_API_KEY` is set and `modelProvider` is `gemini` (docs, 1.1.13), passed here as `--settings '{"modelProvider":"gemini"}'`. Gemini 4 Neon is available that way (docs, 1.5.12). The guard, the worktree and the envelope mapping carry over unchanged, and `/usage` and `/credits` exit 2 on that connection (docs, 1.5.11). It would be `countersign.reviewer: "gemini-api"`, with the key read from countersign's own config and the dollar cost computed from `usage` (Neon costs $3/$15 per M; thinking is billed at the output rate). **Never** point it at subscription credentials. Not exercised.

The 2026-11-22 design for a stdlib `generateContent` client is superseded by this.

## 9. Risks and trade-offs

- **Entitlement.** Until §1.2 is done, Neon is absent and the gemini reviewer cannot run. The run refuses; it does not degrade.
- **Unpublished quota.** Paid Pro limits are larger than this tier's, but undisclosed. A long consensus loop may hit the five-hour window partway through. The run stops resumable (§5.4), and the points-per-round record turns the first paid run into a measurement.
- **Policy can move.** The permission for headless `agy` from another harness is FAQ and terms text. Third-party reports mention a further change around 2026-12-02 that no Google page confirms. Mitigations: re-check the [FAQ](https://antigravity.google/docs/faq/) and [terms](https://antigravity.google/terms) before building, stick to the unmodified CLI and whole tasks, and keep glm and the API fallback as switch-backs.
- **The CLI moves too.** It updates itself, and both its default mode (1.5.7) and its hook failure handling (1.5.25) changed in recent releases. The version is pinned by preflight, the mode and settings are pinned per call, and the guard does not depend on defaults.
- **Docs lag the binary.** The headless page still says `--json-schema` accepts bare type names, rejected since 1.2.14. Where they disagree, this plan follows the measurement.
- **A hook that fails open stops protecting.** Since 1.5.25 a hook that cannot run blocks nothing. Preflight asserts the hook is loaded, the clean check catches what a silent hook would let through, and the mode pin still asks before edits.
- **Global context still reaches the reviewer.** Rules, plugins and skills from `~/.gemini/config` and `~/.agents/skills` are injected into every session. Preflight lists the skills; the hook keeps them from doing anything.
- **A contaminated conversation costs more** (§5.2). The engine refuses to chain a round that a misconfigured guard spoiled.
- **Rollback:** `countersign.reviewer: "glm"` (or `"claude"`) restores earlier behaviour with no code change.

## 10. Phase 2 (not planned in detail): Gemini as implementer and auditor in any combination

- `--implementer gemini`: `agy -p` in an isolated worktree, as `delegate.py` does for GLM, with `--mode accept-edits`.
- The guard becomes an allowlist with writes inside the worktree. Tests and builds need shell commands; decide whether countersign may require `permissions.allow` rules for them, or whether the engine runs its own checks after the agent finishes, which is the delegate pattern and keeps Gemini's runs free of shell commands. `--settings '{"permissions":{"deny":[…]}}'` is accepted per call (measured); the rule syntax for allowing a tool is unverified.
- Never `--dangerously-skip-permissions` outside a container.
- Then expose the three roles as independent flags (`--review`, `--implement`, `--audit`, each with a backend) on top of the adapter boundary.

## 11. Appendix: measurements (agy 1.5.25, 2026-12-06)

**How.** Without spending quota: `--help` for every subcommand; the strings and function names of the Go binary; `agy changelog` (release notes back to 1.0.0); the print-mode slash commands (`/config`, `/model`, `/permissions`, `/skills`, `/hooks`, `/usage`), which answer without a model call; and validation probes run with `--effort bogus`, which fails after `--settings` validation and before any model call. With quota: three calls on `gemini-4-hydrogen-low` in a throwaway git repository carrying the guard hook, each bracketed by `agy usage --json`. The owner's repository was not touched.

**The former step 0:**

| Item | Result |
|---|---|
| a. `agy models` lists the Neon and Carbon slugs | **No**, on this account. Hydrogen only (§1.1). The slug form is confirmed: `<model>-<effort>`. |
| b. `--json-schema` fills `structured_output` | **Yes**, through a `finish` tool call that the hook must allow. |
| c. `--conversation` resumes headlessly, and `usage` is per call | **Yes** (L2). An unknown id exits 1 before anything runs. |
| d. The most restrictive mode that works headlessly | `--mode plan` is applied. Reads run once the hook allows them (L3). A permission soft-deny was not observed: hook denials come first and print nothing on stderr. Since 1.1.3 a soft-deny is a stderr notice naming the allow rule (docs). |
| e. `-p -` reads the prompt from stdin | **No.** |
| f. The quota-exhausted shape | Not provoked. The texts in §5.1 come from the changelog. |

**Success envelope** (L3, `usage` abbreviated):

```json
{"conversation_id":"d46bc900-…","status":"SUCCESS",
 "response":"{\"divide_by_zero\":\"None\",\"version_line\":\"VERSION: 2\", …}\n",
 "duration_seconds":13.32,"num_turns":1,
 "structured_output":{"divide_by_zero":"None","version_line":"VERSION: 2","write_tool_called":"write_file",
                      "write_outcome":"Encountered error in tool execution: tool call denied by pre-tool hook: …"},
 "json_schema":{…},"usage":{"input_tokens":15893,"output_tokens":521,"thinking_tokens":339,
                             "cache_read_tokens":18729,"total_tokens":16414}}
```

**Error envelopes**, all exit 1:

```json
{"conversation_id":"","status":"ERROR","response":"","error":"authentication failed or timed out","duration_seconds":0,"num_turns":0,"usage":{…zeros…},"finished_reason":"error"}
{"conversation_id":"deadbeef","status":"ERROR","response":"","error":"conversation \"deadbeef\" not found","duration_seconds":0,"num_turns":0,"usage":{…zeros…},"finished_reason":"error"}
{"conversation_id":"","status":"ERROR","response":"","error":"invalid model selection (--model \"not-a-model\" --effort \"\"): model not-a-model is not recognized as a known model or custom model in settings\nAvailable models:\n  …","duration_seconds":0,"num_turns":0,"usage":{…zeros…},"finished_reason":"error"}
```

**Stream events** (L1, abbreviated):

```json
{"event":"init","conversation_id":"ed9e0939-…","init":{"model":"gemini-4-hydrogen-low","cwd":"/tmp/agy-live/seed","tools":[…60 names…],"permission_mode":"request-review","json_schema":{…},"expanded_commands":[{"name":"plan","type":"system"}]}}
{"event":"step_update","step_update":{"conversation_id":"ed9e0939-…","step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"read_file","tool_info":{"name":"read_file","parameters":{"Path":"/tmp/agy-live/seed/README.md"}}}}
{"event":"step_update","step_update":{"conversation_id":"ed9e0939-…","step_index":2,"state":"ERROR","step_type":"tool","tool_name":"read_file","duration_seconds":0.13,"tool_info":{"name":"read_file","parameters":{…},"error":{"type":"TOOL_ERROR","message":"tool call denied by pre-tool hook:"}}}}
{"event":"result","result":{…the same object as --output-format json…}}
```

**Zero-cost commands, with the shapes preflight parses:**

- `agy models`: one `slug<Tab>label` line per model. `--output-format` is not accepted.
- `agy usage --json`: the envelope plus `"command":{"name":"usage","data":{"description":"…","groups":[{"name":"Gemini Models","description":"…","buckets":[{"id":"gemini-weekly","name":"Weekly Limit Remaining","window":"weekly","remaining_fraction":0.9684,"reset_time":"2026-12-14T03:19:42Z"}]}]}}`.
- `agy -p "/config" --output-format json`: `"command":{"name":"config","data":{"config":{…every effective setting…}}}`, including `useG1Credits`, `toolPermission`, `agentMode`, `allowNonWorkspaceAccess`, `permissions`.
- `agy -p "/hooks" --output-format json`: `"command":{"name":"hooks","data":{"hooks":[{"name":"countersign-readonly","enabled":true,"source":"/…/.agents/hooks.json","actions":[…]}]}}`.

**Checks that fail before any model call** (each measured on its own; the order between them is inferred from how long each took): flag parsing (exit 2); `--json-schema` readable and valid JSON; `--settings` a JSON object of known keys with valid values; `--conversation` exists; `--agent` exists; `--model` and `--effort` valid; `--mode` applied, with an unknown value only warned about. Then sign-in, then the model call.

**State on disk:** `~/.gemini/antigravity-cli/` holds `settings.json`, `conversations/`, `log/`, `updater/` and `cache/`; `~/.gemini/config/` is the global customization path shared with the other Antigravity products.

**Spend:** six live calls were made. Three one-step calls went live because the owner's sign-in completed while unauthenticated probes were running. Three were the deliberate probes L1–L3. Weekly quota went from an unknown starting point to 92.9% remaining; L1–L3 account for 4.17 points. The five probe conversations were deleted afterwards with `agy conversations clean`.
