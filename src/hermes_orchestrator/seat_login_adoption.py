"""INFRA-608: a manual ``/login`` in a seat is adopted as that seat's grant.

The operator's model (2026-09-29): the grant (INFRA-587,
:mod:`hermes_orchestrator.account_grant`) is the single source of truth
for which account a seat runs on, and an operator typing ``/login`` into
a seat's pane is a first-class operator action. So when the account a
seat's stored login names changes away from the account its grant names,
the harness adopts the login: it records the operator action, rewrites
the grant to the logged-in account, and tells the Coordinator -- and a
relaunch never reverts it.

Entry point: the usage census pass (``usage-census``,
:func:`hermes_orchestrator.usage_census.run`), which already reads each
seat's stored ``oauthAccount.emailAddress`` (its ONE read inside a seat
directory) and attributes it to an ``accounts.yaml`` account. This
module reads nothing inside a seat folder and no credential: it takes the
census's seat rows.

Per registered seat, per grant in force for a live cell on it:

* ``matches_grant`` -- the stored login is the grant's account. The
  durable baseline (:data:`OBSERVED_EVENT`, one per ``(seat, grant
  event)``) is recorded when missing or different; otherwise nothing.
* ``baseline_recorded`` -- first sight of this seat under this grant and
  the stored login names another account: the login PREDATES the grant
  (a ``grant`` names the account the seat launches with; the seat folder
  may still hold an older login the wrapper's token overrides). Only the
  baseline is written; nothing is adopted.
* ``login_predates_grant`` -- the stored login still differs from the
  grant and is the baseline: nothing changed since, nothing is written.
* ``adopted`` -- the stored login differs from the grant AND from the
  baseline: a ``/login`` happened under this grant. ONE ``BEGIN
  IMMEDIATE`` transaction appends the new grant (same scope, same
  separation rule, ``source: manual_login``, ``credential_source:
  seat_login``), the operator action :data:`ADOPTED_EVENT` (seat, time,
  from, to), the new baseline, and a non-gating, laneless
  ``credential_identity_changed`` decision in the Coordinator's inbox --
  the existing stored-login notice category (``stored_login_drift``) --
  with the command that reverts it.
* ``not_adoptable`` -- the stored login is missing, unknown or
  ambiguous (reported, nothing written), or the change is not a manual
  login: the seat has an unfinished account switch
  (``account_switch_open``), the newest deliberate-login binding of its
  directory since the baseline was journaled by an account switch
  (``account_switch_login``), or this census pass found the adopted
  account's refresh grant shared with this seat (``grant_shared``).
  Those three record the login as the new baseline, so the pass after
  is quiet, and adopt nothing; a later real ``/login`` differs again.

Scope: a seat with no granted live cell is never adopted. A grant is
the seat's account only while a live cell (a ``project_cells`` row or an
active ``worker_bindings`` row, which the census reports as the seat's
sessions) runs on it; a seat with no such cell, or whose cells hold no
grant, produces no row and no adoption.

ONE explanation of the change: the INFRA-456 drift tick
(``stored_login_drift``) watches the same directory and would raise its
own "Mine / Not mine" notice for the same login. The adoption is made
that module's explanation (its option (b), not a second writer of
``account_alias.bound`` -- that writer is ``AccountSwitch``'s and stamps
switch and verify-account bindings, and the census knows no verified
identity): the operator action carries the directory fingerprint and the
identity fingerprint the drift reader compares, and inside the adoption
transaction :func:`~hermes_orchestrator.stored_login_drift.
explain_adopted_login` runs the drift module's own planner and writer, so
its baseline moves to the adopted login and a drift notice raised first
is resolved. The tick after finds nothing to say, and the adoption's
notice is the one pending notice.

Identity: the stored e-mail itself (its sha256 prefix is the baseline;
the e-mail is never journaled) and the grant's event id. Never a
timestamp.

Competing mutation: the grant event id the plan was made against is
compared inside the write transaction (compare-and-set on the grant
revision). An operator ``grant`` that landed first refuses the adoption
``grant_changed`` with zero writes; the next pass plans against the new
grant (whose first sight records a baseline, so the operator's choice
stands).

Replay: the pass after an adoption finds the new grant naming the
logged-in account and its baseline recorded, and writes nothing.

Separation rule (``grant --separate-from ROLE``): at adoption, the
adopted account is compared with the account granted to every role the
rule names (the adopting grant's own rule, and any other grant of the
project whose rule names this role). A violation is recorded on the
operator action and named in the notice; it never blocks the login.

What makes the relaunch keep the account:
``account_credentials.seat_credential_exec`` launches a ``seat_login``
grant in exactly its seat directory with NO token, so ``claude`` runs on
the seat's own stored login. Elsewhere (a role grant that followed its
role onto another seat) the account's enrolled token is required, as for
every grant. So the adoption row and notice record whether the adopted
account is enrolled (the census's ``oauth_enrolled`` port); when it is
not, the notice says the grant holds only on this seat and prints the
``credential enroll`` command.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.account_credentials import (
    GRANT_ROLES,
    SeatGrant,
    current_grant,
    grant_event,
    launch_dir_fingerprint,
    role_scoped_grant,
)
from hermes_orchestrator.account_switch import (
    ClaudeJsonUsageCache,
    _config_dir_fingerprint,
    _identity_fingerprint,
)
from hermes_orchestrator.dashboard_sources import _ACTIVE_CELL_STATES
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
from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX
from hermes_orchestrator.stored_login_drift import (
    IDENTITY_CHANGED_CATEGORY,
    NOTICE_CELL_ID,
    NOTICE_ISSUE_ID,
    NOTICE_SESSION_ID,
    explain_adopted_login,
    newest_binding_by_switch_after,
    seat_has_open_switch,
)

#: The operator action: a manual login adopted as the seat's grant.
ADOPTED_EVENT = "seat_login.adopted"  # == stored_login_drift.ADOPTED_LOGIN_EVENT
#: The per-(seat, grant) baseline of the stored login.
OBSERVED_EVENT = "seat_login.observed"
AGGREGATE_TYPE = "seat_login"

MATCHES_GRANT = "matches_grant"
BASELINE_RECORDED = "baseline_recorded"
LOGIN_PREDATES_GRANT = "login_predates_grant"
ADOPTED = "adopted"
NOT_ADOPTABLE = "not_adoptable"
REFUSED = "refused"

GRANT_CHANGED = "grant_changed"
ACCOUNT_SWITCH_OPEN = "account_switch_open"
ACCOUNT_SWITCH_LOGIN = "account_switch_login"
GRANT_SHARED = "grant_shared"
IDENTITY_UNREADABLE = "identity_unreadable"
IDENTITY_CHANGED_DURING_PASS = "identity_changed_during_pass"
#: ``usage_census.CensusStatus.GRANT_SHARED``'s value (not imported: the
#: census imports this module).
_CENSUS_GRANT_SHARED = "grant_shared"


def login_digest(email: str) -> str:
    """The baseline identity of one stored login: the exact stored
    e-mail's sha256 prefix. Compared, never reversed; the e-mail itself
    is never journaled."""

    return hashlib.sha256(email.encode("utf-8")).hexdigest()[:16]


def _request_key(seat: str, grant_event_id: str) -> str:
    return f"{IDENTITY_CHANGED_CATEGORY}:adopted:{seat}:{grant_event_id}"


def _baseline(executor: Any, seat: str, grant_event_id: str) -> tuple[str, int] | None:
    """``(login digest, journal sequence)`` of the newest baseline."""

    row = executor.execute(
        "SELECT sequence, payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.grant_event_id') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (OBSERVED_EVENT, AGGREGATE_TYPE, seat, grant_event_id),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    return (str(payload["login_digest"]), int(row["sequence"]))


def _plan(
    executor: Any, *, login: SeatLogin, digest: str, grant: SeatGrant
) -> tuple[str, str | None, str | None]:
    """``(outcome, baseline digest, reason)`` from durable state and this
    pass's census facts; run once outside any transaction (a quiet pass
    opens none)."""

    found = _baseline(executor, login.seat, grant.event_id)
    baseline = None if found is None else found[0]
    if login.account_alias == grant.account_alias:
        return (MATCHES_GRANT, baseline, None)
    if found is None:
        return (BASELINE_RECORDED, None, None)
    if baseline == digest:
        return (LOGIN_PREDATES_GRANT, baseline, None)
    # The login changed since the baseline. A change the account-switch
    # machinery made (or the census found sharing a refresh grant with
    # this seat) is not the operator typing /login; the exemptions are
    # ``stored_login_drift``'s own.
    if seat_has_open_switch(executor, login.seat):
        return (NOT_ADOPTABLE, baseline, ACCOUNT_SWITCH_OPEN)
    if newest_binding_by_switch_after(
        executor, _config_dir_fingerprint(login.config_dir), found[1]
    ):
        return (NOT_ADOPTABLE, baseline, ACCOUNT_SWITCH_LOGIN)
    if login.shared:
        return (NOT_ADOPTABLE, baseline, GRANT_SHARED)
    return (ADOPTED, baseline, None)


def _grant_subject(grant: SeatGrant) -> str:
    if grant.scope == "role":
        return f"project {grant.project_key} role {grant.role}"
    return f"cell {grant.cell_id}"


def _revert_command(grant: SeatGrant, account_alias: str) -> str:
    scope = (
        ("--role", str(grant.role))
        if grant.scope == "role"
        else ("--cell", grant.cell_id)
    )
    separation = tuple(
        part
        for role in sorted(grant.separate_from)
        for part in ("--separate-from", role)
    )
    return command_names.render(
        "grant",
        "--project",
        grant.project_key,
        *scope,
        "--account",
        account_alias,
        *separation,
    )


def _project_grants(executor: Any, project_key: str) -> dict[str, SeatGrant]:
    """Role -> the grant in force for that role of the project: each live
    cell's grant (its own ``--cell`` grant or its role's), else the role
    grant with no live cell."""

    grants: dict[str, SeatGrant] = {}
    placeholders = ", ".join("?" for _ in _ACTIVE_CELL_STATES)
    cells = [
        str(row["cell_id"])
        for row in executor.execute(
            "SELECT cell_id FROM project_cells WHERE project_key = ? "
            f"AND state IN ({placeholders}) ORDER BY rowid",
            (project_key, *_ACTIVE_CELL_STATES),
        ).fetchall()
    ]
    cells.append(f"{REVIEWER_SEAT_CELL_PREFIX}{project_key}")
    for cell in cells:
        grant = current_grant(executor, cell)
        if grant is not None and grant.role is not None:
            grants.setdefault(str(grant.role), grant)
    for role in GRANT_ROLES:
        if role not in grants:
            grant = role_scoped_grant(executor, project_key, role)
            if grant is not None:
                grants[role] = grant
    return grants


def separation_violations(
    executor: Any, grant: SeatGrant, account_alias: str
) -> list[dict[str, str]]:
    """Every separation rule adopting ``account_alias`` for ``grant``
    breaks: a role the grant's own rule names that is granted the same
    account, or another role's grant whose rule names this role.
    Reported, never enforced."""

    violations: list[dict[str, str]] = []
    for role, other in sorted(_project_grants(executor, grant.project_key).items()):
        if role == grant.role or other.account_alias != account_alias:
            continue
        if role in grant.separate_from:
            violations.append({"role": role, "account": account_alias, "rule": "own"})
        elif grant.role is not None and grant.role in other.separate_from:
            violations.append(
                {"role": role, "account": account_alias, "rule": f"{role}'s"}
            )
    return violations


def _notice(
    *,
    seat: str,
    grant: SeatGrant,
    from_alias: str,
    to_alias: str,
    new_grant_id: str,
    violations: Sequence[Mapping[str, str]],
    enrolled: bool,
) -> DecisionRequest:
    revert = _revert_command(grant, from_alias)
    separation = (
        "separation rule broken (reported, not enforced): "
        + "; ".join(
            f"{to_alias} is also the {item['role']} account ({item['rule']} rule)"
            for item in violations
        )
        if violations
        else "separation rule: none broken"
    )
    enroll = command_names.render("credential", "enroll", "--account", to_alias)
    holds = (
        f"account {to_alias} has an enrolled credential: the grant also holds "
        "if its role rotates to another seat"
        if enrolled
        else (
            f"account {to_alias} is NOT enrolled: the grant holds only on seat "
            f"{seat} (its stored login, no token); if its role rotates to "
            "another seat the launch refuses credential_missing until you run "
            f"`claude setup-token` for it and then `{enroll}`"
        )
    )
    return DecisionRequest(
        issue_id=NOTICE_ISSUE_ID,
        project_key=grant.project_key or "hermes",
        cell_id=NOTICE_CELL_ID,
        session_id=NOTICE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"A manual /login in seat {seat} was adopted as the grant of "
            f"{_grant_subject(grant)}: {from_alias} -> {to_alias}. Keep it?"
        ),
        authority_reason=(
            "which account a seat runs is the operator's to state; a login "
            "typed into a seat is the operator's own choice and was adopted "
            "as such -- this notice only confirms it"
        ),
        facts=(
            f"seat: {seat}",
            f"grant: {_grant_subject(grant)} (now event {new_grant_id})",
            f"from: {from_alias}",
            f"to: {to_alias}",
            (
                "read from the seat's stored login e-mail by the usage census; "
                "no credential was read or written"
            ),
            f"a relaunch of seat {seat} keeps the logged-in account",
            holds,
            separation,
        ),
        options=(
            DecisionOption(
                label="Keep (approve): the login stays the seat's grant",
                tradeoffs="nothing else runs; the grant already names it",
            ),
            DecisionOption(
                label="Revert (reject): grant the previous account again",
                tradeoffs=(
                    f"run {revert}; the seat's next launch uses "
                    f"{from_alias}'s enrolled credential"
                ),
            ),
        ),
        recommendation=(
            "keep it if the login was yours; otherwise reject and run " + revert
        ),
        delay_impact=(
            "nothing is paused: this notice gates no dispatch, no candidate "
            "submit and no launch"
        ),
        paused_scope="nothing",
        urgency=URGENCY_LOW,
        category=IDENTITY_CHANGED_CATEGORY,
        request_key=_request_key(seat, new_grant_id),
    )


def _observed_event(
    seat: str, grant_event_id: str, digest: str, alias: str
) -> EventInput:
    return EventInput(
        event_type=OBSERVED_EVENT,
        aggregate_type=AGGREGATE_TYPE,
        aggregate_id=seat,
        actor="daemon",
        payload={
            "seat": seat,
            "grant_event_id": grant_event_id,
            "login_digest": digest,
            "account_alias": alias,
        },
    )


@dataclass(frozen=True, slots=True)
class SeatLogin:
    """One census seat row, as far as adoption needs it. ``cells`` are
    the live cells the census reports on the seat; ``shared`` is whether
    this pass found the stored login's account's refresh grant shared
    with this seat (``GRANT_SHARED``)."""

    seat: str
    config_dir: Path
    email: str | None
    account_alias: str | None
    attribution: str
    cells: tuple[str, ...] = ()
    shared: bool = False


@dataclass(slots=True)
class AdoptionReport:
    rows: list[dict[str, Any]] = field(default_factory=list)
    refused: str | None = None


def adopt_seat_logins(
    database: Any,
    logins: Sequence[SeatLogin],
    oauth_enrolled: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """THE adoption pass (see the module docstring). ``database`` is a
    writable :class:`~hermes_orchestrator.db.Database`;
    ``oauth_enrolled`` is the census's port. Returns one row per (seat,
    grant) examined; seats with no granted live cell produce no row."""

    events = EventStore(database)
    decisions = OperatorDecisions(database)
    rows: list[dict[str, Any]] = []
    for login in logins:
        grants: dict[str, tuple[SeatGrant, list[str]]] = {}
        for cell_id in login.cells:
            grant = current_grant(database, cell_id)
            if grant is None:
                continue
            grants.setdefault(grant.event_id, (grant, []))[1].append(cell_id)
        for grant, cells in grants.values():
            row: dict[str, Any] = {
                "seat": login.seat,
                "project": grant.project_key,
                "role": grant.role,
                "scope": grant.scope,
                "cell_ids": cells,
                "grant_account": grant.account_alias,
                "stored_account": login.account_alias,
            }
            if login.email is None or login.account_alias is None:
                row.update(outcome=NOT_ADOPTABLE, reason=login.attribution)
                rows.append(row)
                continue
            rows.append(
                _settle(
                    database,
                    events,
                    decisions,
                    login,
                    grant,
                    cells[0],
                    row,
                    oauth_enrolled,
                )
            )
    return rows


def _settle(
    database: Any,
    events: EventStore,
    decisions: OperatorDecisions,
    login: SeatLogin,
    grant: SeatGrant,
    cell_id: str,
    row: dict[str, Any],
    oauth_enrolled: Callable[[str], bool],
) -> dict[str, Any]:
    assert login.email is not None and login.account_alias is not None
    digest = login_digest(login.email)
    outcome, baseline, reason = _plan(database, login=login, digest=digest, grant=grant)
    if outcome == LOGIN_PREDATES_GRANT or (
        outcome == MATCHES_GRANT and baseline == digest
    ):
        row.update(outcome=outcome)
        return row
    enrolled = False
    account_fp = None
    if outcome == ADOPTED:
        # The identity fingerprint the drift reader compares, from ONE
        # read of the same ``oauthAccount`` artifact the census read the
        # e-mail from. An unreadable identity (a partial write, no
        # ``accountUuid``) or a different login since the census read
        # writes nothing: the next pass re-plans on a settled document.
        identity = ClaudeJsonUsageCache().read_login_identity(login.config_dir)
        email, uuid = identity if identity is not None else (None, None)
        if uuid is None:
            row.update(outcome=NOT_ADOPTABLE, reason=IDENTITY_UNREADABLE)
            return row
        if email is None or email.casefold() != login.email.casefold():
            row.update(outcome=NOT_ADOPTABLE, reason=IDENTITY_CHANGED_DURING_PASS)
            return row
        account_fp = _identity_fingerprint(uuid)
        # Probed (never read) outside the write transaction.
        try:
            enrolled = bool(oauth_enrolled(login.account_alias))
        except Exception:  # an unprobeable store reads as not enrolled
            enrolled = False
    try:
        with database.transaction() as connection:
            # Compare-and-set on the grant revision.
            now_grant = current_grant(connection, cell_id)
            if now_grant is None or now_grant.event_id != grant.event_id:
                row.update(outcome=REFUSED, reason=GRANT_CHANGED)
                return row
            if outcome != ADOPTED:
                events.append(
                    connection,
                    _observed_event(
                        login.seat, grant.event_id, digest, login.account_alias
                    ),
                )
                row.update(outcome=outcome)
                if reason is not None:
                    row.update(reason=reason)
                return row
            row.update(
                _adopt_in(
                    connection,
                    events,
                    decisions,
                    login,
                    grant,
                    digest,
                    enrolled,
                    account_fp,
                )
            )
            return row
    except (sqlite3.IntegrityError, DecisionRefused) as error:
        # A concurrent writer won; its rows are the truth. Nothing of
        # this transaction was committed.
        row.update(outcome=REFUSED, reason=type(error).__name__)
        return row


def _adopt_in(
    connection: sqlite3.Connection,
    events: EventStore,
    decisions: OperatorDecisions,
    login: SeatLogin,
    grant: SeatGrant,
    digest: str,
    enrolled: bool,
    account_fp: str | None,
) -> dict[str, Any]:
    assert login.account_alias is not None
    to_alias = login.account_alias
    violations = separation_violations(connection, grant, to_alias)
    record = events.append(
        connection,
        grant_event(
            project_key=grant.project_key,
            cell_id=grant.cell_id if grant.scope == "cell" else None,
            role=grant.role,
            account_alias=to_alias,
            target=grant.scope,
            previous_account_alias=grant.account_alias,
            separate_from=grant.separate_from,
            adopted_login={
                "seat": login.seat,
                "seat_config_dir_fingerprint": launch_dir_fingerprint(login.config_dir),
            },
        ),
    )
    decision, created = decisions.raise_request_in(
        connection,
        _notice(
            seat=login.seat,
            grant=grant,
            from_alias=grant.account_alias,
            to_alias=to_alias,
            new_grant_id=record.event_id,
            violations=violations,
            enrolled=enrolled,
        ),
    )
    if created:
        events.append(connection, raised_event(decision))
    action = events.append(
        connection,
        EventInput(
            event_type=ADOPTED_EVENT,
            aggregate_type=AGGREGATE_TYPE,
            aggregate_id=login.seat,
            correlation_id=_request_key(login.seat, record.event_id),
            actor="operator",
            payload={
                "seat": login.seat,
                "project_key": grant.project_key,
                "role": grant.role,
                "scope": grant.scope,
                "from_account": grant.account_alias,
                "to_account": to_alias,
                "previous_grant_event_id": grant.event_id,
                "grant_event_id": record.event_id,
                "decision_id": decision.decision_id,
                "separation_violations": violations,
                "enrolled": enrolled,
                "config_dir_fingerprint": _config_dir_fingerprint(login.config_dir),
                "account_uuid_fingerprint": account_fp,
            },
        ),
    )
    explain_adopted_login(connection, decisions, events, login.seat, login.config_dir)
    events.append(
        connection, _observed_event(login.seat, record.event_id, digest, to_alias)
    )
    return {
        "outcome": ADOPTED,
        "from": grant.account_alias,
        "to": to_alias,
        "adopted_at": action.occurred_at,
        "grant_event_id": record.event_id,
        "decision_id": decision.decision_id,
        "separation_violations": violations,
        "enrolled": enrolled,
        "revert": _revert_command(grant, grant.account_alias),
    }


def seat_logins(document: Mapping[str, Any], seats: ProfileRegistry) -> list[SeatLogin]:
    """The census document's seat rows for every REGISTERED seat (a live
    directory in no registry is never adopted: nothing inside it was
    read). ``cells`` are the sessions' cell ids; ``shared`` is whether
    the seat's account row reports ``grant_shared`` with this seat as the
    peer."""

    dirs = {profile.alias: profile.config_dir for profile in seats.profiles}
    accounts = {
        str(account.get("alias")): account for account in document.get("accounts", [])
    }
    logins = []
    for row in document.get("seats", []):
        seat = str(row.get("seat"))
        if seat not in dirs:
            continue
        attributed = row.get("attribution") == "attributed"
        account = accounts.get(str(row.get("account")), {})
        logins.append(
            SeatLogin(
                seat=seat,
                config_dir=dirs[seat],
                email=row.get("email") if attributed else None,
                account_alias=row.get("account") if attributed else None,
                attribution=str(row.get("attribution")),
                cells=tuple(
                    str(session["cell_id"])
                    for session in row.get("sessions", [])
                    if session.get("cell_id")
                ),
                shared=(
                    account.get("status") == _CENSUS_GRANT_SHARED
                    and account.get("status_detail") == f"seat {seat}"
                ),
            )
        )
    return logins


class DatabaseGrantAdoption:
    """The census's production adoption port: one pass through
    ``Database.open`` (so the live-database guard applies). A busy or
    locked database drops this pass's adoptions (the next pass
    re-plans) and is reported, never raised."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    def adopt(
        self,
        document: Mapping[str, Any],
        seats: ProfileRegistry,
        oauth_enrolled: Callable[[str], bool],
    ) -> AdoptionReport:
        from hermes_orchestrator.db import Database, MigrationBlocked

        logins = seat_logins(document, seats)
        if not logins:
            return AdoptionReport()
        database = None
        try:
            database = Database.open(self._db_path)
            return AdoptionReport(
                rows=adopt_seat_logins(database, logins, oauth_enrolled)
            )
        except (sqlite3.Error, MigrationBlocked, ValueError, KeyError) as error:
            return AdoptionReport(
                refused=f"adoption_db_unavailable: {type(error).__name__}"
            )
        finally:
            if database is not None:
                database.close()


