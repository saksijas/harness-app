# INFRA-432 — worktree cleanup must not reclaim a checkout a live process is using

## The incident

The supported cleanup path removed `/Users/<operator>/hermes-orchestrator-issue-INFRA-388`
while **six running test processes** were executing
`<that worktree>/.venv/bin/python` as their interpreter. Every pre-existing
gate agreed the checkout was safe to reclaim — the issue was merged, the tree
was clean, HEAD was pushed and carried a durable remote proof, and no
registered process lease was bound to the path — so the cleanup removed it.
Every later test run in those six processes then failed with
`no such file or directory`.

The gap: `WorktreeCustodian._bound_processes` only sees processes this
orchestrator **registered** as leases (`registry.active()`, matched on the
lease's recorded `cwd`). The six test runners were nobody's lease. Nothing in
the removal path ever asked the operating system whether anything was still
running out of the checkout.

## The rule

One check, at every zero-write gate the removal passes through:

> Refuse (defer) removal when any **running process's executable path or
> current working directory is inside the worktree path**.

Implementation (`src/hermes_orchestrator/worktrees.py`):

- `processes_using_checkout(path, candidates)` (worktrees.py:3102) —
  `(pid, command)` for every candidate whose `executable` or `cwd` resolves
  inside `path`. The comparison is `Path.is_relative_to` on **resolved path
  components**, never a string prefix, so `…-INFRA-38` beside `…-INFRA-388`
  is never mistaken for it (pinned by
  `test_reclaim_ignores_a_sibling_checkout_with_a_common_path_prefix`).
  `candidates` is typed `Sequence[ProcessCandidate]` and read by plain
  attribute access: a renamed field must raise, never quietly yield "nothing
  is using this checkout", which is the fail-OPEN direction this gate exists
  to close. The CHECKING process's own pid is excluded — "stop those
  processes or wait for them to exit" is not an action a process can take
  against itself — and only that pid: the custodian's git subprocesses are
  synchronous children that have already exited by the time the check runs
  (`_SubprocessGitEvidenceRunner.run`), so no wider ancestor rule is needed.
- `_default_process_candidates()` (worktrees.py:3072) — reuses the psutil scan
  `process_identity.default_processes()` this codebase already performs for
  seat identity. Its `ProcessCandidate` already carries `pid`, `argv`, `cwd`
  and `executable`, so there is **no new dependency, no `lsof`, no extra
  subprocess**. `WorktreeCustodian(..., processes=…)` injects a fake.
- `WorktreeCustodian._batch_process_scan()` (worktrees.py:4136) — ONE process
  listing for a whole sweep, threaded into every lease's check. Scanning per
  lease made a 50-lease sweep walk the process table 50 times: measured 4.5 s,
  against 0.9 s for one shared scan. The strict path takes one listing for its
  VALIDATE pass and a FRESH one for the RE-VALIDATE pass inside the reserved
  window, because that pass exists precisely to catch what changed.
- `WorktreeCustodian._checkout_in_use(path, candidates)` (worktrees.py:4167) — returns the
  DEFER message or `None`. It **never raises into the cleanup**: a process
  listing that fails at all defers, because "nothing is using it" was not
  proven. The message names the pids and their truncated commands (first five,
  then `and N more`) and always ends with the clearing action
  `LIVE_PROCESS_CLEARING_ACTION` (worktrees.py:3076) = *"stop those processes or
  wait for them to exit, then rerun the cleanup (`LIVE_PROCESS_LISTING_COMMAND`),
  which re-lists whatever still holds the checkout"* — and, when the pids are
  known, *"-- for these pids that is `kill <pid ...>`"* (worktrees.py:4211-4220).
  See the correction round below.

Wired in at four points. Each is reached before any write **by the custodian
method it guards**; that is not the same as "before any write on the path that
led there". The two automatic callers —
`reviews._settle_development_lane` (reviews.py:12305) and
`linear_reconcile._release_leases` (linear_reconcile.py:718) — run
`custodian.checkpoint(...)` and `custodian.verify_remote(...)` first, so a
deferred attempt on those paths has already written a checkpoint and run a
`git fetch` before the gate refuses. The cost is bounded (`checkpoint` is a
documented no-op on a clean tree already at its recorded checkpoint), and
`reclaim_completed`'s own early gate is exactly what avoids it on the sweep
path:

| Call site | Behaviour |
| --- | --- |
| `WorktreeCustodian.reclaim` (worktrees.py:3815) | raises `CleanupBlocked` with the pid-naming message, before `claim_cleanup` — zero writes. This is what `reclaim_completed` and the CLI go through. |
| `WorktreeCustodian._validate_target` (worktrees.py:3417) | returns the sanitized typed reason `live_process`, joining `dirty` / `head_moved` / `process_active` / … in the strict path's `lease_id:reason` grammar, before the atomic RESERVE — zero writes, whole set refused. |
| `WorktreeCustodian._resume_cleanup` (worktrees.py:3986) | same gate on the crash-recovery path, inside the `try` that releases the claim, so a defer leaves the lease exactly as it found it. |
| `WorktreeCustodian.reclaim_completed` (worktrees.py:3328) | the legacy sweep skips the lease with reason `live_process` — the SAME name the strict path refuses on, so no surface calls this condition anything else — and the detail names the pids, **before** it checkpoints, so one busy checkout costs no write and never stops the other leases in the sweep. |

`_converge_removed` is deliberately **not** gated: the checkout is already
gone, so there is nothing left to protect.

A worktree nothing is using is removed exactly as before — same git commands
in the same order, same durable records (pinned by
`test_reclaim_removes_exactly_as_before_when_nothing_uses_the_checkout`).

## What is NOT detected

Deliberately, to keep the check cheap and simple:

- **A process whose `executable` or `cwd` psutil cannot read** (permissions,
  a zombie, a race with exit). Those fields come back `None` and the process
  is not counted. It is honest "cannot tell" for that one process, not a
  guess — but it is also not a defer.
- **A process merely holding an open file or directory handle inside the
  checkout** without its executable or cwd being there: an editor with a file
  open, a build tool with a cached path, a shell with the worktree on `$PATH`.
  Catching those needs `lsof -a -d cwd +D <path>` or equivalent, which is slow
  enough to matter on a per-cleanup path and was not built.
- **A process on another machine** sharing the filesystem.
- **`git worktree remove`'s own safety** is unchanged; this is an additional
  gate in front of it, not a replacement.

The incident class — an interpreter, a script or a working directory living
inside the checkout — is fully covered, and that is what actually broke.

## A live seat resident in its own worktree now defers automatic cleanup

This is the single biggest behavioural change, and it is intended: a Builder
or lead seat launched with its cwd inside its issue worktree is a live process
using the checkout, so `reviews._settle_development_lane` and
`linear_reconcile._release_leases` now defer that lease's cleanup for as long
as the seat lives. Before this change `reclaim` consulted no unregistered
process at all (`_bound_processes` is wired only into the strict path's
`_validate_target`). Removing a live seat's own checkout out from under it is
exactly the incident class, so deferring is the right outcome — but the
deferral is externally caused and will not clear by itself, and today nothing
durable names it: both automatic callers catch the `CleanupBlocked`, print
"lease left active" to stderr, and leave the lease `active`. Only the sweep
path returns the reason to a caller (`skipped` carries
`{"reason": "live_process", "detail": …}`).

Where that deferral record belongs is INFRA-386: `origin/feature/infra-386`
already has `defer_cleanup(...)` and `record_retention(...)` keyed by a typed
`Obligation` reason, and `live_process:<pid>` is one more of those. It is
deliberately NOT built here.

## Interaction with INFRA-385 and INFRA-386

Neither is on main. Both touch this same area and are expected to conflict
textually with this change:

- **INFRA-386** (`origin/feature/infra-386`, automatic reclaim) adds an
  **obligations list** consulted before removal. `_checkout_in_use` is shaped
  to slot into it unchanged: it is a pure, side-effect-free
  `path -> str | None`, so it becomes one more obligation entry returning its
  own message, and the three explicit call sites collapse into that list. The
  conflict will be in `reclaim` / `_validate_target` / `_resume_cleanup`,
  resolved by moving the three calls into the obligations list and keeping the
  helper and its tests as they are.
- **INFRA-385** (`origin/feature/infra-385`, configurable worktree root +
  journaled relocation) changes where worktrees live and moves owned paths.
  `processes_using_checkout` resolves both sides before comparing, so a
  relocated root needs no change here; a relocation **in flight** is a
  different question and belongs to 385's own journal, not to this check.

This change depends on neither and was built against main (39904b53).

## Recommendation (not built)

The real root cause is that a **shared test interpreter lived inside a
disposable issue worktree**. Issue worktrees are, by design, reclaimed the
moment their issue is done; anything long-lived that points into one is a
dangling reference waiting to happen.

Recommend that shared test interpreters live in the stable runtime checkout —
`/Users/<operator>/hermes-orchestrator/.venv` — and that issue worktrees either
share it or create a throwaway venv whose only users are that worktree's own
processes. This check is the safety net, not the fix: it turns a silent
breakage into a typed defer with a clearing command, but a worktree with six
external processes anchored into it should not exist in the first place.

## Correction round — retroactive-first-run audit (2026-09-21)

Audit: `artifacts/agent-orchestration/retroactive-first-run-audit.md`. It classes this
lane **SAFE** — the added work is a DEFER, never a removal; it is re-evaluated every
sweep, so it clears itself when the processes exit; and its live measurement (602
processes, 53 active leases) found **3 leases newly deferred**, each with a genuinely
live agent session in that checkout, i.e. the intended case. Verified; nothing to fix
there.

### the MINOR: finding → change → test

**Finding.** The `cwd` half of the rule means one abandoned interactive shell sitting in
a worktree defers that lease indefinitely, and there was no override — the message said
"stop those processes" but named no command an agent could run. The operator rule is that
every fail-closed state has a *clearing command an agent can run*.

**Change (no check added, no check removed, no flag).**

| what | file:line |
| --- | --- |
| `LIVE_PROCESS_LISTING_COMMAND` — the EXISTING command that re-lists whatever holds the checkout and retries: `hermes-orchestrator hermes-command --json '{"intent": "request_cleanup", "project_key": "<project>"}'` | `worktrees.py:3060-3069` |
| `LIVE_PROCESS_CLEARING_ACTION` now names that command, so every refusal this check raises carries it — including the "cannot list running processes" one, which has no pids | `worktrees.py:3071-3080` |
| the pid-bearing refusal ends with the concrete `kill <pid ...>` for exactly the pids it just named (the shown ones, matching the `and N more` truncation) | `worktrees.py:4211-4220` |

That command is real, and the test proves it rather than asserting a string:
`hermes-command` is an argparse subcommand taking `--json` (`cli.py:_parser`), the payload
validates as `hermes_tools.RequestCleanupCommand` (`hermes_tools.py:113-116`), whose only
field besides the intent is `project_key` — so nothing has to be guessed — and the handler
(`cli.py:9178-9189`) runs `custodian.reclaim_completed`, which reports this same message
in its `skipped[].detail`. So the named command genuinely RE-LISTS the pids.

**Tests** (both seen failing first — `2 failed, 178 deselected`):
`tests/test_worktrees.py::test_a_deferred_cleanup_names_the_kill_and_the_rerun_command`
(two cwd-only processes: both pids, `` `kill 77 78` ``, the listing command, and still zero
writes / lease untouched) and `::test_the_named_cleanup_rerun_command_is_real` (argparse +
command model + the sweep's `skipped` detail). The incident test
(`::test_reclaim_defers_while_a_process_executes_the_checkout_interpreter`, an interpreter
INSIDE the checkout) and the other six live-process tests are unchanged and green.

### why not narrow to executables — REJECTED, with a measurement

The audit suggested narrowing the rule to executables inside the checkout, on the
reasoning that the incident was an interpreter. Measured on this host instead
(read-only `psutil` scan through the candidate's own `process_identity.default_processes`,
comparing `_resolved(executable)` and `_resolved(cwd)` against each live worktree root):

| checkout | executable inside | cwd inside only |
| --- | --- | --- |
| `hermes-orchestrator-issue-INFRA-416` | **0** | 4 (`/bin/zsh -c source …/shell-snapshots/…`, a python@3.13 framework interpreter, `tail -3`, a second python) |
| `hermes-orchestrator-issue-INFRA-432` | **0** | 2 (agent shell, `tail`) |
| `hermes-orchestrator-live` | **0** | 8 (cmux shell, a `claude --resume`, node, …) |

Zero, everywhere — and the reason was **misread** here. See "Correction 4f3c7412" below:
that zero is not evidence that no process executes a worktree interpreter, it is the bug.
Every worktree venv's `bin/python` is a SYMLINK to the Homebrew framework interpreter, and
`psutil.exe()` reports the RESOLVED target, so a process running `<worktree>/.venv/bin/python`
counts as "executable inside" **never**, on any checkout, whatever it is doing. The
measurement above could only ever have printed zeros.

~~These worktrees have no venv of their own~~ — **false, and corrected**: at the time this
table was measured `/Users/<operator>/hermes-orchestrator-issue-INFRA-379/.venv/bin/python`
and INFRA-382's both existed, as symlinks to
`/opt/homebrew/opt/python@3.13/bin/python3.13`, on active leases. The standing instruction
to run tests with the runtime checkout's interpreter
(`/Users/<operator>/hermes-orchestrator/.venv/bin/python` with `PYTHONPATH=src`, cwd inside
the worktree) is real, but it is an instruction, not a property of the host — and the
runtime checkout's own `.venv` is itself the exact shape the incident was about, so a
worktree venv has **not** gone away and the incident's shape still occurs here.

What survives of the conclusion: an executables-only rule is still not sufficient (a
`cwd`-only holder is the same class of harm, interpreter vs sources vanishing mid-run), so
the narrowing stays rejected. What does not survive: "the executable half costs nothing and
catches nothing today". It catches the incident itself, once it stops resolving the symlink.

### why not an override flag

Not needed once the state is clearable, and there is nowhere honest to put one: the sweep
runs from the daemon maintenance tick with no operator input, and the only operator-facing
entry is `hermes-command request_cleanup`, whose command model takes a project key and
nothing else (`extra="forbid"`). Adding `--ignore-live-process <pid>` would mean a new
field on that model, a new custodian parameter threaded through four call sites, and a way
to remove a checkout out from under a process someone has decided to ignore. `kill <pid>`
is already the honest action, it is now printed verbatim, and the only case where it is
the *wrong* action — a process that would be unharmed by the removal — cannot be told
apart from a working test runner by anything `ProcessCandidate` carries.

### still not done

* `process_identity.default_processes` failing host-wide still defers every cleanup (the
  audit's second MINOR). That is the right fail-closed direction and the message names the
  exception; it is left as is, and it now names the rerun command too.
* The pid listing is truncated at five, and the `kill` line names exactly those five, so a
  checkout with more than five users needs a second round. Deliberate: the message stays
  short and the re-listing command is right there.

## Correction 4f3c7412 (2026-09-22) — two packets

Merged `origin/main` (f4b115d6) into the lane first; no textual conflict with the 386 lane
forecast above, because INFRA-386 is still unmerged. Both packets are pure additions to the
same zero-write gate.

### Packet 1 (Critical) — a symlinked venv python is detected from any cwd

**Finding.** The gate read only `psutil` `exe()` and `cwd()` and resolved both. Every
worktree venv's `bin/python` is a symlink, so a process executing
`<worktree>/.venv/bin/python` from a cwd OUTSIDE the worktree reported the Homebrew
framework binary as its executable and was **not** detected — the incident's own shape.
Reproduced with the Reviewer's `repro_venv_miss.sh` against this lane before the fix:

```
venv python, cwd=/tmp      : detected = False | executable seen = /opt/homebrew/.../Python.app/Contents/MacOS/Python
venv python, cwd=checkout  : detected = True
_resolved(<checkout>/.venv/bin/python) inside checkout = False
```

**The detection signal chosen, and why not the prescribed one.** The correction asked for
`cmdline()[0]` (argv[0], unresolved). Measured on this host, **argv[0] is not unresolved
here**: a macOS framework CPython re-execs itself into
`Python.framework/.../Python.app/Contents/MacOS/Python` and **rewrites its own argv**, so
`cmdline()[0]` reports the framework binary exactly like `exe()` does. `memory_maps()` is
the other suggested fallback and psutil 7.2.2 does not implement it on macOS at all
(`AttributeError`). Both prescribed mechanisms fail on this platform.

What does survive the re-exec is the environment variable CPython sets **for** the re-exec:

| signal | cost | what it catches |
| --- | --- | --- |
| `argv[0]`, when absolute (`ProcessCandidate.argv`, already scanned) | free — already in the record | any binary launched through a path inside the checkout on a platform with no re-exec; a non-python symlink under the checkout |
| `venv_launcher` = `__PYVENV_LAUNCHER__` or `VIRTUAL_ENV`, read from `psutil.Process.environ()` for **python-looking processes only** (`process_identity.py`) | **measured: 715 live processes scanned in 35 ms; 10 of them python-looking; environment reads for those 10 = <1 ms.** Reading every process's environment instead costs 14 ms | the incident: `<checkout>/.venv/bin/python` run from anywhere |

`VIRTUAL_ENV` is only set by an activated venv and was `None` for a directly-invoked
`.venv/bin/python`; `__PYVENV_LAUNCHER__` carried the exact unresolved path in every probe.
Only that ONE value is kept on the record — never the rest of the environment, which is a
secret-bearing mapping with no business in a scanned row.

Both new locations are compared through `_resolved_container()`: everything **above** the
last component is resolved (so `/tmp` → `/private/tmp`, `/var` → `/private/var` and a
relocated worktree root all still match), and the last component is left as written (so the
venv symlink is not followed out of the checkout). A relative `argv[0]` is ignored: it
resolves against the process's own cwd, which the cwd half already covers.

**Tests** (both seen failing first, `2 failed, 5 passed`):
`tests/test_worktrees.py::test_a_real_symlinked_venv_python_is_detected_from_an_outside_cwd`
spawns a REAL child through a REAL `<tmp checkout>/.venv/bin/python -> sys.executable`
symlink with `cwd` outside the checkout, asserts the link genuinely resolves out of the
checkout, runs the REAL `_default_process_candidates()` scan, and asserts detection — with a
sibling sleeper on the same interpreter by its own path as the control, so "detected" cannot
degenerate into "is a python". It synchronises on one byte of the child's stdout (no sleep
loop, no `pgrep`) and kills and reaps both by their explicit pids.
`::test_reclaim_defers_on_a_symlinked_checkout_interpreter_seen_resolved` is the same shape
at the `reclaim` entry point with a fake whose `executable` AND `argv[0]` are both the
resolved framework binary. The candidate's old `TEST_RUNNER` fake (a non-symlink executable
under the checkout) is **kept alongside** — it is still a real shape, it was only not the
one that occurs here.

Re-run of `repro_venv_miss.sh` against this lane after the fix:

```
venv python, cwd=/tmp      : detected = True
venv python, cwd=checkout  : detected = True
```

### Packet 2 (Important) — a refusal never offers `kill` for a registered seat

**Finding.** The pid-bearing refusal printed `kill <every pid>`. Against the live process
table for `hermes-orchestrator-live` that was `kill 819 872 1143 1380 44023`, where 1143 is
the live lead (`claude --resume`) and 1380 its sidecar. Telling an agent to kill the
harness's own seat is not a clearing command.

**Seat-holder rendering.** `_checkout_in_use` now splits the holders it names:

* `SeatHolder(seat, release)` — what a bound pid IS, and the supported way to clear it.
* `WorktreeCustodian._seat_holders()` builds `pid -> SeatHolder` from two read-only
  surfaces. (1) The process-lease registry the custodian **already** holds:
  `_bound_processes` reads the same `registry.active()` rows by cwd, this reads them by pid
  — no new query, no new dependency. (2) An injected `SeatBindingsPort`; production wires
  `channel_registration_seats(database)`, which reads `channel_registrations` where
  `state = 'active'`. That table is the one place this codebase records a seat **by pid**:
  `seat_pid` is the role-owning `claude` root and `peer_pid` the sidecar that registered for
  it (migration 0072) — i.e. exactly pids 1143 and 1380 from the evidence. Wired at both
  construction sites (`runtime.py`, `remote/serve.py`); the custodian itself stays
  database-free.
* The release paths printed are **verified against argparse**, not guessed
  (`::test_the_named_seat_release_commands_are_real`):
  `hermes-orchestrator rotate-lead --cell <cell_id>` for a lead/Builder seat;
  `hermes-orchestrator reviewer-seat rotate --project <p> --session <s>
  --expected-generation <n>` when the cell id carries `reviewer_seat_cell_id`'s prefix; and
  for a registered **process lease**, the claimed stop path plus
  `hermes-orchestrator reconcile` to expire the row once the process has exited (the same
  wording `worktree_relocation.py` already uses). **There is no `worktree-release` /
  `lease-release` / `process-lease` subcommand** — it was searched for and does not exist,
  so none is printed. `worktree-relocate` exists but moves a checkout; it does not release
  a lease, so it is not offered as one.
* `kill` is printed **only** for the holders no binding claims. Two degenerate cases are
  named rather than faked: when every named holder is a registered seat the message says so
  and prints no `kill` at all; when the seat bindings cannot be read the message says that
  and withholds `kill`, because "cannot classify" must not become "safe to kill". Both still
  carry `LIVE_PROCESS_LISTING_COMMAND`, so the state stays clearable either way.

Before/after on the evidence's own shape (lead 1143, sidecar 1380, stray shell 872):

```
old: ... -- for these pids that is `kill 872 1143 1380`
new: ... -- pid 1143 is the registered seat of cell 'ao-lead' session 's-1': rotate that
         seat (`hermes-orchestrator rotate-lead --cell ao-lead`) rather than killing it
     -- pid 1380 is the registered sidecar of cell 'ao-lead' session 's-1': ...
     -- for the unregistered pids that is `kill 872`
```

Cost: `_seat_holders()` runs **only after** the gate has already found a holder — the
`if not users: return None` early exit is untouched — so an ordinary sweep over idle leases
issues no extra query at all, and a deferred lease issues one `registry.active()` read plus
one `channel_registrations` read.

### Review contract

* **Pure read gate.** `processes_using_checkout`, `_resolved_container`,
  `_unresolved_locations`, `_seat_holders` and `channel_registration_seats` only read: a
  psutil scan, one `psutil.Process.environ()` per python-looking process, one
  `registry.active()` call and one `SELECT` against `channel_registrations`. No table is
  written, no lease state changes, no file is touched.
* **A refusal writes nothing.** Every live-process refusal still happens before
  `claim_cleanup` / the atomic RESERVE / the sweep's checkpoint, exactly as the table above
  records. The three refusal tests added here assert the whole zero-write property, not just
  the text: `fake_git.commands` unchanged, the checkout still in `fake_git.worktree_paths`,
  and the lease still `checkpointed`.
* **Cases tested.** A real symlinked venv python from an outside cwd (real processes, real
  scan) and its non-checkout control; the same shape as a fake whose `executable` and
  `argv[0]` are both the resolved framework binary; a registered seat pid and its sidecar
  named as seats and excluded from `kill` while an unregistered shell is not; a registered
  process-lease pid named as its lease; every-holder-is-a-seat (no `kill` printed); the seat
  lookup failing (no `kill` printed); the printed release commands checked against argparse
  and the reader run against a real `channel_registrations` table. The pre-existing seven
  live-process tests are unchanged and green.

### Caveats

* `__PYVENV_LAUNCHER__` is a macOS framework-build variable. On Linux there is no re-exec and
  `argv[0]` is already the unresolved path, which is why both signals are kept; a Linux venv
  python with an activated environment also sets `VIRTUAL_ENV`. A python launched through a
  bare `python` on `$PATH` with neither variable set and a cwd outside the checkout is still
  not detected.
* `psutil.Process.environ()` returns `AccessDenied` for another user's processes; that is
  honest "cannot tell" for that one process, in the same non-deferring direction the
  unreadable-`exe`/`cwd` case already had.
* A seat whose pid the harness bound but which has **no** active `channel_registrations` row
  and no process lease is still classified as unregistered and offered to `kill`. There is no
  single pid → role lookup in this codebase (an interim Reviewer seat records no pid at all;
  `seat_workspace_authorities` can only be read once the cell and session are already known),
  so the two surfaces wired here are the complete set that answer the question by pid today.
