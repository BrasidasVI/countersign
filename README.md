# countersign

One AI drafts, a different one reviews. Countersign gets a second provider to
review your plans, and, when you ask for it, to implement them or to audit the
implementation. It works from **Claude Code**, **Codex** and **Antigravity**,
and Claude, Codex, Gemini and GLM can each take any role. It runs the CLIs you
are already signed in to, on your subscription plans.

> Codex support is tested against a stub and has not yet been verified live. If you have a Codex plan, `python3
> tests/live_codex.py` checks it in a few small turns and prints a report
> without personal data.

Three stages, each strictly **opt-in**:

- **1. Review** (`/countersign`, or ask for a review). Another provider reviews
  the plan and the drafter revises it, round by round. After **every round** the
  session you are in (the *conductor*) weighs whether the review still finds
  real issues, tells you why it goes on, or ends it when only nitpicks are left.
- **2. Implement** (ask for it). The drafter implements, unless you name a
  provider (`claude`, `codex`, `gemini`, `glm`), a company or tool (`openai`,
  `google`, `antigravity`, `anthropic`, `z.ai`) or a role (`reviewer`). Codex,
  Gemini and GLM work in isolated git worktrees.
- **3. Audit** (ask for it). **Never by the implementer**, nor by a provider of
  the same family:
  1. the auditor **reports** findings, read-only (`audit-findings-vNN.json`);
  2. both **deliberate** to an agreed fix (`audit-fix-plan.json`);
  3. the **auditor applies only that fix**, in an isolated worktree
     (`audit-fix-vNN.patch`);
  4. the **implementer checks it** and records `lessons_learned`
     (`audit-lessons.json`). If it agrees, the engine applies the result and
     **commits** on the feature branch (never on `main` or `master`, never
     pushed; `--no-commit` opts out).

Product and direction decisions always come back to you in chat. `git push` is
never automated.

