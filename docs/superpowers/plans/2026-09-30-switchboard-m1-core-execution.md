# Switchboard M1: execution record

Companion to the [M1 plan](2026-09-30-switchboard-m1-core.md) and the
[design spec](../specs/2026-09-30-phone-first-agent-workload-design.md). The plan says what was
intended; this record says what was built, where it deviates from the plan and why, what the
reviews found, and what is still open. Keep it up to date when M1 code changes.

- Branch: `switchboard-m1` (base `master` at `ed2239c`), PR #1.
- Method: subagent-driven development. Each of the 12 tasks was implemented by a fresh agent
  (failure modes written first, tests before code, per `AGENTS.md`), reviewed for spec compliance
  and quality, fixed in review loops, and the whole branch got a final review plus one fix wave.
- Result: 160 tests passing, 1 live test deselected (not yet run), `ruff check` clean, a
  deterministic end-to-end artifact at `switchboard/tests/e2e/artifacts/m1_flow.e2e.json`.

## What shipped

| task | scope | review outcome |
| --- | --- | --- |
| 1 | project scaffold, YAML config | clean |
| 2 | SQLite store and models | clean |
| 3 | task service, events | 1 fix round (queue reorder) |
| 4 | runs and compare-and-set questions | clean |
| 5 | account capacity and queue selection | clean |
| 6 | per-task git worktrees | clean |
| 7 | runtime interface, FakeRuntime, RunManager | 1 fix round (3 findings) |
| 8 | restart recovery | 1 fix round (per-run isolation) |
| 9 | auto-allow policy, Claude Agent SDK runtime | 2 fix rounds (1 Critical, 3 Important) |
| 10 | JSON API | 1 fix round (async routes) |
| 11 | phone web pages | 1 fix round (CSRF) |
| 12 | app wiring, CLI, end-to-end test | 1 fix round (ticker, shutdown) |
| final | whole-branch review | 1 fix wave (8 Important), then 1 follow-up fix (stop race) |

## Decisions that deviate from or extend the plan

Each entry: what was decided, why, and what it costs if it turns out wrong.

### Process

- **Initial commits on `master`.** The repository had no commits; the Harness import and the
  spec/plan were committed on `master` before branching. Cost if wrong: two local commits.
- **Testing follows `AGENTS.md`.** Failure modes are recorded before tests; tests are written
  before code; complex integration is covered by an end-to-end test with a deterministic
  `*.e2e.json` artifact. Cost if wrong: test layout changes only.
- **The live Claude test is written but not run.** It spends the operator's Claude subscription;
  it runs during the first local test. Cost if wrong: the AskUserQuestion answer shape stays
  unverified until then.

### Core and runs

- **`Core._event` takes `event_kind`.** The plan's `kind` parameter collided with the question
  kind passed as event data (TypeError). Question events store the question kind as
  `question_kind`, and row values (`at`, `kind`) win over event data in `events_for`.
- **Queue reorder accepts a partial list.** Listed tasks go first in the given order, the rest keep
  their relative order, positions are renumbered 1..n. Unknown ids raise `NotFound`; non-queued or
  duplicate ids raise `ValueError`; nothing is written on error. Reason: "do X next" is a partial
  ordering.
- **Failed runs wait on a failure question.** `failed()` closes the runtime session, cancels any
  pending question and its waiter, and raises a `failure` question, which leaves the run in
  `waiting` (not `failed`) until the operator picks retry, requeue or stop.
- **Unstartable tasks leave the queue.** A task whose worktree cannot be created, or whose runtime
  has no configured account (for example `codex` in M1), goes back to `draft` with a
  `task.start_failed` event and a listener notification, and the queue continues. The API and the
  new-task page reject such runtimes with 422 up front.
- **Stop is final.** Callbacks from the runtime for `done` or `stopped` runs are ignored, and a
  question on such a run raises `RunClosed`.
- **Recovery isolates each run.** An error while resuming one run turns into a failure question for
  that run; recovery continues with the next. A run whose account alias is gone from config fails
  with a clear `KeyError` message instead of `StopIteration`.
- **Answers are validated before they are consumed.** Failure answers must name an action listed in
  the question, permission and approval answers need a boolean `allow`, decision answers need an
  `answers` object. Otherwise HTTP 422 and the question stays pending.
