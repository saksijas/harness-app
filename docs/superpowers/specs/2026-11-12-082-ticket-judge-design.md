# 082 Ticket judge and launch guard

**Date:** 2026-11-12. **Roadmap:** [082](../followups/README.md#082--ticket-judge-and-launch-guard). **Base:** `main` at `6e31469b` (077 #232 in). **Operator:** asleep; no approval round, every choice is a ruling below. **Migration:** none (52 stays free; see D9).

## Problem

**Duplicate tickets.** A task pasted into the dashboard's New task form, or asked for in chat (`open_task` without an issue), starts with no Linear ticket. When the work later needs one, someone files it by hand, often next to an open ticket that already says the same thing. control-center solved this (INFRA-691, `jobs/task/resolve.ts`, `jobs/task/judge.ts`, `prompts/jobs/ticket-judge.md`): keyword overlap only gathers candidates; a tool-less judge decides whether one of them IS the task; keywords never decide.

**The create-then-launch race.** control-center jobs 931 and 959 were created five seconds apart for the same PR: the duplicate check ran at create time, a slow step ran in between, and both launched (`jobs/guard.ts`). Switchboard has the same shape. `open_task {target: {pr}}` checks that no other open task uses the PR's branch (`targets._in_use`), then awaits GitHub and git for seconds (`targets.resolve`), then admits. Two such calls at once both pass the check and both admit: two composed tasks push to one branch.

## Decisions

**D1. Where the judge runs.** Only where a task starts from the operator's own words: the dashboard form (`POST /api/tasks`, mode `deliver`, the form brief) and chat `open_task` without `issue` and without `target`. Not for a Linear or GitHub issue (it already has its ticket), not for a task continuing a PR or branch (its ticket, if any, is that work's), not for Core's own tasks (Improve, PR watch, evals, helpers).

**D2. Setting.** `linear.ticket_judge: false` (off by default). `linear.ticket_judge_days: 60` (candidates created in this many days), `linear.ticket_judge_model: claude-haiku-5-5`. It needs Linear on (`linear_config_dir`) and the repo's `linear_team`; without either the judge does nothing and says why (`state: off` / `no_team`).

**D3. Candidates** (`linear/ticket_judge.py`, pure). One read, `SbTicketCandidates`: the team's open issues (state type not `completed`/`canceled`) created after now − `ticket_judge_days`, the newest 100, with description, state and assignee. Keywords: words of the title and the text (paths, URLs and fenced code stripped), at least 4 letters, not a stop word, longest first, at most 6 (control-center's `keywordsOf`). Score: keywords found in title + description; candidates have score ≥ 2, ranked by title hits, then score, then newest; at most 6. **Availability** (control-center's hard rule, never the judge's): unassigned or assigned to the key's user, not `started`, and not already linked to a Switchboard task. Unavailable candidates are shown to the judge marked "not available" and can never be reused.

