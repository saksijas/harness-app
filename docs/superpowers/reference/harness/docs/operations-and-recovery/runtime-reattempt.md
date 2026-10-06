# Re-attempting a failed self-host merge activation (INFRA-506)

A self-host merge (a merge to this orchestrator's own `main`) records a
durable intent, `activate:<merge_sha>` in `activation_applies`. The
daemon's post-merge tick creates the detached checkout
`<state-dir>/checkouts/<merge_sha>` and spawns
`runtime-activate --apply` from it. If the new daemon never proves
healthy, the applier rolls back to the prior runtime. The intent is then
terminal (`rolled_back`). It can also end `refused` or `ambiguous`.
Nothing retries it automatically. The next self-host merge activates a
newer `main` that contains it. Until then, the harness runs one merge
behind `main`.

## Why the rollback happened

The applier's journal row and its log
(`<state-dir>/logs/runtime-applier-<merge_sha>.log`) name the failing
health probe:

```
the new runtime never reported healthy: health probe waited 300s of 300s
[floor 300s (no measured startups)] (poll 1s)
since <restart time> for daemon.started, console.started with
activation_generation=<N>; saw daemon.started: none since <restart time>;
console.started: generation <N> pid <pid> at <time> (proved); newest
startup milestone: reconciliation.started at <time>
```

To read the same detail from the database, use the intent's reason
(`applier:<apply_id>`) and look up that row:

```
sqlite3 "file:$HOME/.local/share/hermes-orchestrator/state.db?mode=ro" \
  "select state, reason from activation_applies where apply_id = '<apply_id>'"
```

The daemon writes `daemon.started` only after its startup reconciliation
pass (sqlite, process leases, worker sessions, worktrees, GitHub,
CircleCI, Linear, admission). So `reconciliation.started` with no
`reconciliation.completed` means the new daemon was still reconciling
when the probe timed out.

### How long the probe waits (INFRA-613)

The probe timeout follows measured startups. It is the p95 of the last
20 startup durations plus a 60 s margin, never less than the floor and
never more than the 3600 s cap, so a daemon that hangs without crashing
is rolled back within an hour whatever the history says.
A startup that an activation kickstarted is measured from its
`activation.kickstarted` event, which the applier journals just before
it restarts the fleet, to `daemon.started`. That includes the old daemon
releasing `daemon.lock` and any `DaemonAlreadyRunning` relaunches before
the new daemon reconciles. Any other start (a launchd crash restart, a
manual `kickstart -k`) is measured from `reconciliation.started`, so its
wait before reconciliation is not in the sample. The margin covers that
until the daemon journals its own process start (INFRA-616 proposal 1).
A sample longer than the cap is dropped: a kickstart that failed, or a
laptop asleep between kickstart and start, is not a startup. The floor
is the optional `activation_verify_floor_seconds` key in `policies.yaml`
(default 300, allowed 300–3600). The bracket in the probe text names the
basis that applied, for example `[startup p95 380s over 20 starts + 60s
margin (floor 300s, cap 3600s)]`. The kickstart journal write and the
history read are best effort: if either fails (a busy daemon's
`database is locked`), the kickstart still runs and the probe waits the
floor. Each startup reconciliation stage journals its own
duration as `reconciliation.stage_completed` (`stage`, `seconds`), so a
slow stage is visible without reading logs.

The probe never fails on slowness alone. It cannot start watching
while a process holds `daemon.lock`. The holder might be the old daemon
still stopping, a `kickstart -k` orphan, or the new daemon still
starting before it writes `daemon.started`. While any of them holds the
lock before the probe has a baseline, a launch that exits
`DaemonAlreadyRunning` is never counted, and the probe waits. The probe checks the lock without taking it: an
`fcntl` `F_GETLK` query on a read-only descriptor. On macOS that query
reports the daemon's `flock` holder, so the check can never make a
starting daemon exit `DaemonAlreadyRunning`. On a platform where
`F_GETLK` cannot see a `flock`, the probe treats the lock as held and
waits for its timeout.

Once the lock is free, the probe waits one more poll, then records
launchd's `runs` counter as its baseline. The lock only defers the
baseline; once recorded it is kept, because a later lock holder is the
new runtime's own relaunch. The probe fails early when launchd reports
the job not running and `runs` has grown past that baseline, even when
that launch held the lock before it died (a failing migration or
startup reconciliation).
The reason then starts `the restarted daemon exited after Ws, before
the Ts probe timeout: ...` and names the last exit code.

This has three limits:

* The first crash is tolerated. It is counted inside the baseline, so
  the probe fails on the next launchd relaunch that also ends, one
  ThrottleInterval later.
* A clean exit 0 is not detected. launchd does not relaunch it, so the
  probe waits for the full timeout.
* Accepted trade: after the baseline, a relaunch that exits
  `DaemonAlreadyRunning` because another process (an
  orchestrator-workspace fence holder) holds `daemon.lock` counts as a
  launch that ended, and may end the probe early.

## An ambiguous activation (INFRA-613)

When `activate:<sha>` settles `ambiguous`, nothing has proved which
runtime is live. The harness raises one `activation_ambiguous` notice
in the decision inbox for the Coordinator. The notice does not gate
dispatch, candidate submission or launches. A replayed tick never raises
another one, and neither does a second ambiguous re-attempt while the
notice is still pending. A re-attempt that itself ends `ambiguous`
settles the intent `ambiguous` and raises the notice. If the earlier
notice was already answered, that is a new notice. The same intent shows
up in two other places:

* `status` prints `RUNTIME ACTIVATION AMBIGUOUS: merge <sha12> ...` with
  the re-attempt command. `status --json` lists it under
  `activation_ambiguous`.
* `explain issue <ID>` for the merged issue reports `blocked` with the
  code `activation_ambiguous`.

Neither lists an intent whose sha is the active runtime's own sha.

A later merge that contains it clears it on its own. When that merge's
intent settles `verified` (through the post-merge advance or a
re-attempt), every `ambiguous` intent it provably contains (an ancestor,
checked in the `--repo-root` checkout the same way the post-merge
advance checks it) settles `verified` in the same transaction, with the
reason `contained in verified activation of <sha12>`. Its pending
notice is withdrawn with an `operator_decision.auto_resolved` receipt,
and status, explain (with or without `--repo-root`), the remote board
and seat next all stop reporting it, because they read the same row.

Answering the notice runs nothing. To clear it without waiting for a
later merge, run the re-attempt below. When the re-attempt settles the
intent `verified` or `rolled_back`, the notice is withdrawn
automatically, with the same receipt, and the status line goes away.

## The one supported re-attempt command

Run the same applier the daemon spawns, from the merge's own checkout,
and bind it to the intent with `--merge-sha`:

```
SHA=<the rolled-back merge sha, or the latest main merge sha>
STATE=$HOME/.local/share/hermes-orchestrator
/opt/homebrew/bin/uv run --project "$STATE/checkouts/$SHA" \
  hermes-orchestrator \
  --repo-root <the stable primary checkout: the launchd plist's --repo-root> \
  --state-dir "$STATE" \
  runtime-activate --apply --merge-sha "$SHA" --json
```

Two parts of this command matter:

* **Run it from `checkouts/<sha>`.** The ACTIVE runtime
  (`<state-dir>/bin/hermes-orchestrator` → `runtimes/<sha>`) is an
  exported artifact with no git metadata. It can only report "no readable
  git HEAD". The command activates the checkout its own code runs from,
  so it has to run from the target's checkout.
* **Set `--repo-root` explicitly.** It defaults to the current directory.
  From inside `checkouts/<sha>`, that is a linked git worktree, so the
  config refuses with "repo_path resolves to a linked git worktree". Pass
  the stable primary checkout, which is the same `--repo-root` the
  launchd job and the post-merge applier use.

If `checkouts/<sha>` is gone, recreate it the way the post-merge advance
does. The command then runs unchanged:
`git -C <primary> fetch origin main && git -C <primary> worktree add
--detach "$STATE/checkouts/$SHA" "$SHA"`.

### What it checks and writes

Before any write:

1. `activate:<sha>` must exist. `verified` is a replay: the command exits
   0 and writes nothing. `intended`, `activated` or `restarted` is
   refused, because the daemon's post-merge advance still owns the
   intent. Only `rolled_back`, `refused` and `ambiguous` are
   re-attempted.
2. The process must run exactly `<sha>`. If `HEAD` of its code checkout
   is anything else, the command refuses and names the checkout to run
   from.
3. No other merge activation may be in flight. The command refuses if
   any `activate:*` intent is `intended`, `activated` or `restarted`, or
   if any live `runtime_applier` process lease exists, for any sha. The
   refusal includes a read-only `sqlite3` query that lists the in-flight
   rows. Rerun the same command once they are terminal.
4. If the active runtime already contains `<sha>` (the same sha, or a
   descendant), containment is decided by the same helper the post-merge
   advance uses. Containment alone is never treated as health. The
   command always requires `daemon.started` and `console.started` for
   the active generation, journaled since it became active. That covers
   every way the generation can be left active:
   * a verified apply;
   * a crash between the swap and the probe;
   * an apply that ended `ambiguous` on the target, for example because
     the prior runtime no longer validated for rollback.

   If either start is missing, the command refuses with zero writes and
   names the clearing step. That step is to restart the supervised
   fleet with `hermes-orchestrator restart`, then run this again. The
   restart also restarts the console (INFRA-626). Never use
   `launchctl kickstart -k`, which can leave the old daemon holding
   `daemon.lock` (INFRA-616).
   With both starts present, the intent settles `verified` with the
   reason `contained in active generation N (<sha>)`. An applier row
   still `activated` or `restarted` at that generation, left by a crash,
   is journaled `verified` in the same transaction. Winddown would
   otherwise keep reporting that row.
5. If `<sha>` does not descend from the active runtime, the command
   refuses, because it would move the runtime sideways or backwards.
   Re-attempt the latest `main` merge instead.

Once the checks pass, the command registers its own `runtime_applier`
process lease. The daemon's post-merge tick never spawns an applier
beside a live one of any sha. The daemon binds its own lease only after
the OS spawn, so an intent can go in flight between the checks above
and this registration. For that reason the command re-runs both the
in-flight-intent check and the live-applier check once its lease is
registered. If either finds something, the command refuses and its
lease is marked exited. Otherwise it runs the ordinary journaled apply: activate,
restart the fleet, probe health, and roll back with proof if the probe
fails. The swap itself refuses, inside its own transaction, if the
active runtime is no longer the one the ancestry check was made
against. So a merge activated while this command warmed its artifact is
never replaced. The lease is released when the apply ends.

The command then compare-and-sets `activate:<sha>` from the state it
observed to the applier's outcome, with the reason
`reattempt:applier:<apply_id>` and an `activation.<state>` event:

* `verified`: the daemon's next post-merge tick releases the merge's
  blocked successor and records its `merge.activated` receipt. This is
  the same path an automatic verified activation takes.
* `rolled_back`: the intent stays re-attemptable. Its reason points at
  the new applier row, which names the failing probe.
* Refused apply: the applier journals its own row. The intent keeps its
  prior state, so you can run the command again once the cause is
  cleared.
* Ambiguous apply: the intent settles `ambiguous` with the reason
  `reattempt:applier:<apply_id>`, and the notice above is raised. It
  stays re-attemptable.
* If the intent changed while the command ran, the compare-and-set
  loses. The command reports `intent_settled: false` and exits 1.

Exit codes: 0 when the intent is verified (including a replay), 1 on a
refusal or a non-verified outcome, 2 on a usage error.
