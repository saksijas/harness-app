# INFRA-616: daemon startup takes 50-120 s (target < 10 s)

Status: investigation only. No product code was changed.

Evidence sources:

- The live `~/.local/share/hermes-orchestrator/state.db`, opened read-only
  (`?mode=ro`). A copy was taken with `.backup` (253 MB, 261,267 events).
- A timing harness that ran each reconcile stage against that copy. Git was
  limited to `worktree_list`/`head_sha`, and GitHub/CircleCI/Linear were
  called with GETs only. No custodian or materialize path ran.
- The running runtime `ae2bd33` and this branch's source. `reconcile.py`,
  `cli.py`, `background_jobs.py`, `activation.py` and `db.py` are identical
  between the two. Line numbers below are this branch's.
- The launchd plist, the launcher script, and `err.log`.

## 1. Where the time goes

### 1a. Live starts, from event timestamps (UTC, 2026-09-28)

`reconciliation.started` / `reconciliation.completed` are the only
reconcile events; there are no per-stage events. So live numbers are
per pass, and the per-stage split comes from 1b.

| Start    | reconcile | completed -> `daemon.started` | total   |
|----------|-----------|-------------------------------|---------|
| 19:19:47 | 48.5 s    | 5.7 s                         | 54 s    |
| 19:31:25 | 47.2 s    | 4.9 s                         | 52 s    |
| 19:47:56 | 29.3 s    | 37.6 s                        | 67 s    |
| 20:15:23 | 58.3 s    | 20.5 s                        | 79 s    |
| 20:17:00 | 96.0 s    | 9.4 s                         | 105 s   |
| 20:36:07 | 45.6 s    | 5.4 s                         | 51 s    |
| 21:22:32 | 107.7 s   | 11.8 s                        | 119.5 s |
| **median / max** | **48.5 / 107.7 s** | **9.4 / 37.6 s** | **67 / 119.5 s** |

- The pass at 20:14:38 never completed (the process was killed mid-reconcile).
- Twelve `running` reconciliation rows are stale. Each start reports every
  one of them again as a `prior_reconciliation_crashed` warning.
- Writes to the event journal did not wait on the lock: the start INSERT was
  about 230 ms late and the completion UPDATE about 63 ms.
- Every pass had the same findings and none of them blocked:
  - 31 `linear_state_mismatch`
  - 3 `linear_identity_mismatch`
  - 2-3 `linear_effect_applied`
  - 4 `ci_not_configured`
  - 0-1 `ci_merge_unresolved`
  - `lost_work_suspected` 5 and 2 (in the 19:19 and 19:31 passes only)
  - occasionally 1 `process_lease_expired`

### 1b. Per stage, measured on the copy (3 runs; host load 20-24 on 14 CPUs)

| Stage (STAGE_ORDER) | median | max | what it iterates | serial? |
|---|---|---|---|---|
| sqlite (`PRAGMA integrity_check` + schema + stale-row audit) | 0.57 s | 0.59 s | 253 MB DB, 261k events | one statement |
| process_leases (expire, orphans, stopping, `ManagedProcessScanner`) | 0.02 s | 0.02 s | 0 active process leases, 0 worker leases; ps scan capped at 5 s / 4096 procs | yes |
| worker_sessions | < 0.01 s | < 0.01 s | nothing needing action on the copy | yes |
| worktrees | 0.77 s | 0.81 s | **40 `git worktree list --porcelain`** calls for 40 active leases in **2 repos** (12 + 28). Now: 39 registered, 1 missing, 0 pending holds. One list per repo takes 0.03 s | yes, one subprocess per lease |
| github | 0 s | 0 s | 0 attempted/pending merge effects. One reference GET costs 0.58 s | one GET per effect |
| circleci | 0.46 s | 0.50 s | 1 circleci project, 1 unresolved ledger row | one read per row |
| linear | **9.1 s** | **10.2 s** | **38 serial `get_issue` GETs** (one per pending `project` effect): 0.15-0.16 s median, 1.1-2.0 s max per call. **A new `httpx.Client` (new TLS handshake) for every call** | yes |
| admission | 0 s | 0 s | Decided in `OrchestratorService.start()` from the report (`service.py:145-245`). `Reconciler.run()` has no branch for it | - |
| **stages total** | **~11 s** | **~12 s** | | |

One copy run also reported 2 `unknown_live_process` findings. These are an
artifact of scanning live processes against a point-in-time copy, not a
live finding.

