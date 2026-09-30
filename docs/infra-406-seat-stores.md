# INFRA-406: seat-private credential stores

The durable half of INFRA-406, in its simplified form: **every slot
launches from `<seat_root>/<alias>`, whose credential is an access-only
copy of that alias's stored login, refreshed by one idempotent
maintenance step; nothing else changes.**

Built here (slice A + S1): the layout (`profiles.SeatStoreLayout`,
`config/seats.yaml`), the seed (`seat_store.SeatStoreSeed`), the derived
launch registry (`profiles.registry_for_launch` /
`profiles.load_launch_profiles`), the launch-boundary seed (which also
installs the Harness hooks), the maintenance step, the `seat-store
reseed` repair command, the two-directory live-process proof, and the
operator's own shell functions pointed at the stored logins. Still to
come: the real-Keychain acceptance tests (S2) and the duplicate-identity
notice (S3).

## The model in plain terms

Claude Code reads one Keychain item per launch directory; the item's name
is derived from the directory path. Until now a seat launched from the
account's own directory, so the account's **stored login** and the seat's
**in-use credential** were one object: a switch, a mirror refresh or a
`/login` typed into a live pane all rewrote the account's login.

With the model enabled there are two separate things:

- **Stored login** - the account's Keychain item (with its refresh grant)
  and `.claude.json`, in the account's own directory. Written only by a
  deliberate native login there. The runtime **reads** it.
- **Seat-private store** - `<seat_root>/<slot alias>` (default
  `~/.claude-seats/max-a`), one per pool slot, with its own Keychain item.
  This is what a seat launches from. It is **disposable**: it is filled
  from the stored login at every launch and on an interval, and anything
  wrong with it is fixed by filling it again.

The seat key is the **slot alias** (the pool leases one alias to one seat
at a time), not the cell.

A seat-private directory is **not a new kind of store**. It is simply the
directory that `config/profiles.yaml`'s slot is registered at once the
layout is applied, so INFRA-388's two kinds still describe everything: the
stored login is `canonical` and refuses every runtime write, the seat's
own directory is `seat` and is writable.

## How one directory becomes the launch directory

`profiles.load_launch_profiles(config/profiles.yaml)` reads
`profiles.yaml` and, beside it, the optional `seats.yaml`, and answers
three things: `slots` (the `profiles.yaml` registry, unchanged - this is
where a stored login is read from), `layout`, and `registry` - the
registry every composition is given, in which each slot's `config_dir` is
its seat-private directory and `legacy_config_dir` is the directory it
used before.

That single substitution is the whole launch wiring. The seater, restart
recovery, the profile probe and bootstrap, the hook installer,
`account_switch._config_dir`/`_store_kind`, provider routes, the
dashboard and the transcript globs all resolve a profile directory
through that registry, so none of them needed an edit.

Where a seat **launches** is resolved at use time, not once at
composition. A managed launch execs `claude-launch --route <alias>`,
which re-reads `config/seats.yaml` for itself, so the daemon reads it at
the same moment: `RegistryProfileDirectory` and `seat_store.launch_seeder`
both take a callable and `runtime.open_runtime` passes one
(`use_time_launch_profiles`). A `seats.yaml` written while the daemon
runs therefore takes effect at the NEXT launch, already seeded and
hooked at the launch boundary.

One launch resolves that layout **once**. The launch boundary resolves
the directory and hands it to the seed, which seeds exactly that
directory instead of resolving one of its own, and the seed answers the
directory the launch must use; if the two reads disagree the launch
keeps the `profiles.yaml` directory, which is logged in and hooked
today. A half-written `seats.yaml` is not a disagreement at all:
`load_launch_profiles` answers a disabled layout plus a
`seats_config_invalid` finding rather than raising, and
`use_time_launch_profiles` keeps the last value that resolved for that
call.

