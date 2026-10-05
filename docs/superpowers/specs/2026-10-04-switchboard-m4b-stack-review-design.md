# Switchboard M4b: read-only review of an existing PR stack (design)

Status: design, written unattended (2026-10-04) under the operator's authorisation for the
M4 → M4L → M4b run; every product decision the operator has not made is listed in
"Decisions made unattended — review" at the end. Branch `switchboard-m4b-plan` off
`switchboard-m4-plan` (`796555f`). M4 is designed and planned but not implemented; M4L
(Linear intake) is planned in parallel. M4b stacks after M4L in the PR order but depends only
on M4. The implementation plan is
[`plans/2026-10-04-switchboard-m4b-stack-review.md`](../plans/2026-10-04-switchboard-m4b-stack-review.md).

Extends the [roadmap](2026-10-01-switchboard-roadmap.md) M4b section and the
[M4 delivery design](2026-10-04-switchboard-m4-delivery-design.md). Where they differ on M4b,
this document wins. M4 names (`DeliveryEngine`, `AgentSteps`, `StepLaunch`, `transitions.*`,
`records.*`, `outputs.read_step_output`, `worktrees.add_detached`, `gitops.*`,
`questions.raise_tx`, `prompting.compose`, `body.neutralise`, `intake.slug_for`, the
`World` E2E harness and the fake `gh`) are the ones the M4 plan defines; file references are
under `switchboard/src/switchboard/`.

Inputs: the roadmap's M4b section; the M4 spec (review contract §6.2, verdict schema §6.4,
read-only review workspaces §4, independence §6.8, workflow questions §9, the engine §1);
the M4 plan's interfaces; the Harness review research (`prompts/review-contract.md`, one
consolidated set, `summary_plain` for two readers, `path:line` evidence); and the code at
`796555f` (the `review_stack` mode and the Stack Reviewer persona from M3b,
`core/github.py` `gh_json` and `run_git_authed` from M3c).

## Goals

1. The operator hands Switchboard an **ordered list of pull-request URLs** from one
   registered repository (bottom of the stack first), from the dashboard, the orchestrator
   chat ("review this stack: <urls>"), the API or the CLI.
2. Core **snapshots** each PR: it fetches the PR heads and base branches through its own
   GitHub path, records every base and head SHA, and **verifies the supplied order**: each
   PR's base branch is the previous PR's head branch and the previous head is an ancestor of
   this head. A wrong order is refused with the reason and, when the PRs do form one stack,
   the correct order.
3. A reviewer reviews **each PR's incremental diff** in its own read-only checkout at that
   PR's head, then **the combined stack** in a checkout at the top head.
4. The result is **per-PR findings and cross-stack findings**, each with `file:line` and a
   commit SHA, bound to the snapshot it was made from.
5. **Nothing is written to GitHub**: no push, no comment, no review, no merge, no label. The
   GitHub token is used only to read PR metadata and fetch refs. This is enforced in code.
6. A PR head that moves after the snapshot marks the results **stale**. A rerun takes a
   **new snapshot** and keeps the old one and its findings.
7. Results are readable on the phone (dashboard), announced once on Telegram ("review
   ready" + link), and exportable as Markdown to paste into GitHub by hand.

## Non-goals

- Posting findings to GitHub in any form (comments, reviews, check runs, statuses). The
  export is for the operator to paste.
- Fixing anything: no reviewer-fix commits, no restacking, no rebasing the stack.
- Running the PRs' code (validation commands, CI). M4's check-worker runs only a frozen
  candidate of Switchboard's own delivery; untrusted PR code is not executed in M4b
  (decision U9).
- Stacks spanning several repositories; GitHub Enterprise hosts; PR numbers without a URL.
- Re-review limited to a delta (M4 §6.6): a rerun reviews the new snapshot in full.
- Periodic background polling of GitHub for staleness (decision U12).
- LangGraph (M5). M4b runs on M4's Python engine as a second workflow kind so M5 can port
  both graphs together.

## Binding inputs

| # | rule | source |
|---|---|---|
| B1 | Ordered PR URLs from one configured repository; snapshot base/head SHAs; verify the supplied dependency order | roadmap M4b |
| B2 | Review each PR's incremental diff and the combined stack; per-PR and cross-stack findings with file locations and commit references | roadmap M4b |
| B3 | Isolated review workspaces; no pushes, no GitHub comments, no merges | roadmap M4b |
| B4 | A changed PR head marks results stale; a rerun creates a new snapshot | roadmap M4b |
| B5 | Reuse M4's review contract, verdict and packet schema, read-only review workspaces and the Harness-based reviewer | operator brief for this run |
| B6 | Never substitute an unavailable runtime | M4 D3, operator 2026-10-04 |
| B7 | Telegram carries only what needs the operator plus one completion notice | M4 D15, operator brief ("review ready" + link) |
| B8 | Never delete anything; additive migrations; fakes only at external boundaries; E2E first with deterministic artifacts | standing (AGENTS.md, memory) |

## The design in one picture

```text
 dashboard "Review stack" ─┐
 orchestrator chat ────────┼─► stack intake: parse URLs, one repo, registered, personas
 POST /api/stack-reviews ──┤        │ (start)
 CLI (draft) ──────────────┘        ▼
                     take_snapshot (Core, synchronous, read-only GitHub)
                       gh pr view ×N  +  git fetch refs/pull/N/head, base branches
                       verify order ─► refused (422 / tool error, nothing written)
                       record SHAs, diff bases, commits, files      │ ok
                                                                    ▼
          task (mode review_stack) + workflow (kind review_stack) + snapshot ss_1
 ┌──────────────────────── DeliveryEngine, second recipe (StackKind) ─────────────────────┐
 │ [stack_gate]? ─► review_pr #1 ─► review_pr #2 ─► … ─► review_pr #N ─► review_combined   │
 │  (only when the stack changes agent config)                          (skipped if N=1)  │
 └─────────────────────────────────────────────────────────────────────────────────────────┘
          finish: freshness check (gh pr view ×N) ─► completed (current | stale)
                  task closed done, checkouts released, one Telegram notice
          later:  "Check freshness" / page view (≤ 1 per minute) ─► stale?  "Rerun" ─► ss_2

 Workspaces: <task>.pr<number>  detached @ that PR's head  (one per PR, read-only reviewer)
             <task>.stack       detached @ the top head     (combined reviewer)
```

---

## 1. Model: a second workflow kind on the M4 engine

### 1.1 Decision

| option | verdict |
|---|---|
| **A. `workflows.kind = 'review_stack'` on M4's step machine, with a `StackKind` plug-in (its own `decide`, agent-step launcher and output reader, finish) and stack-specific tables for snapshots and findings** | **Chosen.** Reuses everything M4 builds for agent steps: run start and completion in one transaction, reservations, capacity waits, output reading with follow-ups, failure questions, restart recovery, the per-workspace runtime lock. The roadmap's M5 ports "delivery and stack-review graphs" from the same contracts. |
| B. A separate `StackReviewEngine` with its own tables and guard | Rejected: duplicates the step machine, recovery and run-completion logic; `RunManager` has one `workflow_guard`, so a second engine needs a dispatcher anyway. |
| C. One manual `review_stack` task whose single run reviews everything and writes prose | Rejected: no per-PR isolation, no structured findings, no binding, nothing to mark stale. This is what the M3b mode does today. |

### 1.2 Entities

- **Stack review** (`stack_reviews`, `sr_…`): what the operator asked for: the repo, the PR
  numbers in the operator's order, the personas. Stable across reruns; its dashboard URL never
  changes.
- **Snapshot** (`stack_snapshots`, `ss_…`): one immutable reading of the stack; owns one task
  and one workflow. Freshness `current | stale | unknown`; `superseded_by` when rerun.
- **Snapshot PR** (`stack_snapshot_prs`): per PR: number, refs, base SHA, head SHA, diff base,
  commits, files, agent-config paths.
- **Finding** (`stack_findings`, `sf_…`): one packet or note from an accepted stack verdict,
  bound to its snapshot, step, PR, commit and reviewed SHA.
- From M4, unchanged: **task** (mode `review_stack`, `tasks.workflow = 'review_stack'`),
  **workflow**, **steps**, **workspaces**, **step outputs** (the raw verdicts), **workflow
  questions**, **runs**.

### 1.3 Workflow status and steps

M4's statuses plus one terminal status, `completed`:

```text
 draft ──admit──► active ◄──── answer ────┐
   │                │  └── question ──► waiting_operator
   │ close          │                     │ cancel
   ▼                │ last review step    ▼
 cancelled ◄────────┤ accepted ──► completed (snapshot current | stale | unknown)
                    └── close ──► cancelled
```

`manual` and `delivered` never occur for this kind (there is nothing to take over manually
and nothing to publish).

Steps (kinds added to M4's `STEP_KINDS`):

| step | kind | runs | workspace | persona key | capability |
|---|---|---|---|---|---|
| `stack_gate` | gate | none | — | — | — |
| `review_pr` (one per PR, `input.position`) | agent | 1 per attempt | `<task>.pr<number>` @ PR head | `pr` | read_only |
| `review_combined` (only when N ≥ 2) | agent | 1 per attempt | `<task>.stack` @ top head | `stack` | read_only |

Recipe (`StackKind.next_step`): `stack_gate/allow → review_pr(1)`; `review_pr(k)/accepted →
review_pr(k+1)` while `k < N`; `review_pr(N)/accepted → review_combined` when `N ≥ 2`, else
finish; `review_combined/accepted → finish`. Steps run one at a time (M4's one open step per
workflow): N + 1 sequential runs (decision U7).

### 1.4 What M4 code changes (small, fenced, backwards compatible)

1. `records`: `WORKFLOW_STATUSES` and `TERMINAL` gain `completed`; `STEP_KINDS` gains
   `stack_gate`, `review_pr`, `review_combined`; `AGENT_KINDS` gains the two review kinds.
   `models.WORKFLOW_KINDS` gains `review_stack`.
2. `transitions.create_workflow_tx` gains `kind: str = "deliver"`; `transitions.admit_tx`
   gains `first_step: str = "plan"` and `first_input: dict | None = None`.
3. A new `workflow/kinds.py`: the `WorkflowKind` protocol and a lazily resolved table
   `KINDS = {"review_stack": "switchboard.workflow.stack.kind:StackKind"}`. The engine asks
   `kind_for(workflow.kind)`; `None` (deliver) keeps every M4 path exactly as it is.
4. `DeliveryEngine.advance`/`_perform` route `decide`, `StartAgentStep`, `ReadOutput`,
   `RaiseGate` and `Finish` to the kind when there is one; `queued_runtime` asks the kind for
   the step's persona key.
5. `schemas.SCHEMAS/FILES/SCHEMA_IDS` gain `stack_verdict` (§7); the output reader
   normalises Harness labels for it too.
6. `DeliveryEngine.fail_step` keeps only the actions a kind allows (`retry_step`, `cancel`
   for stack reviews: `manual` has nothing to take over), and `DeliveryEngine.recover` calls
   each kind's `recover` (a stack review that completed but whose task was not yet closed,
   or whose notice was not yet sent, is finished on startup).
7. `questions.validate` treats the gate `stack_config` like M4's `agent_config` gate (action
   must be in `body["actions"]`).