Other startup pieces measured the same way:

- Importing `hermes_orchestrator.cli` (37k lines): 0.96-1.14 s.
- `load_settings`: under 0.1 s.
- The DB open: under 0.1 s.

Two `uv run` layers sit in front of python (see section 3). They were not
timed, because running uv against the live runtime can re-sync it.

**Measured versus live.** The stages add up to about 11 s. Live passes took
29-108 s. The Linear stage alone is 8-10 s at rest and is the only large
known cost. The remaining 20-95 s per pass, and its variance, fits these
causes:

- **The host is contended while restarting.** resource_samples during the
  starts show `load_one` 21-25 on 14 logical CPUs, 5-13 GB of swap in use,
  and about 10 GB available (pressure "green"). Every stage here is serial
  subprocess or network work, so each call is slowed by the load.
- **Lost-work fetches.** The 19:19 and 19:31 passes reported 5 and 2
  `lost_work_suspected`. Each one goes through `_missing_checkout`, which
  runs `lost_work.heads_on_remote` (a network `git fetch`) and then
  `materialize`. The harness does not run that path by design.
- **Contention on the live DB.** The live DB is shared with the running
  console and hook writers. The copy has no such contention.

The **5-38 s gap from `reconciliation.completed` to `daemon.started`** comes
from `open_runtime` work that runs after `reconciler.run()`
(`runtime.py:1957`):

- building launch profiles
- seeding seats
- profile probe and bootstrap
- cmux wiring

It also includes the rest of the daemon branch in `cli.py` up to
`confirm_startup` (`cli.py:33659`). The 37.6 s gap at 19:47 matches profile
probing on a loaded host.

## 2. What must precede `daemon.started`, and what can follow

`daemon.started` is journaled by `confirm_startup` (`cli.py:33659`). It is
the signal that runtime activation waits for. It does not open admission:
admission is opened later, by `OrchestratorService.start()`, from the
`startup_report`.

| Phase | Classification | Code reason |
|---|---|---|
| sqlite integrity + schema | **Before**, but can be made cheaper | It is the fail-closed gate (`reconcile.py:469-523`). Every later stage and effect assumes the schema and file are sound. `quick_check` or a check keyed on the last-clean mark would keep the gate. |
| process_leases | **Before** | Orphan and unknown-process findings are **blocking** and close admission. Dispatch must not double-start a lease. |
| worker_sessions | **Before** | Same reason: blocking findings for sessions without a live worker. |
| worktrees | **Before**, but with one list per repo | Convergence effects on leases must land before dispatch hands out a worktree. The lost-work holds are per issue, so the `heads_on_remote` fetch for a missing checkout **could be deferred**: record a hold now and fetch after `daemon.started`. |
| github | **Before** | Projection of attempted merges is blocking and prevents a duplicate merge (`reconcile.py:1146`). It is 0 calls today anyway. |
| circleci | **Before** | `ci_state_mismatch` and `ci_failure_unrouted` block admission (`reconcile.py:1268`). |
| linear | **After** (or lazy) | Every finding is a warning, and the stage's own contract says it "cannot close global admission" (`reconcile.py:1424`). The projection only re-reads pending effects that the effect worker retries anyway. |
| stale `running` reconciliation audit | **After** | It is a warning only, and it repeats the same 12 rows on every start. It should settle them once instead. |
| admission | n/a | This is a decision taken from the report, not a stage. |
| post-reconcile `open_runtime` work (profiles, seat seeding, probes, cmux) | **After** | It does not gate the fail-closed reconcile. Probes are advisory, and lanes are gated per seat when they start. |
| `_run_daemon` preamble (`background_jobs_tick` 9245, cmux reconcile, wake replay, lead intake, workspace start) | Already after `daemon.started` | It still competes with the console for the DB write lock (section 3b). |

## 3. Root causes: lock and console

### 3a. Why `daemon.lock` outlives `kickstart -k`

1. **The launchd pid is not the lock holder.**
   - The plist `com.<operator>.hermes-orchestrator` runs the launcher shell
     script, which does `exec uv run … runtime-exec`. `runtime-exec`
     re-execs the launcher, so the chain is
     `uv (launchd pid 65207) -> uv (65214) -> python (65519)`, all in pgid
     65207.
   - Only the python grandchild holds `flock(daemon.lock)`
     (`runtime.py:324-338`, taken at `runtime.py:1586` before anything
     else).
