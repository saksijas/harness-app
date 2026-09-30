# INFRA-416 (INFRA-406 S3) - candidate notes

The passive duplicate-identity notice: `src/hermes_orchestrator/identity_notice.py`.

This lane was written on top of INFRA-413 (INFRA-406 durable, slice 1)
and its notes lived in that branch's
`docs/infra-406-durable-candidate-notes.md`. Reviewer correction
`372df6cc` packet 1 unstacked it: the branch is now rebased onto `main`
and owns its own notes file. Nothing of INFRA-413's is copied here - see
**Correction `372df6cc` packet 1** at the end for exactly which symbols
were replaced by `main`'s own, and what that changes.

## S3 - the duplicate-identity notice (`identity_notice.py`)

**The problem, in the operator's words.** Three aliases were one
account, so "five subscriptions" were really three, and capacity and
spend were decided on a count that was never true. Sharing a
subscription across lanes is PERMITTED - so the runtime's job is to
*know*, not to refuse.

**The contract.** On the daemon's existing credential maintenance tick
(`cli._identity_notice_tick`, rate-limited on its own
`IDENTITY_NOTICE_INTERVAL_SECONDS` = 300 s, composed under the same
`suppress(Exception)` as the tick's other non-gating diagnostic, daemon
only), read ONE login DOCUMENT per alias - the directory
`config/profiles.yaml` registers for it, which on `main` is the single
directory that alias has: where its native `/login` writes, and what
`account-switch audit-stores` reads for store kind `seat`. Fingerprint
`oauthAccount.accountUuid` with the SAME
`account_switch._identity_fingerprint` that `audit-stores`'
`shares_identity_with` compares, and group. NO second directory is ever
consulted - not a historical one, not a canonical
`config/accounts.yaml` one (a canonical store and a seat store are two
directories of ONE alias, never two subscriptions, which is why
`audit_stores` also groups within one kind). Every group of more than
one DISTINCT alias raises ONE `OperatorDecisions.raise_request` of
category `credential_identity_duplicate`, with `request_key` derived
from the sorted ALIAS NAMES (never from the fingerprint). The
pending-`request_key` partial unique index (migration 0061) is the whole
dedup: the same duplicate seen every five minutes forever is one row,
across ticks and across processes. No new table, no new column, no new
event, no epoch.

**The one state, and what clears it.**

| State | Who sees it | What clears it |
|---|---|---|
| Two or more aliases' stored logins are one account | one pending, non-gating operator decision naming the aliases; `account-switch audit-stores` already names the same group in `shares_identity_with` | a native `/login` of another account in that alias's own directory - reach it with the `claude-<alias>` shell function from `claude-shell-init`. Nothing else changes what the scan reads: `seat-store reseed --replace-login` is not on `main` at all, and `verify-account` binds a directory's own login and never gives an alias another account. Then the next tick reads every alias the notice names, finds no duplicate and resolves the decision itself with the fixed `cleared` answer (`OperatorDecisions.resolve_in`'s pending-only compare-and-swap, the same cure-the-blocker route `coordinator_actions.resolve_cured_merger_actions_in` uses), which leaves the key raisable again if the same aliases share later. The other way out is ANSWERING it in the inbox, "deliberate" included: the key's newest resolved row then carries an answer other than `cleared`, and it is never raised again even while the aliases keep sharing (`identity_notice._answered_notices`). Shared subscriptions are permitted, so a permitted configuration is named once and then stays quiet. |

**What it deliberately does not do.**

- It never runs an identity turn, never launches `claude`, never spawns
  any subprocess, and never reads a credential store or a Keychain item.
  A document read is its entire I/O, and a test installs guards on
  `subprocess`, `os.posix_spawn/fork/system`, `os.exec*`, `os.spawn*`,
  `pty.fork`, `asyncio.create_subprocess_*`,
  `SecurityCommandCredentialStore` and `Keychain` that fail if any of
  them is touched.
