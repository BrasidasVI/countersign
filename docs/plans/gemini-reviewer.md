# Gemini reviewer: replace the ZCode CLI harness with a direct Gemini API client

**Status:** proposed plan, NOT implemented (written 2026-11-22, against countersign 0.10.1).
**Direction (human decision):** the reviewer becomes **Gemini 4 Neon** via the **Gemini API directly** — pay-as-you-go, no subscription, no z.ai account, fully headless. The ZCode CLI is **replaced as the harness** for the reviewer path, not wrapped around. The GLM implementer/delegate feature is **retired from active use** (Claude implements going forward) but stays in the codebase, so returning to z.ai is a settings flip, not a rewrite. Gemini runs **require an API key in the secrets file** (`~/.countersign/.env`, `.env` format): no key → hard fail, no fallback. All secrets this plugin consumes are **consolidated into that one file** (§5.5).

---

## 1. Motivation

- GLM review runs on a z.ai coding-plan subscription whose headless auth has been repeatedly fragile — the 0.9.x–0.10.1 hardening wave exists because of it: provider-catalog pins (0.9.3/0.9.4), project-token login failure mapping (0.9.5), the delegate skill (0.10.0), and the os-keyring launch shim (0.10.1).
- Gemini 4 Neon is billed proportionally ($3/M input, $15/M output, 1M context, paid tier via AI Studio — no subscription) and needs no account OAuth at all: one API key.
- The whole zcode harness (bundle resolution, keyring shim, catalog env pins, config healing, `zcode login` state) exists to serve a subprocess contract that a direct HTTPS call can replace for the reviewer role.

## 2. Goals

1. Default reviewer = Gemini 4 Neon through a **direct Gemini API client** inside the engine (stdlib-only, no new binary, no new CLI contract).
2. Reviewer choice is a **configurable setting**: `countersign.reviewer: "gemini" | "glm"` in `~/.countersign/config.json` (+ a `--reviewer` flag). `glm` keeps today's zcode path byte-for-byte — the z.ai switch-back is a settings change.
3. GLM implementer (`--implementer glm`, delegate.py, delegate skill) stays functional but **dormant**: demoted in docs to the legacy/switch-back path; default implementer remains claude.
4. Consensus-loop semantics preserved: verdict schema, `parse_verdict`, parse-retry, iteration loop, blocking/minor/open-question handling, review rules, verify stage, commit gate — unchanged.
5. Chained reviewer strategy still works across rounds and across re-runs (rate-limit/open-question resumes).
6. **Hard key requirement:** a `gemini` reviewer run fails fast unless a Gemini API key is resolvable from the secrets file (`~/.countersign/.env`, `.env` format; `GEMINI_API_KEY` env var overrides) — never a silent fallback to glm/z.ai or a degraded run.
7. **One secrets file:** every secret this plugin consumes lives in `~/.countersign/.env` — `GEMINI_API_KEY`, `ZAI_API_KEY` (z.ai quota monitor, delegate path), and the legacy `ZCODE_API_KEY` — replacing scattered locations (`delegate.zai_key_file`, bare env reliance). The zcode CLI's own OAuth credentials stay CLI-managed (§5.5): the CLI binary reads them directly and cannot consume a `.env`.

## 3. Non-goals

- Tool use for the Gemini reviewer (read-only repo exploration during review). The gemini reviewer is text-only: plan/diff/rules are **inlined** into the prompt (the claude reviewer branch already demonstrates this transport). Accepted trade-off; a function-calling read loop can come later.
- Removing the zcode/delegate code. It stays, unused by default.
- Gemini as implementer.
- Any change to delegate.py's GLM implement behavior (briefs, worktree/apply/clean, git shim, checks). The one deliberate delegate.py touch is the secrets source for the quota pre-check (§5.5) — behavior-preserving.

## 4. Grounding facts from exploration (current architecture)

