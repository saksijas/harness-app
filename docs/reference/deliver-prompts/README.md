# Deliver's prompts (reference)

Deliver was Switchboard's fixed pipeline (plan, plan approval, build, freeze,
validate, review, publish) until 031 Task 14, when composed tasks (design B)
replaced it. These are its prompt texts, kept as reference for
`switchboard/src/switchboard/compose/prompt.py`: the orchestrator now writes
its agents' briefs itself, and what these prompts asked of the Planner, the
Builder and the Reviewer is a good source for those briefs and for the
composition rules. Nothing loads these files any more.

Each file, with the path it had:

- `plan-v1.md`: the Planner's prompt (was `switchboard/src/switchboard/workflow/prompts/plan-v1.md`)
- `revision-v1.md`: the Planner's revision after the operator's changes (was `switchboard/src/switchboard/workflow/prompts/revision-v1.md`)
- `build-v1.md`: the Builder's prompt (was `switchboard/src/switchboard/workflow/prompts/build-v1.md`)
- `fixup-v1.md`: the Builder's fix of a branch Core could not freeze (was `switchboard/src/switchboard/workflow/prompts/fixup-v1.md`)
- `correction-v1.md`: the Builder's correction after a failed validation or review (was `switchboard/src/switchboard/workflow/prompts/correction-v1.md`)
- `review-v1.md`: the independent Reviewer's prompt (was `switchboard/src/switchboard/workflow/prompts/review-v1.md`)
- `rereview-v1.md`: the Reviewer's re-review of a correction (was `switchboard/src/switchboard/workflow/prompts/rereview-v1.md`)
- `strings.md`: Core's sentences those templates were filled with (`FIXUP_KINDS`, `FIXUP_CONFLICTS_PUSHED`, `CORRECTION_SOURCES`, `DELTA_KINDS`; were in `switchboard/src/switchboard/workflow/prompting.py`)

`restart-v1.md` and `followup-v1.md` stay in `workflow/prompts/`: stack reviews
use them (a stalled review step's restart, a follow-up after an unreadable
verdict). So do `helper-*-v1.md` and `stack*-v1.md`.

`$name` placeholders are `string.Template` fields that `prompting.py` filled
from the workflow's rows; the fenced `$data` block carried the brief, the plan
and the other untrusted text.
