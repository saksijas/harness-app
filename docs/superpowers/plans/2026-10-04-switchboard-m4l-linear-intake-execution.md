# Switchboard M4L: execution record

Companion to the [M4L Linear intake design](../specs/2026-10-04-switchboard-m4l-linear-intake-design.md),
the [M4L plan](2026-10-04-switchboard-m4l-linear-intake.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M4L)") and the
[M4 execution record](2026-10-04-switchboard-m4-delivery-execution.md). The plan says
what was intended; this record says what was built, where it deviates and why, what the
reviews found, and what is still open. Where the plan and the code differ, the code is
what is described here. Keep it up to date when M4L code changes.

> **Placeholders.** The final review (security and product) and its fix round were not
> known when this record was written (Task 16, at `b2f0bcb`). "Final review and fix
> round" is a placeholder the controller fills in; the open items marked "open; final
> fix round" are updated there.

## Method

- **Branches.** The spec and plan `abe380f` were written on `switchboard-m4l-plan` (off
  the M4 plan branch) and brought onto the build branch as `dc551e2`. The build branch
  `switchboard-m4l` is M4's final head `2603c01` plus `dc551e2` (the plans README
  conflict resolved by hand). M4 (PRs #8 and #9) was merged into `main` by the operator
  on 2026-10-05 at 12:38 (`d986ab0`), so the M4L PR targets `main` directly
  (`2603c01` is an ancestor of `main`). Every task ran in its own git worktree and
  branch (`m4l-t<N>`; the wave-1 security fixes on `m4l-w1-fixes`) and was merged by
  the controller with `--no-ff`. This record and the docs were written on `m4l-t16` off
  `b2f0bcb` (every code task merged).
- **Unattended.** The operator authorised the unattended run on 2026-10-04 ("finish M4
  → M4L → M4b as stacked PRs, then start M5; I merge in the morning") and was asleep.
  Every open decision was made by the controller or the agent as the simplest safe call
  and recorded here (the spec's U1-U23 were already unattended decisions). The plan
  review was skipped for speed; instead Task 1 began with a drift audit of the plan's
  "M4 interfaces this plan relies on" against M4's merged code (`m4l-drift.md` in the
  session scratchpad), with the controller's rulings D1-D5 (below) given to every
  wave-1+ agent.
- **Process rules** (a controller briefing, `m4l-briefing.md`, given to every agent):
  failure modes first, tests before code, E2E as the primary mechanism; never delete
  anything (unused code marked UNUSED); never weaken an assertion (a deliberate change
  is listed below); `/usr/bin/git` and the node path to vitest (a shell hook rewrites
  `git` and `vitest`); fenced `# M4L Task <n>` blocks in shared files; migration 5; no
  live Claude, Codex, gh, GitHub or Linear (FakeLinear only, never a real key); M4's
  wake rules for any orchestrator tool; the M3 security rulings must not regress; the
  sudoers `env_keep` names unchanged (M4L added none).
- **Parallel waves** from the plan's dependency graph. Merge times
  (`git log --format='%ci %s' dc551e2..b2f0bcb | grep Merge`, all 2026-10-05, -0400):

  | wave | tasks | merged |
  | --- | --- | --- |
  | 0 | T1 | `fa411c9` 08:36:26 |
  | 1 | T4, T5, T3, T2, T6 | T4 `4c4007a` 08:52:33, T5 `6d8e827` 08:54:46, T3 `b6cff5d` 08:55:27, T2 `25258e4` 08:57:26, T6 `0980028` 09:00:05 |
  | 2 | T9, T8, T7 | T9 `41a0ef6` 09:13:55, T8 `1209c25` 09:22:45, T8 into T7 `9ab7782` 09:35:18, T7 `cc0c81e` 09:35:46 |
  | wave-1 fixes | `m4l-w1-fixes` | `0ba4a6b` 09:39:22, then the fixture fix `630452e` 09:40:38 |
  | 3 | T10, T11 | T10 `c4c176c` 10:01:56, T11 `36a590a` 10:01:56 |
  | 4 | T12, T13, T14 (and T15, started early) | T12 `138ff96` 10:11:39, T13 `76303e5` 10:30:07, T14 `afbbb71` 10:30:15, T15 `b2f0bcb` 10:30:20 |
  | 5 | T16 (this record and the docs) | this branch, `m4l-t16` |

  Wave 2 started early, off `25258e4` (before Task 6 merged), because T7, T8 and T9 do
  not depend on T6. The wave-1 review was one read-only **security review over the
  whole wave** (Tasks 1-5, plus two points from Task 6), not per task; one fix agent
  (`m4l-w1-fixes`, off `0980028`) answered it while wave 2 ran. Wave 2's plan order "T8
  before T7" held: T8 merged first and was merged into T7's branch (`9ab7782`, T7's
  outbox stub replaced by the real `LinearOutbox`) before T7 merged. Wave 3's "T10
  first" held (same second, T10 first). Task 15 (the browser flow) started as soon as
  Task 12 merged, while Tasks 13 and 14 were still running; the three merged together
  (T13, T14, T15), with the shared `m4l_harness.py` conflict rebuilt as HEAD plus Task
  14's appended block.
- **Account-switch stall.** The run hit the usage limit once more (10:18) with Tasks 13,
  14 and 15 in flight (and M4b's wave 1 running in parallel). The controller recorded
  the state (merged through T12 at `138ff96`; what to collect; the T13/T14 harness
  merge rule), switched accounts and resumed; every in-flight branch was collected,
  nothing was redone. An earlier stall right after Task 1's dispatch cost nothing either.
- **M4b in parallel.** M4b's build (`switchboard-m4b`, off `630452e`) started while M4L
  waves 3-4 ran; its waves 0-2 touch no M4L file. Its waves 3+ wait for M4L.
- **Live tests: none run.** No real Linear, no provider quota (see "Live checklist").

## What shipped

Commits (`git log --oneline dc551e2..b2f0bcb`). "Merged" is the merge commit on
`switchboard-m4l`. Tasks 1-5 were covered by the wave-1 security review ("ready with
fixes"; findings and fixes under "Rulings"); Task 6 had two points checked by that review
(7a and (b) below). Tasks 7-15 had no separate review recorded: the controller checked
each task's report and suite before merging, and the final review (two read-only
reviewers over the whole branch; see "Final review and fix round") covers them.

| task | commits (merged) | scope | review verdict | fix commits |
| --- | --- | --- | --- | --- |
| 1 | `e5eb579` (`fa411c9`) | migration 5 (`linear_issues`, `linear_ops`), `LinearSettings`, `Settings.linear_config_dir`/`linear`, `RepoConfig.linear_project`, the Linear dir in `sandbox_deny_read`, `LINEAR_*`/`SWITCHBOARD_LINEAR_*` scrubbing, `lin_api_`/`lin_oauth_` redaction, `linear/models.py`, M4 intake seams (`BriefMessage.author`, `Brief.external_label`, one brief JSON shape, the Linear markdown branch, `admit_delivery` sets `linear_id`, `register_source`/`unregister_source`) | wave-1 security review: no finding against it | |
| 2 | `d370d60` (`25258e4`) | `linear/client.py` (strict parsing, `LinearAuthError`/`LinearUnavailable`/`LinearRejected`/`LinearUncertain`/`LinearRateLimited`, budget headers), `linear/queries.py` (12 `Sb*` documents, 3 mutations), `tests/fakes/fake_linear.py` (strict query text, fault injection) | wave-1 security review: ready with fixes (I1, I3, I6) | `40441ec`, `522ba94`, `bfd6fe9` |
| 3 | `7959c4c` (`b6cff5d`) | `linear/auth.py` (O_NOFOLLOW read per poll, fingerprint, atomic write, move-aside), `linear_cli.py` (`linear login\|status\|logout`), the `m4l_linear_login` artifact | wave-1 security review: minors (logout dir check, tighten by descriptor) | `b215f0c` |
| 4 | `a2c8b2d` (`4c4007a`) | `linear/brief.py`: routing, label provenance, bounded capture, content parts and diff, `parse_issue_ref` | wave-1 security review: ready with fixes (I2) | `8f100dc` |
| 5 | `45699f7` (`6d8e827`) | `linear/writeback.py`: `facts`, `desired_ops`, comment rendering (agent text fenced), `forward_target_ok` | wave-1 security review: ready with fixes (I4) | `fb6b346` |
| 6 | `f60441d` (`0980028`) | M4 seams: the `brief_linear_issue_untrusted` fence on plan/revision/build/review prompts, `core/models.agent_title` ("Linear issue ENG-1" everywhere an agent, the orchestrator or the Telegram head sees a title), the PR identity line | two points checked by the wave-1 review: 7a (fixed), (b) no fix; I5 (manual runs) | `673861f`, `f101a2c`, `d07e901` |
| 9 | `aabac00` (`41a0ef6`) | doctor `linear`, `linear env`, `linear key`, `linear auth`, `linear mapping`, `linear config isolation`, `sbcodex linear config isolation`; the laptop Codex risk names the dir; `check-worker` masks `/srv/switchboard/linear` | no separate review; found the `linear status` label bug (fixed in `b215f0c`) | |
| 8 | `3908a5a` (`1209c25`) | `linear/outbox.py`: derive from rows (`ON CONFLICT DO NOTHING`), `attempted` committed before each mutation, reconcile first, 1/2/4/8/16-minute backoff, `failed` after 6, operator retry; `outbox_world` fixture | no separate review; carried the controller's wave-1 rulings (below) | |
| 7 | `3749d55`, `9ab7782` (`cc0c81e`) | `linear/intake.py` (poll, route, provenance, slots, admission, backoff, change and detach flags, notices, `LinearSource`), `linear/records.py`; `kv['linear.poll']` | no separate review; carried the controller's rulings (below) | `630452e` (fixture, after the wave-1 fixes) |
| w1 fixes | `40441ec` .. `b215f0c` (`0ba4a6b`) | the wave-1 security review's seven Important findings and minors | | |
| 10 | `561b51f` (`c4c176c`) | `app.build(linear_transport=, linear_autopoll=)`, the Linear loop, `LinearSource` registered per build and unregistered on shutdown, `deliver_linear_issue` (M4's tool model), the snapshot `linear` block, `tests/e2e/m4l_harness.py` and the smoke artifact | no separate review | |
| 11 | `6b7cc75` (`36a590a`) | `web/linear_api.py`: `GET /api/linear`, `GET /api/linear/issues`, `POST .../issues/{id}/start`, `POST /api/linear/deliver`, `POST /api/linear/poll`, `POST /api/linear/ops/{id}/retry`, `TaskDetailOut.linear`; OpenAPI regenerated | no separate review | |
| 12 | `910f63d` (`138ff96`) | dashboard: Settings Linear card, inbox *From Linear*, task and plan banners, Linear write-back rows with Retry, New task's From Linear | no separate review; two backend gaps noted (open items) | |
| 13 | `fd6e487` (`76303e5`) | E2E scenarios 1 (`m4l_intake`) and 2 (`m4l_brief`) | **one production bug**, fixed in `fd6e487` | |
| 14 | `e1714b1` (`afbbb71`) | E2E scenarios 3 (`m4l_writeback`), 4 (`m4l_resilience`), 5 (`m4l_auth`) | no production bug | |
| 15 | `e4b61c9` (`b2f0bcb`) | browser flow `web-ui/e2e/m4l.spec.ts`, `tests/e2e/m4l_server.py`, `playwright.m4l.config.ts`, `npm run e2e:m4l`, `m4l_browser.e2e.json` | controller check: passed, no production bug | |
| 16 | this branch (`m4l-t16`) | READMEs, deploy README (step 6c, item 17, the M4L live checklist, Upgrading to M4L), config examples, roadmap "As built (M4L)", plans index, this record, `tests/test_docs_m4l.py` and the Linear names in `tests/test_docs_m3c.py` | final review: security and product both *ready with fixes* | `m4l-final-fixes` (`a533980`..`0bbeaaf`, merged `3e0343e`), `m4l-fence-refs` (`0325bff`, `e7f2f88`, merged `1e3ea0d`) |

Test counts along the way (`uv run pytest -q` from `switchboard/`): 3044 passed at Task
1; 3065-3108 at the single wave-1 merges (each task's own count); 3277 at Task 9, 3276 at
Task 8, 3311 at Task 7; **3470 passed, 17 skipped at `630452e`** (waves 1 and 2 and the
wave-1 fixes); wave 3's targeted tests 94 passed at `36a590a`; 3524 at Task 13 and 3529
at Task 14 (each on its own branch); **E2E 51 passed at `b2f0bcb`**. Final counts at `1e3ea0d`:
full suite **3570 passed, 17 skipped, 9 deselected** (7m58s); `ruff check .` clean;
E2E 51 passed, stable on two runs and from a `claude-501` checkout path; web-ui vitest
**230 passed**, `npm run build` ok, `npm run e2e` 1, `npm run e2e:m4` 2, `npm run e2e:m4l` 1.

## Rulings during execution

### Drift rulings D1-D5 (controller, before wave 1)

The drift audit (`m4l-drift.md`) listed every place the plan's view of M4 differed from
M4's merged code; most were names and line numbers, adapted by each task ("the code
wins"). Five changed behaviour or an interface and were ruled:

1. **D1, notices are recorded rows.** M4's `engine.notify_operator` takes the id of a
   `core_to_user` message row already recorded, not text. A Linear notice is recorded
   (`core._record_message_tx`) in the same transaction as the issue's `notified_json`
   mark and then posted by id, so a restart re-sends it through M4's
   `resend_undelivered`. Without Telegram nothing is recorded for Telegram.
2. **D2, Switchboard-made titles (security).** M4 puts `task.title` unfenced into every
   prompt template's `$title` slot and the session-move handoff; for a Linear task the
   title is attacker-writable. Agents, the handoff, routine and orchestrator wakes, the
   status snapshot and the Telegram head get "Linear issue ENG-1"
   (`core/models.agent_title`); the real title stays inside the fenced brief. A composer
   called with `brief_source="linear"` refuses any other title.
3. **D3, the plan-gate head.** The plan's "Plan for ENG-1: <title>" was dropped: Linear
   questions keep M4's head form with the made title, "🧭 Linear issue ENG-1 · delivery",
   so the real title never reaches Telegram's head and M4's artifacts stay unchanged.
4. **D4, the orchestrator tool follows M4's tool model.** `deliver_linear_issue` is
   `@_guarded` with an args dict and returns `_ok`/`_error` (no `ToolError`); it starts
   planning only when `_user_wake()` names a known message, is refused in routine wakes,
   uses M4's per-message duplicate guard, and is added to `policy.TOOL_NAMES`, the prompt
   and the pinned tool-list test.
5. **D5, the snapshot reads a kv record.** `status_snapshot(core)` has no settings, so the
   poller writes `kv['linear.poll']` (status plus `on`, `max_open`) and the snapshot's
   `linear` block reads it; identifiers only, never issue text or the key.

### Wave-1 security review: ready with fixes

One read-only reviewer over Tasks 1-5 (and two Task 6 points). Seven Important findings,
all fixed on `m4l-w1-fixes` (merged `0ba4a6b`):

- **I1, an undecodable answer leaked the request** (`40441ec`). `httpx.DecodingError` is
  not a `TransportError`: it escaped `LinearClient._send` with the request (and its
  `Authorization` header) attached, and a mutation in that state was not reported as
  uncertain. Every `httpx.HTTPError` and `StreamError` now maps like no answer
  (`LinearUnavailable`, `LinearUncertain` after a mutation), outside the handler, so no
  httpx exception is in the chain. FakeLinear gains a `badencoding` fault.
- **I2, label rename bypassed provenance** (`8f100dc`). A label the operator added as
  "bug" and a teammate renamed to "switchboard" passed as "added by me". The issue query
  reads each label's `updatedAt` and the issue's `createdAt`; a label changed after the
  add entry (or after creation on the creator path), or an unknown time, is
  `needs_confirmation`.
- **I3, history completeness** (`522ba94`). A `history(last: 50)` window with 50 entries
  may have cut older ones whatever `hasPreviousPage` says; it now counts as incomplete,
  so provenance fails closed.
- **I4, predictable comment ids** (`fb6b346`). Comment ids were UUIDv5 of a public
  namespace and the op key: anyone could post under the id first and have it adopted as
  Switchboard's. `store.connect` now creates one 32-byte install secret (`kv
  install_secret`, never changed); `comment_uuid` is HMAC-SHA256(secret, op key) with the
  v4 bits set; `comment_exists` reads the comment's author and the viewer in one request
  and raises `LinearRejected("ID_TAKEN")` for anyone else's comment. `SB_NAMESPACE` is
  UNUSED. Live items (b2) and (c1) were added.
- **I5, manual runs got the issue text unfenced** (`673861f`). `core/runs.build_prompt`
  appended `task.body` raw; for a Linear task it is now inside the
  `brief_linear_issue_untrusted` fence.
- **I6, order dependence** (`bfd6fe9`). The client sorted comments and history but left
  ties to the server; it sorts by `(createdAt, id)`, and FakeLinear serves either wire
  order (`newest_first=`), every client test running both. Live item (b1) was added.
- **7a, Linear magic words** (`f101a2c`, `d07e901`; the review's point (a) on Task 6).
  Linear's GitHub integration links, and after a magic word closes, any issue a PR or a
  pushed commit names, and the PR title is the (attacker-writable) task title.
  `body.neutralise` breaks Linear identifiers and `linear.app/` with a zero-width joiner
  in the PR title and every agent-written field (the identity block, Switchboard's own
  values, is exempt so it still links the delivery's own issue); at freeze, a Linear
  delivery whose commit messages name another Linear identifier is a `linear_refs`
  fix-up back to the builder (no cycle).
- Point (b) on Task 6, whether the "PR opened" notice reaches the orchestrator's history
  unfenced: it does not; no fix.
- **Minors** (`b215f0c`): `auth.disable_key` checks the opened directory with `fstat`
  (0700, owned by this user) like `write_key`; `linear login` tightens the dir through an
  `O_NOFOLLOW` descriptor (`fchmod`), never `chmod` by path; `linear status` passes the
  configured label (Task 9's finding); routing's casefolded duplicate-project warning is
  skipped (it needs a projects query routing does not have).

### Controller rulings to Tasks 7 and 8

- **Task 7.** One oversized issue (an answer over the client's size cap) is refused on
  its own row, not by a global backoff for the whole poll; the poller's outbox goes
  through one seam (a stub until T8 merged, then the real `LinearOutbox`); the discovery
  cursor moves only from fully read pages, to the maximum `updatedAt` seen, and never
  past the pass start (an unfinished pass resumes next poll).
- **Task 8.** Once a delivery is cancelled or taken over, unsent ops of an earlier
  milestone are `skipped` (maybe-sent ops are reconciled first, then adopted or
  skipped); a comment id someone else took (`ID_TAKEN`) fails the op visibly and is
  never adopted.

### Other rulings

- **Laptop default dir.** `linear login` without `linear_config_dir` uses
  `/srv/switchboard/linear` on a server and `<state dir>/linear` on a laptop (inside the
  dir home confinement already denies).
- **Notice link.** The plan's `{base_url}/app/inbox` does not exist: notices link
  `{base_url}/app/` (the inbox is the Overview page).
- **Global source registry.** M4's `intake.SOURCES` is process-global, so `build()`
  registers its `LinearSource` and the lifespan unregisters it (a stale source from a
  previous app in the same process never kicks a dead loop).

## Decisions as built

The plan's "Decisions made in this plan" hold as built, with these notes:

1. **One Linear loop** per daemon (poll then pump), plus a kick from `on_delivered`
   (M4's `finish_delivered`, also run by recovery) that runs only the pump.
2. **Linear is decided at startup** by `linear_config_dir`; the key is read per poll
   (rotation needs no restart; turning Linear on does). Linear off clears a stale `on`
   in `kv['linear.poll']`.
3. **The fake is strict**: it asserts each request's text equals the client's constant,
   refuses unknown filter keys, accepts only given keys, and refuses non-v4 comment ids.
4. **Comment ids**: not UUIDv5 as planned but HMAC-SHA256 of the op key under the
   install secret, v4 bits set (I4); still deterministic across restarts.
5. **State ops always read the issue first** (the read is also the forward-only check);
   "already there" is `succeeded` (adopted).
6. **`own_comment_ids` counts every comment op** whatever its state (by
   `request_json.comment_id`), so a comment that may exist is never fed back into a
   brief or counted as an issue change.
7. **Malformed Linear data is not an outage**: `last_error`, no exponential backoff; an
   oversized issue is refused on its row.
8. **Doctor's Linear query runs with `asyncio.run`**, two read-only queries
   (`SbViewer`, `SbWorkspace`); only the key's fingerprint is printed.
9. **No new wake kind**; the orchestrator sees Linear through the snapshot (identifiers)
   and its one tool.
10. **The Linear API routes are 409 "Linear is off"** without Linear, except `GET
    /api/linear`, which explains how to turn it on (`problem`/`fix`). Refusals use M4's
    detail object `{reason, fix, message}`; starts return 201 `CreatedTaskOut`.
11. **The browser flow has its own server and config** (`m4l_server.py`,
    `playwright.m4l.config.ts`, `npm run e2e:m4l`), excluded from `npm run e2e`.
12. **Titles**: Switchboard-made "Linear issue ENG-1" for agents, the orchestrator and
    the Telegram head (D2, D3); the PR title and the "PR opened" notice keep the real
    title (neutralised, 7a). The PR identity line is `brief source linear ENG-1
    (https://linear.app/<workspace>/issue/ENG-1)`, slug-free.

### The plan's M4 names, as M4's code has them ("code wins")

| the plan said | M4's merged code | M4L uses |
| --- | --- | --- |
| `engine.notify_operator(text)` | `notify_operator(message_id)`, a recorded `core_to_user` row posted by `telegram.post_recorded` | D1: record the row in the notice transaction, post by id |
| `async def deliver_linear_issue(self, issue, start)` raising `ToolError`, `wake.kind == "user_message"` | `@_guarded async def tool(self, args) -> ToolResult`, `_ok`/`_error`, `_user_wake()`, `ROUTINE_WAKE_TOOLS`, `_delivery_state` | D4 |
| identity key `brief_source` | `"brief source"` (with a space), rendered through `body._line` (escapes `_`) | value change in `publication.py` only |
| plan gate "Plan for ENG-1: <title>" | every workflow question's head `🧭 {task.title} · delivery` | D3: "🧭 Linear issue ENG-1 · delivery" |
| brief fenced in plan, revision, build, review and rereview | fenced in `plan_prompt`, `revision_prompt`, `build_prompt`, `_review_data`; `rereview_prompt` has no brief | `brief_source` on those four; plus manual runs (I5) |
| `IntakeSource` = `name`, `on_delivered` | also `capture(...)` | `LinearSource.capture` delegates to `linear.brief.capture` |
| `PublishStep` calls `SOURCES[...].on_delivered` | `engine.finish_delivered` → `_on_delivered_once`, also from `recover()` | kick only; registered per build, unregistered on shutdown |
| `status_snapshot` with settings | `status_snapshot(core)` | D5: `kv['linear.poll']` |
| omitted-comments marker `id="omitted"` | M4's cut marker `BriefMessage("", "note", ...)` | M4's convention (`id=""`) |
| `w.clock.advance(minutes=…)`, `linear_world.notices` texts, `from … import fixture` | `Clock.tick(seconds)`; `World.notices` are message ids; fixtures assigned (`world = workflow_fixtures.world`) | adapted in each test |
| `m4_harness.World` config and build hooks | none: YAML written in `__init__`, `start()` calls `build` | `LinearWorld` edits YAML after `__init__` and overrides `start()` |
| `/app/inbox` | the inbox is Overview `/` | `/app/` in notices and tests |
| Task 11 errors as `"<reason>; fix: <fix>"` | M4's detail object (`web/workflow_api.refusal`) | the detail object |
| `RunSpec.env` (Task 14) | `RunSpec` has no env | asserted through `scrubbed_overrides`, `isolation_options`, `codex_env`, `validation.macos_deny_read` |
| `check-worker` default `SB_MASK_DIRS` exercised by tests | tests always set the knob | the default line's text is asserted |

## Deviations from the plan

- Branching and waves as in "Method": the plan review was replaced by the drift audit;
  wave 2 started before Task 6 merged; the wave-1 review was one security review for
  the wave; Task 15 ran beside Tasks 13 and 14.
- Task 1: the plans README line from `dc551e2` was reworded so `test_docs_m4` passed
  (Task 16 replaced it with the link). `LINEAR_TEAM_RE` was defined for Task 9 (unused
  until then).
- Task 2: query answers over the size cap are `LinearUnavailable`; Task 7 catches them
  per issue (ruling). Timestamps are normalised to fixed-width UTC so the cursor sorts as
  a string. The detail query reads `comments(last: 100)` and the brief keeps the newest
  `max_comments`.
- Task 4: a repo whose `linear_project` matches beats a team-only repo; an empty Linear
  title falls back to the identifier (M4's admission refuses an empty title).
- Task 5: a not-approved draft names M4's `unresolved_source` ("not approved by review",
  "validation failures unresolved", "agent configuration changes denied"); agent text in
  comments is fenced (`neutralise` kept as the plan's interface, UNUSED); a delivery
  stopped before any write-back derives nothing; a malformed PR receipt derives no PR
  ops; the plan comment says "plan approved, building now" while the delivery runs.
- Task 6: D2 and D3 (titles, head); the PR identity URL is slug-free.
- Task 7: notices per D1; `poll_once(force=True)` (Poll now) ignores backoff but not a
  rejected-key pause; `start_issue` on an unknown row is a 404.
- Task 9: doctor names as listed (the spec's `worker linear dir` is `linear config
  isolation` / `sbcodex linear config isolation`, the M3c probe names). Every server
  `run_checks` in tests needs `linear_query=` once Linear is on, or it would reach the
  network.
- Task 10: a second, different issue in one user message is refused (a new message is
  needed); the same issue replayed returns `ALREADY_CREATED`.
- Task 11: `GET /api/linear/issues?intake=…` (422 for an unknown intake), newest first,
  at most 200; issue URLs are rebuilt from the workspace and identifier, never taken
  from Linear. `LinearStatusOut` had no explicit `on` (fixed in the final fix round,
  `05be2e5`).
- Task 12: there is no inbox route, so *From Linear* sits inside *Needs you* on the
  Overview page; New task has a "From Linear" section, not a tab; `RepoOut` lacked the
  Linear fields, so Settings had no mapping table (fixed in the final fix round,
  `05be2e5`).
- Task 13: harness additions `w.tasks`, `row`, `cancel`, `add_repo`, `telegram_settled`;
  trap: `LinearWorld.fake` (FakeLinear) shadowed M4's `World.fake(runtime)`, so runtimes
  are `w.runtimes[rt]` (renamed `linear_fake` in the final fix round, `5eb9cc1`).
- Task 14: harness helpers `plan_to_gate`, `answer_gate`, `build`, `review`,
  `wait_status`, `op_rows`, `recorded_texts`, `assert_no_key`.
- Task 16 (this task): the docs guards are `tests/test_docs_m4l.py` (plus the Linear
  names in `tests/test_docs_m3c.py`'s `DOCUMENTED_CHECKS`). The plan's
  `tests/live/test_m4l_live.py` was **not** written: no live Linear was allowed in this
  run, so it could not be checked even once; the live checklist is the deploy README's
  "M4L live checklist" (step 11) and an open item. The plan's Step 3 web-ui and OpenAPI
  checks were run by Tasks 11, 12 and 15 and are repeated by the final review.

## Tests changed deliberately

Each by a ruling or a reviewed behaviour change; no assertion was weakened.

- Task 1 (`e5eb579`): `test_claude_brain` and `test_claude_runtime` (the Linear names
  blanked in the CLI env), `test_env` (the scrub set gains the two Linear names),
  `test_intake` (one brief JSON shape: `author` and `external_label`, null outside
  Linear), `test_migration_4` ("migrating twice" pins M4's migrations on a raw
  connection, since `connect` now migrates to 5).
- I2 (`8f100dc`): `test_linear_brief`'s `LABEL` carries an `updatedAt` before every
  history entry.
- I4 (`fb6b346`): `test_linear_writeback`'s comment ids (HMAC with the install secret).
- `630452e`: the poller fixture derives its own comment ids with the install secret.
- Task 7/8 merge (`9ab7782`): the poller tests' outbox seam returns the real
  `LinearOutbox`; `StubOutbox` is UNUSED.
- Task 10 (`561b51f`): `test_claude_brain` (13 allowed tools), `test_orchestrator_tools`
  (`TOOL_NAMES`), `test_orchestrator_persona_tools` (13 specs),
  `test_orchestrator_delivery` (the routine-wake blocked calls include
  `deliver_linear_issue`).
- Task 12 (`910f63d`): `web-ui/e2e/m2b.spec.ts` also checks the Linear "off" card at
  phone width.
- Task 15 (`e4b61c9`): `playwright.config.ts` ignores `m4l.spec.ts` as it does
  `m4.spec.ts`.
- Task 16: `test_docs_m3c.py`'s `DOCUMENTED_CHECKS` gains the Linear names, and its
  doctor runs turn Linear on with a fake `linear_query`.
- No M4 or earlier E2E artifact changed: `git diff --stat dc551e2..b2f0bcb --
  switchboard/tests/e2e/artifacts` lists only the eight `m4l_*` files.

## E2E artifacts

Every scenario runs on `tests/e2e/m4l_harness.py` (`LinearWorld`, M4's `World` plus
FakeLinear behind `httpx.MockTransport`, Linear UUIDs aliased `uuid<n>`) and writes a
deterministic artifact compared on every run (`SWITCHBOARD_UPDATE_ARTIFACTS=1`
regenerates). sha1 at `b2f0bcb` (`sha1sum`):

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| `linear login` | `tests/test_linear_cli.py` | `m4l_linear_login.e2e.json` | `dbb89d77087c1f44e2be597c337ee8b892095acf` |
| harness smoke | `test_m4l_harness_smoke.py` | `m4l_harness_smoke.e2e.json` | `93837dfef1daa99c29674ae4d45d11b445875b54` |
| 1 intake | `test_m4l_intake.py` | `m4l_intake.e2e.json` | `8ffb6decd0f25b2476c31e6641a2bf3729d7ba5b` |
| 2 brief | `test_m4l_brief.py` | `m4l_brief.e2e.json` | `81b67a57bf2a30f732d49821c47aae071b21e37f` |
| 3 write-back | `test_m4l_writeback.py` | `m4l_writeback.e2e.json` | `b605e836d15aedad004cfc6c69937838022277e3` |
| 4 resilience | `test_m4l_resilience.py` | `m4l_resilience.e2e.json` | `e61ffc0f1289402c4915301ae079856afec0837d` |
| 5 auth and secrecy | `test_m4l_auth.py` | `m4l_auth.e2e.json` | `2e90ff44d85704d61a17d4eb22351f0ddd9e5f5b` |
| browser flow (Task 15) | `web-ui/e2e/m4l.spec.ts` | `m4l_browser.e2e.json` | `06503f06359c192f9240b8220d168f68d8392a6e` |

What the scenarios show, in short: (1) label intake exactly once (a replay and a crash
between admission and the link adopt), unroutable and needs-confirmation notices once
each, `max_open` on poll, Start, the manual pick and the orchestrator (drafts count),
the oldest waiting issue first, a repo-list fix re-considered, a `run_idle` wake only
drafting while a user message starts, another workspace's URL refused; (2) a hostile
title and description and 47 comments (Switchboard's own and an empty one excluded, 15
omitted, the operator marked "(you)"), the Planner read-only and seeing issue text only
inside the fence with one closing marker, no URL fetched, an edit giving banner facts
only, Done detaching while the plan gate stays answerable; (3) nothing at the gate, the
approval comment and In Progress, a commit naming ENG-99 as a `linear_refs` fix-up, a
lost PR-comment answer across a restart adopted (never reposted), the PR title and body
breaking ENG-99 while the identity line names ENG-1, a `publish_draft` saying "not
approved by review" and staying In Progress, a cancel during the build posting one
stopped comment, a cancel at the gate writing nothing; (4) a rate-limit reset honoured,
60/120/240 s outage backoff, every mutation failing while M4 still delivers, a missing
"In Review" skipped and named by doctor, a teammate's comment under our id failing with
`ID_TAKEN`, Done before the PR skipping the review move, six failures then the
operator's retry; (5) Linear off leaving M4 unchanged, `LINEAR_*` never reaching Claude,
Codex or either check sandbox, a revoked key pausing with one notice and a new key file
resuming, neither key in the DB, log, API responses, Telegram, prompts or artifact; the
browser flow: a teammate's labelled issue, Start from the inbox, the plan gate, approve
on a phone, the write-back rows, the PR and the attachment row.

## Production bugs the E2E caught

- **Manual picks marked detached** (Task 13, scenario 1, fixed in `fd6e487`,
  `linear/intake.py` `_refreshed`). An issue picked by id or URL (no label, not
  assigned) was flagged detached ("unassigned in Linear" / "the `switchboard` label was
  removed") on its first poll, though it never had either. Only a lost assignee or label
  now detaches.
- **`linear status` checked the wrong label** (found by Task 9 while writing doctor's
  `linear mapping`, not by an E2E; fixed in `b215f0c`). `linear_cli._workspace` called
  `client.workspace()` without the label, so a custom `linear.label` was reported as not
  found; it now passes `settings.linear.label`.
- **The poller fixture's comment ids** (`630452e`, a test fixture, not production code).
  After the I4 fix, the shared poller fixture still derived Switchboard's own comment ids
  the old way, so the merged suite saw them as foreign; it now uses the install secret.
- Tasks 14 and 15 found no production bug.

## Live checklist

**Not run.** No real Linear workspace or key was used, and nothing was sent to Linear.
Each item is in the deploy README's "M4L live checklist" (step 11); record the real
output here, and a mismatch as an open item with a fix in `linear/queries.py` /
`linear/client.py` (the fake changed to match), never a fake adjusted on its own.

- (a) `viewer`, the discovery query with `isMe`, the label filter (`eqIgnoreCase`), the
  state-type filter and `updatedAt` (shapes and filter semantics).
- **Sort direction**: the order `issues(orderBy: updatedAt)` pages come in (the plan's
  inexact point 9); the cursor only advances after a fully read poll, so either order is
  safe, but more than 200 matching issues behave differently.
- (b) `comments(last:)` and `history(last:)` with `addedLabelIds` and `actor`.
  (b1) the wire order of both and whether `last: N` returns the newest N (else switch
  to `first:`); (b2) a label's `updatedAt` moves on a rename and not on add/remove, and
  the issue's `createdAt`.
- (c) `commentCreate` with a client id, a second create with the same id refused,
  `comment(id:)`. (c1) `comment(id:) { user { id } } viewer { id }`: the author for the
  key's own comment, `user: null` for a bot's; a non-v4 id refused.
- (d) `attachmentCreate` twice with one URL → one attachment.
- (e) `issueUpdate` with a `stateId`.
- (f) a 401 and the rate-limit header names.
- (g) the doctor lines on the host as root, with the daemon user's key.
- Checklist item 17's round trip on the host (label → plan gate → In Progress → PR → In
  Review).

## Open items

- Everything under "Live checklist"; `tests/live/test_m4l_live.py` does not exist.
- ~~`RepoOut` lacks `linear_team` / `linear_project`~~: fixed in `05be2e5` (the
  Settings card's mapping table).
- ~~`LinearStatusOut` has no explicit `on`~~: fixed in `05be2e5`.
- ~~The `linear_refs` commit check is too broad~~: fixed in `d35c41d` (configured team
  keys, case-sensitive, plus linear.app links).
- ~~A flaky macOS sandbox control under load~~: fixed in `3d44a6a` (a 120 s monotonic
  deadline).
- The spec's `problems[]` on the status and the 30-second status cache were not built
  (the status has `problem` / `fix`, `backoff_until`, `last_poll_at` and, since the
  final fix round, `next_poll_at`; the Settings mapping table was built in `05be2e5`).
- Linear's team-key pattern (`config.LINEAR_TEAM_RE`) is enforced only by doctor
  ("linear mapping"); `repos.yaml` loading keeps `linear_team` unvalidated, and the
  final fix round's reference breaking matches the configured keys as written
  (Linear's keys are uppercase).
- A backlog of more than 200 matching issues is a known limit (spec inexact point 9).
- Re-delivering an issue (U8) and linking a manual task to an issue are not in M4L.
- Still open from M4: see the M4 record ("Open items and unverified").

## Final review and fix round

Two read-only reviewers ran over the whole branch at `b2f0bcb` (`2603c01..b2f0bcb`): one
for security and runtime, one for product, API, UI and docs. Both verdicts: **ready with
fixes**. Neither found a Critical issue. The operator was present for this stage, but
every ruling below is the controller's.

**Security and runtime.** These held up:
- the key stays contained (read per poll, never on `app.state`, scrubbed, masked,
  fingerprint only)
- untrusted text is fenced or turned into Switchboard's own strings everywhere
- authority sits in the tools
- comment ids come from an HMAC, and `ID_TAKEN` fails visibly
- the lifespan and source registration are balanced

The reviewer found two Important robustness problems and confirmed both with probes:
- **I1:** one 403 / `FORBIDDEN` paused all of Linear, and a new key didn't lift the pause.
- **I2:** issues waiting for a slot could starve behind 20 rows that could never be
  admitted.

It also found five Minor items:
- **M1:** a cancel racing the outbox
- **M2:** the project name reaching the orchestrator unfenced
- **M3:** non-user wakes could create drafts
- **M4:** one op's error failed the whole poll
- **M5:** the neutraliser mangled validation commands. This is also why 8 E2E artifacts
  failed from any checkout path containing letter-dash-digit, e.g. `claude-501`.

**Product, API, UI and docs.**
- **Upgrade:** migration 5 upgraded 12 real M4 databases cleanly. Each went from
  version 4 to 5, two new tables plus one `kv` row, and integrity and foreign-key checks
  were clean.
- **Flows:** every operator flow worked end to end.

It found two Important problems:
- **I1:** the Linear-reference breaking hit *every* PR ("UTF-8", "SHA-256", code spans).
- **I2:** refused manual picks left rows in *Needs you* that never cleared.

It also found minors:
- Start with full slots lost the confirmation.
- Rows went stale after edits in Linear.
- A "stopped" comment could appear with no plan comment.
- Labels differed across surfaces.
- Status and link fields were missing.
- A rejected key during Start was not recorded.
- Two wall-clock waits.
- The `fake` attribute shadowed M4's `World.fake`.
- Docs notes were missing.

The controller added four queued items:
- the `RepoOut` Linear fields
- `LinearStatusOut.on`
- narrowing the `linear_refs` commit check
- the flaky macOS sandbox control

It also added the test-isolation fixture for the global `SOURCES` registry, which M4b had
hit (item 24).

One follow-up ruling came after the round. `d35c41d` left fences and code spans untouched,
but Linear may scan code blocks for magic words. So on a Linear delivery only,
agent-written fences and code spans also break configured keys (`0325bff`).

### Fixes applied (branch `m4l-final-fixes`, off `9790521`)

Each was a failing test or probe first, then the fix. Items 1-7 are the final security
review's, 8-11 and 24 the controller's, 12-23 the product review's.

| item | commit | fix |
| --- | --- | --- |
| 1, 19 | `a533980` | 403 / `FORBIDDEN` is `LinearRejected("FORBIDDEN")`: that op fails visibly (Retry), that issue is refused with the reason, a batched tracked read splits down to it. Only HTTP 401 / `AUTHENTICATION_ERROR` count, and only once a viewer query fails the same way. The pause is tied to the key file (fingerprint plus device, inode, mtime, ctime), so any key-file change lifts it, the same key re-written by `linear login` included; "Poll now" (`force`) tries again without a second notice. Start and the manual pick confirm and record the pause the same way (one notice per pause). The reviewer's probe sequence passes. |
| 2, 13, 14, 15 | `7345a3a` | `records.reconsider_rows`: SQL keeps `task_id IS NULL`, assigned and labelled; `waiting_slot` rows first by `first_seen_at` on their own limit, then the others on theirs (the 21-unroutable probe now admits B). A refused manual pick or Start stores nothing (a needs-confirmation row stays so, with full slots too). `needs_confirmation` and `unroutable` rows are re-read through the batched tracked query; closed, unlabelled, unassigned or gone → `closed` with the reason. |
| 3 | `20c01e6` | the outbox reads the workflow again immediately before journaling `attempted`; a cancel during the state read skips the op. |
| 6, 16 | `be905d2` | `pump` catches each op's own trouble (an oversized answer, an unexpected exception) as that op's failure with Switchboard's words; auth, rate-limit and outage errors still propagate, so the poll completes and the cursor advances. "Stopped" is derived only after a *succeeded* plan op (spec U13). |
| 4, 5 | `b842e98` | `deliver_linear_issue` is refused outside user-message wakes (start and draft); a routing refusal reaches the orchestrator as "this issue's project is not mapped to a repo" (`LinearPickRefused.agent_reason`), the real project name only in operator-facing text. |
| 7, 10, 12 | `d35c41d` | `BodyInputs.linear_keys` (a Linear delivery only: configured team keys plus its own): Linear references are broken only for those keys (case-sensitive) and `linear.app/`, only in the title and single-line agent fields, never in code spans, fences, validation commands, check names or the identity block. Non-Linear bodies are byte-identical to M4's. `other_linear_refs` takes the configured keys (case-sensitive) plus every linear.app link. The full E2E suite passed from a copy under `/private/tmp/claude-501/…` with every committed artifact unchanged. |
| 12 (follow-up) | `0325bff` | Linear may scan code blocks for magic words, so on a Linear delivery only, agent-written fences (plan and verdict summaries) and code spans (changed paths, packet locations, allowed agent-config paths) also break the configured team keys and `linear.app/` with the same zero-width joiner; the fence is measured after that, so it still outruns every backtick run. Repo-configured validation commands and check names, the identity block (the delivery's own issue stays intact only in its identity line) and every non-Linear body (byte-identical to M4's) are untouched. `m4l_writeback` world A regenerated: the plan summary's fence now reads "Fixes ENG\u200d-99". |
| 11 | `3d44a6a` | the launchservices-escape control polls to a 120 s monotonic deadline (returns as soon as the marker appears; still requires the escape). |
| 20 | `9ea8cdb` | the daemon-loop and autopoll tests wait on events with a deadline. |
| 21 | `5eb9cc1` | `LinearWorld.fake` / `OutboxWorld.fake` (and the E2E `LinearWorld.fake`) renamed `linear_fake`. |
| 22 | `7d11c3e` | a Linear delivery's workflow question carries `task_title` "Linear issue ENG-1" (inbox and workflow API: the gate card matches the Telegram head, D3); "PR opened for ENG-1: …". |
| 24 | `3c44497` | `tests/conftest.py` restores `workflow.intake.SOURCES` after every test (block identical to M4b's). |
| 8, 9, 17, 18 | `05be2e5` | `RepoOut.linear_team` / `linear_project` and the Settings mapping table; `LinearStatusOut.on` (the dashboard's `linearOn`), `waiting`, `next_poll_at`; `LinearLinkOut.intake`; *Needs you* without `waiting_slot` (counted on the Linear card). OpenAPI and `schema.d.ts` regenerated. |
| 23 | `272087a` | this section; README and deploy README updated for the new behaviour. |

Notes the product review asked to record (item 23):

- **D2 / D3.** Agents, the handoff, the orchestrator and the snapshot see "Linear issue
  ENG-1" as the title (D2); the plan gate's first line is "🧭 Linear issue ENG-1 ·
  delivery" (D3). Since `7d11c3e` the dashboard's gate card says the same.
- **Comment ids** are HMAC-SHA256(install secret, op key), not the plan's UUIDv5 (I4):
  nobody can precompute and squat them; a taken id fails visibly (`ID_TAKEN`).
- **The team-key pattern** is enforced only by doctor (see Open items).
- **The browser flow is phone-only on purpose** (`playwright.m4l.config.ts` has one
  `phone` project): the operator's surface is the phone; the desktop layout is covered
  by M2b's and M4's flows.

Deliberate test and artifact changes in this round (no assertion weakened; each
follows a ruling):

- `test_linear_client`: `http403` and `forbidden` classify as `LinearRejected`.
- `test_linear_intake`: (11) "Poll now" retries a paused key (two requests, no second
  notice); the manual-pick tests expect no row instead of `waiting_slot` / `refused`;
  the rejected-key pick confirms (two faults) and records the pause.
- `test_api_linear`: rejected-key polls use two faults (the confirmation); the status
  key set gains `on`, `waiting`, `next_poll_at`. `test_api_dashboard`: `/api/repos`
  gains `linear_team`, `linear_project`.
- `test_linear_outbox`: the stopped-delivery tests expect no stopped comment when no
  plan op reached Linear, and the stopped comment one pump after the plan comment is
  adopted.
- `test_orchestrator_linear`: outside a user wake the tool is refused (start true and
  false).
- `test_pr_body`: the 7a test passes `linear_keys` and expects lowercase references
  untouched (since `0325bff`, fenced and code-span ones broken);
  `test_core_steps`: configured, uppercase keys. `test_m4l_writeback` world A checks
  the whole PR body, fence included, since `0325bff`.
- `test_validation`: the control's wait is a deadline (longer, not weaker).
- `web-ui`: the Needs-you query asks for three states; fixtures gain `on`, `waiting`,
  `next_poll_at`, `intake`.
- Artifacts (regenerated in their fix commits and `0bbeaaf`): `m4l_auth` (the
  confirming SbViewer, the status's `on` / `waiting` / `next_poll_at`, "PR opened for
  ENG-1"), `m4l_resilience` (the same status fields and notices), `m4l_intake` (the extra SbTracked
  read, no row for the refused pick, the run_idle call refused), `m4l_harness_smoke`
  (run_idle refused), `m4l_writeback` (world A: the plan-summary fence kept as written, then broken by `0325bff`,
  "PR opened for ENG-1"; world B: the draft notice; world C: no stopped comment),
  `m4l_browser` (the next poll, the gate card, the notice, the SbTracked read). No M4 or
  earlier artifact changed.

## Post-implementation cleanup proposal

The operator's standing rule: propose what to delete, delete only after approval.
Nothing below has been deleted.

- `linear/writeback.py`: `SB_NAMESPACE` and `neutralise` (both UNUSED).
- `tests/workflow_fixtures.py`: `StubOutbox` (UNUSED since the T7/T8 merge).
- The merged task branches (`m4l-t1`..`m4l-t16`, `m4l-w1-fixes`) and their worktrees,
  `switchboard-m4l-plan`, and the session scratchpad (briefing, drift audit, notes).
