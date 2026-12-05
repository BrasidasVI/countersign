INTENT
- The owner wants Claude Code sessions to outsource well-specified implementation tasks to GLM-5.3
  through the headless ZCode CLI, so the work's output tokens are spent on the z.ai coding plan
  rather than the Anthropic plan. Motivated by a 2026-10-22 build where the Claude session drove
  GLM by hand with an ad-hoc shell script and reviewed each phase (numbers in the plan's Problem).
- Source of truth: the countersign plugin. Its engine already drives ZCode headlessly (as a
  reviewer); this adds a second skill, `delegate`, reusing those helpers.

CONSTRAINTS
- ZCode 0.16.9 headless CLI: no --model / effort flags. Model = ~/.zcode/cli/config.json model.main;
  effort = ~/.zcode/v2/config.json provider.<p>.models.<m>.reasoning.defaultVariant. Both files are
  shared with the ZCode desktop app and the countersign engine.
- --disallowed-tools removes whole tools only (no command patterns), so git rules can't be enforced
  through it.
- z.ai usage monitor shape verified live 2026-10-22 (in the plan). The desktop-config key was refused
  by the monitor endpoint; a separate API key works.
- Coding-plan catalog today: GLM-5.3 and GLM-5.3-Flash.
- Engine behaviour and verdict schema must not change; the CLI only gains the section-5 options, and with
  none given it behaves exactly as today; tests/run_e2e.py must stay green.

DECIDED (owner, final)
- Lives in the countersign plugin as a skill + script.
- Includes: usage-limit monitoring, rules against committing (GLM never commits/pushes), work in a
  separate git worktree, configuration for model and effort.
- The Claude session always reviews GLM's work before it is integrated.
- Nothing is pushed automatically, ever.
- Countersign's implementation step can be done by Claude or GLM (owner, 2026-10-22). When GLM
  implements, Claude reviews by default; the reviewer is always the other model unless overridden.
- Default reasoning effort for delegated work: high. --on-limit default: return.

OUT OF SCOPE
- Other providers/models; parallel delegate runs; automatic merging into the caller's branch;
  changing the consensus loop.