`ProfileBootstrap` takes the same callable, so the folder-trust entry
is written into the directory the seat is about to launch from - both
of them, since the seed may still answer the legacy directory: the
private directory (only when `SeatStoreLayout.is_private` holds, so
never through a symlinked `<seat_root>/<alias>`) and the slot's
`profiles.yaml` directory. The
profile probe's **eligibility** is NOT resolved at use time: it runs
against the layout composed at daemon start. That is why the enabling
procedure below ends at the daemon, not at the next launch.

The seed's answer is one rule (`SeedResult.launches_private`): the
private directory only when the seed answered `seeded` or
`login_present` and the hooks were not refused; for every other outcome,
and for any exception, the slot's `profiles.yaml` directory.

Two places know about both directories:

- `seat_capacity.prove_seat_root` accepts **either** of an alias's
  directories, because a seat that is already running is never restarted
  to move it. Every other axis of the proof (trusted executable, durable
  managed launch, pid, cwd, scrubbed env, `--model`) is unchanged.
- `seat_store.SeatStoreSeed` reads the stored login from `slots` and
  writes only the seat-private directory.

## Enable, disable, roll back

- Enable, in a quiet window: **stop the daemon**, copy
  `config/seats.example.yaml` to `config/seats.yaml`, run
  `hermes-orchestrator seat-store reseed --alias X` for each alias,
  re-run `claude-shell-init` (so the operator's own `claude` resolves
  the stored login), then start the daemon. That is the supported
  procedure. Writing the file while the daemon runs is tolerated only as
  far as it is tested: the next daemon-composed launch of a slot is
  seeded, hooked and folder-trusted before it starts; eligibility for
  the private directories follows at the next daemon start.
- Disable / roll back: delete `config/seats.yaml` (or set
  `enabled: false`). An absent file is the legacy layout exactly as
  before: `SeatStoreLayout.enabled` is false, `launch_dir(alias)` is the
  `profiles.yaml` directory, the composed registry IS the `profiles.yaml`
  registry, and `seed` does nothing.
- Either change applies at each seat's next launch. Nothing restarts a
  running seat, nothing moves a credential, and there is no schema change
  to migrate or revert in either direction.

`stored_logins` says where stored logins live: `accounts` (the shipped
default, the alias's `config/accounts.yaml` canonical directory - where
the INFRA-406 interim moved them) or `profiles` (the alias's
`profiles.yaml` directory, the `~/.claude-max-<x>` layout - use this
while `config/accounts.yaml` is not populated). Nothing is hard-coded.

With `accounts`, an alias `config/accounts.yaml` does not register has
no stored login to copy. It is named once in a non-gating
`seat_stores.config_finding` (`seats_stored_login_unresolved`) and keeps
launching from its `profiles.yaml` directory - never from a private
directory nothing can seed.

## The operator's own `claude`

`claude-shell-init`'s generated `claude` / `claude-<alias>` functions
forward to the same `claude-launch --route` wrapper a managed seat uses.
With the layout enabled they pass `--stored-login`, so an interactive
pane runs in the alias's **stored-login** directory, never in the
private directory the managed seat of that alias is running in. That
matters twice: two Claude processes never share one config directory,
and a `/login` typed there refreshes the stored login (the clearing
step for an expired one) instead of pinning that seat to whatever
identity was chosen. Re-run `claude-shell-init` after enabling or
rolling back; with no `config/seats.yaml` the rendered snippet is
byte-identical to what it has always been.

## What a seed does

`await SeatStoreSeed.seed(slot_alias, account_alias, now=...)` - run
best-effort at the managed launch boundary
(`cmux_surfaces._activate_lead_seat`), for every slot on the maintenance
tick (`cli._seat_store_seed_tick`, default every 5 minutes), and by hand
through `seat-store reseed`:

1. Read the seat's own store. **If it already holds a complete
   credential** - a refresh grant, i.e. a human ran `/login` in that pane
   - the seed answers `login_present` and writes nothing at all. A manual
   login is honored and never reverted. `--replace-login` is the one way
   to overwrite it.
