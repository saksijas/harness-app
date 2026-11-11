# 078: recover on its own after a usage-limit reset

**What.** While the orchestrator's Claude accounts are at their usage limit, every
wake Core can re-derive is kept (not only user messages and composed task wakes),
stored durably, and replayed by itself when a limit resets, minus what has moved on.
One quiet Feed notice reports the replay.

**Why.** Before, `_handle_one` kept only `user_message` and `task_event` (with a
reason) in the in-memory `_kept` list; `run_idle`, `question`, `routine_question`,
`task_start_failed`, merged `events` and `plan_run` were dropped, a restart lost the
kept list, and nothing replayed until the operator wrote, except the timer armed when
every account was down.

**Design (as built).**
- `WakeEvent` gains `subject` (`run:<id>` / `task:<id>` / `question:<id>`, set by
  `_describe`), `kept_at` (iso, set when first kept) and `parts` (a merged `events`
  wake's own events). All three are `compare=False`.
- A wake is kept when it was not handled *because of the limit*: `_pick_account`
  found no ready account, or every account hit its limit mid-turn (`_limit_miss`). A
  wake that fails for other reasons (errors, degraded) is dropped as before. A merged
  `events` wake is kept part by part, so each part is re-derived alone.
- kv `orch.kept_wakes` (JSON list) holds every kept wake except user messages,
  written on keep and cleared on flush. `recover()` re-submits them first (stale ones
  dropped; a `task_event` is marked in flight with `ComposeWaker.kept`, so a repeat
  folds into it).
- `_note_limit` arms a per-account timer at `apply_limit`'s effective end + 5 s
  (capped at an hour; re-armed while still cooling). On fire, if any account is
  usable and wakes are kept, they are flushed. The all-accounts-down timer and the
  flush on the next successful `_pick_account` stay, and go through the same filter.
- Flush filter (`_current`): drop a wake kept over 12 hours ago, a run no longer idle
  or whose task is closed, a failed-start task no longer a draft, a question no longer
  pending, a `task_event` whose tasks are all closed, or one whose subject is gone.
  Duplicates (same kind, subject or text, reason, task and question ids) coalesce:
  the later wins, at the first one's place, with the first `kept_at`.
- After a flush that held any non-user wake: one `core_to_user` web notice and an
  Unread attention event `orchestrator.limit_recovered` (never a push).

**Decisions.**
- Config `orchestrator_replay_after_limit: bool = True` (flat `Settings` field, like
  its `orchestrator_*` neighbours; the brief's `orchestrator.replay_after_limit`). The
  `Orchestrator` constructor defaults it to `False`; `app.build` passes the setting,
  so production is on and unit tests of the old behaviour are unchanged.
- User messages are not written to kv: the `orchestrator.last_user_msg` replay marker
  already replays them after a restart; storing them too would replay them twice.
  They are never dropped by the 12-hour cap or coalesced.
- The notice names the account whose timer fired, else the account a later wake
  found ready; "a limit reset" when neither is known (the all-down timer).

**Tests** (`tests/test_orchestrator_limit_reset.py`): run_idle kept on mid-turn limits
on both accounts, timers armed, replayed at the reset with the notice; early fire
replays nothing and re-arms; closed task dropped as stale; answered question dropped,
duplicate run_idle coalesced; kv survives a restart via `recover()`; 12-hour cap; the
all-accounts-down timer still flushes user messages and kept wakes; user messages as
before (not in kv, never capped, no notice); flag off drops non-user wakes; default on.

**Review fixes.** The all-down timer checks `accounts.choose()` first and re-arms
instead of flushing while nothing is usable; the notice is posted only for a replay on
a usable account (never from the degraded `_succeeded` path). A `run_idle` subject is
`run:<id>@<idle event id>`: a later turn's idle makes it stale. `_keep` folds duplicates
and caps kept non-user wakes at 200 (oldest dropped, logged). In `_stale` only
`NotFound` drops a wake; any other error keeps it.
