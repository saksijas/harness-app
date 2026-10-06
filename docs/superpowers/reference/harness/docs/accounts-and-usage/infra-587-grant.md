# INFRA-587: named account credentials and `grant`

This follows the design the operator approved on the Linear issue
(2026-09-27 18:09Z), which replaces plan D1/D2. Each `accounts.yaml`
account has one long-lived `claude setup-token` token. It is stored once,
in the Keychain. A grant records which account a seat launches with.
From the seat's next launch, `CLAUDE_CODE_OAUTH_TOKEN` is set in that
seat's `claude` process environment. The grant never touches seat
folders, stored logins or the running process.

## Runbook

1. **Enrol each account once.** For each alias in
   `config/accounts.yaml`, run `claude setup-token` while logged in as
   that account. It prints a banner around the token. Then run:

   ```
   hermes-orchestrator credential enroll --account ALIAS
   ```

   and paste the token at its prompt, then press Enter and Ctrl-D. The
   prompt turns echo off and reads everything up to Ctrl-D, not one
   line, so no pasted line is left over for the shell. Piping works the
   same way (`claude setup-token | hermes-orchestrator credential enroll
   --account ALIAS`). Enrol strips ANSI escape codes from what it reads,
   and then accepts exactly one `sk-ant-oatNN-...` token anywhere in the
   text, so the whole banner may be pasted or piped.

   `credential enroll` reads the token from the prompt or stdin only. A
   token given as an argument is refused with exit 2, and it is neither
   stored nor echoed. That covers a positional token, an unknown option
   (`--token=<TOK>`, `-x<TOK>`) and a value glued to a flag
   (`--json=<TOK>`): the parser's own usage error would have echoed
   each, so `credential` and every `credential` subcommand print one
   fixed message instead. That includes `credential <TOK>` with no
   subcommand, which argparse would have echoed as an invalid choice. An unknown `--account` value is refused
   `destination_unknown_alias` without echoing it either. The shape
   check makes no network call. These refusals each
   write nothing:
   - `destination_unknown_alias`: the alias is not in `accounts.yaml`.
   - `malformed_token`: the text holds zero tokens or more than one, or
     its one token is followed by a hard line break and a further
     token-shaped fragment (a token wrapped at the terminal width). A
     wrapped token is refused, never stored cut short.

   Enrolling the token the Keychain already holds for that alias is a
   replay. Enrol reads the stored value to decide this, answers
   `replay: true`, and writes neither the Keychain nor the journal.
   Enrolling a different token for the same alias replaces the stored
   value (`replaced: true`).

   To check what is enrolled:

   ```
   hermes-orchestrator credential list [--json]
   ```

   It prints each alias, whether it is enrolled (the Keychain item
   exists; the probe never reads the value) and `enrolled_at`. It never
   prints a secret.

2. **Grant.**

   ```
   hermes-orchestrator grant --project P \
       (--cell CELL | --role builder|harness|reviewer) --account ALIAS [--json]
   ```

   The command records the grant and restarts nothing. The receipt says
   `effective_at: next_launch` and names, in `next_launch_via`, the
   launch that picks the grant up:
   - builder or harness, `--role`, with a live cell for the role:
     `relaunch` is `hermes-orchestrator rotate-lead --cell CELL`. Any
     later restart, restore or cell replacement also launches with the
     grant. A role grant follows the role onto whatever cell holds it
     next.
   - builder or harness, `--role`, with no live cell: the grant is still
     recorded, because it is keyed by `(project, role)` and not by a
     cell. `relaunch` is `null`. The next cell that holds the role
     (`start-lane`, a cell replacement) launches with it.
   - builder or harness, `--cell`: `relaunch` is the same `rotate-lead`
     command. A later restart or restore of THIS cell launches with the
     grant. A cell replacement does NOT, because the replacement cell
     gets a new id, which the grant does not name. Grant `--role`
     instead if the grant should survive a replacement.
   - reviewer: `relaunch` is `null`. No command replaces a live
     Reviewer (`start-lane --lane review` answers `seat_alive`). Once
     its session ends, `start-lane --project P --lane review` or the
     daemon's review-lane maintenance tick relaunches it with the grant.

   **Scope.** A cell grant always beats a role grant for that cell,
   whichever was recorded first or last. Lookup checks the cell grant
   first and falls back to the role grant only when there is none. A
   role grant that a cell grant overrides answers
   `shadowed_by_cell_grant: <alias>`.

