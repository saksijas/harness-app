# Recover on its own after usage-limit resets

**Date:** 2026-11-04 (written 2026-11-06). **Base:** `main` at 1c747d34. **Status:** plan, waiting for the operator's approval. **Evidence:** the code (no logs were readable); the failure that ended t_385e991819b2, `the agent process crashed (ClosedResourceError()`, matches the trace below. Paths are under `switchboard/src/switchboard/` unless written otherwise.

## Root cause (a defect)

1. The Claude pump reads the agent's stream (`runtimes/claude.py:863`). A 429 result calls `cb.failed(run_id, "rate_limit", …)` from inside the pump (`claude.py:889-892`; `_error_kind` at `claude.py:214-219`).
2. `RunManager.failed` (`core/runs.py:3751`) applies the cooldown and calls `run_recovery.on_failed` (`runs.py:3805`). With no other account and a known reset, that goes to `_wait` (`core/run_recovery.py:107-108`), which closes the session (`run_recovery.py:142`) while still inside the pump.
3. `ClaudeRuntime.close` (`claude.py:513-528`) pops the session and calls the SDK's `disconnect()`, which closes the anyio receive stream. The pump is the current task, so close does not cancel it (`claude.py:524`).
4. `cb.failed` returns and the pump's `async for` reads again (`claude.py:866`). The read raises `ClosedResourceError`. The handler (`claude.py:900-907`) calls `cb.failed(run_id, "crash", "ClosedResourceError()")`.
5. `on_failed` sends the crash to `_crash_retry` (`run_recovery.py:110-111`, `runs.py:4010`). That function never asks whether the account is over its limit. It resumes the session at once (`runs.py:4052-4057`) on the account that is still cooling down. The run is still in `_limit_waits`, so the wait ends as "changed" at the next tick (`run_recovery.py:217-222`).
6. The resumed turn hits 429 again, and steps 2–4 repeat. This time `_crashed_before` matches the first crash, so it is a `crash.second` (`runs.py:4029-4040`). `failed` then marks the run failed. A composed agent goes to `compose.on_failed`, then `_failed` (`runs.py:3836-3838`, `compose/agents.py:486-534`), where `_end` stops the agent (`agents.py:362-380`).

The unit test that should catch this, `tests/test_claude_runtime.py::test_rate_limit_result_reports_failure`, misses it. Its `FakeClient.disconnect` puts `None` on the inbox (`tests/test_claude_runtime.py:40-42`), so the stream ends cleanly. The real SDK raises on the next read instead.

**Fix:** a pump stops reading once its session has been closed or replaced, and an error it reads after that is not a crash. A crash retry does not resume while the account is over its limit; it waits for the reset.

## Requirements

- **R1 (auto revive).** A composed agent's transient failure puts its run back into the existing limit wait (`run_recovery._wait`) with a cause and a due time. Today that failure ends the agent. The run stays `running` with no session, so the worktree, the branch and any uncommitted work survive. Transient means one of these:
  - a usage limit, including one with an unknown reset (today that one asks: `run_recovery.py:107-109`);
  - any crash while the run's account is over its limit;
  - an SDK or CLI connection crash (`ClosedResourceError`, `CLIConnectionError`, `ProcessError`, an exited CLI);
  - a crash that would otherwise be a `crash.second`.

  Never transient: `auth`, `hook_config`, `stalled`, a refused move (`_refused_kind`, `run_recovery.py:100`) or a helper child (`_wait` already refuses it, `run_recovery.py:135-136`). Revives are capped by a new `compose.max_revives` (default 3, 0..10). Past the cap, the agent ends by today's path (`agents.py:486`). Its line says "restarted N times", and the existing `compose.note` Unread item (`compose/wakes.py:427-445`) is the operator's attention item.
- **R2 (resume shape).** At the due time, `_tick_one` (`run_recovery.py:207`) resumes the run.
  - Revive 1 resumes the session with a prompt that names the cause.
  - Revive 2 and later clear `runs.session_id` and resume. `_deliver` then restates the agent's own prompt in a fresh session (`runs.py:1531-1541`): `prompt_for` gives the brief and every note (`agents.py:280-300`).
- **R3 (reset wakes).** When an account's quota resets, composed work held on it continues without an operator message. Verified per holder:
  - An agent's limit wait already resumes at its reset (`run_recovery.py:224-234`, called each tick from `runs.py:5399`).
  - A queued spawn on a cooling account is already started by `pump_queue` on every tick (`runs.py:2500-2505`, `app.py:815`).
  - **The gap is the orchestrator.** A wake whose turn hits the limit on the last account returns from `_handle` with `_limited` set (`orchestrator/agent.py:681-700`). The wake is kept (`agent.py:667-675`), but no timer is armed. Only `_pick_account`'s `_outage` arms one (`agent.py:848-871`), and that runs only when the next wake comes in. So a kept `compose.*` wake waits for an operator message.

## Changes (end-to-end tests first in each task)

