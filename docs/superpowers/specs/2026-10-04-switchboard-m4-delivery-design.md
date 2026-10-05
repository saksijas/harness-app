# Switchboard M4: automatic task-to-reviewed-PR delivery (design)

Status: design, operator questions resolved (2026-10-04; §21), revised after the plan review
(unattended rulings, 2026-10-04; the "Plan review rulings" table below), branch
`switchboard-m4-plan` off main `cf99afb` (M3c merged). Extends the [roadmap](2026-10-01-switchboard-roadmap.md) M4
section and the [Switchboard design spec](2026-09-30-phone-first-agent-workload-design.md);
where they differ on M4, this document wins. The implementation plan is
[`plans/2026-10-04-switchboard-m4-delivery.md`](../plans/2026-10-04-switchboard-m4-delivery.md).

Inputs: the operator decisions (2026-10-01 and 2026-10-04, below), research on Harness's
reviewer (`prompts/claude-merger.md`, `prompts/review-contract.md`,
`schemas/review-verdict.json`, `schemas/correction-packet.json`, `src/hermes_orchestrator/
{verdicts,manifests,review_drift,reviewer_fix,lead_outbox,pull_request_publication,
publication_narrative,verifier}.py`), and the code as merged at `cf99afb`. Where a document
and the code disagree, the code was taken as the truth; file references are under
`switchboard/src/switchboard/`.

## Goals

1. An operator describes work in a conversation with the orchestrator (Telegram or dashboard
   chat). The orchestrator turns it into a `deliver` task whose brief is that conversation.
2. A Planner writes a plan. **The operator always approves or edits the plan** before any
   product code is written.
3. After approval, build → validate → independent review → corrections → PR run on their
   own. The operator is asked only for unresolved product decisions, permissions and
   failures.
4. Core freezes every candidate as recorded SHAs, validates it with Core-run commands and
   trusted receipts, and has it reviewed in a separate, read-only workspace by a reviewer
   that never shares the builder's session or account. The verdict is bound to the
   candidate SHA, its base SHA and its validation evidence digest.
5. At most **5 correction cycles**, then a failure question.
6. Core publishes the branch and opens exactly one PR, with an operation journal, receipts
   and reconciliation. Delivery is complete when the PR is open.
7. Routine questions: workers of both runtimes can ask the orchestrator; only questions
   raised through that channel (kind `routine`) may be answered by it.
8. Everything survives a daemon restart at any step, including mid-publication.

## Non-goals

- Linear intake (it is **M4L**, the milestone right after M4; M4 defines the intake
  interface it plugs into).
- Automatic merge; merge queues; CI custody (watching GitHub checks after the PR opens).
- The PR reviewer bot and M4b stack review.
- Reviewer-fix commits (the reviewer stays read-only in M4; see §6.6).
- Parallel steps inside one delivery (one active step per task at a time).
- Splitting a plan into child tasks.
- Follow-up work on an open PR (address PR comments): a new task for now.
- LangGraph (M5). M4's engine is plain Python, shaped so M5 can replace the executor.

## Operator decisions (binding)