3. **Relaunch at the natural handoff.** Run the `relaunch` command when
   the seat would hand off anyway. Do not force a restart just for the
   grant.

   To see what is granted and whether each seat is on it yet:

   ```
   hermes-orchestrator grant list --project P [--json]
   ```

   Each grant lists the cells it applies to, with a status and, unless
   the status is `effective`, a `clear`. All four read the cell's newest
   managed launch (by row order, never by timestamp), checked in this
   order:
   - `credential_missing` / `credential_unreadable`: a wrapper for this
     grant refused THAT launch because the account's Keychain item is
     gone or could not be read (see "Refused launches" below). The
     refusal is keyed to the launch id the wrapper names in its own
     argv (`--launch`), never to a row position. The seater allocates
     that id before it creates the workspace and records its row under
     it, so a pane that refuses before the row exists is still that
     launch's. `restart-stalled-lead`, `adopt-hooks` and the restore
     paths add a row only after a verified respawn, so their wrapper
     names the row they relaunch; that row may still carry the previous
     seat's pid, or the previous grant's wrapper when the grant changed
     since. A refusing wrapper never starts claude, so the refusal wins
     over both. Clear: `hermes-orchestrator credential enroll --account
     ALIAS` (paste the token at the prompt), then the `relaunch`
     command.
   - `pending_relaunch`: that launch does not carry the wrapper naming
     this grant's event id. Clear: the `relaunch` command.
   - `effective`: that launch carries the wrapper, no refusal is
     recorded for it, AND its seat is proven running: the launch row has
     a `seat_pid`, which the channel hub records when the launched seat
     registers (`restart-stalled-lead` and `adopt-hooks` record a
     verified pid directly). A seat whose wrapper refused never
     registers, so a seater launch can never read as `effective`, even
     when the refusal record was lost. One residual: a relaunch that
     records no row of its own (above) is judged on the row it
     relaunched, so if its refusal record is lost that row's old pid
     reads `effective` until the next launch.
   - `unverified`: the launch carries the wrapper, but its seat has not
     registered and no refusal is recorded for it. That is a seat still
     starting, or a refusal whose record was lost. Clear: wait for the
     seat to register (`board` shows it), or read the seat's pane; if it
     says `seat not started`, follow the clear it names, then the
     `relaunch` command.

   Status is decided by the grant's identity (its journal event id),
   never by comparing timestamps. A superseded grant's event id never
   becomes current again. `board` and `explain` show the same status per
   seat. They show the granted account on a seat only while its status
   is `effective`. Before that, the seat line keeps the seat's
   stored-login account and adds `[grant ALIAS pending relaunch]` (or
   the failure status).

4. **Later, not in this change:** retire the seats' stored logins and the
   credential copy path (`account-switch`). Deleting `account-switch`
   is not part of this change. The rest of the deferrals are listed
   under "Deferred" below.

## `grant` receipt and refusals

`--json` prints one line with no credential and no fingerprint. It holds
`ok`, `effective_at`, `replay`, `scope`, `cell_id`, `role`,
`account_alias`, `previous_account_alias`, `granted_at`, `relaunch`,
`next_launch_via`, `detail` and, when set, `shadowed_by_cell_grant`.

Exit status is 0 when the grant is recorded or is a replay, and 1 on a
refusal. It is 2 on a usage error or when `accounts.yaml` is invalid.
The usage errors are: `grant list` given `--cell`, `--role` or
`--account`; neither or both of `--cell` and `--role`; `--account`
missing.

The following refusals each write zero rows (`origin: "grant"`,
`effective_at: null`):

- `unknown_project`: `--project` is not a configured project. This is
  checked first, because a role grant needs no live cell, so no cell
  row proves the project exists.
