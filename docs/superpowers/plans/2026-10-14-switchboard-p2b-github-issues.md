# Switchboard Phase 2b (GitHub Issues intake) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A GitHub issue the operator labels (or names) becomes the same M4 `deliver` pipeline a Linear issue does. Switchboard comments back exactly once per milestone, the PR closes the issue on merge, and no agent text can close any other issue, in any delivery.

**Architecture:**
- **Package.** A new `sb/github_issues/` package mirrors `sb/linear/` (states, journal, outbox) and talks to GitHub only through Phase 2a's read-only `gh` layer, extended with exactly one write: posting an issue comment.
- **Polling and pumping** run as one Phase 1 job, not a hand-rolled loop.
- **State.** Migration 17 adds `gh_issues`, `gh_issue_ops` and `tasks.github_issue`.
- **M4 edits.** Small fenced edits to the M4 files add the source, the `Closes #N` line, and a freeze refusal for closing words aimed at other issues, which applies to every delivery.

**Tech Stack:** Python 3.13 + uv, SQLite, pydantic, `gh` 2.74 CLI, FastAPI, React + Vite + Playwright, pytest E2E worlds.

**Spec:**
- **Main spec:** follow-up **010** in [`../followups/README.md`](../followups/README.md).
- **Design:** the recovered draft [`followups/2026-10-07-followup-010-github-issues-intake-draft.md`](followups/2026-10-07-followup-010-github-issues-intake-draft.md). Its Part 1 holds decisions **G1–G20**, the data model, config, security, surfaces and acceptance criteria **AC1–AC10**. This plan treats that Part 1 as the design.
- **Code facts.** Checked against `main` at `36a3914` (Phase 2a merged) on 2026-10-14. Where they differ from the draft, the code wins (see Corrections).

Paths: `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`, `web-ui/` = `switchboard/web-ui/`.

## Global Constraints