There is also the **delegate** skill, which hands a well-specified task to GLM
(see [Delegate](#delegate)).

## Providers

"Hooked up" means the CLI is installed and signed in. Checking costs nothing.

| Provider | CLI | Sign in | Works in | Notes |
|---|---|---|---|---|
| `claude` | [Claude Code](https://claude.ai/code) (`claude`) | run `claude` once | your repository | |
| `codex` | [Codex CLI](https://developers.openai.com/codex/cli) (`codex`) | `codex login` | isolated checkouts, Codex's own sandbox | not on Windows yet; not yet verified live |
| `gemini` | [Antigravity CLI](https://antigravity.google) (`agy`) | run `agy` once | isolated checkouts, a tool guard | not on Windows yet |
| `glm` | [ZCode](https://z.ai) (its bundled headless CLI) and `node` | `zcode login` | your repository for reviews, worktrees for edits | see [ZCode](#zcode-headless-config-handled-automatically) |

**Who reviews.** There is no built-in favourite. The first of these that
applies:

1. the reviewer you name (`--reviewer codex`);
2. the reviewer of the review in progress;
3. your fixed reviewer, `countersign.reviewer`;
4. your order of preference, `countersign.reviewer_priority`;
5. what is hooked up besides the drafter: with one other provider the roles are
   clear and nobody asks; with more, you are asked.

With three or more providers you can save an order once. A lower one takes over
**only when the preferred one has reached its usage limit**, in a fresh session
with the objections so far, and you are told. A reviewer you named, or fixed, is
never replaced.

```bash
python3 scripts/countersign_loop.py --set-reviewer-priority gemini,codex,glm
python3 scripts/countersign_loop.py --set-reviewer codex      # one fixed reviewer
```

or just ask your session to save it. Both are kept in
`~/.countersign/config.json`:

```json
{"countersign": {"reviewer_priority": ["gemini", "codex", "glm"],
                 "codex_model": "...", "codex_effort": "high"}}
```

**Codex settings.** Countersign's calls do not read your `~/.codex/config.toml`,
so that your MCP servers and rules stay out of a review. Set a model or effort
with `--codex-model` and `--codex-effort`, or as above; otherwise Codex uses its
default.

**API keys in your shell are not used.** Codex would bill `CODEX_API_KEY` if it
were set, whatever you are signed in to. Countersign therefore removes
`OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_ORG_ID` and
`OPENAI_PROJECT_ID` from the environment of its Codex calls (and the Gemini
equivalents from `agy`'s). To use an API key with Codex on purpose, sign in with
it: `codex login --with-api-key`.

**What isolation covers.** Codex and Gemini review a checkout that is read-only
on disk, and every call is compared with a snapshot: one that changed anything
is void. Codex's read-only sandbox stops writes and network access, but do not
assume it stops Codex from *reading* files outside the checkout.

**Windows:** Claude and GLM roles work, except that an audit cannot apply a fix
to work done in your checkout. Codex and Gemini roles need Linux or macOS for
now, because their isolation relies on POSIX file permissions.

## Install

Requires python 3.9+, git, and at least two providers from the table above.

**Claude Code**, from a session:

```
/plugin marketplace add granthulme/countersign
/plugin install countersign@countersign
```

**Codex**:

```bash
codex plugin marketplace add granthulme/countersign
codex plugin add countersign@countersign
```

Codex runs commands in a sandbox without network. The engine has to run outside
it, so Codex asks you to approve each engine command. Do not switch the sandbox
off globally.

**Antigravity**, from a clone:

```bash
git clone https://github.com/granthulme/countersign
agy plugin install ./countersign
```

**Without a plugin** (Codex, Antigravity): clone the repository and link the
skill, which finds the engine through the link:

```bash
mkdir -p ~/.agents/skills
ln -s "$PWD/countersign/skills/countersign" ~/.agents/skills/countersign
```

For local development, point the marketplace at your clone:
`/plugin marketplace add /path/to/countersign`.

Then, in any git repository, ask your session to review a plan with countersign
(in Claude Code: `/countersign docs/plans/foo.md`). The first use of a provider
runs a preflight of a few tiny calls. It is repeated only for a new version of
the CLI or from another host. Repositories are resolved per plan, not per device
(see [Multiple projects on one device](#multiple-projects-on-one-device)).

If something reports `host-sandbox-blocked`, the engine ran inside the host's
sandbox: approve running it outside. On Linux without Codex as the host, it means
that the system forbids the unprivileged namespaces Codex's own sandbox needs.

### ZCode headless config (handled automatically)

The headless CLI reads `~/.zcode/cli/config.json`, separate from the
desktop app's own config (known ZCode 0.16.x behavior), and refuses to run
until a model provider is declared there. Since 0.3.1 the preflight detects
that condition on a fresh device, merges the defaults below into the file
(never overwriting existing values, never storing secrets), and retries —
so the file needs no manual editing. The merged content is:

```json
{
  "provider": {
    "zai-coding-plan": {
      "kind": "anthropic",
      "options": { "baseURL": "https://api.z.ai/api/anthropic" }
    }
  },
  "model": { "main": "zai-coding-plan/GLM-5.4" }
}
```

Note `model.main` must be the STRING `"provider/model"`.

**Login (the one manual step).** The headless CLI authenticates through its
own `zcode login` — run it once in a terminal; it is separate from the
desktop app's login. Since ZCode CLI 0.16.9 that login is what authorizes
a run, and the CLI ignores `ZCODE_API_KEY`. Countersign still forwards a
key when it finds one, for older CLIs: the `ZCODE_API_KEY` environment
variable, else the desktop app's config (`~/.zcode/v2/config.json`). When
a run fails for want of a login, the error says so.

**Which GLM runs, and the provider catalog (0.11.0).** Countersign targets
GLM-5.4 (on the coding plans since 2026-11-22).

- **The catalog the CLI loads.** The headless CLI resolves models against
  ZCode's built-in provider catalog. The copy shipped with the app
  (3.18.2: revision 44) predates GLM-5.4; the desktop app keeps a
  runtime-refreshed copy under `~/.zcode/v2/runtime/provider/`, where
  GLM-5.4 first appears (revision 48). Countersign hands the CLI the
  highest-revision catalog it can find — the refreshed copies and the
  shipped one — read-only. Before 0.11.0 it pinned the shipped file alone,
  which hid every model released after the installed app.
- **Which model is selected.** A delegate run pins its model explicitly
  (default GLM-5.4) and refuses up front when the catalog does not list
  it. The reviewer takes ZCode's own default: with a `zcode login` that is
  `defaultModelSelection` in `~/.zcode/v2/provider_config.json` or, when
  that carries no reasoning level, the first model the catalog lists for
  the plan — GLM-5.4 from revision 48, at the catalog's default level
  (`max`). (`model.main` above only seeds a machine without that catalog.)

The reviewer's model is logged on every run: the configured pin
(`model.main`) at startup, then after the first reviewer call the actual
model + reasoning effort as read from the CLI's own rollout record for that
session — also emitted in the exit report JSON as `agent_models.zcode`. A
reviewer still reported on GLM-5.3 means the catalog has not been
refreshed: start the ZCode desktop app once, then re-run.

The engine locates the bundled CLI (`zcode.cjs`) automatically on Windows
(per-user and machine-wide installs), Linux (`/opt/ZCode`), macOS
(`/Applications` and `~/Applications`), and `~/.zcode/cli/zcode.cjs`; a
`zcode` found on PATH is only a last resort — on Linux that is the
Electron desktop binary, which does not serve headless prompts.
Nonstandard install location? Pass `--zcode-cli <path to zcode.cjs>`.

**OS-keyring credentials (ZCode app 3.18.2+, handled automatically; 0.10.1).** The
app migrates the shared login (`~/.zcode/v2/credentials.json`) to
OS-keyring encryption (`enc:v2:os:` entries). The standalone CLI decrypts
those through `@napi-rs/keyring` — a package that lives only inside the
Electron app's `app.asar`, so the /opt bundle cannot import it: without help
every headless run dies with `Select a model before sending a message` (no
account provider → the default model selection cannot resolve), and with
`--verbose` the process even hangs after the error. When the os-encrypted
credentials are present and the bundle cannot resolve the keyring package,
the engine builds a private launch copy of the bundle under
`~/.countersign/zcode-launch/<bundle size-mtime>/` — same `glm`/`config`
layout (the builtin-catalog probe keeps working), plus the app's
`@napi-rs/keyring*` packages extracted from `app.asar` (native `.node`
symlinked from `app.asar.unpacked`) — and runs that instead. The key
changes with the bundle, so a ZCode app update rebuilds it. Machines
without os-encrypted credentials (pre-3.18.2) skip all of this.

## Use

**Ask in plain words.** "Review this plan with countersign", "implement it",
"have Codex audit it". The skill runs only the stages you asked for. An audit
covers the whole change on the feature branch, uncommitted and untracked files
included, against the agreed plan. Commits are made as your git identity,
without agent attribution. If the implementer worked in your checkout, the
audit covers **and commits everything uncommitted there**, so park unrelated
edits first. If it worked in an isolated worktree, only its paths are committed.
Push stays yours.

**Claude Code command:** work on a plan in a normal conversation — draft
it, paste it, or point at an existing doc. Then:

```
/countersign docs/plans/foo.md
```

Optional flags (none is needed — the engine resolves
repos and rules itself):

- `--reviewer NAME` — who reviews this plan (see [Providers](#providers)).
- `--implement` — after consensus, the implementer (the drafter unless
  `--implementer` names another) implements the plan in the repos the agents
  identified. Refuses to touch a repo on
  main/master; changes stay uncommitted.
- `--implementer NAME` — who implements. GLM does it in delegate worktrees (see
  [Delegate](#delegate)), Codex and Gemini in isolated ones.
- `--iterations N` — raise the per-invocation review cap (default 5; verify
  rounds default 3). The engine's own flag is `--max-iterations`.
- `--link-repo <path>` — review against exactly these repos for this run;
  repeat the flag per repo. When the plan lives in one of them and the
  project isn't known yet, the set is remembered for that project (see
  below); on a known project it acts as a one-off override and nothing is
  rewritten.
- `--strategy fresh|chained` — reviewer session policy (default `chained`).
  Chained: the reviewer resumes its own session every round — within a run
  and across re-runs — keeping prior rounds' context, which cuts per-round
  token spend and lets it verify its earlier objections were resolved.
  `fresh` re-reviews independently each round (no anchoring on its own prior
  verdicts, at the cost of re-deriving everything every iteration).

### What happens in plan mode when you invoke it

1. The session writes a **context brief** (intent, constraints, decisions
   already made in-chat, out of scope) next to the plan — this is how the
   reviewer inherits your conversation's intent. With Claude Code as the host,
   the revising claude gets the fuller picture by forking the conversation that
   invoked the run — automatic and derived, not a flag: the engine command embeds a nonce that
   identifies exactly which chat triggered it, so re-triggering from the
   same chat reuses its context, and starting a new chat is the one way to
   reset it. (Stale context can therefore only come from staying in an old
   chat — a user decision, by design.) Whether a fork actually happens is
   the measured fork policy (0.9.0): the engine estimates the cost of
   re-sending the transcript versus a fresh reconstruction and picks, with
   the rationale logged and in the report — a cold oversized or
   tool-output-heavy transcript goes fresh automatically.
2. The engine builds a **synthetic workspace** (`~/.countersign/ws/<hash>/`)
   containing links to exactly the repos resolved for this plan's project —
   by default the one repo the plan lives in. The agents see those and
   nothing else; repos from other projects are never linked or mentioned.
3. The loop runs, streaming progress (with a heartbeat) into the command
   output. Each iteration: the reviewer reviews → verdict parsed → blocking/minor
   objections (each with a concrete suggested fix) go to the drafter
   → revised plan written in place (snapshots in
   `<plan-dir>/.countersign/<plan>-history/`). Consensus requires a review
   with zero objections of any severity: an approve-with-suggestions verdict
   gets one more revise round instead of ending the loop.
4. **Product/direction questions stop the loop** and appear in your chat
   with options and the reviewer's recommendation. Answer in plain text;
   the session records your decisions and resumes the loop automatically.
   Decisions are cumulative across rounds — earlier answers persist in the
   plan's history dir, so a later round's answers never erase them.
5. On consensus you get the final plan plus a summary of what changed and
   why, straight from the session that knows the intent.

### Usage limits (5-hour and weekly plan windows)

- A saved order of preference moves on to the next reviewer when one is at its
  limit (see [Providers](#providers)).
- The chained reviewer (default, `--strategy chained`) is the main lever on
  the reviewer's spend: each round resumes the reviewer's own session instead of
  re-reading and re-deriving the plan from scratch, including on re-runs
  after decisions or rate limits.
- The drafter/fixer fork-vs-fresh choice is also automatic (`--fork-policy
  auto`, 0.9.0): the engine measures the invoking transcript (size,
  tool-output fraction) against the fresh-session reconstruction and forks
  only when forking is estimated to be the cheaper path within a 1.5x
  indifference margin. The decision and its numbers are logged and land in
  the run report (`fork_decision`).
- A pre-run cost estimate is logged before the loop starts; per-agent token
  totals are reported in the final summary.
- Rate/quota hits back off exponentially (`--max-retries`, default 2;
  `--retry-base-delay`, default 30 seconds, doubling each retry). Codex and
  Gemini get one retry at most, since their limits are windows of hours. A spent
  window exits `rate-limited` with all state persisted (plan snapshots,
  reviews, sessions) — re-running later continues from the last iteration
  instead of re-spending the earlier ones.
- Every agent call has a per-call timeout, `--timeout` (default 1800
  seconds, i.e. 30 minutes; `--heartbeat`, default 30 seconds, paces the
  in-flight progress lines). Revise and fix calls re-emit or rework a whole
  document, so their window grows with its size: one extra `--timeout` per
  40,000 characters, capped at 6x. A call that hits the limit ends the run
  with outcome `error`.
- `--implement` is the budget-dominating pass; it is opt-in for that reason.

## Delegate

The `delegate` skill (`skills/delegate/SKILL.md`, backed by
`scripts/delegate.py`) hands one well-specified task to GLM through the
headless ZCode CLI, so the output tokens are spent on the z.ai coding plan
instead of the Anthropic plan. The session writes a brief (goal, read
first, numbered steps, do-not, checks, exact final reply) and MUST review
the result — GLM's own report is never verification.

```
python3 scripts/delegate.py run --brief brief.md [--repo <path>]...
                                        # GLM implements in an isolated
                                        # worktree (branch glm/<run-id>)
             status|resume <run-id>     # persisted state / continue the
                                        # same GLM session after a limit
             apply <run-id>             # land the diff UNCOMMITTED
             clean <run-id>             # remove worktree + branch
```

Properties, in brief:

- **Isolation.** Every run edits a dedicated git worktree per `--repo`
  (default: the repo containing the current directory); the caller's tree
  is untouched until `apply` (which refuses overlapping uncommitted changes
  unless given `--force`), `clean` refuses while unapplied work remains in
  the worktree (`--force` discards it), and nothing is ever committed or
  pushed by the runner.
- **Rules, told and enforced (best-effort).** A fixed preamble forbids
  history/branch operations, edits outside the worktree and reading
  secrets; a `git` shim first on GLM's PATH refuses `commit`, `push`,
  `stash`, `rebase`, `merge`, branch switches and friends outright. An
  absolute-path git call bypasses the shim — the report flags committed
  work as `glm_committed` and the diff still covers it. GLM itself runs in
  ZCode's `yolo` permission mode by default (`--mode guarded|edit` narrows
  it).
- **Model and effort.** The headless CLI has no model/effort flag; the
  runner sets the model (default `GLM-5.4`; `--model GLM-5.3` or
  `GLM-5.3-Flash` picks the other models on the coding plans) and the
  reasoning effort (default `high`; `--effort`) in the shared ZCode config
  files under `~/.countersign/zcode-config.lock`, and restores the exact
  originals on every exit path (a key another writer changed mid-run is
  left alone with a loud warning). Both are validated against the provider
  catalog the CLI will load, before anything is edited or spent: a catalog
  that does not list the model refuses the run and names the catalog's
  revision. `model_served` in the report is the
  ground truth read back from the CLI's own rollout record.
- **Quota-aware.** A pre-check on the z.ai usage monitor (key from
  `ZAI_API_KEY` or `delegate.zai_key_file`; never logged) refuses to start
  when the 5-hour window is at/over 60% used or the weekly window at/over
  90% (configurable via `delegate.max_start_share`), carrying both reset
  times. A limit hit mid-run stops with outcome `rate-limited` plus the
  session id (`--on-limit wait` instead sleeps to the real reset time and
  continues). Both windows' shares are recorded before and after the run.
  Without a key the pre-check is skipped (the report says so) and a limit
  surfaces from the CLI's own error.
- **Timeouts, setup and checks.** `--timeout` (default 3600 seconds, one
  hour) bounds each GLM call and each setup or check command; countersign
  passes its own per-call timeout through when it drives the runner.
  `--setup "<cmd>"` runs in the worktree(s) before GLM starts, and a failed
  setup stops the run before any tokens are spent. `--check "<cmd>"` runs
  after GLM finishes; repeat per command, and prefix `<repo-name>:` to
  scope one to a single repo. A failed check never changes the outcome —
  it is reported for your review.
- **One JSON line.** Every subcommand prints exactly one JSON line:
  outcome, per-repo file list (new files as `status: "A"`), GLM's reply,
  check results, `model_served`, quota, usage (the CLI's own token counts,
  when it reports them) and warnings. Exit code 0 means `done` (for
  `status`, that the run exists); `rate-limited`, `timeout`, `failed`,
  `refused`, `interrupted` and `locked` all exit 2.

Since 0.10.0 the engine can also delegate its implement step: with
`--implement --implementer glm` GLM implements in the delegate worktree
and a headless Claude reviews the worktree diff (same verdict schema and
commit gate; blocking objections go back to the GLM session, and on a
clean review the engine applies, commits with the `countersign: verified`
trailer and cleans up). `--verify-reviewer` picks the verify reviewer
explicitly; the default is the model that did not implement.

## Multiple projects on one device

Repo sets are per project, never per device. Resolution order:

1. **Default — zero configuration:** the workspace links exactly the git repo
   the plan file lives in. `/countersign docs/plans/foo.md` in any new repo
   works on first try; nothing from other projects is linked or mentioned.
2. **Multi-repo projects:** when a plan spans repos (e.g. a backend +
   frontend pair), declare the set once:

   ```
   /countersign plan.md --link-repo ~/code/shop_backend --link-repo ~/code/shop_frontend
   ```

   The set is saved to `~/.countersign/config.json` and matched by
   membership: a plan written in either member repo resolves to the whole
   set, so backend plans see the frontend and vice versa. Keys are just
   labels; matching is on resolved repo paths:

   ```json
   {
     "projects": {
       "shop": {
         "repos": ["~/code/shop_backend", "~/code/shop_frontend"]
       }
     }
   }
   ```

   A `--link-repo` on a project that's already known is a deliberate one-off
   override (e.g. narrow a backend-only plan) and does not rewrite the saved
   entry.
3. **Safety net:** if the plan's own repository ends up absent from the
   resolved workspace (stale config, wrong paths), the run emits a loud
   warning that the chat surfaces verbatim. The old flat device-wide `repos`
   array (pre-0.4) is migrated into a project entry on first use — it applied
   one repo set to every plan on the device, which linked the wrong repos
   when switching projects.

## Project review rules (per repo, versioned with the code)

If the repo containing the plan has `agent-review-rules.md` at its root,
those rules are added to the built-in invariants (test-coverage rationale,
no direct production rollout, no unverified repo assumptions) and
violations are always blocking. `--review-rules <file>` names a rules file
explicitly; `--replace-default-rules` uses it alone instead of on top of
the built-ins.

## Repo layout

| Path | Purpose |
|---|---|
| `skills/countersign/SKILL.md` | The countersign skill: opt-in Review (Conductor check-in), role-routed Implement, and 4-phase deliberative Audit. |
| `commands/countersign.md` | The `/countersign` command: opt-in stepped plan review with per-round Conductor check-in. |
| `scripts/countersign_loop.py` | The engine CLI: role resolution, agent invocation, retries/rate limits, lock/signal handling, and stage dispatch. |
| `scripts/pipeline_roles.py` | Role & target alias resolver (`drafter`, `reviewer`, model/company names), hard no-self-audit check, state persistence (`review-state.json`, `impl-state.json`, `audit-state.json`, `audit-lessons.json`), and deliberative audit prompts/parsers. |
| `scripts/pipeline_stages.py` | Stepped Conductor review, role-routed implementation, and 4-phase deliberative audit. |
| `scripts/providers.py` | One adapter per CLI: finding it, sign-in check, read-only and editing calls, cleanup. The stages never test for a provider's name. |
| `scripts/selection.py` | Who reviews and who audits: named, in progress, saved, implied or asked; and the priority order on usage limits. |
| `scripts/workspaces.py`, `scripts/schemas.py` | The isolated read-only and writable checkouts; the reply schemas. |
| `scripts/codex_client.py` | Headless Codex (`codex exec`): command line, JSON Lines, strict schemas, failures and reset times. |
| `.claude-plugin/`, `.antigravity-plugin/` | Plugin manifests. Codex reads the Claude Code one. |
| `scripts/agy_client.py` | Headless Antigravity CLI (`agy -p`) adapter: catalog/model resolution, quota tracking, and the guard installed in its checkouts. |
| `scripts/agy_readonly_guard.py` | `PreToolUse` allowlist guard for `agy` (`--mode readonly` for reviews/audits; `--mode write` for worktree-confined edits blocking `.git`, `.agents`, `.gemini`, secrets, and `run_command`). |
| `scripts/zcode_common.py` | Shared ZCode-CLI helper layer (resolver, provider env, healing, model/effort descriptors, rate-limit markers, heartbeat-wrapped subprocess run, JSON/usage extraction) used by the engine and the delegate runner. |
| `scripts/delegate.py` | The delegate runner: one GLM task per isolated worktree, git shim, model/effort under lock, z.ai quota pre-check, one JSON line. |
| `skills/delegate/SKILL.md` | The delegate skill: brief template, running the runner, the mandatory review, apply/clean. |
| `tests/test_role_routing.py` | Unit tests for role/company/model alias resolution, hard no-self-audit enforcement, Conductor briefs, and deliberation/fix-check parsers (zero model spend): `python3 tests/test_role_routing.py` |
| `tests/run_pipeline_e2e.py` | End-to-end tests for stepped Conductor review, Gemini isolated implementer, 4-phase deliberative audit (both directions + dispute + self-audit refusal), and `--drafter gemini` host portability (zero model spend): `python3 tests/run_pipeline_e2e.py` |
| `tests/test_agy_hook.py`, `tests/test_agy_client.py`, `tests/run_gemini_e2e.py` | Unit & E2E suites for the Antigravity CLI guard (readonly + write modes), client, and Gemini reviewer (zero model spend). |
| `tests/run_providers_e2e.py`, `tests/test_codex_client.py` | Every ordered pair of Claude, Codex and Gemini through review, implement and audit; provider choice, priority, preflight; the Codex client (zero model spend). |
| `tests/live_codex.py` | Opt-in live check of Codex. Needs a signed-in Codex CLI and spends a few small turns. |
| `tests/run_delegate_e2e.py` | Delegate runner e2e test with a stub ZCode (zero model spend): `python3 tests/run_delegate_e2e.py` |
| `tests/run_e2e.py` | End-to-end engine test with stub agents (zero model spend): `python3 tests/run_e2e.py` |
| `tests/test_zcode_keyring_launch.py` | Unit tests for the os-keyring launch-dir shim against a fake app layout incl. a format-true asar (zero model spend): `python3 tests/test_zcode_keyring_launch.py` |
| `tests/test_zcode_catalog.py` | Unit tests for the provider-catalog resolution (highest revision wins, ties and unreadable copies, endpoint scoping, the env pin) and the rule resolution that mirrors the CLI (zero model spend): `python3 tests/test_zcode_catalog.py` |
| `tests/stub_claude.py`, `tests/stub_codex.py`, `tests/stub_zcode.py`, `tests/stub_agy.py` | Fake `claude`, `codex`, `zcode`, and `agy` CLIs used by the zero-spend E2E harnesses. |
| `examples/` | Two miniature plans for a health endpoint: `mini-plan.md` deploys straight to production with no new tests, `mini-plan2.md` adds a pricing decision only the human can make. |
| `docs/plans/` | Design docs: `countersign-skill.md`, `glm-delegate.md`, `gemini-reviewer.md`, `conductor-and-role-pipeline.md`, and `codex-backend.md`. |
| `docs/zai-support-report-2026-10-19.md` | Support report to z.ai on the headless CLI's `project_token_login_failed` login failure. |

## Migrating from the terminal launcher (v0.1)

The `launch.sh` / `install.sh` terminal workflow is removed — the plugin is
the only interface now. If you installed the old global `countersign`
command, delete `~/.local/bin/countersign` and `countersign.cmd`. Existing
workspaces under `~/.countersign/ws/` are reused as-is by the plugin.

## Safety properties

- **Hard no-self-audit rule:** the implementer can never also audit its own implementation (`invalid-role-pairing` refuses up front before touching files or spending quota).
- **Isolated auditor fixes:** auditor fixes apply in an isolated/snapshotted worktree first; if the implementer disagrees in Phase D (`audit-fix-disputed`), nothing is applied to your checkout or committed.
- Product/company-direction decisions always stop for the human.
- Audit/verify auto-commits refuse main/master BEFORE staging anything, and only happen after a clean audit/review; plan review and implement stages never commit.
- Git push is never automated.
- The engine commits as the user's git identity with no agent attribution;
  reviewer minor notes ride the commit message for the record.
- API keys are never written to logs, stdout, or files.
- Unparseable reviewer output is never approval: a reply that is not valid
  JSON is re-asked once with a stricter instruction (`--review-parse-retries`,
  default 1), and if it is still unreadable it counts as a blocking
  objection - and in verify mode, an unreadable review refuses to commit.
- Plan revisions are written atomically (temp file + rename): a run killed
  mid-write leaves the previous version or the new one, never a truncated mix.
- A run killed by SIGTERM/SIGHUP unwinds cleanly (`interrupted`, lock
  released); after SIGKILL, the next run automatically takes over the lock
  when its recorded holder PID is dead - no manual lock cleanup.
- A revision that comes back a fraction of the plan's size is treated as a
  truncated output turn, not a revision: the engine re-asks once, then stops
  with `revise-truncated` leaving the plan untouched at its last good state.
  (Each revise round re-emits the FULL document, so plans near/above ~100KB
  outgrow a single output turn — split them; the engine also warns up-front
  and scales the revise timeout with document size.)