- `cell_not_found`:
  - `--cell` names no live cell (`starting`, `active`,
    `handoff_required` or `paused`) with that id in the project;
  - for the reviewer, no `reviewer-seat:P` seat has ever been seated.
- `destination_unknown_alias`: `--account` is not an `accounts.yaml`
  alias. A seat alias is not an account.
- `credential_not_enrolled`: the account has no enrolled token. Run
  step 1 first.

**Replay.** Granting a scope (a cell, or a project role) the account it
already has writes nothing and answers `replay: true`. Granting another
account records a new row, and the newest row per scope wins. The
previous-grant read and the append run in one `BEGIN IMMEDIATE`
transaction, so two identical concurrent grants write one row.

**There is no revoke.** Once a scope is granted it stays granted. Its
account can be changed, but it cannot be removed. As a result:
- a cell grant shadows the role grant for that cell for as long as the
  cell lives;
- a granted cell's `grant list` entry stays until the cell is no longer
  live.

Whether to add a revoke is an operator decision, raised separately.

**`account-switch` on a granted cell** refuses `cell_has_grant` with
zero writes, whichever account is granted. A switch already open when
the grant was recorded may still finish through `account-switch resume`,
which does not check the grant. The response watchdog checks the grant before it intends
a switch. A granted cell at its usage limit therefore records one
`capacity_wait` per backoff and no `switch_intended` row. The wait
clears when:
- the usage limit resets; or
- the operator grants a different account
  (`grant --project P --cell CELL --account OTHER`, or `--role`) and
  then runs `rotate-lead --cell CELL`.

Granting again does not end the wait on its own. The seat stays on the
old account until it relaunches, and `account-switch` still refuses
while any grant is in force.

## Where things are recorded

A search for an existing record came before any new storage. The
candidates were:
- `worker_bindings` and `project_cells`, which describe the running
  process or cell and are rewritten at rotation;
- `account_alias.bound`, the store-identity binding written by the
  account switch;
- `seat_stores`;
- the journal.

No new table is needed, and no other subsystem's columns are reused.
Both records are journal events, following the append-only
`EventStore` pattern:

- `account_credential.enrolled`, keyed by alias: `{alias,
  credential_version, replaced}`. `credential_version` is `sha256[:16]`
  of the token, the same non-reversible marker rule as
  `account_switch._credential_version`. It never appears in command
  output.
- `account_grant.recorded`: `{project_key, cell_id, role,
  account_alias, target, previous_account_alias}`.
  - A `--cell` grant is keyed by cell (`aggregate_type project_cell`).
  - A `--role` grant is keyed by `project_role` / `P:ROLE` and has
    `cell_id: null`.
  - A cell's effective grant is its own cell grant, else the grant for
    its role. The `development` lane maps to builder, `harness` to
    harness, and `reviewer-seat:P` to reviewer.

The token itself lives only in the macOS Keychain, as the
generic-password item `service=harness-account-oauth`,
`account=<alias>`:
- it is written through `security -i` on stdin (`Keychain.replace`,
  `add-generic-password -U`), never through argv;
- the service is outside the `harness-mcp-` prefix, so
  `mcp-keychain-exec` cannot be pointed at it.

**Usage-limit observations on a granted seat.** A granted seat runs as
the granted account. When the response watchdog sees a usage-limit
banner in a granted seat, it records the provider-limit observation
against the granted account's alias, not against the cell's slot
profile. The grant is read on the same connection as the observation
write. An ungranted seat's observation is still recorded against its
seat profile, as before. So the capacity data holds a granted cell's
limit under the account the grant names, and the slot profile's own
stored login is not marked limited. These observation rows are keyed
by the `accounts.yaml` alias, which is the same alias namespace that
the account-switch capacity reads use.

## How the token reaches the seat and its children

**What already existed.** Every managed launch goes through
`cmux_surfaces._activate_lead_seat`, which calls
`port.create_workspace(command=..., env=...)`. It is reached from:
- `CmuxLeadSeater._launch`, used by start-lane, the daemon and
  rotate-lead;
- the reconciler's restart recovery.