| Fact | Where |
|---|---|
| Consensus reviewer is hardwired to `call_zcode`, no selector | `scripts/countersign_loop.py:893-907` |
| Agent boundary: `AgentResult{ok, text, session_id, usage, stderr, rate_limited, model}` | `countersign_loop.py:433-441` |
| Reviewer chaining persists `sessionId` in `review-iter-*.json` / `verify-review-iter-*.json` and re-seeds on re-run | `countersign_loop.py:1218-1227`, `1964-1976`, write at `2045-2047` |
| Retry/backoff wraps every agent call on rate/quota signals | `_invoke_with_retries`, `countersign_loop.py:443-466` |
| Claude reviewer transport: diff **inlined** into the prompt (no attach) | `review_verify_diff`, `countersign_loop.py:1827-1847` |
| Verify reviewer selectable only `{glm, claude}`, default = counterpart | `countersign_loop.py:2795-2798`, resolution `2958-2959` |
| Config resolution chain: flag → `~/.countersign/config.json` (`countersign.implementer`) → default | `countersign_loop.py:2951-2959` |
| z.ai key-file pattern to mirror for the Gemini key | `delegate.zai_key_file`, `scripts/delegate.py:616-632` |
| Heartbeat logging pattern for long calls | `scripts/zcode_common.py:56-92` |
| Usage buckets keyed by agent (`claude`/`zcode`) | `countersign_loop.py:1158`, `1904`, `2017-2025`; `zcode_usage_entry` = passthrough (`zcode_common.py:640-646`) |
| `~/.zcode/cli/config.json` etc. are mode 664 → the API key must never live there | measured 2026-11-22 |
| No existing `.env` convention in the repo (no dotenv dependency, no `.gitignore` entry, no `.env` file anywhere); the secrets precedent is a key file referenced from config | repo grep 2026-11-22; `delegate.zai_key_file`, `scripts/delegate.py:617-626` |

Target model: **`gemini-4-neon`** — $3/$15 per M tokens, 1M ctx, paid tier only, via `https://generativelanguage.googleapis.com/v1beta/…` (an OpenAI-compatible endpoint also exists, but this plan uses the native `generateContent` API since the harness is being replaced anyway). Exact API id (may carry a `-preview` suffix) is confirmed in step 0.

## 5. Design

### 5.1 New module `scripts/gemini_client.py` (stdlib-only)

```
call_gemini(prompt, *, cfg, attach_text=None, session=None, timeout) -> AgentResult
```

- `POST https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent`, header `x-goog-api-key: <key>`.
- Body: `contents` = the persisted turn list (chained) or a single user turn (fresh); prompt + `attach_text` (plan file / patch) composed into the turn text.
- `generationConfig.responseMimeType: "application/json"` → verdict JSON reliability (fewer parse retries).
- Response mapping: `candidates[0].content.parts[*].text` → `text`; `usageMetadata` (promptTokenCount / candidatesTokenCount / thoughtsTokenCount / totalTokenCount) → `usage` dict; `modelVersion` → `AgentResult.model`.
- Errors: HTTP 429 or `RESOURCE_EXHAUSTED` → `rate_limited=True` (feeds the existing `_invoke_with_retries` backoff); 401/403 → hint "check GEMINI_API_KEY / countersign.gemini_key_file"; 404 model → hint "check countersign.gemini_model"; other errors → stderr text. Key is never logged.
- Request timeout = `cfg.timeout`; heartbeat progress lines reuse the `zcode_common._run` pattern.

### 5.2 Stateless sessions (chaining without a server)

A Gemini "session" is a **persisted turn list** in the run's history dir: `reviewer-session-<token>.jsonl`. The `sessionId` field written into `review-iter-*.json` / `verify-review-iter-*.json` becomes a token for that file, so **no chaining/seeding logic changes** (`countersign_loop.py:1218-1227`, `1964-1976` keep working). Resume = load the turn file, append the new user turn, call, append the model turn back. `--strategy fresh` = single-turn requests, no store.

### 5.3 Reviewer selection

