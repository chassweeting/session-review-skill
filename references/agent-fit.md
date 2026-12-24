# Agent fit: was the coding agent used effectively?

Use this guide when the user asks for `agent fit`, `holding it right`, or a configuration checklist.

Return a compact table with columns `Check | Verdict | Evidence and next move`.

Use verdicts `Keep`, `Change`, `Experiment`, or `Unknown`. Do not score the user.

## Checks to evaluate

- **Model and routing:** Distinguish the requested model or Auto profile from the model that actually ran each consequential stage. Did a model switch solve a specific obstacle, or did the same model succeed once it got better evidence?
- **Reasoning effort:** Inspect recorded per-stage usage, not model defaults. Name the specific decision where more reasoning might help. Missing inputs, an unchecked diff, or a blocked tool are not evidence of insufficient effort.
- **Mode and handoffs:** Did exploration, implementation, and user-dependent blockers benefit from the mode in use? Identify a concrete handoff or stop condition rather than prescribing "more" or "less" autonomy in general.
- **Context and task framing:** Were the objective and acceptance criteria clear? After an interruption or compaction, did the agent recover the right task and revision? Separate user choices from agent follow-through.
- **Tools, skills, and delegation:** Did the agent use the cheapest adequate source of evidence? Would an available independent reviewer or tool have answered a question the chosen approach missed? Do not reward tool use for its own sake or assume broader permissions would have helped.
- **Verification:** Did checks exercise the requested behavior on the revision claimed? Name the smallest missing check, or the successful check to retain.

## Evidence and intervention standards

- Tie every verdict to a specific stage or event.
- **`Keep`** requires affirmative evidence of fitness, not just eventual recovery.
- **`Change`** requires a concrete, usable intervention (exact command, test scenario, or paste-ready instruction), when to use it, and its pass condition. "Verify more" is not an intervention.
- **`Experiment`** (after a consequential model miss where an alternative is untested and worthwhile): specify the baseline, a single supported model or effort change, the same starting revision and task, and a success criterion fixed before either run. Use `Unknown` if no useful comparison exists. Do not prescribe a permanent default from one run.
- Verify any suggested CLI command against current CLI documentation, and distinguish today's options from options evidenced in the historical run.
- Do not change settings or invent a skill edit just to express an agent-fit finding.