- **Runtime errors during answer or send become failure questions** instead of HTTP 500. The
  operator's action is still accepted.
- **A session-less retry carries the task prompt.** If a run never got a session id, the original
  task prompt is prefixed to the retry or follow-up text.
- **Stall detection counts any runtime activity.** A new `activity(run_id)` callback fires for every
  stream message, so an agent working through tool calls without writing text is not killed.
- **Parallel permission requests queue.** `RunManager.question` holds a per-run lock, so a second
  request waits for the first answer instead of violating the one-pending-question index.
- **Accounts can be re-enabled.** Accounts absent from `accounts.yaml` are marked unusable at
  startup; `switchboard account enable <alias> --config DIR` restores one after a re-login.

### Agent runtime and auto-allow policy

- **The policy is stricter than the plan.** These always ask the operator:
  - paths starting with `~`, and Bash commands containing `~`;
  - anything under `.claude/` or `.git`, matched case-insensitively (macOS APFS is
    case-insensitive);
  - Glob/Grep patterns that are absolute or contain `..`, and relative patterns naming
    `.claude`/`.git`;
  - edit tools without a string path, and any non-string path value.
- **Project settings still load.** `setting_sources=["project"]` keeps the repo's `CLAUDE.md`;
  repos in `repos.yaml` are operator-trusted, so their committed `.claude` settings apply. The agent
  cannot auto-edit `.claude/`.
- **`close()` is idempotent and safe from inside the message pump.** The pump disconnects the client
  on errors and drops the session when the stream ends.

### Web and app

- **Every route is `async def`.** All SQLite access stays on the event-loop thread; a test fails if
  a synchronous route is added.
- **Cross-site request protection.** Non-GET requests are rejected with 403 when `Sec-Fetch-Site` is
  present and not `same-origin`/`none`; without that header, a present `Origin` must match `Host`.
  Requests with neither header (curl, a future native app) are allowed.
- **The background ticker survives errors** and logs them; shutdown closes live agent sessions
  without changing their status, so recovery resumes them on the next boot.

## Open issues

### Fixed after the final review

- **Stop race with a queued permission request** (introduced by the per-run question lock, found by
  the final re-review, fixed in `8747516`). `stop()` used to await `runtime.close()` before setting
  `stopped`, so a second permission request queued on the lock could raise a new question on the
  stopping run, and answering that orphan resumed the stopped run. Now `stop()` sets `stopped` before
  closing, `question()` re-checks the run after taking the lock, and `answer()` never resumes or
  delivers to a `done` or `stopped` run. `failed()` was checked and does not have the same race.

### Must address before deploying (M2)

- **Agents can run arbitrary code as the daemon's user.** Auto-allowed commands that execute code
  (a test runner) combined with auto-allowed edits in the worktree allow it by design. That code can
  reach the loopback API and forge the login header. Run workers under a separate OS user or enable
  the Claude Code bash sandbox (`ClaudeAgentOptions.sandbox`, with `autoAllowBashIfSandboxed` off)
  before deploying. Documented in `switchboard/config.example/repos.yaml` and
  `switchboard/src/switchboard/web/auth.py`.
- **Read protection for `.claude`/`.git` is advisory.** Broad Grep/Glob searches that include hidden
  files can still read them; glob syntax such as `.c[l]aude` passes the pattern check. Nothing can
  write there without asking.

### Can wait

- Config models don't reject unknown keys or duplicate aliases.
- `recover()` resends the restart prompt if called twice; no test for a `starting` run with a
  session id.
- The restated question and answer after a restart use Python `repr` rather than readable text.
- The end-to-end test compares a snapshot only; explicit assertions for the key steps would stop a
  careless artifact regeneration from hiding a regression.
- The CLI prints a traceback for a malformed config.
- Stop on an already stopped run returns 200 (idempotent) rather than 409.
- A decision question submitted with nothing selected stores an empty answer.
- No `Host` allowlist (DNS rebinding); the login header mitigates it.
- Per-run question locks are never pruned (one small object per run).

## Verification

```bash
cd switchboard
uv run pytest -q          # 160 passed, 1 deselected
uv run ruff check .
SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # spends Claude usage
```

The end-to-end test fails if `tests/e2e/artifacts/m1_flow.e2e.json` changes;
`SWITCHBOARD_UPDATE_ARTIFACTS=1` regenerates it after an intended change.
