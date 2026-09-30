# INFRA-406 durable (S1) - candidate notes

Candidate for INFRA-413 (INFRA-406 durable, slice 1)

What this branch adds on top of the merged interim
(`docs/operations/infra-406-interim-stored-logins.md`), what each failure
state's clearing command is, how to turn it on, and what S2/S3 still owe.
The model itself is `docs/infra-406-seat-stores.md`.

## The contract

One sentence: **with `config/seats.yaml` present and enabled, every slot
launches from `<seat_root>/<alias>`, whose credential is an access-only
copy of that alias's stored login, refreshed by one idempotent step;
absent that file nothing changes at all.**

| Surface | Contract |
| --- | --- |
| `profiles.load_launch_profiles(path)` | `(slots, layout, registry, finding)`. `slots` = `profiles.yaml` as written (where a stored login is read from). `registry` = what every composition is given. `finding` = a non-gating dict or `None`. `profiles.yaml` still raises when unusable; `seats.yaml` never does. |
| `profiles.registry_for_launch(slots, layout)` | The same registry with each `config_dir` replaced by `layout.launch_dir(alias)` and the original kept as `ProfileConfig.legacy_config_dir`. A disabled or refusing layout returns `slots` unchanged (identity, not a copy). |
| `seat_store.SeatStoreSeed.seed(slot, account, now=, replace_login=False)` | Idempotent. Never writes an account directory. Never overwrites a complete credential in the seat store unless `replace_login=True`. Returns a typed `SeedResult`; `ok` is true for everything but `REFUSED`. |
| `seat_store.launch_seeder(db, layout, store=, now=, settings_installer=)` | The callable the launch boundary is wired with: `(alias, config_dir) -> the directory this launch must use`. Inert on a disabled layout. `layout` may be a CALLABLE, resolved per launch: the daemon passes one so it reads `config/seats.yaml` at the same moment the `claude-launch --route` wrapper re-reads it. It seeds the `config_dir` it is GIVEN - one launch resolves the layout once. |
| `runtime.use_time_launch_profiles(profiles_path, composed)` | The daemon's use-time resolver. Re-reads on every call; a call whose read answers `seats_config_invalid` (a half-written file) keeps the last value that resolved, so an editor save cannot flip a launch. |
| `profiles.registry_for_stored_logins(slots, layout)` | The same registry with each `config_dir` replaced by `layout.account_dir(alias)`: what the OPERATOR's `claude` / `claude-<alias>` shell functions resolve (`claude-launch --stored-login`), so an ad-hoc pane never shares a directory with a managed seat. Identity on a disabled layout. |
| `hook_install.managed_hook_commands(repo_root=, state_dir=)` / `managed_settings_installer(...)` | The ONE managed hook command set, installed by `hooks-install` and by every production seed. Idempotent; installs nothing while no stable launcher is deployed. |
| `SeatStoreLayout.stored_login_unresolved` | Slot aliases whose stored login the layout cannot resolve (only with `stored_logins: accounts`). Those aliases keep their `profiles.yaml` launch directory and their seed refuses `stored_login_unresolved`. |
| `seat_capacity.prove_seat_root(..., profile_dirs=)` | The resolver may answer one directory or several; `CLAUDE_CONFIG_DIR` must equal one of them. Every other axis is unchanged. An unwired or failing resolver still refuses. |
| Events | `seat_store.seeded` (aggregate `seat_store:<slot alias>`), `seat_stores.config_finding` (aggregate `seat_stores`) and `seat_stores.seed_finding` (aggregate `seat_stores:<slot alias>`, one when an alias starts refusing and one when it recovers). All carry aliases, paths and non-reversible digests only. |
| Schema | **No migration, no new table, no new column.** |

## Every failure state and its clearing command

