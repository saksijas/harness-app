# INFRA-406 interim: stored logins in `~/.claude-accounts/<x>`

Operator decision D-O1 (2026-09-20): ship option (b) first. Each
account's STORED login lives in its own new directory
`~/.claude-accounts/<x>`, registered `canonical` in `config/accounts.yaml`.
Seats keep launching on `~/.claude-max-<x>` (`config/profiles.yaml`,
kind `seat`). The durable fix (seat-private stores, the drift guard, the
launch change) follows separately and is not part of this step.

What the interim gives: no account switch, rollback, preserve, mirror
refresh or watchdog-started switch can write a stored login (each refuses
`canonical_store_protected`, zero writes), and the one remaining runtime
write is the account's own refreshed login coming back to it (below). What
it does NOT give: the launch directories `~/.claude-max-<x>` are still
shared between a running seat and whoever logs in there, so a seat's
in-use credential can still be replaced by a switch or a `/login` in its
pane. The stored login is what stays intact and what a seat is re-mirrored
from.

## D-O2: how a seat keeps a valid access token (from the code)

A seat that was never switched holds its OWN complete login in
`~/.claude-max-<x>`; its own `claude` process refreshes that natively and
the renewal owner never selects it (`complete_credential`). Only a seat
holding an access-only mirror (the result of an account switch) depends on
the harness: `CredentialRenewal.tick` runs as the last step of every daemon
maintenance tick (default 30 s) whenever `config/cmux.yaml` exists -- no
other switch enables it; `config/credential_renewal.yaml` is optional and
defaults to `refresh_trigger: prompt_turn`. It selects seats by their
newest `account_switch.bound` row whose live store is access-only and
expires within 3 h, groups them by source store, takes one journaled claim
per source, and -- when the source itself is within 3 h of expiry (a
source that is a launch directory with a live seat on it is left to that
seat's own process: `source_seat_live`) -- copies
the source's grant and login artifact into a private snapshot directory
under `<state_dir>/credential_renewal/snapshots/`, runs ONE bounded native
turn there (so Claude Code itself performs the refresh), proves from the
rewritten artifact that it is still the bound account, and adopts the
rotated COMPLETE credential back into the source directory under a
compare-and-set (exact grant and account UUID unchanged). Then
`AccountSwitch.refresh_mirror` writes the new access token, access-only,
into every seat mirrored from that source. So with a stored-login source
the adopt-back IS required by the code as written: `refresh_mirror` reads
the live source directory, and without adopt-back the fresh token would
exist only in the discarded snapshot. It is the one sanctioned runtime
write to a stored login: that account's own login, never another identity,
never an access-only mirror. Cadence against the ~8 h access-token
lifetime: a mirror is refreshed once it has under 3 h left, i.e. roughly
every 5 h per account, one minimal-model turn each. If a seat's copy
expires first (daemon down, source refused), the watchdog's passive
`auth status` probe reports it logged out at the seat's next overdue
delivery: outcome `login_expired`, one operator decision
`response_watchdog_login_expired`, no capacity row and no switch. The
credential itself is repaired without an operator by the next renewal
tick (an expired mirror is still "due") or by
`hermes-orchestrator credential-renewal --project <P>` /
`account-switch refresh-mirror --switch-id <id>`; the held delivery
resumes when that decision is approved. Live status: renewal has been
composed since generation 118 (cmux is configured), and the journal's zero
`credential_renewal.*` events are consistent with "nothing was due" (a
seat whose directory was logged in again after its switch reads
`complete_credential` and is skipped without an event; whether that is
what happened to the two switched seats was not inspected) -- either way
the path has NEVER run live. Important for the interim: the watchdog starts
switches with `destination_kind` `seat`, i.e. onto another LAUNCH
directory, so automated flows do not read the stored logins at all; they
are used only by an explicit `account-switch begin --destination-kind
canonical`. Unknowns: whether a refresh rotates and invalidates the old
refresh token (never measured); what a logged-out seat renders. The
operator's refresh-rotation experiment is therefore NOT needed to activate
the interim: no automated flow touches a stored login until a seat is
explicitly mirrored from one. It is needed before the durable step makes
stored logins the routine source for every seat.

A switch is NOT read-only on its destination. Every switch runs one native
turn IN the destination directory (that account's own client may rewrite
that directory's `.claude.json` and refresh its own credential there), and
`verify-account` and `begin --destination-kind canonical` run that turn
directly in the stored-login directory. "The refresh runs on a private
copy and returns under a compare-and-set" is true ONLY for renewal.

## Steps

`<LAUNCHER>` is the stable launcher with its two roots:

```bash
/Users/<operator>/.local/share/hermes-orchestrator/bin/hermes-orchestrator \
  --repo-root /Users/<operator>/Work/hermes-start-lane-recovery \
  --state-dir /Users/<operator>/.local/share/hermes-orchestrator
```

The daemon's LaunchAgent (`com.<operator>.hermes-orchestrator`) names
`--repo-root /Users/<operator>/Work/hermes-start-lane-recovery`; that is the
configuration root the daemon, the watchdog and the renewal owner read.
`/Users/<operator>/hermes-orchestrator/config` is NOT read by the daemon.

| # | Step | Who | When |
| --- | --- | --- | --- |
| 0 | `audit-stores` shows `accounts_config_absent`, exit 0 | agent | first, before anything else |
| 1 | Log each account into `~/.claude-accounts/max-<x>` (the directories already exist), or confirm its login | operator only | any time; before step 3 |
| 2 | Write `config/accounts.yaml` at the daemon's repo root, listing ONLY the directories logged in at step 1 | operator or agent | after step 0 |
| 2b | `audit-stores` must show `"config_finding": null`; if not, fix or delete the file at once | agent | IMMEDIATELY after step 2 and after every later edit of the file |
| 3 | `verify-account --kind canonical` once per account | agent-runnable (spends one minimal turn on that account); operator fixes a wrong login | after 1 and 2, after activation |
| 4 | Check `audit-stores`: every stored login `ok`, complete, sharing with nobody; `config_finding` null | agent-runnable | after 3, and whenever in doubt |
| 5 | Repoint the `~/.zshrc` `claude` function and aliases | operator only | any time |
| 6 | Daemon restart | not needed | - |
| 7 | Rollback: first move any seat mirrored from a stored login back to a seat destination (or log it in), then delete `config/accounts.yaml` | operator or agent | any time |
| - | Optional: repair a wrong-account launch directory from its stored login (a FULL switch on a live seat) | agent, operator-approved, one seat at a time | after 4 |

### 0. Prove the launcher and the candidate are active (agent)

```bash
<LAUNCHER> account-switch audit-stores
```

Expected before `accounts.yaml` exists: exit 0 and
`"config_finding": {"finding": "accounts_config_absent", ...}`. Anything
else (unknown command, no `config_finding` key, a traceback) means this
candidate is not the active runtime: stop here.

### 1. Log each account into its stored-login directory (operator)

The directories `~/.claude-accounts/max-a..e` already EXIST on this
machine (names only were looked at, never their contents), so this step is
"log in, or confirm the login that is there", not "create".

Once per account `x` in `a b c d e`, in a plain terminal:

```bash
CLAUDE_CONFIG_DIR="$HOME/.claude-accounts/max-x" <CLAUDE_BIN>
```

then `/login` with THAT account's browser identity, confirm `/status`
shows the account you meant, and exit.

- `<CLAUDE_BIN>` is the real binary's absolute path (`whence -p claude`
  prints it). Do NOT type `claude`: the `~/.zshrc` function of that name
  rewrites `CLAUDE_CONFIG_DIR` from the working directory, so the login
  would land in `~/.claude-max-c` or `~/.claude-max-d` instead.
- Use a separate browser profile or sign out between accounts. Two
  directories logged in from one browser session silently become one
  account; step 3 catches it, but only a new login fixes it.
- Logging in over an existing directory is fine; never copy a credential
  or a `.claude.json` from `~/.claude-max-<x>` into them.
- Do not run anything else in these directories afterwards. They are not
  launch directories.

### 2. Register them (operator or agent)

Create
`/Users/<operator>/Work/hermes-start-lane-recovery/config/accounts.yaml`
with the `accounts:` list from `config/accounts.example.yaml` (aliases
`max-a`..`max-e`, `config_dir: ~/.claude-accounts/max-<x>`), keeping ONLY
the entries whose directory was actually logged in at step 1. Add the
others later, each followed by step 2b. The file holds aliases and paths
only. It is ignored by git like `profiles.yaml`.

### 2b. Check the file at once (agent)

```bash
<LAUNCHER> account-switch audit-stores
```

Required: `"config_finding": null`. If it prints
`accounts_config_invalid` (exit 1), fix the file or DELETE it
immediately, then re-run. No restart.

Why at once: the loader refuses a file that does not parse, or in which a
stored-login directory is, contains, lies inside, or is another spelling
of a `profiles.yaml` launch directory. While the file is invalid the
running daemon's WHOLE response watchdog (stall nudges, `login_expired`
detection, switches) and renewal stop; dispatch continues. The daemon
journals one `account_stores.config_finding` event when that starts (and
again only if the finding changes), nothing reads it, and every
`account-switch` command answers with the same
`{"ok": false, "config_finding": ...}` receipt, exit 1, until the file is
fixed or deleted.