2. Read the account's stored login through the store port (read only).
3. Ensure the seat directory (`0700`) and its contents:
   - `.claude.json` - a **private regular file, never a link**. First
     seed: the account's document narrowed to an **allow-list** of
     exactly the keys a seat needs - `hasCompletedOnboarding`, `theme`,
     `bypassPermissionsModeAccepted` (so the seat starts without
     first-run prompts) and `oauthAccount` (INFRA-388's passive identity
     reads need it). An allow-list, not a deny-list: `.claude.json` also
     carries `mcpServers[*].env`, `customApiKeyResponses` and
     `primaryApiKey`, none of which are a seat's business, and a key the
     client adds later is never copied by default. `projects` is **not**
     copied either: `projects[<dir>]` holds the per-project
     `mcpServers` (with `env`), `allowedTools` and prompt `history` -
     the same shapes one level down. The one entry a seat needs there,
     `hasTrustDialogAccepted` for the managed repo paths, is written by
     `ProfileBootstrap` against the directory the seat launches from. Re-seed for the same
     account: the seat's own file is left untouched. Re-seed for another
     account: the seat's file is kept, `oauthAccount` becomes that
     account's and the seat's usage cache is dropped.
   - `projects`, `plugins`, `skills` - **symlinks** to the slot's existing
     directories, so `--resume`, auto-memory and transcripts keep working.
     If the slot has no such directory the seat gets a private empty one;
     the seed never creates anything inside an account directory.
   - `settings.json` - the **Harness hooks** (the composite Stop
     callback, the PreToolUse subagent gate, the resume gate, the
     cmux-equivalent bindings), installed through
     `SeatStoreSeed(settings_installer=...)` by the existing
     `hook_install.HookInstaller` with the same command set
     `hooks-install` writes (`hook_install.managed_hook_commands`).
     Idempotent, and installed BEFORE the launch that reads it -- without
     this a seat that moved to a private directory came up with no Stop
     hook and no subagent gate at all. It is a no-op while no stable
     launcher is deployed; `hooks-install` names that refusal.

   Before any of this the seed re-checks that `<seat_root>/<alias>`
   **resolves to itself** (`SeatStoreLayout.is_private`, realpath-based).
   A symlink there - most dangerously one pointing into an account
   directory - refuses `seat_dir_not_private` with zero writes anywhere.
4. Write an **access-only** mirror into the seat's store item, unless it
   already holds exactly that mirror. A refresh grant is never copied, so
   nothing a seat does can rotate or invalidate a stored login.
5. Append one `seat_store.seeded` event (aggregate `seat_store:<slot>`):
   slot alias, account alias, `credential_grant_version` (the INFRA-388
   `_grant_version` digest), `mirror_version`, `expires_at`,
   `store_written`, `dir_changed`. No token, grant, email or account id.

Replay: when the store, the directory and the slot's newest event already
match `(slot, account, grant version)`, a seed writes nothing at all and
returns `replay=True`. A crash at any point is repaired by the next seed
(directory, then store, then the missing event). Two seeds racing for one
slot both write the same mirror; the last one wins harmlessly.

## States, and the one command that clears each