2. **SIGTERM is not handled promptly.**
   - `kickstart -k` SIGTERMs the launchd pid. The daemon's handler is
     `loop.add_signal_handler(SIGTERM, stop.set)` (`cli.py:9343-9349`). It is
     installed only after the whole startup preamble, and it runs only when
     the event loop is free.
   - `_maintenance` (`cli.py:8502`) runs large synchronous blocks on the
     loop: `background_jobs_tick()` (`cli.py:8956`), then the worktree
     custodian per project (reclaim_requested, untracked and unregistered
     reclaims, all serial git subprocesses).
   - After `stop` is set, shutdown also awaits `supervisor.shutdown()`,
     session shutdown and `channel_hub.stop()` (`cli.py:9351-9357`).
   - On 2026-09-28, resource sampling stopped at 21:26:56 while
     worktree-cleanup events continued. That means one maintenance pass
     held the loop for minutes.
3. **The kill does not reach the lock holder in time.**
   - After `ExitTimeOut` 15 s, launchd SIGKILLs the job. The python
     grandchild, still holding the flock, is reaped late or outlives the uv
     parents.
4. **The new instance crash-loops.**
   - The new instance fails at once: `_DaemonLock.acquire` uses
     `LOCK_EX|LOCK_NB` and raises `DaemonAlreadyRunning`
     (`runtime.py:315, 328`).
   - `cli.py:31946` (`runtime = open_runtime(...)` for the daemon) does not
     catch it; the only handler is the workspace-fence path at
     `cli.py:33255`. So the new instance exits 1 with a traceback. `err.log`
     has many consecutive repeats.
   - `KeepAlive {SuccessfulExit:false}` with `ThrottleInterval 30` retries
     every 30 s until the old process dies. That window lasted 16 s to about
     7.7 min (for example 19:40:14 -> 19:47:55 and 20:31:52 -> 20:36:07).