- New `--reviewer {gemini,glm}` flag; default from `countersign.reviewer` (default `gemini`).
- `reviewer()` (`countersign_loop.py:893-907`) dispatches: `gemini` → `call_gemini` (plan text inlined), `glm` → `call_zcode` exactly as today (attach transport, keyring shim, all of it).
- Verify stage: `--verify-reviewer {gemini,glm,claude}`, default `gemini`; `review_verify_diff` gains the gemini inline branch next to the claude inline branch; zcode keeps `--attach`.
- Same-family warning via a family map `{claude, glm→zai, gemini→google}` (`countersign_loop.py:1960-1962`, `2996-3000`).
- **Key source — hard requirement:** `~/.countersign/.env`, a standard `.env`-format secrets file (e.g. `GEMINI_API_KEY=…`), mode 0600 expected (warn if wider), parsed by a small stdlib loader (`scripts/cs_dotenv.py`, shared by the gemini path, the legacy glm/delegate path, and preflight) — no python-dotenv dependency, and the file lives outside any git repo so there is nothing to gitignore. A plain `GEMINI_API_KEY` env var overrides the file (tests/CI convenience). **No key in either place → hard fail:** `--reviewer gemini` / `countersign.reviewer: "gemini"` aborts in preflight (or before any agent call in a direct run) with an error naming `~/.countersign/.env`; it never falls back to glm/z.ai silently. The key never lands in any zcode config file. (The earlier `countersign.gemini_key_file` idea is dropped — the secrets-file path is fixed, not configured.)
- Config keys: `countersign.gemini_model` (default `gemini-4-neon`).

### 5.4 Preflight, labels, usage

- Preflight probes **only the configured reviewer's** path: gemini → resolve the key from `~/.countersign/.env` / `GEMINI_API_KEY` (**missing key = hard preflight failure**) + one tiny live `generateContent` probe; glm → today's zcode probes. When `reviewer=gemini`, zcode resolution (`resolve_zcode_cmd`, keyring shim, catalog env) is skipped entirely — a gemini run has no zcode dependency.
- Usage/labels: reviewer tokens land in a `gemini` bucket (new) vs the existing `zcode` bucket for glm; `agent_models` records `modelVersion` ground truth for gemini (`note_reviewer_model`, `countersign_loop.py:945-958`).
- Rate-limit wording on the gemini path genericized (no "5h/weekly coding-plan window" phrasing; Gemini limits are per-minute/day + spend limits) (`record_failure`, `countersign_loop.py:961-968`).

### 5.5 Secrets consolidation (`~/.countersign/.env`)

One 0600 file holds every secret this plugin consumes. Loaded by `scripts/cs_dotenv.py` (stdlib parser: `KEY=VALUE`, `#` comments, optional quotes); **real environment variables still win** over file entries, so CI/test overrides keep working.

| Secret | Purpose / consumer | Today | After |
|---|---|---|---|
| `GEMINI_API_KEY` | Gemini API auth (`gemini_client`) | — (new) | `.env` (required for gemini runs; env override) |
| `ZAI_API_KEY` | z.ai usage-monitor quota pre-check (`scripts/delegate.py:616-632`) | bare env var or `delegate.zai_key_file` key file | `.env`; `delegate.zai_key_file` deprecated but still honored last, with a deprecation warning |
| `ZCODE_API_KEY` | legacy z.ai API key — injected as child env on the glm path (`countersign_loop.py:488-489`, `delegate.py:876-878`); **inert on CLI ≥ 0.16.9**, which ignores it | bare env var / `zcode_api_key()` v2-config probe (`scripts/zcode_common.py:473-495`) | `.env` (kept for downgrade compat); resolution: real env → `.env` → v2-config probe |
| z.ai OAuth credentials + `zcodejwttoken` | the zcode CLI binary's own login state (`zcode login`) | `~/.zcode/v2/credentials.json` (OS-keyring encrypted) | **stays put** — the CLI reads that file/keyring directly and cannot consume a `.env`; exporting keyring-encrypted OAuth tokens into a plaintext file would be a security downgrade with no functional gain. `.env` carries only a `#` comment pointing at that path. |

