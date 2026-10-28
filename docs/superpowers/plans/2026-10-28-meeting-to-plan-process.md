# Meeting to plan: the planning process as a reusable skill

**Summary.** The operator spent about 4 hours (09:22 to 13:12) getting from a meeting
transcript (the "Oleg transcript") to a set of artifacts: the rulings, a spec, a plan and an ETA.
Most of that time went into steps 2–7. This plan writes the process down as a repo skill
(`meeting-to-plan`), next to `delivery-ledger`. The skill comes with one template per artifact
and a worked example, so the next meeting takes much less time and every claim stays checkable.
No product code changes.

Task: `t_a76eb15ce062` ("Planning process and artifact creation"). Status: plan only, not built.

## 1. Reading of the request

The planner saw only the orchestrator's excerpt of the request. The full text was not in the
worktree: there was no `.switchboard/brief.md`, and the planner's sandbox blocks the state dir
and the `switchboard` CLI. These are the points quoted from the excerpt:

- The process ran from "a meeting (the 'Oleg transcript') to an artifact, a spec, a plan and an
  ETA". It "took about 4 hours (09:22 to 13:12), and most of that went into steps 2–7".
- Step 1, **Intake**: "read the transcript and screenshots and pull out every ruling with its
  timestamp (the call is the source of truth for intent; timestamps let anyone check a quote
  later)".
- Step 2, **Look around before asking**: "search Linear for the canonical ticket (e.g.
  1ALL-3419), its dependencies (1ALL-3428), open/stale PRs and precedent scripts (OLD-2486). The
  useful findings are where the ticket and the call disagree."
- "... (more steps follow in the full brief.)" Steps 3 onward are **not known to the planner**.
  This plan assumes they cover, in some order: reconcile the conflicts and ask only what is
  still open; write the spec; write the plan; estimate the ETA; and hand off. See §7.

How this reads: the operator wants the next "meeting to plan" run to be **repeatable and
fast**. The process should be written down once, with clear outputs, so that a person or an
agent can follow it. Steps 2–7 should cost minutes, not hours. The two principles in the
excerpt carry through every artifact:
1. **The call is the source of truth for intent, and every ruling keeps its timestamp.**
2. **Look before you ask.** The valuable findings are the places where the ticket and the call
   disagree.

## 2. What exists in harness-app (grounding)

- `.claude/skills/delivery-ledger/SKILL.md` is the repo's one operator-facing process skill. It
  covers estimates before the work starts, rates, a ledger of estimates against actuals, and
  actuals taken from git. `docs/superpowers/ledger.md` applies it. The ETA step should **use
  this skill, not copy it**.
- `docs/superpowers/plans/` holds dated plans (`YYYY-MM-DD-<slug>.md`) and their execution
  records. `docs/superpowers/specs/` holds dated designs. The new artifacts follow the same
  naming.
- The Switchboard Planner persona (`switchboard/src/switchboard/personas_seed.yaml`, the
  `planner` entry) and `workflow/prompts/plan-v1.md` already cover "request to plan.md +
  plan.json" for **one delivery**. Neither handles a meeting transcript, rulings with
  timestamps, a Linear look-around, or a spec and ETA.
- Switchboard agents **do not load repo `.claude/skills`**. `runtimes/claude.py` (the M4S
  Task 19 comment and the M4R final fix R comment) sets no setting sources. Agents get skills
  only through operator plugins (`plugin_dir` in `switchboard.yaml`, attached through persona
  `plugins`/`skills`). So a repo skill serves the operator's own Claude Code sessions. For a
  Switchboard agent to run it, the skill would also have to ship as a plugin (§7, Q3).

## 3. Deliverable

A documented, reusable process in three parts:

1. **Skill** `.claude/skills/meeting-to-plan/SKILL.md`. It is triggered by "turn this
   meeting/transcript into a spec, plan and ETA". Each step has inputs, an output artifact, a
   "done when" check, a time box, and the shortcut that saves the time (for example, run the
   Linear searches in one batch, and record only the disagreements).
