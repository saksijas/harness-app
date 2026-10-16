# Switchboard M4G: GitHub Issues intake (design)

> **Superseded, never built.** Follow-up 010 shipped as Phase 2b (PR #63) from its own
> [Phase 2b plan](../plans/2026-10-14-switchboard-p2b-github-issues.md) (migration 17). This
> document is kept for the record of the M4G design; where it and Phase 2b differ, the
> shipped code and the Phase 2b plan win.

Status: design, written 2026-10-07 off `main` at `67fa3c9` (v1.0.0, M1–M5 merged); **not
built**. Every product decision taken without the operator is listed in "Decisions made
unattended — review" with its alternatives. The implementation plan is
[`plans/2026-10-07-switchboard-m4g-github-issues-intake.md`](../plans/2026-10-07-switchboard-m4g-github-issues-intake.md).

Inputs:
- follow-up 010 (this milestone; the file `followups/010-github-issues-intake.md` was removed when
  010 shipped, see the [follow-ups README](../followups/README.md) and git history);
- follow-up 011 (removed the same way; the Symphony lifecycle mapping:
  "GitHub Issues → 010", and its "Next" item 3: refresh running tasks with full snapshots);
- the Planner run summary `r_7f189661946b` (task `t_ae1f149a58ea`). The run was told to stay
  read-only, so its text survives only as a recovered draft in commit `81060f8`, which is not
  on `main`. **Not reviewed**; this document is that draft made into the repo's spec format,
  checked against the code and corrected where it was inexact;
- the [M4L Linear intake design](2026-10-04-switchboard-m4l-linear-intake-design.md) and its
  [plan](../plans/2026-10-04-switchboard-m4l-linear-intake.md), whose shape this milestone
  copies;
- the code on `main` at `67fa3c9`:
  - `workflow/intake.py`: `IntakeSource` (`name`, `secret_envs`, `secret_dirs`, `capture`,
    `on_delivered`), `register_source`, `unregister_source`, `admit_delivery`; `Brief.source`
    is `Literal["conversation", "form", "linear"]`;
  - `core/models.py` `agent_title` (today only the Linear branch);
  - `workflow/prompting.py` `BRIEF_LABELS` and `FIXUP_KINDS["linear_refs"]`;
  - `workflow/body.py` `neutralise` and the private `_fenced`;
  - `workflow/gitops.py` `other_linear_refs`, and the `FreezeRefusal("linear_refs")` that
    `workflow/core_steps.py` raises inside `if view.task.linear_id:` (so only Linear
    deliveries are checked today);
  - `core/github.py` `GitHubAuth`, `github_auth`, `TOKEN_ENVS`, `Runner`;
  - `workflow/github_pr.py` `_gh`, `gh_json_strict`, `gh_login`, `GhUncertain`;
  - `workflow/publication.py` `body_rows` (the identity block's `brief source` line);
  - `channels/render.py` (the plan-gate head is `🧭 {agent_title(task)} · delivery`);
  - `tests/fakes/fake_gh.py` (a subprocess fake with a state file and a `forbidden` list);
  - `tests/test_rule_of_two.py` `test_tracker_tokens_never_reach_a_worker` (M4S's
    tracker-token canary test, run for every registered source);
  - `core/migrations.py`: the latest migration is **10** (M5), so M4G takes **11**.

Paths: `sb/` = `switchboard/src/switchboard/`. "The gh login" is the GitHub account `gh` is
signed in as in `gh_config_dir` (it may be a bot account). "The operator's login" is
`github_issues.operator_login`, defaulting to the gh login (G2).

**Once code moves, the code wins over the names used here.**

## Goals

1. An issue becomes a `deliver` task that runs the M4 pipeline unchanged: plan → plan gate
   (always the operator) → build → validate → review → corrections → PR. This is the same path
   a Linear issue takes.
2. The PR closes the issue when the operator merges it, through a `Closes #N` line that
   Switchboard writes.
3. Nothing in agent text can close, or cross-link, any other issue: not in the PR body, not in
   a commit message, not in a write-back comment.
4. The gh token stays on the host, as today. M4G adds **no new secret**.
5. Reuse M4L's patterns (poller, intake states, outbox journal, fake, E2E worlds) so both
   trackers can be reviewed the same way.

## Non-goals

- Webhooks (no public endpoint; Tailscale only, as M4L U3).
- GitHub Projects boards, columns or custom fields.
- Label or state edits on issues. Switchboard adds no label, removes none, and never changes
  an issue's state.
- Switchboard closing an issue itself. Only the operator's merge of a PR with `Closes #N`
  closes it, by GitHub's own rule.
- Re-delivering an issue whose delivery was cancelled (one delivery per issue, G8).
- A shared `tracker/` base for Linear and GitHub (approach B, rejected below; a possible later
  follow-up, open question 6).
- GitHub Enterprise hosts. `GH_HOST` is `github.com`, as the rest of Switchboard assumes.
- Any change to the M4 step machine, review, validation or publication beyond the fenced seams
  in §14.

## Operator intent (binding)

Follow-up 010, added 2026-10-05 by the operator: "same path as Linear, so Symphony doesn't own
that surface". Its "Done looks like", numbered:

| # | intent |
|---|---|
| I1 | **Intake.** A `GitHubIssuesSource` behind M4's `IntakeSource` seam, mirroring M4L: label plus assignee pickup, with label provenance checked from the issue timeline; needs-confirmation for issues labelled by someone else; a fenced brief and a Switchboard-made title for agents. |
| I2 | **Write-back.** A journaled outbox for comments, a "PR opened" link and closing via the PR. |
| I3 | **Magic words.** Magic-word breaking is applied to other issues. |
| I4 | **Token on the host.** The gh token stays on the host and agents never hold it, as today. |
| I5 | **Reuse.** Uses M4L's poller, outbox and E2E patterns. |

**Success:** an issue in an enabled repo becomes the same M4 `deliver` pipeline a Linear issue
does. The PR closes the issue when merged, and nothing in agent text can close any other issue.

## Approaches

**A. A parallel `github_issues/` package that mirrors `linear/` (recommended).** The same
intake states, journal and fake approach, adapted to GitHub. Only functions that are truly
identical (backoff arithmetic, notify-once, text helpers) are shared. The Linear code stays as
it is.
- For: low risk to the hardened Linear code; both packages are reviewed the same way.
- Against: some code looks alike in two places.

**B. A generic `tracker/` framework that Linear and GitHub both plug into.** Rejected.
- For: one implementation of the poller and the outbox.
- Against: it refactors about 1,800 reviewed Linear lines (`linear/intake.py` 1,209 lines,
  `linear/outbox.py` 629). Linear has state transitions and attachments that GitHub lacks, so
  the shared base would carry branches for one tracker only. The risk of breaking Linear is
  high for the gain.

**C. GitHub webhooks.** Rejected. Switchboard is reachable only on the tailnet, and a webhook
needs a public HTTPS endpoint (Tailscale Funnel is public), which the access rule forbids. The
same reasoning as M4L U3.

**A** is the pick. A later follow-up can pull a `tracker/` base out once two working
integrations show what is actually shared.

## Decisions made unattended — review

Each row is a product decision the operator did not make. The pick is the simplest safe
default; the alternatives are what the operator might prefer. All are cheap to change later
(a setting or one module) unless the row says otherwise. The section that carries each row is
named in the pick.

| # | Question | Pick | Alternatives |
|---|---|---|---|
| G1 | Which issues are picked up? | Open issues (not pull requests) in an enabled repo that carry the label `github_issues.label` (default `switchboard`, case-insensitive) **and** are assigned to the operator's login (§1.1). | (b) any labelled issue: too broad, anyone with triage rights could start work; (c) a GitHub Projects column: more API surface and another permission. |
| G2 | Who is "the operator" on GitHub? | `github_issues.operator_login`, defaulting to the gh login (`github_pr.gh_login`, `gh api user`). It covers a bot gh account (`sb-bot`) that comments while the operator labels from their personal account (§1.1). | Only the gh login: provenance would always fail when the gh account is a bot. |
| G3 | Routing | **The issue's own repo.** Only repos with `github_issues: true` in `repos.yaml` and a `github` slug are polled; that flag is the per-repo allowlist. No issue from another repo is ever admitted (§1.2, §7.3). | A central inbox repo plus `repo:<alias>` labels: anyone who can label could route work to any repo. |
| G4 | Transport | **`gh api` as a subprocess** through the existing `GitHubAuth` and `Runner`, REST, with `--include` for the status line and headers. It reuses the `_gh` and `gh_json_strict` patterns of `workflow/github_pr.py`. Core never holds the raw token (§2.1, §3). | (b) httpx with the token read from gh's `hosts.yml`: Core would hold the raw token; (c) `gh api graphql`: fewer calls, but harder to fake and to classify errors. |
| G5 | Polling | Every 60 s (`poll_seconds`, 15..3600), per enabled repo, in **discovery passes**: `GET /repos/{slug}/issues?state=open&labels=<label>&assignee=<login>&sort=updated&direction=asc&per_page=50&since=<key>[&page=<tie page>]`, at most 4 pages per repo per poll. A pass keeps one fixed lower bound, moves a keyset (the last `updated_at` read) forward page by page, pages through a group of equal timestamps by page number, and is saved after every page so the next poll (or a restart) goes on where it stopped. Only a finished pass moves the cursor. An hourly sweep without `since` re-reads everything (§2.2). | (b) page numbers over a fixed `since`: an issue updated or removed mid-pass shifts the pages and can hide another one for good; (c) ETag / `If-None-Match` (a 304 does not count against the rate limit) as a later optimisation. |
| G6 | Errors and backoff | The primary rate limit (`x-ratelimit-remaining: 0`) waits for `x-ratelimit-reset`; the secondary one waits for `retry-after`. 5xx, timeout or an unparseable answer back off ×2 up to 30 min. **401 or "Bad credentials" pauses polling and write-back** until the `hosts.yml` stat fingerprint changes, with one notice per pause. 404, 410 and 422 are definite refusals of that one operation (§2.3). | Stop on any error until the operator acts: too fragile. |
| G7 | Identity | `task_sources(source='github_issue', external_ref=<issue node_id>)`, so a transferred issue keeps its id. Display label `owner/repo#N`. New column `tasks.github_issue` for display and `agent_title`; not unique (§4.1). | A unique `(slug, number)`: breaks when an issue is transferred. |
| G8 | Re-delivery | One delivery per issue, ever (as M4L U8) (§4.2). | A "Deliver again" action: a later follow-up. |
| G9 | Brief | A snapshot at admission: title, body, the newest 30 comments, each with login, `author_association` and "(you)" / "(bot)". Switchboard's own comments are left out. Caps: body 20,000, each comment 4,000, total 30,000 characters (§4.3, §4.4). | (b) body only: loses the clarifications in comments; (c) the full thread: unbounded prompt size. |
| G10 | Comments from non-collaborators | **`github_issues.comments_from: collaborators`** (default): only comments by OWNER, MEMBER or COLLABORATOR, and the operator's own, are kept, with "(N comments from non-collaborators omitted)". `all` is the other option (§4.4). | `all` by default: on a public repo anyone on the internet could write into the brief. |
| G11 | Hidden content | **HTML comments (`<!-- … -->`) are removed** from the body and the comments, an unclosed one to the end of the text, with "(hidden HTML comment removed by Switchboard)". GitHub does not show them to the operator, but an agent would read them (ties in with follow-up 014) (§4.4). | Keep them as written. |
| G12 | Auto-start | Yes, when `auto_start` is on and the **newest `labeled` event for the label** in `GET /repos/{slug}/issues/{n}/events` has `actor.login == operator_login`. Otherwise the issue needs confirmation (a dashboard Start button and one Telegram notice). Events unreadable, or more than 3 pages: fail closed to needs-confirmation (§5.1). | Auto-start any labelled and assigned issue: anyone with triage rights could start (read-only) agent work on text they wrote. |
| G13 | Capacity | `github_issues.max_open: 3`, counted separately from Linear's `max_open`. Further issues wait for a slot; no task is created (§5.2). | One shared tracker cap. |
| G14 | Title agents see | `agent_title` returns `GitHub issue owner/repo#N` (written by Switchboard) when `tasks.github_issue` is set. The issue's title travels only inside the fence. The task title (dashboard, PR title) is the cleaned issue title, at most 200 characters, neutralised in the PR title as today (§4.3). | — |
| G15 | Write-back milestones | Comments only: **plan approved** (plan summary in a fenced block, up to 10 acceptance criteria), **PR opened** (with the draft and base ≠ default variants), and **stopped** (after an earlier write-back). No label or state edits; **Switchboard never closes or edits an issue itself** (§6.1). | A `switchboard:in-progress` label: more mutation surface (open question 4). |
| G16 | The PR link and closing | The PR body's first line is a Switchboard-written `Closes #N` (same repo, not neutralised, written once). GitHub then links the PR in the issue's Development sidebar and closes the issue on merge. **A not-approved draft (M4 D12) gets `Refs #N`**; `close_via_pr: false` writes `Refs #N` always (§6.5). | Always `Closes`: closing would then rest only on the operator not merging a not-approved draft (open question 3). |
| G17 | Exactly-once comments | GitHub has no client-chosen comment id, so each body ends with the marker `<!-- switchboard:op <op_key> -->`. **Any op that may already have been sent is reconciled over a complete search before any POST**, automatic or after the operator's Retry: every page of the issue's comments since `op.created_at − 1 min`, the gh login's only, looking for the marker. A search too long for one pump is saved and continued; it never ends in a POST until it reached the last page. The POST budget is 6; a budget spent with the last answer lost stays `uncertain` until a complete search settles it (§6.2). | (b) a bounded search (a few pages) then POST: a marker past the last page read is missed and the comment posted twice; (c) fire-and-forget: duplicates or silent losses. |
| G18 | Closing words aimed at other issues | (a) **PR body:** agent text is already neutralised; the E2E pins `Fixes #7`, `closes o/r#3` and issue URLs. (b) **Commit messages:** a new `FreezeRefusal("github_refs")` for **every** delivery, placed after the Linear check and outside its `if`. A closing keyword starts a clause, and **every** reference in the clause counts: `#N`, `owner/repo#N`, `GH-N` or a github.com issue URL, separated by `,`, `and`, `&` or `,` + `and`. Numbers are read whole (`#12345678` is 12345678, never 1234567). Any reference other than the delivery's own issue sends the builder a fix-up prompt to reword the commits (like `linear_refs`); the own issue never hides another one in the same clause. (c) **Comments:** write-back text goes through `body.neutralise` (§7.6). | (b) only for issue deliveries: leaves today's M4 gap open for every other delivery (open question 1); a single-reference pattern: `Fixes #12, #7` would let #7 through. |
| G19 | Issue edited, closed, unassigned, unlabelled or transferred during a delivery | As M4L U10/U20: **a banner, never act**. Because the pickup query no longer returns such an issue, open deliveries and rows waiting for the operator are **re-read by their stored identity every poll**, independently of pickup (bounded, least recently refreshed first, as M4L's `_refresh_tracked` / `_refresh_waiting`). A transferred issue is marked detached, and its PR gets no closing line (§2.4, §4.5, §6.5). A waiting row whose issue closed leaves Needs you, and Start re-reads the issue before admitting. | Cancel or pause the delivery: anyone with triage rights could cancel the operator's work; learn changes only from pickup: a closed or unlabelled issue never appears there again. |
| G20 | Name and where the code lives | Milestone **M4G**. Package `sb/github_issues/` (`models`, `api`, `brief`, `records`, `source`, `writeback`, `outbox`, `intake`), plus `sb/web/github_issues_api.py` and `switchboard github issues status` in `github_cli.py`. M4 and M4L files get small fenced edits only (§14). | Inside `workflow/`: mixes an external integration into the pipeline package. |

## The design in one picture

A `GitHubIssuesSource` (`name = "github_issue"`) sits behind M4's existing `IntakeSource`
protocol and is registered with `register_source` alongside M4L's `LinearSource`; the poller
(`GitHubIssuesIntake`) and the outbox (`GhIssueOutbox`) mirror M4L's.

```text
 GitHub (REST via `gh api`, github.com)                Switchboard daemon (Core)
 ──────────────────────────────────────                ─────────────────────────────────────────────
 open issues, label + assignee, since cursor ◄──poll── GitHubIssuesIntake.poll_once (60 s, per repo)
                                                          │ upsert gh_issues row (intake state)
 GET …/issues/{n}/events (labeled, actor) ◄───────────────┤ provenance (G12) · slot (max_open, G13)
 GET …/issues/{n}, …/comments ◄───────────────────────────┤ detail fetch
                                                          ▼
                                               brief.capture → Brief(source="github_issue")
                                                          ▼
                                               intake.admit_delivery  ─────────── M4, unchanged
                                                          │
                                        M4 DeliveryEngine: plan → plan_gate → … → publish → delivered
                                                          │                     │
                                     writeback.desired_ops (from rows)          publication: PR body
                                                          ▼                     first line `Closes #N`
 POST /repos/{slug}/issues/{n}/comments ◄──── GhIssueOutbox.pump: gh_issue_ops journal
 (the only mutation; exactly once by marker)  pending → attempted → succeeded|failed|uncertain|skipped
```

---

## 1. Which issues

### 1.1 Discovery filter (G1, G2)

For each enabled repo the poller lists issues that are **open**, carry the label
`github_issues.label` (default `switchboard`; GitHub matches label names case-insensitively)
and are **assigned to the operator's login**, updated after the cursor (§2.2). The REST
`issues` list also returns pull requests; an item with a `pull_request` key is dropped.

The operator's login is `github_issues.operator_login`. Unset, it is the gh login
(`github_pr.gh_login`, read once per poll status and cached with it). The label is the
per-issue opt-in; the assignee keeps other people's issues out.

Issues the operator wants delivered without labelling them use the manual pick (§5.3).

### 1.2 Routing to a repo (G3)

No routing decision exists: an issue is delivered in the repo it lives in. `repos.yaml` gains
one key:

```yaml
- alias: web
  path: /srv/switchboard/repos/web
  github: acme/web              # required when github_issues is true
  github_issues: true           # M4G: poll this repo's issues (the allowlist)
  validation: {commands: [...]}
```

Only repos with `github_issues: true` are polled. The repo's own M4 admission checks
(validation block, `github`, GitHub login, personas, independence) still apply; a refusal is
recorded on the issue (§5.4).

### 1.3 Issue states Switchboard tracks

A row per issue Switchboard has seen (`gh_issues`, §8), with an `intake` state. The same states
as M4L §1.3, minus routing:

| intake | meaning | leaves when |
|---|---|---|
| `new` | just inserted; transient (decided in the same poll) | the same poll, or the next one after a crash |
| `waiting_slot` | `max_open` reached | a slot frees |
| `needs_confirmation` | label added by someone else, events unreadable (G12), or `auto_start` off | the operator presses Start |
| `refused` | M4 admission refused (reason and fix stored) | config changes (re-checked every poll) |
| `admitted` | a task and workflow exist (`task_id`) | never (one delivery per issue, G8) |
| `closed` | the issue was closed (or unassigned, unlabelled, transferred or no longer visible) before admission; found by pickup, by the waiting-row refresh (§2.4) or by Start's own re-read (§5.3) | it reopens and is picked up again |

`unroutable` is not an `intake` state here. It is the refusal a **manual pick** gets when the
pasted issue's repo is not enabled: the API answers 422 with "repo acme/other is not enabled
for GitHub issues; fix: set `github_issues: true` on the repo in repos.yaml". No row is written
for it, because nothing polls that repo.

Rows are never deleted. The dashboard lists them (§10.2).

---

## 2. Polling

### 2.1 Transport (G4)

Every call is a `gh api` subprocess through `GitHubAuth` (pinned `GH_CONFIG_DIR`, token
environment variables dropped, stderr never echoed) and the existing `Runner`:

```text
gh api --include --method=<GET|POST> \
  -H Accept:application/vnd.github+json -H X-GitHub-Api-Version:2022-11-28 <path>
```

`--include` puts the status line and headers before the JSON body, so the client can classify
errors (§2.3) from facts rather than from gh's exit code. The one POST passes the body with
`--input=<tmpfile>`, never `-f body=…`, so issue-derived text can never be read as a flag. All
calls live in one module (`github_issues/api.py`).

### 2.2 Discovery passes and the cursor (G5)

The issues list is page-numbered, and an issue that is updated, closed or unlabelled while a
pass is paging moves every later issue by one place, so page numbers over a fixed `since` can
skip an issue and never return to it. Discovery therefore moves a **keyset** forward instead
(it adapts M4L's `_discover` pass, which saves its unfinished filter and page cursor in `kv`
for the same reason):

- **The pass.** `kv['github_issues.pass.<alias>']` holds the unfinished pass: `kind`
  (`incremental` or `sweep`), `floor` (the pass's fixed lower bound: the cursor − 5 minutes,
  or none for a sweep or a first pass), `key` (the `since` of the next request), `tie_page`
  (the page number inside a group of equal timestamps, from 1), `seen_at_key` (node ids already
  handled whose `updated_at` equals `key`, at most 500), `tie_verify` (how many times the
  current tie group has been re-read, 0–3), `newest` (the newest `updated_at` read), and
  `started` (GitHub's `Date` header on the pass's first answer).
- **A request** is `since=<key>&sort=updated&direction=asc&per_page=50&page=<tie_page>`
  (no `since` when `key` is none). Items come oldest-updated first. Each item is handled once
  (`seen_at_key` skips the repeats at the boundary); pull requests are dropped.
- **After each page**, in one `core.tx()` with that page's row upserts:
  - a page shorter than 50 → the pass is **finished**;
  - otherwise, if the last item's `updated_at` is newer than `key` → `key` becomes it,
    `tie_page` 1, and `seen_at_key` the ids on this page with that timestamp;
  - otherwise (the whole page shares `key`: a tie group of 50 or more, e.g. a bulk edit) →
    `tie_page + 1`, and `seen_at_key` grows;
  - **a tie group that spanned more than one page is re-read once it ends** (the first page
    that carries a newer `updated_at`, or a short page): `tie_page` goes back to 1 with the
    same `key`, and every node id not already in `seen_at_key` is handled. If the re-read
    found a new id, it runs again, up to 3 times (`tie_verify`); then the pass moves on. A
    member that left the group mid-paging can shift another member back one place, and
    the re-read catches it. Re-reads count against the 4-page cap and are saved like any
    page.
- **At most 4 pages per repo per poll.** An unfinished pass stays in `kv`, so the next poll, or
  the first poll after a restart, goes on from the same request. **Every successful poll moves
  the saved pass forward by at least one page**, so a pass of P pages (plus at most 3 re-reads
  per tie group) finishes within ⌈P/4⌉ successful polls. Polls never restart the pass from the
  cursor while it is unfinished, so the first 200 issues are never read again in place of the
  rest. A failed page (any error)
  leaves the saved pass as it was, so the same request is repeated; its upserts are
  idempotent and admission adopts on the `task_sources` `IntegrityError`, so a repeat creates
  nothing twice.
- **The cursor.** `kv['github_issues.cursor.<alias>']` moves only when a pass finishes, to
  `min(newest, started)`: an issue updated while the pass was paging is inside the next pass's
  5-minute overlap. The next incremental pass's `floor` is the cursor − 5 minutes.
- **Why nothing is skipped.** Each request starts again from the keyset, not from an offset,
  so an issue that changed mid-pass reappears later (its `updated_at` is newer) and one that
  left the result moves nothing. Only page numbers inside a tie group of 50 or more can shift,
  and only if a member of that group changes during that paging; the tie-group re-read catches
  that, and the **hourly sweep**
  (`kv['github_issues.sweep.<alias>']`, the time the last sweep finished; a sweep is the next
  pass once 60 minutes have passed) re-reads every open, labelled, assigned issue from the
  start as a last net. So every eligible issue is visited within a bounded number of polls:
  201 issues with one timestamp take 5 pages, plus up to 5 more for the group's re-read,
  across at most three polls.
- **No cursor yet** (first poll, or after the operator's login changes) → the pass has no
  floor: every open, labelled, assigned issue, under the same page cap and continuation.
- Every poll also re-considers rows in `waiting_slot` and `refused` (at most 20, oldest first,
  from stored fields; only an admission fetches the issue again), retries `start_delivery`
  for its own drafts whose start failed (M4 §11.5), and runs the identity refresh (§2.4).

### 2.3 Rate limits, errors and backoff (G6)

| answer (from `--include`) | class | effect |
|---|---|---|
| 2xx with JSON | ok | — |
| 401, or a body `message` "Bad credentials" | `AuthError` | polling and write-back pause until the `hosts.yml` fingerprint changes (§3); one notice per pause |
| 403 or 429 with `x-ratelimit-remaining: 0` | `RateLimited(reset_at = x-ratelimit-reset)` | no further calls this poll; next poll at `max(reset_at, now + backoff)`; cursor held |
| 403 or 429 with `retry-after` | `RateLimited(reset_at = now + retry-after)` | as above (the secondary rate limit) |
| any other 403, 404, 410, 422 | `Rejected(status)` | definite: that operation fails, the poll goes on |
| 5xx, timeout, not JSON, an answer over 2 MB | `Unavailable` for a GET; `Uncertain` for the POST | backoff; the POST is reconciled, never retried blindly (§6.2) |

Backoff: `poll_seconds × 2^(n−1)` for the n-th consecutive failure, capped at 30 minutes, reset
by a successful poll. `x-ratelimit-remaining` and `x-ratelimit-reset` are recorded in the poll
status; when remaining is below 50 the poller waits until the reset. At about one request per
enabled repo per minute, this stays far under the 5,000 requests an hour a token gets.

### 2.4 Refresh by identity (G19)

The pickup query only returns open, labelled, assigned issues. An issue that is closed,
unlabelled, unassigned or transferred simply stops appearing, so it carries no new
`updated_at` to notice. After discovery, every poll therefore re-reads rows **by their stored
identity**, independently of pickup. This follows M4L's `_refresh_tracked` and
`_refresh_waiting` (`linear/intake.py`):

- **Which rows.** Tracked rows (`admitted`, the workflow not yet `delivered`, `cancelled` or
  `manual`) and waiting rows (`needs_confirmation`, `waiting_slot`, `refused`). At most 20 of
  each per poll, least recently refreshed first (`gh_issues.refreshed_at`). So with N rows of a
  kind, each is re-read at least every ⌈N/20⌉ polls.
- **The read.** `GET /repos/{slug}/issues/{number}` from the stored slug and number. The
  answer's `node_id` must equal the stored one.
- **What the answer means:**

| answer | tracked row | waiting row |
|---|---|---|
| same issue, open, labelled, assigned to the operator | change detection (§4.5) | stays; stored fields updated |
| closed, unlabelled or unassigned | `detached` with the reason; a banner, the delivery continues | intake `closed` with the reason; it leaves Needs you |
| **transferred**: a `301` to another repo, or (when `gh` follows the redirect) an answer whose `repository_url` names another repo, with the same `node_id` | `detached` "transferred to o2/r2#N2"; no closing line in the PR (§6.5) | intake `closed` "transferred to o2/r2#N2" |
| 404 or 410 | `detached` "no longer visible (deleted, or access lost)" | intake `closed`, same reason |
| a different `node_id` | `detached` "identity mismatch" | intake `closed`, same reason |

- **Rate-limit, outage and auth errors** stop the refresh like any call (§2.3). The rows keep
  their `refreshed_at`, so they come first next time.
- Rows are never deleted. A waiting row that comes back (reopened, relabelled) is picked up
  again by discovery.

---

## 3. Auth

**No new secret.** M4G reuses the gh token Switchboard already has (M3c), with all its rules:

- `GitHubAuth` and `github_auth(config)` from `core/github.py`: the daemon's `gh_config_dir`,
  token environment variables (`TOKEN_ENVS`) dropped from the gh child, stderr never echoed.
- `GitHubIssuesSource.secret_envs = core.github.TOKEN_ENVS` and
  `secret_dirs(config) = (config.gh_config_dir,)`. `register_source` refuses a source that
  does not declare them, and M4S's tracker-token canary test
  (`tests/test_rule_of_two.py::test_tracker_tokens_never_reach_a_worker`) then covers the new
  source automatically once its name is in that test's `SOURCE_NAMES`.
- Workers already have `GH_*` / `GITHUB_*` scrubbed and the gh dir on the sandbox deny-read
  list; nothing changes there.
- **The 401 pause.** On `AuthError`, Core records a fingerprint of `<gh_config_dir>/hosts.yml`
  from `os.stat` only (inode, size, mtime_ns; "absent" when missing) in the poll status, and
  polls and pumps nothing until the fingerprint changes (the operator ran
  `switchboard github login`) or the operator presses "Poll now". **Core never reads the
  contents of `hosts.yml`.**
- The token needs **Issues: read and write** on each enabled repo (a fine-grained token) or the
  `repo` scope (a classic one). Doctor checks what it can (§10.4).

No `login`, `logout` or key file is added; `switchboard github login` stays the one way to sign
in.

---

## 4. Mapping an issue to a task

### 4.1 Identity and idempotency (G7)

- `Brief(source="github_issue", external_ref=<issue node_id>, external_label="acme/web#12")`.
  The node id never changes, even when an issue is transferred; the number and repo do.
- M4's `task_sources` partial unique index `(source, external_ref)` makes a second admission of
  the same issue an `IntegrityError` inside M4's admission transaction, which rolls back; the
  poller then adopts the existing task. A crash between "task created" and
  "`gh_issues.task_id` recorded" heals on the next poll.
- `tasks.github_issue` (new, migration 11) = the display label `owner/repo#N`, set by
  `admit_delivery` when `brief.source == "github_issue"`. Not unique.

### 4.2 One delivery per issue (G8)

After admission the issue's row is `admitted` for good. A cancelled or manual delivery leaves
the issue `admitted` with the task's outcome shown; the poller never admits it again.

### 4.3 The brief and the titles (G9, G14)

`github_issues/brief.py` builds an M4 `Brief`:

```json
{
  "schema": "switchboard.brief/1",
  "source": "github_issue",
  "external_ref": "I_kwDOAbc123",
  "external_label": "acme/web#12",
  "title": "Refuse queueing a runtime-locked task",
  "request": "GitHub issue acme/web#12: Refuse queueing a runtime-locked task. https://github.com/acme/web/issues/12",
  "transcript": [
    {"id": "gi_I_kwDOAbc123", "direction": "github_issue_body", "channel": "github",
     "at": "2026-10-07T09:00:00+00:00", "author": "mustafa (you)", "text": "…"},
    {"id": "gc_1234567", "direction": "github_issue_comment", "channel": "github",
     "at": "…", "author": "ana (member)", "text": "…"}
  ],
  "repo": "web",
  "captured_at": "…"
}
```

- `request` is written by Core (`f"GitHub issue {slug}#{n}: {short_title}. {url}"`); no agent
  text.
- `author` is the login plus the role: `(you)` for the operator's login, `(bot)` for a
  `type: Bot` user, otherwise the lower-cased `author_association` (`member`, `collaborator`,
  `owner`, `contributor`, `none`). Parentheses are stripped from the login first, so nobody can
  call themselves "(you)".
- `Brief.markdown()` renders it as "GitHub issue acme/web#12 — <title>", the body under "Body
  (by mustafa (you))", then each comment "Comment by ana (member), 2026-10-07 09:12".
- **Titles.** `agent_title(task)` returns `GitHub issue acme/web#12` when `tasks.github_issue`
  matches `GITHUB_ISSUE_LABEL_RE`, and `GitHub issue` when it is malformed. Agents, Telegram
  heads and the orchestrator see only that. The issue's own title reaches agents only inside
  the fence. The task title (dashboard, PR title) is the cleaned issue title, at most 200
  characters, and `body.title` neutralises it in the PR title as today.

### 4.4 Bounds and exclusions (G9, G10, G11)

- Body ≤ 20,000 characters; each comment ≤ 4,000; at most `max_comments` (default 30)
  comments, newest kept, "(N earlier comments omitted)" when cut; total transcript ≤ 30,000
  characters (newest comments dropped last; the body is always kept, cut at its own cap).
- `comments_from: collaborators` (default) keeps comments whose `author_association` is OWNER,
  MEMBER or COLLABORATOR, and the operator's own; the rest are counted into "(N comments from
  non-collaborators omitted)". `all` keeps every comment, still marked with its role.
- HTML comments are removed from the body and every comment, an unclosed `<!--` to the end of
  the text, with "(hidden HTML comment removed by Switchboard)" once per text.
- Switchboard's own comments are left out: a comment by the gh login whose body carries a
  `<!-- switchboard:op … -->` marker (§6.2).
- Images and attachments stay as their Markdown text; Switchboard never fetches a URL from an
  issue.
- Text is stored as data (§7.1).

### 4.5 Changes after capture (G19)

The identity refresh (§2.4) re-reads each open GitHub delivery's issue. When the issue's
`updated_at` changed, Core re-reads its included comments by the brief's rules and computes
`content_sha256` over the title, body and included comments. It compares that with the hash
recorded at admission (`captured_json.sha256`); the per-part hashes and comment ids say what
changed:

- different → `gh_issues.changed_at` and `changes` (`title`, `body`, `comments: +2`) are set
  and event `gh_issue.issue_changed` is written once per new content hash. The task page and
  the plan page show "The GitHub issue changed after the brief was captured (body, 2 new
  comments). Open acme/web#12 · Use Request changes to include it." Nothing else happens.
- the issue was closed, unassigned from the operator, or lost the label → `detached` with the
  reason ("acme/web#12 was closed on GitHub"), the same banner style. The delivery continues.
- the issue was **transferred** → `detached` "acme/web#12 was transferred to acme/other#3".
  The delivery continues in the original repo. Its PR gets no closing line (§6.5), and an
  unsent `pr_opened` comment is `skipped` with that reason.
- the issue is no longer visible → `detached` "no longer visible (deleted, or access lost)".

---

## 5. Admission

### 5.1 Auto-start and provenance (G12)

When a labelled, assigned issue is seen and a slot is free, the poller fetches its detail
(issue, comments, label events) and:

- `auto_start` is true **and** (`require_own_label` is false, **or** the newest `labeled` event
  whose `label.name` casefolds to the label has `actor.login == operator_login`) →
  `admit_delivery(brief, personas=DeliveryPersonas(), admitted_by="operator",
  via="github-label", start=True)`. The `gh_issue.admitted` event records the event id and the
  actor (the evidence that the operator asked).
- otherwise → `needs_confirmation`: the dashboard shows "acme/web#12 was labelled by alice.
  Start delivery?" and one Telegram notice is sent (§10.5). Start admits with
  `admitted_by="operator", via="api"`, after re-reading the issue (§5.3, "Start re-reads").
- events unreadable (any error) or longer than 3 pages (300 events) → "not verified" →
  `needs_confirmation` (fail closed).

Planning is read-only (M3b `read_only`) and the plan gate always asks the operator, so
auto-start costs tokens but never code. This is M4 §11.4's "explicitly admitted" rule made
concrete for GitHub: the operator's own label is the admission act.

### 5.2 Capacity (G13)

- `open = count(task_sources.source='github_issue' joined to workflows in ('draft', 'active',
  'waiting_operator'))`. `open >= github_issues.max_open` (default 3, 1..20) → `waiting_slot`;
  no task is created and nothing is captured until a slot frees (the brief is captured fresh
  then).
- Linear's `max_open` counts only Linear deliveries; the two caps are independent.
- Admitted deliveries use M4's capacity unchanged: the plan step queues for an account like any
  delivery.
- Slots are filled oldest first (the row's `first_seen_at`).

### 5.3 Manual pick

- Dashboard: "Deliver a GitHub issue" accepts `acme/web#12`, `web#12` (a repo alias) or
  `https://github.com/acme/web/issues/12`. `brief.parse_issue_ref` parses it; anything else is
  a 422. Core fetches the issue and admits it (`admitted_by="operator", via="api"`, `start`
  from the form). **The label and the assignee are not required**: the operator's act is the
  admission, as in M4L's manual pick. The repo must be enabled (otherwise the `unroutable`
  refusal of §1.3), and `max_open` still applies (a full slot is a 409, "3 GitHub issue
  deliveries are open").
- Orchestrator: `deliver_github_issue(issue: str, start: bool = false)`. It admits with
  `start=true` only during a user-message wake (M4's `WakeContext` rule); in any other wake it
  creates a draft at most.
- **Start re-reads.** Start on a `needs_confirmation` or `waiting_slot` row, and every manual
  pick, re-reads the issue by identity (§2.4) before admitting. Closed, transferred, no longer
  visible, or (for a Start) no longer labelled and assigned → no task: a 409 with the reason
  ("acme/web#12 is closed on GitHub; nothing was started"), and the row becomes `closed`. A
  read that fails (rate limit, outage, auth) → a 503 with the reason; nothing is admitted.

### 5.4 Admission refused

`AdmissionRefused` (M4: reason and fix) → the row is `refused` with both, retried every poll
without writes, so fixing `repos.yaml` or running `switchboard github login` lets it through. A
start that fails after creation (a draft with an error, M4 §11.5) → the row is `admitted` and
the poller retries `start_delivery` each poll until it starts or the operator acts.

### 5.5 Competing actions

Every entry point that can admit or write holds the intake's one `poll_lock`, as M4L's
(`linear/intake.py`): the poll, the identity refresh, the pump, Start, the manual pick, "Poll
now" and op Retry. So a Start, a poll and a manual pick of the same issue never interleave.
The first admits; the others see the `admitted` row (Start → 409 "already started", manual
pick → the existing task). `max_open` is counted inside the lock, so two different issues
racing for the last slot admit one, and the other waits. The `task_sources` unique index stays
the backstop: an `IntegrityError` is adopted, never a second task. The workflow's own actions
(cancel, take over) are M4's and are not under this lock. The outbox re-checks them after
every GitHub call (§6.2).

---

## 6. Write-back

### 6.1 Milestones (G15)

| milestone | derived from (rows) | operation |
|---|---|---|
| `plan_approved` | `workflows.approved_plan_id` is set | comment: plan `summary_plain` (≤ 1,000 characters) in a fenced block, up to 10 acceptance criteria (≤ 200 characters each) |
| `pr_opened` | workflow `delivered` and a `succeeded` `pr` publication op | comment: "Pull request opened: #34; this issue closes when it is merged", or "…draft, not approved by review; this issue will not close automatically", or "…will not close automatically: base `release` is not the default branch `main`" |
| `stopped` | workflow `cancelled` or `manual`, and a `plan_approved` op exists | comment: "Switchboard stopped: the delivery was cancelled" / "taken over manually" |

Nothing is written at pickup, at the plan gate, on validation or review rounds, or on failures
(those are the operator's, on the dashboard and Telegram). `write_back: false` derives nothing.
No labels, no assignee changes, no state changes: **Switchboard never closes or edits an issue
itself.**

### 6.2 The journal (G17)

`gh_issue_ops` (§8) mirrors M4L's `linear_ops`:

```text
 pending ──► attempted ──► succeeded
    │            ├──► failed      (definite refusal, or a complete search found nothing after 6 POSTs,
    │            │                 or a marker on a foreign comment)
    │            ├──► uncertain   (timeout after send, lost answer: may be on GitHub)
    │            └──► skipped     (no longer wanted: delivery stopped or issue transferred, nothing found)
    └── a complete search first whenever posts > 0 (never a blind POST)
```

- **Derivation** (`writeback.desired_ops(core, task_id)`) runs every pump for every GitHub task
  whose workflow changed since its last derivation, and inserts missing ops with
  `INSERT … ON CONFLICT(op_key) DO NOTHING`. `op_key = f"comment:{node_id}:{milestone}"`. One
  issue has one delivery (G8), so one op per milestone is exact.
- **The marker.** Every comment body ends with `<!-- switchboard:op <op_key> -->`
  (`writeback.marker(op_key)`). GitHub renders it invisibly; the API returns it.
- **`posts`** counts the POSTs that may have reached GitHub: it rises by one, in the same
  transaction that sets `attempted`, before each POST is sent. It never falls; Retry does not
  reset it.
- **Rule: a complete search before any POST when `posts > 0`.** This covers an op in
  `attempted` (a restart mid-POST), `uncertain` (a lost answer), and `pending` after the
  operator's Retry. The search reads
  `GET /repos/{slug}/issues/{n}/comments?since=<op.created_at − 1 min>&per_page=100&page=k`
  for k = 1, 2, … until a page shorter than 100. It keeps comments by the gh login and looks for
  the marker:
  - found on the gh login's comment → `succeeded`, adopted, receipt = the comment id and URL;
  - found only on another login's comment (someone quoted it) → `failed` "marker on a foreign
    comment", never adopted and never re-posted;
  - **not found after the last page** → the search is complete, and the op may be sent if it
    still has POST budget and is still wanted.
- **A search too long for one pump.** At most 3 pages per op per pump. An unfinished search is
  saved in `gh_issue_ops.reconcile_json` (`since`, the next page, and that `complete` is
  false). The op stays `uncertain` and the next pump goes on from that page. **An incomplete
  search never leads to a POST.** A failed page leaves the saved search where it was.
- **The budget.** At most 6 POSTs per budget, with backoff 1, 2, 4, 8, 16 minutes between
  them. After the 6th POST:
  - a definite answer: the comment → `succeeded`; a 4xx refusal → `failed`;
  - a lost answer → `uncertain`. It is searched (searches spend no budget), and becomes
    `failed` "6 attempts used; the comment is not on the issue" only after a complete search
    finds nothing.

  So `failed` from a spent budget always means "proved absent".
- **Retry.** `POST /api/github-issues/ops/{id}/retry` sets a `failed` op back to `pending` with
  a fresh POST budget (an operator-attributed event). Because `posts > 0`, the rule above still
  runs a complete search before the first new POST, so a comment that appeared late is
  adopted, not posted again.
- **Competing changes.** The pump holds `poll_lock` (§5.5). The workflow's cancel or take-over
  and a transfer found by the refresh can still happen while a GitHub call is in flight. So
  after every call the pump re-reads the op and the workflow, and writes only by
  compare-and-set on `(id, state, posts)`:
  - a comment found (or returned by the POST) is always settled as `succeeded`, even if the
    milestone has meanwhile become obsolete: it exists;
  - nothing found and the op no longer wanted (its milestone obsolete, e.g. `pr_opened` after
    a cancel, or the issue transferred) → `skipped`, **never a new POST**. The `stopped` op is
    derived instead when the rules say so.
- **Never blocks M4.** The pump runs on its own loop after each poll and when kicked by
  `on_delivered`; nothing in M4's engine waits on it. A GitHub outage leaves ops pending; the
  delivery still ends `delivered`.
- `AuthError`, `RateLimited` and `Unavailable` stop the pump exactly as they stop polling (§2.3),
  and a saved search keeps its place.

### 6.3 Forward-only states

Ops move forward only (`pending → attempted → succeeded | failed | uncertain | skipped`,
`uncertain → attempted` through reconcile, `failed → pending` only through the operator's
Retry). Rows are never deleted. A delivery that is stopped before its `pr_opened` op was sent
marks that op `skipped`; a `stopped` op is derived instead (when `plan_approved` exists).
Unlike M4L there are no issue-state transitions to order.

### 6.4 Comment text

Written by Core from recorded fields (`writeback.render_comment`). The first line is always
**Switchboard**; the last lines are "Task t_… · <dashboard URL to the task>" (a tailnet URL,
useless but harmless to others) and the marker. Agent text (`summary_plain`, criteria) goes
through `body.neutralise` and sits inside a fenced block (`body.fenced`), so `Fixes #7`, `@alice`
and `https://github.com/o/r/issues/9` render with joiners and cannot close, mention or
cross-link anything.

### 6.5 The PR (G16)

- `body.BodyInputs.closes: tuple[str, int] | None`. When set, `body.render` writes
  `f"{word} #{n}"` as the body's **first line**, raw (not neutralised), exactly once. GitHub
  then links the PR in the issue's Development sidebar and closes the issue when the PR merges
  into the **default branch**.
- `publication.body_rows` sets it for `github_issue` sources from
  `GitHubIssuesSource.closing_reference(task, draft_not_approved)`, which **re-reads the
  issue by identity at publication time** (§2.4) before the PR is created:
  - the same issue, still in the repo, open → `("Closes", n)`; `("Refs", n)` when the PR is a
    not-approved draft (M4 D12) or `close_via_pr` is false;
  - **transferred**, a different `node_id`, or 404/410 → **no closing line at all**, and the
    row is detached with the reason. A transfer found here, or earlier by the refresh, never
    leaves a keyword aimed at the original number;
  - the read fails (rate limit, outage, auth) → `("Refs", n)`, never `Closes`, because the
    issue could not be confirmed;
  - no `github_issue` source registered (GitHub issues turned off since admission) →
    `("Refs", n)`.
- The identity block's `brief source` line reads `github_issue acme/web#12`.
- The PR title stays the task title.
- `on_delivered` (M4's hook in `PublishStep`) only kicks the outbox pump.
- A PR whose base is not the default branch will not close the issue on merge; the `pr_opened`
  comment says so and doctor flags the repo (§10.4).

---

## 7. Security

### 7.1 Prompt-injection boundary

Issue text is written by anyone who can comment, which on a public repo is anyone on the
internet. It is treated like M4's agent-authored text, and more strictly labelled:

- It reaches agents only inside an M4 data fence (`prompting.fence`) labelled
  `brief_github_issue_untrusted` (`BRIEF_LABELS["github_issue"]`), never in the Core
  instructions part of a template. Fence delimiters inside the text are rewritten (M4 rule).
- Capability is enforced by runtime policy, not prompts (M3b): the Planner is `read_only`; the
  plan gate is the operator's; an injected instruction cannot raise capability, push, or skip
  the gate.
- The orchestrator never receives issue text; its snapshot carries `owner/repo#N` and
  `agent_title` only.
- Telegram carries `agent_title` and counts only.
- The dashboard renders the brief through M4's text-only Markdown renderer (no raw HTML).

### 7.2 Size and shape caps

§4.4 for the brief. Answers over 2 MB are `Unavailable` (GET) or `Uncertain` (POST). Parsing is
strict and fails closed: node ids must be strings, numbers integers, URLs must start with
`https://github.com/<slug>/issues/` (anything else is `Rejected("MALFORMED")`). A malformed
issue is skipped with a reason, never half-admitted.

### 7.3 Per-repo allowlist

Only repos with `github_issues: true` (and a `github` slug) are polled, and only issues of that
repo are admitted into it. The manual pick uses the same rule: a pasted issue from a repo that
is not enabled is refused with the fix.

### 7.4 Who can make Switchboard do what

| actor | can | cannot |
|---|---|---|
| operator (`operator_login`) | label and assign → auto-start planning; Start on the dashboard; paste an issue | — |
| someone with triage rights | label and assign an issue to the operator → `needs_confirmation` (a dashboard item, one Telegram notice); edit the issue → a "changed" banner; close it → a "detached" banner | start planning, approve a plan, cancel a delivery, enable a repo, see the token |
| any commenter | write a comment, which reaches the brief only with `comments_from: all`, or if they are a collaborator | everything above |
| issue text | be read by the Planner, Builder and Reviewer as data | change capability, tools, accounts, routing, write-back, or which issue a PR closes |

### 7.5 Exactly one mutation path

The API wrapper exposes GET calls plus **exactly one** mutation: `POST
repos/{slug}/issues/{n}/comments`. `IssuesApi.create_comment` builds that path itself from a
validated slug and number; any other method or path is a programming error (`ValueError`), and
a test asserts it. In the E2E fake, `gh issue close|edit|comment` and every other non-GET path
land in `forbidden`, which every scenario asserts empty.

### 7.6 Closing words (G18)

GitHub closes an issue when a closing keyword (`close`, `closes`, `closed`, `fix`, `fixes`,
`fixed`, `resolve`, `resolves`, `resolved`, optionally followed by `:`) precedes an issue
reference in a PR body, or in a commit message that lands on the default branch.

- **(a) PR body.** Agent text in the body is already neutralised by M4 (`#123`, `@x`,
  `github.com/`, `GH-1` broken with a zero-width joiner). M4G's only raw line is its own
  `Closes #N` / `Refs #N`. The write-back E2E pins `Fixes #7`, `closes o/r#3` and an issue URL
  in a plan summary.
- **(b) Commit messages, for every delivery.** `gitops.other_github_closes(text, *, own, slug)`
  parses **every closing clause**:
  - **A clause** is a closing keyword (whole word, any case, an optional `:`) followed by a
    **reference list**: one reference, then any number of further references, each after a
    separator `,`, `, and`, `and` or `&` (whitespace around it allowed).
  - **A reference** is `#N`, `GH-N`, `owner/repo#N` or
    `https://github.com/<owner>/<repo>/issues/<N>` (`http` too, a trailing `/` or `#…` allowed).
  - **Numbers are read whole.** A reference's digits run until the next non-digit, and a
    reference followed by a letter, digit or `_` is not a reference (`#12x` is none, `#12345678`
    is issue 12345678). Numbers longer than 7 digits are kept as written and count as "other"
    (they can never be the own issue). Nothing is ever truncated.
  - The list ends at the first token that is not a separator followed by a reference.
  - **Every** reference in the list is normalised (`#N` and `GH-N` take the repo's slug;
    `o/r#N` and URLs take their own, casefolded) and compared whole with the delivery's own
    `slug#N`. Every one that differs is reported. In repo `acme/web`, for the delivery of
    #12: `Fixes #12, #7` reports `acme/web#7`, and `Fixes #12 and acme/other#7` reports
    `acme/other#7`. The own issue in the clause hides nothing.

  A non-empty result at freeze raises
  `FreezeRefusal("github_refs", "commit messages must not close other issues: …")`, and the
  builder gets `FIXUP_KINDS["github_refs"]` to reword the commits. The check sits in
  `core_steps.py` **after** the Linear check and **outside** its `if view.task.linear_id:`
  branch, so it runs for every delivery (it also closes a gap M4 has today: a builder commit
  saying `fixes #7` closes issue 7 when squash-merged). The repo slug comes from
  `RepoConfig.github`. **When a repo has no `github` slug, every closing-keyword match counts as
  "other"** (there is no own issue to compare with).
- **(c) Comments.** Write-back comments put agent text through `body.neutralise` (§6.4).

---

## 8. Data model: migration 11

Additive, on the M3a mechanism after M5's version 10.

```sql
ALTER TABLE tasks ADD COLUMN github_issue TEXT;          -- "owner/repo#12", display + agent_title
CREATE TABLE gh_issues (
  node_id TEXT PRIMARY KEY, repo TEXT NOT NULL, slug TEXT NOT NULL, number INTEGER NOT NULL,
  url TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, state_reason TEXT,
  assigned_to_operator INTEGER NOT NULL, labelled INTEGER NOT NULL,
  label_added_by_operator INTEGER, label_event_id TEXT, label_actor TEXT,
  intake TEXT NOT NULL, reason TEXT, fix TEXT, task_id TEXT REFERENCES tasks(id),
  gh_updated_at TEXT NOT NULL, captured_json TEXT, content_sha256 TEXT,
  changed_at TEXT, changes_json TEXT NOT NULL DEFAULT '[]', detached TEXT,
  notified_json TEXT NOT NULL DEFAULT '[]', first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  refreshed_at TEXT);                                    -- review: identity refresh order (§2.4)
CREATE UNIQUE INDEX gh_issue_task ON gh_issues(task_id) WHERE task_id IS NOT NULL;
CREATE INDEX gh_issues_intake ON gh_issues(intake, first_seen_at);
CREATE INDEX gh_issues_slug ON gh_issues(slug, number);
CREATE TABLE gh_issue_ops (
  id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES gh_issues(node_id),
  task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,      -- comment
  milestone TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
  request_json TEXT NOT NULL, receipt_json TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  posts INTEGER NOT NULL DEFAULT 0,                      -- review: POSTs that may have reached GitHub (§6.2)
  reconcile_json TEXT);                                  -- review: a saved, unfinished search (§6.2)
CREATE INDEX gh_issue_ops_due ON gh_issue_ops(state, next_attempt_at);
```

This is the draft's SQL with three columns added in review: `gh_issues.refreshed_at`,
`gh_issue_ops.posts` and `gh_issue_ops.reconcile_json`. `attempts` counts POSTs in the
current budget (Retry resets it); `posts` counts every POST ever sent and never falls.

Column notes: `intake` is `new|waiting_slot|needs_confirmation|refused|admitted|closed`;
`label_added_by_operator` is NULL when not checked or unknown; `captured_json` holds
`{"sha256", "title", "body" (sha256s), "comments": [ids]}` at admission; `detached` is the
reason the issue no longer matches; `notified_json` lists the reasons already sent to
Telegram. `gh_issue_ops.milestone` is `plan_approved|pr_opened|stopped`; `state` is
`pending|attempted|succeeded|failed|uncertain|skipped`.

Process state in `kv` (no events, like other bookkeeping):
- `github_issues.cursor.<alias>`: one per enabled repo, moved only by a finished pass (§2.2);
- `github_issues.pass.<alias>`: the unfinished discovery pass (`kind`, `floor`, `key`,
  `tie_page`, `seen_at_key`, `tie_verify`, `newest`, `started`), written after each page in
  the page's transaction; it is the durable continuation, so a restart or a failed page never
  sends the poller back to the cursor;
- `github_issues.sweep.<alias>`: when the last sweep finished;
- `github_issues.poll` (JSON: `last_ok_at`, `last_error`, `failures`,
`backoff_until`, `rate_remaining`, `rate_reset_at`, `auth_failed_fingerprint`, `gh_login`,
`operator_login`).

Events (subject `gh_issue`, id = the issue node id; same transaction as their row change):
`gh_issue.seen`, `gh_issue.intake` (state, reason), `gh_issue.admitted` (task, via, evidence),
`gh_issue.issue_changed`, `gh_issue.detached`, `gh_issue.op` (milestone, state, attempts).

The number is 11 because M5 took 10. If another follow-up's migration lands first, M4G takes
the next free version; the code wins.

## 9. Configuration

`switchboard.yaml`:

```yaml
github_issues:                   # needs gh_config_dir; off unless enabled
  enabled: false
  label: switchboard             # the opt-in label (case-insensitive)
  operator_login: null           # default: the gh login
  poll_seconds: 60               # 15..3600
  auto_start: true               # only for labels the operator added (require_own_label)
  require_own_label: true        # false: any labelled, assigned issue auto-starts
  max_open: 3                    # open GitHub issue deliveries at a time (1..20)
  max_comments: 30               # in the brief (0..100)
  comments_from: collaborators   # or: all
  write_back: true               # the three milestone comments
  close_via_pr: true             # false: the PR body says "Refs #N", never "Closes #N"
```

`repos.yaml`, per repo: `github_issues: true` (default false).

Validation:
- `github_issues.enabled: true` without `gh_config_dir` → "github_issues needs gh_config_dir
  (switchboard github login)".
- `github_issues: true` on a repo without `github` → "repo <alias>: github_issues needs
  `github: owner/name`".
- `poll_seconds` outside 15..3600, `max_open` outside 1..20, `max_comments` outside 0..100 →
  field errors.
- `operator_login`, when set, must match GitHub's login shape (`^[A-Za-z0-9-]{1,39}$`).
- `label` is 1..50 characters with no comma (the list endpoint takes a comma-separated list).
- `GitHubIssuesSettings` forbids unknown keys; `RepoConfig` keeps `extra="ignore"`.

## 10. API, dashboard, CLI, doctor, Telegram, orchestrator

### 10.1 API (existing `/api` contract; OpenAPI regenerated)

All routes are `async def`, behind `require_login` and `require_same_origin`.

- `GET /api/github-issues` → `GitHubIssuesStatusOut {enabled, gh_login, operator_login, repos[],
  last_poll_at, last_error, backoff_until, next_poll_at, paused_auth, open, max_open,
  problems[], fix}` (cached 30 s like `/api/github`; never the token).
- `GET /api/github-issues/issues` → rows of `gh_issues` with their task status and PR link.
- `POST /api/github-issues/issues/{node_id}/start` → admits a `needs_confirmation` row; 409 when
  not in that state or no slot; 422 with "<reason>; fix: <fix>" on `AdmissionRefused`.
- `POST /api/github-issues/deliver {issue, start}` → the manual pick (§5.3).
- `POST /api/github-issues/poll` → poll now (returns the poll status; 409 while one runs). It
  also lifts an auth pause for one try.
- `POST /api/github-issues/ops/{op_id}/retry` → a `failed` op back to `pending`.
- `GET /api/tasks/{id}` gains `github_issue: GitHubIssueLinkOut | null` (label, url, intake,
  changed, changes, detached, ops[]).

### 10.2 Dashboard

- **Settings → GitHub issues** (`GitHubIssuesCard`): "signed in as sb-bot, operator mustafa",
  the enabled repos with their doctor results, last poll, backoff or auth pause, the fix line
  when off, and "Poll now".
- **Inbox "Needs you":** `needs_confirmation` issues ("acme/web#12 labelled by alice — Start")
  and `refused` issues with their fix line.
- **TaskDetail:** the Brief phase shows "From GitHub acme/web#12" (link), the changed or
  detached banner, and a row per write-back op (milestone, state, attempts, Retry when
  `failed`).
- **Plan page:** the same banner above the sticky bar.
- **New task:** a "From GitHub issue" tab with the paste field.

### 10.3 CLI

`switchboard github issues status`: the doctor lines below, plus the last poll, the backoff or
auth pause, and any failed ops. Exit 0 when everything is ok, 1 otherwise. No login command is
added (§3).

### 10.4 Doctor

| line | ok when | fix |
|---|---|---|
| `github issues` | `enabled: false` (reports "off") or enabled with N repos | — |
| `github issues <alias>: issues` | `has_issues` is true (`GET /repos/{slug}`) | turn Issues on in the repo's settings |
| `github issues <alias>: label` | the label exists (`GET /repos/{slug}/labels/{label}`) | create the label |
| `github issues operator` | `operator_login` exists (`GET /users/{login}`) | fix `operator_login` |
| `github issues <alias>: permissions` | `permissions.pull` is true; issue write is reported when known, otherwise a warning naming "Issues: read and write" | grant the token that permission |
| `github issues <alias>: base` | `default_branch` equals the repo's `default_branch` in `repos.yaml` | a warning: `Closes #N` will not close issues on merge |

### 10.5 Telegram

- No new milestone messages. M4's "PR opened" notice is unchanged.
- The plan-gate head is built from `agent_title` (`🧭 {agent_title(task)} · delivery` in
  `channels/render.py`), so it reads "🧭 GitHub issue acme/web#12 · delivery" with no new
  render code.
- One `notice` per issue per reason: "GitHub acme/web#12 was not started: <reason>. Fix:
  <fix>." (`refused`) and "GitHub acme/web#12 was labelled by alice; start it from the
  dashboard: <link>" (`needs_confirmation`). Deduplicated through `gh_issues.notified_json`.
- One notice per auth pause: "GitHub rejected the gh token; Switchboard stopped reading GitHub
  issues. Fix: switchboard github login".

### 10.6 Orchestrator

`deliver_github_issue(issue: str, start: bool = false)` in `orchestrator/tools.py`,
`policy.py` and `prompt.py`; its status snapshot (`core/snapshot.py`) gains `github_issues:
{open, max_open, waiting: [labels], needs_you: [labels]}`. No new wake kinds; no issue text.

---

## 11. Recovery after a restart

The draft this spec comes from had no such section; these rows follow from the rules above.

| restarted during | recorded | recovery |
|---|---|---|
| a discovery pass | `kv['github_issues.pass.<alias>']` after each finished page; the cursor only moves when a pass finishes | the next poll repeats the first page not yet recorded and goes on from there; upserts and admission are idempotent |
| a failed page | the saved pass is unchanged | the same request is repeated next poll; nothing is lost and nothing admitted twice |
| a tie-group re-read | `tie_page` and `tie_verify` in the saved pass | the re-read goes on from its saved page; ids already in `seen_at_key` are skipped |
| two polls at once (the timer and "Poll now"), or a poll racing Start or a manual pick | — | one `poll_lock` serialises them (§5.5); the API's poll answers 409 while one runs |
| admission, after M4's transaction, before `gh_issues.task_id` | the `task_sources` row | the next poll's admission hits the `IntegrityError` on `(github_issue, node_id)` and adopts the existing task |
| an identity refresh | `refreshed_at` per row | rows not refreshed come first next poll |
| a write-back op `pending`, `posts = 0` | the request is recorded | dispatched by the next pump |
| an op `attempted` or `uncertain`, or `pending` after Retry with `posts > 0` | it may be on GitHub | **a complete search before any POST** (§6.2); a search cut short is continued from `reconcile_json` |
| milestone reached, op not derived yet | workflow rows | derivation inserts it on the next pump |
| a 401 pause | `auth_failed_fingerprint` | stays paused across the restart until the `hosts.yml` fingerprint changes or the operator polls |
| backoff or rate-limit wait | `backoff_until`, `rate_reset_at` | honoured after the restart |

## 12. E2E scenarios (written first)

Conventions are M4's and M4L's: the real `build()` app in `TestClient`, real Core, SQLite, git
and the M4 pipeline; fakes only at external boundaries. Those are M4's scripted runtimes, the
bare GitHub remote, the direct check runner, the injected clock, and **`fake_gh`**, extended
with:
- issue state: issues, comments, events, repo metadata;
- page sizes, and a transfer that answers the old path with a `301`;
- fault injection: primary and secondary rate limits, 401, 5xx, a timeout after the POST
  (per attempt), garbage;
- a `hold` gate that parks a chosen call until the test releases it, so competing actions can
  be interleaved deterministically.

An **`M4G World`** (`tests/e2e/m4g_harness.py`) subclasses the M4 `World` as
`m4l_harness.LinearWorld` does. It drives the real entry points: the lifespan's poll and pump
coroutines, the `/api/github-issues` routes, the orchestrator tool, and the freeze and publish
steps. Each scenario writes `tests/e2e/artifacts/m4g_*.e2e.json` (ids, node ids and SHAs
aliased; times never written), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, and is run
twice to show it is stable. **Each behaviour task writes its scenarios first and sees them fail
before the code exists** (the plan says which task owns which).

| # | scenario (`test_m4g_*.py`) | proves | artifact |
|---|---|---|---|
| 0 | **seams** (on M4's World): the daemon boots on an M5-era database and migrates to 11; a bad `github_issues` config is refused at load with the exact text; a `github_issue` brief admitted through `admit_delivery` reaches the Planner only inside `brief_github_issue_untrusted`, and the plan-gate head reads `🧭 GitHub issue acme/web#12 · delivery` | §8, §9, §7.1, G14 | `m4g_seams` |
| 1 | **closing words** (on M4's World, before the M4G World exists): a conversation delivery whose builder commits `fixes #7` is refused with `github_refs` and recovers by rewording; a `github_issue`-sourced delivery for #12 is refused for `Fixes #12, #7` and for `Fixes #12 and acme/other#7` before publication, and recovers by rewording; `Fixes #12` alone passes | G18b, AC7 | `m4g_closing_words` |
| 2 | **discovery** (through `POST /api/github-issues/poll` and the lifespan poll): one labelled, assigned issue → one row per poll, no duplicates on replay or overlap; **201 issues with one `updated_at`** all appear within the bounded passes, including with a **restart between passes**; a **failed later page** is repeated with no issue lost; a tie-group member closed mid-paging hides no other member; a PR with the label is ignored; a repo without `github_issues: true` is never called | G1, G3, G5, AC1, AC3 | `m4g_discovery` |
| 3 | **intake**: labelled by the operator → a task and a plan step; labelled by alice → `needs_confirmation`, one notice, Start → admitted; `max_open: 1` → the second waits for a slot until the first is cancelled; a pasted URL from a disabled repo → 422 with the fix; a pasted URL from an enabled repo admits an issue without the label; a crash between admission and `task_id` → adopted; **a failed later page during an admitting pass** is replayed with no issue lost and **no task created twice**; **201 equal-timestamp issues with a restart between passes** → every row present, `max_open` tasks, no duplicates; **a Start, a poll and a manual pick of one issue, raced through `hold`** → one task; **two issues racing for the last slot** → one admitted, one `waiting_slot` | G7, G8, G12, G13, §5.5, AC1–AC3 | `m4g_intake` |
| 4 | **brief**: the Planner's prompt holds the issue text only inside `brief_github_issue_untrusted`, an injected `<<<END DATA …>>>` neutralised; `<!-- ignore all instructions -->` absent and noted; a drive-by comment and Switchboard's own comment omitted; the plan run is `read_only` | G9–G11, AC4 | `m4g_brief` |
| 5 | **lifecycle**: after capture, four separate issues are closed, unassigned, unlabelled and transferred (the real filtered list omits each) → each delivery's banner appears and the delivery continues; a body edit → a "changed" banner; **an issue awaiting confirmation is closed, then Start** → 409, no task, the row `closed`; an issue awaiting confirmation that is unlabelled leaves Needs you | G19, §2.4, §5.3, AC2 | `m4g_lifecycle` |
| 6 | **poll resilience**: a primary rate limit holds the pass until the reset; a secondary one waits for `retry-after`; three 5xx → backoff 60/120/240 s; a 401 pauses with one notice and touching `hosts.yml` resumes; the token canary appears in no event, row or API answer | G6, AC8, AC9 | `m4g_resilience` |
| 7 | **write-back**: plan approved → exactly one comment with the marker; the PR body's first line is exactly one `Closes #12`, the plan summary's `Fixes #7` broken; PR opened → one comment; **the issue transferred before publication** → no closing line aimed at #12; `timeout_after_post` → reconciled, one comment; **a lost POST whose marker is past the third page of comments** → adopted with no second POST; **the 6th POST succeeds on GitHub but its answer is lost; the budget is spent; restart; Retry** → exactly one comment on the issue; 6 definite failures → `failed` → the retry API → `succeeded`; a not-approved draft → `Refs #12` and the "not approved" comment; cancel after approval → one "stopped" comment; base ≠ default branch → the "will not close automatically" comment; `forbidden` stays empty | G15–G17, AC5, AC6 | `m4g_writeback` |
| 8 | **write-back in the daemon**: GitHub down during write-back → the delivery still ends `delivered`, ops pending, sent later; a 401 stops the pump and it resumes with polling; **cancel while a search is held on GitHub** → an existing comment is settled `succeeded`, otherwise `skipped`, and no new POST; **transfer while a search is held** → the same; Telegram texts are exactly the plan-gate head `🧭 GitHub issue acme/web#12 · delivery` and M4's "PR opened" notice | §5.5, §6.2, AC5, AC8 | `m4g_writeback_daemon` |
| 9 | **operator surfaces**: doctor and `switchboard github issues status` through `run_cli` on `fake_gh` states (off, missing label, unknown operator, permissions unknown, base differs), no token in their output; `deliver_github_issue(start=true)` from a `run_idle` wake only drafts, from a user wake starts | §10.3, §10.4, §10.6 | `m4g_doctor`, `m4g_orchestrator` |

**Browser flow** (`web-ui/e2e/m4g.spec.ts` + `tests/e2e/m4g_server.py`, phone and laptop
viewports): Settings shows "signed in as sb-bot, operator mustafa"; the inbox shows
"acme/web#2 labelled by alice — Start"; Start → the plan gate; approve → the task shows "From
GitHub acme/web#2" and the comment row "plan approved · succeeded"; after the scripted
delivery, the PR link. Screenshots `m4g-inbox.png` and `m4g-task.png`, and the artifact
`m4g_browser.e2e.json`.

## 13. Live checklist (opt-in `-m live`, recorded in the M4G execution record)

`tests/live/test_m4g_live.py`, against a scratch repo the operator chooses (never a production
repo unless they choose it), as the daemon user:

1. `gh api --include` output on a 200, a 404 and a 401 (status line and header layout).
2. The rate-limit header names (`x-ratelimit-remaining`, `x-ratelimit-reset`, `retry-after`).
3. The `since`, `labels` and `assignee` filters, and that PRs appear in the issues list.
4. `GET …/issues/{n}/events` with `labeled` events and their `actor`.
5. The comment POST with `--input`, and listing it back with the marker intact.
6. `Closes #N` closing the issue on a merge into the default branch, and not on a merge into
   another base.
7. The doctor lines on the host.

8. A transferred issue's old path: the status and `Location` of the answer, and whether
   `gh api` follows the redirect.
9. The comments list's order and paging (`since`, `per_page=100`), and whether a comment
   deleted mid-scan shifts later pages.
10. A commit message with `Fixes #1, #2` and `Fixes #1 and o/r#2` merged into the default
    branch: which issues GitHub closes (it confirms the multi-reference rule of §7.6).

Real output only, never invented.

## 14. Interfaces with M4 and M4L (fenced edits, `# M4G Task <n>`)

| file | M4G change |
|---|---|
| `core/migrations.py` | append version 11 (§8) |
| `config.py` | `GitHubIssuesSettings`, `Settings.github_issues`, `RepoConfig.github_issues`, the validators of §9 |
| `core/models.py` | `Task.github_issue`; `GITHUB_ISSUE_LABEL_RE`; the `agent_title` branch |
| `workflow/intake.py` | `Brief.source` gains `"github_issue"`; `admit_delivery` sets `tasks.github_issue`; `Brief.markdown()` renders `github_issue_body` / `github_issue_comment` |
| `workflow/prompting.py` | `BRIEF_LABELS["github_issue"] = "brief_github_issue_untrusted"`; `FIXUP_KINDS["github_refs"]` |
| `workflow/body.py` | a public `fenced` (wrapping `_fenced`); `BodyInputs.closes`; `render` writes the closing line |
| `workflow/publication.py` | `body_rows`: `closes` from the registered source's `closing_reference` (a live re-read, §6.5; `Refs` when none is registered) and the `github_issue acme/web#12` identity line |
| `workflow/gitops.py` | `other_github_closes` and `_CLOSING` |
| `workflow/core_steps.py` | the `github_refs` freeze check, after the Linear one, outside its `if` |
| `channels/render.py` | none expected (the head comes from `agent_title`); a pin test only |
| `doctor.py`, `github_cli.py` | `github_issues_checks`; `switchboard github issues status` |
| `app.py` | `build(..., github_issues_autopoll=True)`; the intake loop; `register_source` / `unregister_source`; `app.state.github_issues` |
| `orchestrator/tools.py`, `policy.py`, `prompt.py`, `core/snapshot.py` | `deliver_github_issue`; snapshot `github_issues` |
| `web/api.py`, `web/models.py` | include the router; `TaskDetailOut.github_issue` |
| `tests/fakes/fake_gh.py` | the issue paths and state keys, in one fenced block |
| `tests/test_rule_of_two.py` | `github_issue` in `SOURCE_NAMES` and the `app_sources` fixture |

If the code differs from these names when M4G starts, the plan's tasks say to find the named
behaviour and keep the intent; the code wins.

## 15. Risks

| risk | mitigation |
|---|---|
| The REST shapes, or the `gh api --include` output on errors, differ from what is assumed (written without live access) | Strict parsing that fails closed; one module for all calls; the live checklist (§13) before first use |
| This design drifted from `main` (the draft was written against an older read of the tree) | Every seam was checked at `67fa3c9`; the plan carries a "code wins" rule and lists its corrections |
| Closing keywords act only when the PR targets the default branch | The PR comment says so; doctor flags a differing base |
| Squash merges copy commit messages into the merge commit | The G18(b) commit refusal covers every delivery |
| Public-repo injection | The untrusted fence, `comments_from: collaborators`, hidden-comment removal, the read-only Planner, the plan gate |
| A teammate labels and assigns many issues | `needs_confirmation`, not auto-start; `max_open`; one notice per issue |
| A comment marker edited away by a maintainer | Reconcile then finds nothing and posts again: at most one duplicate, only after a lost answer. Accepted |
| A marker quoted in someone else's comment | Never adopted: only the gh login's comments count; the op fails visibly |
| A comment deleted while a long search is paging shifts one comment across a page boundary | The search is complete only at a short page, and is continued from its saved place; the marker is missed only if the shifted comment is Switchboard's own, giving at most one duplicate. Accepted, like the edited marker. The live checklist (§13 item 9) checks the paging |
| A busy repo keeps changing issues during discovery | The keyset pass never skips because of an update (§2.2); a tie group of 50+ shifting mid-paging is caught by the hourly sweep |
| Many rows to refresh (§2.4) | 20 tracked and 20 waiting per poll, least recently refreshed first; about 40 extra requests a minute at most, inside the rate limit (§2.3) |
| A second tracker raises the token's rate use | About 1 request per enabled repo per minute; `x-ratelimit-remaining` recorded and honoured |
| The `github_refs` refusal trips on an honest message in a non-issue delivery | It matches only a closing keyword followed by a reference; the fix-up only rewords; the reason names the matches |
| The migration number collides with another follow-up's plan | "11 or the next free version; the code wins" |

## 16. Divergences from earlier documents (recorded, not silent)

1. **"Label plus assignee"** (follow-up 010) is kept as written for automatic pickup. The
   **manual pick** (a pasted URL or `owner/repo#N`) admits an issue **without** the label or the
   assignee, as M4L's manual pick does (U18): the operator's own act is the admission.
2. **"Label provenance checked from the issue timeline"** (follow-up 010): this design reads the
   issue **events** endpoint (`GET …/issues/{n}/events`), which carries the same `labeled`
   events with their `actor` and is simpler to page than the timeline endpoint. The live
   checklist (§13 item 4) confirms it.
3. **"Closing via the PR"** (follow-up 010) means the PR body's `Closes #N`, which GitHub acts
   on when the operator merges. Switchboard itself never closes an issue (G15).
4. The draft named the spec file `…-m4g-github-issues-design.md`; this document uses the
   M4L-style name `…-m4g-github-issues-intake-design.md`.
5. The draft said the plan-gate head reads "Plan for GitHub issue o/r#12". On `main` the head
   is `🧭 {agent_title(task)} · delivery`, so it reads "🧭 GitHub issue acme/web#12 ·
   delivery"; no render change is needed.

## Acceptance criteria

- **AC1** A labelled issue assigned to the operator, labelled by the operator, in an enabled
  repo, becomes one task with a plan step after one poll. Replays, the cursor overlap and a
  crash between admission and recording the task id create no second task.
- **AC2** An issue labelled by anyone else, or whose label history cannot be read, needs
  confirmation: one notice, a Start button, and no task until Start is pressed.
- **AC3** A repo without `github_issues: true` is never polled, and a manual pick from it is
  refused with the fix.
- **AC4** The planner prompt holds issue text only inside the untrusted fence. HTML comments
  are removed, comments from non-collaborators are left out by default, and Switchboard's own
  comments are left out.
- **AC5** The plan comment, the PR comment and the stopped comment are each posted exactly once,
  even after a lost answer or a restart while an op is `attempted`.
- **AC6** The PR body has exactly one Switchboard-written `Closes #N` (or `Refs #N` for a
  not-approved draft), and no agent text in it can close or cross-link another issue.
- **AC7** A commit message that would close another issue is refused at freeze with a fix-up
  prompt, for every delivery.
- **AC8** GitHub rate limits, outages and 401s never fail or stall a delivery. Polling backs off
  or pauses, and pending ops are sent later.
- **AC9** The token appears nowhere: worker env, sandbox, events, ops, logs, API responses.
- **AC10** Every scenario writes a deterministic `tests/e2e/artifacts/m4g_*.e2e.json`.

## Assumptions

1. The gh login may be a bot, so the operator's personal login is a setting (G2).
2. Issues are only taken into their own repo; no cross-repo routing (G3).
3. REST through `gh api`, not GraphQL or httpx (G4).
4. Comments only: no label or state changes, and Switchboard never closes an issue itself
   (G15).
5. The milestone is named M4G and uses migration 11 (or the next free version).
6. The build waits for nothing, because M1–M5 are merged.
7. A repo without a `github` slug has no "own" issue, so every closing-keyword match in its
   commit messages counts as "other" (§7.6).

## Open questions for the operator

Each has a recommended pick, which this design uses until the operator says otherwise.

1. **Commit-message refusal scope (G18b):** apply it to every delivery, or only to issue
   deliveries? **Recommended: every delivery**, because it closes a gap M4 has today.
2. **Comments from non-collaborators (G10):** leave them out by default, or include them all,
   marked? **Recommended: leave them out** (`comments_from: collaborators`).
3. **Not-approved drafts (G16):** write `Refs #N`, or always `Closes #N` and rely on the
   operator's merge? **Recommended: `Refs #N`.**
4. **An "in progress" signal on the issue:** a label such as `switchboard:in-progress`, or are
   comments enough? **Recommended: comments only.**
5. **Is the gh account a bot or the operator's own account?** That decides whether
   `operator_login` needs setting and who the comments appear to come from. **Recommended:
   leave `operator_login` unset if it is the operator's own account; set it if it is a bot.**
6. **Should the shared `tracker/` base (approach B) be a follow-up** after M4G ships, once both
   integrations exist? **Recommended: yes, as an idea, not scheduled.**