Migration is one manual edit (README documents the exact key list); preflight logs **which secret names** it resolved and which are missing — never values. Nothing else in the plugin stack holds secrets: `~/.countersign/config.json` is projects/settings only (verified 2026-11-22).

### 5.6 Cost accounting (spend per `/countersign` run)

The pipeline mostly exists: every agent call returns a usage dict (zcode CLI `usage` passthrough, claude CLI JSON `usage`, Gemini `usageMetadata`), and the engine accumulates per-agent token totals into `report.usage` (init `countersign_loop.py:1158`, accumulated at `1243` and verify `2017-2025`), emitted in the final stdout JSON report. What's missing is only the dollars:

- **Price table** `countersign.cost_per_mtok` (config override wins; built-in default for `gemini-4-neon`: `{input: 3.0, output: 15.0, cached_input: 0.15}`). Claude/GLM entries are optional and only priced when that side is API-billed — a subscription-billed headless claude has no meaningful marginal token cost, so its report entry stays tokens-only with a `priced: false` marker.
- **Usage mapping:** Gemini `promptTokenCount` → input, `candidatesTokenCount + thoughtsTokenCount` → output (thinking bills at output rate), `cachedContentTokenCount` → cached_input. Claude: `input_tokens` / `output_tokens` / `cache_read_input_tokens` / `cache_creation_input_tokens`. GLM: whatever fields the CLI reports (input/output when present).
- **New outputs:** `report.estimated_cost_usd` (total + per-agent) in the stdout JSON and history-dir summary; a per-iteration log line (`iteration 2: reviewer ≈ $0.31, drafter ≈ $0.08`); and an append-only `usage.jsonl` in the history dir — one entry per agent call (iteration, agent, model, token split) — so spend-until-consensus is exactly reconstructable across resumed runs (history-dir snapshot numbering already continues across re-runs, `countersign_loop.py:1208-1212`).
- Always labeled **estimated**: listed prices, no tier/routing effects, caching handled only via the cached-token field.

## 6. Implementation steps

