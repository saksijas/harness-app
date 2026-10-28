---
name: meeting-to-plan
description: Turn a meeting (transcript, recording notes, screenshots) into checkable planning artifacts: timestamped rulings, a Linear look-around with a ticket-vs-call disagreement table, the few questions still open, a spec, a plan and an ETA. Use when asked to "turn this call/transcript into a spec, plan and ETA", when a meeting changes a ticket's scope, or before estimating work whose intent was decided on a call.
---

# Meeting to plan

A way to get from a meeting to a spec, a plan and an ETA in well under the 4 hours the first
run took (the "Oleg transcript", 09:22 to 13:12, most of it in steps 2–7). Every claim
stays checkable: a ruling points to its timestamp, and a finding points to its link.

Two rules hold for every step:
1. **The call is the source of truth for intent.** The ticket says what someone wrote down
   before the call. Where the two disagree, the call wins unless the call itself was wrong,
   and the disagreement is recorded either way.
2. **Look before you ask.** Ask the operator only what the transcript and Linear cannot
   answer. The useful findings are where the ticket and the call disagree.

## Where the artifacts go

The artifacts belong to the **target project's repository** (the repo the work is for), not
to harness-app. Use one folder per meeting: `docs/meetings/YYYY-MM-DD-<slug>/` (follow the
target repo's own docs convention if it has one). Copy the templates from `templates/` next to
this file.

| step | output | template |
| --- | --- | --- |
| 1 Intake | `rulings.md` | [templates/rulings.md](templates/rulings.md) |
| 2 Look around | `look-around.md` | [templates/look-around.md](templates/look-around.md) |
| 3 Reconcile and ask | `questions.md` | [templates/questions.md](templates/questions.md) |
| 4 Spec | `spec.md` | [templates/spec.md](templates/spec.md) |
| 5 Plan | `plan.md` | [templates/plan.md](templates/plan.md) |
| 6 ETA | `eta.md` | [templates/eta.md](templates/eta.md) |
| 7 Hand off | a message with links | (below) |

Steps 3–7 follow the first run's shape as far as it is known; adjust them to the operator's
full step table when it is written down.

## The steps

Each step has a time box. If a step runs over, write down why in one line (in `eta.md`,
**Planning time**) and move on. The overrun is data for the next run.

### 1. Intake (time box: 20–30 min for an hour-long call)

- Read the whole transcript and every screenshot once before writing anything.
- Pull out **every ruling**: a decision, a constraint, a "no", an owner, a date. Each one is
  a row with its **timestamp**, its **speaker**, and a **verbatim quote**. Paraphrase only in
  the topic column.
- Mark tentative statements ("maybe", "let's see") as `tentative`, not as rulings.
- Screenshots: record what each one shows and the timestamp at which it was shared.
- **Done when** every decision in the call has a row, and nothing in a row is a quote that
  cannot be found at its timestamp.

### 2. Look around before asking (time box: 30–45 min)

- Find the **canonical ticket** (for example `1ALL-3419`) and read it whole, including the
  comments and the history.
- Follow its **dependencies** and blockers (for example `1ALL-3428`).
- Find **open and stale PRs** that touch the same area (`gh pr list --search`, plus the
  ticket's linked PRs).
- Find **precedent**: earlier tickets and scripts that solved a similar problem (for example
  `OLD-2486`).
- Shortcuts that save the time:
  - Run the searches in one batch from the ticket ids and the topic words in `rulings.md`.
    Don't search one ruling at a time.
  - **Record only what matters.** A finding that agrees with the call is one line. A
    **disagreement** gets a row in the conflicts table: what the call says (timestamp), what
    the ticket or PR says (link), and how it is resolved or the question it raises.
  - Stale PRs: note the last activity date and whether the code can be reused.
- **Done when** every ruling is marked `confirmed`, `conflict` or `new` (not in the ticket),
  and every conflict has a row.

### 3. Reconcile and ask (time box: 15 min, plus the operator's answer time)

- Resolve every conflict you can from the evidence: a later ruling replaces an earlier
  one, and the call replaces the ticket (rule 1).
- What is left becomes `questions.md`. Each question names its conflict row, offers the
  options with a recommendation, and says what is blocked until it is answered.
- Send all the questions in **one** message. Don't drip them out.
- **Done when** every conflict is resolved or has a question.

### 4. Spec (time box: 30–45 min)

- Write what will be true when the work is done, not how to build it.
- Cite rulings by number (`R7`) and conflicts by number (`C2`). Every item in scope traces to a
  ruling or an answered question. Anything else is out of scope or an assumption, marked as
  such.
- Acceptance criteria are behaviours a reviewer can check.
- **Done when** every ruling is either in the spec or explicitly out of scope.

### 5. Plan (time box: 30–45 min)

- Break the spec into tasks with their files, order and dependencies (waves), and validation.
  Follow the target repo's own plan conventions where it has them.
- Reuse what the look-around found: the precedent script, and the stale PR's code if it can
  be revived.
- **Done when** every acceptance criterion is covered by a task's validation.

### 6. ETA (time box: 15 min)

- Use the **`delivery-ledger`** skill: an estimate before the work starts, derived from the
  ledger's **rates**, with and without the stall buffer, dated, and never edited afterwards.
  Don't copy the rates here. Read them from the target project's ledger, or from
  delivery-ledger's starting rates if the project has none.
- State what the ETA depends on: open questions, blocked dependencies (from step 2), and
  reviews.
- **Done when** the ETA names its basis (tasks × rate, waves, buffer) and its assumptions.

### 7. Hand off (time box: 10 min)

Send one message: the spec, plan and ETA as links, the ETA in one line, the open questions
(if any), and the conflicts that changed scope. Bad news goes first ("the ticket's scope is
wrong; the call cut X"). Add the planning time per step to `eta.md` so the next run can be
compared with this one.

## Rules

- Quotes are verbatim and carry timestamps. A quote that cannot be found at its timestamp is
  a bug in the artifact.
- Never silently adopt the ticket's version when it conflicts with the call. Record it.
- Don't ask the operator anything the transcript, Linear or the code answers.
- Artifacts state facts with sources. Opinions and assumptions are labelled.
- Transcripts may hold personal or client data. Commit them, or quotes from them, only where
  the operator agrees.
