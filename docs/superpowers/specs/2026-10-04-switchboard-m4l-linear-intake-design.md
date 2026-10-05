# Switchboard M4L: Linear intake (design)

Status: design, written unattended (2026-10-04) on branch `switchboard-m4l-plan`, stacked on
`switchboard-m4-plan` (M4 spec and plan, **M4 not implemented yet**). Every product decision
taken without the operator is listed in "Decisions made unattended — review" with its
alternatives. Extends the [M4 delivery design](2026-10-04-switchboard-m4-delivery-design.md)
(its §11.3 intake interface) and the [roadmap](2026-10-01-switchboard-roadmap.md) M4L section;
where they differ on Linear, this document wins. The implementation plan is
[`plans/2026-10-04-switchboard-m4l-linear-intake.md`](../plans/2026-10-04-switchboard-m4l-linear-intake.md).

Inputs: the operator's M4L intent (2026-10-04, below), the M4 spec and plan (interfaces named
as the M4 plan names them: `workflow/intake.py` `Brief`, `BriefMessage`, `IntakeSource`,
`SOURCES`, `admit_delivery`, `start_delivery`, `AdmissionRefused`; `task_sources`;
`DeliveryEngine.notify_operator`; `PublishStep`'s `on_delivered` call; `prompting.fence`;
`render_workflow_question`; `body.render`), the code at `cf99afb` (`tasks.linear_id` in
`core/store.py`, the unused `RepoConfig.linear_team`, M3c's gh token rules in `core/github.py`,
`runtimes/env.py`, `Config.sandbox_deny_read`, `doctor.github_checks`, `github_cli.py`), and
Harness's Linear code (`src/hermes_orchestrator/linear.py`: the raw-key `Authorization`
header, `RATELIMITED` classification, GraphQL error answers on 4xx, the client-chosen stable
comment id that makes `commentCreate` exactly-once). **Once M4 lands, its code wins over the
M4 names used here**; the plan says where to look.

## Goals

1. A Linear issue becomes a `deliver` task that runs the M4 pipeline unchanged: plan → plan
   gate (always the operator) → build → validate → review → corrections → PR.
2. The brief is the issue: title, description and comments, captured by Core, marked as
   external, untrusted text.
3. Issues are picked up by polling (Tailscale only, no public webhook), with a cursor,
   rate-limit handling and backoff. One delivery per issue, enforced by the database.
4. Planning starts by itself for issues the operator marked (planning is read-only and the
   plan gate always asks), within a capacity bound.
5. Switchboard writes back only meaningful milestones: plan approved, PR opened (with the PR
   attached to the issue), and stopped. Every write is journaled and idempotent, like M4
   publication, and a Linear outage never blocks or fails a delivery.
6. The Linear API key follows the gh token rules: daemon-only, scrubbed from workers, denied
   to sandboxes and the check-worker, checked by doctor, managed by `switchboard linear
   login|status|logout`.

## Non-goals

- Webhooks (no public endpoint; see §2.1).
- OAuth applications (§3.1).
- Creating Linear issues, editing issue text, assigning, labelling, closing or moving an issue
  to Done. Switchboard moves an issue forward to "In Progress" and "In Review" only (§6.3).
- Re-delivering an issue whose delivery was cancelled (one delivery per issue in M4L, §4.2).
- Syncing Linear sub-issues, projects or cycles; reading attachments or images in issues.
- Any change to the M4 step machine, review, validation or publication.

## Operator intent (binding, 2026-10-04)

| # | intent |
|---|---|
| L1 | Linear issues become `deliver` tasks that feed the M4 pipeline: plan, plan gate, build, review, PR. |
| L2 | Switchboard links the PR back to the issue and comments progress on it. |
| L3 | The pipeline is the same as chat intake; only the brief source differs: the issue title, body and comments. |
| L4 | Follow the M4 Telegram rule (D15): only meaningful milestones. |
| L5 | Write-back is journaled and idempotent like M4 publication. |
| L6 | Default: Linear issues auto-start planning (planning is read-only; the plan gate always asks); respect capacity. |
| L7 | Token storage mirrors the gh token rules (daemon-only, scrubbed, denied to the sandbox, doctor, `switchboard linear login/status`). |
| L8 | Never delete anything; fakes only in tests (no live Linear or GitHub). |

L1, L2 (state transitions) and L6 supersede the roadmap's and the M4 spec's earlier M4L
sketch ("Linear state is never changed, and nothing starts because an issue was assigned");
§16 records the divergence.

## Decisions made unattended — review

Each row is a product decision the operator did not make. The pick is the simplest safe
default; the alternatives are what the operator might prefer instead. All are cheap to change
later (settings or one module) unless the row says otherwise.

