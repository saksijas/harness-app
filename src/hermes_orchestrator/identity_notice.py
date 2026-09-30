"""INFRA-406 S3: notice, once, that two aliases are ONE account.

The incident this exists for: three launch aliases were logged in to a
single account, so a runtime that counted five subscriptions really had
three, and every capacity and spend decision was made on that false
count. Sharing a subscription across lanes is PERMITTED -- so this is a
notice, never a refusal.

What it does, in one sentence: on the daemon's existing credential
maintenance tick, read each alias's STORED login document -- ONE
directory per alias, the same ``.claude.json``
``oauthAccount.accountUuid`` ``account-switch audit-stores`` already
reads -- fingerprint it with the SAME
:func:`~hermes_orchestrator.account_switch._identity_fingerprint`
``shares_identity_with`` compares, and raise ONE non-gating operator
decision per distinct group of aliases that share an identity.

What it deliberately does NOT do:

* it never runs an identity turn, never launches ``claude``, never
  spawns any subprocess and never reads a credential store or a
  Keychain item -- a document read is its entire I/O;
* it never gates dispatch, candidate submit, targeting or a launch: its
  category is in
  :data:`~hermes_orchestrator.operator_decisions.NON_GATING_DECISION_CATEGORIES`
  (the INFRA-402 seam), so every work gate steps over it;
* it reads exactly ONE directory per alias -- that alias's STORED
  login, ``profiles.registry_for_stored_logins``: the
  ``config/accounts.yaml`` canonical directory when ``config/seats.yaml``
  is enabled, the ``config/profiles.yaml`` directory otherwise. Never
  the seat-private LAUNCH directory (INFRA-413), which an intended
  account switch rewrites, and never a second, third or historical
  directory: correction 3875c832 F1 deleted a three-directory scan that
  attributed a historical login to an alias and made an intended switch
  raise a notice nothing could cure;
* it raises nothing per tick -- the ``request_key`` below plus the
  partial unique index on pending ``request_key`` (migration 0061) make
  it exactly one row per distinct duplicate, across ticks AND across
  processes; and once the operator has ANSWERED a key it is never
  raised again (:func:`_answered_notices`), so a permitted
  configuration is named once and then stays quiet;
* it invents no aggregate, no epoch and no "cleared" state machine: the
  decision row IS the state. It appends exactly two kinds of entry, each
  in the SAME transaction as the row it describes:
  :data:`NOTICE_RAISED_EVENT` (``decision_inbox.raised_event``, the
  entry every raised decision gets) when a notice is created, and
  :data:`NOTICE_RESOLVED_EVENT` when the tick resolves one by itself --
  so an automatic resolution is distinguishable from an operator's
  answer (the compare-and-swap can record no actor but ``operator``) --
  the same shape and the same ``resolved_by`` field
  ``coordinator_actions`` uses;
* it wakes nothing when it is answered -- its category is also in
  :data:`~hermes_orchestrator.operator_decisions.LANELESS_DECISION_CATEGORIES`,
  because its cell/session name the maintenance tick rather than a live
  turn (the same reasoning as a Merger coordinator action, INFRA-339).

No identity value ever leaves the process. The ``request_key`` is
derived from the ALIAS NAMES only (never the fingerprint), so the same
duplicate keeps one stable row even while the shared account changes.

Two things end it, both for good (see :data:`CLEARING_COMMANDS`):

* a native ``/login`` of another account in one alias's STORED-LOGIN
  directory -- the next tick then sees no duplicate and resolves the
  pending decision the way
  ``coordinator_actions.resolve_cured_merger_actions_in`` resolves an
  action whose blocker was cured, recording the fixed
  :data:`NOTICE_RESOLVED_ANSWER`. That leaves the key raisable, because
  the same aliases sharing again later is real news;
* the operator ANSWERING the decision -- with any answer of their own,
  "deliberate" included. The key is then never raised again, even while
  the aliases keep sharing: the question was asked and answered, and
  sharing a subscription is permitted (correction 3875c832 packet 1 --
  this used to re-raise on every tick, forever).

Nothing that rewrites a SEAT store can clear it, because the scan never
reads one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.account_switch import (
    ClaudeJsonUsageCache,
    _identity_fingerprint,
    identity_groups,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import raised_event
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.operator_decisions import (
    URGENCY_LOW,
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.profiles import ProfileRegistry

#: The decision category. Listed in
#: :data:`~hermes_orchestrator.operator_decisions.NON_GATING_DECISION_CATEGORIES`
#: -- a pending row of it holds no work anywhere.
IDENTITY_DUPLICATE_CATEGORY = "credential_identity_duplicate"

#: The inbox coordinates of a notice that belongs to no issue: it is
#: about the runtime's credential stores, not about a piece of work.
NOTICE_ISSUE_ID = "credential-stores"
NOTICE_PROJECT_KEY = "hermes"
NOTICE_CELL_ID = "daemon"
NOTICE_SESSION_ID = "credential-maintenance"

#: The one event this module appends: the tick resolved a notice by
#: itself because the duplicate it named is gone. Same shape as
#: ``coordinator_actions.resolve_cured_merger_actions_in``'s
#: ``coordinator_action.resolved``, including ``resolved_by``.
NOTICE_RESOLVED_EVENT = "credential_identity_notice.resolved"

#: What ``resolved_by`` says. No alias, no identity, no fingerprint --
#: just which pass resolved it.
NOTICE_RESOLVED_BY = "daemon credential maintenance tick"

#: The fixed answer an automatic resolution records. An operator's own
#: answer is anything else, and is never overwritten -- and, correction
#: 3875c832 packet 1, a request key whose newest resolved row carries
#: any OTHER answer is never raised again: the operator has spoken about
#: exactly this group of aliases, and re-raising it every tick would
#: nag forever about a PERMITTED configuration.
NOTICE_RESOLVED_ANSWER = "cleared"

#: The journal entry a raise appends, in the SAME transaction as the row
#: (``decision_inbox.raised_event`` builds it -- one definition, shared
#: with every other raised decision).
NOTICE_RAISED_EVENT = "operator_decision.raised"

#: The ONE step that changes what the scan reads, so the one step that
#: clears this notice (final critique, B-1). ``seat-store reseed
#: --replace-login`` rewrites a SEAT store the scan never reads, and
#: ``verify-account`` binds a directory's OWN login and never gives an
#: alias another account, so neither is named. The other way out is the
#: "deliberate" answer: shared subscriptions are permitted.
CLEARING_COMMANDS = (
    "a native /login of another account in that alias's STORED-LOGIN "
    "directory: run the claude-<alias> shell function "
    "(`hermes-orchestrator claude-shell-init`), which opens the alias's "
    "stored-login directory, and type /login there",
)


@dataclass(frozen=True, slots=True)
class DuplicateIdentity:
    """Two or more DISTINCT aliases whose STORED login documents carry
    one account identity, named by ALIAS only.

    The identity that grouped them never leaves
    :func:`scan_identities`: nothing downstream can act on it, so
    nothing downstream is given it.
    """

    aliases: tuple[str, ...]

    @property
    def request_key(self) -> str:
        """The dedup key: the sorted alias names, never the identity.

        A group that gains or loses an alias is a DIFFERENT duplicate
        and gets its own row; the same group re-seen every five minutes
        forever gets exactly one.
        """

        return f"{IDENTITY_DUPLICATE_CATEGORY}:{','.join(self.aliases)}"


@dataclass(frozen=True, slots=True)
class IdentityNoticeReport:
    """What one pass did, in request keys (no identity, no ids)."""

    raised: tuple[str, ...] = ()
    already_pending: tuple[str, ...] = ()
    resolved: tuple[str, ...] = ()
    #: Keys the operator has already answered (their newest resolved row
    #: carries an answer other than :data:`NOTICE_RESOLVED_ANSWER`), so
    #: this pass deliberately raised nothing for them. Not
    #: ``already_pending``: no row of theirs is pending.
    answered: tuple[str, ...] = ()

    @property
    def wrote(self) -> bool:
        return bool(self.raised or self.resolved)


@dataclass(frozen=True, slots=True)
class IdentityScan:
    """One pass over the STORED logins: what it found, and what it was
    actually able to READ.

    ``read_aliases`` is the positive evidence a resolution needs. An
    alias whose document is missing, unreadable or malformed is absent
    from it, which means "no news" -- never "cured".
    """

    duplicates: tuple[DuplicateIdentity, ...] = ()
    read_aliases: frozenset[str] = frozenset()


def scan_identities(
    profiles: ProfileRegistry,
    *,
    read_account_uuid: Callable[[Path], str | None] | None = None,
) -> IdentityScan:
    """Read ONE directory per alias -- its STORED login -- and group.

    The directory is each profile's ``config_dir`` -- the caller passes
    ``profiles.registry_for_stored_logins``, so it is where the alias's
    native ``/login`` (the ``claude-<alias>`` shell function) writes. No
    second directory is consulted -- not a historical one, not the
    seat-private launch one (a stored login and a seat store are two
    directories of ONE alias, never two subscriptions, which is why
    ``audit_stores`` also groups within one kind).

    Pure and passive: one read of each existing login document, nothing
    else. A missing, unreadable or malformed document is skipped in
    silence -- ``ClaudeJsonUsageCache`` answers ``None`` for all three
    -- and an alias with no readable identity simply is not compared.
    """

    reader = read_account_uuid or ClaudeJsonUsageCache().read_login_account_uuid
    fingerprinted: list[tuple[str, str | None]] = []
    read: list[str] = []
    for profile in profiles.profiles:
        account_uuid: str | None = None
        with suppress(OSError, ValueError):
            account_uuid = reader(profile.config_dir)
        if not account_uuid:
            continue
        read.append(profile.alias)
        fingerprinted.append((profile.alias, _identity_fingerprint(account_uuid)))
    # Correction 3875c832 packet 3: the grouping itself is
    # ``account_switch.identity_groups`` -- the SAME helper
    # ``audit_stores`` groups its own stores with, so the two detectors
    # cannot disagree about which aliases are one account.
    return IdentityScan(
        duplicates=tuple(
            DuplicateIdentity(aliases=group) for group in identity_groups(fingerprinted)
        ),
        read_aliases=frozenset(read),
    )


def duplicate_identities(
    profiles: ProfileRegistry,
    *,
    read_account_uuid: Callable[[Path], str | None] | None = None,
) -> tuple[DuplicateIdentity, ...]:
    """Every group of >1 DISTINCT aliases whose STORED logins carry one
    account identity -- :func:`scan_identities` without its evidence."""

    return scan_identities(profiles, read_account_uuid=read_account_uuid).duplicates


def _request_for(duplicate: DuplicateIdentity) -> DecisionRequest:
    named = ", ".join(duplicate.aliases)
    commands = "; ".join(CLEARING_COMMANDS)
    return DecisionRequest(
        issue_id=NOTICE_ISSUE_ID,
        project_key=NOTICE_PROJECT_KEY,
        cell_id=NOTICE_CELL_ID,
        session_id=NOTICE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"The STORED LOGINS of aliases {named} are the SAME account, so "
            f"the runtime counts {len(duplicate.aliases)} lanes where there "
            "is one subscription. Sharing is permitted -- is this "
            "deliberate? If not, the one fix is a native /login of another "
            "account in one alias's stored-login directory."
        ),
        authority_reason=(
            "how many accounts the runtime really has is the operator's to "
            "state; the runtime may not re-point an alias at another account "
            "on its own"
        ),
        facts=(
            f"aliases whose STORED logins name one account: {named}",
            (
                "read passively from the ONE stored-login document of "
                "each alias; nothing else was read and nothing at all "
                "was written"
            ),
            f"what clears it: {commands}; or answering that it is deliberate",
            (
                "an alias named here that no longer appears in "
                "config/profiles.yaml cannot be read again, so this row "
                "then ends only by being answered"
            ),
        ),
        options=(
            DecisionOption(
                label="Deliberate: leave the aliases sharing one account",
                tradeoffs=(
                    "nothing changes; capacity for these lanes is one "
                    "subscription's, and this notice stays in the inbox "
                    "until it is answered or the duplicate goes away"
                ),
            ),
            DecisionOption(
                label="Unintended: give one alias its own account",
                tradeoffs=(
                    f"{commands}. The next maintenance tick finds no "
                    "duplicate and resolves this notice by itself"
                ),
            ),
        ),
        recommendation=(
            "Confirm it is deliberate (shared subscriptions are permitted), "
            f"or give one of the aliases its own login: {commands}"
        ),
        delay_impact=(
            "nothing is paused: this notice gates no dispatch, no candidate "
            "submit and no launch. Until it is answered the runtime's "
            "account count stays optimistic"
        ),
        paused_scope="nothing",
        urgency=URGENCY_LOW,
        category=IDENTITY_DUPLICATE_CATEGORY,
        request_key=duplicate.request_key,
    )


def _pending_notices(database: Database) -> dict[str, str]:
    """Pending notices of this category, by request key. A pure read."""

    rows = database.execute(
        "SELECT request_key, decision_id FROM operator_decisions "
        "WHERE status = 'pending' AND category = ? AND request_key IS NOT NULL",
        (IDENTITY_DUPLICATE_CATEGORY,),
    ).fetchall()
    return {str(row["request_key"]): str(row["decision_id"]) for row in rows}


def _answered_notices(database: Database) -> frozenset[str]:
    """Request keys the OPERATOR has answered. A pure read.

    Correction 3875c832 packet 1: the newest resolved row of a key, by
    ``rowid``. Insert order IS resolution order here, because the
    partial unique index on pending ``request_key`` (migration 0061)
    allows only one pending row per key at a time, so row N is always
    resolved before row N+1 exists.

    An answer of :data:`NOTICE_RESOLVED_ANSWER` is the TICK's own
    automatic resolution and leaves the key raisable again (the
    duplicate really went away, and a recurrence is news). Any other
    answer is the operator's, so the key is never raised again: the
    notice asked whether the sharing was deliberate and got an answer.
    """

    newest: dict[str, str | None] = {}
    rows = database.execute(
        "SELECT request_key, answer FROM operator_decisions "
        "WHERE status != 'pending' AND category = ? AND request_key IS NOT NULL "
        "ORDER BY rowid",
        (IDENTITY_DUPLICATE_CATEGORY,),
    ).fetchall()
    for row in rows:
        newest[str(row["request_key"])] = (
            None if row["answer"] is None else str(row["answer"])
        )
    return frozenset(
        key for key, answer in newest.items() if answer != NOTICE_RESOLVED_ANSWER
    )


def _aliases_of(request_key: str) -> tuple[str, ...]:
    """The aliases a pending notice names, back out of its own key."""

    _category, _, named = request_key.partition(":")
    return tuple(alias for alias in named.split(",") if alias)


def notice_duplicate_identities(
    database: Database,
    profiles: ProfileRegistry,
    *,
    read_account_uuid: Callable[[Path], str | None] | None = None,
) -> IdentityNoticeReport:
    """The ONE function the daemon's credential maintenance tick calls.

    Raises one non-gating decision per distinct duplicate that has none
    pending, and resolves a pending one whose duplicate is gone (the
    operator or an agent ran a clearing command). Writes NOTHING at all
    when there is no duplicate and no pending notice -- both loops are
    empty and no transaction is opened.

    Raises NOTHING for a key the operator has already answered (see
    :func:`_answered_notices`): a permitted configuration is named once.

    A resolution needs POSITIVE evidence: every alias the pending key
    names must have been READ this pass, and they must no longer be a
    SUBSET of any current group -- a group that grew from {a, b} to
    {a, b, c} leaves the {a, b} notice pending beside the new one,
    because a and b do still share, while the {a, b, c} notice resolves
    as soon as c leaves, because those three are no longer one account.
    A document that was missing,
    unreadable or malformed is "no news", never a cure -- otherwise a
    transient read failure resolves the notice and the next readable
    tick raises a brand new row, one durable row per flap.

    The tick's own resolution is marked as the tick's: the
    compare-and-swap records no actor but ``operator``, so it writes
    the fixed :data:`NOTICE_RESOLVED_ANSWER` and appends one
    :data:`NOTICE_RESOLVED_EVENT` carrying ``resolved_by`` in the SAME
    transaction. An operator's own answer is never touched.

    Concurrency: two ticks on two connections may both find the same
    new duplicate; the second insert loses on the pending-``request_key``
    partial unique index, its whole transaction (row AND journal entry)
    rolls back and the key is reported ``already_pending``, so exactly
    one row and one entry exist either way.
    """

    decisions = OperatorDecisions(database)
    events = EventStore(database)
    scan = scan_identities(profiles, read_account_uuid=read_account_uuid)
    duplicates = {
        duplicate.request_key: duplicate for duplicate in scan.duplicates
    }
    pending = _pending_notices(database)
    answered = _answered_notices(database)
    raised: list[str] = []
    already: list[str] = []
    resolved: list[str] = []
    spoken_for: list[str] = []
    for key, duplicate in duplicates.items():
        if key in pending:
            already.append(key)
            continue
        if key in answered:
            spoken_for.append(key)
            continue
        try:
            with database.transaction() as connection:
                decision, created = decisions.raise_request_in(
                    connection, _request_for(duplicate)
                )
                if created:
                    # Acceptance 1, "one journal entry and one pending
                    # decision": the row and its journal entry are ONE
                    # durable effect, so a raise can never be visible
                    # without its entry.
                    events.append(connection, raised_event(decision))
        except sqlite3.IntegrityError:
            # A concurrent tick won the pending-``request_key`` partial
            # unique index; its row (and its entry) are the one truth.
            already.append(key)
            continue
        (raised if created else already).append(key)
    for key, decision_id in sorted(pending.items()):
        if key in duplicates:
            continue
        aliases = _aliases_of(key)
        if not aliases or not scan.read_aliases.issuperset(aliases):
            continue  # no news: an unread document is never a cure
        if any(
            set(aliases).issubset(duplicate.aliases)
            for duplicate in scan.duplicates
        ):
            # Final critique, B-2: every alias this notice names STILL
            # shares one account (the group may have GROWN around it) --
            # "gone" would be untrue, so it stays pending beside the new
            # group's notice. Correction 3875c832 packet 2c: only a
            # SUBSET keeps it pending. A key that merely overlaps a
            # current group -- {a, b, c} once c left {a, b} -- names a
            # condition that is over, and used to stay pending forever
            # beside {a, b}, two notices for one condition.
            continue
        try:
            with database.transaction() as connection:
                decisions.resolve_in(
                    connection,
                    decision_id,
                    status="approved",
                    answer=NOTICE_RESOLVED_ANSWER,
                    source_message=(
                        "the duplicate this notice named is gone: the stored "
                        "logins of every alias it names were read, and they "
                        "are no longer one account"
                    ),
                    next_action=(
                        "nothing; any aliases that do still share an account "
                        "are named by their own notice"
                    ),
                )
                events.append(
                    connection,
                    EventInput(
                        event_type=NOTICE_RESOLVED_EVENT,
                        aggregate_type="operator_decision",
                        aggregate_id=decision_id,
                        correlation_id=key,
                        actor="daemon",
                        payload={
                            "category": IDENTITY_DUPLICATE_CATEGORY,
                            "status": "approved",
                            "answer": NOTICE_RESOLVED_ANSWER,
                            "requesting_role": "daemon",
                            "resolved_by": NOTICE_RESOLVED_BY,
                        },
                    ),
                )
        except DecisionRefused:
            continue  # an operator answered it first; never overwritten
        resolved.append(key)
    return IdentityNoticeReport(
        raised=tuple(raised),
        already_pending=tuple(already),
        resolved=tuple(resolved),
        answered=tuple(spoken_for),
    )