### Task 1: the pump stops after its session is closed (`runtimes/claude.py`)
- In `_pump` (`claude.py:863-907`): after each `cb.failed` / `cb.turn_finished` on a `ResultMessage`, `return` when `self._sessions.get(run_id)` is no longer this `client`, meaning it was closed or replaced inside the callback.
- In the `except Exception` branch: when `_drop` returns `None` (the session was already closed by someone else), log at info level and return without `cb.failed`. Today `_drop` returns `None` only after `close()` popped the session, so an error read after that comes from the close, not from a crash.
- State: none in the DB. Retry and recovery are unchanged: the limit wait owns the run.
- Test, unit at the runtime boundary (the e2e worlds fake the runtime, so they cannot reach the real pump). Before writing it, list the ways it can fail:
  1. A read after close raises (`anyio.ClosedResourceError`).
  2. A read after close ends cleanly.
  3. close is called from outside the pump (it must still cancel the pump).
  4. The session is replaced by a new client during the callback.
  5. A real crash with the session still open (it must still report `crash`).

  Add a `FakeClient` mode whose `disconnect` makes the next read raise `anyio.ClosedResourceError`, as the SDK does. New `test_limit_close_inside_pump_reports_no_crash`: a 429 result, a `failed` that calls `rt.close`, then exactly one `("failed", "rate_limit")` event and the pump task done. It fails today. Keep `test_error_kinds_auth_and_crash` for case 5.

### Task 2: a crash over the limit waits for the reset (`core/run_recovery.py`)
- New `over_limit(core, alias) -> datetime | None`: the account's `cooldown_until` while it is in the future (as `compose/agents.py:219-228` reads it).
- In `on_failed` (`run_recovery.py:110`): before `_crash_retry`, a crash whose account is over its limit returns `await _wait(manager, run, end, cause="crash_over_limit")`. This covers every run, manual and step alike. `_wait` keeps its own refusals (a helper child goes to the question).
- `_wait` gets `cause: str = "limit"`. The `run.limit_wait` event records `cause`, so the events and the artifact show it. Nothing else in the event changes.
- Transaction: unchanged. `_wait`'s writes are as today; a refusal (`return False`) writes nothing.
- E2E: in `tests/e2e/test_run_recovery.py`, `test_crash_over_the_limit_waits_for_the_reset`. A manual run's account is cooling until T+1h, and a `crash` (`ClosedResourceError()`) arrives. Then there is one `run.limit_wait` with `cause: crash_over_limit` and no `crash.first`. At T+1h the run resumes once and stays `running`. The case fails today: it resumes at once. Regenerate `run_recovery.e2e.json`.

### Task 3: revive composed agents (`core/run_recovery.py`, `config.py`, `compose/agents.py`, `core/runs.py`)
- `config.py` `ComposeSettings` (`config.py:1213`): `max_revives: int = Field(default=3, ge=0, le=10)`, fenced, and in `config.example/switchboard.yaml` (next to `context_handoff_percent`, line 503).
- `run_recovery.transient(manager, run, error_kind, detail, until) -> tuple[str, datetime] | None` returns the cause and due time, or `None` when the failure is not transient (R1):
  - a usage limit: `limit` with the effective cooldown end `until`. `apply_limit` resolves an unknown reset to its fallback (`core/cooldowns.py:335-362`), so `until` is always set.
  - a crash while over the limit: `crash_over_limit` at the cooldown end.
  - a connection crash, by the exception name at the start of `detail`, or any crash once `_crash_retry` declined it: `crash`, with a backoff of 1, 2 and then 4 minutes for revives 1 to 3. A cap above 3 keeps 4 minutes.
- In `on_failed`: every branch that today `return False`s for a composed child (`manager._composed_child`, `runs.py:3911-3915`) first tries `revive(manager, run, cause, due)`. That function:
  - counts earlier revives: `run.limit_wait` events with `revive` set, over all runs of the agent's child task, so a context hand-off does not reset the cap;
  - below `compose.max_revives`, calls `_wait(..., cause=cause, revive=n+1)` and writes a notebook line `Agent <id> restarts at <time>: <cause> (revive n of N)`;
  - at the cap, returns `False`, so today's path runs.
- The wake line: the `capacity.waiting` gate wakes the orchestrator only for `limit` and `crash_over_limit` (as today). A `crash` revive is a notebook line only. The agent shows `waiting` either way (`runs.py:3917-3930`), so an orchestrator wait on it stays unmet until it resumes and goes idle.
- `_tick_one` (`run_recovery.py:207-238`) reads the latest `run.limit_wait` of the run for `revive`. Because that is read from events, it survives a restart (`arm`, `run_recovery.py:334-338`).
  - With `revive` 1: `_resume(run, REVIVE_PROMPT.format(cause=…))`.
  - With `revive` 2 or more: clear `runs.session_id` (one statement, as at `runs.py:937`), then `_resume`. `_deliver` restates the prompt.
  - A `crash` revive never auto-moves (the `others` branch is for limits only).