- It reads exactly ONE directory per alias. Correction `3875c832` F1
  deleted a three-directory scan that attributed a historical login to
  an alias and could raise a notice no clearing command could cure; the
  invariant survives the restack as "only the REGISTERED directory of an
  alias is read", proven by a test that puts a shared account in a
  second directory per alias and asserts nothing at all happens.
- It never gates anything. Its category is in
  `NON_GATING_DECISION_CATEGORIES` (one line, the INFRA-402 seam), proven
  through the same entry points INFRA-402's own tests use:
  `ProjectCellService.dispatch` and both candidate publication commands
  run identically with the notice pending.
- It wakes no lane when it is answered: it belongs to no turn, so its
  category is also in `LANELESS_DECISION_CATEGORIES`, and both
  `DecisionInbox.resolve` and `DecisionInbox.reconcile` step over it the
  way they already step over a Merger coordinator action (INFRA-339).
- It never refuses, never rewrites a document, never re-points an alias,
  and never writes at all when there is no duplicate and no pending
  notice (whole-row + event-count proof across two ticks).
- It says nothing about a missing, unreadable or malformed document -
  no finding, no event: an alias with no readable identity is simply not
  compared. Nor does an unreadable document ever CURE a notice: a
  resolution needs positive evidence, so `scan_identities` also answers
  which aliases it actually read, and a pending notice is resolved only
  when every alias its `request_key` names was read this pass and they
  no longer share an identity. A transient read failure is "no news",
  never "cured" - otherwise the notice flaps resolved/re-raised, one new
  durable row per flap.
- It appends exactly two kinds of journal entry, each in the SAME
  transaction as the row it describes: `operator_decision.raised` when a
  notice is created (`decision_inbox.raised_event`, the entry every other
  raised decision gets) and `credential_identity_notice.resolved` when
  the tick resolves one by itself, carrying `resolved_by` (the
  `coordinator_action.resolved` shape). The compare-and-swap accepts no
  actor but `operator`, so the resolved event plus the fixed `cleared`
  answer are what distinguish the tick's own resolution from an
  operator's; an operator's answer is never overwritten and journals
  nothing.
- It adds no grouping of its own to `audit-stores`, and `audit-stores`
  adds none to it: the GROUPING is one pure helper,
  `account_switch.identity_groups`, which both `audit_stores` (per store
  kind) and `scan_identities` call, so the two detectors cannot disagree
  about which aliases are one account. The notice does NOT call
  `audit_stores` itself: per store that reads the Keychain credential
  and awaits an identity probe that spawns a subprocess, which is wrong
  for a 300 s daemon tick and outside this notice's "no credential
  store, no subprocess" boundary. Only the pure grouping is shared.
- No email, account uuid, organization id, fingerprint or token can reach
  an event, a decision column, a log line or an exception: the
  fingerprint is a grouping key INSIDE `scan_identities` and is not even
  carried on `DuplicateIdentity`, because nothing downstream can act on
  it. A scanner test asserts every identity string AND its fingerprint
  over every row, both streams and an exception text.

**How it is listed and answered.** The notice belongs to no configured
project: its inbox coordinates are the constants `issue_id
credential-stores` / `project_key hermes` / `cell_id daemon` /
`session_id credential-maintenance`, which name the maintenance tick
rather than a piece of work. So it is answered through the GLOBAL,
UNFILTERED inbox route:

```
hermes-orchestrator hermes-command --json '{"intent": "pending_operator_decisions"}'
hermes-orchestrator hermes-command --json '{"intent": "apply_operator_decision",
  "decision_id": "<id>", "status": "approved", "answer": "deliberate",
  "source_message": "operator: these lanes share one subscription"}'
```