- **Testing (AGENTS.md):** E2E first. Scenarios run in `IssuesWorld` (`tests/e2e/p2b_harness.py`, Task 1, subclassing Phase 2a's `P2World`), with `fake_gh` at the GitHub boundary. Each writes `tests/e2e/artifacts/p2b_<name>.e2e.json`. The docstring lists failure modes first. Pure modules (API classification, brief, write-back text, the closing-words regex) may get table tests written **before** the code.
- **Commands (from `switchboard/`):** `uv run pytest -q <files>`, `uv run ruff check .`, artifact flow `SWITCHBOARD_UPDATE_ARTIFACTS=1 …` then again without. Web: `pnpm test`, `pnpm build`, `pnpm e2e:p2b`. The full suite is the controller's gate.
- **Migration:** exactly one, **17**, owned by Task 1, with the draft's SQL, renumbered (see Corrections). It is additive. States only move forward.
- **GitHub writes:** exactly one new mutation, `POST repos/{slug}/issues/{n}/comments`. It is sent with `--input <tmpfile>`, never `-f body=…`. Every other new call is a GET through the allowlist, and `fake_gh` keeps flagging any other write (`issue close|edit`, labels) as forbidden. Switchboard never closes, edits or labels an issue.
- **Token:** it stays inside gh. Core never reads `hosts.yml` contents, only a stat fingerprint for the 401 pause, and `gh` stderr is never echoed.
- **Untrusted text:**
  - Issue titles, bodies, comments, labels and logins reach agents only inside the `brief_github_issue_untrusted` fence.
  - Operator notices, the orchestrator and Telegram see `owner/repo#N` plus `agent_title` only (M4L ruling D2).
  - Write-back comments pass agent text through `body.neutralise`.
- **GitHub never blocks M4:** a rate limit, an outage or a 401 never fails or stalls a delivery.
- **Single writer:** writes go through `Core.tx()`; each state change and its event share one transaction.
- **Fences:** `# P2b Task <n>` … `# end P2b Task <n>`.
- **Orchestrator tools:** adding a tool means updating `policy.TOOL_NAMES`, exactly one of `USER_WAKE_TOOLS`/`UNGATED_TOOLS`, `tests/test_m4s_wake.py`, `tests/test_hook_guard.py::test_the_orchestrator_cannot_write_configuration`, and the `m4s_tools` and `m4r_hook_guard` artifacts, all in the same task. Phase 2a's gate failed on exactly this.
- **Commit trailer:** `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. **A second delivery, or one admitted without the operator:** a replayed poll, the 5-minute cursor overlap, a Start racing a poll, a label added by a teammate, label events past 3 pages. Expected: one task per issue ever (adopt on `IntegrityError`), and needs-confirmation when provenance is unknown. Pinned in Task 6 (`test_replay_and_race_make_one_task`, `test_teammate_label_needs_confirmation`).
2. **An issue closed by mistake:** `fixes #7` in a commit message, a plan summary, a verdict note or a file path; `Closes` on a not-approved draft; `Closes` written twice. Expected: the freeze refusal `github_refs` for every delivery, exactly one Switchboard-written `Closes #N` (or `Refs #N`), and agent text broken. Pinned in Task 5 (`test_closing_words_refused_for_every_delivery`, `test_pr_body_closes_once`).
3. **Duplicate comments:** a lost POST answer, a restart while `attempted`, re-derivation, a reconcile window that misses the comment. Expected: one comment per milestone, adopted through the marker. Pinned in Task 7 (`test_lost_answer_and_restart_post_once`).
4. **Public-repo injection:** hidden HTML comments, fence delimiters in the issue, a 5 MB body, 500 comments, drive-by comments from non-collaborators. Expected: fenced, capped, hidden content removed with a note, non-collaborators left out by default. Pinned in Task 3 (table) and Task 6 (`test_brief_is_fenced_and_clean`).
5. **GitHub trouble:** a primary or secondary rate limit, a 5xx storm, a 401 after a token change, an issues list that includes PRs. Expected: backoff or pause with one notice, no failed delivery, and pending comments sent later. Pinned in Task 6 (`test_rate_limit_and_outage_back_off`) and Task 11 (`test_auth_pause_and_resume`).

---

## Decisions to review (from the draft's open questions; picks taken, change any)

| # | Question | Pick |
| --- | --- | --- |
| D1 | Does the commit-message refusal (G18b) apply to every delivery or only to issue deliveries? | **Every delivery.** It closes an existing M4 gap |
| D2 | Non-collaborator comments (G10)? | **Left out by default** (`comments_from: collaborators`), with an "N omitted" note |
| D3 | Not-approved drafts (G16)? | **`Refs #N`**: the issue doesn't close automatically |
| D4 | An "in progress" label on the issue? | **No.** Comments only; Switchboard never edits an issue |
| D5 | Is the gh account a bot or the operator's own? | **Either works:** `operator_login` defaults to the gh login and can be set separately |
| D6 | A shared `tracker/` base for Linear and GitHub? | **Later**, as a Phase 7 item, once both exist |

## Corrections to the draft (code at `36a3914`)

- **Migration:** **17**, not 11. Versions 11–16 are taken (P1 used 13–15, P2a used 16).
- **Transport:** reuse Phase 2a's reader, `sb/prwatch/gh_reads.py`: the `_gh` runner, `check_argv` allowlist, `classify_gh_failure`, typed `ReadError`/`RateLimited`, and NDJSON `--paginate --jq`. Do not build a second client with `gh api --include`.
  - Errors are classified from stderr, as in 2a.
  - Real gh prints `HTTP 403: API rate limit exceeded` and gives no reset header on stderr, so `RateLimited` falls back to now + 15 min, as in 2a.
  - The issues module adds its own allowlist shapes beside 2a's.
- **Scheduling:** the draft's `forever()` loop becomes a Phase 1 job (`Job("github_issues", every=poll_seconds)`), and `kick()` makes the job due on the next 10 s tick (kv `jobs.github_issues.last_run` cleared).
- **Seams already changed:**
  - `Brief.source` already includes `"pr_watch"` (P2 Task 6).
  - `agent_title` already has a `pr_watch` branch.
  - `BRIEF_LABELS` already has `pr_watch`.
  - `body._fenced` is still private, so Task 1 adds a public `body.fenced` wrapper and leaves `_fenced` alone.
- **Freeze placement:** the Linear check sits inside `if view.task.linear_id:` (`sb/workflow/core_steps.py` ~417-437). The `github_refs` check goes **after and outside** that `if`, so it runs for every delivery. When the repo has no `github` slug, every closing match counts as "other".
- **Notices:** reuse Linear's per-row `notified_json` pattern on `gh_issues` (Phase 2a's `pr_watch_notices` is keyed by watch).
- **The PR watcher:** auto-watches the delivery PR as for any delivery. Nothing extra is needed. The issue closes on merge through `Closes #N`, and the next poll marks the row `closed`.
- **Fake:** `fake_gh` already serves Phase 2a's `pr_reads`. Issue state goes under a new top-level `issues` key, fenced `# P2b Task 2`.
- **Dashboard:** mirror `LinearCard`, `LinearIssues` and `LinearBadge` (`web-ui/src/components/`) and the Linear tab in `NewTaskSheet.tsx`.

## File map

| File | Task | Responsibility |
| --- | --- | --- |
| `sb/core/migrations.py` (17), `sb/config.py` (`GitHubIssuesSettings`, `RepoConfig.github_issues`), `sb/core/models.py`, `sb/workflow/{intake,prompting,body}.py`, `tests/e2e/p2b_harness.py` | 1 | schema, settings, seams, world |
| `sb/github_issues/{__init__,models,api}.py`, `tests/fakes/fake_gh.py` | 2 | GitHub calls (GET + one POST), fake |
| `sb/github_issues/brief.py` | 3 | pure: refs, provenance, hidden-content removal, capture |
| `sb/github_issues/writeback.py` | 4 | pure-ish: which comments are due, their text |
| `sb/workflow/{body,publication,gitops,core_steps,prompting}.py`, `sb/channels/render.py` | 5 | `Closes`/`Refs` line, `github_refs` freeze, plan-gate head |
| `sb/github_issues/{records,intake}.py` | 6 | the poller and intake states |
| `sb/github_issues/outbox.py` | 7 | exactly-once comments |
| `sb/app.py`, `sb/orchestrator/{tools,policy,prompt}.py`, `sb/core/snapshot.py`, `sb/doctor.py`, `sb/github_cli.py`, `sb/channels/telegram.py` | 8 | wiring, tool, snapshot, doctor, CLI, notices |
| `sb/web/github_issues_api.py`, `sb/web/{api,models}.py` | 9 | API |
| `web-ui/src/components/GitHubIssues*.tsx`, `NewTaskSheet.tsx`, `web-ui/e2e/p2b.spec.ts`, `tests/e2e/p2b_server.py` | 10 | dashboard and browser flow |
| `tests/e2e/test_p2b_resilience.py`, `tests/live/test_p2b_live.py` | 11 | cross-cutting resilience and secrecy, live checklist |
| roadmap, HOW-IT-WORKS, `config.example`, execution record | 12 | docs |