| State | Who sees it | Clearing command |
| --- | --- | --- |
| Seat store stale / foreign / half-made / a previous tenant's mirror | nobody has to: the next seed repairs it (launch, or within 5 minutes) | wait, or `hermes-orchestrator seat-store reseed --alias X` |
| `account_login_missing` (that account was never logged in) | `account-switch audit-stores`; the pane shows the login screen; the watchdog's `login_expired` path reports it | log that account in natively **in its own directory**; the next seed fills the seat |
| The stored login's access token expired | same | `account-switch verify-account --kind canonical --alias X` |
| `seat_root_overlaps_account_dir` | one `seat_stores.config_finding` event + one stderr line; `seat-store reseed` prints it | fix `seat_root` in `config/seats.yaml`, or delete the file |
| `seats_config_invalid` (the file does not load) | same | fix `config/seats.yaml` (`config/seats.example.yaml`), or delete it |
| `seats_stored_login_unresolved` (`stored_logins: accounts`, alias not in `config/accounts.yaml`) | one `seat_stores.config_finding` naming the alias; that alias keeps its `profiles.yaml` directory | add the alias to `config/accounts.yaml`, or set `stored_logins: profiles` |
| `seat_dir_not_private` (`<seat_root>/<alias>` is a symlink or leaves the seat root) | the seed result, and one `seat_stores.seed_finding` | remove that path, then `seat-store reseed --alias X` |
| A seed keeps refusing for any reason | one `seat_stores.seed_finding` event + one stderr line when it starts, one when it recovers - never per tick | whatever that refusal's own row above says |
| A seat directory has no `settings.json` (no Stop hook, no subagent gate) | `hooks-verify --profile X`, and one `seat_stores.seed_finding` per alias (`settings_not_installed`); that alias keeps launching from its `profiles.yaml` directory meanwhile | `deploy-install` so `<state-dir>/bin/hermes-orchestrator` exists, then `seat-store reseed --alias X` (or `hooks-install`) |
| `seat_predates_settings` - a `settings.json` rewrite landed under an already running seat (a changed hook command table, or a `hooks-install` run with a different `--repo-root` than the daemon's `settings.repo_root`) | `hook_adoption` reports it for that seat | `hermes-orchestrator adopt-hooks` (operator-invoked; nothing restarts the seat). An unchanged document is never rewritten, so an idempotent re-seed cannot cause this |
| A human `/login` left a complete credential in a seat directory | the seed answers `login_present` (honored, nothing written) | nothing; to hand the slot back: `seat-store reseed --alias X --replace-login` |
| A launch falls back to the `profiles.yaml` directory (the seed answered anything but `seeded`/`login_present` with hooks, or raised) | **only the daemon-composed launch falls back.** The `claude-launch --route X` wrapper used by the rehome/restore path resolves the layout itself and knows only `stored_login_unresolved`, so for an alias in `account_login_missing` or `settings_not_installed` a restored pane comes up on the PRIVATE directory: on the login screen, or with no Stop hook and no subagent gate (`hooks-verify --profile X` names it) | clear the alias's own row above (native login in its stored-login directory, or `deploy-install`), then `seat-store reseed --alias X`; the next ordinary launch of that alias is private and healthy |
| `seats_config_invalid` left in place forever | running private seats keep running and new launches keep the last layout that loaded, but the maintenance step reads the file itself, sees a disabled layout and stops refreshing those seats' access-only mirrors; they report not-logged-in when the copied token expires | fix `config/seats.yaml`, or delete it (the next launches return to the `profiles.yaml` directories) |
| `seat-store reseed` on a disabled layout | the command itself, exit 2 | enable `config/seats.yaml`, or ignore - there is no seat store to repair |
| A completed account switch owns the seat store | the seed answers `switched` (honored, nothing written) and journals one `seat_store.seed_skipped` | nothing; to hand the slot back to its own account: `seat-store reseed --alias X --replace-login` (a plain `reseed` answers `switched` and changes nothing) |
| `source_credential_unavailable` switching AWAY from a seat whose mirror no `seat_store.seeded` names (the interim shape, and every store the pre-correction startup pass wrote) | the `account-switch` refusal itself, which names the command | `seat-store reseed --alias X` - the seed ADOPTS an access-only store no completed switch claims and journals which account it mirrors; the maintenance tick does it by itself within `SEAT_STORE_SEED_INTERVAL_SECONDS`. `--replace-login` is the escalation for a store the seed may not adopt |
| `seed_failed` - the seat store item does not decode, or the seed raises for any other reason under the CLI | `seat-store reseed`, exit 1, one line naming the failure CLASS only | remove that seat's keychain item, then `seat-store reseed --alias X` |

Nothing in this slice refuses a launch, a dispatch or a switch. Every
configuration finding leaves the previous, working behaviour in place.

## Enabling it (operator steps)

Nothing here moves a credential, kills a seat or changes the schema. Do
it in a **quiet window**, and **stop the daemon first**: where a seat
launches and where its folder-trust entry is written are resolved at use
time, but the profile probe's eligibility is not - it describes
whichever layout the running daemon started with.

0. **Stop the daemon.**

1. **Write `config/seats.yaml`** (copy `config/seats.example.yaml`):

   ```yaml
   enabled: true
   seat_root: ~/.claude-seats        # optional, this is the default
   stored_logins: accounts           # the shipped default
   ```

   `stored_logins: accounts` reads each stored login from the canonical
   directory the interim registered in `config/accounts.yaml`. Use
   `profiles` instead while that file is not populated: with `accounts`,
   an alias it does not register is named in one non-gating
   `seat_stores.config_finding` and keeps launching from its
   `profiles.yaml` directory.

2. **`hermes-orchestrator seat-store reseed --alias X` for every alias.**
   This is verification, not a requirement: the launch boundary and the
   5-minute maintenance step both seed on their own. Running it now
   proves each account's stored login is readable BEFORE a seat depends
   on it, and it is the command whose receipt names what is wrong if one
   is not (`account_login_missing`, `stored_login_unresolved`,
   `seat_dir_not_private`). Each run also installs that directory's
   `settings.json` hooks, so `<state-dir>/bin/hermes-orchestrator` must
   exist (`deploy-install`); without it the seed installs no hooks and
   says nothing.

3. **Re-run the shell-init step** and reload your shell:
   `hermes-orchestrator claude-shell-init`. The regenerated `claude` /
   `claude-<alias>` functions pass `--stored-login`, so your own
   interactive pane runs in the alias's stored-login directory instead
   of sharing the running seat's private one - and a `/login` you type
   there refreshes the stored login rather than pinning that seat.
   (Edit your own shell profile; nothing in the Harness writes it.)

4. **Start the daemon.** It seeds every slot once (bounded by
   `runtime.STARTUP_SEED_TIMEOUT_SECONDS`; past that bound it carries on
   and the tick finishes the pass) before its first profile probe, so no
   slot is reported ineligible while waiting for a tick, and the probe
   and the trust entry describe the directories seats now launch from.
   Seats that were already running are untouched: their process
   environment was fixed at launch and the live-process proof accepts
   either directory, so nothing in between is refused; each moves at its
   own next natural boundary (rotation, restart recovery, start-lane, a
   restored workspace).

   Writing `config/seats.yaml` while the daemon runs is **tolerated
   only as far as one test proves**
   (`test_enabling_seats_mid_run_trusts_the_private_dir_before_the_launch`):
   the next daemon-composed launch of a slot goes private with its login
   mirror, its hooks AND the folder-trust entry for the lane's directory
   already in place, because the launch boundary and `ProfileBootstrap`
   both resolve the layout at use time. Nothing else is claimed: the
   probe's auth-status read and the pool keep describing the directories
   that daemon started with, and the startup seed pass did not run. The
   supported procedure is steps 0-4 as written.

5. **Watch it land:** `account-switch audit-stores` lists the stores;
   when every `kind: seat` row is an access-only mirror with a recent
   expiry, no seat is on a legacy directory any more. `seat_store.seeded`
   events show each slot's first seed, and a `seat_stores.seed_finding`
   event (plus one stderr line) appears the moment an alias starts
   refusing - once, not per tick.

6. **Roll back by deleting `config/seats.yaml`** (or `enabled: false`),
   and re-run `claude-shell-init`. New launches return to the
   `profiles.yaml` directories; seats already running private keep
   running. Nothing is killed, relaunched or duplicated, there is
   nothing to undo in the Keychain, and no schema change to revert. A
   private seat still running after a rollback stops contributing
   capacity observations (the proof no longer knows that directory)
   until it relaunches; a missing proof is not a dead-seat signal.

## What this protects against, and what it does not

It protects against the failure this ticket named, and only that one:
the runtime, a switch or an operator working in a seat pane can no
longer touch an account's **stored login**. Different directory,
therefore a different Keychain item; the seat's item is an access-only
mirror with no refresh grant; the switch refuses a write to either the
`profiles.yaml` directory or the canonical directory with zero writes;
the seed refuses before its first write if the seat directory does not
resolve to itself; and the operator's own `claude-<alias>` no longer
lands in a running seat's directory.

It does **not** protect against a deliberate `/login` inside a seat pane
(honored by design; `--replace-login` is the inverse), against anything
that writes a stored-login directory directly, or against a stored login
holding the wrong identity (S3).

Known limits to accept when enabling:

- **A seat cannot refresh itself.** It holds no refresh grant, so it
  lives until the copied access token expires and then reports
  not-logged-in through the existing watchdog path. The next seed copies
  whatever the stored login then holds.
- **Nothing refreshes a stored login automatically** yet
  (`credential_renewal` has never run live). The failure is bounded,
  visible, and has an agent-runnable fix: `account-switch
  verify-account --kind canonical --alias X`.
- **The byte-identical account-store property is asserted with doubles
  only** here. The real-Keychain acceptance tests are S2, and the
  duplicate-identity notice is S3.

## What S2 and S3 still add

- **S2 - "the switch stays inside the seat store".** A `keychain` path +
  `service_prefix` seam on `SecurityCommandCredentialStore`, and the
  ticket's required real-Keychain acceptance tests in an isolated
  namespace: seeding a seat, and switching a private seat, each leave
  every account item byte-identical (in-process sha256). No behavioural
  change to the switch; the property is already true here and is asserted
  with doubles.
- **S3 - "duplicate identity is noticed once".** A passive read of each
  stored login's `.claude.json` fingerprint, raising exactly ONE pending
  `OperatorDecisions` request keyed by the condition, in
  `NON_GATING_DECISION_CATEGORIES` (the INFRA-402 seam). It never gates
  dispatch. S1 leaves it one call line in the maintenance step.

## Second critique (delta review of `cf8969b8`): what changed

Ten findings, each closed by a test that failed first.

- **F4, the allow-list copied `projects` wholesale.** `projects[<dir>]`
  is where Claude Code keeps the per-project `mcpServers` (with `env`),
  `allowedTools`/`enabledMcpjsonServers` and the prompt `history` - the
  identical shapes the top-level allow-list exists to keep out, one
  level down. Dropped from `_COPIED_KEYS` (a deletion, not a filter).
  The only entry a seat needs there, `hasTrustDialogAccepted` for the
  managed repo paths, is `ProfileBootstrap`'s write against the
  directory the seat launches from. Two slice A assertions that expected
  `projects` in the seat document were adjusted: they asserted the
  copy, which is exactly what this finding removes.

- **F1, the startup seed pass could stall composition.**
  `_run_to_completion` ended in a bare `join()` while `daemon.lock` was
  held, so a wedged Keychain cost up to two 30 s reads per slot before
  the first tick, silently. One constant now bounds the WAIT
  (`runtime.STARTUP_SEED_TIMEOUT_SECONDS`, 60 s for the whole pass); the
  thread is already a daemon thread and every step is idempotent, so the
  tick finishes what is left. One stderr line when the bound is hit, and
  the pass spends the tick's budget (`cli._last_seat_store_seed_at`) so
  the first tick does not re-read every item seconds later.

- **F3 + F2, one launch now uses ONE layout resolution.** The launch
  boundary resolved the directory for the env and the seeder resolved it
  again; an editor save landing between the two split one launch across
  two directories. The seed is now GIVEN the `config_dir` the caller
  resolved and answers the directory the launch must use, and that one
  directory is what the env, the settings hash and the recorded launch
  all describe. A resolution that disagrees falls back to the
  `profiles.yaml` directory, which is logged in and hooked today. The
  comment claiming an unreadable `seats.yaml` "falls back to the
  composed value" was false - `load_launch_profiles` catches its own
  errors and ANSWERS a disabled layout plus a `seats_config_invalid`
  finding - so `use_time_launch_profiles` keeps the last value that
  resolved for such a call instead, and the finding stays non-gating.
  Use-time resolution was deliberately NOT extended to `ProfilePool`
  or the probe (`ProfileBootstrap` followed in the final critique, A-5,
  below): those are readiness facts, and the
  honest fix is the procedure above (quiet window -> stop the daemon ->
  write `config/seats.yaml` -> `seat-store reseed --alias X` per alias
  -> re-run the shell-init step -> start the daemon). The "no restart" /
  "the wrapper and the daemon can never disagree" claims are deleted.

- **The route wrapper's third read is left alone, deliberately.**
  `provider_routes.launch_env` sets `CLAUDE_CONFIG_DIR` from the route,
  as a pure function of the route name and the base environment. Having
  it honour an inherited `CLAUDE_CONFIG_DIR` would make every pane that
  inherits a seat's environment - including the operator's own `claude`
  / `claude-<alias>` functions, which forward to the same wrapper -
  launch in that seat's private directory, which is precisely the
  confusion `--stored-login` was added to remove. The wrapper also
  cannot tell a managed launch from any other: `managed_route_prefix_
  length` is checked by the daemon against the command it composed, and
  nothing in the validated grammar marks one. So the wrapper keeps
  resolving the route, and the daemon's two reads are now one.

- **F5, a private seat is never launched hookless or logged out.** The
  settings installer ran only on the fully seeded path, so exactly the
  seats a human had logged in (`login_present`) came up with no Stop
  hook and no subagent gate; it now runs whenever a private directory is
  about to be launched ("zero writes" means zero CREDENTIAL writes).
  And `account_login_missing` left the slot launching private anyway -
  an empty, hookless, logged-out directory - where
  `stored_login_unresolved` already fell back; it behaves the same way
  now, plus the existing non-gating finding.

- **F6, a deployment with no stable launcher says so.** The installer
  answers whether it installed anything; when it cannot, that alias
  keeps its `profiles.yaml` directory for the launch (parity with today)
  and `settings_not_installed` rides the existing per-alias seed-finding
  dedupe - one event and one stderr line when it starts, one when it
  clears. No new refusal.

- **F7, documented.** A `settings.json` rewrite under a running seat
  (a changed hook command table, or a `hooks-install` run with a
  different `--repo-root` than the daemon's) makes `hook_adoption`
  report `seat_predates_settings`; the clearing command is the existing
  operator-invoked `adopt-hooks`. The installer already skips
  content-identical writes, so an idempotent re-seed cannot cause it -
  now frozen by a test asserting the same bytes, mtime and inode across
  repeated installs.

- **F9 / F10, frozen.** `claude-launch --stored-login` cannot be part of
  a managed route (the validated grammar refuses it), and the REAL
  composition with no injected store double and no `config/seats.yaml`
  reads no credential, runs no subprocess, starts no seed thread, writes
  no file and journals no event.

- **F8 (the double symlink check) and Q7 (the unresolved alias stays a
  registered seat) were confirmed as correct; no change.**

## Final critique (delta review of `84059ee8`): what changed

- **A-1, the launch directory is decided once.** Only some refusal sites
  named a fallback, so a symlinked `<seat_root>/<alias>`
  (`seat_dir_not_private`), a second-read `stored_login_unresolved` or
  overlap refusal, and any exception inside the seed still launched from
  the private path - hookless and logged out. `SeedResult.
  fallback_config_dir` and its four assignments are deleted;
  `seat_store.launch_seeder` keeps the private directory only when the
  seed answered `seeded` or `login_present` AND `settings_installed is
  not False` (`SeedResult.launches_private`), and answers
  `SeatStoreLayout.legacy_dir(alias)` for every other outcome and any
  exception. Tests at the seater entry point: the env, the recorded
  launch and `prove_seat_root` all name the legacy directory with zero
  writes behind the symlink; the healthy case still launches private.
- **A-5, folder trust follows the launch.** `ProfileBootstrap` takes the
  same callable `RegistryProfileDirectory` takes, and the daemon passes
  its use-time resolver, so trust is written into the directory the seat
  is about to launch from. A plain registry behaves exactly as before.
  What mid-run enabling is claimed to do is exactly what the test named
  in step 4 proves.
- **A-2 / A-7, stated in the failure table:** the legacy fallback exists
  only in the daemon-composed launch (the route wrapper still resolves
  private), and an invalid `seats.yaml` left in place stops the mirror
  refresh of running private seats.
- **A-6, two seeds of one alias in one process cannot collide:**
  `_ensure_shared`'s temporary link name carries the thread id.
- **A-4, frozen:** a `settings.json` the operator reformatted and added
  to is not rewritten by a managed install (same bytes, same inode).
- **Closed since (G1), no bootstrap write through a symlinked seat
  directory.** The auth probe runs `ProfileBootstrap` BEFORE the seed's
  privacy check, so a symlinked `<seat_root>/<alias>` used to receive
  `.claude.json` through the link, inside an account directory.
  `ProfileBootstrap` now takes the layout (plain or callable, like the
  registry; both compositions pass it) and writes the seat directory
  only when `SeatStoreLayout.is_private` - the realpath predicate the
  seed itself uses, no second rule - says it is private. No layout given
  = not proven private = nothing written there. Test
  (`test_bootstrap_never_writes_through_a_symlinked_seat_dir`, through
  `open_runtime` and the composed seater): the account directory's file
  listing and bytes are unchanged after the start-up pass and after the
  launch, and the legacy directory - where A-1 sends that launch -
  carries the trust entry before the launch.
- **Closed since (G2), folder trust on a legacy fallback.** The launch
  seeder decides private-or-legacy AFTER the bootstrap has run, and the
  bootstrap wrote trust only into the private directory, so a lane path
  added after enabling met the folder-trust dialog whenever the launch
  fell back (login missing, no stable launcher, unhealthy seed) - a seat
  registered alive and silently dead. The bootstrap now establishes its
  keys in BOTH directories the alias may launch from, the same pair
  `RegistryProfileDirectory.launch_dirs` answers (`config_dir` plus
  `legacy_config_dir`), minus any seat directory that fails G1's rule;
  `ensure` answers true only when every one it wrote to is satisfied.
  The legacy directory is the slot's own `profiles.yaml` directory - the
  one the bootstrap has always written - and an entry already present is
  no write at all; beside a private directory it is written only when it
  already exists, never created as a second directory. With the layout absent a profile carries no
  `legacy_config_dir`, so it is one directory and the same bytes as
  before
  (`test_bootstrap_without_seats_yaml_writes_one_dir_byte_identically`).
  Test for the gap:
  `test_a_legacy_fallback_launch_finds_its_folder_trust` (alias in
  `account_login_missing`, the legacy document carries the lane cwd's
  trust entry before the launch).
- **Deliberately kept:** the bootstrap still creates a PRIVATE seat
  directory that does not exist yet, as it did before this round. The
  A-5 case depends on it: enabling seats mid-run, the bootstrap runs
  before the launch-boundary seed, and a seed that finds no seat
  document writes one from `_COPIED_KEYS`, which has no `projects` - so
  leaving creation to the seed would launch that seat with no trust
  entry
  (`test_enabling_seats_mid_run_trusts_the_private_dir_before_the_launch`
  fails). A path that does not exist resolves to itself, so
  it passes the same realpath predicate; a dangling link does not.
- **Critique of `b735db2a` (S3):** a private seat directory the
  bootstrap creates, and a `<seat_root>` it creates, are made with the
  seed's own `mkdir(mode=0o700)` lines
  (`test_bootstrap_creates_private_seat_dirs_owner_only`, which failed
  first at `S_IMODE(<seat_root>) == 0o700` with 0o755); the
  layout-absent write is unchanged
  (`test_bootstrap_without_seats_yaml_writes_one_dir_byte_identically`
  still passes, and `_ensure_dir`'s default branch is untouched).
- **Critique of `b735db2a` (S1):** `ensure` answers false for an alias
  `profiles.yaml` no longer names, instead of raising out of the auth
  probe (`test_bootstrap_answers_false_for_an_alias_removed_mid_run`,
  which failed first with `ValueError: unknown profile alias: max-a`).
- **Critique of `476a15d8` (both MINORs, one change):** `mkdir(mode=)`
  applies only to a directory the call CREATES and is masked by the
  umask besides, so the delta above bought nothing on the machine it was
  written for -- `<seat_root>` and the seat directory were already 0755,
  and `<seat_root>` was tightened by nobody (the seed chmods only the
  seat directory). `ProfileBootstrap._ensure_private_dir`
  (`profiles.py:2274`) now runs BEFORE the document is read, so the
  steady state (every managed key already satisfied, nothing to write)
  still repairs the modes, and chmods each of the two directories to
  0700 with the seed's own shape -- only when this user owns it, never
  through a symlink, and never raising: a chmod that fails leaves the
  keys landing as before rather than turning a loose mode into a
  bootstrap that can never complete. The parent is tightened between the
  two mkdirs, which also clears the second MINOR: a umask carrying owner
  bits used to leave a fresh `<seat_root>` at 0000, after which every
  later `ensure` and `seed` failed on it with no clearing command at
  all. Tests, each failed first:
  `test_bootstrap_tightens_seat_dirs_that_already_exist_at_0755`
  (0o755 -> `assert 493 == 448`),
  `test_bootstrap_repairs_a_seat_root_a_pathological_umask_made_0000`
  (`ensure` returned False), and
  `test_bootstrap_never_chmods_through_a_symlinked_seat_dir` as the
  guard that the link and the account directory behind it are untouched.

## Test-double regression owned by this lane (correction `3875c832`)

- Adding `layout=` to the real `ProfileBootstrap(...)` construction in
  `cli.py:6226` (`_open_rotation_collaborators`) broke the two
  `_FakeBootstrap` doubles in `tests/test_cli.py`, which accepted only
  `(registry, *, repo_paths)`:
  `test_open_rotation_collaborators_composes_bootstrap_with_managed_repo_paths`
  and
  `test_open_rotation_collaborators_agrees_bootstrap_and_seat_paths_on_lead_worktree`
  both died with `TypeError: _FakeBootstrap.__init__() got an unexpected
  keyword argument 'layout'`. The regression and its fix belong to THIS
  lane, because this lane's `cli.py` change is what causes it; it was
  briefly fixed on the stacked INFRA-416 branch instead, which left two
  open candidates carrying divergent copies of `tests/test_cli.py`. Both
  doubles now match the real signature, record the layout, and each test
  asserts it was handed the resolved `SeatStoreLayout` (never `None`),
  so the double proves the wiring instead of merely tolerating the
  keyword.

## Where this deviates from the approved plan

- **No `SeatStoreLaunchSeeder` threading through `RegistryProfileDirectory`.**
  The plan said "no per-call-site edits"; that is true of the launch
  *directory*, but the launch-boundary seed and the two-directory proof
  each needed one seam: `_activate_lead_seat(seed_seat=...)` (passed by
  the seater and the reconciler) and `RegistryProfileDirectory.launch_dirs`
  (passed where `prove_seat_root` is wired, two sites in `runtime.py`).
- **The plan's "the file is read at composition, so it applies at the
  next daemon restart" is wrong**, and was a real hazard: a managed
  launch execs `claude-launch --route <alias>`, which re-reads
  `config/seats.yaml` at exec, so a file written mid-run put seats on
  private directories the daemon had neither seeded nor would prove. The
  daemon now resolves the LAUNCH DIRECTORY at use time (a callable
  through `RegistryProfileDirectory`, `launch_seeder` and
  `ProfileBootstrap`). Eligibility is still composition-time, which is
  why the enabling procedure stops and starts the daemon.
- **`settings.json` IS written by the seed.** The plan said the hook
  installer would populate the private directories "with no code of its
  own" because it iterates the same registry - but `hooks-install` only
  visits directories it is RUN against, and nothing runs it at daemon
  start, so seats moved to private directories launched with no Stop
  hook and no subagent gate. The seed now installs the same managed
  command set (`hook_install.managed_hook_commands`), idempotently,
  before every launch that reads it.
- **The operator's own `claude` needed an edit after all.** The shell
  functions forward to the same route wrapper, so with the layout
  enabled they shared the running seat's private directory; they now
  pass `--stored-login`.
- **The plan's claim that after a rollback "the proof still accepts"
  already-private seats is false** once the file is deleted: the registry
  then knows only the `profiles.yaml` directory. Accepting a directory
  nobody is configured to launch from would be a guard for a state that
  resolves itself at the next boundary, so it is not built; the
  consequence (paused capacity observation, nothing blocked) is documented
  above.
- **Slice A's `store_model: seat_private` payload field is gone** with the
  third `StoreKind` it named. There is one model, so the field said
  nothing.
- **Slice A rewrote a seat's `.claude.json` on every seed** when the
  account had no document of its own, so a re-seed was never a replay.
  Fixed: an existing but empty document is kept; only an absent,
  symlinked or malformed one is replaced.

## Correction `2f9d56fb` (four packets): what changed

Four packets on the fourth sha (`c5a57d1c`), merged with `origin/main`
first. Packets 1-3 are behaviour changes in the seed and in the switch
that reads what the seed wrote; packet 4 is a CLI refusal.

### Packet 1 (critical) - a completed account switch survives every seed pass

**Was.** `seed()` skipped a seat store only when it held a COMPLETE
credential (a human `/login`). A completed account switch leaves an
access-only mirror of the DESTINATION account, which is not complete, so
the very next maintenance tick - or the next daemon start - copied the
slot's own stored login back over it and the seat silently returned to
the account it had been switched away from. The pre-review probe read
`PROBE2 seat token after tick seed: fake-stored-login-token-a`.

**Now.** The overwrite path is gone rather than guarded. A seed writes a
seat store in exactly four states (the fourth added by the critique of
`6c3a5d3d`, F2 - see the disposition below): it is EMPTY; it already
holds exactly
the mirror this seed is about to write (a replay, and the crash window of
packet 3); it holds the mirror the slot's newest `seat_store.seeded`
event RECORDED (`mirror_version`) - this seed's own, stale, mirror, which
is what the tick exists to refresh; or it holds an access-only credential
that NOTHING ELSE CLAIMS - no `account_switch.bound` row for that seat -
which the seed ADOPTS. Anything with a positive claim on it is somebody
else's
credential and is honored with zero credential writes and zero directory
writes: `SeedStatus.SWITCHED`, alongside the existing `LOGIN_PRESENT`.
The decision is recorded per seat as one deduplicated
`seat_store.seed_skipped` event on the same aggregate (version digests
only, never a token). No new column and no new store read: the recorded
source is the event the seed already journals.

Consequences, stated as decisions rather than facts of nature:

- A switched seat is no longer re-mirrored by the seed. Its mirror is
  kept current by the switch that owns it, through
  `AccountSwitch.refresh_mirror`, which `credential_renewal` already
  drives per seat - the seed must not fight that owner. The test asserts
  `refresh_mirror` still answers `mirror_current` after a seed pass.
- A switched seat's DIRECTORY (symlinks, `.claude.json`) is no longer
  repaired by the tick either: its `.claude.json` names the account the
  seat now runs, and `_ensure_login_artifact` would rewrite that identity
  to the account the seed would have copied. Only the managed
  `settings.json` is still installed, because the seat is about to
  launch. A seat whose directory is damaged while it is switched is
  cleared by `seat-store reseed --alias X --replace-login`, the same one
  command as every other seat-store state.
- A seat store filled by anything else (the interim INFRA-406 shape, a
  manual `security` write) was likewise honored forever, visible once as
  `seat_store.seed_skipped`. **Corrected by F2**: with no completed
  switch bound to that seat, nothing claims it, so the seed adopts it
  instead - which is the only way the deployed pre-correction shape ever
  becomes switchable again.

### Packet 2 (important) - switching away from a seeded seat

**Was.** `verify_destination` refused `source_credential_unavailable` for
any seat holding an access-only mirror without a completed switch behind
it - i.e. for every seat-private slot before its FIRST switch, which is
the only shape the seed ever produces. The control switch between two
hand-populated seats completed, so the defect was invisible to every
existing test.

**Now.** When no `account_switch.bound` row exists for the seat, the
switch reads the newest `seat_store.seeded` for that slot. That event is
the durable record of which account the mirror belongs to
(`account_alias`) and where that account's COMPLETE credential lives
(`stored_login_dir`, a path added to the payload by this correction). The
evidence records `full_credential_source_kind = "stored_login"`, and
`_preserve_seat_credential` gains rule 3b: preserve the account's
complete credential FROM the stored login (read-only; `preserve` reads
the source and writes the account-keyed item), under the same fence check
and the same single `BEGIN IMMEDIATE` as every other `preserve` call
site, and record the source as `stored_login:<alias>`.

Where this deviates from the correction text, and why:

- The correction says "resolve the source credential from the seat store
  the seed writes". The seat store the seed writes is access-only BY
  DESIGN (the seed never copies a refresh grant), so it cannot be the
  source of a complete credential. What the seed writes that CAN answer
  the question is its journal entry, and that is what is read. The
  property asked for - "a switch whose source seat was populated by the
  seed succeeds exactly like one whose source was populated by hand" - is
  the one tested.
- Identity is proven by the CREDENTIAL, not by another native probe: the
  seat's account fingerprint is probed live for the switch, and the
  stored login must still hold exactly the credential VERSION the seat
  store holds, so it provably holds the credential the seat is running.
  A stored login that rotated since the last seed refuses
  `source_credential_unavailable` with zero writes and names the clearing
  command (`seat-store reseed --alias X`), which the maintenance tick
  also performs by itself. This avoids adding a probe path for a
  directory that is in no launch registry.
- Rule 3b PRESERVED rather than leaving the grant where it is (the
  `canonical:<alias>` shape of rule 2), because a rollback of this switch
  restored from the preserved item - the existing, fully built path.
  **Reversed by the critique, F4** (lead decision): that copy put the
  account's refresh grant in two stores, let the seat rotate the stored
  login the operator rule protects, and left the seat `LOGIN_PRESENT` to
  the seed for good. Rule 3b now writes nothing at all, and a rollback
  re-mirrors the stored login ACCESS-ONLY through the same machinery
  rule 2 uses. No canonical grant is ever duplicated.
- The correction also asks for the SWITCH test fixture to seed its source
  seat through the real seed path. The new test does exactly that
  (`test_a_switch_away_from_a_seat_the_seed_populated_completes`); the
  existing `seat_private_world` tests are left hand-populated on purpose,
  since that is the OTHER shape of the same contract ("exactly like one
  whose source was populated by hand") and both must keep passing.

### Packet 3 (important) - a connection this thread owns (and, after the critique, no writer lock across the keychain)

**Was.** `open_runtime`'s startup seed pass ran `seed_every_slot` on
`_run_to_completion`'s helper thread against the `Database` the calling
thread opened. SQLite's same-thread guard is deliberately on, so every
journal statement raised `ProgrammingError`; `seed_every_slot` turns one
slot's exception into a refused result and carries on, so the pass wrote
four seat stores and journaled nothing, every boot, silently
(`PROBE seat_store.seeded events journaled: 0`). With packet 1 in place
that is no longer merely invisible: the event is what the seed's own
ownership decision is read from.

**Now.** The pass opens its own connection on its own thread - the same
`Database.open(state_dir / "state.db")` call `open_runtime` already makes
- and closes it with the pass. That half is unchanged by the critique.

The other half - putting the store write INSIDE the transaction that
appends the event - was **reversed by the critique, F3**: `security` is
bounded by 30 s (exactly `db.DEFAULT_BUSY_TIMEOUT_MS`) and the seed
passes no deadline, so a slow keychain call held the state database's
single writer while hook gates, which wait 5 s, refuse CLOSED on
`database is locked`. The write is back outside the transaction and the
event follows in its own short one. Nothing is lost: what makes the seed
converge is the ownership rule, not a shared transaction.

Which order, and why: journal AFTER the external credential write, inside
the same transaction. Journaling first would durably claim a mirror the
store may never receive - and packet 1 then refuses to write that seat
ever again. In the surviving window (store written, transaction rolled
back) the store holds exactly the mirror the seed was about to write, so
the next seed still recognizes it as its own, writes nothing and journals
the event (`store_written=false`); `test_crash_between_store_write_and_
event_converges` proves that. The seat DIRECTORY stays outside the
transaction deliberately: it carries no credential, any later seed
rebuilds it, and holding the state database's single write lock across a
directory build is a cost with no atomicity to buy.

Two processes seeding one slot no longer serialize on the state
database's writer (they did while the write was inside the transaction);
both compute the same mirror from the same stored login and the last
whole-item write wins, which is the shape the module always documented.
`test_competing_seeds_for_one_slot_both_leave_a_valid_store` accepts
either meeting: both end `SEEDED` and the journal names one grant
version.

### Packet 4 (important) - an unknown `--alias` is a refusal, not a traceback

`SeatStoreLayout.for_slot` raises a bare `ValueError` for an alias that is
not a slot - a caller bug by its own contract - and `seat-store reseed
--alias max-z` let it reach the operator as a traceback out of `main`.
The CLI handler now validates `--alias` against `config/profiles.yaml`
before it opens the database, and refuses in the same shape as every
other seat-store refusal: one line, exit 1, `unknown_alias`, the known
aliases named. Zero writes.

### Review-contract statement (`docs/review-contract.md` sections 1-2)

| | Seed (packets 1 + 3) | Switch source resolution (packet 2) | `seat-store reseed --alias` (packet 4) |
| --- | --- | --- | --- |
| **Entry point** | `cli._seat_store_seed_tick` (daemon maintenance tick), `runtime.open_runtime`'s startup pass, `seat_store.launch_seeder` (launch boundary), `seat-store reseed` - all four compose `SeatStoreSeed.seed` | `AccountSwitch.execute` -> `_verify_destination` -> `_preserve_seat_credential` (the `account-switch` CLI and every daemon composition) | `cli._seat_store` |
| **State change** | Seat directory contents; then `write_access_only(seat_dir)` (outside any transaction, F3); then one `seat_store.seeded` in its own short transaction. A skip writes no credential and one deduplicated `seat_store.seed_skipped` - for `switched` AND `login_present` (F8). No schema change | **NOTHING** (F4): the stored login is READ and proven, the grant stays in its one store, and the source is recorded as `stored_login:<alias>` on `store_adopted`. A rollback re-mirrors that store ACCESS-ONLY into the seat | None |
| **Identity checks** | Slot alias (aggregate id); store emptiness (`_live_version`); the recorded source (newest `seat_store.seeded`'s `mirror_version`); the stored login's `_grant_version` for whether a write is due | The seat's probed account fingerprint; the seed event's `account_alias` + `stored_login_dir`; the stored login's live credential VERSION must equal the seat store's (`seat_credential_version`) | The alias against `config/profiles.yaml` |
| **Retry / recovery** | Replay writes nothing (`replay=True`). Crash between the store write and the event: the next seed owns the same mirror, writes nothing, journals once - and after a rotation in between it ADOPTS the store (F2) rather than refusing it forever. Competing seeds: last whole-item writer wins with the same mirror | Nothing is written, so there is nothing to make idempotent. A rotated stored login refuses and names the reseed plus `--replace-login` (F5a/F5b); one seed pass clears it. A rollback re-reads the stored login and re-mirrors it access-only; a stored login logged out in between leaves the intent durable for the next resume | n/a |
| **Refusal** | `account_login_missing`, `stored_login_unresolved`, `seat_root_overlaps_account_dir`, `seat_dir_not_private` - all zero writes. `login_present` / `switched` are honored states, not refusals | `source_credential_unavailable` (no seed record, no complete stored login, or a rotated one) and `preserved_credential_conflict`; zero writes each | `unknown_alias`, exit 1, zero writes |
| **Cases tested** | Normal success; replay; interrupted external action (crash between store and event, AND with a rotation after it); competing mutation (two connections); a competing writer meeting the seed's store write (F3); adoption of an unclaimed store; a skip never shadowing the seed's own `seeded` (F1); `login_present` journaling its skip (F8); follow-on transition (a completed switch, then a tick, then `refresh_mirror`) | Normal success through the real switch with the source seat seeded by the real seed; the hand-populated control still passes; all three surviving refusal branches; a seat no seed journaled, refused and then CLEARED by a real seed pass; the rollback re-mirroring access-only with zero preserve calls | Normal refusal (unknown alias) and a failing seed (`seed_failed`), both human and `--json` |
| **Cases skipped** | Stale input has no meaning for the seed: it re-reads the stored login every time and writes only a whole item | Competing mutation for rule 3b is the switch's existing revision CAS, unchanged by this correction | Everything else: the handler writes nothing |

### Where the tests live

`tests/test_seat_store.py` carries packets 1, 2 and 3 (including the
startup pass, which needs `open_runtime`); packet 4 sits with the other
`seat-store` CLI tests in `tests/test_seat_private_launch.py`, next to
`test_seat_store_reseed_is_the_one_repair_command`, because
`tests/test_cli.py` has no seat-store surface at all and the `cli_repo`
fixture those tests need lives there.

### Critique (`6c3a5d3d`) disposition

The pre-submission critique of the correction commit
(`artifacts/agent-orchestration/infra413-critique-corr-2f9d56fb-6c3a5d3d.md`)
raised one blocker, four majors and six notes. All eleven are applied;
two mechanisms were rejected with evidence and are recorded as such.

| id | applied | what changed |
| --- | --- | --- |
| F1 | yes | `_owns_seat_store` reads the newest **`seat_store.seeded`**, not the newest seat-store event of either type; the skip dedupe keeps its lookup over both (`_newest_seat_store_event(slot, *types)`). One `seat_store.seed_skipped` no longer shadows the `seeded` row naming this seed's own mirror. The docstring's false "ONE query, so [they] can never disagree" is gone. |
| F2 | yes | Ownership is now POSITIVE. A fourth clause: an access-only store that **nothing else claims** -- no `account_switch.bound` for the seat (`account_switch._latest_bound_for_seat`) -- is ADOPTED: written and journaled. This repairs the deployed pre-correction shape (the startup pass journaled nothing, ever) and the crash-then-rotate shape, and it is the seed half of F5a. A completed switch's mirror is still never written. |
| F3 | yes | The store write moved back **outside** the transaction; the `seat_store.seeded` event follows in its own short `BEGIN IMMEDIATE`. Nothing external runs under the state database's single writer. |
| F4 | yes (lead decision = the critique's recommendation) | Rule 3b copies **nothing**. It proves the version and returns `(None, "stored_login:<alias>")`; a rollback re-mirrors the stored login **access-only**, exactly as rule 2 re-mirrors a canonical account. **No canonical grant is ever duplicated** (INFRA-388: one holder per grant), the seat ends as a mirror the seed owns rather than `LOGIN_PRESENT` for good, and rule 3b is now a pure READ of a store this runtime must never write. |
| F5a | yes | The `source_credential_unavailable` refusal for a seat no seed journaled names its clearing command -- `seat-store reseed --alias <seat> [--replace-login]` -- and says the maintenance tick journals an own-shape store by itself within `SEAT_STORE_SEED_INTERVAL_SECONDS`. With F2 that command actually clears it. |
| F5b | yes | The rotated-stored-login refusal names `--replace-login` as the escalation for a store a plain reseed may not adopt. |
| F6 | yes | Both seat-store lookups are plain autocommit reads. `Database.transaction()` is `BEGIN IMMEDIATE`; taking the writer lock twice per skipped slot per tick for a `SELECT` is gone. |
| F7 | yes | `seat-store reseed` wraps `asyncio.run(...seed(...))` in the same typed refusal shape the handler already prints: `seed_failed`, exit 1, one line, the failure CLASS only (never the store's own message), with the repair named -- including under `--replace-login`, which reads the store before it checks the flag. |
| F8 | yes | `LOGIN_PRESENT` journals the same deduplicated `seat_store.seed_skipped` with `reason=login_present`. The dedupe key is now `(reason, live_version)`. |
| F9 | yes | `_assert_writable_seat_store`'s docstring names rule 3b: it is not a caller and not an exception, because it only READS. |
| F10 | yes | `CredentialStorePort.preserve` is documented as **COPY** -- "the source is read, never modified" -- which is what both implementations do. |
| F11 | yes | Rule 3b's re-read of `_latest_seed_for_seat` is deleted. The stored-login directory is resolved once, with the source alias, and carried on `SwitchEvidence.full_credential_source_dir` (journaled with `destination_verified`, so a resumed switch resolves the same one). |

**Two mechanisms rejected, with evidence** (the properties were implemented as asked):

1. *"Return `(None, f"canonical:{alias}")`"* (F4). A `canonical:<alias>` restore source resolves its directory through the ACCOUNT registry (`_config_dir("canonical", alias)`). The seed's stored login is whatever directory `SeatStoreLayout.account_dir` names, and under `stored_logins: profiles` -- the default, and the shape every `seat_private_world` test runs -- that is the `profiles.yaml` directory, **not** the canonical directory of the same alias. The rollback would have re-mirrored the wrong store (usually an empty one). The restore source is therefore `stored_login:<alias>`, routed to the SAME `_complete_canonical_rollback` machinery with the directory resolved from the seed's record and carried on the intent (`restore_source_dir`).
2. *"Relax the one guard that requires `mirror_owner_switch_id`"* (F4). Relaxing `owner_id is None` for a genuine `canonical:` rollback would let it write without journaling `mirror_restored` on the owner, which is exactly what INFRA-388 critique F2 added that receipt for. Instead `_prove_canonical_mirror_owner` takes a `stored_login` flag: that shape has no owner and no canonical binding BY CONSTRUCTION (the INFRA-406 seed wrote the mirror; nobody ran `verify-account --kind canonical` on the stored login's alias), and its positive proof is the seed's own newest record still naming the alias. It returns `(None, [])` and no `mirror_restored` is written, because there is no owner aggregate to write it on.

**Consequences of F2, as decisions.** The seed now WRITES stores it previously left alone: any access-only seat store with no `account_switch.bound` row for that seat. That is the intended repair (it is the only way the deployed shape ever becomes switchable again), and it means a store a human or another tool populated access-only, without a completed switch behind it, is overwritten by the next tick. The two states that are still never overwritten are the two that carry a positive claim: a COMPLETE credential (a human `/login`) and a completed switch's mirror. Tests that mean "a switch owns this store" must journal the `bound` row; `World.bind_a_completed_switch` exists for exactly that, and `test_the_seed_never_reverts_a_mirror_it_did_not_write` uses it.

**Consequence of F4, as a decision.** A rollback of a rule-3b switch depends on the stored login still holding a complete credential at rollback time (it re-reads it, exactly as rule 2 re-reads a canonical store). If that account was logged out in between, the rollback refuses `rollback_restore_failed` and the intent stays durable for the next resume -- the same shape rule 2 already has. The alternative (keeping the copy) buys a rollback that cannot fail this way, at the price of the account's refresh grant living in two stores.

**Q5 gap closed.** Packet 2's refusal branches now have tests: a seat no seed ever journaled (which then CLEARS, through a real seed pass and a real switch), a stored login with no refresh grant, and a rotated stored login. The fourth branch the critique lists -- "the seed event no longer names this alias" -- no longer exists (F11).

## Correction `1d541f3b` (two packets, both Important): what changed

Two packets on the fifth sha (`4326a83d`), merged with `origin/main`
first (already up to date). Both are about the SAME durable record --
the seat's newest `account_switch.bound` row -- read in two places where
it gave the wrong answer: it named a destination whose own store cannot
hold a complete credential (packet 1), and it outlived the documented
hand-back that ends it (packet 2).

### Packet 1 - a seeded seat can be switched away REPEATEDLY

**Was.** Correction `2f9d56fb` packet 2 taught the switch to resolve a
seeded seat's complete credential from the seed's own journal entry, but
only on the branch where NO completed switch exists. With a `bound` row
present the source was always that row's `destination_alias`, resolved
through rule 3 from the destination PROFILE's store -- which, under seat
stores, holds an access-only mirror the seed wrote. So a seat the seed
populated could be switched away exactly ONCE: `max-a -> max-b`
completed, and the second switch of that seat refused
`source_credential_unavailable | profile 'max-b''s store no longer holds
a complete credential for the seat's account and none is preserved`,
naming no clearing command. A seat populated BY HAND switched again and
again, which is why no test saw it (the reviewer's control probe
`test_probe_413d4c` passes on both shas).

**Now.** One read decides it, in `_verify_destination`'s `prior is not
None` branch (`AccountSwitch._resolve_mirrored_seat_source`): when the
prior destination is a SEAT profile and its store holds a COMPLETE
credential, nothing changes -- rule 3 preserves from that store. When it
holds an access-only mirror (the only shape the seed produces), the
account's complete credential is in the stored login that slot's newest
`seat_store.seeded` names, and the evidence records exactly what the
seeded-source rule records: `full_credential_source_kind =
"stored_login"`, `full_credential_source_alias` = the seed's
`account_alias`, `full_credential_source_dir` = its `stored_login_dir`.
`_preserve_seat_credential` then takes **rule 3b** -- the same one
helper, `_stored_login_source`, not a second spelling: prove the version,
copy nothing, return `(None, "stored_login:<alias>")`. Every fence is
kept; the switch writes only the seat-private store.

A destination slot whose access-only store no seed journaled refuses
`source_credential_unavailable` here, with zero writes and the command
that clears it named (`seat-store reseed --alias <destination>`, plus
`--replace-login` as the escalation) -- the F5a shape, applied to the
slot whose record is missing rather than to the seat.

**The rollback half, which the packet does not mention and the change
requires.** `stored_login:<alias>`'s rollback re-mirrors the seat
ACCESS-ONLY from the directory the seed recorded. That directory was
resolved from `_latest_seed_for_seat(seat_alias)` -- the SEAT's own
record, which after a switch names a DIFFERENT account, so a rollback of
the second switch would have re-mirrored the wrong store (and its
positive proof, `_prove_canonical_mirror_owner`, would have refused
`_RestoreUnverified` with a misleading message). One rule now answers
"whose stored login holds the credential this seat runs" everywhere it
is asked -- `_stored_login_slot_for_seat`: the seat's own slot when
nothing binds it, the bound destination's slot when a seat-kind switch
does. Verification, `_read_only_restore_source_dir` and
`_prove_canonical_mirror_owner` all derive it the same way at their own
times, so they agree without a new payload field; and
`_read_only_restore_source_dir` now also requires the record it finds to
still name the alias the source was resolved from (it previously used
whatever directory the newest record named).

### Packet 2 - the documented hand-back ends the binding

**Was.** `seat-store reseed --alias X --replace-login` is what the
operations table above names for every "a switch owns this seat" state.
It put the slot's own login back in the store, but the seat's newest
`account_switch.bound` row still named the destination, so every later
switch away from that seat refused `source_account_changed | seat profile
'max-a' runs a different account than its newest completed switch bound
it to; nothing was written` -- with no command that cleared it, and
`--replace-login` itself the sanctioned path into it.

**Now.** ONE new event kind, `account_switch.handed_back`
(`account_switch.HANDED_BACK_EVENT`), journaled on the superseded
switch's own aggregate with `{seat_alias, account_alias,
destination_alias, destination_kind, superseded_bound_event_id,
seed_event_id, reason}`. `_latest_bound_event_for_seat` -- the ONE lookup
`_latest_bound_for_seat`, `_mirror_owner_for` and INFRA-406's own seed
ownership rule all read -- takes the newest of the two kinds and answers
`None` when it is a hand-back. **Zero new tables, zero new columns.**
(Searched first: there is no existing superseding shape -- no
`unbound`/`released`/`superseded` event and no `superseded_by` on
`bound`; `mirror_restored` records a version on the owner and does not
end a binding.)

The seed journals it in the SAME transaction as the `seat_store.seeded`
that replaced the mirror, whenever it writes its own account's mirror
over a seat something still binds -- which only `replace_login=True`
reaches, because `_owns_seat_store` honors a bound seat otherwise. It is
appended on the replay path too (nothing written, the newest `seeded`
already names this mirror), because that is exactly what a hand-back
interrupted between its store write and its journal leaves behind;
appending it twice is impossible, since the lookup that finds the binding
honors the hand-back. The decision surfaces as `SeedResult.handed_back`
and in `seat-store reseed --json` (`"handed_back"`) and its human line.

### Review-contract statement (`docs/review-contract.md` sections 1-2)

| | Switch source resolution (packet 1) | Rollback restore source (packet 1) | The hand-back (packet 2) | The newest-bound lookup (packet 2) |
| --- | --- | --- | --- | --- |
| **Entry point** | `AccountSwitch.execute`/`resume` -> `_verify_destination` -> `_resolve_mirrored_seat_source`, then `_preserve_seat_credential` rule 3b (`account-switch` CLI and every daemon composition) | `_prepare_rollback` -> `_read_only_restore_source_dir`; `_complete_canonical_rollback` -> `_prove_canonical_mirror_owner` | `SeatStoreSeed.seed(..., replace_login=True)` -> `_write_and_journal`, composed by `seat-store reseed --alias X --replace-login`, the maintenance tick, the startup pass and the launch boundary | `account_switch._latest_bound_event_for_seat` (and through it `_latest_bound_for_seat`, `_mirror_owner_for`, `seat_store._owns_seat_store`) |
| **State change** | **NOTHING.** One extra READ of the prior destination's store; the decision is journaled with the existing `destination_verified` payload (`full_credential_source_kind`/`_alias`/`_dir`). Rule 3b still copies nothing | None (resolution only); the rollback's own write is unchanged -- one `write_access_only` on the seat | One `account_switch.handed_back`, appended in the same `BEGIN IMMEDIATE` as the slot's `seat_store.seeded`. No schema change | None (a read) |
| **Identity checks** | The seat's live probed account fingerprint (unchanged); the prior `bound` row's `account_fingerprint`; whether the destination store is COMPLETE; that slot's newest seed's `account_alias` + `stored_login_dir`; then rule 3b's own proof -- the stored login's live version must equal `seat_credential_version` | The slot derived from the seat's newest `bound` row; that slot's newest seed must still name the alias in `stored_login:<alias>` | The slot alias (aggregate of the seed event), and the seat alias of the newest `bound` row it supersedes (its event id is recorded) | `seat_alias` in the payload; newest sequence wins across both event types |
| **Retry / recovery** | Nothing is written, so there is nothing to make idempotent; a resumed switch rehydrates the same directory from `destination_verified` (F11) rather than re-resolving it | Re-derived from durable rows at each step; `_complete_rollback` prefers the directory the intent recorded | Idempotent by construction: a second pass finds no binding to end and appends nothing (`handed_back=False`). A crash between the seed's store write and its journal is recovered by the next seed, which journals both events | n/a |
| **Refusal** | `source_credential_unavailable` when the destination slot's access-only store is named by no seed (zero writes, names `seat-store reseed --alias <destination>` and `--replace-login`); rule 3's and rule 3b's existing refusals are unchanged | `source_credential_unavailable` when no seed of that slot names the alias (zero writes, names the reseed); `_RestoreUnverified` inside the rollback's transaction otherwise | None -- the seed's existing refusals are unchanged, and a seat nothing binds simply has nothing to hand back | None |
| **Cases tested** | Seeded `a -> b -> c` end to end through the real switch and the real seed (and a THIRD binding left pointing at max-c); the hand-populated control switched twice (`tests/test_account_switch.py`); the refusal branch and its clearing by one real seed pass | A second switch rolled back by a failing barrier: the intent's `restore_source_dir` is max-B's stored login, the receipt is `stored_login:max-b`, the seat ends on max-b's access-only mirror, zero preserve/restore calls | `--replace-login` after a completed switch, in the seeded world (the later switch then completes) and through the real CLI on `cli_repo` (event shape, `--json` payload, idempotent second run); a plain reseed of a switched seat hands nothing back | Exercised by every test above; the plain-reseed test proves a live binding is still found |
| **Cases skipped** | A canonical prior destination (`destination_kind != "seat"`) is untouched by this packet; competing mutation is the switch's existing revision CAS | A rollback whose hand-back landed in between fails closed (`_RestoreUnverified`, zero writes) and is not tested as a supported sequence | Concurrency: the event is appended under the state database's single writer in the seed's own transaction; two seeds racing both find the same binding and the second appends nothing | Nothing else reads it |

### Where the tests live

`tests/test_seat_store.py` carries packet 1's seeded `a -> b -> c`, its
refusal-and-clearing branch and its rollback, plus packet 2's hand-back
and the plain-reseed control; `tests/test_account_switch.py` carries the
hand-populated control switched twice.

**Deviation from the correction text.** It asks for the
`--replace-login` CLI test in `tests/test_cli.py`. It is in
`tests/test_seat_private_launch.py` instead, next to
`test_seat_store_reseed_is_the_one_repair_command` -- for the reason
already recorded for correction `2f9d56fb` packet 4: `tests/test_cli.py`
has no seat-store surface at all, and the `cli_repo` fixture those tests
need (a configured repo whose CLI composition seeds through the store
double) lives in `test_seat_private_launch.py`. It runs the real
`invoke([... "seat-store", "reseed", "--alias", "max-a",
"--replace-login", "--json"])` against a production-shaped
`account_switch.bound` row and the access-only mirror a completed switch
leaves.

### Consequences, stated as decisions

- **`credential_renewal._bound_seats` keeps its own SQL and does NOT
  honor the hand-back.** A handed-back seat is therefore still selected
  for its old owner's `refresh_mirror` until another switch binds it.
  That cannot move a credential: `refresh_mirror` requires the LIVE seat
  store to still hold exactly the mirror that switch last wrote, and a
  handed-back seat holds the seed's own mirror instead, so it refuses
  `seat_store_changed` with zero writes (and answers `mirror_current`
  while the destination has not moved). Teaching the renewal's join to
  honor the event is a one-query change with its own selection tests, and
  it belongs with slice C rather than in a correction whose packets are
  about the switch.
- **`ProfileCapacityEvidence._latest_account_fingerprints` also keeps its
  own scan.** A handed-back seat keeps grouping with the account it was
  switched onto until its next bind or probe. That is the conservative
  direction (a cap on either alias caps both), and the seed cannot fix it
  honestly: it never probes an account, so it has no fingerprint to
  record for the account the seat runs again.
- **A hand-back while a switch of that seat is OPEN fails that switch
  closed.** Its rollback then finds no seed record naming the alias it
  resolved and refuses `_RestoreUnverified` / `source_credential_
  unavailable` with zero writes, leaving the intent durable for an
  operator. `--replace-login` over a seat with an in-flight switch is an
  operator stomping a running operation; failing closed is the answer,
  not a new reconciliation.
