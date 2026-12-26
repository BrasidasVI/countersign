---
description: Review a plan with a second AI provider (Codex, Gemini, GLM or Claude), round by round, with this session as conductor. Review only; implementation and audit are strictly opt-in.
argument-hint: <plan-file.md> [--reviewer codex|gemini|glm|claude] [--iterations N] [--auto-loop]
allowed-tools: Bash, Read, Write, Edit, Glob, Grep, AskUserQuestion
---

# /countersign - plan review

Arguments: `$ARGUMENTS`

Read `${CLAUDE_PLUGIN_ROOT}/skills/countersign/SKILL.md` and follow its
**Stage 1 - Review**, with these fixed:

- The host is Claude Code: `--drafter claude`, the engine as a background task,
  and a new `--fork-invocation-nonce` for every call.
- The arguments are one plan file (ask which one if it is missing), then
  optionally `--reviewer` (pass it on), `--iterations N` (the engine's
  `--max-iterations`) and `--auto-loop` (instead of `--step`).
- This command reviews and nothing else. Implement or audit only if the user
  asked for that too, by the other stages of the same file.