| State | Where it is visible | Clearing command |
| --- | --- | --- |
| Seat store stale, foreign, half-made, or a previous tenant's mirror | nowhere: the next seed (launch, or within 5 minutes) repairs it | wait, or `hermes-orchestrator seat-store reseed --alias X` |
| `account_login_missing` - the account was never logged in | `account-switch audit-stores`; the seat comes up on the login screen and the watchdog's `login_expired` path reports it | log that account in natively on its own directory; the next seed fills the seat |
| The stored login's access token expired | same | `account-switch verify-account --kind canonical --alias X` (one bounded native turn in that directory, which refreshes it) |
| `seat_root_overlaps_account_dir` | the `seat_stores.config_finding` event and one stderr line; `seat-store reseed` prints it | fix `seat_root` in `config/seats.yaml`, or delete the file |
| `seats_config_invalid` - the file does not load | same | fix `config/seats.yaml` (see `config/seats.example.yaml`), or delete it |
| `seats_stored_login_unresolved` - `stored_logins: accounts` and `config/accounts.yaml` does not register that alias | one `seat_stores.config_finding` naming the alias, once; the alias keeps its `profiles.yaml` directory | add the alias to `config/accounts.yaml`, or set `stored_logins: profiles` |
| `seat_dir_not_private` - `<seat_root>/<alias>` is a symlink, or leaves the seat root | the seed result, and one `seat_stores.seed_finding` from the tick | remove that path, then `seat-store reseed --alias X` |
| A launch falls back to the `profiles.yaml` directory (the seed answered anything but `seeded`/`login_present` with hooks, or raised) | **only the daemon-composed launch falls back.** The `claude-launch --route X` wrapper used by the rehome/restore path resolves the layout itself and knows only `stored_login_unresolved`, so for an alias in `account_login_missing` or `settings_not_installed` a restored pane comes up on the PRIVATE directory: on the login screen, or with no Stop hook and no subagent gate (`hooks-verify --profile X` names it) | clear the alias's own row above (native login in its stored-login directory, or `deploy-install`), then `seat-store reseed --alias X`; the next ordinary launch of that alias is private and healthy |
| `seats_config_invalid` left in place forever | running private seats keep running and new launches keep the last layout that loaded, but the maintenance step reads the file itself, sees a disabled layout and stops refreshing those seats' access-only mirrors; they report not-logged-in when the copied token expires | fix `config/seats.yaml`, or delete it (the next launches return to the `profiles.yaml` directories) |
| A human `/login` left a complete credential in a seat directory | the seed answers `login_present`; `seat-store reseed` prints what to do | nothing - it is honored. To hand the slot back: `seat-store reseed --alias X --replace-login` |
| `settings_not_installed` - no stable launcher is deployed, so there is no hook command to bind and the seat directory gets no `settings.json` | one `seat_stores.seed_finding` per alias, once; that alias keeps launching from its `profiles.yaml` directory | `hermes-orchestrator deploy-install` (renders the launcher), then `hooks-install`; the next seed installs and the finding clears |
| `seat_predates_settings` - a `settings.json` rewrite (a changed command table, or a `hooks-install` run with a different `--repo-root` than the daemon's) landed under an already running seat | `hook_adoption` reports it for that seat | `hermes-orchestrator adopt-hooks` (operator-invoked; nothing restarts the seat). An UNCHANGED document is never rewritten, so an idempotent re-seed cannot cause this |

A per-alias seed refusal that **persists** is reported once, not per
tick: one `seat_stores.seed_finding` event plus one stderr line when an
alias starts refusing and one when it recovers
(`cli._journal_seat_store_seed_results`).

**Neither configuration finding gates anything.** An unusable
`config/seats.yaml` leaves every seat launching from its `profiles.yaml`
directory - the previous, working behaviour - so there is nothing to
refuse. A seed refusal never refuses a launch either: that launch uses
the slot's `profiles.yaml` directory, exactly as it does today.

## Migration

- **Running seats are untouched.** Their process env is fixed at launch,
  their directory keeps its credential, and the live-process proof accepts
  that directory. No restart, no switch, no credential move.
- **Moving happens by itself** at each slot's next natural boundary -
  rotation, restart recovery, start-lane, a restored workspace. That
  launch resolves the seat-private directory, which the launch boundary
  and the 5-minute step have already seeded, so the pane comes up logged
  in.
- **Completion is observable with no new code**: `account-switch
  audit-stores` lists the stores; when every `kind: seat` row is an
  access-only mirror with a recent expiry, no seat is on a legacy
  directory any more.
- After a rollback that **deletes** the file, a seat still running on a
  seat-private directory keeps running, but the proof no longer knows
  about that directory, so its capacity observations (and the
  supplementary pid association) pause until it relaunches. A missing
  proof is not a dead-seat signal: nothing kills, relaunches or
  duplicates that seat, and its registration's own `seat_pid` evidence
  is unaffected. It resolves itself at the next natural boundary.

## Deliberately not built (and why)

- **A `managed_launches.config_dir` column and a migration.** The launch
  directory is derivable from `(alias, layout)`. Only the live-process
  proof ever needed the old value, and it takes two directories instead.
  No new rows, columns or migrations at all.
- **A third `StoreKind` (`seat_private`).** The private directory IS the
  registered seat directory; INFRA-388's `canonical`/`seat` still cover
  every case, including the write guard.
- **New refusal families** (`seat_not_private`, `destination_not_account`,
  `seat_login_unenrolled`). They guard states the layout makes
  unreachable.
- **A watchdog change.** The watchdog already passes no
  `destination_kind`, and a seat alias already resolves through the
  registry, so a switch writes the seat-private directory by construction.
- **Renewal fan-out and an `adopt_back` flag.** The idempotent re-seed IS
  the fan-out: the next seed copies whatever the stored login now holds.
  `credential_renewal.py` is unchanged.
- **Changes inside `account_switch.py`.** Once seats are access-only
  mirrors, an account switch is exactly "seed this slot from that
  account", and the ~2000 lines of adoption/preserve/rollback machinery
  become deletable. Rewriting them now would be work thrown away.
- **Per-cell seat directories.** The pool already leases one alias to one
  seat at a time.

## Deliberately not guarded

- **No intent/receipt pair, no aggregate revision CAS, no lock file.** A
  seed is idempotent and every competing writer produces the same value,
  so one event after the fact is enough; the replay rule also recovers an
  event lost to a crash.
- **No read-back after the store write.** The port raises on a failed
  write; a racing seed leaves an equally valid mirror.
- **No completeness, expiry or revocation check on the stored login.** The
  one check is "has an access token". An expired or access-only stored
  login still seeds; the seat then reports not-logged-in through the
  existing watchdog path and a native login (or `verify-account`) fixes
  the account. Refusing the launch would add a state without repairing
  anything.
- **No alias-binding or account-UUID verification at seed time.** Which
  identity a stored login holds is S3's question (and it must never gate
  dispatch); the seed copies whatever the account holds.