## Waves

| Wave | Tasks (parallel worktrees) | Each depends on |
| --- | --- | --- |
| A | 1 | none |
| B | 2, 3, 4, 5 | 1 |
| C | 6 (2, 3, 4), 7 (2, 4) | — |
| D | 8 (6, 7), 9 (6, 7) | — |
| E | 10 (9), 11 (8) | — |
| F | 12 | all |

Start each task as soon as its own dependencies merge (Phase 2a lesson). Controller gate per wave.

Sizes: T1 M, T2 M, T3 M, T4 S, T5 M, T6 L, T7 M, T8 M, T9 S, T10 L, T11 M, T12 S, final review. Weight 25 + 4 = 29.

---

### Task 1: Migration 17, settings, seams and `IssuesWorld`

**Files:**
- Modify (fenced): `sb/core/migrations.py`, `sb/config.py`, `sb/core/models.py`, `sb/workflow/intake.py`, `sb/workflow/prompting.py`, `sb/workflow/body.py`
- Create: `tests/e2e/p2b_harness.py`, `tests/e2e/test_p2b_seams.py`, artifact `p2b_seams.e2e.json`

**Interfaces:**
- **Migration 17:** the draft's SQL verbatim (`ALTER TABLE tasks ADD COLUMN github_issue TEXT`, `gh_issues`, `gh_issue_ops` and their indexes).
- **`GitHubIssuesSettings`** (`extra="forbid"`), defaults exact:
  - `enabled: bool = False`, `label: str = "switchboard"`, `operator_login: str | None = None`
  - `poll_seconds: int = 60` (15..3600), `auto_start: bool = True`, `require_own_label: bool = True`
  - `max_open: int = 3` (1..20), `max_comments: int = 30` (0..100)
  - `comments_from: Literal["collaborators", "all"] = "collaborators"`
  - `write_back: bool = True`, `close_via_pr: bool = True`
  - `body_cap_chars: int = 20000`, `comment_cap_chars: int = 4000`, `brief_cap_chars: int = 30000`
- **Validators:** `enabled` without `gh_config_dir` → error "set gh_config_dir (switchboard github login)". `RepoConfig.github_issues: bool = False`; when true, `github` must be set.
- **Seams:**
  - `Task.github_issue: str | None`
  - `GITHUB_ISSUE_LABEL_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}#[0-9]{1,7}$")`
  - `agent_title` → `"GitHub issue o/r#12"` when `task.github_issue` matches it, else `"GitHub issue"`
  - `Brief.source` gains `"github_issue"`
  - `admit_delivery` stores `tasks.github_issue = brief.external_label` for that source
  - `BRIEF_LABELS["github_issue"] = "brief_github_issue_untrusted"`
  - `body.fenced(text, cap, **kw)`, a public wrapper of `_fenced`
- **`IssuesWorld(P2World)`:**
  - `set_issue(slug, number, **fields)`, `add_comment(...)`, `add_label_event(...)` write fake state;
  - `issues_poll()` runs one intake pass, wired in Task 6 (until then it raises `NotImplementedError`);
  - `issues_pump()` runs one outbox pass, wired in Task 7;
  - `operator_login`, and repos with `github_issues: true`.

- [ ] **Step 1: Scenario `test_p2b_seams`.** Failure modes: a lost column, bad config accepted, a raw title in `agent_title`.
  - Migrate a world with a v16 db: the rows are kept, and `PRAGMA user_version == 17`.
  - Each validator refuses, with the field named.
  - `agent_title` cases: `acme/web#12` → `GitHub issue acme/web#12`; `../x#1` → `GitHub issue`.
  - Admitting a `github_issue` brief stores the column.
  - `BRIEF_LABELS` holds the source.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** Then run the scenario with artifacts, then without, plus `tests/test_migrations.py`, `tests/e2e/test_m4l_brief.py` and `tests/e2e/test_p2_fixup.py` (the `agent_title` and intake seams stay green).
- [ ] **Step 4: Commit** `feat(switchboard): GitHub issues schema, settings and seams (P2b Task 1)`.

### Task 2: Issues API on Phase 2a's reader, and the fake

**Files:**
- Create: `sb/github_issues/__init__.py`, `models.py`, `api.py`, `tests/test_p2b_api.py` (table tests first)
- Modify (fenced): `tests/fakes/fake_gh.py`