8. Defence in depth: `publication.PublishStep.run` refuses any workflow whose kind is not
   `deliver` (§9).

---

## 2. Intake (Q1)

### 2.1 Decision: one Core intake function behind four surfaces; the snapshot is taken synchronously at start

| option | verdict |
|---|---|
| **A. `stack.intake.create_stack_review(items, repo?, personas, start)`: parse and check everything that needs no network, then (when starting) take the snapshot and verify the order before writing any row; refusals are returned at once (HTTP 422 / tool error) with a reason, a fix and, for an order error, the suggested order** | **Chosen.** The operator learns about a wrong order in the same screen or chat turn. A refusal writes nothing (M4 admission rule). The snapshot has no external side effect, so it needs no journal; a restart mid-request simply loses the request. |
| B. Admit first, then snapshot as a Core step; an order error becomes a workflow failure question ("use suggested order", "retry", "cancel") | Rejected: more states and a question for something the operator can fix by resubmitting; an orchestrator that created the review would not learn the error in its turn. |
| C. Validate only syntax at intake; let the reviewer discover order problems | Rejected: B1 asks Core to verify the order; a model must not be the check. |

Bounds: a snapshot of N PRs is N `gh pr view` calls (four at a time) and one `git fetch`
with 2N refspecs, under a total timeout of 120 s; the dashboard shows a spinner, the API call
waits (it is `async`; git runs in a thread).

### 2.2 Validation (in this order; each refusal names its fix)

1. **URLs.** Each item is `https://github.com/<owner>/<name>/pull/<number>`, optionally
   followed by `/files`, `/commits`, `/checks` (and anything after them), a trailing `/`, a
   `?query` or a `#fragment`, all ignored. Owner `[A-Za-z0-9-]{1,39}`, name
   `[A-Za-z0-9._-]{1,100}` (not `.`/`..`), number `1..999999999`. Surrounding whitespace and
   `<…>` (Telegram auto-link) are stripped; one string may hold several URLs separated by
   whitespace or commas. Nothing else is accepted (no `owner/name#12`, no `http://`, no
   `www.`): decision U2.
2. **Count.** 1..`stack_review.max_prs` (default 8). A single PR is allowed (the combined run
   is skipped): decision U3.
3. **Duplicates.** The same PR twice is refused.
4. **One repository.** Every URL's `owner/name` must be equal (case-insensitively).
5. **Registered.** Exactly one registered repo whose slug (`intake.slug_for(repo)`, M4: the
   `github:` key or the parsed immutable origin) equals it (case-insensitively). None →
   "`octo/app` is not registered; fix: `switchboard repo add octo/app` or the dashboard's Add
   repo". Two aliases on one slug → the request must name `repo` (the alias).
6. **Hardened.** RepoGuard passes (server: `chattr +i` set, M3c).
7. **GitHub.** `github_auth(config)` is set and the M3c GitHub status is logged in.
8. **Personas.** `pr` and `stack` personas resolve (explicit ids, or the default persona of
   mode `review_stack` resolved **without** availability, so it is never swapped) to role
   `review_stack`, not archived, on a runtime with at least one configured account. No
   substitution (B6).
9. **(start only) Snapshot and order** (§3). Any problem → refused, nothing written.

Not required: a `validation` block (nothing runs), a cap, an independence check (there is no
builder; decision U8).

### 2.3 Surfaces

| surface | create | start | rerun |
|---|---|---|---|
| Dashboard | "New task" → mode **Review stack** shows a URL textarea (one per line) and two persona pickers; posts `POST /api/stack-reviews` with `start: true` | the same request; or "Start" on a draft | "Rerun" on the results page |
| API | `POST /api/stack-reviews {prs, repo?, personas?, start}` | `POST /api/stack-reviews/{id}/start` | `POST /api/stack-reviews/{id}/rerun` |
| Orchestrator | tool `create_stack_review(pr_urls, repo?, personas?, start?)` | starts only in a **user-message wake** (M4 §11.4 rule, D14); any other wake creates a draft | tool `rerun_stack_review(review_id)` (user-message wake only) |
| CLI | `switchboard stack-review add <url>… [--repo] [--persona-pr] [--persona-stack]` creates a **draft** (no network from the CLI process); prints the dashboard link | dashboard or chat | — |

`POST /api/tasks` with `mode: review_stack` keeps its M3b meaning (a manual read-only task on
a fresh branch) for API compatibility; the dashboard no longer offers it, and the orchestrator
prompt points stack reviews at `create_stack_review` (decision U4).

A draft (`start: false`) stores the parsed refs on `stack_reviews` and a `draft` workflow; it
has no snapshot. Starting it runs checks 6-9 again (things may have changed); a refusal leaves
the draft as it was and returns the reason.

---

## 3. Snapshotting (Q2)

### 3.1 Decision: Core reads PR metadata with `gh pr view`, fetches `refs/pull/<n>/head` and the base branches into a private ref namespace, and measures everything itself