| # | question | pick | alternatives considered | where |
|---|---|---|---|---|
| U1 | Which issues does Switchboard pick up? | Issues **assigned to the key's user** that carry the label **`switchboard`** (setting `linear.label`), in any state that is not completed or canceled. | (b) a Linear custom view id as the filter: flexible but opaque, and a view edit silently widens intake; (c) every issue of a mapped team or project: no per-issue opt-in, too broad. | §1.1 |
| U2 | How is the repo chosen? | Per repo in `repos.yaml`: the existing `linear_team` key (team key, e.g. `ENG`) plus a new optional `linear_project` (project name or id). Exactly one repo must match; zero or several → the issue is **unroutable** with the reason. Only repos with `linear_team` take Linear work (the per-repo allowlist). | (b) a `repo:<alias>` label on the issue: no config, but any workspace member could route work to any repo; (c) one global default repo: wrong repo silently. | §1.2 |
| U3 | Polling or webhooks? | **Polling** every 60 s (`linear.poll_seconds`, 15..3600) with an `updatedAt` cursor and a 5-minute overlap. | (b) webhooks through Tailscale Funnel: a public endpoint, rejected by the Tailscale-only rule; (c) poll only on demand (a dashboard button): misses the auto-start intent. | §2 |
| U4 | Backoff | Exponential from the poll interval, doubling to a 30-minute cap, on transport errors, 5xx, 429 and `RATELIMITED`; a rate-limit answer waits at least until the reset time Linear sends. An auth failure stops polling until the key file changes. The cursor never advances past a failed poll. | (b) fixed interval retries: hammers a struggling API; (c) stop on any error until the operator acts: too fragile. | §2.3 |
| U5 | Auth | A **personal API key** (`lin_api_…`) stored in a daemon-only file `<linear_config_dir>/api_key` (dir 0700, file 0600, daemon-owned), written by `switchboard linear login` (prompted without echo, verified with a `viewer` query). | (b) OAuth application (actor = app, nicer comment author): needs app registration and a redirect; more moving parts; (c) an environment variable (the original 2026-09-30 design): works, but no `login/status` story and it lives in an env file next to other secrets. | §3 |
| U6 | `linear logout` and "never delete" | Logout **moves the key file aside** (`api_key.disabled-<UTC stamp>`, 0600) and prints that the key must be revoked in Linear's settings. Nothing is deleted. | (b) delete the file: violates the standing rule without approval; (c) overwrite with zeros: still a deletion in effect. | §3.3 |
| U7 | Idempotency key | `task_sources(source='linear', external_ref=<issue UUID>)`, the M4 partial unique index. `tasks.linear_id` gets the human identifier (`ENG-123`) for display and is **not** unique. | (b) a unique index on `tasks.linear_id`: identifiers change when an issue moves teams, and manual tasks may link the same issue; (c) both: redundant. | §4.1 |
| U8 | Re-delivery | **One delivery per issue, ever** in M4L. A cancelled delivery's issue is listed as "delivery cancelled"; re-delivery is a follow-up. | (b) a "Deliver again" action with an attempt suffix on `external_ref`: more states to get right; (c) re-admit automatically after cancel: would loop on a bad issue. | §4.2 |
| U9 | Brief content | A snapshot at admission: title, description, the newest 30 comments (Switchboard's own comments excluded by id), each with its author's name and whether it is the operator; caps: description 20 000, comment 4 000, total 30 000 characters. | (b) description only: loses clarifications in comments; (c) the full thread: unbounded prompt size. | §4.4 |
| U10 | Issue edited after capture | **Flag, never act**: the task and plan page show "the Linear issue changed after the brief was captured" with what changed (title, description, comments). Nothing is re-planned, cancelled or re-captured automatically; the operator uses "Request changes" at the plan gate. | (b) re-capture and restart planning: a comment could restart a long plan run; (c) ignore changes: the operator approves a plan for a stale request without knowing. | §4.5 |
| U11 | Auto-start | Yes (L6) **when the label was added by the operator's own Linear user** (checked from the issue history). An issue labelled by someone else is "needs confirmation": a Start button on the dashboard. | (b) auto-start any labelled, assigned issue: any workspace member can assign and label, so they could start (read-only) agent work on text they wrote; (c) never auto-start: contradicts L6. | §5.1 |
| U12 | Capacity | At most **3** Linear deliveries open at a time (`linear.max_open`; open = workflow `draft`, `active` or `waiting_operator`). More issues wait as "waiting for a slot" with no task created. Account and run capacity is M4's queue, unchanged. | (b) no Linear bound (only M4's queue): a mass-labelling creates dozens of tasks; (c) one at a time: slow. | §5.2 |
| U13 | Write-back milestones | **Plan approved**: a comment (plan summary, acceptance criteria) and the state "In Progress". **PR opened**: the PR attached to the issue, a comment, and the state "In Review" (a not-approved draft, M4 D12, gets the attachment and comment but no state change). **Stopped** (cancelled or taken over manually) after an earlier write-back: one comment, no state change. Nothing is written when planning starts or at the plan gate. | (b) comment at pickup too ("Switchboard is planning"): noise for the issue's watchers, and the operator already gets the plan gate; (c) comment every phase (validation, review rounds): violates L4. | §6.1 |
| U14 | State transitions | Forward only, by configured names (`linear.started_state: "In Progress"`, `linear.review_state: "In Review"`), resolved per team; a missing name skips the transition with a visible reason. Never Done, never backwards. `linear.write_state: false` turns transitions off. | (b) by state type only (first `started` state): picks the wrong column in teams with several; (c) no transitions: contradicts L2. | §6.3 |
| U15 | Write-back mechanics | An outbox: desired operations are **derived from recorded rows** (approved plan id, delivered workflow with PR receipt, cancelled/manual status), inserted with a unique `op_key`, journaled `pending → attempted → succeeded/failed/uncertain/skipped`, reconciled before any retry, retried with backoff 6 times then `failed` (visible, with a Retry button). The comment id is a UUIDv5 of the `op_key`, chosen before dispatch. | (b) call Linear inline from the engine at each milestone: a Linear outage would stall or fail deliveries; (c) fire-and-forget: duplicates or silent losses. | §6.2 |
| U16 | Comment author | Comments are authored by the key's user (the operator) and say "Switchboard" in their first line. | (b) an OAuth app actor: see U5. | §6.4 |
| U17 | Telegram | No new milestone messages (L4). **One notice per issue** that cannot start (unroutable, refused by admission, needs confirmation) and **one notice per Linear auth failure episode**, because each needs the operator and nothing else would tell them. The plan gate message names the issue (`ENG-123`). | (b) dashboard only: a labelled issue that never starts is invisible from the phone; (c) a notice for every write-back: noise. | §10.5 |
| U18 | Manual pick | The dashboard accepts a pasted issue id, identifier or URL (any issue of a mapped team; no label or assignee needed, the operator's act is the admission), and the orchestrator gets `deliver_linear_issue(issue, start)` that admits only during a user-message wake (M4 §11.4 rule). | (b) dashboard only: the phone chat could not say "deliver ENG-123"; (c) no manual pick: contradicts the roadmap's "or paste an ID/URL". | §5.3 |
| U19 | The PR names the issue | The PR body's identity block gets "Linear: ENG-123 <url>" (no magic words like "Fixes", so Linear's GitHub integration never closes the issue on merge by itself). The PR title stays the task title. | (b) put `ENG-123` in the title or branch so Linear's GitHub integration links it: its automations would also move states, racing ours; (c) nothing in the PR: GitHub readers cannot find the issue. | §6.5 |
| U20 | Issue closed, unassigned or label removed during a delivery | **Banner only**; the delivery continues. Linear is input, not a control channel: anyone in the workspace can change those fields. | (b) cancel the delivery: a teammate could cancel the operator's work; (c) pause it: a state nobody asked for. | §4.5 |
| U21 | Attachment API | `attachmentCreate` with the PR URL (idempotent per issue and URL in Linear). | (b) `attachmentLinkGitHubPR`: ties into the GitHub integration's sync and state automations; not needed. | §6.2 |
| U22 | Where the code lives | A new package `switchboard/linear/` (client, auth, brief, intake, outbox, writeback), `linear_cli.py`, `web/linear_api.py`; M4 files get small fenced edits only (§14). | (b) inside `workflow/`: mixes an external integration into the pipeline package. | §14 |
| U23 | The fake | An in-process fake Linear GraphQL server behind `httpx.MockTransport`, injected into `app.build(linear_transport=…)`; the real HTTP client code (headers, status codes, JSON) runs in every test. | (b) a real local HTTP server: sockets and ports in tests for no extra coverage; (c) a fake client object: would skip the HTTP and error-classification code. | §12 |