**Interfaces:**
- **Consumes:** `gh_reads._gh`, `check_argv`, `classify_gh_failure`, `ReadError`, `RateLimited`, `parse_ndjson`, `_slug` (`sb/prwatch/gh_reads.py`). Add the new shapes to an issues allowlist in `api.py` and validate with the same helpers. Don't loosen 2a's list.
- **Produces:**
  - Models (frozen dataclasses):
    - `GhIssue(node_id, slug, number, url, title, body, state, state_reason, labels: tuple[str,...], assignees: tuple[str,...], updated_at, repository_url)`
    - `GhComment(id, author, association, body, created_at)`
    - `GhLabelEvent(id, label, actor, event: Literal["labeled","unlabeled"], created_at)`
    - `RepoMeta(default_branch, has_issues, can_push)`
  - `class IssuesApi(auth: GitHubAuth, runner: Runner)`:
    - `async list_updated(slug, *, label, assignee, since: str | None) -> list[GhIssue]`: `GET repos/{slug}/issues?state=open&labels=&assignee=&since=&sort=updated&direction=asc&per_page=50`, `--paginate`, at most 4 pages (`ReadError("junk")` past that). Items with a `pull_request` key are dropped.
    - `async issue(slug, number) -> GhIssue`
    - `async comments(slug, number, *, since: str | None = None) -> list[GhComment]`: all pages
    - `async label_events(slug, number) -> list[GhLabelEvent] | None`: at most 3 pages, `None` past that
    - `async repo_meta(slug) -> RepoMeta`, `async user_exists(login) -> bool`, `async viewer_login() -> str`
    - `async create_comment(slug, number, body: str) -> GhComment`: `api --method POST repos/{slug}/issues/{n}/comments --input <tmpfile>`; a timeout or junk answer raises `Uncertain`
  - `class Uncertain(GitHubError)`
  - Any URL in an answer outside `https://github.com/<slug>/issues/` → `ReadError("junk")`.

- [ ] **Step 1: Table tests first**, failure modes on top:
  - one test per `classify_gh_failure` row as seen through `IssuesApi`;
  - a PR in the list is dropped;
  - a non-string node id → junk;
  - a foreign URL → junk;
  - a 5th page → junk;
  - a 4th page of events → `None`;
  - no error text contains a `ghp_` canary or stderr;
  - `create_comment` sends `--input` and never `-f`;
  - every argv outside the allowlist raises before running.
- [ ] **Step 2: Extend the fake** (fenced) under top-level `issues["<slug>#<n>"]`:
  - `issue`, `comments`, `events`, `repo_meta`, `issues_write: bool` (POST allowed only when true, and each POST appends the comment with the posting login), `viewer`;
  - faults `fail: {"endpoint": "issues_list|issue|comments|events|post|repo", "mode": "error|timeout|junk|rate_limit|auth|timeout_after_post"}`, where `timeout_after_post` appends the comment and then times out;
  - `issue close|edit`, label writes and any other non-GET stay forbidden.