| option | verdict |
|---|---|
| **A. `gh pr view <n> --repo <slug> --json …` for refs and state; `git fetch` (Core, `run_git_authed`, explicit URL and refspecs) of `refs/pull/<n>/head` and each base branch into `refs/switchboard/stack/<ss>/…`; SHAs, merge bases, ancestry, commits and files measured by Core's pinned git** | **Chosen.** Same GitHub path as M4 publication's reads; git is the authority for SHAs and ancestry; the refs keep the objects from garbage collection for as long as the snapshot exists. |
| B. Trust `gh pr view`'s `headRefOid` (and a base SHA) without fetching | Rejected: the reviewer needs the objects locally anyway, and ancestry needs git. `headRefOid` is still compared with the fetched SHA as a race check. |
| C. Fetch branch names only (`refs/heads/<headRefName>`) | Rejected: fork PRs have no branch in the base repo; `refs/pull/<n>/head` works for every PR. |

### 3.2 Procedure (`stack.intake.take_snapshot`, the snapshot id `ss_…` made first)

1. `metas = pr_views(numbers)`: `gh pr view <n> --repo <slug> --json
   number,url,title,author,state,isDraft,isCrossRepository,baseRefName,headRefName,headRefOid,body`,
   four at a time, each parsed strictly (a missing field or a non-40-hex `headRefOid` is
   `GhUncertain`, "GitHub answered something unexpected for PR #n; try again").
2. **State.** Every PR `OPEN` (drafts allowed). A `MERGED` or `CLOSED` PR is refused: "PR
   #11 is merged; remove it from the list (the next PR's base is probably `main` now)".
3. **Order** (§3.3) on the metadata alone, before any fetch.
4. **Fetch** (one `git fetch --no-tags --no-write-fetch-head --quiet
   https://github.com/<slug>.git` with refspecs):
   `+refs/pull/<n>/head:refs/switchboard/stack/<ss>/pull/<n>` for each PR, and
   `+refs/heads/<baseRefName>:refs/switchboard/stack/<ss>/base/<position>` for each PR.
   Branch names are validated before they reach git (`^(?!.*\.\.)(?!/)[A-Za-z0-9._/-]{1,200}(?<!/)(?<!\.lock)$`,
   no `@{`, no leading `-`). Nothing is written to `.git/config`. Then `rev-parse --verify
   <ref>^{commit}` for each ref.
5. **Race check.** The fetched pull head must equal `headRefOid` from step 1. A mismatch
   (someone pushed between the two calls) repeats steps 1-5 once; a second mismatch is
   refused: "PR #12 changed while Switchboard was reading it; try again in a minute".
6. **Per PR** (position k, head `H_k`, base tip `T_k` = the fetched base branch):
   - k = 1: `diff_base_1 = merge-base(T_1, H_1)` (GitHub's three-dot semantics; the bottom PR
     need not be up to date with its base branch).
   - k ≥ 2: `T_k` must equal `H_{k-1}` (the previous PR's branch tip is its PR head; GitHub
     can lag updating `refs/pull`, so a mismatch repeats the whole snapshot once, then
     refuses with `ref_lag`); `H_{k-1}` must be an ancestor of `H_k` (`merge-base
     --is-ancestor`), else refused `not_restacked` (§4.2); `diff_base_k = H_{k-1}`.
   - Non-empty: `diff_base_k != H_k`, else refused "PR #n has no commits of its own".
   - Commits: `log --reverse --format=%H%x00%s diff_base..H_k`, at most 250 stored (with the
     total); files: `diff --numstat -z --no-renames --no-ext-diff --no-textconv
     diff_base..H_k`, at most 200 stored (with totals); agent-config paths (M4
     `gitops.agent_config_paths`).
7. **Combined**: `combined_base = diff_base_1`, `top = H_N`; agent-config paths of the stack =
   the union of every PR's.
8. **Digest**: `sha256:` of the canonical JSON `{"repo": slug, "prs": [{position, number,
   base_ref, base_sha, head_ref, head_sha, diff_base_sha}…]}`. Verdicts bind to it.

All git is the M3b-pinned daemon git; blocking parts run in `asyncio.to_thread`; SQLite stays
on the loop (M4 rule).

### 3.3 Order verification and dependency errors

For k ≥ 2, the supplied order is correct when `baseRefName_k == headRefName_{k-1}` and PR
k−1 is not cross-repository (a fork's branch cannot be the base of a PR in the base repo;
so a fork PR can only be the top of a stack). The first violation is reported with both
refs: "PR #12's base is `feat-a`, but the PR before it (#13) has head `feat-c`".

**Suggestion.** If the PRs form exactly one chain (one PR whose base is not the head of
another PR in the list, every other PR's base is the head of exactly one PR in the list, no
cycles, no forks below the top), Core returns that chain as `suggested_order` and the message
ends "Did you mean #11, #12, #13?". The dashboard offers it as a one-tap "Use this order";
the orchestrator relays it and asks before retrying. Otherwise the message lists each PR's
`base ← head` and says they are not one stack.