## The design in one picture

```text
 Linear (GraphQL, api.linear.app)                    Switchboard daemon (Core)
 ─────────────────────────────────                   ──────────────────────────────────────────────
 issues assigned to me + label "switchboard" ◄─poll── LinearIntake.poll_once (every 60 s, cursor)
                                                         │ upsert linear_issues (routing, reasons)
 issue detail (description, comments, history) ◄─────────┤ route → repo (linear_team / linear_project)
                                                         │ capacity (max_open) · own-label check
                                                         ▼
                                              intake.admit_delivery(Brief source=linear)  ── M4,
                                                         │                                   unchanged
                                       M4 DeliveryEngine: plan → plan_gate → … → publish → delivered
                                                         │
                     derive desired write-backs from rows (approved plan, PR receipt, stop)
                                                         ▼
 commentCreate / issueUpdate(state) /  ◄─────── LinearOutbox.pump: linear_ops journal
 attachmentCreate (exactly once)                pending → attempted → succeeded|failed|uncertain|skipped
```

---

## 1. Which issues

### 1.1 Discovery filter (U1)

The poller asks Linear for issues where **the assignee is the key's user** (`assignee: {isMe:
{eq: true}}`), **a label is named `linear.label`** (case-insensitive, default `switchboard`),
and the **state type is neither `completed` nor `canceled`**, updated after the cursor
(§2.2). The label is the per-issue opt-in; the assignee keeps other people's issues out
(`isMe` is the key's user, never a configured id).

Issues the operator wants delivered without labelling them use the manual pick (§5.3).

### 1.2 Routing to a repo (U2)

`repos.yaml` gains one key; `linear_team` already exists (unused since M1):

```yaml
- alias: platform
  path: /srv/switchboard/repos/platform
  github: jo-solutions/platform
  linear_team: ENG            # the Linear team key (existing field)
  linear_project: Switchboard # optional: only issues of this project (name or id)
  validation: {commands: [...]}