A per-project listing (`"project_key": "demo"`) steps over it by design -
a real project key would file a runtime-wide fact in one project's
inbox, which is the wrong inbox for it. (It would NOT change the
dashboard's `decisions N pending` line: that count
(`dashboard_sources.py:1946-1950`) has neither a project nor a category
predicate, so this notice is counted there whichever key it carries -
the same shape `response_watchdog_uncertain` already has. Its
`URGENCY_LOW` keeps it out of the "next" slot while anything else is
pending, and `GATING_PENDING_DECISION_SQL` still excludes it from every
gate.) One test lists and answers it through exactly these two
commands.

## Earlier critiques that shaped it

- **B-1, the notice names only what can clear it.** The scan reads
  STORED logins only, so `seat-store reseed --replace-login` and
  `verify-account --kind canonical` could never clear it; both are
  deleted from `identity_notice.CLEARING_COMMANDS`, the question text
  and the table above. What remains: a native `/login` in the alias's
  stored-login directory, or the "deliberate" answer.
- **B-2, a growing group is never "gone".** A pending notice is
  resolved only when its own aliases are no longer one account:
  {a, b} -> {a, b, c} leaves the {a, b} notice pending beside the new
  one (no "superseded" state), and both resolve once the logins really
  differ. The predicate this critique landed - "any current duplicate
  still contains TWO OR MORE of the pending notice's aliases" - was too
  weak in the other direction and is corrected by `3875c832` packet 2c
  below: it is now a SUBSET test.

## Corrections after review (`3875c832`)

Reviewed sha `78f2ccba`; four packets, all Important. Packet -> change
-> test -> the Reviewer's probe before and after.

- **Packet 4 - a superseded copy of another candidate, and a regression
  fixed in the wrong lane.** This branch stacked INFRA-413 at
  `b735db2a`, two resubmissions behind the queue's head, so about 81% of
  its diff was a stale copy of another open candidate and carried that
  candidate's `tests/test_cli.py` regression; the branch had then fixed
  the two `_FakeBootstrap` doubles HERE, leaving two open candidates with
  divergent copies of that file. Remedy: the double fix is reverted here
  (`9cfd4764`) and made on INFRA-413's own branch, where the `cli.py`
  change that causes it lives, and this branch re-merges the CURRENT
  INFRA-413 head `c5a57d1c` (`2fec345a`). **This candidate is
  deliberately stacked on INFRA-413 at `c5a57d1c` and cannot merge
  before it:** `identity_notice.py` imports `LaunchProfiles` and
  `registry_for_stored_logins`, neither of which is on main. Tests:
  `tests/test_cli.py::test_open_rotation_collaborators_composes_bootstrap_with_managed_repo_paths`
  and `::test_open_rotation_collaborators_agrees_bootstrap_and_seat_paths_on_lead_worktree`
  now pass on BOTH heads, from one identical copy of the file.
- **Packet 1 - answering "Deliberate" re-raised the notice on the next
  tick, forever.** The dedup read PENDING rows only, so the operator's
  own answer freed the partial unique index and every later tick filed
  another decision for the same PERMITTED condition - today's live state
  (four aliases, one stored login) would have nagged every five minutes
  for ever. Change: `_answered_notices` (`identity_notice.py:341`) reads
  the newest RESOLVED row per request key, by `rowid` (insert order IS
  resolution order, because only one row per key may be pending), and
  the raise loop skips a key whose answer is anything other than
  `cleared` (`identity_notice.py:437`); the tick's own automatic
  `cleared` resolution still leaves the key raisable, because the same
  aliases sharing again later is real news. The report names those keys
  `answered`, not `already_pending` - no row of theirs is pending.
  Tests: `tests/test_identity_notice.py::test_an_operators_own_answer_is_never_re_raised`
  asserted statuses `['approved', 'pending']`, the OPPOSITE of its own
  name; it now asserts exactly ONE row, and a byte-identical whole-table
  dump, across five ticks after a "deliberate" answer. Three texts that
  described the old behaviour are corrected: the module docstring's "two
  things end it", the S3 clearing table above, and the contract table.
  Probe `test_probe_a_deliberate_answer_is_re_raised_every_tick`: before,
  `AssertionError: 4 decision rows for ONE permitted, answered
  condition`. After, it fails EARLIER, at its own line 26
  (`assert len(pending) == 1`, second loop iteration): the probe resolves
  the pending row on every one of three iterations, so iterations 2 and 3
  require the notice to be RE-RAISED after a "deliberate" answer, which
  is the defect this packet orders fixed, while its closing assertion
  requires exactly one row - the two cannot both hold, and three
  resolutions of three distinct pending rows can only leave three rows.
  The probe's intent - one row after a "deliberate" answer - is proven
  by the test named above and by the probe's own body with `range(3)`
  changed to `range(1)`, which passes. The Reviewer's file was not
  edited.