**D4. The judge.** One tool-less, one-turn call through `core/model_call` (the PR-watch judge's and the labeller's path, ruling X2), as an Agents short session (`agent_sessions.short_call`, kind `ticket_judge`), model through `spend.model_for`. The ask and every candidate go inside `prompting.fence` data blocks. It answers one JSON line `{"ticket": "KEY" | null, "confidence": 0-1, "reason": "..."}`. Parse (control-center's `parseJudgeReply`): the last JSON object with a `ticket` that is a key or null and a `confidence` in 0..1 (a numeric string is read); anything else is unreadable. **Decision**: reuse only a key that is one of the candidates, available, and named with confidence ≥ 0.7; anything else creates a ticket. The reason is model text: control characters dropped, cut to 300, shown to the operator only, never sent to Linear.

**D5. Failure modes and what each does** (written before the code):

| Failure | Outcome |
|---|---|
| Judge off, Linear off, repo has no team | No ticket, as today. Preview `state: off` / `no_team`. |
| Linear down, rate limited, key rejected (candidate read) | **Fail open**: the task starts without a ticket; preview `state: linear_down`, a notebook line on the task. A ticket helper never blocks a start. |
| Zero candidates (none scored ≥ 2) | Create a ticket; no model call. |
| Only unavailable candidates | Create; no model call. |
| No Claude account for the judge, judge times out (60 s), errors | Create (as control-center after its frames). Reason says why. |
| Judge returns junk, a key that is not a candidate, an unavailable key, confidence < 0.7 | Create; the reason names which. |
| Create fails (Linear down, refused) | Task starts without a ticket; notebook line. |
| Create answer lost (`LinearUncertain`) | Reconcile once by the id Switchboard chose (`SbIssue`); found → adopted, else no ticket. Never sent twice. |
| Ticket text has a secret (`exfil_scan.scan_published` over title + description) | Not created; task starts without a ticket; the notebook line names the finding count only. |
| The reused issue was linked to another task meanwhile | Link refused (`LinearConflict`); the task starts without a ticket; notebook line. |
| The operator previewed, then the chosen key went away | Reuse reads the issue first; a refusal falls back to no ticket. |

**D6. Reuse and create.** *Reuse*: read the issue (`SbIssue`), then link it to the new task the way intake links an issue (`linear_issues` upserted, `link_task_tx` with `via: ticket_judge`, `captured: None` so the next refresh takes the baseline) and set `tasks.linear_id`. Write-back (plan approved, PR opened, state moves) then works as for any Linear task, from those rows. The task's goal stays the operator's words. *Create*: `SbIssueCreate` (new, the fourth mutation) with an id Switchboard picks (UUID v4, as comments are), the team, the title and the operator's text (capped 4000) as description; **unassigned and unlabelled**, so the intake poller never admits it on its own (and it is linked before any poll could see it). The `ticket_judge.create_attempted` event is committed before the call (journal first); a lost answer reconciles by that id (D5).

**D7. Preview before Start.** `POST /api/tasks/ticket-preview {repo, title, body}` → `TicketPreviewOut {state, choice, ticket, confidence, reason, candidates}`; `state` is one of `off`, `no_team`, `linear_down`, `judged`, `no_candidates`; `choice` is an issue key (reuse), `new` (create) or `none` (no ticket). Read-only: nothing is created. The New task form's Deliver section gets a **Check Linear** button and one line showing the choice ("Reuses ENG-12 (0.86): reason" / "Creates a new ticket: reason" / "No ticket: Linear did not answer"). `POST /api/tasks` takes `ticket: "<KEY>" | "new" | "none" | null`: a preview's choice is applied as previewed (no second judge call); `null` runs the judge at create time. A key choice still passes D3's availability check (an operator cannot steal someone else's ticket from the form either). Chat `open_task` runs the judge itself; its result carries `ticket: {choice, ticket, reason}` so the orchestrator can tell the operator. Every decision is a `ticket_judge.decided` event on the task (state, choice, confidence, candidate keys), with a line in the task's notebook.

**D8. Launch guard (ships ON).** Two layers.
- *Create time*: `admit_composed` re-checks, inside its own transaction, that no other open workflow (draft, active, waiting) of the repo uses the target branch. The awaited GitHub reads stay before it; the write cannot interleave. The second of two racing `open_task` calls is refused with the existing words ("another open delivery (t_…) already uses that branch").
- *Launch time*: `RunManager._start`, before the claim and again just before the run's workspace is made (each check synchronous, no await between its reads; fix round 1 moved the last one ahead of the workspace so a refusal leaves no worktree), re-checks the run's workflow: the composed task of an agent, or the step's task. Refused (`DuplicateLaunch`, a `RuntimeUnavailable`: the claim is released, a spawn ends the agent "could not start", nothing runs) when another open workflow of the same repo uses the same non-empty branch and that task has a live run (its own or one of its agents'), or was admitted earlier. One task's own parallel agents are never compared with each other; the same task's second live run is already refused by its workspace reservation (`claim_workspace`), unchanged. `compose.launch_guard` (default `true`) is a kill switch: `false` turns the launch-time layer off.
- *Can it refuse a legitimate launch?* Only two open workflows on one branch trigger it, and every admission path refuses that state (targets `_in_use`, `sb/<task id>` branches are unique, stack reviews have no branch). The only way in is the race (or a database from before 082), where the second task is exactly what must not run. So it ships on.

**D9. No migration.** The decision lives in events (`ticket_judge.decided`, `ticket_judge.create_attempted`) and the existing `linear_issues` link; the preview is stateless. 52 stays reserved, unused.

## Not in scope

- The judge for Linear/GitHub intake, Improve, Telegram plain-text tasks, manual (non-composed) tasks.
- Assigning or labelling the created ticket; moving its state (write-back does that from the plan and PR milestones).
- Linear full-text search (`searchIssues`): candidates are the team's newest 100 open issues in the window, scored locally.
- A second judge frame after an unreadable answer (control-center asks twice): one call, then create.
- The 083 restyle: the UI change is one button and one line inside the existing New task form.

## Limits and follow-ups

- `SbTicketCandidates` and `SbIssueCreate` are checked against FakeLinear (strict on query text) only; add them to the opt-in live checklist (`tests/live/`).
- A team with more than 100 open issues created in the window sees only the newest 100.
- The judge runs inside the create request (up to its 60 s timeout); 075d's job runner could carry it if that is too slow.