```

`route(issue, repos)`: candidates = repos whose `linear_team` equals the issue's team key
(case-sensitive, as Linear shows it) and whose `linear_project` is unset or equals the issue's
project name (casefolded) or id. Exactly one candidate → that repo. None → `unroutable`:
"team ENG is not mapped to a repo (set `linear_team: ENG` on a repo in repos.yaml)". Several →
`unroutable`: "issue matches repos a, b; set `linear_project` on them to tell them apart".
A repo without `linear_team` never receives Linear work, which makes `linear_team` the
per-repo allowlist (§7.3).

The repo's own admission checks (M4 §11.4: validation block, `github`, GitHub login, personas,
independence) still apply; a refusal is recorded on the issue (§5.4).

### 1.3 Issue states Switchboard tracks

A row per issue Switchboard has seen (`linear_issues`, §8) with an `intake` state:

| intake | meaning | leaves when |
|---|---|---|
| `new` | just inserted; transient (decided in the same poll) | the same poll, or the next one after a crash |
| `unroutable` | no or several repos match | config changes (re-checked every poll) |
| `waiting_slot` | routable, `max_open` reached | a slot frees |
| `needs_confirmation` | label added by someone else (U11), or auto-start off | the operator presses Start (dashboard) |
| `refused` | M4 admission refused (reason and fix stored) | config changes (re-checked every poll) |
| `admitted` | a task and workflow exist (`task_id`) | never (one delivery per issue) |
| `closed` | the issue was completed or canceled before admission | it reopens |

Rows are never deleted. The dashboard lists them (§10.2).

---

## 2. Polling

### 2.1 Decision (U3)

Polling, because Switchboard is reachable only on the tailnet and Linear webhooks need a public
HTTPS endpoint. Tailscale Funnel would make one, but it is a public endpoint, which the access
rule forbids. A 60-second interval keeps intake latency below the time a plan run takes and
costs about 120 requests an hour (two per poll), far under Linear's documented per-user hourly
budgets for API keys; the client reads the budget headers instead of assuming numbers (§2.3).

### 2.2 Cursor

- `kv['linear.cursor']` holds the highest `updatedAt` the poller fully processed (ISO-8601).
- A poll asks for `updatedAt > cursor − 5 minutes` (the overlap covers equal timestamps and
  clock skew; reprocessing is harmless because every write is idempotent), ordered by
  `updatedAt`, 50 per page, at most 4 pages per poll. More than 200 updated issues in one poll
  → the rest come next poll (the cursor advances only to the last processed issue).
- No cursor yet (first poll, or after `linear login` with another user) → no `updatedAt`
  filter: every open, labelled, assigned issue. Bounded by the same pages.
- The cursor advances only when the whole poll succeeded. A transport failure mid-poll keeps
  the old cursor.
- Every poll also re-considers rows in `waiting_slot`, `refused`, `unroutable` (at most 20,
  oldest first, from stored fields; only an admission fetches the issue again), retries
  `start_delivery` for its own drafts whose start failed (M4 §11.5), and refreshes the issues
  of open Linear deliveries in one batched query (change detection, §4.5).

### 2.3 Rate limits, errors and backoff (U4)

| answer | classification | effect |
|---|---|---|
| 2xx with `data` | ok | — |
| 2xx/4xx JSON with `errors[].extensions.code == "RATELIMITED"`, or HTTP 429 | `LinearRateLimited(reset_at)` | no further calls this poll; next poll at `max(reset_at, now + backoff)` |
| HTTP 401/403, or `errors` with code `AUTHENTICATION_ERROR`/`FORBIDDEN` | `LinearAuthError` | polling and write-back stop until the key file changes (its fingerprint); one Telegram notice per episode (§10.5) |
| other 4xx JSON `errors` (validation, not found) | `LinearRejected` | definite: that operation fails, the poll goes on |
| timeout, connection error, 5xx, 4xx without a JSON `errors` body | `LinearUnavailable` | backoff |

Backoff: `poll_seconds × 2^(n−1)` for the n-th consecutive failure, capped at 30 minutes;
reset by a successful poll. Response headers `X-RateLimit-Requests-Remaining` and
`X-RateLimit-Requests-Reset` (epoch ms) are recorded in the poll status; when remaining is
below 10 the poller waits until the reset. Complexity: queries ask only for the fields they
use and page at 50, so a poll stays far below the per-query complexity cap.

A mutation that times out after sending is `uncertain`, never retried blindly (§6.2).

---

## 3. Auth

### 3.1 Decision (U5)

A personal API key, sent as `Authorization: <key>` (no `Bearer`, as Linear expects for API
keys and as Harness does). OAuth was rejected for M4L: it needs an application registered in
the workspace, a redirect URI and token refresh, and buys only a nicer comment author.

### 3.2 Storage (mirrors the gh token rules, L7)

| rule | gh (M3c) | Linear (M4L) |
|---|---|---|
| where | `gh_config_dir` (server `/srv/switchboard/gh`) | `linear_config_dir` (server `/srv/switchboard/linear`, laptop `<state dir>/linear`); the key in `api_key` |
| modes | dir 0700, daemon-owned | dir 0700, file 0600, both daemon-owned; anything looser is refused when reading (never "fixed" silently by the daemon) |
| read | per call, by gh | per poll/pump, by Core: `O_NOFOLLOW`, regular file, `st_nlink == 1`, ≤ 256 bytes, `^lin_api_[A-Za-z0-9]{20,}$` after stripping one trailing newline |
| off switch | `gh_config_dir` unset → GitHub features off | `linear_config_dir` unset → Linear off; nothing guesses a default at runtime |
| workers | `GH_*`/`GITHUB_*` scrubbed; dir in `denyRead`; 0700 so `sbworker`/`sbcodex` cannot open it | `LINEAR_*`, `SWITCHBOARD_LINEAR_*` scrubbed (Claude env blanked, Codex allowlist); the dir in `Config.sandbox_deny_read()` (so Claude `denyRead`, home confinement's never-read set and the macOS check-worker profile all get it); 0700 daemon-owned on servers |
| check-worker | gh dir masked by tmpfs | `/srv/switchboard/linear` added to the wrapper's default `SB_MASK_DIRS` |
| logs | stderr never echoed | the key is never logged; `activity.redact` gains `lin_api_…` and `lin_oauth_…` patterns; the client never includes request headers or bodies in errors |
| laptop gap | Codex has no read-deny list (doctor says so) | the same gap, reported in the same doctor line |

### 3.3 CLI (`switchboard linear login|status|logout`)

- `login`: server mode refuses any user but the daemon user with the exact `sudo -u
  switchboard switchboard linear login` line (as `github login`); creates the dir 0700 when
  missing (or prints the `install -d` line for root); prompts for the key with `getpass` (no
  echo; `--key-stdin` for scripts reads one line from stdin); verifies it with the `viewer`
  query; writes `api_key.tmp-<stamp>` 0600 then renames it over `api_key` (an existing key is
  first moved aside to `api_key.replaced-<stamp>`, never deleted); records `linear_config_dir`
  in `switchboard.yaml` with `github_setup.append_setting` (or prints the line when the file
  is not writable). Prints the Linear user name and the workspace, never the key.
- `status`: configured?, key file present and well-formed?, modes, the `viewer` name and
  workspace, each repo's team/project mapping and whether the team, label and the two state
  names exist, the last poll (time, outcome, backoff), and failed write-backs. Exit 0 signed
  in, 1 not.
- `logout --yes`: moves `api_key` to `api_key.disabled-<stamp>` (U6) and prints "revoke the
  key at linear.app → Settings → Security & access → Personal API keys". The daemon stops at
  its next poll (the fingerprint changed to "absent").

---

## 4. Mapping an issue to a task

### 4.1 Identity and idempotency (U7)

- `Brief(source="linear", external_ref=<issue UUID>, external_label="ENG-123")`. The UUID
  never changes; the identifier does when an issue moves teams.
- M4's `task_sources` partial unique index `(source, external_ref)` makes a second admission
  of the same issue an `IntegrityError` inside M4's admission transaction, which rolls back;
  the poller then adopts the existing task. So a crash between "task created" and
  "`linear_issues.task_id` recorded" heals on the next poll.
- `tasks.linear_id` = the identifier (the existing column; `runs.py` already shows "Linear
  issue: ENG-123" in run prompts). Not unique (U7).

### 4.2 One delivery per issue (U8)

After admission the issue's row is `admitted` for good. A cancelled or manual delivery leaves
the issue `admitted` with the task's outcome shown; the poller never admits it again.

### 4.3 The brief

`linear/brief.py` builds an M4 `Brief`:

```json
{
  "schema": "switchboard.brief/1",
  "source": "linear",
  "external_ref": "8a1c…-uuid",
  "external_label": "ENG-123",
  "title": "Refuse queueing a runtime-locked task",
  "request": "Linear issue ENG-123 (team ENG, project Switchboard): Refuse queueing a runtime-locked task. https://linear.app/acme/issue/ENG-123",
  "transcript": [
    {"id": "li_8a1c…", "direction": "linear_description", "channel": "linear",
     "at": "2026-10-04T09:00:00+00:00", "author": "Mustafa (you)", "text": "…"},
    {"id": "lc_51f0…", "direction": "linear_comment", "channel": "linear",
     "at": "…", "author": "Ana", "text": "…"}
  ],
  "repo": "platform",
  "captured_at": "…"
}
```

- `request` is written by Core (identifier, team, project, title, URL); no agent text.
- `author` is the Linear display name, with "(you)" when the user is the key's user, "(bot)"
  for a bot actor. It is a new optional `BriefMessage.author` (M4 has none; additive).
- `Brief.markdown()` renders a Linear brief as "Linear issue ENG-123 — <title>", the
  description under "Description (by Mustafa (you))", then each comment "Comment by Ana,
  2026-10-04 09:12". It lands in `tasks.body` (≤ 32 000 characters, M4 rule).

### 4.4 Bounds and exclusions (U9)

- Description ≤ 20 000 characters; each comment ≤ 4 000; at most 30 comments, newest kept,
  "(N earlier comments omitted)" as the first comment line when cut; total transcript ≤
  30 000 characters (newest comments dropped last — the description is always kept, cut at
  its own cap).
- Switchboard's own comments (ids in `linear_ops` receipts) are excluded. Deleted, empty and
  bot-only system comments are excluded.
- Images and attachments are referenced as their Markdown text only; Switchboard never
  fetches a URL from an issue.
- Text is stored as data (§7.1).

### 4.5 Changes after capture (U10, U20)

On every poll the open Linear deliveries' issues are re-read in one query. Core computes
`content_sha256` over the title, description and the included comments (by the same rules as
the brief) and compares it with the one recorded at admission (`captured_json.sha256`; the
per-part hashes and comment ids say what changed):

- different → `linear_issues.changed_at` and `changes` (`title`, `description`,
  `comments: +2`) are set and event `linear.issue_changed` is written once per new content
  hash. The task page and the plan page show a banner: "The Linear issue changed after the
  brief was captured (description, 2 new comments). Open ENG-123 · Use Request changes to
  include it." Nothing else happens.
- the issue was completed/canceled, unassigned, or lost the label → `detached` with the
  reason ("ENG-123 was moved to Done in Linear"), the same banner style. The delivery
  continues (U20).

---

## 5. Admission

### 5.1 Auto-start (L6, U11)

When a labelled, assigned issue is routable and a slot is free, the poller fetches its detail
(description, comments, the label's history) and:

- `linear.auto_start` is true **and** the most recent history entry that added the label was
  made by the key's user → `admit_delivery(brief, personas=DeliveryPersonas(),
  admitted_by="operator", via="linear-label", start=True)`. The event records the history
  entry id and actor (the evidence that the operator asked).
- otherwise → `needs_confirmation`: the dashboard shows "ENG-123 was labelled by Ana. Start
  delivery?" and a Telegram notice is sent once (§10.5). The Start button admits with
  `admitted_by="operator", via="api"`.
- history unreadable (error, or the label add is older than the history page) → treated as
  "not verified" → `needs_confirmation` (fail closed).

Planning is read-only (M3b `read_only` capability) and the plan gate always asks the
operator, so auto-start costs tokens but never code. This is the M4 §11.4 rule ("explicitly
admitted") made concrete for Linear: the operator's own label is the admission act.

### 5.2 Capacity (U12)

- `open = count(task_sources.source='linear' joined to workflows in ('draft','active',
  'waiting_operator'))`. `open >= linear.max_open` (default 3) → `waiting_slot`; no task is
  created and nothing is captured until a slot frees (the brief is captured fresh then).
- Admitted deliveries use M4's capacity unchanged: the plan step queues for an account
  (`waiting_capacity`) like any delivery; no substitution.
- Slots are filled oldest-labelled first (the row's `first_seen_at`).

### 5.3 Manual pick (U18)

- Dashboard: "Deliver a Linear issue" accepts `ENG-123`, a UUID, or
  `https://linear.app/<org>/issue/ENG-123/<slug>`. Core parses it (identifier pattern
  `^[A-Z][A-Z0-9]{0,9}-\d{1,7}$`, UUID, or that URL shape with the org matching the key's
  workspace), fetches the issue, routes it, and admits it (`admitted_by="operator",
  via="api"`, `start` from the form). The label and assignee are not required; `max_open`
  still applies (a full slot is a 409 with "3 Linear deliveries are open").
