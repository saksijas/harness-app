# INFRA-539: typed `seat_runtime_thread_unavailable` refusal

## Entry point

`hermes-orchestrator candidate submit <ISSUE>` (and the shared
`candidate-ready`) resolve to `_candidate_ready` in
`src/hermes_orchestrator/cli.py`. After `flow.emitter.emit(...)`
(`CandidateEmitter.emit`, `src/hermes_orchestrator/emission.py`) returns,
`_candidate_ready` calls `flow.merger.thread_status(emitted.delivery.thread_id)`
to report a Codex task that is `notLoaded`. That call reaches the real
Codex App-Server client's `thread/read` RPC
(`CodexMerger._read_thread`, `src/hermes_orchestrator/codex_merger.py`).

## What was going wrong

`CodexQueueDelivery.deliver` (`src/hermes_orchestrator/codex_queue.py`,
~L1211-1240, INFRA-533) already refuses cleanly, with zero writes,
before ever calling `register_wake`, when the channel's thread id is a
seat-runtime cell (`is_seat_runtime_identity`): it returns
`QueueDeliveryResult(delivered=False, reason="seat_runtime_thread",
thread_id=<seat cell id>, ...)`.

`_candidate_ready`'s later `thread_status` probe did not consult that
refusal at all -- it ran unconditionally whenever `owner_transport` was
true (a project whose configured merger role resolves, per
`config/roles.yaml`, to a Codex-driven runtime) and
`emitted.delivery.thread_id is not None`. With a stale
`config/roles.yaml` that misclassifies a Claude Reviewer seat's project
as Codex-driven, `owner_transport` is wrongly `True`, and the probe sent
the seat's cell id to the real Codex App Server's `thread/read`, which
rejected it JSON-RPC `-32600` ("invalid request"). That
`CodexRequestFailed` (a `RuntimeError` subclass) propagated uncaught up
through `_candidate_ready`, out of `asyncio.run(...)` in the `candidate`
command handler, and was caught only by the generic
`except (ValueError, RuntimeError) as error: print(str(error), ...)` --
surfacing the raw RPC text (`"thread/read failed with Codex error code
-32600"`) with no typed reason and no recovery guidance.

## The fix

The narrowest point is the `await flow.merger.thread_status(...)` call
itself. It is now wrapped in `try/except CodexRequestFailed`. On catch,
`_candidate_ready` reuses the codebase's existing typed-refusal shape --
`QueueDeliveryResult.reason` (the same field `seat_runtime_thread` and
every other delivery outcome already use, rendered through
`payload["delivery_reason"]`) -- by replacing `emitted.delivery` with a
`dataclasses.replace` that sets:

- `delivered=False`
- `reason="seat_runtime_thread_unavailable"` (module constant
  `SEAT_RUNTIME_THREAD_UNAVAILABLE` in `cli.py`)
- `detail=<recovery sentence>` (the `QueueDeliveryResult.detail` field,
  already used by other reasons such as
  `WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS`)

The payload gained one new key, `"delivery_detail"`, mirroring
`"delivery_reason"`, so `--json` output carries the recovery message.
The human-readable line gained a new suffix helper,
`_candidate_delivery_detail_suffix`, appended right after
`delivery_reason` in both the `candidate submit` and `candidate-ready`
human strings.

The recovery message names the safe replay explicitly:

> seat runtime thread '<id>' unreadable via the Codex App Server
> (<rpc error>); replay is safe -- re-run the same command with the
> daemon repo root: hermes-orchestrator --repo-root <daemon checkout>
> candidate submit <ISSUE>, and check that config/roles.yaml for this
> seat matches the daemon checkout

## Durable writes / replay safety

No new durable write happens on this path. By the time the
`thread_status` probe runs, `flow.emitter.emit` has already committed
the worktree lease's writer-role handoff (`_handoff_boundary`,
`emission.py`, fable -> sol) -- that write is unconditional and already
committed before delivery is even attempted. Delivery itself
(`CodexQueueDelivery.deliver`) refused via the pre-existing
`seat_runtime_thread` guard *before* calling `register_wake`, so no wake
was registered and no `wake_deliveries` row was written for this
submission. The only new effect of hitting `-32600` is the typed,
non-durable refusal returned to the caller. Re-running the identical
`candidate submit <ISSUE>` command converges exactly as before: the
lease's writer-role handoff replays as a no-op re-proof (`prove_writer`,
not `transfer_writer`, since the lease already records sol custody for
this candidate sha), and delivery is attempted again from the same
starting state.

## Tests

`tests/test_cli.py::test_candidate_submit_converts_seat_thread_read_failure_to_typed_refusal`
drives the real CLI entry point (`invoke([...,"candidate","submit",...])`)
with a fake app-server `merger.thread_status` that raises the actual
`CodexRequestFailed("thread/read", -32600, ...)` and asserts, in both
`--json` and human output:

- `payload["delivered"] is False`
- `payload["delivery_reason"] == "seat_runtime_thread_unavailable"`
- the recovery detail names `--repo-root <daemon checkout>`,
  `candidate submit ENG-9`, and `config/roles.yaml`

## Correction c13078bd (review of 7bc083ab)

The first cut caught any `thread/read` failure after delivery and rewrote
the delivery result to `delivered=False`, which misreported a genuine
Codex delivery whose later status probe failed. Corrected shape:

- **Entry point:** `candidate submit` -> `_candidate_ready` (cli.py).
- **Seat runtime thread:** when `CodexQueueDelivery.deliver` refuses
  `seat_runtime_thread` (before any claim, receipt read or write), the
  CLI skips the `thread_status` probe entirely -- a seat cell id is never
  sent to `thread/read` -- and reports `seat_runtime_thread_unavailable`
  with the clearing command (re-run with the daemon `--repo-root`; check
  the seat's `config/roles.yaml`). No wake was registered on this path,
  so replay is safe; this is the only path whose detail says so.
- **Delivered wake, failing probe:** a `CodexRequestFailed` from the
  probe leaves the delivery result unchanged and reports
  `thread_status: null` (unknown). Nothing is rewritten.
- **Tests:** `test_candidate_submit_seat_runtime_thread_refusal_names_recovery`
  (probe never called; typed refusal and recovery text) and
  `test_candidate_submit_probe_failure_never_rewrites_a_delivered_wake`.