- [ ] **Step 3: Run.** Expected: FAIL. **Implement.** **Run.** Expected: PASS. Also run `tests/test_prwatch_gh_reads.py` and `tests/e2e/test_p2_poller.py` (2a's reader and fake are unchanged).
- [ ] **Step 4: Commit** `feat(switchboard): GitHub issues API on the read-only gh layer, one comment POST (P2b Task 2)`.

### Task 3: Brief, refs and provenance (pure)

**Files:**
- Create: `sb/github_issues/brief.py`, `tests/test_p2b_brief.py` (table tests first)

**Interfaces:**
- `parse_issue_ref(text, repos: list[RepoConfig]) -> tuple[str, int]` accepts:
  - `o/r#12`
  - `alias#12`
  - `https://github.com/o/r/issues/12`

  Anything else raises `ValueError`. Slugs are validated with `gh_reads._slug`.
- `label_added_by(events: list[GhLabelEvent] | None, label: str) -> str | None`: the actor of the newest `labeled` event for the label (casefolded), or `None` when events are `None` or no such event exists.
- `strip_hidden(text) -> tuple[str, int]`: removes `<!-- … -->`. An unclosed `<!--` is cut to the end of the text.
- `included_comments(comments, *, operator_login, gh_login, comments_from, max_comments) -> tuple[list[GhComment], int]`:
  - keeps the newest `max_comments`;
  - drops Switchboard's own (author `gh_login` with a body holding `<!-- switchboard:op `);
  - with `collaborators`, keeps only OWNER/MEMBER/COLLABORATOR plus `operator_login`;
  - returns the omitted count.
- `capture(issue, comments, *, repo, operator_login, gh_login, settings, now) -> Brief`:
  - `source="github_issue"`, `external_ref=node_id`, `external_label="o/r#n"`;
  - `request = f"GitHub issue {slug}#{n}: {short_title}. {url}"`;
  - transcript entries show the author as `login (member)`, `login (you)` or `login (bot)`, with parentheses stripped from the login first;
  - notes "(hidden HTML comment removed by Switchboard)" and "(N comments from non-collaborators omitted)";
  - caps from settings.
- `content_sha256(issue, comments) -> str` and `diff_parts(old, new) -> list[str]` (`title`, `body`, `comments`).

- [ ] **Step 1: Table tests first:**
  - an unclosed `<!--` removed to the end;
  - a fence delimiter kept verbatim (the fence neutralises it later);
  - a login `x (you)` shown as `x you`;
  - collaborators-only drops `NONE` and `FIRST_TIME_CONTRIBUTOR` with the note;
  - unlabelled, then re-labelled by alice → `alice`;
  - `None` events → `None`;
  - every ref form parses; `o/r#12x`, `../r#1` and a `javascript:` URL are refused;
  - a 5 MB body is capped at 20,000 characters with a note;
  - 500 comments → 30 newest.
- [ ] **Step 2: Run.** Expected: FAIL. **Implement.** **Run.** Expected: PASS.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issue brief, refs and label provenance (P2b Task 3)`.

### Task 4: Write-back derivation and comment text

**Files:**
- Create: `sb/github_issues/writeback.py`, `tests/test_p2b_writeback.py` (table tests first)

**Interfaces:**
- `OpSpec(kind: Literal["comment"], milestone: Literal["plan_approved","pr_opened","stopped"], op_key: str, request: dict)`
- `op_key(node_id, milestone) = f"comment:{node_id}:{milestone}"`
- `marker(op_key) = f"<!-- switchboard:op {op_key} -->"`
- `desired_ops(core, task_id, settings) -> list[OpSpec]`:
  - `plan_approved`: the workflow has an approved plan;
  - `pr_opened`: a succeeded `pr` publication op exists;
  - `stopped`: the workflow is `cancelled`/`manual` **and** a `plan_approved` op already exists;
  - nothing when `write_back` is false.
- `render_comment(milestone, *, plan_summary, criteria: list[str], pr_url, pr_number, draft, not_approved, base, default_branch, task_id, dashboard_url) -> str`:
  - first line `**Switchboard**`, marker last;
  - agent text only through `body.neutralise` inside `body.fenced`;
  - at most 10 criteria;
  - PR lines, exact:
    - `"Pull request opened: #{n}; this issue closes when it is merged."`
    - `"Pull request opened as a draft: #{n} (not approved by review); this issue will not close automatically."`
    - `"Pull request opened: #{n}; it targets `{base}`, not the default branch `{default}`, so this issue will not close automatically."`

- [ ] **Step 1: Table tests first:**
  - a plan summary with `Fixes #7 @alice https://github.com/o/r/issues/9` renders with no live reference;
  - deriving twice gives the same keys;
  - `stopped` without an earlier `plan_approved` op → nothing;
  - `write_back: false` → nothing;
  - each PR variant's exact line.
- [ ] **Step 2: Run.** Expected: FAIL. **Implement.** **Run.** Expected: PASS.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issue write-back derivation and text (P2b Task 4)`.

### Task 5: Closing words: `Closes #N` and the `github_refs` freeze for every delivery

**Files:**
- Modify (fenced): `sb/workflow/body.py` (`BodyInputs.closes`), `sb/workflow/publication.py` (`body_rows`), `sb/workflow/gitops.py` (`other_github_closes`), `sb/workflow/core_steps.py` (freeze), `sb/workflow/prompting.py` (`FIXUP_KINDS["github_refs"]`), `sb/channels/render.py` (plan-gate head)
- Create: `tests/test_p2b_closing.py` (regex table first), `tests/e2e/test_p2b_closing.py`, artifact `p2b_closing.e2e.json`

**Interfaces:**
- `BodyInputs.closes: tuple[Literal["Closes","Refs"], int] | None = None`. `render` writes `f"{word} #{n}"` as the body's first line, raw.
- `body_rows` sets it for `github_issue` sources: `Refs` when not approved or `close_via_pr` is false, else `Closes`.
- Identity line: `brief source github_issue o/r#12`.
- `gitops.other_github_closes(text: str, *, own: tuple[str, int] | None, slug: str | None) -> list[str]`, with the regex verbatim:
  ```python
  _CLOSING = re.compile(
      r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+"
      r"((?:[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})?#[0-9]{1,7}"
      r"|gh-[0-9]{1,7}"
      r"|https?://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/issues/[0-9]{1,7})"
  )
  ```
  Each match is normalised to `slug#n` (a bare `#n` takes the repo slug; with no slug it is always "other"), and the delivery's own issue is dropped.
- **Freeze:** after and outside the Linear `if`, for every delivery: `FreezeRefusal("github_refs", "commit messages must not close other issues: " + ", ".join(others[:20]))`. The fix-up prompt goes in `FIXUP_KINDS["github_refs"]`, modelled on `linear_refs`.
- **Plan-gate head:** `Plan for GitHub issue o/r#12`.

- [ ] **Step 1: Regex table first:**
  - caught: `fixes #7`, `Fixes: o/r#7`, `resolved GH-7`, `closes https://github.com/o/r/issues/7`;
  - not caught: a bare `#7`, `prefix #7`, the own issue;
  - a Linear delivery still gets `linear_refs` first.
- [ ] **Step 2: Scenarios:**
  - `test_closing_words_refused_for_every_delivery`: a conversation delivery whose scripted builder commits `fix bug, fixes #7` → `github_refs` refusal → fix-up → rewords → freeze passes.
  - `test_pr_body_closes_once`: a `github_issue` delivery's PR body has exactly one `Closes #12`, before `<details>`, while agent text `Closes #12` in the summary is broken. A not-approved draft gets `Refs #12`.
  - A body without `closes` is byte-identical to before (golden check).
- [ ] **Step 3: Run.** Expected: FAIL. **Implement.** **Run** with artifacts, then without, plus `tests/e2e/test_m4_one_pr.py`, `test_m4l_writeback.py`, `test_m4_corrections.py` (the M4 and M4L artifacts must not change; if one does, stop and report).
- [ ] **Step 4: Commit** `feat(switchboard): Closes/Refs line and github_refs freeze for every delivery (P2b Task 5)`.

### Task 6: The poller and intake states

**Files:**
- Create: `sb/github_issues/records.py`, `sb/github_issues/intake.py`, `tests/e2e/test_p2b_intake.py`, artifact `p2b_intake.e2e.json`
- Modify (fenced): `tests/e2e/p2b_harness.py` (`issues_poll`)

**Interfaces:**
- **Consumes:** Task 2 `IssuesApi`, Task 3 `brief.*`, Task 4 nothing yet (Task 7 pumps), `admit_delivery`/`start_delivery`, `register_source`.
- **Produces:**
  - `GitHubIssueSource`: name `github_issue`, `secret_envs = core.github.TOKEN_ENVS`, `secret_dirs = (gh_config_dir,)`, `on_delivered` calls `kick()`.
  - `class GitHubIssuesIntake(core, config, engine, api_factory)` with:
    - `async poll_once(*, force=False) -> PollStatus`
    - `kick()`
    - `async start_issue(node_id) -> str`
    - `async deliver(ref: str, *, start: bool) -> str`
    - `status() -> PollStatus`
  - `open_count(core) -> int`
  - `records.py`: `upsert_issue_tx`, `set_intake_tx`, `issue_for_task`, `issues(conn, *, intake=None)`.
  - Intake states: `new`, `waiting_slot`, `needs_confirmation`, `refused`, `admitted`, `closed`, plus refusal reason `unroutable`.
- **Rules:**
  - **Locking and cursors.** One `poll_lock`. Per-repo cursor kv `github_issues.cursor.<alias>`, read as `since=cursor−5 min` and advanced only after a fully successful repo pass.
  - **Admission.**
    - `require_own_label` + `auto_start`: the label must have been added by `operator_login`. Otherwise the issue goes to `needs_confirmation`, with one notice.
    - A free slot is required (`max_open`, counted separately from Linear's). Otherwise `waiting_slot`, filled oldest first.
    - Adopt on the `task_sources` `IntegrityError`.
  - **Change detection** for admitted issues: re-fetch only when `updated_at` changed, record `changes_json`, and show a banner. Never act.
  - **Detachment:** a closed, unassigned, unlabelled or transferred issue is detached.
  - **Errors:**
    - `RateLimited` holds the cursor until `retry_at`.
    - `ReadError` (other than auth) backs off ×2 from 60 s to a 30 min maximum.
    - `ReadError("auth")` pauses polling and write-back until the `hosts.yml` stat fingerprint changes, with one notice per pause.
  - **Notices:** recorded through `send_notice`, once per (issue, reason) via `notified_json`.
  - **Manual picks:** a pick from a repo that isn't enabled is refused `unroutable`, with fix "set `github_issues: true` on the repo". A manual pick from an enabled repo admits the issue without the label (as in M4L).

- [ ] **Step 1: Scenarios**, failure modes first:
  - `test_labelled_issue_becomes_one_task`
  - `test_replay_and_race_make_one_task`: a forced replay, a Start racing a poll, a crash between admission and recording the task id
  - `test_teammate_label_needs_confirmation`: one notice → Start → admitted
  - events past 3 pages → needs confirmation
  - `test_slot_and_manual_pick`: `max_open: 1`, a manual pick obeys the cap, an unroutable pick
  - `test_pr_in_list_is_ignored`
  - `test_brief_is_fenced_and_clean`: planner prompt has issue text only inside `brief_github_issue_untrusted`; an injected `<<<END DATA …>>>` is neutralised; a hidden `<!-- ignore all instructions -->` is absent and noted; a drive-by comment is omitted; the plan run is read-only
  - `test_edit_and_close_banner`
  - `test_rate_limit_and_outage_back_off`: the cursor is held, backoff 60/120/240 s, and the delivery still progresses
- [ ] **Step 2: Run.** Expected: FAIL. **Implement.** **Run** with artifacts, then without.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issues poller and intake states (P2b Task 6)`.

### Task 7: The outbox: exactly-once comments

**Files:**
- Create: `sb/github_issues/outbox.py`, `tests/e2e/test_p2b_writeback.py`, artifact `p2b_writeback.e2e.json`
- Modify (fenced): `tests/e2e/p2b_harness.py` (`issues_pump`)

**Interfaces:**
- `class GhIssueOutbox(core, config)` with:
  - `derive() -> int` (inserts `pending` ops from Task 4's `desired_ops`)
  - `async pump(api) -> int`
  - `retry(op_id, *, by) -> dict`
  - `ops_for_task(core, task_id) -> list[dict]`
- **Journal:** `pending → attempted → succeeded | failed | uncertain | skipped`.
  - `attempted` is committed before the POST.
  - Reconcile before any retry: list the issue's comments `since=created_at − 1 min` and adopt one whose body holds the marker **and** whose author is the gh login. A marker on a foreign author's comment → `failed` "marker on a foreign comment".
  - Backoff 1, 2, 4, 8, 16 min, then `failed` after 6 attempts.
  - A stopped delivery skips its pending ops.
  - `ReadError("auth")`, `RateLimited` and outages stop the pump and leave ops as they are.

- [ ] **Step 1: Scenarios:**
  - plan approved → one comment, with the marker
  - PR opened → one comment
  - cancel after approval → one "stopped" comment
  - `test_lost_answer_and_restart_post_once`: `timeout_after_post` → `uncertain` → adopted; a restart while `attempted` → adopted; the fake shows one comment each
  - a foreign marker → failed
  - 6 failures → `failed` → retry → `succeeded`
  - `write_back: false` → no ops
  - base ≠ default branch → the "will not close automatically" text
  - the fake's `forbidden` stays empty
- [ ] **Step 2: Run.** Expected: FAIL. **Implement.** **Run** with artifacts, then without.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issue outbox with exactly-once comments (P2b Task 7)`.

### Task 8: Wiring: job, source, orchestrator tool, snapshot, doctor, CLI

**Files:**
- Modify (fenced): `sb/app.py`, `sb/orchestrator/{policy,tools,prompt}.py`, `sb/core/snapshot.py`, `sb/doctor.py`, `sb/github_cli.py`, `sb/channels/telegram.py` (only if `/status` needs it), plus the pins listed in Global Constraints
- Create: `tests/e2e/test_p2b_wiring.py`, artifact `p2b_wiring.e2e.json`

**Interfaces:**
- **`app.py`:**
  - when `github_issues.enabled`, build the intake, call `register_source(GitHubIssueSource)`, register `Job("github_issues", every=timedelta(seconds=poll_seconds), run=poll_and_pump)` (poll, then `derive` and `pump`), and set `app.state.github_issues`;
  - `build(..., github_issues_autopoll=True)` for worlds;
  - `unregister_source` on shutdown.
- **Orchestrator tool** `deliver_github_issue {issue: string, start: boolean}`. It is in `USER_WAKE_TOOLS`, so in a non-user wake it only drafts (`start` is ignored). It answers `agent_title` and the task id.
- **Snapshot:** `github_issues: {open, max_open, waiting, needs_you}`.
- **Doctor `github issues`:** off, or on with the repo count. Per repo:
  - `has_issues`
  - the label exists
  - `operator_login` exists
  - push permission (a WARN naming "Issues: read and write" when unknown)
  - `default_branch` equals the base
  Every WARN or FAIL ends with `; fix: …`.
- **CLI:** `switchboard github issues status` prints the same lines plus the last poll, the backoff, any pause and failed ops. Exit 0 when ok, 1 otherwise.

- [ ] **Step 1: Scenarios:**
  - the world boots with the source registered and the job running;
  - a labelled issue becomes one task after a tick;
  - the snapshot shows `open == 1`;
  - `deliver_github_issue(start=true)` in a `run_idle` wake only drafts;
  - doctor lines per `fake_gh` state;
  - CLI status, exit 0 and exit 1.
- [ ] **Step 2: Run.** Expected: FAIL. **Implement**, including all tool pins. **Run** with artifacts, then without, plus `tests/test_m4s_wake.py`, `tests/test_hook_guard.py`, `tests/e2e/test_m4s_tools.py`, `tests/e2e/test_m4r_hook_guard.py`, `tests/test_orchestrator*.py`, `tests/test_doctor*.py`.
- [ ] **Step 3: Commit** `feat(switchboard): wire GitHub issues intake, orchestrator tool, doctor and CLI (P2b Task 8)`.

### Task 9: API

**Files:**
- Create: `sb/web/github_issues_api.py`, `tests/e2e/test_p2b_api.py`, artifact `p2b_api.e2e.json`
- Modify (fenced): `sb/web/api.py`, `sb/web/models.py` (`TaskDetailOut.github_issue`), OpenAPI regenerated

**Interfaces:** all behind the existing login and same-origin guards.
- `GET /api/github-issues` (status, cached 30 s)
- `GET /api/github-issues/issues`
- `POST /api/github-issues/issues/{node_id}/start` (409 for the wrong state or no slot; 422 with reason and fix)
- `POST /api/github-issues/deliver {issue, start}`
- `POST /api/github-issues/poll` (409 while a poll runs)
- `POST /api/github-issues/ops/{id}/retry`

- [ ] **Step 1: Scenarios:** one per route, including the 409 and 422 paths, plus the token canary appearing in no response.
- [ ] **Step 2: Run.** Expected: FAIL. **Implement.** **Run** with artifacts, then without, plus the OpenAPI test.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issues API (P2b Task 9)`.

### Task 10: Dashboard and browser flow

**Files:**
- Create: `web-ui/src/components/GitHubIssuesCard.tsx`, `GitHubIssues.tsx`, `GitHubIssueBadge.tsx` (+ tests), `web-ui/e2e/p2b.spec.ts`, `web-ui/playwright.p2b.config.ts`, `tests/e2e/p2b_server.py`
- Modify: `NewTaskSheet.tsx` (a "From GitHub issue" tab), `pages/settings/Connections.tsx` (mount the card), `pages/Inbox.tsx` (needs-confirmation and refused items), `pages/TaskDetail.tsx` and `pages/PlanPage.tsx` (badge, banners, op rows with Retry), `web-ui/package.json` (`e2e:p2b`)

**Interfaces:** mirror `LinearCard`, `LinearIssues` and `LinearBadge` and the Linear tab. The card shows "signed in as <gh login>, operator <operator_login>". Inbox items read "acme/web#12 labelled by alice — Start". Task detail reads "From GitHub acme/web#12" with one row per comment op.

- [ ] **Step 1: Write failing vitest tests first**, then the Playwright spec at phone and laptop sizes:
  1. card;
  2. inbox Start;
  3. plan gate;
  4. approve → "plan approved · succeeded";
  5. the PR link after delivery;
  6. no horizontal scroll.

  Screenshots `p2b-inbox.png` and `p2b-task.png`.
- [ ] **Step 2: Implement.** **Run** `pnpm test && pnpm build && pnpm e2e:p2b`. Expected: PASS.
- [ ] **Step 3: Commit** `feat(switchboard): GitHub issues dashboard (P2b Task 10)`.

### Task 11: Resilience, secrecy and the live checklist

**Files:**
- Create: `tests/e2e/test_p2b_resilience.py`, artifact `p2b_resilience.e2e.json`, `tests/live/test_p2b_live.py`

- [ ] **Step 1: Scenarios:**
  - `test_auth_pause_and_resume`: a 401 pauses polling and write-back with one notice; touching `hosts.yml` resumes; pending comments are then sent
  - GitHub down during write-back → still `delivered`, ops pending, sent later
  - a secondary rate limit
  - a 5xx storm → backoff to 30 min, never a failed delivery
  - **secrecy:** M4S's credential canary test (`tests/e2e/test_m4s_credential_canary.py`) runs with the new source registered and finds the canary in no worker env, sandbox, event, `gh_issue_ops` row, log or API answer
- [ ] **Step 2: Live checklist** (opt-in `-m live`, on a scratch repo). Record real output only:
  - the real stderr for 404, 401 and the rate limit
  - the `since`, `assignee` and `labels` filters
  - `events` with `labeled` and `actor`
  - the comment POST via `--input`, then listing it back
  - `Closes #N` closing the issue on merge to the default branch, and not on another base
- [ ] **Step 3: Run** the scenarios (artifact flow). The live file skips without `SWITCHBOARD_LIVE_GH_REPO`.
- [ ] **Step 4: Commit** `test(switchboard): GitHub issues resilience, secrecy and live checklist (P2b Task 11)`.

### Task 12: Docs

**Files:** `docs/superpowers/followups/README.md`, `docs/superpowers/plans/2026-10-13-switchboard-roadmap-plan.md`, `docs/superpowers/plans/README.md`, `HOW-IT-WORKS.md`, `switchboard/config.example/{switchboard,repos}.yaml`, `switchboard/README.md`. The execution record is written by the controller.

- [ ] **Step 1: Roadmap:**
  - delete the 010 section and table row, and add a Done line naming the Phase 2b PR;
  - add a Phase 0 item **L-P2b** (the live checklist above);
  - add a Phase 7 item for the shared `tracker/` base (D6) and one placeholder item **022 — Phase 2b leftovers**.
- [ ] **Step 2:** HOW-IT-WORKS gets a "GitHub issues" section (what is picked up, provenance, the brief fence, comments, `Closes`, the freeze for every delivery, settings with their defaults). `config.example` gets the `github_issues:` block and the per-repo flag.
- [ ] **Step 3:** Run the link check (010 delivery plan §3.4, check 2). Expected: only the execution-record link is flagged.
- [ ] **Step 4: Commit** `docs(switchboard): Phase 2b GitHub issues shipped`.

---

## Phase 2b done means

- AC1–AC10 of the draft hold, each pinned by a scenario.
- Every delivery refuses commit messages that would close other issues.
- The 010 section is deleted from the roadmap.

## Self-review

- **Coverage of the draft's acceptance criteria:**

  | AC | Tasks |
  | --- | --- |
  | AC1 | 6 |
  | AC2 | 6 |
  | AC3 | 6, 9 |
  | AC4 | 3, 6 |
  | AC5 | 7 |
  | AC6 | 5 |
  | AC7 | 5 |
  | AC8 | 6, 7, 11 |
  | AC9 | 11 |
  | AC10 | every scenario task |

- **Coverage of G1–G20:**
  - G1–G3 and G12–G13: Task 6
  - G4–G6: Tasks 2 and 6
  - G7–G8: Tasks 1 and 6
  - G9–G11 and G14: Tasks 1 and 3
  - G15 and G17: Tasks 4 and 7
  - G16 and G18: Task 5
  - G19: Task 6
  - G20: this plan, with the package name kept and the milestone renamed Phase 2b
- **Names used across tasks:** source `github_issue`, label `brief_github_issue_untrusted`, `tasks.github_issue`, `gh_issues`/`gh_issue_ops`, `IssuesApi`, `GitHubIssuesIntake`, `GhIssueOutbox`, `op_key`/`marker`, kv `github_issues.cursor.<alias>`, job `github_issues`.
- **Migration:** only 17 (Task 1).