def pending_adoptions(executor: Any) -> list[dict[str, Any]]:
    """Every adopted login whose notice is still pending, oldest first:
    what ``status`` shows the Coordinator. Read-only."""

    rows = executor.execute(
        "SELECT e.occurred_at, e.payload_json FROM events e "
        "JOIN operator_decisions d "
        "ON d.decision_id = json_extract(e.payload_json, '$.decision_id') "
        "WHERE e.event_type = ? AND e.aggregate_type = ? AND d.status = 'pending' "
        "ORDER BY e.sequence",
        (ADOPTED_EVENT, AGGREGATE_TYPE),
    ).fetchall()
    result = []
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        result.append(
            {
                "seat": payload.get("seat"),
                "project_key": payload.get("project_key"),
                "role": payload.get("role"),
                "from_account": payload.get("from_account"),
                "to_account": payload.get("to_account"),
                "adopted_at": str(row["occurred_at"]),
                "decision_id": payload.get("decision_id"),
                "separation_violations": payload.get("separation_violations") or [],
                "enrolled": bool(payload.get("enrolled")),
            }
        )
    return result


__all__ = [
    "ADOPTED_EVENT",
    "OBSERVED_EVENT",
    "AdoptionReport",
    "DatabaseGrantAdoption",
    "SeatLogin",
    "adopt_seat_logins",
    "login_digest",
    "pending_adoptions",
    "seat_logins",
    "separation_violations",
]