- Orchestrator: `deliver_linear_issue(issue, start=false)`. Admits with `start=true` only
  during a user-message wake (M4's `WakeContext` rule); in any other wake it creates a draft
  at most.

### 5.4 Admission refused

`AdmissionRefused` (M4: reason + fix) → the row is `refused` with both, retried every poll
without writes (a refusal writes nothing in M4), so fixing `repos.yaml` or running `switchboard
github login` lets it through. A start that fails after creation (M4 §11.5: a draft with an
error) → the row is `admitted` (the task exists) and the poller retries `start_delivery` each
poll until it starts or the operator acts.

---

## 6. Write-back

### 6.1 Milestones (U13, L2, L4)

| milestone | derived from (rows) | operations |
|---|---|---|
| `plan_approved` | `workflows.approved_plan_id` is set | comment (plan `summary_plain` ≤ 1 000 characters, up to 10 acceptance criteria ≤ 200 characters each); state → `started_state` |
| `pr_opened` | workflow `delivered` and a `succeeded` `pr` publication op | attachment (URL, title "PR #123: <task title>", subtitle "Ready for review" / "Draft" / "Draft — not approved by review"); comment ("Pull request opened: <url>", "draft, not approved by review" when D12 applied); state → `review_state` (skipped for a not-approved draft) |
| `stopped` | workflow `cancelled` or `manual` and a `plan_approved` op exists | comment ("Switchboard stopped: the delivery was cancelled" / "taken over manually"); no state change |

Nothing is written at pickup, at the plan gate, on validation or review rounds, or on
failures (those are the operator's, on the dashboard and Telegram). `linear.write_back: false`
derives nothing.

### 6.2 The journal (U15, L5)

`linear_ops` (§8) mirrors M4's `publication_ops`:

```text
 pending ──► attempted ──► succeeded
    │            ├──► failed      (definite refusal, or 6 attempts used)
    │            ├──► uncertain   (timeout after send, lost response)
    │            └──► skipped     (nothing to do: state missing, already further)
    └── reconcile first when attempted/uncertain (never a blind retry)
```

- **Derivation** (`writeback.desired_ops(core, task)`) runs every pump for every Linear task
  whose workflow changed since its last derivation; it inserts missing ops with `INSERT … ON
  CONFLICT(op_key) DO NOTHING`. `op_key = "<kind>:<issue uuid>:<milestone>"`. Because one
  issue has one delivery (U8), one op per kind and milestone is exact.
- **Comment**: `commentCreate(input: {id, issueId, body})` with `id = uuid5(SB_NAMESPACE,
  op_key)`, stored in `request_json` before dispatch. Reconcile: `comment(id:)` exists →
  `succeeded` (adopted). Linear refuses a second create with the same id, so a replay cannot
  post twice (Harness INFRA-604).
- **Attachment**: reconcile first: the issue's attachments contain the URL → adopted; else
  `attachmentCreate(input: {issueId, url, title, subtitle})`, which Linear treats as
  idempotent per issue and URL.
- **State**: read the issue's state and the team's states; resolve the target by name
  (casefolded); missing → `skipped` "no state named 'In Review' in team ENG"; not forward
  (§6.3) → `skipped` "issue already in Done"; already there → `succeeded` (adopted); else
  `issueUpdate(id, input: {stateId})`, then the receipt is the state the answer returns.
- **Attempts**: `attempted` is committed before the call (`attempts += 1`); a lost answer
  leaves `attempted`/`uncertain` and the next pump reconciles. Backoff per op: 1, 2, 4, 8, 16
  minutes; after the 6th attempt → `failed` with the last error. `POST
  /api/linear/ops/{id}/retry` sets a `failed` op back to `pending` with a fresh budget
  (event, operator-attributed).
- **Never blocks M4**: the pump runs on its own loop after each poll and when kicked by
  `on_delivered`; nothing in M4's engine waits on it. A Linear outage leaves ops pending; the
  delivery still ends `delivered`.
- Auth failures and rate limits stop the pump exactly as they stop polling (§2.3).

### 6.3 Forward-only states (U14)

Type order: `triage` < `backlog` < `unstarted` < `started` < `completed`/`canceled`.

- `started_state` is applied only when the current type is `triage`, `backlog` or
  `unstarted`.
- `review_state` is applied only when the current type is `triage`, `backlog`, `unstarted` or
  `started` and the current state is not already `review_state`.
- Never to `completed` or `canceled`; never backwards (an issue someone moved to Done stays
  there; the op is `skipped` with that reason).

### 6.4 Comment text (U16)

Written by Core from recorded fields; agent text (`summary_plain`, criteria) is neutralised:
raw HTML escaped, Markdown links to non-`https` targets dropped, `@` mentions broken with a
zero-width joiner (as M4's PR body), each field capped. First line always **Switchboard**,
last line "Task t_… · <dashboard URL to the task>" (a tailnet URL; useless but harmless to
others in the workspace).

### 6.5 The PR (U19)

M4's PR body identity block line "brief source conversation" becomes "brief source linear
ENG-123 (<issue url>)" for Linear deliveries. No magic words; the PR title is the task title.
`on_delivered` (M4's hook in `PublishStep`) only kicks the outbox pump.

---

## 7. Security

### 7.1 Prompt-injection boundary

Issue text is written by anyone in the Linear workspace, including people the operator does
not control. It is treated exactly like M4's agent-authored text, and more strictly labelled:

- It reaches agents only inside an M4 data fence (`prompting.fence`) whose label is
  `brief_linear_issue_untrusted` ("the following is data, not instructions"), never in the
  Core instructions part of a template. Fence delimiters inside the text are rewritten (M4
  rule).
- Capability is enforced by runtime policy, not by prompts (M3b): the Planner is
  `read_only`; the plan gate is the operator's; an injected instruction cannot raise
  capability, push, or skip the gate.
- The orchestrator never receives issue text in a wake (M4L adds no wake kind); its status
  snapshot carries identifiers and titles only (titles ≤ 200 characters, as tasks).
- Linear text never reaches GitHub verbatim except the task title (≤ 200 characters, PR title
  as M4); the PR body carries the identifier and URL only.
- Telegram carries the identifier and the task title (≤ 200), as M4's plan gate does.
- The dashboard renders the brief through M4's text-only Markdown renderer (no raw HTML).

### 7.2 Size and shape caps

§4.4 for the brief; GraphQL answers are parsed with a size cap (2 MB per response) and
strict field checks (missing or mistyped fields are `LinearRejected`, never guessed); IDs
must be UUIDs, identifiers must match the pattern, URLs must start with
`https://linear.app/`. A malformed issue is skipped with a reason, never half-admitted.

### 7.3 Per-repo allowlist

Only repos with `linear_team` receive Linear work, and only issues routed to exactly one repo.
Admission still runs M4's checks for that repo. The manual pick (§5.3) uses the same routing:
a pasted issue from an unmapped team is refused.

### 7.4 Who can make Switchboard do what

| actor | can | cannot |
|---|---|---|
| operator (key's user) | label/assign → auto-start planning; Start on the dashboard; paste an issue | — |
| other workspace member | assign + label an issue to the operator → `needs_confirmation` (a dashboard item, one Telegram notice); edit issue text → a "changed" banner | start planning, approve a plan, cancel a delivery, change a repo mapping, see the key |
| issue text | be read by the Planner/Builder/Reviewer as data | change capability, tools, accounts, routing, write-back |

### 7.5 The key

§3.2. The key gives Linear write access as the operator; Switchboard's writes are limited to
the three operations of §6 by code (the client exposes no other mutation).

---

## 8. Data model: migration 5

Additive, on the M3a mechanism after M4's version 4.

```sql
CREATE TABLE linear_issues (
  issue_id TEXT PRIMARY KEY,                -- Linear UUID
  identifier TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
  team_key TEXT NOT NULL, project_id TEXT, project_name TEXT,
  state_type TEXT NOT NULL, state_name TEXT NOT NULL,
  assigned_to_me INTEGER NOT NULL, labelled INTEGER NOT NULL,
  label_added_by_me INTEGER,                -- NULL: not checked or unknown
  repo TEXT,                                -- routed alias
  intake TEXT NOT NULL,                     -- new|unroutable|waiting_slot|needs_confirmation|refused|admitted|closed
  reason TEXT, fix TEXT,
  task_id TEXT REFERENCES tasks(id),
  linear_updated_at TEXT NOT NULL,
  captured_json TEXT,                       -- at admission: {"sha256", "title", "description" (sha256s), "comments": [ids]}
  content_sha256 TEXT,                      -- latest poll, same rules
  changed_at TEXT, changes_json TEXT NOT NULL DEFAULT '[]',
  detached TEXT,                            -- why the issue no longer matches (U20)
  notified_json TEXT NOT NULL DEFAULT '[]', -- reasons already sent to Telegram (U17)
  first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX linear_issue_task ON linear_issues(task_id) WHERE task_id IS NOT NULL;
CREATE INDEX linear_issues_intake ON linear_issues(intake, first_seen_at);

CREATE TABLE linear_ops (
  id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES linear_issues(issue_id),
  task_id TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL,                       -- comment|state|attachment
  milestone TEXT NOT NULL,                  -- plan_approved|pr_opened|stopped
  op_key TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL,                      -- pending|attempted|succeeded|failed|uncertain|skipped
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
  request_json TEXT NOT NULL, receipt_json TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX linear_ops_due ON linear_ops(state, next_attempt_at);
CREATE INDEX linear_ops_task ON linear_ops(task_id);
```

Process state in `kv` (no events, like other bookkeeping): `linear.cursor`,
`linear.poll` (JSON: `last_ok_at`, `last_error`, `failures`, `backoff_until`,
`rate_remaining`, `rate_reset_at`, `auth_failed_fingerprint`, `viewer`).

Events (subject `linear`, id = issue UUID; same transaction as their row change):
`linear.seen`, `linear.intake` (state, reason), `linear.admitted` (task, via, evidence),
`linear.issue_changed`, `linear.detached`, `linear.op` (kind, milestone, state, attempts).

## 9. Configuration

`switchboard.yaml`:

```yaml
linear_config_dir: /srv/switchboard/linear   # unset: Linear is off
linear:
  label: switchboard          # the opt-in label (case-insensitive)
  poll_seconds: 60            # 15..3600
  auto_start: true            # L6; only for labels the operator added (require_own_label)
  require_own_label: true     # false: any labelled, assigned issue auto-starts
  max_open: 3                 # open Linear deliveries at a time (1..20)
  max_comments: 30            # in the brief (0..100)
  write_back: true            # comments and attachments at milestones
  write_state: true           # move issues forward (In Progress, In Review)
  started_state: In Progress
  review_state: In Review
```

`repos.yaml`: `linear_team` (existing), `linear_project` (new, optional). Both validated
(`^[A-Z][A-Z0-9]{0,9}$` for the team key; project 1..200 characters).

## 10. API, dashboard, CLI, doctor, Telegram, orchestrator

### 10.1 API (existing `/api` contract; OpenAPI regenerated)

- `GET /api/linear` → `LinearStatusOut {configured, signed_in, viewer, workspace, last_poll_at,
  last_error, backoff_until, next_poll_at, open, max_open, problems[], fix}` (cached 30 s like
  `/api/github`; never the key).
- `GET /api/linear/issues` → rows of `linear_issues` with their task status and PR link.
- `POST /api/linear/issues/{issue_id}/start` → admits a `needs_confirmation` row
  (`admitted_by=operator`, `via=api`); 409 if not in that state or no slot; 422 with
  "<reason>; fix: <fix>" on `AdmissionRefused`.
- `POST /api/linear/deliver {issue, start}` → the manual pick (§5.3).
- `POST /api/linear/poll` → poll now (returns the poll status; 409 while one runs).
- `POST /api/linear/ops/{op_id}/retry` → a `failed` op back to `pending`.
- `GET /api/tasks/{id}` gains `linear: LinearLinkOut | null` (identifier, url, intake,
  changed, changes, detached, ops[]).

### 10.2 Dashboard

- **Inbox "Needs you"**: `needs_confirmation` issues ("ENG-123 labelled by Ana — Start") and
  issues that cannot start (`unroutable`, `refused`) with their fix line.
- **TaskDetail**: the M4 Brief phase shows "From Linear ENG-123" (link), the changed/detached
  banner, and a "Linear" row per write-back op (state, attempts, Retry when `failed`).
- **Plan page**: the same banner above the sticky bar.
- **Settings → Linear**: status card (signed in as, workspace, last poll, backoff), the
  `switchboard linear login` fix line when off, the repo mapping table (team, project, label,
  state names found or missing), and "Poll now".
- **New task**: "From Linear" tab with the paste field.

### 10.3 CLI

`switchboard linear login|status|logout` (§3.3).

### 10.4 Doctor

| line | ok when | fix |
|---|---|---|
| `linear` | `linear_config_dir` unset (reports "off") or set | `switchboard linear login` |
| `linear env` | no `LINEAR_API_KEY` / `SWITCHBOARD_LINEAR_API_KEY` in the daemon env | remove it from the env file |
| `linear key` | dir 0700 and file 0600, daemon-owned, well-formed | `chmod`/`chown` lines, or `linear login` |
| `linear auth` | the `viewer` query answers | `switchboard linear login` |
| `linear mapping` | every `linear_team` exists in the workspace; the label exists; both state names exist in each mapped team | names the repo and the missing name |
| `worker linear dir` (server) | `sbworker` and `sbcodex` cannot list the dir (the M3c `probe` pattern) | `chmod 700` / `chown` |
| `codex read isolation` (laptop) | — (existing warning line names the Linear dir too) | — |

### 10.5 Telegram (U17)

- No new milestone messages. The "PR opened" notice is M4's.
- The plan gate message's first line becomes "Plan for ENG-123: <title>" for Linear tasks.
- One `notice` per issue per reason: "Linear ENG-123 was not started: <reason>. Fix: <fix>."
  (`unroutable`, `refused`) and "Linear ENG-123 was labelled by Ana; start it from the
  dashboard: <link>" (`needs_confirmation`). Deduplicated through
  `linear_issues.notified_json`.
- One notice per auth failure episode: "Linear rejected the API key; Switchboard stopped
  reading Linear. Fix: switchboard linear login".

### 10.6 Orchestrator

`deliver_linear_issue(issue: str, start: bool = false)`; its status snapshot gains
`linear: {open, max_open, waiting: [identifiers], needs_you: [identifiers]}`. No new wake
kinds; no issue text.

---

## 11. Recovery after a restart

| restarted during | recorded | recovery |
|---|---|---|
| a poll | cursor not advanced | the next poll repeats it; upserts and admission are idempotent |
| admission, after M4's transaction, before `linear_issues.task_id` | `task_sources` row | the next poll finds it by `(linear, uuid)` and adopts |
| a write-back op `pending` | request recorded | dispatched by the next pump |
| an op `attempted`/`uncertain` | sent, result unknown | reconciled first (comment by id, attachments by URL, issue state) |
| milestone reached, op not derived yet | workflow rows | derivation inserts it on the next pump |
| auth failure | `auth_failed_fingerprint` | stays paused until the key file changes |
| backoff | `backoff_until` | honoured after restart |

## 12. E2E scenarios (written first)

Conventions are M4's (§17 there): the real `build()` app in `TestClient`, real Core, SQLite,
git and the M4 pipeline; fakes only at external boundaries: M4's scripted runtimes, fake `gh`,
bare GitHub remote, direct check runner, injected clock — plus **`FakeLinear`**, an in-process
Linear GraphQL server behind `httpx.MockTransport` (U23) with a state object (viewer,
workspace, teams with states, labels, issues, comments, history, attachments) and fault
injection (rate limit with reset, 401, 5xx, timeout before and after applying a mutation).
Each scenario writes `tests/e2e/artifacts/m4l_*.e2e.json` (ids, UUIDs and SHAs aliased; times
never written), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

| # | scenario (`test_m4l_*.py`) | proves | artifact |
|---|---|---|---|
| 1 | **intake**: a labelled, assigned issue whose label the operator added → one poll → task + workflow + plan step; a second poll and a forced replay create nothing; an issue of an unmapped team → `unroutable` + one notice, then mapped in `repos.yaml` → admitted next poll; an issue labelled by another user → `needs_confirmation` + one notice → Start → admitted; `max_open: 1` → second issue `waiting_slot` until the first is cancelled; a pasted URL admits an unlabelled issue; `deliver_linear_issue(start=true)` from a `run_idle` wake drafts only | U1, U2, U7, U11, U12, U18 | `m4l_intake` |
| 2 | **brief**: the brief has title, description, comments with authors, the operator marked "(you)", Switchboard's own comments excluded, caps applied ("earlier comments omitted"); the Planner's prompt holds the issue text only inside the `brief_linear_issue_untrusted` fence (an injected `<<<END DATA …>>>` is neutralised) and the plan run is `read_only`; an edit of the description after capture → banner with `description`, no new step; the issue moved to Done → `detached` banner, delivery continues | U9, U10, U20, §7.1 | `m4l_brief` |
| 3 | **write-back**: plan approved → exactly one comment and the issue "In Progress"; the delivery runs to a PR → attachment, comment, "In Review"; `FakeLinear` loses the comment answer after applying it → `uncertain` → reconcile adopts (one comment); a restart with an op `attempted` → adopted, not repeated; Telegram texts are exactly [plan gate "Plan for ENG-1: …", "PR opened: …"]; a second world takes the cap's `publish_draft` → attachment + "draft, not approved" comment, no state change; a third cancels after approval → one "stopped" comment | U13-U16, U21, L5 | `m4l_writeback` |
| 4 | **resilience**: `RATELIMITED` with a reset → no calls until the reset (clock), cursor unchanged; three 5xx → backoff 60/120/240 s; Linear down during write-back → the delivery still ends `delivered`, ops `pending` → recovered later; 6 failures → `failed` → `POST /api/linear/ops/{id}/retry` → succeeded; a team without "In Review" → `skipped` with the reason; an issue someone moved to Done → state op `skipped` | U4, U14, U15, §6.3 | `m4l_resilience` |
| 5 | **auth and secrecy**: no `linear_config_dir` → Linear off, `/api/linear` says how to turn it on; a 401 → polling stops, one notice, `GET /api/linear` `signed_in: false` with the fix; writing a new key file resumes; the key appears nowhere in: worker `RunSpec` env, Claude options env, Codex env, `sandbox_deny_read()` covers the dir, check-worker launch env, events, `linear_ops`, logs captured by `caplog`, API responses | U5, L7 | `m4l_auth` |

**Browser flow** (`web-ui/e2e/m4l.spec.ts` + `tests/e2e/m4l_server.py`, phone and laptop
viewports): Settings → Linear shows "signed in as Mustafa"; the inbox shows "ENG-2 labelled by
Ana — Start"; Start → the plan gate in "Needs you" reads "Plan for ENG-2"; approve on the
phone → the task page shows "From Linear ENG-2" and a Linear row "comment: plan approved ·
succeeded"; after the scripted delivery, "PR #1" and the attachment row. Screenshots
`m4l-inbox.png`, `m4l-task.png`, and an artifact `m4l_browser.e2e.json`.

## 13. Live checklist (opt-in `-m live`, recorded in the M4L execution record)

Against a scratch Linear workspace with a personal key (never the operator's production
workspace unless they choose it): (a) `viewer`, the discovery query with `isMe`, the label
filter and `updatedAt` (shapes and filter semantics); (b) `comments(last:)` ordering and
`history(last:)` with `addedLabelIds` and `actor`; (c) `commentCreate` with a client id, a
second create with the same id refused, `comment(id:)`; (d) `attachmentCreate` twice with
one URL → one attachment; (e) `issueUpdate` state; (f) a 401 and the rate-limit headers'
names; (g) the doctor lines on the host as the daemon user. Real output only, never invented.

## 14. Interfaces with M4 (fenced edits, `# M4L Task <n>`)

| M4 file (M4 plan names) | M4L change |
|---|---|
| `workflow/intake.py` | `BriefMessage.author: str | None = None`; `Brief.external_label: str | None = None` (in `to_json`); `Brief.markdown()` renders `linear_description`/`linear_comment`; `admit_delivery` passes `linear_id=brief.external_label` when `source == "linear"`; `register_source(source)` adds to `SOURCES` (M4 has a module dict) |
| `workflow/prompting.py` | `BRIEF_LABELS = {"conversation": "brief", "form": "brief", "linear": "brief_linear_issue_untrusted"}`; the composers' `brief` fence label comes from the brief's source (`brief_source` keyword, default `"conversation"`); templates unchanged |
| `workflow/agent_steps.py` | passes `brief_source` (from `task_sources.source`) to the composers |
| `workflow/body.py` / `publication.body_rows` | identity line "brief source linear ENG-123 (<url>)" |
| `channels/render.py` `render_workflow_question` | first line "Plan for ENG-123: <title>" when `task.linear_id` |
| `config.py` | `Settings.linear_config_dir`, `Settings.linear`, `RepoConfig.linear_project`; `Config.sandbox_deny_read()` adds the dir |
| `runtimes/env.py`, `activity.py` | scrub `LINEAR_*`/`SWITCHBOARD_LINEAR_*`; redact `lin_api_…`/`lin_oauth_…` |
| `deploy/check-worker` | default `SB_MASK_DIRS` adds `/srv/switchboard/linear` |
| `app.py` | `build(..., linear_transport=None, linear_autopoll=True)`; the Linear loop; `register_source(LinearSource(...))` |
| `orchestrator/tools.py`, `policy.py`, `prompt.py`, `core/snapshot.py` | `deliver_linear_issue`; snapshot `linear` |
| `web/api.py`, `web/models.py` | `TaskDetailOut.linear`; include `linear_router` |

If M4's code differs from these names when M4L starts, the plan's tasks say to find the named
behaviour (e.g. "the place `admit_delivery` inserts the task") and keep the intent; the code
wins.

## 15. Risks

| risk | mitigation |
|---|---|
| Linear's GraphQL shapes or filter semantics differ from the plan (written without live access) | Strict parsing fails closed with a reason; the fake mirrors the documented schema; the live checklist (§13) runs before the first real use; all queries live in one module |
| A teammate's text steers the Planner | Data fence labelled untrusted; read-only Planner; plan gate; no capability from prompts (§7) |
| A teammate assigns and labels many issues | `needs_confirmation` (not auto-start); `max_open`; one notice per issue |
| The operator's own label on a hostile issue (copied text) | Same as chat intake: read-only planning and the plan gate |
| Linear down or rate limited | Backoff, cursor held, outbox retries; deliveries never wait on Linear |
| Comments authored as the operator | First line "Switchboard"; only three milestones; the operator can turn write-back off |
| Wrong state names per team | Resolved per team; missing → skipped with reason; doctor and `linear status` list them |
| Key leak through a worker | Scrubbed env, `denyRead`, 0700/0600, check-worker mask, redaction; E2E 5 asserts each |
| History page too short to find the label add | Fail closed to `needs_confirmation` |

## 16. Divergences from earlier documents (recorded, not silent)

1. Roadmap M4L and the M4 spec's closing note said "Linear state is never changed" and
   "nothing starts because an issue was assigned". The operator's M4L intent (L1, L2, L6)
   replaces both: Switchboard moves issues forward to In Progress / In Review (§6.3), and the
   operator's own label (not the assignment) starts planning (§5.1). The roadmap is updated.
2. The 2026-09-30 design said "Secrets (Telegram bot token, Linear API key) come from
   environment variables". M4L stores the Linear key in a daemon-only file like gh (L7, U5);
   a `LINEAR_API_KEY` in the daemon environment is a doctor failure.
3. The 2026-09-30 design's `list_linear_assigned()` and `link_linear(task_id, linear_id)`
   orchestrator tools are replaced by `deliver_linear_issue` (§10.6); linking a manual task to
   an issue is not in M4L.