- **Packet 2a - raising wrote no journal entry.** The raise called
  `OperatorDecisions.raise_request` directly, so a notice could exist
  with nothing in the journal behind it, against the ticket's Outcome
  ("journals it") and acceptance 1 ("one journal entry and one pending
  decision"). Change: the raise now runs `raise_request_in` inside the
  tick's own transaction and appends ONE `operator_decision.raised`
  entry in it (`identity_notice.py:450`), so row and entry are one
  durable effect; a concurrent tick that loses the pending-`request_key`
  index rolls back both. The entry's shape is factored out of
  `DecisionInbox.raise_request` as `decision_inbox.raised_event`
  (`decision_inbox.py:61`) - one definition, the same entry every other
  raised decision gets, coordinates only (no identity, no fingerprint,
  no alias list). Test:
  `tests/test_identity_notice.py::test_raising_a_notice_journals_exactly_one_entry`
  (full entry shape, plus the identity-string scan). Probe
  `test_probe_c_raising_a_notice_journals_nothing`: before `PENDING 1
  EVENTS []`; after, passes.
- **Packet 2b - acceptance 2 is DESCOPED, not built.** The criterion is
  "a stored identity that changes without a login event -> one decision;
  a change accompanied by a login event -> none". It is a SECOND
  detector about a different fact (one alias's identity over TIME, not
  two aliases at one instant), and this lane cannot build it honestly:
  (i) nothing in the runtime journals a native `/login` of a
  stored-login directory - the native client rewrites `.claude.json`
  with no event at all - so "accompanied by a login event" has no
  observable event today for the class of directory this notice reads;
  the nearest events, `account_switch.superseded_by_login` and
  `seat_store_changed_by_login`, are about a SEAT store during a switch;
  (ii) the durable per-alias identity `audit_stores` compares against is
  the newest `account_alias.bound` event
  (`account_switch._latest_alias_binding`, `account_switch.py:2658`),
  which only `verify-account` ever writes, and no live seat alias is
  required to have one - with no binding there is nothing to compare;
  (iii) detecting "changed since last tick" without a binding means the
  notice must WRITE a last-seen fingerprint per alias on every tick,
  turning a read-only pass into a writer and adding a durable record
  plus a second decision class whose clearing command is undefined.
  **What the lead must get descoped in the tracker**, verbatim:
  "Acceptance 2 (a stored identity that changes without a login event ->
  one decision; a change accompanied by a login event -> none) is not in
  INFRA-416. INFRA-416 delivers acceptance 1 only: one deduplicated,
  journaled, non-gating decision per group of aliases whose STORED
  logins are one account. Acceptance 2 needs two things INFRA-416 does
  not have: a durable per-alias record of the last-seen stored-login
  fingerprint (or a required `account_alias.bound` binding for every
  seat alias), and a journaled 'a stored login was changed on purpose'
  event, since a native /login is invisible to the runtime today. Track
  it as its own issue."
  Status: DESCOPED. Operator decision `9eb5a807` = Option 1 (2026-09-22):
  bullet 2 is removed from INFRA-416 on the ticket and tracked as its own
  issue, INFRA-456. This candidate implements packet 1 of correction
  `372df6cc` only. The rebased history no longer descends from the
  reviewed head `73893458`; an `ours` merge of that head records the
  ancestry for the correction binding without taking its (INFRA-413
  stacked) content.