0. **Live smoke test (gates everything, no repo changes):** with a real key — `GET /v1beta/models` to pin the exact id; one minimal `generateContent` verifying verdict-shaped JSON, usage fields, error body shape.
1. **`scripts/gemini_client.py` + `scripts/cs_dotenv.py`** per §5.1–5.2 and §5.5: the shared stdlib `.env` loader (parse, 0600 check, real-env-wins precedence, resolve-or-hard-fail helper used by preflight and runs).
2. **Secrets consolidation (§5.5):** wire `cs_dotenv` lookups into `scripts/delegate.py` (`ZAI_API_KEY`: real env → `.env` → legacy `delegate.zai_key_file` with a deprecation warning) and `scripts/zcode_common.py` (`ZCODE_API_KEY`: real env → `.env` → v2 probe); migrate the live values into `~/.countersign/.env` (0600); README documents the key list.
3. **`scripts/countersign_loop.py`** per §5.3–5.6: Config fields (`reviewer`, `gemini_model`, `cost_per_mtok`; `verify_reviewer` default `gemini`), `--reviewer` flag, `reviewer()` dispatch, `review_verify_diff` inline branch, usage buckets, preflight gating, wording, cost accounting (`estimated_cost_usd` + per-call `usage.jsonl`). Delegate/GLM section (`2250-2520`): **no functional changes** (`scripts/delegate.py`'s only touch is the §5.5 secrets source).
4. **Docs/labels/version:** `commands/countersign.md`, `skills/countersign/SKILL.md`, `skills/delegate/SKILL.md` (mark legacy/switch-back), `README.md` (config setup, the `.env` secrets schema per §5.5, cost note, glm rollback section), `.claude-plugin/plugin.json` + `marketplace.json` descriptions ("Gemini 4 Neon reviews, headless Claude revises"). Version bump `0.10.1 → 0.11.0`.
5. **Tests** (all zero-spend, §7).

## 7. Tests

- **New `tests/stub_gemini.py`:** local stdlib HTTP server speaking `generateContent` — returns verdict JSON + `usageMetadata` + `modelVersion`; scriptable rate-limit / invalid-JSON / error responses. Engine e2e reaches it via a test-only base-URL override (env var, e.g. `COUNTERSIGN_GEMINI_BASE_URL`).
- **New `tests/test_gemini_client.py`:** request shape (URL/headers/body, key redaction in any log/error text), response mapping, error mapping (429 → rate_limited; 401 → key hint; 404 → model hint), turn-store round-trip and resume, fresh = single turn, `.env` loader (parse incl. comments/quotes, real-env-wins precedence, missing file/key → the hard-fail error naming `~/.countersign/.env`, 0600 warning) plus the §5.5 secret resolutions: `ZAI_API_KEY` order incl. the `delegate.zai_key_file` deprecation warning, and `ZCODE_API_KEY` env → `.env` → v2 probe. Cost mapping (`usageMetadata` → input/output/cached) and dollar math incl. `cost_per_mtok` config override and the subscription (unpriced) marker.
- **`tests/run_e2e.py` new scenarios:** gemini reviewer consensus (fresh + chained across a simulated re-run; run report carries `estimated_cost_usd` matching the stub's token totals × the price table, and `usage.jsonl` has one entry per call); gemini verify over a claude-implemented diff (inline transport); gemini rate-limit → outcome `rate-limited`; missing key → hard failure naming the secrets file (run aborts before any agent call, zero tokens spent, no fallback); parse-retry on invalid verdict JSON; `--reviewer glm` still passes the existing zcode-stub scenarios untouched.
- **Must stay green, unchanged:** `tests/run_delegate_e2e.py` (dormant delegate path), `tests/test_zcode_keyring_launch.py` (zcode shim machinery kept for switch-back).

## 8. Verification

1. All suites green: gemini client unit, keyring unit, `run_e2e.py`, `run_delegate_e2e.py`.
2. Live: `--preflight` with a real key (probes the gemini path only), then one tiny 2-iteration consensus run on a scratch plan in `/tmp`; confirm the run report shows `gemini-4-neon` under `agent_models`, usage in the gemini bucket, and `estimated_cost_usd` consistent with the token totals (~$0.5–2 per run at $3/$15 per M).
3. Negative: with `~/.countersign/.env` temporarily renamed away and `GEMINI_API_KEY` unset, `--reviewer gemini --preflight` hard-fails with the secrets-file hint, and a normal run exits before any agent call (zero tokens spent); restore afterwards.
4. Secrets audit: after the §6 step-2 migration, `~/.countersign/.env` holds all plugin secrets (0600); `~/.countersign/config.json` contains no secret values; `delegate.zai_key_file` unset (or only referenced as deprecated); preflight prints resolved secret **names** only — never values.
5. Switch-back proof: set `countersign.reviewer: "glm"` → `--preflight` exercises the old zcode path unchanged (its auth still comes from `zcode login`, not `.env`); flip back to `gemini`.
6. Confirm zero zcode subprocesses during a gemini run (no `zcode-launch` access, no `~/.zcode` reads).

## 9. Risks / trade-offs

- **Text-only reviewer:** loses the zcode reviewer's read-tools repo exploration; review quality depends on what the prompt inlines (full plan, full diff, review rules). Mitigation later: a gemini function-calling loop with read-only tools (non-goal for now).
- **Stateless chaining stores transcripts** in the history dir (already a persistent per-run record); size is bounded by run length.
- **Model id drift:** Google renames/routes models periodically (e.g. automatic routing of older ids); `countersign.gemini_model` is a setting, and the 404 hint points at it.
- **Missing key is a designed hard stop** (goal 6): no silent fallback; the error names `~/.countersign/.env` so recovery is one file edit.
- **Secrets at rest in one plaintext file:** `~/.countersign/.env` is 0600 and outside any git repo, but it is still plaintext — unlike the keyring-protected zcode OAuth state, which deliberately stays put (§5.5). Mitigations: names-only logging, loader never prints values, and the file is unreachable to git by construction.
- **Rollback:** `countersign.reviewer: "glm"` restores today's behavior; delegate path untouched.