- Past the cap: `ComposeAgentHandler._failed` (`agents.py:486`) adds `, restarted N times` to `why` when N > 0. N is read with the same count. `_end`, the `compose.agent_failed` wake and its `compose.note` item are unchanged.
- Refusals write nothing: `transient` and the count are reads. `revive`'s writes are `_wait`'s plus the one notebook line.
- E2E: a new `tests/e2e/test_compose_revive.py` (`ComposeWorld`) with the artifact `compose_revive.e2e.json`:
  - `test_resume_after_limit_no_crash`: an agent hits a 429 with a known reset, then a `crash` `ClosedResourceError()` arrives during the wait. The agent stays `waiting`, there is no `crash.first`, and at the reset it resumes the same session. The agent is `running`, and its worktree and branch exist.
  - `test_revive_within_cap`: an unknown-reset limit, then two connection crashes. That is 3 `run.limit_wait` with `revive` 1, 2 and 3. Revive 1 resumes the same `session_id`. Revives 2 and 3 open fresh sessions whose first prompt carries the `orchestrator_brief` fence and a note sent earlier. The agent stays live throughout.
  - `test_past_cap_falls_back`: a fourth transient failure ends the agent (`stopped`). The notebook line has `restarted 3 times`, there is one `compose.agent_failed` wake and one `compose.note` item.
  - `test_auth_is_never_revived`: an `auth` failure ends the agent as today, with no `run.limit_wait`.

### Task 4: the orchestrator wakes itself at the reset (`orchestrator/agent.py`)
- In `_handle` (`agent.py:681-700`): when the loop gives up with `self._limited` set, call `await self._outage(self.accounts.choose().until)`. That reuses the one message and the one timer, and `_timer_fired` re-submits the kept wakes (`agent.py:869-871`). This adds no new state; the timer is in memory, as today, and a restart replays kept wakes as it does now.
- E2E: in `tests/e2e/test_m4_orchestrator_failover.py`, `test_kept_compose_wake_runs_at_the_reset`. A `task_event` wake's turn ends limited on the only account. The clock and the loop pass the cooldown, and the wake runs with no other event submitted. It fails today.

```switchboard-tasks
- key: pump-stop
  title: Pump stops reading after its session is closed (no ClosedResourceError crash)
  brief: "Task 1 of this plan. runtimes/claude.py _pump: return once the session was closed or replaced inside a callback; an error read after close() is logged, not reported as a crash. Unit test in tests/test_claude_runtime.py (FakeClient mode raising anyio.ClosedResourceError after disconnect): test_limit_close_inside_pump_reports_no_crash."
  depends_on: []
- key: crash-over-limit
  title: A crash while the account is over its limit waits for the reset
  brief: "Task 2 of this plan. core/run_recovery.py: over_limit(); on_failed sends a crash on a cooling account to _wait(cause=crash_over_limit); _wait records cause on run.limit_wait. E2E test_crash_over_the_limit_waits_for_the_reset in tests/e2e/test_run_recovery.py; regenerate run_recovery.e2e.json."
  depends_on: []
- key: revive
  title: Revive composed agents through the limit wait, capped by compose.max_revives
  brief: "Task 3 of this plan. config.py ComposeSettings.max_revives (default 3) and config.example/switchboard.yaml; run_recovery.transient()/revive() hooked in on_failed for composed children; _tick_one resumes revive 1, fresh session (session_id cleared) from revive 2; compose/agents.py _failed adds 'restarted N times'. New tests/e2e/test_compose_revive.py with compose_revive.e2e.json: resume after limit with no crash, revive within cap, past-cap fallback, auth never revived."
  depends_on: [crash-over-limit]
- key: orch-reset-wake
  title: Orchestrator re-runs a kept wake at the account's reset
  brief: "Task 4 of this plan. orchestrator/agent.py _handle: when it gives up with _limited set, call _outage(accounts.choose().until) so the timer re-submits kept wakes. E2E test_kept_compose_wake_runs_at_the_reset in tests/e2e/test_m4_orchestrator_failover.py."
  depends_on: []
```

Tasks 2 and 3 share `run_recovery.py` (`_wait`'s `cause`), so 3 builds on 2. Tasks 1, 2 and 4 are independent.

## Risks
- **Task 1 hides a real error that arrives right after a close.** After a close the run is no longer this session's to report on, and the closer decides what comes next. The pump still logs the error.
- **The revive loop costs money.** It is capped per agent (3 by default), with a backoff for crashes. Limit revives wait for the reset, so they spend nothing until then.
- **Fresh sessions lose the conversation.** Only from revive 2 on. The worktree and branch keep the work, and the restated prompt carries the brief and the notes.
- **Matching connection crashes by text is brittle.** The exception name is the first token of `repr(exc)` (`claude.py:907`). An unknown name still counts as a crash and is revived only after `_crash_retry` declines it, so the fallback stays bounded by the cap.
- **Task 2 changes manual and step runs too.** A crash over the limit now waits instead of retrying into the limit. That retry could only fail, so no capability is lost.
- **Tests:** the full pytest suite is not run locally (`AGENTS.md`). Each task runs `uv run python -m switchboard.devtools.testsel touched`. Task 3 touches `config.py`, so it may escalate (exit 3); I will report that if it does.
