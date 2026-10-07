<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 010: GitHub Issues intake

Task t_ae1f149a58ea · done

I didn't write `.switchboard/` or any other file, and ran no git commands, because the operator's mid-run message asked for strictly read-only work. The design and the plan are both below. I classed this as architectural work (a new intake source, a migration, and new API, dashboard and CLI surfaces), so it gets a design and then a plan.

I read follow-ups 010 and 011, the follow-ups README, the M4L Linear design and plan, `workflow/intake.py`, the `linear/` package, `core/github.py`, `workflow/github_pr.py`, `workflow/body.py`, the M4L commit-message refusal in `workflow/gitops.py` and `core_steps.py`, `core/models.agent_title`, the migrations, `app.py` and `tests/fakes/fake_gh.py`.

---

# Part 1: Design. M4G, GitHub Issues intake

## What the operator asked for

Follow-up 010 says: "same path as Linear, so Symphony doesn't own that surface." Done means:
- A `GitHubIssuesSource` behind `IntakeSource`.
  - It picks up issues by label plus assignee, and checks who added the label from the issue's history.
  - Issues labelled by someone else need the operator's confirmation.
  - Agents get a fenced brief and a title Switchboard writes.
- A journaled outbox for write-back: comments, a "PR opened" link, and closing the issue through the PR.
- Closing words that point at other issues are broken, so they can't close those issues.
- The gh token stays on the host, as today.
- It reuses M4L's poller, outbox and E2E patterns.

**Success:** an issue in an enabled repo becomes the same M4 `deliver` pipeline a Linear issue does (plan → plan gate → build → validate → review → PR). The PR closes the issue when merged, and nothing in agent text can close any other issue.

## What the code already gives us