The cmux adapter passes each env entry as `--env K=V` on the `cmux` CLI
argv, where `ps` can see it. The same env is stored in
`managed_launches.env`. Part of it becomes the `env K=V` prefix of the
stored resume command that `restart-stalled-lead` and `restore-channel`
resend. So putting the token in the launch env or in the command string
would leak it into argv, the database and the pane command.

**What this change does.** A granted cell's command starts with a
closed, code-owned wrapper (`cmux.seat_credential_prefix`):

```
<runtime python> -I -m hermes_orchestrator --repo-root R --state-dir S \
    seat-credential-exec --cell CELL --grant GRANT_EVENT_ID \
    --launch LAUNCH_ID -- claude ...
```

That is exactly 16 tokens before the wrapped command. `-I` (isolated
mode) is required by the parser: without it the pane's working
directory, `PYTHONPATH` and the user site directory come before the
runtime's own package, so a `hermes_orchestrator` directory in the
project checkout could stand in for the wrapper and receive the token.
`-I` changes only what the interpreter imports; the exec'd command
still gets the caller's environment, `PYTHONPATH` included.
`<runtime python>` is the interpreter of the runtime that composed the
launch (`sys.executable`). `--grant` is the grant's journal event id. It
is an identity, not a secret. `grant list` uses it to tell which grant
a launch carried, and it keys the failure record. The credential is
always the one for the grant that is current at exec time. `--launch`
is the `managed_launches` id of the launch attempt the wrapper runs
for, also an identity: the seater pre-allocates it and records its row
under it; a relaunch that records no row before its respawn names the
cell's newest row (the one it relaunches), or `none` when there is no
row.

At exec time `seat-credential-exec` does four things:
1. reads the cell's current grant from `state.db`, read-only;
2. reads that account's token from the Keychain through a pipe;
3. removes any inherited `CLAUDE_CODE_OAUTH_TOKEN`;
4. `execvpe`s the wrapped `claude` (or this state dir's `claude-launch`
   route wrapper) with the token in that child's environment.

It follows the same pattern as `mcp-keychain-exec` (INFRA-511). It
execs only a `claude` launch:
- `claude` itself;
- an absolute path to a file named `claude`;
- this state dir's exact `claude-launch --route` wrapper.

When the grant or the credential cannot be read, it fails closed with
exit 78 and one stderr line that holds no value. A seat is never
started on some other account.

**Environment contract.** The wrapper runs the runtime's interpreter
directly (`python -I -m hermes_orchestrator`). It does not go through the
stable `bin/hermes-orchestrator` launcher, whose `export PATH=...` and
`uv run` (which sets `VIRTUAL_ENV`) would change the seat's
environment. The exec'd command gets exactly the caller's environment,
with two changes:
- any inherited `CLAUDE_CODE_OAUTH_TOKEN` is removed;
- the granted token is added as `CLAUDE_CODE_OAUTH_TOKEN`.

Nothing else is added, removed or rewritten: `PATH`, `HOME`, the
`HERMES_*` and `CMUX_*` entries, and `VIRTUAL_ENV` (only if the caller
already had it) all pass through unchanged. There is one interpreter
exception. When the caller sets no locale at all (no `LC_ALL`,
`LC_CTYPE` or `LANG`), CPython's PEP 538 locale coercion adds
`LC_CTYPE=C.UTF-8` to the environment at interpreter start-up. This
only happens when the caller has no locale set.
`seat-credential-exec` is exempt from the runtime activation precheck,
so the wrapper never re-execs through the stable launcher.

**Refused launches.** When the Keychain read fails, the wrapper records
one `lead.launch_failed` control operation before it exits 78. This is
the same kind the seater's launch-failure recorder already uses.
- It is keyed by `(cell, grant event id, launch id)`, the three ids the
  wrapper's own argv names (`--cell`, `--grant`, `--launch`); the
  wrapper never looks up which row is newest. A repeat of the same
  refused launch writes nothing new. A later launch, even a resume of
  the same session, has a new launch id, so the old refusal no longer
  applies to it once the operator has re-enrolled.
