# INFRA-439 candidate notes — token-cost only, this slice

INFRA-439 asks for three operator tools folded into the daemon and their
three launchd jobs deleted: `usage-census.py` (15 min), `coordinator-
checkin.py` (15 min), `token-cost.py` (daily). This candidate folds
**only `token-cost.py`** — the smallest of the three, and the only one
whose current script still exists and is self-contained (a local
transcript read, zero model tokens, no other subsystem's evidence). The
other two are listed under "Not in this slice" below, with why.

## What this candidate does

`src/hermes_orchestrator/token_cost.py` is new. Its `token_cost_tick`
is composed into `_run_daemon` exactly the way `child_reconciliation`/
`capacity_reconciler` are (see `_daemon_token_cost_tick` in `cli.py`,
wired at the `daemon` command's `_run_daemon(...)` call site): a plain
`Callable[[], None] | None` collaborator, called from `_maintenance()`
under `suppress(Exception)`, `None` meaning absent like every other
optional maintenance step. No new scheduler, no new poll loop — the
daemon's existing 30s tick is the only timer, exactly as the boundary
asked ("run on the daemon's existing tick, not on new timers").

It replaces `com.josystem.token-cost`'s `StartCalendarInterval` (daily,
23:51) with **self-gating on the trend file's own last line**: the tick
reads the last recorded `at` timestamp from `usage/token-history.jsonl`
under the state dir (the SAME file the launchd job wrote — this
candidate appends to it, not to a fresh one) and only scans and appends
when at least `MIN_SNAPSHOT_INTERVAL` (23h30m) has passed. No new
durable column, no new table — the boundary's own words for this
script: "token-cost snapshots may keep a small append-only record; no
new machinery beyond that."

### Reused rather than rebuilt (review-contract section 5 search)

The script's own token accounting summed every `message.usage` line it
saw per `requestId`, undeduped — a turn that streams several partial
usage updates under one `requestId` (Claude Code does this) was counted,
and its tokens summed, once per streamed line. I searched for an
existing transcript-usage scanner before writing a new one and found
`hermes_orchestrator.baseline_scorecard.scan_usage` (INFRA-305): tolerant
JSONL parsing, keeps only the LAST line per `requestId` (the complete
one), and returns a typed `measured`/`missing`/`unreadable`/`partial`/
`unsupported` status. `build_token_cost_snapshot` calls it once per
transcript file instead of re-parsing lines by hand. This is a real
accuracy fix, not a pure relocation: **the folded snapshot's numbers are
not bit-identical to what the retired script would have recorded** for
the same window, because the dedupe removes double-counted streamed
lines. `tests/test_token_cost.py::test_build_snapshot_dedupes_streamed_
requestid_lines` proves the shape directly. Anyone comparing
`usage/token-history.jsonl` before and after this lands should expect a
step change in `cache_read`/`output`, not a regression — the true fleet
total did not change, the wrong double-count did.

Everything else about the scan (glob `~/.claude-max-*/projects/**/*.jsonl`,
classify `agent-*.jsonl` as `subagent` vs `lead/coordinator`, keep the
top 8 sessions by `cache_read`, `ctx_per_msg = cache_read // messages`)
is unchanged from the script.

### Review contract (docs/review-contract.md)

Not "shared lifecycle state" in the sense the contract is aimed at — no
database row, no event, no journal, no external call. It is a local file
read and one JSONL append, so the full contract table is not filled in
row by row; the properties that matter for a periodic file append are
covered above and by the tests:

- **Entry point:** the daemon's `_maintenance()` tick, via
  `token_cost_tick` → `_daemon_token_cost_tick(settings)` →
  `hermes_orchestrator.token_cost.token_cost_tick`.
- **State change:** at most one line appended to
  `<state_dir>/usage/token-history.jsonl` per `MIN_SNAPSHOT_INTERVAL`.
  Nothing else — no database, no events, no other file.
- **Retry/replay:** the gate is idempotent by construction — calling the
  tick again inside the same window is a no-op (`token_cost_tick`
  returns `None`, writes nothing); `tests/test_token_cost.py::
  test_token_cost_tick_self_gates_within_the_minimum_interval` proves
  it. A crash mid-scan writes nothing (the append happens after the
  full scan completes), so a crashed tick is retried whole on the next
  maintenance pass with no partial record.
- **Refusal:** there is no refusal path — a bad/missing transcript file
  is a per-file skip (`build_token_cost_snapshot`'s `except OSError:
  continue` and `scan_usage`'s own missing/unreadable/unsupported
  handling), and a corrupt or missing trend file reads as "due" rather
  than raising (`_last_snapshot_at`, proved by
  `test_token_cost_tick_treats_a_corrupt_trend_file_as_due` and
  `test_token_cost_tick_treats_a_missing_trend_file_as_due`). The daemon
  tick itself wraps the whole collaborator in `suppress(Exception)`, the
  same as every other optional maintenance step, so nothing here can
  wedge the rest of the tick.

### A production bug the daemon-wiring test caught

`_run_daemon`'s `Supervisor(..., maintenance=...)` composition has one
big `None if (<every optional collaborator> is None) else _maintenance`
gate. Adding `token_cost_tick` as a new parameter without adding it to
that gate meant a daemon composed with token_cost_tick as its ONLY
active collaborator never ran `_maintenance()` at all — the tick would
silently never fire in production for a daemon otherwise idle (cmux
absent, credential renewal absent, etc.). This is not a hypothetical:
`tests/test_cli.py::test_daemon_tick_calls_the_wired_token_cost_closure`
(mirroring the existing `..._child_reconciliation_closure` /
`..._response_watchdog_closure` tests) failed on the first pass with
`calls == 0`, which is exactly why that test drives the real
`_run_daemon` entry point rather than calling `token_cost_tick` as a
bare function. Fixed by adding `and token_cost_tick is None` to the
gate's condition (`cli.py`, the `maintenance=(...)` composition).

## Not in this slice

### `usage-census.py` — explicitly deferred, per the ticket's own boundary

`operator-tools/usage-census.py` still runs `claude -p /usage` in each
canonical account directory (`usage-census.py:73`, confirmed read-only
this session) — a native turn in a canonical store, the exact shape
INFRA-434 S1 closed for every probe the Harness itself starts. INFRA-434's
own candidate notes (`docs/infra-434-candidate-notes.md`, "Caveats") say
so directly: *"I1 is not fully closed live until S4 ... The census is
replaced by S4's scratch-copy probe, and its plist is deleted in the same
candidate."* S4 has not landed (`docs/infra-434-candidate-notes.md`'s
own header: "Slice S1 ... S2-S4 are not started"). Folding the census in
here would mean either building S4's scratch-copy probe path myself
(out of scope for this slice, and S4 belongs to INFRA-434) or folding in
a script that still runs a native turn against a canonical account under
the daemon's own name — which is the one thing this issue's own
boundary and INFRA-434 both forbid. Left out, per this issue's explicit
instruction: "if that's out of reach for this slice, leave the census
out and say so."

The census's launchd job (`com.josystem.usage-census.plist`) and script
stay running until INFRA-434 S4 lands and folds it in.

### `coordinator-checkin.py` — the script no longer exists on this host

Read-only checks this session, against the live filesystem (never
`launchctl`, never the plists themselves beyond a `cat`):

- `~/.local/share/hermes-orchestrator/operator-tools/` contains only
  `token-cost.py` and `usage-census.py` — no `coordinator-checkin.py`.
- `~/Library/LaunchAgents/` contains `com.josystem.token-cost.plist` and
  `com.josystem.usage-census.plist` — no `com.josystem.coordinator-
  checkin.plist`.
- `launchctl list | grep josystem` lists no `coordinator-checkin` job.
- `find ~/.local/share/hermes-orchestrator -iname '*coordinator-checkin*'`
  and a home-directory search to depth 6 both return nothing.
- The old output files are still there (`usage/checkin-latest.md`,
  `usage/checkin-history.jsonl`, `usage/checkin.log`), last written
  2026-09-22 09:10 — so the job ran at some point and was since removed
  by hand, outside this candidate.

Without the script there is nothing to port line-for-line, and two of
its most valuable findings are **already gone** at the code level, not
just the plist level: `docs/infra-443-candidate-notes.md` §5 records
that INFRA-443 (merged) now auto-closes a `corrections_required` pull
request at the verdict, which is exactly the finding the check-in
script's step 6 used to `gh pr close` for by hand
(`infra-443-candidate-notes.md:261-266` quotes the script's own line
range for that shape); INFRA-447 (merged) covers the owner-of-open-PR
release the Linear comment also names. The Linear comment on this issue
(2026-09-22) narrows what is left to fold to exactly two kinds of
finding: (a) mechanical, which the daemon should now just DO (the two
above, plus "stuck published wake = administrative delivery" — all
three are named as separate issues in the comment, not this one's job),
and (b) genuinely needs a human (account exhausted, credentials), which
should become one non-gating `operator_decisions` row naming its
clearing command — never a macOS notification, and never something that
waits for a Coordinator to read a file.

Building that second half from scratch — enumerating every live account
near a limit, every unsettled approved/merging review, every active cell
with no live process, every FAILED ledger row scoped to its own source
branch only (the two corrections the ticket calls out explicitly) — each
needs its own review-contract pass (entry point, identity check, what
clears it) the way `token_cost_tick` got one above, and is sized as its
own slice rather than a rewrite-from-memory of a script that is not on
disk to check against. The daemon composition pattern this candidate
adds `token_cost_tick` through (`Callable[[], None] | None`, gated into
`_maintenance()`, `suppress(Exception)`) is exactly the seam a follow-up
check-in tick would use.

## Operator steps after this merges and activates

1. **`com.josystem.token-cost`**: the daemon now performs this job's
   work on its own tick (self-gated to once/day). Retire the standalone
   job:
   ```
   launchctl bootout gui/$(id -u)/com.josystem.token-cost
   rm ~/Library/LaunchAgents/com.josystem.token-cost.plist
   rm ~/.local/share/hermes-orchestrator/operator-tools/token-cost.py
   ```
   (Both the plist and the script live outside this repository — under
   `~/Library/LaunchAgents` and `~/.local/share/hermes-orchestrator/
   operator-tools` respectively — so there is no repository-tracked
   template for either to remove here; this candidate did not touch
   either file, per instruction.)
2. **`com.josystem.usage-census`**: leave running. Out of scope here;
   retire it when INFRA-434 S4 lands and folds the census into automatic
   account rotation, per that issue's own plan.
3. **`coordinator-checkin`**: nothing to do — its job and script are
   already gone from this host. The two mechanical findings it used to
   report by hand are now handled automatically by INFRA-443 and
   INFRA-447 (merged). The remaining "needs a human" half is not yet
   reproduced anywhere and is the open follow-up above.

## Tests

`tests/test_token_cost.py` (new, 10 tests) drives
`build_token_cost_snapshot`/`token_cost_tick` directly: kind/session
summation, the window cutoff, the requestId dedupe fix, an empty fleet,
self-gating within and past `MIN_SNAPSHOT_INTERVAL`, and a missing/
corrupt trend file both reading as due rather than raising.

`tests/test_cli.py` gained one test,
`test_daemon_tick_calls_the_wired_token_cost_closure`, through the real
`_run_daemon` entry point (the pattern named in the task: "test through
the real daemon tick entry point with fakes"), mirroring the existing
`..._child_reconciliation_closure`/`..._response_watchdog_closure`
tests — including proving a raising collaborator never aborts the rest
of the tick.

Full run: `uv run pytest tests/test_cli.py tests/test_token_cost.py -q`
→ **803 passed, 2 pre-existing failures** (`test_orchestrator_workspace_
ensure_reconciles_a_title_only_suffix_change`,
`test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_
settlement`) — both reproduced identically against the unmodified base
commit (`abb9b72b`) in a throwaway clone, neither touches
`token_cost`/`_run_daemon`'s new parameter, and neither is in this
diff's changed surface.