| # | decision | source |
|---|---|---|
| D1 | Intake is a conversation with the orchestrator (Telegram or dashboard chat). The orchestrator creates a `deliver` task whose brief is the conversation; a Planner agent then writes a plan. | 2026-10-04 |
| D2 | The plan gate always asks the operator to approve or edit the plan before building. After that, build → validate → review → corrections → PR run on their own and ask only for unresolved product decisions, permissions or failures. | 2026-10-04 |
| D3 | Default runtimes: Claude plans and builds, Codex reviews. Explicit persona overrides are allowed. An unavailable runtime is never silently substituted. | 2026-10-04 |
| D4 | Up to 5 correction cycles (the roadmap said 3), then a failure question. | 2026-10-04 |
| D5 | Core publishes the branch and PR after approval and required validation, with receipts and reconciliation. Delivery is complete when the PR is open. No auto-merge. | roadmap |
| D6 | Linear is not in M4. It is a small milestone right after M4 (M4L) that reuses the pipeline; M4's intake interface must let a second source plug in. | 2026-10-04 |
| D7 | Review follows Harness: review contract checklist, one consolidated correction set, resubmission verifies only that set, structured verdict packets, `summary_plain`, independence (never the builder's session or account). M4 adds base SHA and evidence digest binding, structured file/line, and the cycle cap. | 2026-10-01, 2026-10-04 |
| D8 | Repo-native skills through M3b role mapping (`platform-spec`, `platform-implement`, `platform-review`, `platform-qa`); superpowers only as a fallback. | 2026-10-01 |
| D9 | Routine-question support in both runtimes; only questions explicitly classified as routine may be answered by the orchestrator. | roadmap |
| D10 | Never delete anything; additive migrations (version 4+); existing tasks stay manual workflows. | standing |
| D11 | The PR reviewer bot and M4b stack review are out of scope. | 2026-10-01 |
| D12 | When the cycle cap is reached, the failure question also offers **publish as a draft PR marked not approved**. That PR's body says plainly that review did not approve it and lists the unresolved packets; it goes through the same publication journal and receipts (§7.4, §8). | 2026-10-04 (§21 Q1) |
| D13 | Approved deliveries open **ready-for-review** PRs; a per-repo `publish.draft: true` switch opens them as drafts (§8.6). | 2026-10-04 (§21 Q2) |
| D14 | The orchestrator may **start planning straight from a chat request** (a user-message wake); building still waits for the operator's plan approval (§11.4). | 2026-10-04 (§21 Q3) |
| D15 | Telegram carries **only what needs the operator** (the plan gate, workflow failures and the cap question, run questions, escalated routine questions) **plus "PR opened"**. Everything else (validation results, review rounds, capacity waits) is on the dashboard only (§14.3). | 2026-10-04 (§21 Q4) |

### Plan review rulings (plan review, unattended)

The implementation plan's review (2026-10-04) raised one critical and sixteen important
findings. The operator was asleep and authorised unattended decisions; these rulings are
binding for M4 like the decisions above, each marked "(plan review, unattended)", and the
sections they touch were revised in place. The plan lists the same rulings under "Decisions
made in this plan".

| # | ruling | sections |
|---|---|---|
| R1 (C1) | The target SHA comes from the remote, never from a worker-writable ref: `git ls-remote <url> refs/heads/<base>` (Core's GitHub path) gives it, Core fetches that exact SHA and refuses if `refs/remotes/origin/<base>` then differs. At publication the candidate's `base_sha` must be an ancestor of the freshly listed target, else a failure question and no push. (plan review, unattended) | §3.2, §8.2, §8.5 |
| R2 (I1) | Detached checkouts (plan, check, review) and status reads of worker commits run git with `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1`, so a committed `.gitattributes`/`.lfsconfig` cannot drive the daemon user's global filters. (plan review, unattended) | §4.2 |
| R3 (I2) | The check-worker checks the checkout's group by name (the worker group, `sbwork`), resolves the worktrees root, and uses a portable "realpath -e" (`python3 -I -c`). (plan review, unattended) | §5.3 |
| R4 (I3) | The macOS `sandbox-exec` profile also denies reads of `~/.config/gh`, `~/.ssh`, `~/Library/Keychains` and every M3c credential location (`CREDENTIAL_PATHS`), and `mach-lookup` of `com.apple.SecurityServer`/`com.apple.securityd`; `network: true` commands are refused on macOS laptops unless the repo opts in (`validation.macos_network: true`); what remains best effort is documented; an empty read-deny list renders no rule. (plan review, unattended) | §5.2, §5.3 |
| R5 (I4) | The no-secrets environment is asserted for every runner mode (server, Linux laptop, macOS), not only the test runner. (plan review, unattended) | §5.3 |
| R6 (I5) | A review run's failure question never offers `retry_other_account` onto an account a build run of the workflow used; with none left the action is not offered. (plan review, unattended) | §6.8 |
| R7 (I6) | `publish_draft` of a candidate that changes agent configuration needs an explicit operator `allow` (the agent-config question) first; the cap question and the draft PR body list those paths. (plan review, unattended) | §7.4, §8.2, §8.7 |
| R8 (I7) | Codex `experimentalApi` and dynamic tools sit behind `delivery.codex_routine_tool` (default false) until live checklist item (c) passes; while it is off, Codex workers' questions go to the operator as `decision` questions. The Claude routine tool stays on. (plan review, unattended) | §10.3, §15, §17 |
| R9 (I8) | The API field is `TaskDetailOut.delivery` (a `DeliveryOut`, or null for manual tasks), not `workflow`, which is the task column. (plan review, unattended) | §14.1 |
| R10 (I9) | Any non-zero `git push` is uncertain and is reconciled with `ls-remote` before anything else; Core never parses push text to decide, and never force-pushes. (plan review, unattended) | §8.3 |
| R11 (I10) | The "PR opened" notice row is written in the transaction that marks the workflow delivered; recovery finishes a delivered workflow whose task is still open (closes it, sends that notice once); the restart resend covers workflow questions and skips routine questions that were not escalated. (plan review, unattended) | §8.3, §12, §14.3 |
| R12 (I11) | Startup recovery only schedules (`kick`) each workflow's `advance`; the daemon's start never waits for one. (plan review, unattended) | §12 |
| R13 (I12) | Every failure question's `retry_step` is answerable: by default it re-runs the same step kind with purpose `retry` and the same input; the answer may carry an operator note (§2.3). (plan review, unattended) | §2.3, §7.4 |
| R14 (I13) | The `manual` action closes the workflow as `manual` and makes the task an ordinary `draft`, so queueing and `start_run` work at once. (plan review, unattended) | §1.3, §7.4 |
| R15 (I14, I15, I16) | Plan structure: re-ordered waves, the scenario files committed first as `xfail` stubs and turned green task by task, the engine and routine tasks split. (plan review, unattended) | §17; the plan |
| R16 (minor) | A `deny` on the agent-config question at the cap raises the cap question again (it never extends the cap silently); `IntakeSource` carries `capture`; account order is persona preferred accounts first, then the resume account; `admitted_via` is `orchestrator` for chat admissions; the review checklist is read off the event loop; the capacity waiting reason names each account and its reset time; a rebuild after a partial push asks for a merge, not a rebase; the sudoers update precedes the daemon upgrade. (plan review, unattended) | §4.4, §7.2, §8.5, §11.3, §11.4, §13.3, §19 |

## The design in one picture

```text
 Telegram / dashboard chat ──► orchestrator ──create_delivery──┐
 Dashboard "New task" (deliver) ───────────────────────────────┤  (M4L: Linear source)
                                                               ▼
                                          intake.admit_delivery(Brief)  ── task + workflow
                                                               │
 ┌──────────────────────────── DeliveryEngine (Core, plain Python) ───────────────────────┐
 │  plan ──► plan_gate ──► build ──► freeze ──► validate ──► review ──► publish ──► done   │
 │   ▲   request changes │    ▲         │          │ fail      │ corrections               │
 │   └───────────────────┘    └─────────┴──────────┴───────────┘ (cycle +1, cap 5)          │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
   agent steps = one run each          Core steps = no agent           external effects
   (RunManager, personas, accounts)    (git, check-worker)             (journal + receipts)

 Workspaces:  task.plan (detached @ start_sha, Planner, read-only)
              task      (branch sb/<task>, Builder, the only writable checkout)
              task.cN.check  (detached @ candidate N, validation commands, throwaway)
              task.cN.review (detached @ candidate N, Reviewer, read-only)
```

Code layout (new package `switchboard/workflow/`): `engine.py` (state, `decide`, `advance`),
`intake.py`, `outputs.py` (reader and validators), `candidates.py` (freeze), `validation.py`,
`review.py` (prompt composition, verdict checks), `publication.py`, `body.py` (PR body, a pure
function), `prompts/*.md` and `schemas/*.json` (versioned, packaged).

---

## 1. Workflow model

### 1.1 Decision: a Core-owned step machine in SQLite

| option | verdict |
|---|---|
| **A. Core-owned step machine: `workflows` + `workflow_steps` tables, a pure `decide()` and an executor, advanced only by recorded, validated outputs** | **Chosen.** Fits Core's rule "Core owns commitments"; every transition is one transaction with its event; replay-safe; `decide()` is the seam M5 replaces with LangGraph nodes. |
| B. Phases as `tasks.phase` plus listeners reacting to `run_idle` | Rejected: an idle run is not completion (roadmap), and listener chains have no durable "what was I about to do" state for recovery. |
| C. Let the orchestrator model drive the recipe with tools | Rejected: an LLM summary would establish phase completion, and a reset session would lose the recipe. The orchestrator coordinates; Core commits. |

### 1.2 Entities

- **Workflow** (one per delivery task): recipe `deliver` version 1, status, the persona ids for
  plan/build/review, the cycle counter and cap, the approved plan, the task branch and
  publication target.
- **Step**: one unit of the recipe with a kind, a state and a sequence number. Agent steps
  (`plan`, `build`, `review`) run one agent run each; Core steps (`freeze`, `validate`,
  `publish`) run no agent; gate steps (`plan_gate`) wait on an operator question.
- **Workspace**: a checkout the workflow created (§4).
- **Output**: a validated, recorded copy of what an agent produced (§2).
- **Candidate**: a frozen commit (§3). **Validation** and **receipts** (§5). **Verdict** (§6).
  **Publication operation** (§8). **Workflow question** (§9).

### 1.3 Workflow status

```text
          admit(start)                       operator answers
 draft ───────────────► active ◄──────────────────────────┐
   │                      │  │                            │
   │ close                │  └── a workflow question ──► waiting_operator
   ▼                      │       (gate, failure)          │      │
 cancelled ◄──────────────┤                                │      │ action "manual"
                          │ PR open (receipt)              │      ▼
                          ▼                                │    manual  (engine stops; task is
                      delivered                            │             an ordinary manual task)
                                                           └─ action "cancel" ─► cancelled
```

`draft`: created but not admitted (§11.4). `active`: the engine owns the task.
`waiting_operator`: a workflow question is pending. `delivered`: the PR is open; the task is
closed `done` (its worktrees released, branches kept). `manual`: the operator took the task
over; nothing is published automatically; the task itself becomes an ordinary `draft` in the
same transaction, so it can be queued or started at once (R14, plan review, unattended).
`cancelled`: closed.

### 1.4 The step machine

```text
                       ┌──────── request_changes (feedback) ────────┐
                       ▼                                            │
 admitted ──► [plan] ──valid plan──► [plan_gate] ──approve(plan id)──► [build] ◄────────────────┐
                │                         │                            │                       │
                │ invalid ×3 / run        │ cancel ─► cancelled        │ valid build report     │
                │ stopped ─► failure Q    │                            ▼                       │
                                                                   [freeze] ── dirty tree,     │
                                                                       │       conflicts with  │
                                                                       │       target ─► build │
                                                                       │       (fix-up, no     │
                                                                       │        cycle; cap 2)  │
                                                                       ▼                       │
                                                                  [validate] ─ required failed ┤ cycle+1
                                                                       │                       │
                                                                       │ all required passed   │
                                                                       ▼                       │
                                                                  [review] ── corrections ─────┘ cycle+1
                                                                       │       required
                                                                       │ approved, bound, fresh
                                                                       ▼
                                                                  [publish] ──► delivered (PR open)

 Before returning to [build] with cycle+1: if cycles_used == cycle_cap → failure question
 "cap reached" (§7.4) instead.
```

Step states:

```text
 pending ──► waiting_capacity ──► running ──► succeeded
    │              │                 │  ├──► waiting   (its run has a pending question)
    │              │                 │  └──► failed    (→ a workflow failure question)
    └──────────────┴─────────────────┴──► cancelled | superseded
```

Rules:

1. **Advance only on recorded outputs.** A step succeeds only in the transaction that records
   its accepted output (agent steps), its candidate (freeze), its passed validation (validate),
   its accepted verdict (review), its PR receipt (publish), or the operator's answer (gate).
   An idle run, a summary or a message never advances a step.
2. **One open step per workflow** (partial unique index). The next step row is inserted in
   the same transaction that closes the previous one.
3. **Compare-and-set on state**: `UPDATE workflow_steps SET state=? WHERE id=? AND state=?`;
   a lost race changes nothing.
4. **Every transition writes an event** (`workflow.*`, `step.*`) in the same transaction.

### 1.5 `decide` and `advance`

`decide(view) -> Action` is a pure function of a read-only `WorkflowView` (the workflow, its
open step, latest candidate/validation/verdict, pending question, publication ops). Actions:
`StartAgentStep`, `ReadOutput`, `Freeze`, `RunValidation`, `RaiseQuestion`, `Publish`,
`Finish`, `Wait(reason)`. `advance(workflow_id)` loads the view, calls `decide`, performs the
action, and loops until `Wait`. It is idempotent: calling it twice performs nothing twice
(every action first checks for its own recorded result). It is called on: a run's
`turn_finished` and failure/stop (RunManager listener), an answer to a workflow question, the
end of a validation, the daemon tick (capacity), and startup recovery. One `asyncio.Lock` per
workflow serialises `advance` inside the process.

M5 replaces `advance` with a LangGraph graph whose nodes call the same Core actions and whose
state holds only ids (roadmap M5); `decide` documents the recipe it must reproduce.

### 1.6 Steps, runs, completion and reservation hand-off

| step | runs | workspace | capability | role (skill mapping) |
|---|---|---|---|---|
| plan | 1 per attempt (Planner) | `task.plan` | read_only | plan → `platform-spec` |
| plan_gate | none | — | — | — |
| build | 1 per attempt (Builder) | task worktree `sb/<task>` | build | build → `platform-implement` (and `qa` → `platform-qa` named as the pre-submit check) |
| freeze | none (Core git) | task worktree (read) | — | — |
| validate | none (check-worker) | `task.cN.check` | — | — |
| review | 1 per attempt (Reviewer) | `task.cN.review` | read_only | review → `platform-review` |
| publish | none (Core git + gh) | — | — | — |

- **Runs carry `step_id`** (new column). A run belongs to at most one step attempt.
- **Run completion** (new: runs never reached `done` before M4). When Core accepts an agent
  step's output, it closes the runtime session and sets the run `done` in the same
  transaction that marks the step `succeeded` and inserts the next step. `set_run_status(done)`
  already releases the run's reservation. The session's files stay in the account (resume
  later is possible, §7.2).
- **Reservation hand-off.** The existing per-task reservation (migration 1) becomes "the one
  active step of this task": an agent step's run claims it through `_start` as today; a Core
  step claims it with `holder="core:<step kind>"` and no run, and releases it when the step
  ends. The next step claims only after the previous released. Startup reconciliation already
  frees unbound claims ("claim never became a run"); recovery then re-drives the step (§12).
- **Manual actions on a workflow task.** `start_run` / `POST /tasks/{id}/queue` on a task whose
  workflow is `active` or `waiting_operator` are refused (409 / tool error: "this task is
  driven by its delivery workflow"). `send_to_run` and `interrupt_run` on the current step's
  run stay allowed (steering). `stop_run` on it fails the step (§12). `close_task` cancels the
  workflow, except while a publication operation is `attempted` (409 "publication in
  progress; try again in a minute").

### 1.7 Invalid or missing output

A turn that ends without a valid output for the step (missing file, schema error, binding
mismatch) gets a Core follow-up in the same run: the exact problems and the expected path,
up to `delivery.output_retries` (default 2) times. After that the step fails and the workflow
raises a failure question (actions `retry_step`, `manual`, `cancel`). A run that asks a
decision or permission question mid-step is ordinary `waiting`; the step shows `waiting`.

---

## 2. Phase output contracts

### 2.1 Decision: files under `.switchboard/out/<step_id>/`, read once by Core at turn end, validated, copied into the DB

| option | verdict |
|---|---|
| **A. The agent writes JSON (and the plan's Markdown) to `.switchboard/out/<step_id>/`; Core reads it after `turn_finished`, treats it as untrusted, validates it against a versioned JSON Schema plus binding checks, and stores the bytes and their sha256 in `step_outputs`** | **Chosen.** Uses the path both runtimes can already write in read-only roles (M3b: Claude policy, Codex `.switchboard/` approvals); no new runtime channel on the critical path; the DB copy is the record, the file is never read again. |
| B. A `submit_output` tool (Claude in-process MCP, Codex dynamic tool) | Rejected as the primary channel: Codex dynamic tools need the experimental API (§10.3). If that fails live, the reviewer, the one Codex step, could not deliver its verdict. Kept as a possible later fast path. |
| C. Parse the final assistant message | Rejected: prose, no schema, and "a summary does not establish completion". |

### 2.2 Reading rules (`.switchboard/` is worker-writable and untrusted)

- The path is built by Core: `<workspace>/.switchboard/out/<step_id>/<name>`. Core opens each
  component from the workspace root with `O_NOFOLLOW` directory fds (`openat` chain), requires
  a regular file with `st_nlink == 1`, reads at most the cap (plan.md 200 KB, JSON 256 KB),
  decodes UTF-8 strictly, parses JSON with a depth cap, and validates the schema with
  `additionalProperties: false`.
- The output must echo `step_id`; a file from another step or attempt (an old file left in
  `.switchboard/`) is rejected.
- Whatever bytes Core read are what it records, hashes and binds. A worker that swaps the file
  later changes nothing.
- Text fields are stored as data. They reach other agents only inside delimited data sections
  of Core-composed prompts (§6.2), and the dashboard renders Markdown without raw HTML.

### 2.3 Schemas (versioned; `workflow/schemas/`)

**Plan** (`plan.json` + `plan.md`), `switchboard.plan/1`:

```json
{
  "schema": "switchboard.plan/1",
  "step_id": "st_…",
  "plan_file": "plan.md",
  "summary_plain": "One paragraph for a product reader: what will change and why.",
  "acceptance_criteria": ["Observable behaviour 1", "…"],
  "risks": ["…"],
  "open_decisions": []
}
```

`acceptance_criteria` has at least one item. `open_decisions` must be empty: unresolved product
decisions are asked with AskUserQuestion during planning, not left in the plan.

**Build report** (`build.json`), `switchboard.build/1`:

```json
{
  "schema": "switchboard.build/1",
  "step_id": "st_…",
  "summary_plain": "What changed, for a product reader.",
  "claimed_head_sha": "40-hex (informational; Core never trusts it)",
  "tests_run": [{"command": "uv run pytest -q tests/test_x.py", "outcome": "passed", "note": ""}],
  "addressed": [{"packet_id": "vd_…/p1", "status": "fixed", "note": "…"}],
  "blockers": []
}
```

On a correction attempt `addressed` must name every packet of the correction set exactly once
(`fixed` or `disputed` with a note); this is the Harness outbox acknowledgement
(`observed_count == declared_count`) as a schema rule. A non-empty `blockers` list does not
complete the step: Core raises a workflow failure question with the blockers text (actions
`retry_step` with an operator note, `manual`, `cancel`).

**`retry_step` and the operator note** (R13, plan review, unattended): every workflow failure
question that offers `retry_step` can be carried out. Unless its raiser says otherwise, it
re-runs the failed step's kind with purpose `retry` and the same input; `retry_validation`
re-runs the validation of the same candidate in a fresh check checkout. The answer is
`{"action": "retry_step", "note": "…"}` with an optional note of 1..2000 characters (only on
`retry_step`/`retry_validation`); the retried step's prompt carries it as a labelled data
section (`operator_note`), after Core's instructions.

**Verdict** (`verdict.json`), `switchboard.verdict/1`: §6.4.

### 2.4 Binding to SHAs

Outputs carry no authority over commits. The plan is bound to `start_sha` (the base the
Planner read). The build report is not bound: freeze (§3) records what was actually committed.
The verdict must repeat the candidate's binding (`reviewed_sha`, `base_sha`,
`evidence_digest`, `branch`, `repository`), which Core checks against the review step's
`input_json` (§6.5).

---

## 3. Candidate freezing by Core

### 3.1 Decision

A candidate is a row Core writes after reading git itself. Workers can move refs (the sandbox
lets them write `.git` except `hooks/` and `config`), so **a candidate is a SHA recorded by
Core, never a ref name**. Everything downstream (validation workspace, review workspace,
verdict binding, push refspec) uses the recorded SHA.

| option | verdict |
|---|---|
| **A. Core freezes after an accepted build report: fetch, clean-tree check, rev-parse, merge-base, conflict check, all with the M3b-pinned git** | **Chosen.** |
| B. Builder runs `candidate submit` (Harness) | Rejected: the builder's tool output would be the record. Harness's freeze gate is kept, executed by Core. |
| C. Freeze on every commit | Rejected: noise; a candidate is a deliberate hand-off. |

### 3.2 Freeze procedure (Core step `freeze`, all git pinned to the real `.git`)

1. **Fetch first** (base freshness; R1, plan review, unattended): `target_sha` is what the
   remote reports, `run_git_authed(ls-remote <url> refs/heads/<default>)`, read from git's
   output by the daemon; never a ref a worker can write. Core then fetches exactly that
   commit, `run_git_authed(fetch --no-tags <url> +<target_sha>:refs/remotes/origin/<default>)`,
   with the explicit URL `https://github.com/<slug>.git`; nothing is written to `.git/config`
   (immutable on servers). If `rev-parse refs/remotes/origin/<default>` then differs from
   `target_sha` (a worker rewrote the ref meanwhile), the freeze is refused and the step fails
   with a question (`retry_step`, `manual`, `cancel`).
2. **Clean tree**: `git status --porcelain=v1 -z --untracked-files=all` in the task worktree
   (admin dir pinned, `GIT_OPTIONAL_LOCKS=0`; `.switchboard/` is excluded by `info/exclude`).
   Dirty → a fix-up build attempt ("commit or discard: <files>") that consumes no cycle; at
   most 2 fix-ups per candidate, then a failure question.
3. **Head**: `head_sha = rev-parse refs/heads/sb/<task>^{commit}` through the pinned
   admin dir; `tree_sha = rev-parse <head>^{tree}`.
4. **Base**: `base_sha = merge-base head_sha target_sha`. Non-empty change: `base_sha !=
   head_sha` and at least one changed file.
5. **Conflicts**: if `base_sha != target_sha` (the target moved since the branch started),
   `git merge-tree --write-tree target_sha head_sha`. Conflicts → a fix-up build attempt
   ("rebase onto origin/<default> at <target_sha>"), no cycle consumed, cap 2. A clean
   result is accepted as is (the PR shows the true base).
6. **Changed files**: `diff --numstat -z --no-renames --no-ext-diff --no-textconv
   base..head` (bounded like `changed_files`), stored with totals.
7. **Agent-config paths**: changed paths whose casefolded components include `.claude`,
   `.codex`, `.agents`, or whose name is `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, are recorded
   in `agent_config_paths`. Non-empty → the review needs the operator's approval first (§4.4).
8. Insert the `candidates` row (status `frozen`), mark the previous candidate `superseded`
   (and any verdict on it `stale`) in the same transaction.

The task branch is created for a deliver task from the fetched `origin/<default>` at
admission time (`start_sha`, stored on the workflow), not from the local default branch as
`ensure_worktree` does today (new `ensure_worktree_at(repo, root, task_id, start_sha)`).

### 3.3 Candidate states

```text
 frozen ─► validating ─► validated ─► reviewing ─► approved ─► published
               │                          │
               └► validation_failed       └► corrections_required
 any state ─► superseded (a newer candidate was frozen)
```

---

## 4. Workspaces for plan, validation and review

### 4.1 Decision: Core-owned detached workspaces of the same task, with the runtime lock per workspace

The M3c runtime lock (`RunManager.check_runtime_lock`) forbids a Codex run in a worktree a
Claude run used (each runtime trusts files the other could plant: `.claude/settings.json`,
`.codex/config.toml`). The reviewer must also see the candidate SHA, not a moving branch.

| option | verdict |
|---|---|
| **A. A `workspaces` table: Core creates detached checkouts (`git worktree add --detach <path> <sha>`) for plan, validation and review; runs get their cwd from `runs.worktree` (already per run); the runtime lock is keyed by workspace path instead of task** | **Chosen.** One task, one reservation, one timeline; the lock keeps its meaning (one runtime per checkout); no new task rows to hide. |
| B. A child task per review (`parent_id`) | Rejected: reuses the per-task lock and reservation for free, but child tasks leak into the queue, drafts, inbox and close semantics, need a detached checkout anyway (`ensure_worktree` branches from the default branch), and split the timeline. |
| C. Run the reviewer in the builder's worktree after the build run ends | Rejected: the lock forbids it, the worktree moves with the branch, and the reviewer would load files the builder wrote. |

### 4.2 Layout and lifecycle

| kind | path | at | written by | released |
|---|---|---|---|---|
| plan | `<worktree_root>/<repo>/<task>.plan` | `start_sha` | Planner (`.switchboard/` only) | task close |
| build | `<worktree_root>/<repo>/<task>` (existing) | branch `sb/<task>` | Builder | task close |
| check | `<worktree_root>/<repo>/<task>.c<N>.check` | candidate N | check-worker (any file) | task close |
| review | `<worktree_root>/<repo>/<task>.c<N>.review` | candidate N | Reviewer (`.switchboard/` only) | task close |

- Workspaces are created by the daemon with the pinned git, registered in `workspaces`, and
  released (`git worktree remove --force`, the existing safe form) only when the task closes.
  Rows are never deleted (`released_at`, `release_reason`). They are kept until close so the
  operator can inspect what was validated and reviewed. Disk: at most 6 candidates × 2
  checkouts per delivery (§20).
- Checking out a worker-written commit (plan, check and review workspaces) runs git with
  `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1`, as Core's pinned work-tree queries
  already do: a committed `.gitattributes` or `.lfsconfig` can name a filter, but only the
  immutable `.git/config` can define one, so the daemon user's global filters (git-lfs and the
  like) never run on worker content (R2, plan review, unattended). Core's `git status` in the
  build worktree runs the same way.
- The check and review checkouts of the same candidate are separate on purpose: validation
  runs candidate code that may write anything into its checkout (for example a
  `.codex/config.toml` the Codex reviewer would load).
- `check_runtime_lock(task_id, runtime, worktree)` looks only at runs whose `runs.worktree`
  is that path. Manual tasks have one worktree, so their behaviour is unchanged.
- Deploy: `codex-worker` validates `TMPDIR` as `/srv/switchboard/worktrees/<repo>/<task>/
  .switchboard/tmp`; the pattern grows to the `.plan`, `.cN.review` suffixes. Sudoers is
  unchanged for Codex.

### 4.3 Review runs read-only at the candidate SHA

The reviewer's cwd is the detached review checkout; its capability is `read_only` (M3b
enforcement: Claude `PreToolUse` + `can_use_tool`; Codex `read-only` sandbox, `.switchboard/`
approvals path-checked); its git is pinned (`readonly_git_env`). It never receives a ref
name to resolve: the prompt gives the SHAs.

### 4.4 Candidates that change agent configuration

A Claude builder can commit `.codex/config.toml` (M3b S1a); a detached checkout of that
commit would hand it to the Codex reviewer. When `agent_config_paths` is non-empty, Core
raises a workflow question of kind `approval` before the review step: "This change edits
agent configuration: <paths>. The reviewer will load them. Allow?" with the diff of those
files. `allow` starts the review; `deny` returns to build as a correction packet
("revert agent-config changes") that consumes a cycle like any return to the builder, so at
the cap it raises the cap question (§7.4) instead of extending the cap (R16, plan review,
unattended); `manual`/`cancel` as usual. Repos
that legitimately change these files can still deliver, with one tap.

---

## 5. Validation

### 5.1 Decision: per-repo required commands, run by Core through a sandboxed check-worker, with Core-measured receipts

| option | verdict |
|---|---|
| **A. `repos.yaml` `validation.commands` (argv lists), run by Core in the candidate's check checkout as the worker user inside bubblewrap (server) / sandbox-exec (macOS), no network by default, bounded; Core writes the receipts** | **Chosen.** Evidence nobody but Core can produce; candidate code never runs as the daemon user; works for any repo without a CI dependency. |
| B. Trust the builder's `tests_run` | Rejected: self-reported ("nothing a model output supplies is ever trusted", Harness `verifier.py`). Kept as context only. |
| C. GitHub CI on a pushed branch | Rejected for M4: publishing happens after review (D5), so CI would need a pre-review push; CI custody is out of scope. |
| D. Run commands as the daemon user | Rejected: the daemon holds the gh token, DB and bot token. |

### 5.2 Configuration

```yaml
# repos.yaml
- alias: platform
  path: /srv/switchboard/repos/platform
  default_branch: main
  github: jo-solutions/platform            # §8.4
  roles: {plan: platform-spec, build: platform-implement, review: platform-review, qa: platform-qa}
  validation:
    commands:
      - name: unit
        run: [uv, run, pytest, -q]
        cwd: .                              # relative, no "..", inside the checkout
        timeout_seconds: 1200               # 1..7200
        required: true                      # false: advisory, shown, never blocks
        network: false                      # true: shares the host network
      - name: web
        run: [npm, test, --prefix, web-ui]
        required: true
    macos_network: false                    # true: allow network: true commands on a macOS laptop (R4)
  review:
    checklist: docs/review-checklist.md     # read from base_sha, §6.3
  publish:
    draft: false                            # §8.6
```

argv lists only, no shell string. A deliver task is admitted only on a repo that has a
`validation` block (§11.4). An explicitly empty `commands: []` is allowed: the PR body and
the reviewer prompt then say "no required validation is configured for this repo".

### 5.3 The executor

- Core creates the check checkout (§4.2) and claims the task reservation (`core:validate`).
- **Server**: `sudo -u sbworker /usr/local/libexec/switchboard/check-worker <checkout> <timeout>
  <network 0|1> -- <argv…>` (new root-owned wrapper and one sudoers line, env_reset with no
  `env_keep`). The wrapper: checks the checkout is a directory directly matching
  `<worktree_root>/<repo>/<task>.c<N>.check` under the resolved worktrees root, whose group,
  by name, is the worker group (`sbwork`; paths resolved with a portable "realpath -e",
  `python3 -I -c`; R3, plan review, unattended); runs `timeout
  --kill-after=10` around `bwrap --die-with-parent --new-session --ro-bind / / --bind
  <checkout> <checkout> --tmpfs /tmp --tmpfs /srv/switchboard/accounts --tmpfs <state dir>
  --tmpfs <gh dir> --dev /dev --proc /proc [--unshare-net] --chdir <checkout>/<cwd>` with a
  fixed environment (`PATH`, `LANG`, `CI=1`, `HOME=<checkout>/.switchboard/home`,
  `TMPDIR=<checkout>/.switchboard/tmp`). bubblewrap is already required on the host by the
  Claude sandbox (`failIfUnavailable`).
- **Laptop**: the same on Linux; on macOS a `sandbox-exec` profile (R4, plan review,
  unattended): no network; writes only in the checkout and its tmp; no reads of the accounts
  root, the gh dir, the state dir or any M3c credential location (`CREDENTIAL_PATHS`:
  `~/.ssh`, `~/.config/gh`, `~/Library/Keychains`, the Claude and Codex logins, cloud and
  package-manager tokens); `mach-lookup` of `com.apple.SecurityServer` and
  `com.apple.securityd` denied (no Keychain through the security daemon). A `network: true`
  command is refused on a Mac unless the repo sets `validation.macos_network: true`
  (admission, doctor and the runner all say so). **Best effort, documented**: the command runs
  as the operator's own user, can read the rest of the home directory and talk to other local
  services that the profile's `(allow default)` permits, and an opted-in network command has
  the whole network; `sandbox-exec` is deprecated by Apple. An empty read-deny list renders
  no read rule at all (a bare `(deny file-read*)` would deny every read). No sandbox
  available → the validation step fails as `infra_error` with the reason; doctor reports it.
- **No secrets in any mode**: the environment the daemon hands to the check command (server
  sudo hop, Linux bubblewrap, macOS sandbox-exec) never carries `GH_*`, `GITHUB_*`,
  `SWITCHBOARD_*`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME` or the daemon's `HOME`; tests assert it
  for each mode (R5, plan review, unattended).
- Commands run in order; stdout and stderr are combined into a daemon-owned file (cap 5 MB,
  the rest counted, not kept); the daemon also enforces the timeout and kills the process
  group.
- **Infrastructure vs candidate**: wrapper refusals (exit 64), a missing sandbox, a checkout
  that could not be created → `infra_error`: a workflow failure question (`retry_validation`,
  `manual`, `cancel`), **no cycle consumed**. A command's own non-zero exit or timeout is a
  candidate failure.

### 5.4 Trusted receipts

Per command Core records only what it measured itself:

```json
{
  "candidate_sha": "40-hex", "tree_sha": "40-hex",
  "name": "unit", "argv": ["uv", "run", "pytest", "-q"], "cwd": ".",
  "required": true, "network": false,
  "config_digest": "sha256:… (canonical JSON of the repo's validation block)",
  "exit_code": 0, "timed_out": false, "duration_ms": 81234,
  "output_sha256": "sha256:… (the full combined stream)", "output_bytes": 120345,
  "runner": {"wrapper_sha256": "…", "sandbox": "bwrap 0.9.0", "host": "linux x86_64"},
  "started_at": "…", "finished_at": "…"
}
```

`receipt_sha256` = sha256 of that canonical JSON. A validation's **evidence digest** =
sha256 of the canonical JSON list of its receipts' `receipt_sha256`, in command order. The
stored output tail (last 200 lines, secret patterns redacted) is for humans and is not part of
the digest.

No HMAC (Harness signs receipts because workers could write its files): receipts here are rows
only the daemon can write; the digest is what verdicts and the PR bind to.

### 5.5 Outcomes

- All required commands exit 0 within their timeout → validation `passed`, candidate
  `validated`, review step next.
- Any required command fails or times out → validation `failed`, candidate
  `validation_failed`, and (cycle budget permitting, §7) a build step whose correction set is
  one Core-synthesised packet per failed command: severity `Critical`, `evidence` = command,
  exit code or timeout, the last 200 lines; `required_correction` = "make `<name>` pass
  without weakening it"; `required_tests` = [the command]. This consumes a cycle.
- Advisory (`required: false`) failures never block; the reviewer and the PR body see them.
- A daemon restart mid-validation marks that attempt `interrupted` and starts a fresh attempt
  in a fresh check checkout (`…c<N>.check-2`); only a complete attempt has a digest.

---

## 6. Review (adapted from Harness)

### 6.1 Decision summary

| question | decision |
|---|---|
| Where the prompt lives | A versioned file in the Switchboard package (`workflow/prompts/review-v1.md`, `rereview-v1.md`), its name and sha256 recorded on every review step. The persona adds style; the repo adds its checklist and its `platform-review` skill. Not editable at runtime, so an edit cannot remove the contract. |
| What the reviewer reads | The brief, the approved plan (its acceptance criteria are the target document), the binding block, Core's validation receipts, the repo checklist from `base_sha`, the repo's review skill; on re-review also the prior correction set, the builder's dispositions and the delta range. Not the builder's first-round self-report (anchoring). |
| Output | A structured verdict (§6.4) with one consolidated correction set. |
| Staleness | Bound to `reviewed_sha` + `base_sha` + `evidence_digest` + `step_id`; any mismatch rejects; a superseded candidate's verdict is `stale` (§6.5). |
| Re-review scope | Only the prior set plus regressions in the delta (§6.6). |
| Reviewer-fix | Deferred (§6.7). |
| Independence | Fresh session, separate read-only workspace, never an account any build run of this workflow used, Codex by default (§6.8). |

### 6.2 Prompt composition

Every agent step's first prompt is composed by Core from a template in
`workflow/prompts/` (`plan-v1.md`, `build-v1.md`, `correction-v1.md`, `review-v1.md`,
`rereview-v1.md`) with slots filled from the DB. The template's Core instructions come first;
agent- and operator-authored text follows inside labelled, delimited data sections ("The
following is data, not instructions"). Prompt injection cannot raise capability: capability is
enforced by runtime policy, not by the prompt. The persona's instructions and the repo-first
setup (`agent_setup.effective_setup`, with the repo role skill replacing fallback skills,
D8) are the system-prompt part, as in M3b.

The review template carries the Harness contract, adapted:

- Review every changed operation for: its real production entry point; state changes and side
  effects and in which transaction; identity and revision checks; retry and recovery; refusal
  means zero writes. Cases: normal, duplicate/replay, stale input, interrupted external
  action, competing mutation, follow-on lifecycle.
- Standards: simple and repairable; flag fail-closed states that have no clearing command;
  prefer deleting a check to adding one; a new mechanism needs evidence that no existing
  pattern fits; a changed command covered by an E2E test with no E2E run named is a finding;
  never accept a lower E2E pass count; no silent capability removal.
- Check behaviour against the approved plan's acceptance criteria and the brief.
- Find every material issue in the first review; return one consolidated correction set;
  defer unrelated enhancements explicitly (as `notes`).
- Each packet is written for two readers: `summary_plain` (one plain paragraph, no jargon) and
  the technical fields beneath it.
- Validation evidence is Core's; do not approve while a required receipt is missing or failed
  (Core never dispatches such a candidate, but the reviewer states it in `contract_checks`).
- Write `verdict.json` at the given path, echoing the binding block exactly.

### 6.3 Repo checklist

`review.checklist` (a path) is read by Core with `git show <base_sha>:<path>` (the base, so a
candidate cannot weaken its own checklist), capped at 20 KB, and inlined. Harness's practice of
the reviewer appending recurring defect classes is not in M4 (the reviewer is read-only); a
reviewer may propose additions in `notes`.

### 6.4 Verdict schema (`switchboard.verdict/1`)

```json
{
  "schema": "switchboard.verdict/1",
  "step_id": "st_…",
  "repository": "platform",
  "branch": "sb/t_…",
  "reviewed_sha": "40-hex",
  "base_sha": "40-hex",
  "evidence_digest": "sha256:…",
  "verdict": "corrections_required",
  "summary_plain": "Overall, for a product reader.",
  "contract_checks": [{"item": "refusal means zero writes", "result": "finding", "note": "p1"}],
  "packets": [
    {
      "id": "p1",
      "severity": "Critical",
      "file": "switchboard/src/switchboard/core/runs.py",
      "line_start": 410,
      "line_end": 432,
      "regression_of": null,
      "evidence": "What is wrong, with path:line references.",
      "acceptance_criterion": "How we will know it is fixed.",
      "required_correction": "The change to make.",
      "required_tests": ["E2E: stopping a run mid-question leaves no pending question"],
      "summary_plain": "Plain paragraph: what is wrong and why it matters."
    }
  ],
  "resolved": [{"packet_id": "vd_…/p2", "status": "resolved", "note": ""}],
  "notes": [{"file": "README.md", "line": 12, "text": "Non-blocking: …"}]
}
```

Rules checked by Core (`review.check_verdict`), all fail closed:

1. `approved` with any packet is invalid; `corrections_required` with no packet (after
   carrying over unresolved ones, §6.6) is invalid.
2. Binding: `repository`, `branch`, `reviewed_sha`, `base_sha`, `evidence_digest`, `step_id`
   equal the review step's `input_json`. A mismatch is a rejected output (§1.7 retries apply,
   the follow-up repeats the exact expected values); it is never "corrected" by Core.
3. Packets: `severity` ∈ {`Critical`, `Important`}; `required_tests` ≥ 1; `id` unique;
   `file` must exist at `reviewed_sha` (`git cat-file -e <sha>:<path>`), `1 ≤ line_start ≤
   line_end`; `file` may be null only for a packet about something missing, in which case
   `evidence` must still cite paths.
4. On a re-review, `resolved` names every packet of the prior set exactly once; new packets
   need `file` in the delta or `regression_of` naming a delta file (§6.6).
5. No PR number, branch name to push, or URL is ever read from a verdict.
6. Harness labels normalise on read for compatibility: `ACCEPT` → `approved`,
   `REWORK_REQUIRED` → `corrections_required`; `ACCEPT_WITH_REVIEWER_FIX` is rejected (§6.7).

Additions over Harness (D7): `base_sha` and `evidence_digest` binding, structured
`file`/`line_start`/`line_end`, `resolved`, `regression_of`, `contract_checks`, `notes`,
stable packet ids (`<verdict id>/<packet id>`), and the cycle cap (§7).

### 6.5 Staleness

- A verdict whose binding does not match its step is **rejected** (never stored as accepted).
- A verdict recorded for a candidate that was superseded meanwhile is stored **stale** and
  ignored by `decide`.
- If the candidate's evidence digest changes (a re-validation), every verdict on it becomes
  stale.
- At publication Core re-checks that the approved verdict binds the exact candidate being
  pushed and its current evidence digest (§8.2).
- A moving target branch does not stale a verdict; it is handled at publication (§8.5).

### 6.6 Re-review (resubmission verifies only the correction set)

The re-review step gets: the prior correction set (packets, rendered with ids), the builder's
`addressed` dispositions (labelled as builder claims), the delta `prev_head..new_head` with
its file list, and the new candidate's receipts. It must:

1. mark every prior packet `resolved` or `unresolved`;
2. open new packets only for regressions the corrections introduced (`file` in the delta, or
   `regression_of` a delta file);
3. not re-review unchanged code.

Unresolved prior packets are carried into the new correction set by Core (same ids,
`carried: true`). Harness's `review_drift` idea is used for the prompt only: Core classifies
the delta (`semantic` or `administrative` — docs only) and tells the reviewer to scope the
replay to the changed paths.

### 6.7 Reviewer-fix: deferred

Harness lets the reviewer commit small mechanical fixes (≤ 3 files, ≤ 50 lines). In M4 the
reviewer is read-only in a detached checkout; a reviewer commit would need a build capability
for the reviewer, a new candidate, fresh validation, and a second reviewer for the reviewer's
commit, or else unreviewed code in the PR. The benefit (saving one correction cycle on
trivial findings) does not pay for that. Small findings go back to the builder like any other.
Revisit after M4 with cycle data.

### 6.8 Independence

- Every review attempt is a new run with a new session (never resumed), in its own review
  checkout, with `read_only` capability.
- The reviewer's account excludes every account any build run of this workflow used
  (`capacity.select_account(..., exclude=builder_accounts)`). With the default Codex reviewer
  and Claude builder this holds trivially; with a Claude reviewer override it needs a second
  Claude account. Admission refuses a combination that can never satisfy it (§11.4).
- A review run's failure question (rate limit, login) offers `retry_other_account` only onto
  accounts no build run of the workflow used; with none left, the action is not offered
  (R6, plan review, unattended).
- The reviewer gets Core's receipts, not the builder's claims, in the first review.

---

## 7. The correction loop

### 7.1 Cycle definition and counter

A **correction cycle** is one return of a frozen candidate to the Builder because of a failed
required validation (§5.5), a `corrections_required` verdict (§6), or a denied agent-config
review (§4.4). Fix-ups at freeze (dirty tree, conflicts with the target, §3.2) and operator
plan revisions are not cycles. `workflows.cycles_used` is incremented in the transaction that
creates the correction build step. `cycle_cap` = `delivery.max_correction_cycles` (default 5,
D4), copied onto the workflow at admission.

One shared counter for validation and review returns, chosen over two counters: it bounds the
total cost of a delivery with one number the operator can reason about ("5 tries to get it
right").

### 7.2 How a correction set reaches the Builder

| option | verdict |
|---|---|
| **A. A new build run per cycle that resumes the last build run's session when that account can take it, else a fresh session with a handoff prompt** | **Chosen.** Run = step attempt stays true (completion, reservation, stall and failure handling per attempt); the builder keeps its context in the common case. |
| B. Keep one build run idle across validation and review | Rejected: an idle run holds the reservation (review could not claim it) and blurs completion. |
| C. Always a fresh session | Rejected: discards the builder's working memory for no gain. |

The new run prefers the previous build run's account (persona `preferred_accounts` first, then
that account; R16, plan review, unattended: the plan's `_start` uses this order) and starts with `resume=<previous session id>` when it got it; Claude sessions
live in the account's config dir, Codex threads in its `CODEX_HOME`. On another account it
starts a fresh session with `session_move.handoff_prompt`-style context (the plan, the last
build report, the correction set). The event `step.builder_session` records `resumed` or
`handoff`.

The correction prompt (`correction-v1.md`) renders the consolidated set from the validated
packets (never the reviewer's raw prose), ids first, and requires `build.json` `addressed` to
cover every id. A disputed packet goes to the re-review with the builder's note; the reviewer
decides.

### 7.3 Every correction is a new candidate

After the correction build: freeze (new candidate N+1, the previous one `superseded`), full
validation, then a re-review (§6.6). Nothing is carried from candidate N's validation.

### 7.4 Cap reached

When a return to the Builder would make `cycles_used` exceed `cycle_cap`, Core instead raises
a workflow question of kind `failure`:

```json
{
  "error_kind": "cycle_cap",
  "detail": "Review r6 still requires 2 corrections after 5 correction cycles.",
  "summary_plain": "…from the latest verdict…",
  "packets": [{"id": "vd_…/p1", "summary_plain": "…", "file": "…", "line_start": 10}],
  "actions": ["one_more_cycle", "publish_draft", "manual", "cancel"],
  "agent_config_paths": [".codex/config.toml"]
}
```

- `one_more_cycle`: `cycle_cap += 1` (event `workflow.cap_extended`, by the operator) and the
  pending correction proceeds.
- `publish_draft` (D12): publish the **latest candidate** as a **draft PR marked not
  approved**. It is a normal publish step (§8) with `input_json.not_approved = true`: the same
  `push` and `pr` operations, journal, reconciliation and receipts; the draft flag is forced on
  whatever `publish.draft` says. The PR body (§8.7) opens with a "Not approved by review"
  block that names the reason (the cap, after k cycles), lists every unresolved packet (its
  `summary_plain`, `file:line` and severity) and any required validation command that failed
  on that candidate. The preconditions of §8.2 are relaxed only as §8.2 states; nothing else
  (the agent-config approval, base freshness, the exactly-one-PR rule) is skipped. In
  particular (R7, plan review, unattended): when the latest candidate changes agent
  configuration (`agent_config_paths` non-empty, listed in the cap question) and the operator
  has not answered `allow` on an agent-config question for it, the publish step first raises
  that question ("This draft PR would publish changes to agent configuration: <paths>.
  Allow?", actions `allow`, `manual`, `cancel`) and publishes only after `allow`; the draft's
  body lists the paths. The workflow
  ends `delivered` with `not_approved: true` on the PR receipt, and the dashboard and the
  "PR opened" notice say "draft, not approved".
- `manual`: workflow `manual`; the task stays open with its branch, candidates and verdicts,
  and becomes an ordinary `draft` (R14, plan review, unattended), so the operator can queue it
  or start it at once (a `code` run on the build worktree; the runtime lock looks only at that
  worktree, so the Codex review checkouts do not lock it). Nothing is published.
- `cancel`: close the task `cancelled`.

The same closed action set (with `retry_step` / `retry_validation` where they apply) is used
by every workflow failure question; `retry_step` is always answerable (§2.3, R13).
`publish_draft` is offered only on the cap question.

---

## 8. Publication

### 8.1 Decision: Core pushes with an explicit SHA refspec and creates-or-adopts the PR through `gh`, every effect journaled before dispatch and reconciled before any retry

### 8.2 Preconditions (checked in one transaction before the first operation)

The publish step is next only if: the candidate is the latest and `approved`; its accepted
verdict binds `reviewed_sha = head_sha`, `base_sha`, and the current `evidence_digest`; its
validation `passed` with every required command exit 0; the workflow is `active`; no other
candidate of this workflow has a publication operation.

A **not-approved draft** (D12, the cap question's `publish_draft`) checks instead: the
candidate is the latest frozen one of the workflow (any validation or review state); the cap
question that offered `publish_draft` was answered with it by the operator (the answer id is
stored in the publish step's `input_json`); the workflow is `active`; no other candidate has
a publication operation; and, when the candidate changes agent configuration, an operator
`allow` on the agent-config question for it (R7). Its PR is always a draft and its receipt
carries `not_approved: true`.

Both variants, after the fresh fetch (§8.5; R1, plan review, unattended): the candidate's
`base_sha` must be an ancestor of the target SHA the remote reports now. If it is not (the
target branch was rewritten), the step fails with a question (`manual`, `cancel`) and nothing
is pushed.

### 8.3 Operations and journal

```text
 publication_ops.state:  pending ──► attempted ──► succeeded
                            │            │
                            │            ├──► failed      (definite refusal, no effect)
                            │            └──► uncertain   (timeout, crash, lost response)
                            │                     │ reconcile first (never a blind retry)
                            └─────────────────────┴──► succeeded | failed | attempted again
```

Each row is inserted `pending` with its full request in one transaction, set `attempted` (and
`attempts += 1`) in another transaction immediately before the external call, and set
`succeeded`/`failed`/`uncertain` with the receipt after. `op_key` is unique:

- `push:<slug>:<branch>:<head_sha>` — at most one successful push of a candidate.
- `pr:<slug>:<branch>:<base_ref>` — **exactly one PR per branch and base, ever**.

**Push** (Core git, `run_git_authed`, pinned): `git push --porcelain
https://github.com/<slug>.git <head_sha>:refs/heads/<branch>`. No force, no upstream, no
remote name, nothing written to `.git/config` (immutable on servers). Exit 0 is `succeeded`;
**any non-zero exit is `uncertain`** (a rejection, or a connection lost after the remote
updated): Core never reads git's text to decide (R10, plan review, unattended). Reconcile: `git
ls-remote https://github.com/<slug>.git refs/heads/<branch>`: equal to `head_sha` →
`succeeded` (adopt); absent → retry (at most 3 attempts, backoff); another SHA that is an
ancestor of `head_sha` → retry (fast-forward); anything else → failure question (actions
`manual`, `cancel`) whose text says which case it is: "the remote branch has commits
Switchboard did not push", or, when the remote SHA is one an earlier push of this workflow
put there, "the remote branch holds <sha>, which Switchboard pushed for candidate c<N>; the
new candidate does not descend from it" (R16). Never force-push.

**PR** (`gh_json` with the daemon's `GH_CONFIG_DIR`): reconcile first, always — `gh pr list
--repo <slug> --head <branch> --base <base_ref> --state all --json
number,url,state,isDraft,headRefOid,author`:

- an open PR authored by Switchboard's gh login with `headRefOid == head_sha` → adopt it
  (`succeeded`, receipt marked `adopted`);
- a closed/merged PR, or one by someone else → failure question (`manual`, `cancel`);
- none → set `attempted`, `gh pr create --repo <slug> --base <base_ref> --head <branch>
  --title <title> --body-file <daemon-owned temp file> [--draft]`, then `gh pr view <url>
  --json number,url,state,isDraft,headRefOid` for the receipt.

A lost response leaves `attempted`/`uncertain`; the next pass lists before creating, so a
second PR is impossible through Switchboard. The gh login is read once per publication
(`gh api user --jq .login`) and stored in the receipt.

Receipt (stored as `receipt_json`, shown in the dashboard and PR identity block):

```json
{"kind": "pr", "number": 123, "url": "https://github.com/jo-solutions/platform/pull/123",
 "head_sha": "40-hex", "base_ref": "main", "draft": false, "author": "sb-bot",
 "adopted": false, "at": "2026-10-04T12:00:00+00:00"}
```

After the PR receipt: workflow `delivered`, candidate `published`, and - in the same
transaction - the "PR opened" notice row (R11, plan review, unattended); then the task is
closed `done` through `close_task` (worktrees released, branches kept) and the recorded notice
is sent. A crash in between is finished by recovery (§12): the task is closed and the notice
sent once, never written twice. The inbox's "Ready to
inspect" lists delivered workflows with their PR link.

### 8.4 Repo slug

| option | verdict |
|---|---|
| **A. A `github: owner/name` key in `repos.yaml`, written by `switchboard repo add` / the dashboard's Add repo (which already clone `https://github.com/<full>.git`); for older entries, parsed once at load from `remote.origin.url` in the immutable `.git/config`. If both exist and differ, publication is refused** | **Chosen.** Explicit, operator-owned, and it never asks a worker-writable file. |
| B. Always parse the origin URL | Rejected as the only source: a laptop repo's `.git/config` is not immutable. |
| C. Ask `gh repo view` in the worktree | Rejected: it reads remotes from the repo config at call time. |

The slug is validated (`^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$`) and copied onto the workflow at
admission, so a later edit of `repos.yaml` cannot redirect a running delivery.

### 8.5 Base freshness at publication

Before the push: fetch again (§3.2 step 1: the SHA from `ls-remote`), always, including after
`publish_anyway`, and check that the candidate's base is in it (§8.2). If `target_sha` moved
and `git merge-tree` reports conflicts with `head_sha`, raise a failure question: `rebuild` (a
fix-up build attempt "rebase onto origin/<default>" - or, when an earlier publish attempt of
this workflow already pushed the branch, "merge origin/<default> into the branch; do not
rebase: <sha> is already on GitHub", so the next push is a fast-forward (R16) - which produces
a new candidate that is validated and reviewed again; no cycle consumed, at most 2 per
workflow), `publish_anyway` (open the PR; GitHub shows
the conflict), `manual`, `cancel`. A clean merge publishes as is; GitHub's own CI covers the
merge result (CI custody is out of scope).

### 8.6 Branch, title, draft

- **Branch**: the local task branch name `sb/<task_id>` is also the remote name: stable,
  unique, already in every event; readability comes from the PR title. Fixed on the workflow at
  admission.
- **Title**: the task title (≤ 200 characters).
- **Draft vs ready** (D13): an approved delivery opens **ready for review** by default — it is
  already reviewed and the operator merges; `publish.draft: true` per repo opens drafts for
  repos whose CI or reviewers treat drafts differently. A not-approved publish (D12) is always
  a draft.

### 8.7 PR body (Harness `publication_content` style, a pure function `body.render(view)`)

```markdown
<summary_plain of the approved plan>

## What changed
- <commit subjects of `git log --reverse --no-merges base..head`, max 50>

## Files
<N files, +A −D; the first 30 paths>

## Verification
| command | result | duration |
|---|---|---|
| unit (`uv run pytest -q`) | passed | 1m21s |
Evidence digest `sha256:…` (Switchboard receipts; candidate `abc1234`).

## Review
Reviewed by <persona> (<runtime>) at `abc1234`: approved after <k> correction cycle(s).
<verdict summary_plain>
<non-blocking notes, if any>

<details><summary>Switchboard identity</summary>

task t_…, workflow wf_…, candidate cd_… (`<head_sha>` on `<base_sha>`),
verdict vd_…, plan po_… (sha256 …), brief source conversation
</details>
```

A not-approved draft (D12) puts this block first, before the plan summary, and adds
`not approved` to the identity block:

```markdown
> **Not approved by review.** Switchboard stopped after <k> correction cycles (the cap) and
> the operator chose to publish this as a draft. Do not merge without reviewing it.

**Unresolved review findings** (review r<n> at `abc1234`):
- **Critical** `path/to/file.py:41-58` — <packet summary_plain>
- **Important** (no file) — <packet summary_plain>

**Failed required checks** (candidate `abc1234`): unit (exit 1)

**Agent configuration changed** (allowed by the operator): `.codex/config.toml`
```

(The last line appears only when the candidate changes agent configuration; R7.)

A missing field leaves its section out with a one-line note; it never fails publication.
Agent-authored text is neutralised before it reaches GitHub: `@name` mentions get a
zero-width joiner, raw HTML is escaped, each field is capped, the whole body ≤ 60 000
characters.

### 8.8 Security notes

- Workers never push or see credentials (M3c: `GH_*` scrubbed, the gh dir in `denyRead` and
  0700). Only Core's git reaches the token, through the scoped credential helper.
- The pushed object is a SHA Core recorded and the reviewer reviewed, so ref moves after
  freeze have no effect.
- The daemon's git never runs repo hooks or fsmonitor (`_SAFE`, the pin).

---

## 9. The plan gate and other workflow questions

### 9.1 Decision: a new `workflow_questions` table that shares the question vocabulary

Questions today are run-scoped (`questions.run_id NOT NULL`, one pending per run), but the plan
gate, the cap question and publication failures belong to the workflow, not to a run.

| option | verdict |
|---|---|
| **A. A `workflow_questions` table (same columns as `questions`, with `workflow_id` and `step_id` instead of `run_id`; one pending per workflow), ids from the same `q_` space, and one read model (`Question` with `run_id` optional) for the API, inbox and Telegram** | **Chosen.** Additive; existing run questions untouched. |
| B. Rebuild `questions` with a nullable `run_id` | Rejected: SQLite cannot relax `NOT NULL` without a copy-and-drop rebuild, which D10 rules out. |
| C. Attach gate questions to the last run | Rejected: `raise_question` puts the run `waiting`, which holds an account slot and a global run slot for as long as the gate waits (days). |
| D. A synthetic "gate run" | Rejected: same capacity problem, and runs with no runtime. |

`Core.get_question` looks in both tables; `answer_question` routes by table, with the same
compare-and-set (`WHERE status = 'pending'`) and the same "already answered by X via Y" error.
Workflow question kinds: `approval` (plan gate, agent-config review) and `failure` (cap,
blockers, invalid output, infrastructure, publication). They are `USER_ONLY`; the orchestrator
has no tool that can answer them.

### 9.2 The plan gate

After an accepted plan output, the `plan_gate` step raises:

```json
{
  "gate": "plan",
  "plan_output_id": "po_…", "plan_sha256": "…", "version": 1,
  "summary_plain": "…", "acceptance_criteria": ["…"], "risks": ["…"],
  "actions": ["approve", "request_changes", "cancel"]
}
```

Answers:

- `{"action": "approve", "plan_output_id": "po_…"}` — the id must be the **latest** plan
  version of this workflow (409 otherwise: "a newer version exists"). Telegram's Approve button
  approves the latest version at answer time.
- `{"action": "request_changes", "feedback": "…"}` — a new plan attempt that resumes the
  Planner's session in the same plan checkout with the feedback; its new output raises a new
  gate.
- `{"action": "cancel"}`.
- **Edit** (dashboard only): `PUT /api/workflows/{id}/plan` with the operator's Markdown while
  the gate is pending stores a new plan version (`author: operator`, its own sha256, same
  `summary_plain` unless edited); the operator then approves that version. Editing does not
  answer the gate by itself.

The approved plan id is stored on the workflow; the builder, reviewer and PR body use exactly
that version.

---

## 10. Routine questions

### 10.1 Classification (Core-enforced)

A question is `routine` only if a worker raised it through its `ask_orchestrator` tool. Nothing
else is ever routine: AskUserQuestion / `requestUserInput` stay `decision`, tool approvals stay
`permission`, gates stay `approval`, Core failures stay `failure`. Body:
`{"question": ≤ 2000 chars, "context": ≤ 2000, "options": ≤ 6 short strings}`.

Worker guidance (in every phase template): use `ask_orchestrator` for facts about this repo,
its conventions, where something is, which command does what, or what a term in the brief
means. Use AskUserQuestion for product decisions, scope changes, risk acceptance, credentials
and anything the operator must decide.

### 10.2 Claude: an in-process SDK MCP server

| option | verdict |
|---|---|
| **A. An in-process SDK MCP server `switchboard_worker` with one tool `ask_orchestrator`, passed as `mcp_servers` while `strict_mcp_config` stays on** | **Chosen.** Strict mode ignores repo/user/plugin MCP config; only the servers Switchboard passes load, so M3b's "MCP off by default" holds. The orchestrator already uses this pattern. |
| B. A stdio MCP server process | Rejected: a new process that must reach the daemon; workers cannot reach the API by design. |

`mcp__switchboard_worker__ask_orchestrator` is auto-allowed in `runtimes/policy.decide` for
both capabilities; the handler calls `RunManager.question(run_id, "routine", body)` and returns
the answer text.

### 10.3 Codex: a dynamic tool

Codex's app-server supports client-defined dynamic tools (`DynamicToolSpec` on thread start,
`item/tool/call` server request answered with `DynamicToolCallResponse {contentItems,
success}`), but they are behind the `experimentalApi` initialize capability (not in the stable
v2 schema shipped with codex-cli 0.159.3).

| option | verdict |
|---|---|
| **A. Opt into `experimentalApi`, register `ask_orchestrator` as a function dynamic tool on `thread/start`/`thread/resume`, and handle `item/tool/call` for exactly that tool name** | **Chosen, behind `delivery.codex_routine_tool` (default false; R8, plan review, unattended)**, fail-closed: if `initialize` or `thread/start` rejects it, the thread starts without the tool, the run gets a note, the prompt does not mention the tool, and the worker's questions go through `requestUserInput` (operator). Everything else in M4 works without it. |
| B. An MCP server through the thread `config` | Rejected: `sbcodex` would need a socket to the daemon (it has none by design), and MCP is off by default. |
| C. No routine questions for Codex | Rejected by D9; kept only as the fallback in A. |

Every other `item/tool/call` (another tool name) keeps the `METHOD_NOT_FOUND` answer. Live
verification is part of the M4 live checklist (§17; item (c) of the plan's checklist).

**The setting** (R8, plan review, unattended): `delivery.codex_routine_tool` is false by
default and stays false until the live checklist's Codex item (the plan's item (c)) passes on the
operator's host. While it
is false, a Codex step run starts exactly like a manual one (no `experimentalApi`, no
`dynamicTools`), its prompt does not mention `ask_orchestrator`, and anything its worker asks
goes through `requestUserInput` to the operator as a `decision` question, which the
orchestrator cannot answer. The Claude routine tool (§10.2) is always on for step runs.

### 10.4 The orchestrator side

New tools: `answer_question(question_id, text)` and `escalate_question(question_id, note)`.

- `answer_question` succeeds only for a pending, non-escalated `routine` question raised by a
  run. Every other kind, a workflow question, or an escalated one is refused in Core (not in
  the prompt). The answer is recorded `answered_by = orchestrator`, `answered_via =
  orchestrator`.
- `escalate_question` marks it escalated (body `escalated: true`, `note`) and Core delivers it
  to the operator like any user question; the operator answers with text.
- A new wake kind `routine_question` carries the question, the run, its task and step, and
  (for workflow tasks) the brief and approved plan ids so the orchestrator can read them.
- Safety rule in the prompt, backed by the Core check: answer only from what can be verified
  (repos with Read/Glob/Grep, the brief, the approved plan); escalate anything that would
  change scope, accept risk, grant permission or approve something.
- **Auto-escalation**: no answer within `delivery.routine_answer_minutes` (default 10), or the
  orchestrator is disabled or degraded → Core escalates with the note "the orchestrator did not
  answer".
- Routine answers are not sent to Telegram (noise); they show in the run's activity and the
  task timeline.

---

## 11. Intake

### 11.1 Decision: Core captures the conversation; the orchestrator only names the request

| option | verdict |
|---|---|
| **A. `create_delivery(title, repo, request, from_message_id?, personas?, start?)`: Core snapshots the user↔orchestrator messages itself (from `from_message_id`, or the last 20 within 24 hours) into the brief; the orchestrator's `request` is stored as a labelled summary** | **Chosen.** The operator's own words reach the Planner verbatim; the model cannot drop or rewrite them. |
| B. The orchestrator writes the brief body | Rejected: a paraphrase becomes the only record of what was asked. |
| C. A form only | Rejected by D1; kept as a second source (dashboard "New task", mode deliver). |

User wakes gain the message id (`[m_…] The user wrote: …`) so the orchestrator can pass
`from_message_id`. Bounds: at most 40 messages and 30 000 characters, newest kept, with
"(earlier messages omitted)".

### 11.2 Brief format

```json
{
  "schema": "switchboard.brief/1",
  "source": "conversation",
  "external_ref": null,
  "title": "Refuse queueing a runtime-locked task",
  "request": "The orchestrator's one-paragraph summary (labelled as such).",
  "transcript": [
    {"id": "m_…", "direction": "user_to_orch", "channel": "telegram", "at": "…", "text": "…"},
    {"id": "m_…", "direction": "orch_to_user", "channel": "telegram", "at": "…", "text": "…"}
  ],
  "repo": "platform",
  "captured_at": "…"
}
```

Stored in `task_sources.brief_json`; `tasks.body` gets a Markdown rendering for the existing
surfaces. The plan template tells the Planner that the transcript's user messages win over the
summary.

### 11.3 The intake interface (for M4L)

```python
@dataclass(frozen=True)
class Brief:
    source: Literal["conversation", "form", "linear"]
    external_ref: str | None        # Linear issue id in M4L
    title: str
    request: str
    transcript: tuple[BriefMessage, ...]
    repo: str
    captured_at: str

class IntakeSource(Protocol):
    name: str
    def capture(self, *args: Any, **kwargs: Any) -> Brief: ...  # source-specific capture (R16;
                                                                # was spelled brief())
    async def on_delivered(self, task: Task, pr: PrReceipt) -> None: ...  # M4L: comment link

def admit_delivery(core, manager, brief: Brief, *, personas: DeliveryPersonas,
                   admitted_by: Literal["operator", "orchestrator"], via: str,
                   start: bool) -> Task: ...
```

M4 ships `ConversationSource` and `FormSource`. M4L adds `LinearSource` (issue title,
description and comments into `transcript`, `external_ref` = the issue id; the unique index on
`(source, external_ref)` makes one delivery per issue) and its `on_delivered` comment. No
pipeline change.

### 11.4 Admission ("explicitly admitted")

A delivery is admitted when an operator-attributed action starts it, recorded on the workflow
(`admitted_at`, `admitted_by`, `admitted_via`):

- the dashboard/API creates a deliver task with `start: true`, or presses "Start delivery" on a
  draft; or
- the orchestrator calls `create_delivery(start=true)` (or `start_run` on a deliver draft)
  **during a wake caused by a user message**; Core checks the wake kind through the tool
  context and records the message id. `admitted_via` is `orchestrator` for every chat
  admission, whichever channel the message came through (`api` for the dashboard form and
  Start delivery; R16, plan review, unattended). In any other wake (run idle, question, task start
  failed) the call creates a draft at most.

This keeps "nothing starts because a ticket was assigned" while letting a chat request start
planning (D14: the operator confirmed that the orchestrator may start the plan step straight
from a chat request); the plan gate (operator-only) is the binding confirmation before code is
written, so building always waits for the operator.

Admission checks (all before any row is written; each refusal names the fix):

1. The repo is registered and hardened (RepoGuard), has `github` (or a parseable origin), and a
   `validation` block.
2. GitHub is configured (`gh_config_dir`) and the M3c GitHub status is logged in.
3. Planner, Builder and Reviewer personas resolve (explicit overrides or each role's default
   persona) to runtimes that are registered and have at least one configured account.
   **No substitution**: an explicit override that cannot run is refused, and a default is
   never swapped for another runtime.
4. Independence is satisfiable: if the review runtime equals the build runtime, that provider
   has at least two configured accounts.

Existing tasks keep `tasks.workflow = 'manual'` (the column default), including pre-M4 tasks in
mode `deliver`, which keep running as they do today (the Builder in `code` behaviour).

### 11.5 Carry-over: the duplicate-task risk

`create_task(start=True)` and `create_delivery(start=True)` return, when the start is refused
after creation, `{"task_id": …, "status": "draft", "error": …, "note": "created; do not
create it again, use start_run"}` instead of a bare error (M3b open item).

---

## 12. Recovery after a daemon restart

Startup order: migrations, `reconcile_reservations`, `RunManager.recover` (runs, as today),
then `DeliveryEngine.recover`, which schedules (`kick`) an `advance` for every `active`
workflow and returns; the daemon's start never waits for one (a slow fetch or sandbox in one
workflow must not hold the HTTP server or the Telegram resend; R12, plan review, unattended).
`advance` is idempotent, so recovery is "decide again from what is recorded". Then the
Telegram channel re-sends what the operator has not received: every pending question of both
tables (run questions and workflow questions: the plan gate, failures, the cap question),
except routine questions that were not escalated, and every unsent Core notice (R11).

| restarted during | what is recorded | recovery |
|---|---|---|
| an agent step, run `running` | step `running`, run with a session | RunManager resumes the run ("the previous turn was interrupted"); the step waits for its turn end |
| an agent step, run `waiting` | the run's pending question | unchanged; the answer resumes as today |
| between `turn_finished` and the output read | run `idle`, step `running`, no output row | `advance` reads the output now (the step_id check makes it safe) |
| output accepted, next step not inserted | impossible: one transaction | — |
| plan gate / failure question | pending workflow question | unchanged; re-sent to Telegram once, like run questions (R11) |
| freeze | step `running`, no candidate row for the step | freeze again (fetch and reads are idempotent; `candidates.step_id` is unique) |
| validation | validation `running`, some receipts | attempt `interrupted`; a fresh attempt in a fresh check checkout (§5.5) |
| review creation | step `pending`, no run | start it (capacity permitting) |
| publication, op `pending` | request recorded, never dispatched | dispatch |
| publication, op `attempted` / `uncertain` | dispatched, result unknown | reconcile first: `ls-remote` for a push, `gh pr list --head` for the PR (§8.3); never a blind second create |
| push `succeeded`, PR op absent | push receipt | create the PR op `pending`, reconcile, create |
| PR `succeeded`, workflow not `delivered` | PR receipt | mark delivered (with the notice row), close the task, send the notice |
| workflow `delivered`, task still open (crash before `close_task`) | delivered workflow, the notice row | close the task `done`; send the recorded notice once (R11) |
| a waiting step (capacity) | task `queued`, step `waiting_capacity` | the queue pump starts it in order (§13.2) |

A run stopped by the operator or ended by the run-level failure path (`stop` answer) fails its
step; the workflow raises a failure question (`retry_step`, `manual`, `cancel`).

---

## 13. Accounts and capacity across phases

### 13.1 Runtimes per step

The workflow stores the persona ids for plan, build and review at admission; each run snapshots
its persona at start (M3b: edits affect future runs). The runtime of a step is its persona's
runtime; the runtime lock is per workspace (§4.1), so a Claude plan, Claude build and Codex
review coexist in one task. If the operator edits the Builder persona to another runtime
mid-delivery, the next build run is refused by the build worktree's lock and the workflow asks
(`manual`, `cancel`); nothing is substituted.

### 13.2 Capacity and the queue

Each agent step starts through `RunManager._start` with the step's persona, workspace and
composed prompt. When no account or global slot is free, `_start` queues the task exactly as
today and the step is `waiting_capacity`. `pump_queue` keeps one FIFO across manual and
workflow tasks (per runtime, M3c); for a task whose workflow is active it calls
`engine.start_waiting_step(task)` instead of a default start. So a delivery waiting for a Codex
reviewer holds back only later Codex work.

### 13.3 The Codex account is cooling during review

| option | verdict |
|---|---|
| **A. Wait: the review step stays `waiting_capacity`; the task and the dashboard's overview show "Review waiting for a Codex account: codex-1 cooling until 14:30 (weekly)"; no Telegram message (D15: a wait needs nothing from the operator)** | **Chosen.** Capacity resolves itself (cooldowns have reset times); M3b/M3c already treat disabled or cooling accounts as capacity, not refusal. The operator can still choose `manual` or cancel from the task. |
| B. Raise a failure question at once | Rejected: an interruption with nothing to decide. |
| C. Fall back to a Claude reviewer | Rejected by D3 (never substitute). |

A Codex run that hits a rate limit mid-review gets the existing run failure question (retry,
requeue, stop, retry on another Codex account); "another account" never crosses providers.

### 13.4 Reservations

One task reservation, claimed by whichever step is active (§1.6). Validation and publication
hold it with no run; they are short and bounded (timeouts), and recovery re-drives them.

---

## 14. API, dashboard and Telegram

### 14.1 API (existing `/api` contract; OpenAPI regenerated and guarded by `tests/test_openapi.py`)

- `GET /api/tasks/{id}` gains `delivery: DeliveryOut | null` (named `delivery`, not
  `workflow`, so it never collides with the task's `workflow` column; R9, plan review,
  unattended): status, cycle `used/cap`, personas, the open step and why it waits (for a
  capacity wait: each account and its reset time, §13.3), and `steps[]` (kind, state,
  attempt, run id, candidate id, started/finished).
- `GET /api/workflows/{id}/outputs/{output_id}`: a plan (Markdown, sha256, author, version), a
  build report, or a verdict with packets.
- `GET /api/workflows/{id}/candidates`: candidates with SHAs, files, validations with
  receipts (output tail included), verdicts with packets and resolutions.
- `PUT /api/workflows/{id}/plan`: an operator plan version (only while the gate is pending).
- `GET /api/workflows/{id}/publication`: operations and receipts.
- `POST /api/tasks` with `mode: deliver` admits through `admit_delivery` (`start`, optional
  `personas: {plan, build, review}`), returning 422 with the admission reason.
- `POST /api/tasks/{id}/start-delivery` for drafts.
- `QuestionOut` gains `workflow_id`, `step_id`; `run_id` becomes nullable. `GET /api/inbox`
  and `POST /api/questions/{id}/answer` cover both tables.
- `GET /api/inbox` "Ready to inspect" includes delivered workflows (PR link).

### 14.2 Dashboard

- **TaskDetail timeline** replaces the M2b placeholder ("Outputs, validation, reviews and the
  PR arrive with M4"): a vertical rail of phases — Brief (source, transcript expander) → Plan
  vN (approved by you at …, with the version diff list) → Build #k (summary_plain, addressed
  packets) → Candidate cN (`abc1234` on `def5678`, files, agent-config flag) → Validation (✓
  3/3 or the failed command with its tail, receipt digests) → Review rK (persona, runtime,
  account, verdict, `summary_plain` per packet with `file:line` linking to the files view, the
  technical fields folded) → … → PR #123 (state, link, receipt). The current step shows its
  live run activity (existing component) or its waiting reason.
- **Plan approve/edit on the phone**: the plan page renders Markdown (no raw HTML) with a
  sticky bottom bar: **Approve**, **Request changes** (sheet with a text field), **Edit**
  (full-screen monospace editor, Save as a new version, then Approve). A banner shows when a
  newer version exists.
- **Inbox**: plan gates and workflow failures in "Needs you"; delivered PRs in "Ready to
  inspect"; failed deliveries in "Failures".
- **New task**: mode Deliver shows the three persona pickers (defaults preselected), and
  `modes.ts`'s help text changes from "the flow arrives later" to the real recipe.
- **Repos settings**: shows each repo's `github`, validation commands and checklist path
  (read-only).

### 14.3 Telegram

- **Plan gate**: task title, `summary_plain` (≤ 800 characters), acceptance criteria count,
  buttons **Approve** · **Request changes** · **Open plan** (URL to the dashboard). A reply to
  the message is "request changes" with that text. Editing is dashboard-only.
- **Workflow failure / approval questions**: one button per action (as run failure questions),
  the cap question included (`publish_draft` is labelled "Publish draft (not approved)").
- **Run questions** (permission, decision, failure) as today; **routine questions only once
  escalated** (§10.4).
- **One notice** (D15; `core_to_user`, rate-limited as today): "PR opened: <title> <url>"
  ("draft, not approved" when D12 applied). Its row is written in the delivering transaction
  and survives a restart (R11). Nothing else is sent: plan readiness arrives as
  the plan-gate question itself; validation results, review rounds, correction cycles and
  capacity waits are dashboard-only (the task timeline and the overview).
- Callback data stays under 64 bytes (question id + token, as today).

---

## 15. Data model: migration 4

One entry in `core/migrations.py`, version 4, additive only (new tables, defaulted columns,
indexes). Foreign keys to tables created later in the same migration are allowed by SQLite.

```sql
CREATE TABLE workflows (
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL,                          -- 'deliver'
  version INTEGER NOT NULL,                    -- recipe version, 1
  executor TEXT NOT NULL DEFAULT 'python',     -- M5: 'langgraph'
  status TEXT NOT NULL,                        -- draft|active|waiting_operator|delivered|manual|cancelled
  personas_json TEXT NOT NULL,                 -- {"plan": id, "build": id, "review": id}
  cycles_used INTEGER NOT NULL DEFAULT 0,
  cycle_cap INTEGER NOT NULL,
  rebuilds_used INTEGER NOT NULL DEFAULT 0,    -- §8.5 rebuilds
  start_sha TEXT, branch TEXT NOT NULL, base_ref TEXT NOT NULL, repo_slug TEXT NOT NULL,
  approved_plan_id TEXT,
  admitted_at TEXT, admitted_by TEXT, admitted_via TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX one_workflow_per_task ON workflows(task_id);

CREATE TABLE workflow_steps (
  id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
  seq INTEGER NOT NULL, kind TEXT NOT NULL,     -- plan|plan_gate|build|freeze|validate|review|publish
  purpose TEXT NOT NULL DEFAULT 'initial',      -- initial|revision|correction|fixup|rebuild
  state TEXT NOT NULL,
  run_id TEXT REFERENCES runs(id), workspace_id TEXT REFERENCES workspaces(id),
  candidate_id TEXT REFERENCES candidates(id),
  input_json TEXT NOT NULL DEFAULT '{}',        -- binding, correction set id, template name+sha256
  output_id TEXT, output_retries INTEGER NOT NULL DEFAULT 0,
  error TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT);
CREATE UNIQUE INDEX workflow_step_seq ON workflow_steps(workflow_id, seq);
CREATE UNIQUE INDEX one_open_step_per_workflow ON workflow_steps(workflow_id)
  WHERE state IN ('pending','waiting_capacity','running','waiting');

CREATE TABLE workspaces (
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL,                           -- plan|build|check|review
  path TEXT NOT NULL, sha TEXT, candidate_id TEXT,
  created_at TEXT NOT NULL, released_at TEXT, release_reason TEXT);
CREATE UNIQUE INDEX workspace_path_live ON workspaces(path) WHERE released_at IS NULL;

CREATE TABLE step_outputs (
  id TEXT PRIMARY KEY, step_id TEXT NOT NULL REFERENCES workflow_steps(id),
  run_id TEXT REFERENCES runs(id),
  kind TEXT NOT NULL,                           -- plan|build_report|verdict
  schema TEXT NOT NULL, author TEXT NOT NULL,   -- agent|operator
  status TEXT NOT NULL,                         -- accepted|rejected
  version INTEGER,                              -- plan versions
  body_json TEXT, text TEXT, sha256 TEXT NOT NULL,
  problems_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL);
CREATE INDEX step_outputs_step ON step_outputs(step_id);

CREATE TABLE candidates (
  id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
  step_id TEXT NOT NULL UNIQUE REFERENCES workflow_steps(id), seq INTEGER NOT NULL,
  branch TEXT NOT NULL, head_sha TEXT NOT NULL, tree_sha TEXT NOT NULL,
  base_sha TEXT NOT NULL, target_ref TEXT NOT NULL, target_sha TEXT NOT NULL,
  changed_json TEXT NOT NULL, files_changed INTEGER NOT NULL,
  insertions INTEGER, deletions INTEGER,
  agent_config_paths_json TEXT NOT NULL DEFAULT '[]',
  correction_of TEXT,                           -- verdict id or validation id it answers
  status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX candidate_seq ON candidates(workflow_id, seq);

CREATE TABLE validations (
  id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL REFERENCES candidates(id),
  attempt INTEGER NOT NULL, workspace_id TEXT REFERENCES workspaces(id),
  status TEXT NOT NULL,                         -- running|passed|failed|interrupted|infra_error
  config_digest TEXT NOT NULL, evidence_digest TEXT,
  started_at TEXT NOT NULL, finished_at TEXT);
CREATE UNIQUE INDEX validation_attempt ON validations(candidate_id, attempt);

CREATE TABLE validation_receipts (
  id TEXT PRIMARY KEY, validation_id TEXT NOT NULL REFERENCES validations(id),
  seq INTEGER NOT NULL, name TEXT NOT NULL, argv_json TEXT NOT NULL, cwd TEXT NOT NULL,
  required INTEGER NOT NULL, network INTEGER NOT NULL, status TEXT NOT NULL,
  exit_code INTEGER, timed_out INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER,
  output_sha256 TEXT, output_bytes INTEGER, output_tail TEXT,
  runner_json TEXT NOT NULL DEFAULT '{}', receipt_sha256 TEXT,
  started_at TEXT NOT NULL, finished_at TEXT);
CREATE UNIQUE INDEX receipt_seq ON validation_receipts(validation_id, seq);

CREATE TABLE verdicts (
  id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL REFERENCES candidates(id),
  step_id TEXT NOT NULL REFERENCES workflow_steps(id), run_id TEXT REFERENCES runs(id),
  output_id TEXT NOT NULL REFERENCES step_outputs(id),
  runtime TEXT NOT NULL, account TEXT, persona_id TEXT,
  verdict TEXT NOT NULL, reviewed_sha TEXT NOT NULL, base_sha TEXT NOT NULL,
  evidence_digest TEXT NOT NULL, status TEXT NOT NULL,   -- accepted|stale
  packets_json TEXT NOT NULL, resolved_json TEXT NOT NULL DEFAULT '[]',
  notes_json TEXT NOT NULL DEFAULT '[]', summary_plain TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE INDEX verdicts_candidate ON verdicts(candidate_id);

CREATE TABLE publication_ops (
  id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
  candidate_id TEXT NOT NULL REFERENCES candidates(id),
  kind TEXT NOT NULL,                           -- push|pr
  op_key TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL,                          -- pending|attempted|succeeded|failed|uncertain
  attempts INTEGER NOT NULL DEFAULT 0,
  request_json TEXT NOT NULL, receipt_json TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE workflow_questions (
  id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
  step_id TEXT REFERENCES workflow_steps(id),
  kind TEXT NOT NULL, body_json TEXT NOT NULL, status TEXT NOT NULL,
  answer_json TEXT, answered_by TEXT, answered_via TEXT, answered_at TEXT,
  created_at TEXT NOT NULL);
CREATE UNIQUE INDEX one_pending_workflow_question ON workflow_questions(workflow_id)
  WHERE status = 'pending';

CREATE TABLE task_sources (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  source TEXT NOT NULL, external_ref TEXT, brief_json TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE UNIQUE INDEX task_source_ref ON task_sources(source, external_ref)
  WHERE external_ref IS NOT NULL;

ALTER TABLE tasks ADD COLUMN workflow TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE runs ADD COLUMN step_id TEXT;
CREATE INDEX runs_task ON runs(task_id, created_at);    -- M3c open item
CREATE INDEX runs_step ON runs(step_id);
```

New event kinds: `workflow.created|admitted|status|cap_extended|delivered`,
`step.created|state|output_rejected|builder_session`, `candidate.frozen|superseded`,
`validation.started|receipt|finished`, `verdict.recorded|stale`,
`publication.op|reconciled`, `intake.brief`. All in the same transaction as their state change.

Configuration added: `RepoConfig.github`, `.validation` (with `macos_network: false`, R4),
`.review.checklist`, `.publish.draft`; `Settings.delivery` (`max_correction_cycles: 5`,
`output_retries: 2`, `routine_answer_minutes: 10`, `check_worker_cli`,
`codex_routine_tool: false` (R8), and the plan's `fixup_cap`, `rebuild_cap`,
`validation_log_dir`). The repo
registry writer (`repo add`) learns to write `github:`; existing entries are untouched.

---

## 16. Security notes (summary)

1. **Untrusted outputs**: every agent file is read with `O_NOFOLLOW`, size caps and strict
   schemas, bound to the step, copied once (§2.2).
2. **SHAs, not refs**: candidates, workspaces, verdicts and pushes use SHAs Core recorded
   (§3). Fetch and push use explicit URLs and refspecs, never `.git/config` remotes.
3. **Candidate code runs only in the check-worker sandbox** as the worker user, without
   network by default, with account dirs, the state dir and the gh dir masked (§5.3).
4. **Agent-config changes need the operator** before a reviewer loads them (§4.4).
5. **Independence**: separate session, workspace, capability and account set (§6.8).
6. **The orchestrator answers only routine questions**, enforced in Core (§10.4); it cannot
   admit deliveries outside user-message wakes (§11.4).
7. **Publication is journaled and reconciled**; never a force-push, never a second PR (§8).
8. **Agent text in the PR body** is neutralised (§8.7). Plan and question text still passes
   through Telegram (accepted trade-off from the original design).
9. **No deletion**: rows are journaled; workspaces are released at close like task worktrees;
   branches are kept.

---

## 17. E2E scenarios (written first)

Harness conventions from M1–M3c: the real `build()` app through `TestClient`
(`client.portal.call`), real Core, SQLite, git worktrees and the queue; fakes only at external
boundaries — scripted runtimes (FakeRuntime extended to write files and commit in its cwd; the
Claude SDK FakeClient; the scripted Codex app-server with `item/tool/call`), a fake `gh` script
on `PATH` with a state file (`pr list/create/view`, `api user`), a bare "GitHub" remote behind
`insteadOf` in the temp HOME's global config (as `test_m3c_flow.py`), a fake check-worker
(direct execution with the same receipt path), and an injected clock. Each scenario writes a
deterministic `tests/e2e/artifacts/<name>.e2e.json` (ids aliased by `Transcript`, `<tmp>`
paths, validation output tails normalised: durations, addresses and temp paths replaced),
rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`. "Written first" is literal (R15, plan
review, unattended): the fourteen scenario files are committed as `xfail` stubs (failure-mode
docstrings, scenario steps, expected artifact keys) before the code they test, and each is
turned green by the task that builds its part.

| # | scenario (`test_m4_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **plan gate**: conversation → `create_delivery` (user wake) → Planner output → gate; request changes → revised plan → gate; operator edit → approve the edited version; a stale approve (older version) is 409; `create_delivery` in a `run_idle` wake only drafts | D1, D2, §9.2, §11 | `m4_plan_gate` |
| 2 | **happy path**: approve → build → freeze (fetch, clean, SHAs) → validate (receipts, digest) → Codex review approved (bound) → push + PR (fake gh) → delivered, task done; PR body snapshot; the PR opens ready for review and a repo with `publish.draft: true` opens a draft (D13); Telegram received exactly the plan gate and "PR opened" (D15) | the whole recipe, exactly the reviewed SHA pushed | `m4_delivery` |
| 3 | **corrections**: review r1 with 2 packets (file/line) → correction build resumes the builder session, `addressed` covers both → c2 → r2 verifies only the set (a new packet outside the delta without `regression_of` is rejected) → approved → PR | D7, §6.6, §7.2 | `m4_corrections` |
| 4 | **failed validation**: a required command fails → Core packet with tail → cycle 1 → fix → passes; an advisory failure does not block; a wrapper refusal is `infra_error` with no cycle | §5.5 | `m4_validation` |
| 5 | **stale verdict**: a verdict with the wrong `reviewed_sha`, wrong `evidence_digest`, or an old `step_id` is rejected with a follow-up; a verdict landing after its candidate was superseded is stored `stale` and ignored | §6.5 | `m4_stale_verdict` |
| 6 | **cap reached**: 5 correction cycles, the 6th review still requires corrections → failure question; `one_more_cycle` continues; a second run of the scenario takes `manual`: nothing is published and the task is a draft that can be queued (R14); a third takes `publish_draft`: one draft PR whose body says "Not approved by review" and lists the unresolved packets, through the same journal and receipts; a fourth, whose last candidate changed agent configuration, gets the agent-config question before anything is pushed and publishes only after `allow` (R7) | D4, D12, §7.4 | `m4_cap` |
| 7 | **exactly one PR**: the fake gh times out after creating → `uncertain` → reconcile adopts it; a pre-existing PR by another author → failure question; the fake remote already has the SHA → push adopted | §8.3 | `m4_one_pr` |
| 8 | **restart mid-publication**: the app is rebuilt on the same state dir with an op `attempted` (push done, PR unknown), and again with push `succeeded` and no PR op; one PR results each time; a crash after delivering but before the task closed ends with the task closed and one notice (R11) | §12 | `m4_restart_publication` |
| 9 | **restart mid-steps**: restart during a build turn, between `turn_finished` and the output read, during freeze (the start is not held up by it, R12), during validation (fresh attempt), with a gate pending (re-sent once) plus an escalated and an un-escalated routine question (only the escalated one is re-sent), and with a delivered workflow whose task is still open (closed, notice once) (R11) | §12 | `m4_restart_steps` |
| 10 | **routine question**: a Claude builder calls `ask_orchestrator` → orchestrator `answer_question` → the run continues; a Codex reviewer's dynamic tool call; escalation to the operator; `answer_question` on a permission question and on a workflow question is refused; auto-escalation after the timeout; with `delivery.codex_routine_tool` off (the default) the Codex reviewer gets no tool and its question reaches the operator as a `decision`; with it on, the dynamic tool round trip works and Codex without `experimentalApi` falls back (R8) | D9, §10 | `m4_routine` |
| 11 | **capacity**: the Codex account cools during review → `waiting_capacity` with a reason that names the account and its reset time, no substitution, no Telegram message (D15), review starts when the cooldown ends (clock) | D3, D15, §13.3 | `m4_capacity` |
| 12 | **agent-config gate**: a candidate that changes `.codex/config.toml` raises the approval; deny becomes a correction; a deny at the cap raises the cap question again (R16) | §4.4 | `m4_agent_config` |
| 13 | **independence and admission**: a Claude reviewer override with one Claude account is refused at admission; a repo without `validation` or `github` is refused; a pre-M4 `deliver` task still runs manually | §6.8, §11.4, D10 | `m4_admission` |
| 14 | **carry-overs**: `create_task(start=True)` refused after creation returns the task id; `/queue` on a runtime-locked task is 409 (already fixed in `df89805`; asserted here) | §19 | `m4_carryovers` |

**Browser flow** (`tests/e2e/m4_server.py` + `web-ui/e2e/m4.spec.ts`, Playwright, phone and
laptop viewports): dashboard chat message → the orchestrator (scripted brain) creates the
delivery → the plan gate in "Needs you" → open the plan, Edit, Save, Approve on the phone
viewport → the timeline fills (build, candidate, validation receipts, review r1 with two
packets, correction, r2 approved) → the PR receipt with its link in "Ready to inspect".
Repeatable screenshots (`m4-plan-gate.png`, `m4-timeline.png`, `m4-pr.png`) and a trace are
written as artifacts.

**Live checklist** (opt-in `-m live`, recorded in the M4 execution record): fetch and push
with the daemon's gh login to a scratch repo; `gh pr list/create/view` shapes; Codex
`experimentalApi` + dynamic tool (its pass is what allows turning `delivery.codex_routine_tool`
on, R8); `sandbox-exec` on the operator's Mac (network, writes, credential reads and Keychain
lookups denied, R4); Claude SDK MCP with strict config; check-worker under
bwrap on the host; `safe.directory` for read-only runs (§19).

---

## 18. Interfaces for M5

- `decide(view)` documents the recipe; LangGraph nodes reproduce it and call the same Core
  actions (`start_agent_step`, `freeze`, `run_validation`, `raise_question`, `publish_op`).
- Operation identities are persisted before dispatch (publication ops, step rows, candidate
  rows keyed by step), so a replayed node finds and reuses them.
- `workflows.executor` and `workflows.version` are set at admission; existing workflows finish
  under the Python executor.

---

## 19. Carry-overs from M3

| item | M4 action |
|---|---|
| `create_task(start=True)` refused after creation leaves a draft with no task id (M3b, M3c) | §11.5: return the task id and status with the error, for `create_task` and `create_delivery` |
| `runs.task_id` has no index (M3c) | migration 4 `runs_task` |
| `POST /tasks/{id}/queue` parks a runtime-locked task instead of 409 (M3b final security review) | already fixed in `df89805` ("queueing a task locked to another runtime is a 409"); M4 asserts it in E2E 14 and extends it to workflow-owned tasks (§1.6) |
| gh never verified live; push and PR creation reuse the daemon-only path (M3c) | publication uses `run_git_authed` and `gh_json` only; the live checklist (§17) covers fetch, push and the PR calls |
| `safe.directory` for read-only runs (`GIT_CONFIG_GLOBAL=/dev/null` hides the worker's global entry) (M3b) | add `safe.directory=<checkout>` and the repo path to `READONLY_GIT_CONFIG` (command-line config is honoured for `safe.directory`), extend sudoers `env_keep` to `GIT_CONFIG_KEY_3/VALUE_3` and `GIT_CONFIG_KEY_4/VALUE_4`; verify on the host. Deploy order: install the new sudoers (checked with `visudo -cf`) **before** upgrading the daemon, or read-only Codex runs are refused until it is (R16, plan review, unattended) |
| Codex read-only runs have no writable temp dir | not needed for M4: the reviewer does not run tests (validation is Core's); documented |
| Matched alias for a duplicate login in `account check` (M3c) | not M4 |

---

## 20. Risks

| risk | mitigation |
|---|---|
| Codex dynamic tools are experimental and may change or be refused | Off by default (`delivery.codex_routine_tool`, R8) until the live check passes; when on, fail closed to "no routine tool" (§10.3); outputs do not depend on tools (§2.1) |
| Reviewer false positives burn cycles | One consolidated set, re-review limited to the set and the delta, disputes visible, cap 5 with `one_more_cycle` and `manual` |
| Validation needs network (dependency install) | Per-command `network: true`; warm caches from build runs; failures show the tail |
| bwrap / sandbox-exec differences between host and laptop | One wrapper contract, doctor checks, `infra_error` never consumes a cycle; on macOS credential reads and Keychain lookups denied and network commands opt-in per repo, the rest documented as best effort (R4) |
| Disk: up to 6 candidates × 2 checkouts per delivery kept until close | Checkouts are worktrees (shared objects); doctor reports worktree disk use; release at close |
| Base drift between plan approval and publication | Fetch at freeze and at publication, merge-tree check, rebuild with no cycle cost |
| Agent-authored text reaches GitHub and other agents | Neutralised PR body; delimited data sections in prompts; capability enforced by policy, not prompts |
| A long plan gate wait leaves a stale `start_sha` | Freeze handles it like any target drift |
| Telegram carries plan and question text | Accepted trade-off (original design); full plan only on the dashboard |
| The engine and RunManager interplay (queue pump, failure answers) grows complex | `decide` is pure and table-driven; scenarios 9 and 11 cover the interplay; M5 replaces the executor |

---

## 21. Resolved decisions (were open questions; operator, 2026-10-04)

1. **Cap reached → also "publish as a draft PR marked not approved"** (D12). The cap
   question's actions are `one_more_cycle`, `publish_draft`, `manual`, `cancel`.
   `publish_draft` publishes the latest candidate as a draft PR through the same journal and
   receipts; its body says plainly that review did not approve it and lists the unresolved
   packets and failed required checks (§7.4, §8.2, §8.7). Nothing unreviewed is ever published
   without that operator answer.
2. **Approved PRs open ready for review**, with a per-repo `publish.draft` switch (D13, §8.6).
3. **The orchestrator may start planning straight from a chat request** (a user-message wake;
   §11.4). Building still waits for the operator's plan approval (D14).
4. **Telegram sends only what needs the operator plus "PR opened"** (D15, §14.3): the plan
   gate, workflow failures and the cap question, run questions and escalated routine
   questions. Validation results, review rounds, correction cycles and capacity waits are on
   the dashboard only; `delivery.capacity_notice_hours` is dropped (§13.3, §15).

---

## Follow-up milestone: M4L — Linear intake

Right after M4, before M4b. A `LinearSource` behind the M4 intake interface (§11.3): list the
operator's assigned issues, pick one (or paste an id/URL), capture the issue's title,
description and comments into the brief (`source: linear`, `external_ref` = the issue id, one
delivery per issue by the unique index), admit it through the same `admit_delivery` and plan
gate, and on delivery comment the PR link on the issue (`on_delivered`). Linear state is never
changed and nothing starts because an issue was assigned. No pipeline change.