- It waits the resolved database busy timeout
  (`HARNESS_DB_BUSY_TIMEOUT_MS`, 30 s by default), like every other
  production writer. If the record is still lost, a seater launch reads
  `unverified`, never `effective`; a relaunch that records no row of
  its own reads its relaunched row's status (the residual above).
- It carries `credential_status`: `credential_missing` when the item is
  gone, and `credential_unreadable` for any other read failure.
- It carries the `clear`.

`grant list`, `board` and `explain` read it back as that launch's
status, and the pane line names the same clear. A failure to read the
grant itself, which means the database cannot be read, is not
recorded, because the record would go to that same database. The pane
line is then the only trace.

**With a provider route.** `claude-launch` runs its admission probe
(`claude auth status --json`) with `CLAUDE_CODE_OAUTH_TOKEN` removed
from the probe's environment. With the token present, the client
reports `authMethod: oauth_token` and the route would refuse
`not_subscription_auth`. The exec'd `claude` keeps the token.

**The wrapper grammar is closed.** `cmux.parse_seat_credential_prefix`
is the one parser. `managed_claude_argv`, `lead_restart`,
`seat_workspaces` and `restore-channel` all use it.
- A wrapper whose `seat-credential-exec` sits at the launcher position
  is not a wrapper.
- `restore-channel` refuses a stored wrapper that names another state
  dir or cell. It then replaces that wrapper with a freshly composed one
  for the cell's current grant, using this runtime's interpreter. A
  restored seat therefore carries the grant that is in force now, not
  the one recorded with the old command.
- `restart-stalled-lead` and `adopt-hooks` also replace a stored
  wrapper for the same state dir and cell with a freshly composed one
  (`cmux.apply_seat_credential`), and refuse one for another state dir
  or cell.

A recorded command from before the grant has no wrapper. For a granted
cell, `restart-stalled-lead`, `adopt-hooks` and `restore-channel` add
the wrapper right after the `env` prefix. They refuse
`grant_pending_relaunch` and start nothing when that cannot be done
safely:
- the grant cannot be read;
- a different wrapper is already there;
- the result does not parse.

Clear the refusal with `rotate-lead --cell CELL`. When the reconciler's
restart recovery cannot read the grant, it records the seat as lost,
the same way it records any other launch failure, and creates no
workspace.

## Caveats

- The token is in the `claude` process's environment. Anything running
  as the same user can read it with `ps eww`/`procfs`-style inspection.
  Every child the seat starts inherits it: Bash tools, subagents and
  MCP servers. That is what `CLAUDE_CODE_OAUTH_TOKEN` means. The
  `claude-launch` route wrapper keeps it for the exec'd `claude` and
  removes it only from its own admission probe. Whether the seat's
  children should inherit it is an operator decision, raised
  separately.
- The seater's auth probe and the route's admission probe both run
  without the token. A granted seat is therefore still admitted on its
  stored login (`claude.ai` under the profile directory). Until the
  stored logins are retired (step 4), a granted seat needs its stored
  login to be admitted, even though it then runs on the granted token.
- The token shape check was written from the documented `sk-ant-oatNN-`
  prefix and was not checked against a live token. It has no override.
  The banner handling was written from the 2.1.283 bundle's banner text
  and was not run against a live `claude setup-token`.
- The runtime that composes the launch must have `seat-credential-exec`.
  Launches are composed by the runtime that runs them, so this holds for
  a deployed runtime. A stored wrapper that an older runtime would read
  back fails its argument parse with exit 2 (`--grant` is required, and
  a runtime from before this change has no such subcommand). Wrappers
  in the older 9-token form, without `--grant`, no longer parse as
  wrappers. None were ever deployed.
- A refusal names the newest launch row at the moment it is recorded.
  If the wrapper refuses before the seater has recorded that launch's
  row (the row is written after the workspace is created), the refusal
  names the previous launch, and the new launch reads `unverified`
  rather than `credential_missing`. The pane line still names the
  clear, and the status is never `effective`.
- `effective` depends on the seat's channel registration. A granted
  seat that runs but never registers on the channel reads `unverified`.