- **No check that the seat directory is unused.** The pool already leases
  one alias to one seat.
- **No cleanup of `sessions/`, `history.jsonl`, caches** left by the
  previous tenant: none is a credential and none affects a new session.
- **No `accounts.yaml` requirement** to enable the model: set
  `stored_logins: profiles` and stored logins stay in the
  `profiles.yaml` directories. The shipped default is `accounts` because
  that is where the interim moved them; an alias the file does not
  register is a named, non-gating finding, not a refusal.

## What this does and does not protect against

**It protects against**, and only against, the failure this ticket named:
the runtime, a switch or an operator working in a seat pane can no
longer touch the account's **stored login**. The seat launches from a
different directory, so Claude Code derives a different Keychain item;
the seat's item is an access-only mirror with no refresh grant, so
nothing a seat does can rotate or invalidate the stored login; the
switch's write guard refuses both the `profiles.yaml` directory and the
canonical directory with zero writes; the seed re-checks that the seat
directory resolves to itself before its first write; and the operator's
own `claude-<alias>` runs in the stored-login directory rather than
sharing the seat's.

**It does not protect against**:

- a human who deliberately runs `/login` inside a seat pane. That login
  is honored by design and the seed never reverts it; `seat-store reseed
  --alias X --replace-login` is the inverse command.
- anything that writes a stored-login directory directly - a native
  `/login` there, or another tool. That directory is exactly as exposed
  as it was.
- **a seat refreshing itself.** A seat holds no refresh grant, so it
  lives until the copied access token expires and then reports
  not-logged-in through the existing watchdog path. The next seed copies
  whatever the stored login then holds.
- **a stored login going stale.** Nothing refreshes one automatically
  yet (`credential_renewal` has never run live). The agent-runnable fix
  is `account-switch verify-account --kind canonical --alias X`.
- a stored login that holds the **wrong identity**. Noticing duplicate
  identities is S3's job and must never gate dispatch.
- the real-Keychain property itself: that a seed and a switch leave
  every account item byte-identical is asserted here with store doubles
  only. The acceptance tests against a real isolated Keychain namespace
  are S2.
- hooks in a seat directory when **no stable launcher is deployed**: the
  seed installs nothing then, exactly as `hooks-install` refuses.