Refusal kinds (stable strings, in the API's `detail` object and the artifacts):
`bad_url`, `too_many`, `duplicate`, `mixed_repos`, `not_registered`, `ambiguous_repo`,
`repo_guard`, `github_off`, `persona`, `not_open`, `wrong_order`, `not_a_stack`,
`fork_below_top`, `ref_lag`, `not_restacked`, `empty_pr`, `moved_while_reading`,
`github_error`, `git_error`.

---

## 4. Diff boundaries (Q3)

### 4.1 Decision: each PR is reviewed on `diff_base..head`, where `diff_base` is the previous PR's head (and the merge base with its base branch for the bottom PR); the combined stack is `diff_base_1..H_N`

| option | verdict |
|---|---|
| **A. `prev_head..head` for k ≥ 2 (equal to `merge-base(base tip, head)..head` because the order check proved ancestry), `merge-base(base tip, H_1)..H_1` for the bottom PR, `diff_base_1..H_N` for the stack** | **Chosen.** Exactly the commits each PR adds; identical to what GitHub shows on each PR page for a restacked stack; the ranges partition the combined range. |
| B. Each PR against the stack base (`diff_base_1..H_k`) | Rejected: every PR would re-review all PRs below it. |
| C. Two-dot `base tip..head` | Rejected for the bottom PR: when `main` moved after PR 1 branched, it would show `main`'s new commits reversed as part of PR 1. |

### 4.2 Rebased or out-of-date stacks

A stack is **out of date** when a lower PR was amended or rebased and the PRs above it were
not restacked: `H_{k-1}` is not an ancestor of `H_k`. Then PR k's GitHub diff contains stale
copies of PR k−1's old commits, and no range attributes findings correctly.

| option | verdict |
|---|---|
| **A. Refuse with `not_restacked`: "PR #12 is not based on the current head of PR #11 (`abc1234`); restack (for example `git rebase --update-refs`) and push, then try again"** | **Chosen** (decision U5). Findings must point at the right PR and commit; the author restacks in seconds. |
| B. Review anyway on `merge-base(H_{k-1}, H_k)..H_k` with a warning | Rejected: findings would land on commits that are no longer in PR k−1; the combined review would review a stack that cannot land as is. |
| C. Restack in a scratch branch and review that | Rejected: reviews code nobody pushed. |

A bottom PR that is behind its base branch (`main` moved) is fine (option A's three-dot
bottom range). A stack whose bottom PR was merged is refused `not_open` (§3.2 step 2): the
operator drops it from the list.

---

## 5. Workspaces (Q4)

### 5.1 Decision: one detached read-only checkout per PR head, plus one at the top head for the combined run

| option | verdict |
|---|---|
| **A. `<worktree_root>/<repo>/<task>.pr<number>` at `H_k` for each PR and `<task>.stack` at `H_N`, created with M4's `worktrees.add_detached`, registered in M4's `workspaces` (kinds `review_pr`, `review_stack`), released when the task closes** | **Chosen.** Each reviewer sees exactly the tree it reviews; no reviewer reads another's `.switchboard/` output; paths are one component under the task like M4's `<task>.cN.review`, so `codex-worker`'s TMPDIR rule admits them unchanged. Checkouts share objects; disk is N+1 working trees. |
| B. One shared checkout at `H_N` for every run (reviewers use `git show H_k:path`) | Rejected: a per-PR reviewer opening files would read the top of the stack, not its PR; misattributed `file:line` is the main way this review could be wrong. |
| C. Per-PR checkouts, the combined run reusing PR N's | Rejected: saves one checkout but lets the combined reviewer read PR N's reviewer's scratch files, and a resumed or retried PR-N attempt would share a cwd with the combined run. |

Rules inherited from M4 §4: detached at a recorded SHA (never a ref name), read-only
capability (M3b enforcement), `readonly_git_env` with M4's `safe.directory` pair, runtime lock
per workspace, `.switchboard/out/<step_id>/` as the only writable place. A retry of a step
reuses its live checkout (it is read-only; the reviewer writes only under its own step id).
Workspaces are released (`git worktree remove --force`) when the task closes; rows and refs
are kept.

### 5.2 Agent configuration in the PR heads

A review checkout at a PR head loads that head's `.claude/settings.json` (hooks),
`.codex/config.toml`, `CLAUDE.md`, `AGENTS.md` and `.mcp.json` (with `allow_mcp`) the way the
CLIs load them (M3b repo-first). M4 gates a candidate that changes those paths (§4.4). Stack
PRs may come from anyone with push access, or a fork.

| option | verdict |
|---|---|
| **A. When any PR in the stack changes an agent-config path (M4 `gitops.agent_config_paths` over each PR's range), the workflow's first step is `stack_gate`: an `approval` question listing the paths per PR, actions `allow` / `cancel`** | **Chosen** (decision U10). No reviewer loads PR-supplied agent config without the operator. One tap for stacks that legitimately touch these files. |
| B. Review with the agent-config files restored from the base | Rejected: the checkout would no longer be the reviewed SHA. |
| C. Always strip project settings for stack reviews | Rejected: breaks M3b's repo-first rule for the common, unchanged files, and the repo's own `platform-review` skill. |

---

## 6. Review runs (Q5)

### 6.1 Decision: one run per PR, then one combined run, all with the Stack Reviewer persona (Claude, read-only) by default

| option | verdict |
|---|---|
| **A. N `review_pr` runs + 1 `review_combined` run, each a fresh session in its own checkout** | **Chosen.** Each per-PR review has a small, exact scope and a checkout at its head; the combined run looks only for what breaks between PRs, with the per-PR findings as data so it does not repeat them. Each run's output is a bounded, schema-checked file. |
| B. One run for the whole stack | Rejected: one long context over N diffs; findings drift to the wrong PR; no per-PR checkout; one bad output fails everything. |
| C. N per-PR runs only, cross-PR issues in their notes | Rejected: B2 asks for a combined review; no single reviewer would see the whole stack. |

**Persona default.** M4's operator decision D3 ("Codex reviews") exists so the reviewer is
independent of the Claude builder of the same delivery. A stack review has no builder in
Switchboard: the PRs were written elsewhere. M3b already defines the persona for this mode:
the **Stack Reviewer** (`seed_key: stack_reviewer`, Claude, `effort: high`, read-only, role
`review_stack`). M4b uses it for both the per-PR and the combined runs by default (decision
U6), so one review uses one runtime's capacity and one set of instructions. The operator can
pick another persona per key (`personas: {pr, stack}`), for example a Codex persona with role
`review_stack` created in the dashboard. Admission resolves the defaults **without**
availability: when Claude has no configured account, the request is refused ("no account for
runtime 'claude'; fix: add one, or pick a Codex stack reviewer persona"), never routed to
Codex (B6). A cooling Claude account is capacity: the step waits (`waiting_capacity`), as in
M4 §13.3.

No account exclusion applies (there is no builder account to stay independent of); any
configured account of the runtime may serve any run, and every run is a new session.

### 6.2 Prompts (`workflow/prompts/stack-pr-review-v1.md`, `stack-combined-review-v1.md`)

Composed by Core with M4's `prompting.compose` (template first, agent- and GitHub-authored
text only inside `fence(...)` data sections, template name and sha256 recorded on the step).
Both carry M4 §6.2's review contract (per changed operation: real entry point, state and side
effects and their transaction, identity and revision checks, retry and recovery, refusal means
zero writes; cases normal, replay, stale input, interrupted external action, competing
mutation, follow-on lifecycle; standards: simple and repairable, fail-closed states need a
clearing command, a new mechanism needs a reason, an E2E-covered command changed with no E2E
named is a finding, no silent capability removal; one consolidated set; `summary_plain` for a
product reader).

**Per-PR** slots: the binding block (outside any fence, to be echoed exactly), the PR number,
the range `diff_base..head` (both SHAs), the commits (sha and subject), the changed files with
counts, the stack table (every PR's number, `base ← head` refs and range, this one marked),
the repo checklist (`review.checklist` read at `combined_base` with `gitops.show_at`, the base
of the whole stack, so no PR can weaken it), and as data: the PR title and description (≤ 8 KB,
GitHub-authored, untrusted). Instructions: review the changes this PR's commits introduce;
read files in the checkout (it is at this PR's head) and use `git diff <diff_base> <head>` and
`git log`; every packet names `pr_number` (this PR), `file`, lines at this head, and the
`commit` that introduced the problem; problems that belong to another PR go in `notes`;
"each PR should be correct on its own: a PR that only works together with a later one is a
finding".

**Combined** slots: the binding block, the stack table, the combined range
`combined_base..top`, the changed files of the whole stack, the checklist, and as data: every
PR's title and the accepted per-PR findings (`summary_plain`, `file:line`, PR). Instructions:
look for what only shows when the PRs combine — ordering (a migration, flag or API used before
the PR that adds it), interfaces between layers that disagree, a later PR undoing or changing
an earlier PR's behaviour, tests added later for code added earlier, duplicated or conflicting
changes, intermediate states that would break if the stack lands one PR at a time; do not
repeat per-PR findings; cross-stack packets use `scope: "stack"` and name the PRs involved;
a missed single-PR problem may still be reported with `scope: "pr"`.

Routine questions (M4 §10): the tool is offered as for any M4 step run (Claude: in-process
`ask_orchestrator`; Codex: the experimental dynamic tool, fail-closed). The prompt mentions it
only when the run has it.

### 6.3 Output failures and run failures

As M4 §1.7: a missing or invalid `verdict.json` gets up to `delivery.output_retries` (2)
follow-ups naming each problem and the expected values, then a workflow failure question with
actions `retry_step` and `cancel` (`manual` is not offered: there is nothing to take over).
Run failures (rate limit, crash) keep M4's run failure question (retry, stop, retry on another
account of the same runtime).

---

## 7. Output contract (Q6)

### 7.1 Decision: M4's verdict schema, extended with scope, PR and commit, bound to the snapshot

`switchboard.stack_verdict/1` (`verdict.json` in `.switchboard/out/<step_id>/`):

```json
{
  "schema": "switchboard.stack_verdict/1",
  "step_id": "st_…",
  "repository": "octo/app",
  "snapshot_id": "ss_…",
  "snapshot_digest": "sha256:…",
  "scope": "pr",
  "pr_number": 12,
  "reviewed_sha": "40-hex (pr: this PR's head; stack: the top head)",
  "base_sha": "40-hex (pr: this PR's diff base; stack: the combined base)",
  "verdict": "corrections_required",
  "summary_plain": "Overall, for a product reader.",
  "contract_checks": [{"item": "refusal means zero writes", "result": "finding", "note": "p1"}],
  "packets": [
    {
      "id": "p1",
      "scope": "pr",
      "pr_number": 12,
      "prs": [],
      "commit": "40-hex",
      "severity": "Critical",
      "file": "core/queue.py",
      "line_start": 41,
      "line_end": 58,
      "evidence": "What is wrong, with path:line references.",
      "acceptance_criterion": "How we will know it is fixed.",
      "required_correction": "The change to make.",
      "required_tests": ["E2E: …"],
      "summary_plain": "Plain paragraph: what is wrong and why it matters."
    }
  ],
  "notes": [{"pr_number": 13, "file": "README.md", "line": 12, "text": "Non-blocking: …"}]
}
```

Differences from `switchboard.verdict/1` (M4 §6.4): no `branch`, `evidence_digest` or
`resolved` (no branch of ours, no validation, no re-review); added `snapshot_id`,
`snapshot_digest`, `scope`, `pr_number` (envelope and packet), `commit` and `prs` (packet),
`pr_number` (note). `verdict` keeps M4's vocabulary (`approved` = no blocking findings,
`corrections_required` = at least one packet); the dashboard says "No blocking findings" /
"Changes suggested" because nothing is sent back to a builder. Harness label normalisation
applies (M4 `normalise_verdict_label`).

### 7.2 Rules (`stack.verdicts.check_stack_verdict`, all fail closed, each problem names the field and the expected value)

1. **Envelope binding.** `step_id`, `repository`, `snapshot_id`, `snapshot_digest`, `scope`,
   `pr_number`, `reviewed_sha`, `base_sha` equal the step's `input.binding` exactly. Never
   corrected by Core.
2. **Verdict consistency.** `approved` ⇔ no packets.
3. **Scope.** In a `review_pr` step every packet is `scope: "pr"` with `pr_number` = the
   step's PR and `prs: []`. In `review_combined`, a packet is either `scope: "stack"` with
   `prs` naming at least two distinct PRs of the snapshot (and `pr_number` null or one of
   them: the PR where the fix belongs), or `scope: "pr"` with `pr_number` any PR of the
   snapshot and `prs: []`.
4. **Location.** The packet's SHA is the head of its `pr_number` (scope `pr`) or the top head
   (scope `stack`). `file` must exist there (`gitops.exists_at`); `line_end` must not exceed
   the file's line count there (read with a 2 MB cap; over the cap, lines are not checked);
   `file: null` needs a path-like token in `evidence` (M4 rule 3).
5. **Commit.** Scope `pr` with a `file`: `commit` is required and must be in that PR's range
   (`is_ancestor(commit, head)` and not `is_ancestor(commit, diff_base)`). Scope `stack`:
   `commit` optional; when set it must be in the combined range. Scope `pr` without a file:
   optional, same range rule.
6. **Notes.** `pr_number` (when set) is a PR of the snapshot; `file` (when set) exists at
   that PR's head (or the top head when `pr_number` is null).
7. **Structure** (from M4's `Strict` models): unique packet ids `p<n>`, severities
   `Critical | Important`, `required_tests ≥ 1`, sizes capped, `additionalProperties: false`.

### 7.3 Storage and binding to the snapshot

On acceptance (one transaction, M4 `AgentSteps.complete_tx` pattern): the raw verdict is a
`step_outputs` row (`kind: stack_verdict`, accepted, sha256 of the bytes read); each packet
and note becomes a `stack_findings` row with `snapshot_id`, `step_id`, `output_id`, a stable
`ref` (`<output id>/p<n>`, `<output id>/n<k>`), `scope`, `pr_number`, `prs`, `commit_sha`,
`reviewed_sha` (the SHA its `file:line` refers to), `severity`, `file`, `line_start`,
`line_end`, `summary_plain` and the full packet JSON; the run is set `done` (releasing the
reservation) and the next step inserted. Findings are never edited; a rerun's findings belong
to the new snapshot. Every finding therefore names exactly the snapshot, step, PR, commit and
SHA it was made from.

---

## 8. Staleness and reruns (Q7)

### 8.1 Decision: compare the snapshot with `gh pr view` at the end of the review and when the operator looks; never poll in the background

| option | verdict |
|---|---|
| **A. A freshness check (`gh pr view` per PR: `headRefOid`, `baseRefName`, `state`) when the workflow finishes, when the results page or export is requested (at most once per `stack_review.freshness_cache_seconds`, default 60, per snapshot), and on "Check now"** | **Chosen** (decision U12). The operator sees the truth when it matters (reading or exporting), with bounded GitHub calls. |
| B. Poll every open stack review on the daemon tick | Rejected: GitHub calls for reviews nobody is reading; rate-limit exposure grows with history. |
| C. Check before every review step and stop early when stale | Rejected: N more checks per review for a rare event; the cost saved is at most the remaining runs, and the final check catches it anyway. |

A snapshot's freshness:

- `current`: every PR's `headRefOid` and `baseRefName` equal the snapshot's.
- `stale`: at least one differs; `freshness_json` lists each change (`{"pr": 12, "field":
  "head", "was": "abc…", "now": "def…"}`; `base` for a retargeted PR). A PR that was merged
  or closed since is recorded as `{"field": "state", "now": "MERGED"}`: informative, not
  stale by itself (what was reviewed is what was merged, if the head did not move).
- `unknown`: the check could not run (gh error, GitHub off); shown as "could not check".

`stale` is sticky: a head that moves back does not make a snapshot current again (decision
U13); the operator reruns.

All findings of a stale snapshot are shown as stale (the snapshot is the unit; decision U14:
findings of unchanged PRs are not individually kept "current", because a moved lower PR
changes the context of everything above it).

### 8.2 Rerun

`rerun_stack_review(review_id)` = start (§2) with the review's PR list and personas: a new
snapshot (`seq + 1`), a new task and workflow, new checkouts; the previous snapshot gets
`superseded_by` (its freshness is left as it was). Old snapshots, their tasks, findings and
refs stay; the results page shows the latest and a history list. A rerun while the latest
snapshot's workflow is `active` or `waiting_operator` is refused (409: "a review of this stack
is running; cancel it first"). A rerun may be requested when the snapshot is current (for
example after a persona change). A rerun whose new snapshot is refused (the stack is now out
of date) changes nothing and returns the reason.

---

## 9. Read-only guarantees (Q8)

### 9.1 Decision: an allowlisted read-only GitHub module, fetch-only git, and checks that fail in tests and at runtime

| layer | guarantee | enforcement |
|---|---|---|
| gh | Only `gh pr view <n> --repo <slug> --json <fixed fields>` | `stack/github_read.py` builds every argv itself from validated values; `_run_gh(argv)` asserts `argv[1:3] == ["pr", "view"]` and that no word is `--web`, `create`, `comment`, `review`, `merge`, `edit`, `close`, `reopen`, `ready`, `-X`, `--method`, `api` (a `ReadOnlyViolation` is raised before anything runs). |
| git | Only `fetch` with explicit `+refs/pull/<n>/head:refs/switchboard/stack/…` and `+refs/heads/<b>:refs/switchboard/stack/…` refspecs | `github_read.fetch_stack` builds the refspecs; it asserts every destination starts with `refs/switchboard/stack/<ss>/` and every source is `refs/pull/<n>/head` or `refs/heads/<validated name>`; `run_git_authed` is called with `args[0] == "fetch"` only. |
| code | No path from a stack review to publication | `workflow/stack/` never imports `gitops.push_sha`, `ls_remote`, `github_pr.create_pr`/`list_prs`, `publication` (an AST test over the package); the stack recipe has no publish step; M4's `PublishStep.run` refuses a non-`deliver` workflow. |
| workers | Cannot push or call GitHub | M3b read-only capability; M3c scrubs `GH_*`/`GITHUB_*`, the gh dir is in `denyRead` and 0700; review checkouts have no credentials and the read-only git env drops global config. |
| proof | The E2E fake `gh` exits 1 and records `forbidden` for any mutating subcommand; the bare remote's refs are listed before and after each scenario | Every M4b artifact contains `gh_calls` (shapes only), `forbidden_gh_calls: []` and `remote_refs_unchanged: true`. |

The token is used only by `fetch` (through `gh auth git-credential`, scoped to github.com,
M3c) and `gh pr view`. A PR from a fork is fetched through the base repository's
`refs/pull/<n>/head`; the fork is never contacted.

---

## 10. Results UX (Q9)

### 10.1 Dashboard

- **New task → Review stack**: a textarea "PR URLs, bottom of the stack first" (one per line;
  pasting a block with commas or spaces works), an optional repo picker (shown only when two
  aliases share the slug), two persona pickers (both preselected with the Stack Reviewer),
  "Review". A refusal shows the reason; `wrong_order` with a suggestion shows "Use #11, #12,
  #13" which refills the textarea in that order.
- **Stack review page** (`/app/stack-reviews/:id`, phone-first):
  - header: `octo/app`, the PRs in order as chips (`#11 → #12 → #13`), freshness badge
    (`current` / `stale: #12 changed` / `could not check`), snapshot time, persona and runtime,
    "Check now", "Rerun", "Export";
  - progress while running: the steps (PR #11 reviewed, PR #12 reviewing — live activity of
    the current run, as M4's timeline — combined pending), or the waiting reason;
  - **per PR** (one collapsible card each): title, `base ← head` refs, `diff_base..head` short
    SHAs with links to the GitHub compare view, commits, files, the verdict ("No blocking
    findings" / "2 findings"), and each finding: severity badge, `summary_plain`, `file:line`
    as a GitHub permalink at the reviewed SHA (`/blob/<sha>/<file>#L41-L58`), the commit as a
    link, the technical fields folded;
  - **Cross-stack**: the combined verdict and its findings with the PRs involved;
  - **Notes** (non-blocking), per PR;
  - **History**: earlier snapshots (time, freshness, finding counts), each opening read-only.
  All agent and GitHub text is React text (M4's text-only `Markdown` for `summary_plain`).
- **Inbox**: a completed review is in "Ready to inspect" ("Stack review ready: octo/app
  #11-#13, 3 findings"); a pending `stack_gate` or failure question is in "Needs you" /
  "Failures" (M4 workflow questions).
- **Task detail** of a stack task: M4's timeline (steps) plus a link to the review page.

### 10.2 Telegram

| what | sent? |
|---|---|
| Completion notice (once per snapshot): "Stack review ready: octo/app #11, #12, #13 — 1 critical, 2 important, 1 cross-stack. <link>"; stale variant: "Stack review finished, but PR #12 changed during it; results are stale. Rerun: <link>" | yes (`TelegramChannel.notice`, M4) |
| `stack_gate` approval and step failure questions | yes: they block the review and need the operator (M4 D15 rule; decision U11) |
| Run failure questions (rate limit, crash) | yes (unchanged M3/M4 behaviour) |
| Progress, per-PR results, freshness changes found later | no (dashboard only) |

### 10.3 Export (`GET /api/stack-reviews/{id}/export.md`, the "Export" button, `switchboard stack-review export`)

A pure function of the rows (`stack.export.render_markdown`), `text/markdown`, with
`?snapshot=ss_…` (default: latest) and `?pr=12` (just the section to paste into PR #12):

```markdown
## Switchboard stack review: octo/app #11 → #12 → #13

Snapshot `ss1` taken 2026-10-04 12:00 UTC on `a1b2c3d` (base `main`). Reviewed by Stack
Reviewer (claude). Read-only: Switchboard posted nothing to GitHub.

> **Stale:** PR #12 changed after this review (`abc1234` → `def5678`). Rerun before relying
> on these findings.

### PR #12 — Add the queue lock (`9f8e7d6`, range `abc1234..9f8e7d6`, 3 commits)

**Changes suggested** — 1 critical, 1 important.

- **Critical** [`core/queue.py:41-58`](https://github.com/octo/app/blob/<head>/core/queue.py#L41-L58)
  in [`c0ffee1`](https://github.com/octo/app/commit/<sha>) — <summary_plain>
  <details><summary>Details</summary>

  Evidence: … · Acceptance: … · Correction: … · Tests: …
  </details>

### Cross-stack

- **Important** PRs #11, #13 — [`api/routes.py:12`](…) — <summary_plain>

### Notes
- PR #13 `README.md:12` — <text>
```

Agent text passes through M4's `body.neutralise` (HTML escaped, `@mentions` and `#123`
references broken with a zero-width joiner) so a pasted export cannot ping people or
cross-link issues; each field capped; the whole document ≤ 60 000 characters (GitHub's
comment limit is 65 536). A stale snapshot's export always starts with the stale block.

### 10.4 Orchestrator

- Tools `create_stack_review` and `rerun_stack_review` (§2.3); the status snapshot lists open
  and recently completed stack reviews (id, PRs, status, freshness, finding counts).
- Prompt rule: "When the user asks to review a stack of pull requests, call
  create_stack_review with the URLs in the order the user gave (bottom first). Never reorder
  them yourself. If it fails with a suggested order, tell the user and ask before retrying.
  Stack reviews are read-only: never offer to post findings to GitHub."
- No wakes for stack-review step runs or their completion (M4 rule: the engine owns step
  runs; the operator gets the notice).

---

## 11. Data model: migration (M4b)

One entry in `core/migrations.py`, **the next free version after M4L** (5 if M4L adds no
migration, else one more than M4L's), additive only.

```sql
CREATE TABLE stack_reviews (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, repo_slug TEXT NOT NULL,
  prs_json TEXT NOT NULL,                       -- [{"number": 11, "url": "…"}…] operator order
  personas_json TEXT NOT NULL,                  -- {"pr": persona id, "stack": persona id}
  draft_task_id TEXT REFERENCES tasks(id),      -- a draft's task; NULL once started
  created_by TEXT NOT NULL, created_via TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE stack_snapshots (
  id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES stack_reviews(id),
  seq INTEGER NOT NULL,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  workflow_id TEXT NOT NULL REFERENCES workflows(id),
  digest TEXT NOT NULL,
  base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,          -- PR 1's base branch tip
  combined_base_sha TEXT NOT NULL, top_head_sha TEXT NOT NULL,
  agent_config_paths_json TEXT NOT NULL DEFAULT '[]',
  freshness TEXT NOT NULL DEFAULT 'current',               -- current|stale|unknown
  freshness_json TEXT NOT NULL DEFAULT '[]', checked_at TEXT,
  notified_at TEXT,                                        -- the Telegram notice went out
  superseded_by TEXT, taken_at TEXT NOT NULL);
CREATE UNIQUE INDEX stack_snapshot_seq ON stack_snapshots(review_id, seq);
CREATE UNIQUE INDEX stack_snapshot_task ON stack_snapshots(task_id);
CREATE UNIQUE INDEX stack_snapshot_workflow ON stack_snapshots(workflow_id);

CREATE TABLE stack_snapshot_prs (
  snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id), position INTEGER NOT NULL,
  number INTEGER NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL, author TEXT NOT NULL,
  state TEXT NOT NULL, is_draft INTEGER NOT NULL, is_cross_repo INTEGER NOT NULL,
  base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,
  head_ref TEXT NOT NULL, head_sha TEXT NOT NULL, diff_base_sha TEXT NOT NULL,
  commits_json TEXT NOT NULL, commits_total INTEGER NOT NULL,
  files_json TEXT NOT NULL, files_total INTEGER NOT NULL,
  insertions INTEGER NOT NULL, deletions INTEGER NOT NULL,
  agent_config_paths_json TEXT NOT NULL DEFAULT '[]',
  body_excerpt TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (snapshot_id, position));
CREATE UNIQUE INDEX stack_snapshot_pr_number ON stack_snapshot_prs(snapshot_id, number);

CREATE TABLE stack_findings (
  id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id),
  step_id TEXT NOT NULL REFERENCES workflow_steps(id),
  output_id TEXT NOT NULL REFERENCES step_outputs(id),
  ref TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,             -- packet|note
  scope TEXT NOT NULL, pr_number INTEGER, prs_json TEXT NOT NULL DEFAULT '[]',
  commit_sha TEXT, reviewed_sha TEXT NOT NULL,
  severity TEXT, file TEXT, line_start INTEGER, line_end INTEGER,
  summary_plain TEXT NOT NULL, body_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX stack_findings_snapshot ON stack_findings(snapshot_id);

CREATE INDEX stack_reviews_created ON stack_reviews(created_at);
```

A draft review has a `draft` task and workflow but no snapshot; `stack_reviews.draft_task_id`
points at that task, and `prs_json` is what a start reads. Starting a draft takes the
snapshot, writes the snapshot row for the draft's task and workflow, admits the workflow and
clears `draft_task_id` in one transaction. Reruns create a fresh task and workflow each.

M4 rows used as they are: `tasks` (`mode = 'review_stack'`, `workflow = 'review_stack'`,
`persona_id` = the `pr` persona), `workflows` (`kind = 'review_stack'`, `version = 1`,
`personas_json = {"pr", "stack"}`, `cycle_cap = 0`, `branch = ''`, `base_ref = ''` (the
stack's base ref lives on the snapshot), `repo_slug`, `start_sha = combined_base_sha`),
`workflow_steps`, `workspaces`,
`step_outputs`, `workflow_questions`, `runs.step_id`.

Configuration: `Settings.stack_review: StackReviewSettings` (`max_prs: 8` (1..20),
`freshness_cache_seconds: 60` (10..3600), `check_min_seconds: 10` (spacing of "Check
now"), `snapshot_timeout_seconds: 120` (10..600), `max_commits_per_pr: 250`,
`max_files_per_pr: 200`, `max_body_excerpt: 8000`).

Events (same transaction as their change): `stack.created`, `stack.snapshot` (on the
workflow subject, with the digest and the PR head SHAs aliased in artifacts),
`stack.findings` (counts only), `stack.freshness` (status and changes), `stack.superseded`,
`stack.refused` (on a `stack_reviews` subject only when a draft's start is refused; a refused
create writes nothing).

---

## 12. Recovery and failure handling

| restarted during | recorded | recovery |
|---|---|---|
| a create/start/rerun request (snapshot in progress) | nothing (rows are written in one transaction at the end); maybe refs under `refs/switchboard/stack/<ss>/` | none needed; the request failed for the client; orphan refs are harmless and kept (never deleted) |
| `stack_gate` pending | the workflow question | unchanged; re-sent to Telegram like M4 questions |
| a review step, run running | step `running`, run with a session | M4: RunManager resumes the run; the step waits for its turn end |
| between `turn_finished` and the output read | run `idle`, step `running` | M4 `advance` reads the output now |
| output accepted | one transaction (findings, run done, next step) | — |
| finish (freshness check) | all review steps succeeded, workflow `active`, no open step | `StackKind.decide` returns `Finish` again; the check is read-only and repeatable |
| after finish's transaction | workflow `completed`, task still open or `notified_at` NULL | `StackKind.recover` closes the task and sends the notice once |
| task closed mid-review | workflow `cancelled`, checkouts released | findings recorded so far stay; the page shows "cancelled after PR #12" |

Failure questions use M4's machinery with stack actions (`retry_step`, `cancel`; the gate:
`allow`, `cancel`). An unexpected exception in a stack action fails the step with a question
(M4 `_fail_unexpected`), never leaving the review stuck.

---

## 13. Security notes

1. **Read-only toward GitHub** (§9), enforced in code and proven in every E2E artifact.
2. **SHAs, not refs**: checkouts, bindings and findings use SHAs Core fetched and measured;
   the reviewer is never asked to resolve a branch name.
3. **Untrusted PR content**: titles, descriptions and author names come from GitHub and are
   only ever data (fenced in prompts, React text in the dashboard, neutralised in the
   export, truncated in Telegram).
4. **PR-supplied agent configuration** needs the operator's `allow` before any reviewer loads
   it (§5.2).
5. **No PR code runs**: no validation, no build; the reviewer is read-only (M3b policy) and
   cannot execute arbitrary commands (Claude read-only Bash allowlist; Codex `read-only`
   sandbox).
6. **Bounded inputs**: at most 8 PRs (configurable to 20), 250 commits and 200 files stored
   per PR, 8 KB of description, snapshot under 120 s.
7. **No deletion**: snapshots, findings, refs and tasks are kept; checkouts are released at
   task close like M4's.

---

## 14. E2E scenarios (written first)

Harness: M4's `World` (`tests/e2e/m4_harness.py`: the real `build()` app, real Core, SQLite,
git worktrees, the queue; FakeRuntime for `claude`; the fake `gh` with a state file; a bare
"GitHub" remote behind `insteadOf`; an injected clock; `Transcript` aliasing), extended by
`tests/e2e/m4b_harness.py`:

- `StackRemote`: in the bare remote `octo/app.git`, branches `stack-a` (PR #11, base `main`),
  `stack-b` (#12, base `stack-a`), `stack-c` (#13, base `stack-b`), each with fixed-date
  commits so SHAs are stable, and `refs/pull/<n>/head` set with `update-ref` exactly as GitHub
  does; `push_to(n, files)` adds a commit and moves both the branch and the pull ref;
  `amend(n)` rewrites a PR's head without restacking the PRs above it; `refs()` lists every
  ref of the bare remote.
- The fake `gh` learns `pr view <n> --repo <slug> --json …` (reading `headRefOid` from the
  bare remote's `refs/pull/<n>/head` at call time) and refuses, with exit 1 and a recorded
  `forbidden` entry, `pr create|comment|review|merge|edit|close|reopen|ready` and `api` with a
  method other than GET.
- `Agents.stack_verdict(run, packets=…, notes=…)` writes `verdict.json` echoing the binding
  from the step's `input` (as the prompt carried it).
- Artifacts: `tests/e2e/artifacts/m4b_*.e2e.json`, ids aliased (`sr1`, `ss1`, `sf1`…), SHAs
  aliased, the export Markdown included verbatim (aliased), rewritten only with
  `SWITCHBOARD_UPDATE_ARTIFACTS=1`. Each artifact records `gh_calls` (subcommand shapes),
  `forbidden_gh_calls` (must be `[]`) and `remote_refs_unchanged`.

| # | scenario (`test_m4b_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **correct stack**: dashboard request `[#11, #12, #13]` → snapshot (SHAs, diff bases: `merge-base(main, a)`, `a`, `b`; commits; files) → three `review_pr` runs, each in `<task>.pr<n>` at its head, mode `review_stack`, read-only, on a Claude account, prompt containing its binding and range → accepted verdicts (one finding on #12 with `file:line` and commit) → `review_combined` in `<task>.stack` → completed, freshness `current`, task done, checkouts released; Telegram: exactly one notice; gh calls only `pr view`; remote refs unchanged; no push | B1-B3, §3, §5, §6, §9 | `m4b_stack_review` |
| 2 | **wrong order and dependency errors**: `[#12, #11, #13]` → 422 `wrong_order` with `suggested_order [11, 12, 13]`, row counts unchanged; the same through the orchestrator tool (tool error with the suggestion); a closed PR → `not_open`; a URL from another repo → `mixed_repos`; an unregistered repo → `not_registered`; a duplicate → `duplicate`; nine PRs → `too_many`; `amend(11)` without restacking → `not_restacked`; `create_stack_review(start=true)` in a `run_idle` wake → a draft only | §2.2, §3.3, §4.2 | `m4b_wrong_order` |
| 3 | **stale head**: after scenario 1's completion, `push_to(12)` → the page read before the cache window shows `current`; after the clock passes 60 s it shows `stale` with `#12 head abc→def`; the export starts with the stale block; no Telegram message; a second variant pushes to #13 **during** the review (before the combined run) → the completion notice is the stale variant | B4, §8.1 | `m4b_stale_head` |
| 4 | **rerun**: rerun of the stale review → snapshot `seq 2` with the new SHAs and a new task, workflow and checkouts; snapshot 1 `superseded_by` 2, its findings still listed under history; a rerun while snapshot 2 is active → 409; after `amend(11)` a rerun is refused `not_restacked` and changes nothing | B4, §8.2 | `m4b_rerun` |
| 5 | **cross-stack finding**: the combined reviewer first writes (a) a `stack` packet naming one PR, (b) a packet whose `file` does not exist at the top head, (c) a `pr` packet whose `commit` is outside that PR's range, (d) a line past the end of the file → each rejected with a follow-up naming the expected value (texts in the artifact; `output_retries: 4` in this world); then a valid `stack` packet (`prs: [11, 13]`, `commit` in the combined range) → accepted; the export renders the "Cross-stack" section with the top-head permalink and the commit link; `?pr=12` renders only #12's section | B2, §7 | `m4b_cross_stack` |
| 6 | **gate, restart and capacity**: a stack whose #13 adds `.claude/settings.json` → `stack_gate` question before any run (`FakeRuntime.started == []`), Telegram shows it; `allow` → reviews start; restart during the #12 run (resumed) and between its turn end and the read (read on recovery); the only Claude account cooling → `review_combined` waits `waiting_capacity` with the reason, no Codex run, no Telegram message; the clock passes the reset → it runs; completion as usual | §5.2, §12, B6 | `m4b_recovery` |

**Browser flow** (`tests/e2e/m4b_server.py`, `web-ui/e2e/m4b.spec.ts`, phone and laptop
viewports): New task → Review stack → paste three URLs in the wrong order → the refusal with
"Use #11, #12, #13" → tap it → Review → the page shows progress; the test server drives the
agents → per-PR cards and the cross-stack section fill → "Export" shows the Markdown →
the test pushes to #12 and advances the clock → "Check now" → the stale badge → "Rerun".
Screenshots `m4b-request.png`, `m4b-results.png`, `m4b-stale.png` and a trace; artifact
`m4b_browser.e2e.json`.

**Live checklist** (opt-in `-m live`, recorded in the M4b execution record, never invented):
`gh pr view --json` field names and shapes on gh 2.74.2 against a scratch repo with a real
three-PR stack (including `isCrossRepository` and `baseRefName`); `git fetch
+refs/pull/<n>/head:…` with the daemon's credential helper; a fork PR's
`refs/pull/<n>/head`; the read-only `safe.directory` env in a `.pr<n>` checkout on the host.

---

## 15. Interfaces for M5

- `StackKind.decide(view)` and `next_step` document the stack recipe a LangGraph graph must
  reproduce; nodes call the same Core actions (`AgentSteps.start`, `read`, the gate, finish).
- The snapshot is taken before admission and stored before any step exists, so a replayed
  node never re-snapshots; findings are keyed by step and output, so a replayed acceptance
  finds its rows.
- `workflows.kind = 'review_stack'`, `version = 1` and `executor = 'python'` are set at
  admission.

## 16. Risks

| risk | mitigation |
|---|---|
| gh JSON field names (`isCrossRepository`, `baseRefName`, `headRefOid`) differ in the installed gh | strict parsing fails closed with "GitHub answered something unexpected"; live checklist item 1 before first use |
| GitHub lags updating `refs/pull/<n>/head` after a push | the race and `ref_lag` checks repeat once, then refuse with "try again in a minute" |
| Long stacks cost N+1 sequential runs | `max_prs` 8; per-PR runs are small; the operator sees progress; parallel steps are a later option (U7) |
| Reviewer findings attributed to the wrong PR | per-PR checkouts at each head; Core checks `file`, line range and commit against the PR's own range (§7.2) |
| PR-supplied hooks or MCP config | the `stack_gate` (§5.2); MCP stays off unless the repo allows it (M3b) |
| A stack that is not restacked is refused, which can frustrate reviewing someone else's stack | the message names the command; option B of §4.2 stays open for a later milestone |
| M4 changes names while it is implemented | this design uses M4's plan names; the M4b plan says to follow the merged code's names and keep the intent |
| Migration number collides with M4L | §11: the next free version on the base branch, decided by Task 1 from `MIGRATIONS[-1]` |

---

## Decisions made unattended — review

The operator was asleep; each decision below was taken as the simplest safe default. Each
lists what was rejected. The plan repeats the ones that shape code.

| # | decision | rejected alternatives (why) |
|---|---|---|
| U1 | **Reuse M4's engine** as a second workflow kind (`review_stack`) with a `StackKind` plug-in; new tables only for snapshots, PRs and findings (§1). | A separate engine (duplicate recovery and run completion; one `workflow_guard`); a single manual task (no structure, nothing to mark stale). |
| U2 | **Only full `https://github.com/<o>/<n>/pull/<n>` URLs** (trailing `/files`, `/commits`, `?`, `#`, `<…>` tolerated); the order is the order given, bottom first (§2.2). | `owner/name#n` and bare numbers (ambiguity, more parsing to secure); accepting any order and sorting (B1 asks to verify the supplied order). |
| U3 | **1..8 PRs** by default (`stack_review.max_prs`, at most 20); a single PR is allowed and skips the combined run. | No cap (unbounded cost); refusing single PRs (a useful degenerate case with the same contract). |
| U4 | **The M3b `review_stack` task mode stays as is** for API compatibility; the dashboard's "Review stack" uses the new flow; the orchestrator is pointed at `create_stack_review`. | Refusing `mode: review_stack` in `POST /api/tasks` (removes a capability without asking); silently converting it (no URLs in a plain task). |
| U5 | **An out-of-date (not restacked) stack is refused** with the restack command (§4.2). | Reviewing on merge bases with a warning (misattributed findings); restacking in a scratch branch (reviews code nobody pushed). |
| U6 | **Default persona: the M3b Stack Reviewer (Claude, read-only) for every run**, overridable per key (`pr`, `stack`), never substituted. M4's Codex-reviews default (D3) is not applied: it exists for independence from Switchboard's own Claude builder, which a stack review does not have (§6.1). | Codex Reviewer per PR + Claude combined (two capacity pools, two personas for one job, and the Reviewer persona's role is `review`, not `review_stack`); Codex for all (contradicts the M3b preset the operator already accepted for this mode). |
| U7 | **Sequential steps**: N per-PR runs then one combined run, one at a time (M4's one-open-step rule). | Parallel per-PR runs (needs parallel steps in the engine, which M4 excluded; revisit with M5). |
| U8 | **No account exclusion, no independence check** at admission (no builder). | Excluding the accounts of the PR authors (not knowable: PRs are written outside Switchboard). |
| U9 | **No validation**: PR code is never run (§Non-goals). | Running the repo's `validation.commands` on each head through the check-worker (runs untrusted code from possibly foreign authors; doubles the scope; CI already covers PRs). |
| U10 | **Agent-config gate**: a stack that changes `.claude/`, `.codex/`, `.agents/`, `.mcp.json`, `CLAUDE.md` or `AGENTS.md` asks `allow`/`cancel` before any run (§5.2). | Reverting those files in the checkout (not the reviewed SHA); always stripping project settings (breaks repo-first). |
| U11 | **Telegram**: one completion notice ("ready" or "stale" + link) and the questions that block the review (the gate, step failures, run failures). Progress and later freshness changes are dashboard-only. | Strictly the notice only (a blocked review would wait silently); notices for every PR (noise, against D15). |
| U12 | **Freshness is checked at completion and on reading (≤ 1 per minute per snapshot, plus "Check now")**; no background polling (§8.1). | Polling on the tick (GitHub calls nobody reads); a check before every step (cost for a rare event). |
| U13 | **Stale is sticky**; only a rerun produces a current snapshot. | Flipping back to current when a head returns (confusing history, rare). |
| U14 | **Staleness is per snapshot**, not per finding: any changed PR marks all findings of that snapshot stale, with the changed PRs named. | Per-PR freshness (a moved lower PR changes the context of every PR above it; more states to explain). |
| U15 | **Snapshot synchronously at create/start/rerun**, refusals before any row is written (§2.1). | A snapshot step with a dependency-error question (more states; the orchestrator would not learn the error in its turn). |
| U16 | **A rerun is a new task, workflow and snapshot under the same `stack_reviews` row** (§8.2); refused while one is running. | Appending steps to the old workflow (M4 terminal statuses would have to reopen); a new unrelated review (loses history and the stable link). |
| U17 | **The CLI creates drafts only** (no network from the CLI process); starting is a dashboard or chat action. The CLI can list and export. | A CLI start (the CLI process would need the daemon's gh access or an API client with Tailscale auth). |
| U18 | **Merged or closed PRs are refused**; a merged-after-review PR is informative, not stale. | Skipping merged PRs silently (changes the operator's list without asking). |
| U19 | **Fork PRs are accepted only at the top of the stack** (a fork branch cannot be another PR's base). | Refusing all forks (needlessly strict); allowing them anywhere (the order check could not hold). |
| U20 | **The combined reviewer gets the per-PR findings as data** and is told not to repeat them. | A blind combined review (duplicates); combined first (it would lack the per-PR context). |
| U21 | **Snapshot refs live under `refs/switchboard/stack/<snapshot id>/` and are never deleted** (they keep the reviewed objects). | Fetching without refs (objects may be garbage-collected before checkout); deleting at task close (against "never delete"). |
| U22 | **Export is Markdown via the API, the dashboard and the CLI**, neutralised, per snapshot and optionally per PR. | Copy buttons per finding only (pasting a whole review takes many taps); HTML export (GitHub takes Markdown). |
| U23 | **Migration number**: the next free version after M4L, fixed by Task 1 from the base branch. | Hard-coding 5 (collides if M4L adds a migration). |