### 3. Enrol each account (agent-runnable)

```bash
<LAUNCHER> account-switch verify-account --kind canonical --alias max-a
```

What it does: reads the directory's credential, runs ONE bounded native
turn in that directory (`claude -p ... --model haiku --max-turns 1`, about
8 s, the account's own client, which may refresh its own token), reads the
passive `auth status`, requires the login artifact to have been rewritten
by that turn, and journals `account_alias.bound` (fingerprints only). It
writes no credential store.

Expected output:

```json
{"ok": true, "kind": "canonical", "alias": "max-a", "account_uuid_fingerprint": "<16 hex>", "credential_complete": true, "replay": false, "reason": "first_verification"}
```

Running it again prints `"replay": true, "reason": "already_bound"` and
writes nothing.

| Refusal (`"ok": false`, exit 1, zero writes) | Meaning | What clears it |
| --- | --- | --- |
| `canonical_uuid_already_bound` (detail names the holding alias) | This directory and the holder's directory are logged in as the SAME account. Either of the two can be the wrong one -- the holder is only the one enrolled first. This is exactly the live `max-a`/`max-b`/`max-d` condition. | Follow "Two directories resolve to one account" below. Only if two aliases really are meant to share one account: `--share-with <holder> --reason "..."`. |
| `destination_store_unavailable` / store `unreadable` | No login in that directory. | Operator: step 1. |
| `canonical_credential_incomplete` | The directory holds an access token without a refresh grant: not a real login. | Operator: step 1. |
| `grant_revoked` | The login is logged out or revoked. | Operator: step 1. |
| `account_identity_unverified` | The native turn failed, timed out, or did not rewrite the login artifact. | Re-run (agent). If it persists, check the account can run a turn at all (capped or logged out), then step 1. |
| `account_identity_unavailable` | No `.claude.json` login artifact in the directory. | Operator: step 1. |
| `identity_probe_mismatch` | The client answered for another directory (environment leak). | Re-run from a plain shell through `<LAUNCHER>` (agent). |
| `credential_changed_since_probe` | The store changed while it was being verified (a login or refresh landed). | Re-run (agent). |
| `alias_reassigned` | The alias was enrolled as another account before. | If the new login is intended: re-run with `--reassign --reason "..."` (agent, with the operator's reason). Otherwise operator: step 1 with the original account. |
| `renewal_in_progress` | A renewal turn holds this source right now. | Wait 2-3 minutes, re-run (agent). |
| `destination_unknown_alias` | The alias is not in `config/accounts.yaml`. | Fix step 2. |

#### Two directories resolve to one account

1. See which aliases share an identity (agent-runnable, zero writes):

   ```bash
   <LAUNCHER> account-switch audit-stores --kind canonical
   ```

   Each store carries `"shares_identity_with": [<other aliases>]`: the
   other stored logins whose directory is logged in as the same account
   right now. It reports equality only, never an email or an identity
   value. An empty list everywhere means no two directories collide.
2. The operator decides which of those directories is the WRONG one (it
   may be the one enrolled first, i.e. the holder the refusal names) and
   logs the correct account into THAT directory with the real binary, as
   in step 1. Nothing else can tell which is wrong.
3. If the re-logged directory's alias was already enrolled (it is the
   holder), move its binding (agent-runnable, with the operator's reason):

   ```bash
   <LAUNCHER> account-switch verify-account --kind canonical \
     --alias <the re-logged holder> --reassign --reason "<why>"
   ```

   Expected: `"ok": true, "reason": "operator_reassign"`. If the re-logged
   alias was never enrolled, run it without `--reassign --reason`.
4. Re-run `verify-account --kind canonical --alias <the other alias>`. It
   now binds (`first_verification`) or replays (`already_bound`). With three
   directories on one account (`max-a`/`max-b`/`max-d`), repeat 1-4 until
   every `shares_identity_with` is empty.

An alias that is no longer in `config/accounts.yaml` (renamed or removed)
holds nothing: its old binding never causes this refusal.

### 4. Check (agent-runnable, zero writes, no native turn)

```bash
<LAUNCHER> account-switch audit-stores
```

Expected: every stored login `"status": "ok"`, `"credential_complete":
true`, `"shares_identity_with": []` and a
`bound_account_uuid_fingerprint` (all different), and
`"config_finding": null` (`accounts.yaml` is present and loads). The
daemon journals a non-null finding as `account_stores.config_finding` at
start and on the maintenance tick, once per change.

### 5. Repoint the shell function (operator)

`~/.zshrc` defines a `claude` function that sets `CLAUDE_CONFIG_DIR` to
`~/.claude-max-c` or `~/.claude-max-d` by working directory, plus
`claude-max-a`/`claude-max-b` aliases naming launch directories. Ad-hoc
sessions therefore run (and `/login`) inside directories managed seats
launch on. Point the function and aliases at a directory no seat uses (for
example `~/.claude-personal`), and never at `~/.claude-accounts/*`. This
runbook does not edit the file.

### 6. Restart

None. `config/accounts.yaml` is loaded afresh by every watchdog tick,
every renewal tick and every CLI command. Activation of this candidate
restarts the daemon once as usual.

### 7. Rollback

BEFORE deleting the file: move any seat that is mirrored from a stored
login back onto a seat destination, or log it in. Otherwise it keeps its
access token only until it expires and is then excluded `unknown_alias`
by renewal.

Then delete `config/accounts.yaml`. Every directory is a writable seat
again, exactly as before. `account_alias.bound` rows stay in the journal
and are inert.

## Using a stored login to repair a seat

This is a FULL account switch on a live seat, with the same interruption
a watchdog switch causes (the adoption barrier through cmux), plus one
native turn in the stored-login directory. It is optional,
operator-approved, and done one seat at a time.

When a launch directory ends up on the WRONG account, its seat can be
re-mirrored from its own account's stored login without a new login (a
seat already on that same account refuses `same_account`; a logged-out
seat has not been tried through this path):

```bash
<LAUNCHER> account-switch begin --cell-id <cell> --session-id <session> \
  --worker-generation <n> --source-alias max-a \
  --destination-alias max-a --destination-kind canonical
```

This writes the SEAT directory only (access-only), preserves the seat's
previous complete credential in the vault, and from then on the renewal
owner keeps the mirror fresh as described under D-O2.

## What the interim does NOT fix

Identity mixing between LAUNCH directories remains:

1. A watchdog switch overwrites seat X's launch directory with an
   access-only token of whatever account launch directory Y holds NOW
   (X's previous complete login survives only in the vault).
2. Y is itself a mutable seat directory: if Y was already switched or
   `/login`-ed to another account, X inherits Y's current account. The
   probe verifies Y's current identity, not the account alias Y is
   supposed to be.
3. The live `max-a`/`max-b`/`max-d` duplicate (three launch directories,
   one identity) is not repaired by this candidate. Only a per-seat
   canonical-destination switch (section above) or a login repairs it.
4. Any `/login` in a seat pane, or through the `~/.zshrc` `claude`
   function, still replaces a launch directory's login.

Seat-private stores (the durable fix, separate step) remove all four.

Known limit (INFRA-388, follow-up, not changed here): renewal appears to
have no retry bound or backoff for a source whose native turn keeps
failing -- one minimal-model turn per ~30 s tick. Under the interim it is
reachable only after an explicit canonical-destination switch.