2. **Templates** in `.claude/skills/meeting-to-plan/templates/`, one per artifact:
   - `rulings.md`: a table of `# | timestamp | speaker | ruling (verbatim quote) | topic`, plus a
     column for whether the ruling is confirmed by the ticket or conflicts with it.
   - `look-around.md`: the canonical ticket, dependencies, open/stale PRs, precedent
     scripts/tickets, and a **conflicts** table (`call says (ts) | ticket says (link) | resolution
     / question`).
   - `questions.md`: only what the look-around could not settle, each question tied to a
     conflict row.
   - `spec.md`: goal, rulings in scope (by #), behaviour, out of scope, acceptance criteria.
   - `plan.md`: tasks with files, order/waves, validation. The shape matches this repo's plans.
   - `eta.md`: the estimate built from `delivery-ledger` rates, with and without the stall
     buffer, the assumptions, and a dated line, never edited afterwards.
3. **Process doc** `docs/superpowers/process/meeting-to-plan.md`. This is the human-readable
   version: the step table with the operator's original 4-hour timings as the baseline, and a
   pointer to the skill. It also has a worked example from the Oleg run, if the operator
   provides the artifacts (§7, Q2).

Tooling, such as a script that pulls the Linear look-around in one call, is **not** in scope
for this first delivery. It becomes a follow-up if the dry run (§5) shows that step 2 is still
the slow one.

## 4. Files and approach

| file | change |
| --- | --- |
| `.claude/skills/meeting-to-plan/SKILL.md` | new |
| `.claude/skills/meeting-to-plan/templates/{rulings,look-around,questions,spec,plan,eta}.md` | new |
| `docs/superpowers/process/meeting-to-plan.md` | new |
| `docs/superpowers/plans/README.md` | one line linking this plan |
| `.claude/skills/delivery-ledger/SKILL.md` | one line: "for the ETA of a meeting-derived plan, see meeting-to-plan" (optional) |

Steps:
1. Get the full request and the step table (all steps with their timings) from the operator
   (Q1). Map each step to an artifact and template. Steps that the operator found slow get an
   explicit shortcut and a time box.
2. Write the templates first, because they define what "done" means for each step.
3. Write `SKILL.md`. Copy the frontmatter and voice of `delivery-ledger`: short imperative
   sections, the rules stated once, and the commands shown.
4. Write the process doc, with the baseline timings and the worked example.
5. Dry run (§5), adjust, and commit.

**Build constraint:** this planner's sandbox denies writes under `.claude/skills/` in the
worktree. If the build agent has the same limit, it cannot create the skill there. It should
then write it to `docs/superpowers/process/meeting-to-plan/skill/` and ask the operator to move
it, or the orchestrator should give the build agent that path (Q4).

## 5. Validation

The deliverable is docs, so there is no E2E harness. Instead:
- **Dry run on a real case.** Follow the skill on the Oleg transcript, or on a smaller meeting
  the operator picks. Record the time per step and compare it with the 09:22–13:12 baseline. The
  artifact is a filled-in set of the six templates plus a timing table, committed under
  `docs/superpowers/process/examples/`.
- **Checklist review.** Every ruling in the spec traces to a timestamp. Every conflict in the
  look-around is either resolved or turned into a question. The ETA cites ledger rates.
- `uv run python -m switchboard.devtools.testsel touched` passes. It should select only
  formatting and docs checks.

## 6. ETA

Rates from `docs/superpowers/ledger.md` and the `delivery-ledger` defaults: 4 small tasks
(templates, skill, process doc, index/links) at 10–15 min each, plus the dry run (about 45 to 60
min if the transcript is provided), plus review (about 30 min for a docs-only change).
**About 2–2.5 h wall-clock, or about 3 h with a 20–30% stall buffer**, starting after the
operator answers Q1–Q2. Without a real transcript for the dry run, the build takes about 1 h,
but the main claim (that the process is faster) is not checked.

## 7. Open questions and assumptions

- **Q1 (blocking):** Please share the full step table (steps 3 onward, with timings if you have
  them). The plan assumes the remaining steps are reconcile/ask, spec, plan, ETA and hand-off.
- **Q2:** May the Oleg transcript, its rulings and the 1ALL-* findings be committed as the worked
  example in harness-app? They belong to another project (1ALL/OLD tickets, possibly
  `jo-loans`). If not, the example will be redacted or invented.
- **Q3:** Is a skill for your own Claude Code sessions what you want? Or should Switchboard
  run it too: a "meeting to plan" Planner persona that takes a transcript attachment and uses
  the Linear look-around? The second option needs a plugin under `plugin_dir` and probably an
  agent-side Linear read. That is a separate, larger follow-up (M).
- **Q4:** Where should the skill live, given the `.claude/skills/` write limit (§4)?
- **Assumption:** artifacts produced for a real meeting are stored in the target project's repo
  (for example jo-loans `docs/`), not in harness-app. harness-app holds only the process.
