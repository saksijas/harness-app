# Switchboard M2b: execution record

Companion to the [M2b plan](2026-10-01-switchboard-m2b-dashboard.md), the
[design spec](../specs/2026-09-30-phone-first-agent-workload-design.md) ("M2 and M2b
decisions", "As built (M2b)") and the [roadmap](../specs/2026-10-01-switchboard-roadmap.md).
The plan says what was intended; this record says what was built, where it deviates and
why, what the reviews found, and what is still open. Keep it up to date when M2b code
changes.

- Branch: `switchboard-m2b`, stacked on `switchboard-m2` (plan base `ce9a154`, first
  commit `0f38e4f`, last `8b8c09c`), merged to `main` as PR #3 (`9326235`). The user
  merged it before the final review finished, so the final fix wave and this record are on
  the follow-up branch `switchboard-m2b-followup` off `main`.
- Method: subagent-driven development, as in M1 and M2. The planner executed every code
  block of the plan in a scratch clone (pytest and ruff per backend task, tsc and Vitest
  per frontend stage, build, the Playwright flow 13 times green: 600 pytest / 41 Vitest at
  the time); that run was recorded as the pre-flight check. Each task was implemented by a
  fresh agent (failure modes first, tests before code, per `AGENTS.md`), reviewed, and
  fixed in review loops; the branch then got a final review and one fix wave.
- Result after the fix wave: 611 pytest passed, 2 skipped (shellcheck), 1 deselected
  (live); `ruff check` clean; Vitest 102 passed (13 files); `npm run build` (tsc, Vite,
  `check-sw`) clean; the Playwright flow green; deterministic artifacts
  `tests/e2e/artifacts/m1_flow.e2e.json`, `m2_flow.e2e.json`, `m2b_flow.e2e.json`.

## What shipped

Commits on the merged branch (`git log ce9a154..8b8c09c`):

| task | commits | scope | review outcome |
| --- | --- | --- | --- |
| plan | `0f38e4f` | implementation plan | user: start without plan review |
| 1 | `5c8b48b` | config: Google sign-in, Web Push, dashboard dir; pop and blank every secret | clean |
| 2 | `d705958`, `e5076b9` | core paging reads, sessions, push subscriptions, `run.tool` and `message.recorded` events | 1 fix round (clamped limits, push SSRF validation, UTC sessions) |
| 3 | `1040b58`, `68ddda8` | agent and orchestrator tool calls as bounded, redacted events | 1 fix round (first line only, URLs, more credential shapes) |
| 4 | — | Google sign-in | **skipped** (user decision: Tailscale only) |
| 5 | `9ce0598` | typed dashboard API: overview, activity, files changed, conversation, queue | clean |
| 6 | `fe3658e`, `1d9c473` | server-sent event stream with resume, limits, clean shutdown | 1 fix round (zero-window client wedged a slot; cross-site streams) |
| 7 | — | Web Push | **skipped** (user decision: Telegram notifies) |
| 8 | `4f65375` | dashboard under `/app/`, OpenAPI export | clean |
| 9 | `461360c` | web-ui foundation: typed client, live events, app shell | clean |
| 10 | `d77d952` | overview: live agents, queue reorder, drafts, shortcuts | clean |
| 11 | `874355b`, `16800ca`, `be47574` | questions with keyboard answers | 2 fix rounds (selection by id, nothing pre-selected, lost-answer notices) |
| — | `3c9bddc` | roadmap (inbox, personas, reviewed PRs, LangGraph) | docs |
| 12 | `be8b9d7`, `07320a4` | run detail: live activity, files changed, steering | 1 fix round (bounded, memoised feed) |
| 13 | `90afdc1`, `208b77b` | orchestrator chat, new task form, task detail, one inbox | 1 fix round (chat keeps every message seen across Load older) |
| 14 | `90f76fe` | installable PWA and read-only settings page | clean |
| 15 | `e2160a8`, `0e03a54` | Playwright flow against the real daemon, deterministic artifact | 1 fix round (waits for badge and worker; fails on CI without Chromium) |
| 16 | `8b8c09c` | docs: dashboard, Tailscale-only access, build steps; doctor checks the build | clean |
| final | follow-up branch | whole-branch review | 1 fix wave (below) |

## Decisions that deviate from or extend the plan

Each entry: what was decided, why, and the cost if wrong.

### User decisions (2026-10-01)

- **No Google sign-in.** "I will be using tailscale so we don't need auth." Task 4 was
  skipped; every route keeps the Tailscale header lock (`require_login`) and the CSRF
  check (`require_same_origin`) only; no `/auth` routes, no server-mode refusal, no
  IdP in the e2e flow. The plan's "two locks" constraint does not apply.
- **No Web Push.** Telegram is the notification channel. Task 7 was skipped; the PWA
  (manifest, icons, service worker) stays without push subscription UI.
- **Delete nothing.** Code already built for both stays in place, unused:
  - `Settings.auth` / `Settings.push` (`AuthConfig`, `PushConfig`,
    `Settings.redirect_uri`) are marked UNUSED. Their only runtime effect is the startup
    check that refuses an `auth` or `push` block without its secret (ruling at Task 16:
    keep it, harmless, the example leaves both commented out).
  - The `sessions` and `push_subscriptions` tables are created by the schema and have
    Core methods (`create_session`, `get_session`, `save_push_subscription`, …) that only
    tests call: they are never written at runtime.
- **One inbox** (roadmap): Needs you (pending questions), Ready to inspect (idle runs),
  Failures (failure questions and failed runs), with queue and drafts beside it; the
  Overview page is the inbox. Task detail shows phase history, runs with worker identity
  and activity; outputs, validation, reviews and PRs arrive in M4. Settings shows
  accounts, capacity and repos read-only.

### Planner and pre-flight rulings

- `message.recorded` events are written (reverses M2's "messages are records" ruling,
  needed for the live chat).
- The event stream polls every 0.5 s, allows at most 8 streams, lives 15 minutes, and
  sends a refetch signal (`reset`) when a client is more than 1000 events behind.
- Files changed reads the worktree including untracked files with pinned git paths and
  never writes (`GIT_OPTIONAL_LOCKS=0`).
- Extra endpoints: queue a draft, interrupt, repos, `/api/me`.
- `npm ci --ignore-scripts` on the server; the e2e flow blocks the service worker (its
  rules are checked at build time by `scripts/check-sw.mjs`); TypeScript 5.9.3
  (openapi-typescript needs TS 5).

### Review rulings

- **Core clamps paging limits** to 1..500 (defense in depth); push subscriptions must be
  `https://` endpoints with sane key lengths (Task 2).
- **Activity redaction** (Task 3): Bash summaries keep only the first line, cut before any
  heredoc marker; WebFetch keeps scheme, host and path only; added patterns for
  `-u`/`--user`, `-p`, cookies, quoted JSON keys, `PASS`/`_KEY` names and many token
  shapes, each pinned in `test_credentials_are_redacted`; orchestrator free-text fields are
  stored as `<field>=<N chars>`.
- **Event stream** (Task 6): each response is wrapped in `asyncio.timeout(lifetime + 30)`
  so a client that stops reading cannot hold a slot; cross-site and mismatched-origin
  stream requests get 403; the `uvicorn==0.41.0` pin is commented (ASGI 2.3 disconnect).
- **`/api/me`** does not declare the Tailscale header in the schema (the browser never
  sends it).
- **Questions** (Task 11): selection is stored by question id, starts empty and is set
  only by `j`/`k` or a click, so `a`/`d` never hit an unseen or re-ordered question;
  a 409 / cancelled notice outlives its card; `/questions/:id` may open with its single
  card focused.
- **Run detail** (Task 12): the newest activity page is capped at 500 events
  (`next_before` = oldest kept id), merged with `useMemo` and rendered by a memoised feed.
- **Chat** (Task 13): every message seen is kept in a map by id, so Load older never
  loses the boundary message when the head shifts.
- **Browser flow** (Task 15): waits with `toHaveText` before recording; under CI a missing
  Chromium fails instead of skipping.

## Final review and fix wave

The final review ran on `ce9a154..8b8c09c` after the merge. Its fix wave is on
`switchboard-m2b-followup`, each fix test-first:

- **Answering a question records the run's move back to running** (review item 1, 12).
  `Core.answer_question` writes `run.status` (status `running`, `question_id`) in the same
  transaction when it resumes a waiting run. The dashboard refreshes the run view on
  question events (the named run, or every open run view when the event does not name
  one) and the accounts view on `run.status`. The m1 and m2b flow artifacts gained the
  status line on purpose; the README's "known gap" sentence is gone.
- **Redaction** (items 2, 7): the attached form `curl -uadmin:pw` is redacted while
  `git push -u origin main` stays intact; `NAME=value` covers names containing `PWD`
  (`PASSWD` was already covered by `PASS`).
- **No `/docs`, `/redoc` or `/openapi.json` on the daemon** (item 3); the schema is still
  exported offline and the committed `web-ui/openapi.json` was unchanged by this.
- **Stale config comments fixed; auth/push marked UNUSED** (item 4), code kept.
- **A null byte in a dashboard path is a 404**, not a 500 (item 5).
- **Read-only worktree queries pin `GIT_CONFIG_GLOBAL=/dev/null`** (item 8), so a
  filter from the daemon user's global config (git-lfs) never runs for a path a worker's
  `.gitattributes` assigns to it; pinned by a test with a planted global filter.
- **Untitled runs** are labelled by id in "Latest activity of …" (item 9).
- **One throwing live-event listener no longer stops the others** (item 10).
- **Enter on the agents list opens nothing until `j`/`k` selects a run** (item 14).
- **Steering and chat messages are capped at 32 000 characters** like a task body
  (`MAX_TEXT`; textareas carry `maxLength`); `web-ui/openapi.json` regenerated (the
  generated TypeScript types are unchanged: openapi-typescript does not emit `maxLength`).

Commits: `2cb118b`, `9195107`, `92f9154`, `e835822`, `c98d8f2`, `3ee352c`, `b098f96`,
`21a9158`.

## Open issues

### Deferred minors (none blocks use)

- Redaction is best effort: scheme-less userinfo in WebFetch URLs; `redis-cli -a`,
  `httpie -a`; secrets in webhook URL paths.
- Files changed: `ls-files --others` without `--directory` reads every untracked path
  before the cap; `strip()` can mangle `-z` paths with leading/trailing whitespace; an
  empty last page; a malformed `--numstat` line is a 500; the worktree's admin dir name
  under `.git/worktrees/` is assumed rather than read.
- Dashboard serving: `stat` calls run on the event loop; `/app/assets/missing` (no dot in
  the last segment) returns the shell instead of a 404.
- Live events: a reconnect after the browser gave up does not pass `?after=` the last
  event id (it gets a `reset` and refetches); the 5 s retry has no backoff; queries retry
  on 4xx; the schema drift check is a pytest, not part of `npm run build`.
- Overview: a live refetch during a reorder can briefly show the old order; drag tracks
  by index rather than task id; no drag handle on phones (the buttons are the phone
  path); no `aria-current` on the selected run; the overview silently shows at most 50
  runs; run events refresh every open task view, not only the run's task.
- Run detail: a live event appended during an in-flight newest-page refetch can be
  overwritten; at the 500-event cap every live event moves `next_before`, so an
  in-flight Load older can be discarded on a chatty run, and `older` grows per event
  after the first Load older (bounded by the session).
- PWA: duplicate manifest precache entry; `check-sw.mjs` matches string literals and may
  break (closed) across minifier upgrades; code-splitting would need an update prompt with
  `skipWaiting`.
- Docs: cosmetic line wrapping in the READMEs. `switchboard doctor` requires `sw.js` while
  the daemon only checks `index.html` (intentional).
- The e2e flow leaves its temp dirs (delete-nothing rule). One run of eight during the fix
  wave failed at step 8 (the queue list was empty after 5 s on the phone viewport); the
  next seven passed.

### Unused by decision

- `sessions` and `push_subscriptions` tables: created, never written at runtime.
- `Settings.auth` / `Settings.push`: no runtime effect beyond the startup secret check.

## Verification

```bash
cd switchboard
uv run pytest -q          # 611 passed, 2 skipped, 1 deselected
uv run ruff check .       # clean
cd web-ui
npm ci --ignore-scripts
npx vitest run            # 102 passed (13 files)
npm run build             # tsc, vite build, check-sw: clean
npm run e2e               # 1 passed; SWITCHBOARD_UPDATE_ARTIFACTS=1 re-records
```