| Need | Already there |
|---|---|
| Intake seam | `workflow/intake.py`: `IntakeSource` (`name`, `secret_envs`, `secret_dirs`, `capture`, `on_delivered`), `register_source` (it refuses a source that doesn't declare its secrets), `admit_delivery`, and `task_sources(source, external_ref)` uniqueness |
| gh token on the host | `core/github.py` `GitHubAuth`: pinned `GH_CONFIG_DIR`, token envs dropped, stderr never echoed. `GH_*`/`GITHUB_*` are already scrubbed from workers and the gh dir is on the deny-read list. **No new secret is needed.** |
| `#123`, `@x`, `github.com/`, `GH-1` broken in agent text in the PR body | `body.neutralise` (zero-width joiner) |
| A model for "commit messages must not name other issues" | M4L `gitops.other_linear_refs`, the `FreezeRefusal("linear_refs")` refusal and `FIXUP_KINDS["linear_refs"]` |
| Title Switchboard writes for agents | `core.models.agent_title` (today: `Linear issue ENG-1` when `tasks.linear_id` is set) |
| Untrusted fence label per source | `prompting.BRIEF_LABELS` |
| Poller, outbox and fake patterns | `linear/intake.py`, `linear/outbox.py`, `tests/fakes/fake_gh.py` (subprocess fake with a state file and forbidden-command tracking) |

**One gap found in M4 today.** Nothing checks GitHub closing keywords in agent commit messages. A builder commit that says `fixes #7` closes issue 7 when it lands on the default branch, and that is true for every delivery, not only issue deliveries. Issue intake makes this more likely, because issue text can ask for it. The design closes that gap.

## Approaches

**A. A parallel `github_issues/` package that mirrors M4L's structure (recommended).** It uses the same states, journal and fake approach, adapted to GitHub. Only functions that are truly identical (backoff, notify-once, text helpers) get shared. The Linear code stays as it is.
- For: low risk to the hardened Linear code, and both packages can be reviewed the same way.
- Against: some code looks similar in two places.

**B. A generic `tracker/` framework that Linear and GitHub both plug into.**
- For: DRY.
- Against: it refactors about 1,800 lines of reviewed Linear code (`intake.py` 1209 lines, `outbox.py` 629). Linear has state transitions and attachments that GitHub doesn't have. The risk of breaking Linear is high for the gain.

**C. GitHub webhooks.** Rejected. The Tailscale-only rule allows no public endpoint, the same reasoning as M4L U3.

I recommend **A**. A later follow-up can pull out a `tracker/` base once two working examples show what is actually shared.

## Decisions made unattended. Please review (G1 to G20)

| # | Question | My pick | Alternatives |
|---|---|---|---|
| G1 | Which issues are picked up? | Open issues (not PRs) in an enabled repo that carry label `github_issues.label` (default `switchboard`) **and** are assigned to the operator's login | (b) any labelled issue: too broad; (c) a GitHub Project board column: more API surface |
| G2 | Who is "the operator" on GitHub? | `github_issues.operator_login` (default: the gh login from `gh api user`). This matters when the gh account is a bot (`sb-bot`) and the operator labels from their personal account | Only the gh login: provenance would always fail when the gh account is a bot |
| G3 | Routing | **The issue's own repo.** Only repos with `github_issues: true` in `repos.yaml` and a `github` slug are polled. That flag is the per-repo allowlist. No issues from other repos | A central inbox repo plus `repo:<alias>` labels: anyone who can label could route work |
| G4 | Transport | **`gh api` subprocess** through the existing `GitHubAuth` and `Runner`, REST, `--include` for status and headers. Core never holds the raw token | (b) httpx with the token read from gh's `hosts.yml`: Core would hold the raw token; (c) `gh api graphql`: fewer calls, but harder to fake and to classify errors |
| G5 | Polling | Every 60 s (15..3600), per enabled repo: `GET /repos/{slug}/issues?state=open&labels=…&assignee=…&since=<cursor-5m>&sort=updated&direction=asc&per_page=50`, up to 4 pages. A cursor per repo, advanced only after a fully successful poll | ETag/`If-None-Match` (a 304 doesn't count against the rate limit) as a later optimisation |
| G6 | Errors and backoff | Same classes as M4L §2.3. Primary rate limit (`x-ratelimit-remaining: 0` with a reset time) and secondary rate limit (`retry-after`) wait until the reset. 5xx, timeout or unparseable answer: back off ×2 up to 30 min. **401 or "Bad credentials": pause polling and write-back** until the gh `hosts.yml` changes (stat fingerprint) or the operator runs `switchboard github login`; one notice per pause. 404, 410 or 422: a definite refusal for that one operation | Stop on any error until the operator acts |
| G7 | Identity | `task_sources(source='github_issue', external_ref=<issue node_id>)`, so a transferred issue keeps its id. Display label `owner/repo#12`. New column `tasks.github_issue` for display and for `agent_title` | Unique `(slug, number)`: breaks on transfer |
| G8 | Re-delivery | One delivery per issue, ever (M4L U8) | A "Deliver again" action: a later follow-up |
| G9 | Brief | Snapshot at admission: title, body, the newest 30 comments, each with login, `author_association` and "(you)"/"(bot)". Switchboard's own comments are left out. Caps: body 20,000, comment 4,000, total 30,000 characters | — |
| G10 | Comments from non-collaborators | **`github_issues.comments_from: collaborators`** (default): only OWNER, MEMBER, COLLABORATOR comments and the operator's own are kept, with "(N comments from non-collaborators omitted)". `all` is an option | `all` by default: on a public repo anyone on the internet could write into the brief |
| G11 | Hidden content | **HTML comments (`<!-- … -->`) are removed from the issue body and comments**, with a "(hidden HTML comment removed by Switchboard)" note. GitHub doesn't show them to the operator, but an agent would read them (this ties in with follow-up 014) | Keep them as written |
| G12 | Auto-start | Yes, when `auto_start` is on and the **newest `labeled` event for the label** in `GET /issues/{n}/events` has `actor.login == operator_login`. Otherwise the issue needs confirmation (a dashboard Start button and one Telegram notice). Events unreadable, or more than 3 pages: fail closed | Auto-start any labelled and assigned issue |
| G13 | Capacity | `github_issues.max_open: 3`, counted separately from Linear's `max_open`. Further issues wait for a slot and no task is created | One shared tracker cap |
| G14 | Title agents see | `agent_title` returns `GitHub issue owner/repo#12` (written by Switchboard) when `tasks.github_issue` is set. The issue's title travels only inside the fence. The task title (dashboard, PR title) is the cleaned issue title, ≤ 200 characters, and is neutralised in the PR title as today | — |
| G15 | Write-back milestones | Comments only: **plan approved** (plan summary in a fenced block, up to 10 acceptance criteria), **PR opened** ("Pull request opened: #34; this issue closes when it is merged", or "draft, not approved by review", or "will not close automatically: base `x` is not the default branch `main`"), and **stopped** (after an earlier write-back). No label or state edits, and **Switchboard never closes or edits an issue itself** | A `switchboard:in-progress` label: more mutation surface |
| G16 | "PR link" and closing | The PR body gets a Switchboard-written line above the identity block: `Closes #12` (same repo, not neutralised, written once). GitHub then links the PR in the issue's Development sidebar and closes the issue on merge. **A not-approved draft (M4 D12) gets `Refs #12` instead.** `close_via_pr: false` writes `Refs #12` always | Always `Closes`: the closing would then rest only on the operator's merge |
| G17 | Exactly-once comments | GitHub has no client-chosen comment id, so the body ends with the marker `<!-- switchboard:op <op_key> -->`. To reconcile, list the issue's comments `since=<op.created_at − 1 min>` written by the gh login and look for the marker; a match is adopted. Journal: `pending → attempted → succeeded / failed / uncertain / skipped`, with M4L's backoff (1, 2, 4, 8, 16 min, failed after 6 attempts) and a Retry action | Fire-and-forget |
| G18 | Closing words aimed at other issues | (a) PR body: agent text is already neutralised. The E2E test pins `Fixes #7`, `closes o/r#3` and issue URLs. (b) **Commit messages: a new freeze refusal `github_refs` for every delivery**: a closing keyword followed by `#N`, `owner/repo#N`, `GH-N` or a github.com issue URL other than the delivery's own issue sends the builder a fix-up prompt to reword the commits (like `linear_refs`). (c) Write-back comments go through `body.neutralise` | (b) only for issue deliveries: leaves the M4 gap open for every other delivery |
| G19 | Issue edited, closed, unassigned, unlabelled or transferred during a delivery | The same as M4L U10/U20: show a banner, never act. A transferred issue (`repository_url` changed) is marked detached | Cancel or pause the delivery |
| G20 | Name and where the code lives | Milestone **M4G**. Package `switchboard/github_issues/` (`models`, `api`, `brief`, `records`, `writeback`, `outbox`, `intake`), plus `web/github_issues_api.py` and `switchboard github issues status` in `github_cli.py` | — |

## Design in sections

**Data flow.**
1. `GitHubIssuesIntake.poll_once` (every 60 s) loops over the enabled repos and lists issues updated since that repo's cursor, recording each one (upsert into `gh_issues`).
2. For each issue it checks for a free slot and who added the label, then fetches the detail (issue, comments, events).
3. `brief.capture` builds a `Brief(source="github_issue")`, which goes to `admit_delivery`.
4. The M4 engine runs unchanged.
5. `writeback.desired_ops` derives the comments the delivery's recorded state calls for, and `GhIssueOutbox.pump` sends them with `POST /issues/{n}/comments`.
6. Publication adds `Closes #N` to the PR body.

**Intake states** (the same as M4L §1.3, minus routing): `new`, `waiting_slot`, `needs_confirmation`, `refused`, `admitted`, `closed`. The state `unroutable` only happens when someone manually picks an issue from a repo that isn't enabled; that pick is refused with the fix "set `github_issues: true` on the repo".

**Data model, migration 11** (additive, after M5's version 10):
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
  notified_json TEXT NOT NULL DEFAULT '[]', first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX gh_issue_task ON gh_issues(task_id) WHERE task_id IS NOT NULL;
CREATE INDEX gh_issues_intake ON gh_issues(intake, first_seen_at);
CREATE INDEX gh_issues_slug ON gh_issues(slug, number);
CREATE TABLE gh_issue_ops (
  id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES gh_issues(node_id),
  task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,      -- comment
  milestone TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
  request_json TEXT NOT NULL, receipt_json TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX gh_issue_ops_due ON gh_issue_ops(state, next_attempt_at);
```
The `kv` table gets `github_issues.cursor.<alias>` and `github_issues.poll`. Events use the subject `gh_issue`: `seen`, `intake`, `admitted`, `issue_changed`, `detached`, `op`.

**Config.**
```yaml
github_issues:            # needs gh_config_dir; off unless enabled
  enabled: false
  label: switchboard
  operator_login: null    # default: the gh login
  poll_seconds: 60
  auto_start: true
  require_own_label: true
  max_open: 3
  max_comments: 30
  comments_from: collaborators   # or: all
  write_back: true
  close_via_pr: true
# repos.yaml, per repo:
  github_issues: true     # allowlist; needs `github: owner/name`
```

**Security.**
- Issue text reaches agents only inside the `brief_github_issue_untrusted` fence.
- The planner runs read-only and the plan gate is always the operator's.
- The orchestrator and Telegram see only `owner/repo#N` plus `agent_title`.
- The API wrapper exposes GET calls plus exactly one POST path (`repos/{slug}/issues/{n}/comments`). Any other method or path is a programming error, and a test asserts it.
- `GitHubIssueSource.secret_envs` is `core.github.TOKEN_ENVS` and `secret_dirs` is `(gh_config_dir,)`, so M4S's tracker-token canary test covers it automatically.

**Surfaces.**
- API `/api/github-issues`: status, issues, start, deliver, poll, op retry.
- `TaskDetailOut.github_issue`.
- Dashboard: a Settings card, inbox items for issues needing confirmation or refused, the task and plan banners, a row per write-back op, and a "From GitHub issue" tab.
- Orchestrator: `deliver_github_issue(issue, start=false)`, which only starts during a user-message wake. Its snapshot gets `github_issues: {open, max_open, waiting, needs_you}`.
- Telegram: the plan-gate head reads `Plan for GitHub issue o/r#12`. One notice per issue that cannot start, and one per auth pause.
- Doctor `github issues` line, per enabled repo: `has_issues`, the label exists, `operator_login` exists, `permissions` from `GET /repos/{slug}`, and whether `default_branch` equals the repo's base.

## Acceptance criteria

1. A labelled issue assigned to the operator, labelled by the operator, in an enabled repo, becomes one task with a plan step after one poll. Replays, the cursor overlap and a crash between admission and recording the task id create no second task.
2. An issue labelled by anyone else, or whose label history can't be read, needs confirmation: one notice, a Start button, and no task until Start is pressed.
3. A repo without `github_issues: true` is never polled, and a manual pick from it is refused with the fix.
4. The planner prompt holds issue text only inside the untrusted fence. HTML comments are removed, comments from non-collaborators are left out by default, and Switchboard's own comments are left out.
5. The plan comment, the PR comment and the stopped comment are each posted exactly once, even after a lost answer or a restart while an op is `attempted`.
6. The PR body has exactly one Switchboard-written `Closes #N` (or `Refs #N` for a not-approved draft), and no agent text in it can close or cross-link another issue.
7. A commit message that would close another issue is refused at freeze with a fix-up prompt, for every delivery.
8. GitHub rate limits, outages and 401s never fail or stall a delivery. Polling backs off or pauses, and pending ops are sent later.
9. The token appears nowhere: worker env, sandbox, events, ops, logs, API responses.
10. Every scenario writes a deterministic `tests/e2e/artifacts/m4g_*.e2e.json`.

## Risks

| Risk | Mitigation |
|---|---|
| The REST shapes or the `gh api --include` output on errors differ from what I assumed | Strict parsing that fails closed, one module for all calls, and a live checklist on a scratch repo before first use |
| Closing keywords only act when the PR targets the default branch | The PR comment says so, and doctor flags a base that differs |
| Squash merges copy commit messages into the merge commit | The G18(b) commit refusal covers it |
| Public-repo injection | Fence, `comments_from: collaborators`, hidden-comment removal, read-only planner, plan gate |
| A comment marker edited away by a maintainer | Reconcile then finds nothing and posts again: at most one duplicate, only after a lost answer. Accepted |
| A second tracker raises the token's rate use | About 1 request per enabled repo per minute, far under 5,000 an hour; `x-ratelimit-remaining` is recorded and honoured |

---

# Part 2: Implementation plan. M4G GitHub Issues intake

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Tasks in the same wave run in parallel, one worktree each.

**Goal:** GitHub issues the operator marks or picks become M4 `deliver` tasks with an untrusted fenced brief. Write-back is exactly-once comments, and the PR closes the issue while no agent text can close any other issue.

**Architecture:** A new package `switchboard/github_issues/` that mirrors `switchboard/linear/`, calling `gh api` through `GitHubAuth`. Migration 11 adds `gh_issues`, `gh_issue_ops` and `tasks.github_issue`. M4 files get small fenced edits (`# M4G Task <n>`).

**Tech stack:** Python 3.13, asyncio, sqlite3, FastAPI, pydantic v2, the existing `gh` runner and `fake_gh.py`, React/TS/Vite, Playwright. No new dependency.

**Spec:** Part 1 above, to be saved later as `docs/superpowers/specs/2026-10-07-switchboard-m4g-github-issues-design.md`.

## Global constraints
- Never delete files, rows or branches. States only move forward. Migration 11 is additive.
- Core is the only SQLite writer. Each state change and its event share one `core.tx()`, with compare-and-set. SQLite stays on the event loop; `gh` runs as a subprocess through `Runner`.
- The token stays inside gh: Core never reads `hosts.yml` contents, only a stat fingerprint for the auth pause. `gh` stderr is never echoed.
- Exactly one mutation exists: `POST repos/{slug}/issues/{n}/comments`.
- Issue text reaches agents only inside the `brief_github_issue_untrusted` fence.
- GitHub never blocks M4.
- Tests follow AGENTS.md: write down failure modes first, then failing tests before code. E2E is the main test mechanism. Artifacts are `m4g_*.e2e.json`, rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- Fence every shared-file edit. Run from `switchboard/`: `uv run pytest -q` and `uv run ruff check .`. Frontend: `npm test && npm run build`.
- Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review focus
1. **A second delivery, or one admitted without the operator:** a replayed poll, the cursor overlap, a Start racing a poll, a teammate's label, more than 300 label events. Expected: adoption on `IntegrityError`, failing closed to needs-confirmation. Tests in T6 and T12.
2. **An issue closed by mistake:** `fixes #7` in a commit, a plan summary, a verdict note or a file path; `Closes` on a not-approved draft; `Closes` written twice. Tests in T5 and T13.
3. **Duplicate comments:** a lost POST answer, a restart while `attempted`, re-derivation, a `since` window that skips the comment. Tests in T7 and T13.
4. **Public-repo injection:** hidden HTML comments, fence delimiters inside the issue, a 5 MB body, 500 comments, drive-by comments. Tests in T3 and T12.
5. **GitHub trouble:** a primary or secondary rate limit, a 5xx storm, a 401 after a token change, a 3 MB answer, the issues list returning PRs. Tests in T2, T6 and T13.

## File structure
- **Create:** `src/switchboard/github_issues/{__init__,models,api,brief,records,writeback,outbox,intake}.py` and `src/switchboard/web/github_issues_api.py`.
- **Tests to create:**
  - unit: `tests/test_m4g_{migration,api,brief,writeback,seams,intake,outbox,doctor}.py`, `tests/test_api_github_issues.py`
  - E2E: `tests/e2e/{m4g_harness.py,test_m4g_harness_smoke.py,test_m4g_intake.py,test_m4g_brief.py,test_m4g_writeback.py,test_m4g_resilience.py,m4g_server.py}`
  - live: `tests/live/test_m4g_live.py`
- **Modify (fenced):** `core/migrations.py`, `config.py`, `core/models.py` (`agent_title`, `Task.github_issue`), `workflow/intake.py`, `workflow/prompting.py`, `workflow/body.py`, `workflow/publication.py`, `workflow/gitops.py`, `workflow/core_steps.py`, `channels/render.py`, `doctor.py`, `github_cli.py`, `app.py`, `orchestrator/{tools,policy,prompt}.py`, `core/snapshot.py`, `web/{api,models}.py`, `tests/fakes/fake_gh.py`, and the web-ui pages as in M4L Task 12.

## Waves
```
w0  T1
w1  T2  T3  T4  T5                (each needs T1)
w2  T6 ◄ T2 T3 T4   T7 ◄ T2 T4   T8 ◄ T2
w3  T9 ◄ T5 T6 T7   T10 ◄ T6 T7   (T9 first: owns app.py)
w4  T11 ◄ T10   T12, T13 ◄ T9 T10
w5  T14 ◄ T11 T9, then T15 (last)
```
Gate after each wave: the full suite green on the merged branch.

---

### Task 1: Migration 11, config, models, M4 seams (w0)
**Files:** `core/migrations.py` (append version 11 with the SQL above), `config.py`, `core/models.py`, `workflow/intake.py`, `workflow/prompting.py`. Tests: `tests/test_m4g_migration.py`, `tests/test_m4g_seams.py`.

**Produces:**
- `GitHubIssuesSettings` (fields as in the config block), `Settings.github_issues`, `RepoConfig.github_issues: bool = False`
- `Task.github_issue: str | None`
- `agent_title(task)` → `"GitHub issue o/r#12"`
- `Brief.source` Literal gains `"github_issue"`
- `admit_delivery` sets `tasks.github_issue = brief.external_label` when `source == "github_issue"`
- `BRIEF_LABELS["github_issue"] = "brief_github_issue_untrusted"`

**Steps:**
- [ ] Write the failing tests:
  - a migration from v10 to v11 keeps existing rows, and `PRAGMA user_version == 11`
  - config refuses `github_issues.enabled: true` without `gh_config_dir` ("set gh_config_dir (switchboard github login)")
  - config refuses `github_issues: true` on a repo without `github`
  - `poll_seconds` outside 15..3600 is refused
  - `agent_title` of a task with `github_issue="acme/web#12"` returns `GitHub issue acme/web#12`, and a malformed value returns `GitHub issue`
  - `BRIEF_LABELS` maps the new source
  - `admit_delivery` with a `github_issue` brief stores the column
- [ ] Run `uv run pytest tests/test_m4g_migration.py tests/test_m4g_seams.py -q` and confirm they FAIL.
- [ ] Implement. `GITHUB_ISSUE_LABEL_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}#[0-9]{1,7}$")` guards `agent_title`.
- [ ] Run them to PASS, then the full suite (M4L's `agent_title` tests must stay green).
- [ ] Commit: `feat(m4g): migration 11, settings and brief seams`.

### Task 2: The `gh api` client and the fake (w1)
**Files:** `github_issues/models.py`, `github_issues/api.py`, `tests/fakes/fake_gh.py` (a fenced `# M4G Task 2` block). Test: `tests/test_m4g_api.py`.

**Produces:**
- `IssuesApi(auth: GitHubAuth, runner: Runner)` with:
  - `async list_updated(slug, *, label, assignee, since: str | None, page: int) -> list[GhIssue]` (PRs dropped)
  - `async issue(slug, number) -> GhIssue`
  - `async comments(slug, number, *, since=None, page=1) -> list[GhComment]`
  - `async label_events(slug, number, *, max_pages=3) -> list[GhLabelEvent] | None` (None when too many)
  - `async repo_meta(slug) -> RepoMeta(default_branch, has_issues, permissions)`
  - `async create_comment(slug, number, body) -> GhComment`
  - `async viewer_login() -> str`
- Errors: `GhIssuesError` with subclasses `AuthError`, `RateLimited(reset_at)`, `Unavailable`, `Rejected(status)`, `Uncertain`.

**Classification** (from the `--include` status line and headers):

| Answer | Class |
|---|---|
| 2xx with JSON | ok |
| 401, or a body message "Bad credentials" | `AuthError` |
| 403/429 with `x-ratelimit-remaining: 0` | `RateLimited(x-ratelimit-reset)` |
| 403/429 with `retry-after` | `RateLimited(now + retry-after)` |
| other 403, 404, 410, 422 | `Rejected(status)` |
| 5xx, timeout, not JSON, more than 2 MB | `Unavailable` for GET, `Uncertain` for the POST |

Every call is `gh api --include --method=<M> -H Accept:application/vnd.github+json -H X-GitHub-Api-Version:2022-11-28 <path>`. The POST passes `--input=<tmpfile>`, never `-f body=…`, so the text can't be read as a flag.

**Fake `gh`** (state keys `issues`, `comments`, `events`, `repo_meta`, `issues_write: bool`, `fail.issues: {list|issue|comments|events|post: "ratelimit"|"secondary"|"401"|"500"|"timeout_after_post"|"garbage"}`):
- answers the paths above, with `--include` output
- `POST …/comments` is allowed only when `issues_write` is true; anything else non-GET stays forbidden, and `issue close|edit|comment` stay forbidden

**Steps:**
- [ ] Write the failure modes as tests first, one per row of the table, plus:
  - a PR inside the list is dropped
  - a node id that isn't a string fails parsing
  - a URL outside `https://github.com/<slug>/issues/` is `Rejected("MALFORMED")`
  - no error message contains a fake `ghp_` canary or stderr
  - `create_comment` with any other path raises `ValueError`
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Commit.

### Task 3: Brief, provenance, change parts (pure) (w1)
**Files:** `github_issues/brief.py`. Test: `tests/test_m4g_brief.py`.

**Produces:**
- `issue_title(i) -> str`
- `parse_issue_ref(text, repos) -> tuple[str, int]`: accepts `o/r#12`, `alias#12` and `https://github.com/o/r/issues/12`; anything else raises `ValueError`
- `label_added_by(events, label) -> GhLabelEvent | None`: the newest `labeled` event for the label, casefolded
- `strip_hidden(text) -> tuple[str, int]`
- `included_comments(...)`
- `capture(issue, comments, *, repo, operator_login, gh_login, own_markers, max_comments, comments_from, now) -> Brief`
- `content_parts(...)`, `diff_parts(...)`

**Rules:**
- `request = f"GitHub issue {slug}#{n}: {short_title}. {url}"`
- author shown as `login (member)`, `login (you)` or `login (bot)`, with parentheses stripped from the login first so nobody can call themselves "(you)"
- HTML comments removed, including unclosed ones (cut to the end of the text)
- caps: 20k / 4k / 30k characters
- comments carrying a Switchboard op marker from `gh_login` are excluded

**Steps:**
- [ ] Write the failing tests:
  - an unclosed `<!--` is removed to the end of the text
  - a fence delimiter in the body is kept verbatim (the fence does the neutralising, tested in T12)
  - a login named `x (you)` is shown as `x you`
  - `comments_from=collaborators` drops `NONE` and `FIRST_TIME_CONTRIBUTOR` and writes the omitted note
  - an event list with a later `unlabeled` and then a re-`labeled` by someone else gives that someone else
  - `None` events means not verified
  - each ref form parses, and `o/r#12x` is refused
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Commit.

### Task 4: Write-back derivation and comment text (w1)
**Files:** `github_issues/writeback.py`. Test: `tests/test_m4g_writeback.py`.

**Produces:**
- `OpSpec(kind, milestone, op_key, request)`
- `desired_ops(core, task_id) -> list[OpSpec]`, derived from `approved_plan_id`, a delivered workflow with a succeeded `pr` publication op, or a `cancelled`/`manual` workflow after a plan_approved op
- `op_key = f"comment:{node_id}:{milestone}"`
- `marker(op_key) = f"<!-- switchboard:op {op_key} -->"`
- `render_comment(milestone, *, plan_summary, criteria, pr_url, pr_number, draft, not_approved, base, default_branch, task_id, dashboard_url) -> str`
  - first line `**Switchboard**`, marker last
  - agent text passes through `body.neutralise` inside a fence, using `body._fenced` (made public as `body.fenced` in T5)

**Steps:**
- [ ] Write the failing tests:
  - a plan summary with `Fixes #7 @alice https://github.com/o/r/issues/9` renders with joiners and no live reference
  - `write_back: false` derives nothing
  - deriving twice gives the same keys
  - "stopped" without an earlier op gives nothing
  - base ≠ default branch adds the "will not close automatically" line
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Commit.

### Task 5: M4 seams for closing words (w1)
**Files:** `workflow/body.py`, `workflow/publication.py` (`body_rows`), `workflow/gitops.py`, `workflow/core_steps.py`, `workflow/prompting.py` (`FIXUP_KINDS["github_refs"]`), `channels/render.py`. Test: `tests/test_m4g_seams.py` (appended).

**Produces:**
- `BodyInputs.closes: tuple[str, int] | None`, where the string is `"Closes"` or `"Refs"`. `render` writes `f"{word} #{n}"` as the body's first line, raw, never neutralised.
- `body_rows` sets it for `github_issue` sources: `Refs` when not approved or when `close_via_pr` is false.
- The identity line reads `brief source github_issue o/r#12`.
- `gitops.other_github_closes(text, *, own: tuple[str, int] | None, slug: str) -> list[str]`, built on:
```python
_CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+"
    r"((?:[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})?#[0-9]{1,7}"
    r"|gh-[0-9]{1,7}"
    r"|https?://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/issues/[0-9]{1,7})"
)
```
  It normalises each match to `slug#n` and drops the delivery's own issue.
- `core_steps` freeze raises `FreezeRefusal("github_refs", "commit messages must not close other issues: …")` for **every** delivery.
- The plan-gate head reads `Plan for GitHub issue o/r#12`.

**Steps:**
- [ ] Write the failing tests:
  - a body without `closes` is byte-identical to today's (golden check)
  - `Closes #12` appears exactly once and before `<details>`
  - agent text `Closes #12` in a summary is still broken
  - each of `fixes #7`, `Fixes: o/r#7`, `resolved GH-7`, `closes https://github.com/o/r/issues/7` is caught
  - a bare `#7`, `prefix #7` and the own issue pass
  - a Linear delivery still gets `linear_refs` first
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Run the full suite: the M4, M4L and M5 artifacts must not change.
- [ ] Commit.

### Task 6: The poller (w2)
**Files:** `github_issues/records.py`, `github_issues/intake.py`. Test: `tests/test_m4g_intake.py`.

**Consumes:** T2, T3, T4. **Produces:**
- `GitHubIssueSource` (name `github_issue`, `secret_envs = core.github.TOKEN_ENVS`, `secret_dirs = (gh_config_dir,)`, `on_delivered` kicks the pump)
- `GitHubIssuesIntake(core, config, engine, api_factory, clock)` with `poll_once(force=False) -> PollStatus`, `forever()`, `kick()`, `start_issue(node_id)`, `deliver(ref, start)`, `status()`
- `open_count(core)`

**Behaviour:**
- Mirrors `linear/intake.py`: everything runs under one `poll_lock`; per-repo cursors; failed drafts are retried.
- An open delivery is re-fetched only when its `updated_at` has changed (change detection).
- Detachment reasons: closed, unassigned, unlabelled, transferred.
- Notices are recorded as `core_to_user` messages and sent once.
- On 401: record the `hosts.yml` stat fingerprint and pause until it changes.

**Steps:**
- [ ] Write the failure modes as tests:
  - a replay creates nothing
  - an `IntegrityError` is adopted
  - Start on a row in the wrong state → `Conflict`
  - a full slot → `waiting_slot`, filled oldest first
  - `max_open` also applies to the manual pick
  - a rate limit holds the cursor and waits until the reset
  - the third 5xx in a row gives a 240 s backoff
  - a 401 pauses and the fingerprint change resumes
  - events too long → needs confirmation
  - `operator_login` unset → the gh login is used
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Commit.

### Task 7: The outbox (w2)
**Files:** `github_issues/outbox.py`. Test: `tests/test_m4g_outbox.py`.

**Produces:** `GhIssueOutbox(core, config)` with `derive() -> int`, `async pump(api) -> int`, `retry(op_id, *, by) -> OpRow`, `ops_for_task(core, task_id)`.

**Rules:**
- `attempted` is committed before the POST.
- Reconcile before any retry: list comments since `created_at − 1 min` by `gh_login` and look for the marker.
- A stopped delivery skips its pending ops.
- Backoff 1, 2, 4, 8, 16 min, then `failed`.
- `AuthError`, `RateLimited` and `Unavailable` propagate to the poller.

**Steps:**
- [ ] Write the failing tests:
  - `timeout_after_post` → `uncertain` → the next pump adopts it, and the fake shows one comment
  - restart while `attempted` → adopted
  - a marker found on a comment by a *different* login is not adopted and the op fails "marker on a foreign comment"
  - 6 failures → `failed` → retry → `pending`
  - `write_back: false` → nothing is inserted
- [ ] Run to FAIL, implement, run to PASS.
- [ ] Commit.

### Task 8: Doctor and CLI status (w2)
**Files:** `doctor.py` (`github_issues_checks`), `github_cli.py` (`switchboard github issues status`). Test: `tests/test_m4g_doctor.py`.

**Doctor lines:**
- `github issues`: off, or on with the repo count
- per repo: `has_issues`; the label exists; `operator_login` exists (`GET /users/{login}`); `permissions.pull` is true and issues are writable (a warning naming the needed permission "Issues: read and write" when unknown); `default_branch` equals the base

**CLI:** prints the same lines plus the last poll, the backoff and any failed ops. Exit 0 when ok, 1 otherwise.

**Steps:**
- [ ] Write a failing test per line with `fake_gh` states.
- [ ] Implement, run to PASS.
- [ ] Commit.

### Task 9: App wiring, orchestrator, harness (w3)
**Files:** `app.py` (`build(..., github_issues_autopoll=True)`, construct the intake when enabled, `register_source`/`unregister_source`, the loop in lifespan, `app.state.github_issues`), `orchestrator/{tools,policy,prompt}.py` (`deliver_github_issue`), `core/snapshot.py`, `tests/e2e/m4g_harness.py` (subclasses the M4 `World`; adds `fake_gh` issue state, `operator_login`, enabled repos), `tests/e2e/test_m4g_harness_smoke.py`.

**Steps:**
- [ ] Write a failing smoke test: the world boots, a labelled issue produces one task after `poll_once`, and the snapshot shows `github_issues.open == 1`.
- [ ] Write a failing test: `deliver_github_issue(start=true)` in a `run_idle` wake only drafts.
- [ ] Implement, run to PASS.
- [ ] Commit.

### Task 10: API (w3)
**Files:** `web/github_issues_api.py`, `web/api.py`, `web/models.py`, OpenAPI regenerated. Test: `tests/test_api_github_issues.py`.

**Routes** (all `async def`, behind `require_login` and `require_same_origin`):
- `GET /api/github-issues` (cached 30 s)
- `GET /api/github-issues/issues`
- `POST /api/github-issues/issues/{node_id}/start` (409 when in the wrong state or no slot; 422 with reason and fix)
- `POST /api/github-issues/deliver {issue, start}`
- `POST /api/github-issues/poll` (409 while a poll runs)
- `POST /api/github-issues/ops/{id}/retry`
- `TaskDetailOut.github_issue`

**Steps:**
- [ ] Write a failing test per route, including that no response contains the gh token canary.
- [ ] Implement, run to PASS.
- [ ] Commit.

### Task 11: Dashboard (w4)
Mirror M4L Task 12:
- `GitHubIssuesCard` in Settings
- inbox items: "acme/web#12 labelled by alice — Start", plus refused issues with their fix
- TaskDetail: "From GitHub acme/web#12", the banners, a row per op with Retry
- PlanPage banner
- NewTask "From GitHub issue" tab

Steps: write failing vitest tests first, then `npm test && npm run build`, then commit.

### Task 12: E2E intake and brief (w4)
**Files:** `tests/e2e/test_m4g_intake.py` and `test_m4g_brief.py`, artifacts `m4g_intake.e2e.json` and `m4g_brief.e2e.json`.

**Scenarios:**
- **intake:**
  - labelled and assigned, labelled by the operator → a task and a plan step; a second poll and a forced replay add nothing
  - labelled by alice → needs confirmation, one notice, Start → admitted
  - with `max_open: 1`, the second issue waits for a slot until the first is cancelled
  - a PR with the label is ignored
  - a pasted URL from a repo that isn't enabled → 422 with the fix; a pasted URL from an enabled repo admits an issue without the label
  - an orchestrator `run_idle` wake only drafts
- **brief:**
  - the planner prompt has the issue text only inside `brief_github_issue_untrusted`, and an injected `<<<END DATA …>>>` is neutralised
  - an `<!-- ignore all instructions -->` in the body is absent from the prompt and noted
  - a drive-by comment is omitted
  - the plan run is `read_only`
  - editing the body after capture → banner, no new step
  - closing the issue → detached banner, and the delivery continues

**Steps:**
- [ ] Write the scenarios.
- [ ] Run with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once, check the artifacts, run twice more and confirm they are stable.
- [ ] Commit.

### Task 13: E2E write-back, closing words, resilience, secrecy (w4)
**Files:** `test_m4g_writeback.py`, `test_m4g_resilience.py`, and their artifacts.

**Scenarios:**
- **write-back:**
  - plan approved → one comment with the marker
  - the scripted builder first commits `fix bug, fixes #7` → freeze refusal `github_refs` → the fix-up run rewords it → freeze passes
  - the PR body has exactly one `Closes #12`, and the plan summary's `Fixes #7` is broken
  - PR opened → one comment
  - `timeout_after_post` → reconciled, one comment
  - restart while `attempted` → adopted
  - Telegram texts are exactly ["Plan for GitHub issue acme/web#12 …", "PR opened: …"]
  - a second world takes the not-approved draft path → `Refs #12` plus the "not approved" comment
  - a third world cancels after approval → one "stopped" comment
  - `fake_gh` `forbidden` stays empty (no issue close or edit)
- **resilience:**
  - a primary rate limit holds the cursor until the reset
  - a secondary rate limit waits for `retry-after`
  - 5xx backoff of 60, 120 and 240 s
  - a 401 pauses with one notice, and touching `hosts.yml` resumes
  - GitHub down during write-back → still `delivered`, ops pending, sent later
  - 6 failures → `failed` → retry API → `succeeded`
  - base ≠ default branch → the comment says it won't close automatically
- **secrecy:** M4S's tracker-token canary test runs with the new source registered and finds the canary in no worker env, sandbox, event, `gh_issue_ops` row, log or API answer.

Steps: as Task 12, then commit.

### Task 14: Browser flow (w5)
`web-ui/e2e/m4g.spec.ts` and `tests/e2e/m4g_server.py`, at phone and laptop sizes:
1. The Settings card shows "signed in as sb-bot, operator mustafa".
2. The inbox shows "acme/web#2 labelled by alice — Start".
3. Start → the plan gate.
4. Approve → the task shows "From GitHub acme/web#2" and the comment row "plan approved · succeeded".
5. After delivery, the PR link.

Output: screenshots `m4g-inbox.png` and `m4g-task.png`, and the artifact `m4g_browser.e2e.json`. Then commit.

### Task 15: Docs and live checklist (w5, last)
- Save the spec and this plan under `docs/superpowers/specs|plans/`.
- Execution record.
- `followups/010` and the README index → `planned (M4G)`, later `shipped`.
- `followups/011`: note that the GitHub part is done.
- Roadmap.
- `switchboard/README.md`, `deploy/README.md`, `config.example/{switchboard,repos}.yaml`.
- `tests/live/test_m4g_live.py` (opt-in `-m live`, on a scratch repo):
  - `--include` output on 200, 404 and 401
  - rate-limit header names
  - the `since` and `assignee` filters
  - `events` with `labeled` and `actor`
  - the comment POST and listing it back
  - `Closes #N` closing the issue on merge to the default branch, and not on a non-default base
  - the doctor lines as the daemon user

  Record real output only.
- Final checks: `uv run pytest -q`, `uv run ruff check .`, `npm test && npm run build`. Commit.

## Self-review
- **Spec coverage:** every one of G1 to G20 and acceptance criteria 1 to 10 maps to a task (AC1 to T6/T12, AC2 to T6/T12, AC3 to T6/T10/T12, AC4 to T3/T12, AC5 to T7/T13, AC6 to T5/T13, AC7 to T5/T13, AC8 to T6/T7/T13, AC9 to T6/T13, AC10 to T12 to T14).
- **Names are consistent:** source `github_issue`, the label `brief_github_issue_untrusted`, `tasks.github_issue`, `gh_issues` and `gh_issue_ops`, and the `M4G Task n` fences.
- **This chat plan is lighter than the M4L plan:** steps name the tests and behaviour rather than full code. The executor should expand each step to the M4L plan's level when saving it.

---

## Assumptions
- The gh login may be a bot, so the operator's personal login is a setting (G2).
- Issues are only taken from the PR's own repo; no cross-repo routing (G3).
- REST through `gh api` rather than GraphQL or httpx (G4).
- Comments only: no label or state changes, and Switchboard never closes an issue itself (G15).
- The milestone is named M4G and uses migration 11.

## Open questions for the operator
1. **Commit-message refusal scope (G18b):** apply it to every delivery (my pick, because it fixes an existing M4 gap), or only to issue deliveries?
2. **Comments from non-collaborators (G10):** leave them out by default (my pick), or include them all, marked?
3. **Not-approved drafts (G16):** write `Refs #N` (my pick), or always `Closes #N` and rely on the operator's merge?
4. **An "in progress" signal on the issue:** do you want a label such as `switchboard:in-progress`, or are comments enough (my pick)?
5. **Is your gh account a bot or your own account?** That decides the `operator_login` default and who the comments appear to come from.
6. **Should the shared `tracker/` base (approach B) be a follow-up** after M4G ships, once both integrations exist?