- `restore-channel` records no managed launch. After a restore alone,
  the status reads `pending_relaunch` until the next managed launch.
- The wrapper (about 200 characters, depending on the interpreter, repo
  and state paths) counts against the existing managed resume-command
  length bound. The bound was not widened. A granted launch whose
  composed command would exceed it gets a typed refusal, and nothing
  launches.

## Deferred

The approved design names these parts. They are not delivered here, and
each will be a follow-up:
- **The usage census reading grants.** The census should read `grant
  list --json` instead of inferring accounts from seat folders. The
  census is operator tooling outside this repo.
- **Retiring the idle-account refresh probes.** They stay until the
  stored logins are retired (step 4).
- **Headroom known before an agent hits a wall.** This is INFRA-586.
- **Known limits to check before rollout.** Remote Control and `/usage`
  have not been checked against a token-authenticated seat.
- **Automatic re-grant at a usage limit.** A granted cell at its limit
  waits (see `account-switch` above). It is not moved to another
  account.
- **A revoke** (`grant --account none`). This is an operator decision.
- **A stable interpreter path for the wrapper.** The wrapper embeds
  `<runtime python>`, which is `<state>/runtimes/<sha>/.venv/bin/python`.
  That is a commit-specific path, the shape INFRA-204 keeps out of
  persisted commands. `rotate-lead`, `restart-stalled-lead`,
  `adopt-hooks`, `restore-channel` and the reconciler all re-compose the
  wrapper for the current runtime. Only a verbatim replay of a stored
  command after its runtime is pruned (INFRA-585) fails. That replay exits
  127 before the wrapper runs, so no failure row is written. If the
  replay also records no new launch row, `grant list` keeps showing the
  previous launch's status until the next re-composed launch. The fix
  is an activation-maintained stable interpreter
  pointer. Activation keeps only `runtimes/ACTIVE` and the `uv run`
  bootstrap today, and packet 1 removed that path.

## Also in this change

- **Client version 2.1.283.** `TRANSCRIPT_PROOF_CLIENT_VERSIONS` admits
  2.1.283. Its bundle has the same 30000 ms keychain read cache and
  1000 ms failure back-off as 2.1.282.
  - Why it is here: the seats this change grants run 2.1.283.
  - Without it, a seat on that client fails the transcript-proof
    admission before a grant could take effect, so the relaunch in step
    3 could not be proven.
  - The change is one set entry with its bundle reading, and it touches
    nothing else.
- **The binding record.** The one `account_alias.bound` writer adds
  three descriptive fields: `account_alias`, `cell_id` and
  `session_id`. `account_bindings.latest_bindings` reads them. Older
  rows still parse and have their account derived. `board` prints a
  `Bindings:` line and `explain` adds `binding=`.
  - Why it is here: the grant's rollout needs one view of which account
    each seat actually runs on today (its stored login) next to what it
    is granted.
  - Without that view, `pending_relaunch` cannot be checked against the
    seat's real account, and the operator cannot see which seats still
    depend on a stored login before step 4 retires them.
  - The `Bindings:` line shows the grant and its status next to the
    stored-login binding. It will shrink to the grant alone when the
    stored logins go.

## INFRA-608: a manual `/login` is adopted as the seat's grant

The usage census (`usage-census`) reads each seat's stored login. When a
seat that runs a live cell holding a grant is found logged in as another
account since its baseline, the harness rewrites the grant to that
account (`source: manual_login`, `credential_source: seat_login`),
journals `seat_login.adopted`, and raises a Coordinator notice.

- **Scope.** A seat with no live cell holding a grant is never adopted.
- **Not a manual login.** An unfinished account switch on the seat, a
  switch-journaled binding since the baseline, or a refresh grant shared
  with this seat (`grant_shared`) is reported `not_adoptable` and never
  adopted.
- **Enrollment.** The adopted grant runs tokenless only in the seat it
  was adopted from. If the account is not enrolled, the notice and
  `status` say so; a rotation to another seat refuses `credential_missing`
  until `credential enroll --account <alias>` is run.
- **Back to a token grant.** `grant --account <alias>` on an adopted
  grant converts it (it is not a replay).