5. **Activation rolls back.**
   - Activation waits `APPLY_VERIFY_TIMEOUT_SECONDS = 60`
     (`activation.py:52`, used by `_restart_and_verify` at
     `activation.py:1578`) for both `daemon.started` and `console.started`.
   - With a 50-120 s start plus the crash-loop window, every activation on
     2026-09-28 ended `rolled_back` or `ambiguous` ("health probe waited 60s
     … saw daemon.started: none"). Examples: c2fcb2 and 3361505 at 18:4x;
     14bf692 and ae2bd at 19:22, 19:33 and 20:15; 258dbf2 at 20:37.
   - Each rollback kickstarts again, which restarts the whole cycle.

### 3b. Why the console job does not recover promptly

There is no separate console plist. The console is a JobRunner child of the
daemon (`background_jobs.py`, INFRA-559), started by the first
`background_jobs_tick()` (`cli.py:9245`) about 0.5 s after `daemon.started`.

1. **The first start fails on the DB lock.**
   - Console run 60 started at 21:24:32.67. `_serve_console`
     (`cli.py:28489`) calls `activator.confirm_startup(service="console")`
     (`cli.py:28511` -> `activation.py:923`), which needs a write
     transaction: `BEGIN IMMEDIATE` (`db.py:1840`) with a 30 s busy timeout.
   - The daemon's own startup writes held the write lock: cmux reconcile,
     wake replay, lead intake, workspace start and the first maintenance
     pass. Hook writers add to it.
   - The console timed out with `sqlite3.OperationalError: database is
     locked` and exited 1.
   - `serve-console` has no retry on the lock and no daemon-readiness check.
     Any exception there is exit 1.
2. **The exit is noticed only in-tick.**
   - `_supervise_console` (`background_jobs.py:480-547`) sees the exit only
     through `popen.poll()` on the next maintenance tick. The next tick came
     at 21:27:50, 3 min later, because maintenance was blocked.
   - It then applied `_console_backoff` (`background_jobs.py:549`):
     consecutive_failures=2, next_run_at 21:28:00.
3. **The restart never ran.**
   - The next tick was stuck behind the long synchronous maintenance pass.
     At 21:35 the job row still pointed at run 60.
   - The console is currently served by a manually started process (pid
     44198, since 21:29:03, `console.started` at 21:29:05).

Net: recovering the console depends on the maintenance tick. Anything that
blocks maintenance also blocks console restart, and the 60 s activation
probe also waits on `console.started`.

## 4. Proposed changes, ranked by seconds saved

"Review-contract cases" names the startup/reconcile contract each change
touches and must re-prove.

| # | Change | Saves (per start) | Risk | Review-contract cases touched |
|---|---|---|---|---|
| 1 | **Handle SIGTERM immediately and make the lock holder the launchd pid.** Take the lock in a process launchd signals directly (exec python, not `uv run` twice). Install SIGTERM/SIGINT handlers before `open_runtime`: set a flag and raise/exit from the synchronous phases. Run the worktree custodian and `background_jobs_tick` via `asyncio.to_thread` or bounded per-tick batches so `stop` is seen within seconds. | Removes the 16 s to 7.7 min `DaemonAlreadyRunning` crash-loop window. Largest wall-clock win on every kickstart. | Medium. A shutdown mid-custodian must leave leases in a resumable state. `to_thread` must not share the sqlite connection across threads. | INFRA-172 single daemon (lock); INFRA-386 custodian idempotence; INFRA-559 console handoff (the prior console is SIGTERMed on restart). |
| 2 | **Move the Linear stage after `daemon.started`** (run it as the first maintenance job, or lazily per effect), and share one `httpx.Client` per reader (`linear.py:425/447/483/546`) with bounded concurrency (about 4-8). | 8-10 s at rest, more under load (about 20% of the median pass). | Low. Findings are warnings only and never close admission. The one change: the startup report no longer lists Linear mismatches, which appear in the first maintenance report instead. | INFRA-172 "report lists every stage" (Linear needs a `deferred` status, not a silent gap); the effect-worker retry path for `project` effects. |
| 3 | **Move the post-reconcile `open_runtime` work** (launch profiles, seat seeding, profile probe/bootstrap, cmux wiring) after `confirm_startup`, or journal `daemon.started` right after the blocking reconcile. | 5-38 s (median 9 s). | Medium. Anything that reads probe results synchronously during startup must tolerate "not probed yet". Seat seeding must stay idempotent. | Activation health contract (what `daemon.started` means); profile-probe gating of lane starts; INFRA-215 seat binding. |
| 4 | **Settle, don't re-report, stale `running` reconciliation rows**, and defer the `lost_work.heads_on_remote` fetch for missing checkouts: record a hold at startup and fetch after `daemon.started`. | 0 to tens of s on the lost-work passes (the 19:19 and 19:31 passes had 5 and 2), plus log noise. | Low to medium. The hold must still keep dispatch off the issue until the fetch resolves. | INFRA-172 `prior_reconciliation_crashed`; lost-work hold contract (per-issue gate, never global). |
| 5 | **Make the console robust to a busy DB and poll it independently.** Retry `confirm_startup` on `database is locked` with jitter. Start the console after the `_run_daemon` preamble writes, or give it a short read-only readiness wait. Run console supervision as its own asyncio task (about 2 s poll) instead of inside `_maintenance`. | Console recovery goes from minutes (tick-bound) to seconds. Keeps `console.started` inside the probe window. | Low to medium. Needs no double spawn while a `_replacing` grace is active. | INFRA-559 backoff and stable-window rules; activation `console.started` probe. |
| 6 | **Catch `DaemonAlreadyRunning` in the daemon CLI** (`cli.py:31946`). Wait for the lock with a bound (about 20 s, `LOCK_NB` polling), then exit 0 with a one-line message when a healthy daemon holds it, or exit non-zero after the bound. | Stops the traceback spam. Absorbs the common case where the old process dies seconds later, so no 30 s throttle round-trip. | Low. Exit 0 under `KeepAlive SuccessfulExit:false` means launchd stops restarting, so it must be used only when another live daemon is confirmed. | INFRA-172 single-daemon lock; launchd KeepAlive semantics. |
| 7 | **Cache `git worktree list` per repo** in `_stage_worktrees` (`reconcile.py:943`). | 0.75 s at rest (40 -> 2 subprocesses). Scales with the lease count. | Very low. One snapshot per pass; `reconciling` rows already re-read. | Worktree convergence cases (registered, missing, reclaiming). |
| 8 | **Replace the full `PRAGMA integrity_check` with `quick_check` at startup**, keeping the full check as a periodic background job. | 0.3-0.5 s now. Grows with DB size (253 MB, 261k events). | Medium: it weakens a fail-closed gate. It must stay fail-closed on any non-`ok` result. | INFRA-172 sqlite gate (blocking finding, admission closed). |
| 9 | **Widen or split the activation probe window** (`activation.py:52`). Wait for `daemon.started` with a budget based on the last observed startup, and treat "lock held by the previous pid" as "still stopping", not a failure. | Stops the rollback and kickstart flip-flop that doubles restarts. Saves no startup seconds itself. | Low. Slower detection of a truly broken build. | Runtime activation apply/rollback/ambiguous contract. |

The top three for time-to-healthy are **1, 2, 3**. After 2 and 3, the
blocking reconcile at rest is about 2 s (sqlite + worktrees + circleci).
Adding 7 and 8 brings it to about 1 s. The daemon then reaches
`daemon.started` in under 10 s on an unloaded host. On today's loaded host
(load above 20 on 14 CPUs) it is still dominated by contention, which no
code change here removes.

## 5. What this slice ships, and what it does not

**Ships:** proposals 2 (Linear deferred), 5 (console lock retry and its own
poller), 7 (worktree-list cache) and 8 (`quick_check` at startup, the full
check as a daily job).

**Follow-ups, not in this slice.**

- INFRA-669: proposals 1 and 6. The lock holder, SIGTERM before
  `open_runtime`, and a bounded `DaemonAlreadyRunning` wait. It needs the
  operator's plist approval.
- INFRA-670: proposal 3, what `daemon.started` promises.
- INFRA-671: proposal 4, stale `running` rows and the deferred lost-work
  fetch.
- INFRA-672: proposal 9, the activation probe window. It is the remainder
  after INFRA-613 and INFRA-626.
- INFRA-673: the `reconciliation.stage` timing events (see Open items).

**Proposal 3 (INFRA-670) is not in this slice.** `daemon.started` is still journaled
only after `open_runtime` returns, as on main. It keeps meaning "startup
completed", which is what the activation probe and INFRA-613 rely on. The
5-38 s (median 9 s) of post-reconcile work (profile probes, seat seeding,
the seed pass) is therefore still on the startup path. It needs its own
change that decides what `daemon.started` promises.

**Deferred Linear pass.** The first maintenance pass runs the deferred
Linear stage. Its batch of reads has a total deadline of 20 s
(`LINEAR_DEFERRED_READ_DEADLINE_SECONDS`). Issues not read by then become a
`linear_state_unavailable` warning finding and the pass completes. A read
still in flight at the deadline finishes on its worker thread, bounded by
the reader's 10 s HTTP timeout, so a shutdown at that moment can wait up to
about 10 s more for the interpreter to join it. A failing deferred pass is
logged to stderr once per distinct error and retried every maintenance
tick.

**Operator step for the full integrity check.** The daily
`integrity-check` job (04:30) exists only once it is in the live
`config/jobs.yaml`. Run `harness tools jobs migrate-launchd --dry-run`,
then `--apply`, which adds the entry (an existing one is kept). Then
restart the daemon, because it reads `jobs.yaml` only at start. Until
then, only the startup `quick_check` runs.

A failed or timed-out run (the row settles `exited` with
`last_exit_status` 1, or `timed_out`) shows as an `integrity_check_failed`
stall. It appears in the board's Stalls section and in the
Coordinator-watched stall summary, and it clears when a later run exits 0.
The failing lines are in `<state dir>/jobs/integrity-check/output.log`.

**Console poller limit.** The console poller is an asyncio task. It runs
only while the event loop is free. The synchronous maintenance work
described in 3b (custodian, `background_jobs_tick`) still holds the loop,
so a console that exits during such a block is restarted only after it.
Removing that limit is proposal 1 (INFRA-669).

**Known flaky test, not from this slice.**
`test_a_restarted_daemon_replaces_the_previous_console` sometimes sees
`running` instead of `replaced`. It failed 2 of 8 runs on unmodified main
(3b43624d).

## Open items

- There are no per-stage timestamps live. Emitting `reconciliation.stage`
  (name, seconds, iterations) would replace the copy-based split with real
  numbers. It is cheap and should ship with proposal 2. Tracked as
  INFRA-673.
- Proposals 1 and 6 (INFRA-669), proposal 3 (INFRA-670), proposal 4
  (INFRA-671) and proposal 9 (INFRA-672) are follow-up issues; see section 5.
- The overhead of the two `uv run` layers was not measured, to avoid
  syncing the live runtime.
- The lost-work fetch cost was not measured, because the harness refuses
  effect paths by design (INFRA-671).