- **Packet 2c - a changed group left two pending decisions for one
  condition.** The guard kept a key pending while ANY TWO of its aliases
  still shared, so once max-c left {a, b, c} that notice stayed pending
  for ever beside {a, b}, still naming max-c - two notices for one
  condition, and the stale one unclearable by any command. Change: a
  pending key survives only while its aliases are a SUBSET of a current
  group (`identity_notice.py:464`); otherwise it resolves through the
  one existing resolution path, with the fixed `cleared` answer, and the
  message and `next_action` are true in both cases ("the stored logins
  of every alias it names were read, and they are no longer one
  account"; "any aliases that do still share an account are named by
  their own notice"). No new status and no second state machine. Test:
  `tests/test_identity_notice.py::test_a_group_that_changes_leaves_exactly_one_pending_notice`.
  Probe `test_probe_d_group_changes_leave_stale_pending_notices`:
  before, both `credential_identity_duplicate:max-a,max-b` and
  `...:max-a,max-b,max-c` pending; after, passes.
- **Packet 3 - the first detector was dead, and these notes said it
  worked.** `audit_stores` already computed `shares_identity_with`, but
  its comparison counted only another store whose kind is `canonical`,
  and live there is no `config/accounts.yaml` and every store is kind
  `seat`, so it answered `[]` for every alias. Change: the existing
  predicate is REPAIRED, not doubled - stores are compared WITHIN one
  kind (a canonical store and a seat store are two directories of one
  alias, never two subscriptions) and the canonical-only guard is gone
  (`account_switch.py:8173-8188`) - and the grouping itself is now one
  pure helper, `account_switch.identity_groups`
  (`account_switch.py:582`), shared with `scan_identities`
  (`identity_notice.py:245`). The notice deliberately does NOT consume
  `audit_stores` as-is: per store that reads the Keychain credential and
  awaits an identity probe that spawns a subprocess, which is wrong for
  a 300 s tick and outside this notice's "no credential store, no
  subprocess" boundary. The claim that audit-stores "already names the
  same group" was false at the reviewed sha and is corrected above.
  Test: `tests/test_account_switch.py::test_audit_stores_names_two_seat_kind_stores_that_are_one_account`
  (two seat stores, one login artifact, each naming the other; passive -
  the credential store is empty, so no probe is reached). Probe
  `test_probe_b_existing_detector_is_dead_for_seat_kind`: before,
  `'max-b': (fingerprint, [])`; after, passes.

## Independent critique of `9dc9b213`: what it changed

- **MINOR-2, a notice whose alias leaves `profiles.yaml` never
  self-resolves.** The resolution needs
  `scan.read_aliases.issuperset(aliases)`, which a deleted alias can never
  satisfy, while the row's own question said "the one fix is a native
  /login". Change: one clause in `DecisionRequest.facts` saying such a
  row then ends only by being answered. The clearing route
  (`apply_operator_decision`) was already true and unchanged. Test:
  `tests/test_identity_notice.py` (whole file).
- **MINOR-3, the notice is counted in the global `decisions N pending`
  line.** Confirmed: `dashboard_sources.py:1946-1950` has no category and
  no project predicate. NOT fixed here -- it is a pre-existing shape this
  lane does not touch (`response_watchdog_uncertain` already has it), the
  notice is `URGENCY_LOW` and non-gating, and filtering that count is a
  dashboard change of its own.
- **DOC-UNTRUE-1, the "photon's N pending blockers" justification.** The
  claim that a real project key would inflate that count is false for the
  reason above. Change: the "How it is listed and answered" paragraph now
  gives the true reason (a runtime-wide fact does not belong in one
  project's inbox) and states what the count actually does.
- **BLOCKER-1 (two `tests/test_cli.py` doubles red on the stacked head)
  no longer applies.** It was INFRA-413's `ProfileBootstrap(layout=...)`
  wiring reaching this branch through the stack. With the stack gone
  (packet 1 below) this branch does not touch `tests/test_cli.py` at all.

## Correction `372df6cc` packet 1 - the restack onto `main`

Reviewed sha `73893458`. The packet: *"INFRA-416's PR merges only
reviewed code: its head is either rebased onto main (identity-notice
change alone) or stacked on an INFRA-413 head that has been approved."*
The reviewed head was stacked on INFRA-413 at `c5a57d1c`, which was
itself returned with four packets, and it conflicted with `main` in
`src/hermes_orchestrator/operator_decisions.py`. Lead decision: rebase
onto CURRENT `main`, independent of INFRA-413, which is under rework
again. This section supersedes the "deliberately stacked on INFRA-413
and cannot merge before it" statement in packet 4 above.

**What was rebased.** The lane's own commits were replayed onto `main`
with `git rebase --onto`; every commit that came from `main` or from
INFRA-413 through the two merges (`9202ea00`, `9dc9b213`, `2fec345a`)
and the `origin/main` merge (`1d330f7b`) is gone, because the new base
already has main's and does not have 413's. Two of the lane's own
commits were dropped as an exact revert pair: `ee36bb87` (the
`_FakeBootstrap` doubles) and `9cfd4764` (returning that fix to
INFRA-413, packet 4) cancel to nothing on `tests/test_cli.py`, and with
413 unstacked there is no `layout=` keyword to tolerate. `src/` and
`tests/test_identity_notice.py` are otherwise byte-identical to the
reviewed head apart from the one adaptation commit below.

**The one conflict with `main`, resolved hunk by hunk.**
`operator_decisions.py`: `main` had gained INFRA-421's
`lead_binding_lost` in `NON_GATING_DECISION_CATEGORIES` while this lane
added `credential_identity_duplicate` to the same one-line literal.
Resolved as the UNION of the two - both members, both doc comments kept
in issue order - not by taking either side. `GATING_PENDING_DECISION_SQL`
sorts the set when it builds its `NOT IN`, so the literal's order is
cosmetic. No other file conflicted.

**The three INFRA-413 symbols, and the `main` equivalents that replaced
them.** The Reviewer's evidence for the stack was that
`identity_notice.py` imports symbols that exist only on the 413 branch.
All of them are gone; no 413 code was copied.

| INFRA-413 symbol | Replaced by, on `main` |
|---|---|
| `profiles.LaunchProfiles` (the `slots` + `layout` + `registry` bundle `config/seats.yaml` introduces) | `profiles.ProfileRegistry` - the `config/profiles.yaml` registry `main` already has |
| `profiles.registry_for_stored_logins(slots, layout)` | `ProfileRegistry.profiles` read directly |
| `cli.load_launch_profiles(path)` | `cli._load_profile_registry_or_none(settings)` - `main`'s own best-effort loader, which answers `None` for an absent or unparsable `config/profiles.yaml`; the tick then returns an empty report |
| `cli.SEAT_STORE_SEED_INTERVAL_SECONDS` (the seat-store re-seed's rate limit, 413's neighbour step) | `cli.IDENTITY_NOTICE_INTERVAL_SECONDS = 300.0`, this step's own constant - same value, no borrowed neighbour |

`account_switch.identity_groups` is NOT a 413 symbol: it is this lane's
own packet-3 repair, and it replayed onto `main` unchanged (72 changed
lines, identical to the reviewed head).

The registry substitution is behaviour-identical rather than a
re-design. `registry_for_stored_logins` returns `slots` UNCHANGED
whenever the seat layout is disabled or refusing, and `main` has no
`config/seats.yaml` at all, so on `main` that call has always evaluated
to exactly the `profiles.yaml` registry the scan now reads directly. One
directory per alias, the same one - and on `main` it is both where that
alias's native `/login` writes and what `audit-stores` reads for store
kind `seat`, so the clearing command the notice names is true here.
When INFRA-413 lands, the single line to change is the registry the
scan reads; the docstrings say so at both sites.

**What the restack COSTS, stated plainly.** Two tests are gone, because
the property they asserted does not exist on `main`:
`test_a_switched_seat_directory_can_never_raise_a_notice` and
`test_two_stored_logins_on_one_account_are_one_notice_with_seats_enabled`
asserted the STORED-login / seat-private split `config/seats.yaml`
creates. They are replaced by the two tests that carry the same defect's
fix on `main` - `test_only_the_registered_directory_of_each_alias_is_read`
and `test_the_registered_directories_alone_decide_the_group` - which put
a shared account in a SECOND directory per alias (the shape a historical
or seat-private document takes) and assert that only the REGISTERED
directory decides. The consequence to accept: on `main` an account
switch that re-points a seat is visible to this scan, because on `main`
a seat's own directory IS its stored login. That is not the F1 defect
(the notice is curable there by a `/login`, and "deliberate" answers it
for good), but it is a real difference from the reviewed behaviour and
it disappears when INFRA-413 lands. `tests/test_seat_store.py`, one of
the three suites the correction names as required, is INFRA-413's file
and does not exist on `main`.

**The review contract for the notice's two write operations** (unchanged
by the restack; stated here because the packet asks for it):

*Raise.* Entry point `identity_notice.notice_duplicate_identities`,
reached only from `cli._identity_notice_tick` on the daemon's credential
maintenance tick. Identity checks before any write: every alias's
document must have been READ this pass (an unreadable one is skipped,
never guessed); a group must hold more than one DISTINCT alias; the
`request_key` is derived from the sorted alias names alone. State
change: one `operator_decisions` row (status `pending`, category
`credential_identity_duplicate`, urgency `URGENCY_LOW`) plus ONE
`operator_decision.raised` journal entry, both inside the tick's own
transaction, so a concurrent tick that loses the pending-`request_key`
partial unique index rolls back both. Replay: the second and every later
tick over the same condition writes NOTHING - the index refuses the
duplicate row and the report calls the key `already_pending`. Refusal:
a key whose newest RESOLVED row carries an answer other than `cleared`
is never raised again (reported as `answered`), and nothing at all is
written when there is no duplicate and no pending notice.

*Resolve.* Same entry point, same tick, same transaction. Identity
checks: every alias the pending `request_key` names must have been read
this pass (positive evidence - a missing or malformed document is "no
news", never "cured"), and those aliases must no longer be a SUBSET of
any current group. State change: `OperatorDecisions.resolve_in`'s
pending-only compare-and-swap sets the fixed answer `cleared`, plus one
`credential_identity_notice.resolved` entry carrying `resolved_by`.
Replay: the compare-and-swap matches `status = 'pending'` only, so a
second pass over an already-resolved row changes nothing and journals
nothing. Refusal: an operator's own answer is never overwritten (the
row is no longer pending), and resolving wakes no lane -
`LANELESS_DECISION_CATEGORIES`, the INFRA-339 precedent. The key stays
raisable after an automatic `cleared`, because the same aliases sharing
again later is real news.

**Verification on the rebased head.** `tests/test_identity_notice.py`
25 passed; `tests/test_account_switch.py tests/test_operator_decisions.py
tests/test_decision_inbox.py` 222 passed; `tests/test_cli.py
tests/test_profiles.py tests/test_cells.py` 1129 passed, 2 failed -
`test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`
and `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`,
both of which fail identically on a clean `origin/main` checkout (host
environment, not this lane). `ruff check` clean on every changed file.
