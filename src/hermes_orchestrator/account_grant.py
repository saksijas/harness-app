"""INFRA-587 S587-A: ``grant`` -- give one agent seat an ``accounts.yaml``
account's enrolled credential, keyed by what the operator knows
(project plus lane role or cell id, and the account alias).

A grant is a durable record and nothing else: one
``account_grant.recorded`` journal event (the newest one per key wins; no
new table -- see ``docs/infra-587-grant.md``). ``grant --role`` is keyed
by ``(project, role)``, so it follows the role across a cell
replacement (dead-lead retirement, a failed cell); ``grant --cell``
overrides the role grant for that one cell. It does not touch the
running process, a seat folder or a stored login. It takes effect at the
seat's next launch (``effective_at: "next_launch"``): the launch
composers (``cmux_surfaces.with_seat_credential``) start a granted
cell's command with the closed ``seat-credential-exec --cell`` wrapper,
which resolves the grant in force and the Keychain credential at exec
time (``account_credentials.seat_credential_exec``).

Typed refusals, each raised before anything is written:

- ``cell_not_found`` -- ``--cell`` names no live cell (or reviewer seat)
  of the project, or ``--role reviewer`` names a project with no reviewer
  seat (a ``--role builder|harness`` grant needs no live cell: it takes
  effect on whichever cell next holds the role);
- ``destination_unknown_alias`` -- ``--account`` is not an
  ``accounts.yaml`` alias;
- ``credential_not_enrolled`` -- the account has no enrolled credential
  (``credential enroll`` first).

Replaying the current grant of the same key is a no-op
(``replay: true``). The read of the previous grant and the append share
one ``BEGIN IMMEDIATE`` transaction, so an identical concurrent grant
writes once.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.account_credentials import (
    GRANT_EVENT,
    LANE_GRANT_ROLES,
    NO_LAUNCH_ID,
    AccountCredentialStore,
    SeatGrant,
    cell_scoped_grant,
    credential_clear,
    credential_failure_key,
    current_grant,
    grant_event,
    known_account_aliases,
    newest_launch_row,
    relaunch_command,
    role_scoped_grant,
)
from hermes_orchestrator.cmux import find_seat_credential_prefix
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.keychain import KeychainReadError
from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

#: The states the ``one_active_cell_per_project_lane`` index treats as
#: live: the cells a later launch can still start.
_LIVE_STATES = ("starting", "active", "handoff_required", "paused")
#: The grant role name -> ``project_cells.lane_role`` (the inverse of the
#: one mapping, ``account_credentials.LANE_GRANT_ROLES``).
_ROLE_LANES = {role: lane for lane, role in LANE_GRANT_ROLES.items()}


class GrantRefused(ValueError):
    """A grant pre-condition failed; nothing was written."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class GrantTarget:
    project_key: str
    #: The live cell the grant applies to now, or ``None`` for a
    #: ``--role builder|harness`` grant with no live cell yet.
    cell_id: str | None
    role: str
    #: The one supported command that relaunches this seat now, or
    #: ``None`` when none replaces a live seat (the Reviewer).
    relaunch: str | None
    #: What makes the next launch happen, in words.
    next_launch_via: str


def resolve_target(
    executor: Any,
    *,
    project_key: str,
    cell_id: str | None = None,
    role: str | None = None,
) -> GrantTarget:
    """Resolve the cell a grant names, read-only. The cell need not be
    running: the grant is for its next launch."""

    if (cell_id is None) == (role is None):
        raise ValueError("exactly one of cell_id or role is required")
    if role == "reviewer" or (
        cell_id is not None and cell_id.startswith(REVIEWER_SEAT_CELL_PREFIX)
    ):
        expected = f"{REVIEWER_SEAT_CELL_PREFIX}{project_key}"
        known = executor.execute(
            "SELECT 1 FROM worker_bindings WHERE cell_id = ? LIMIT 1", (expected,)
        ).fetchone()
        if (cell_id is not None and cell_id != expected) or known is None:
            raise GrantRefused(
                "cell_not_found",
                f"project {project_key!r} has no reviewer seat "
                f"{cell_id or expected!r} -- nothing was written",
            )
        return GrantTarget(
            project_key=project_key,
            cell_id=expected,
            role="reviewer",
            relaunch=None,
            next_launch_via=_reviewer_next_launch(project_key),
        )
    placeholders = ", ".join("?" for _ in _LIVE_STATES)
    if role is not None:
        lane = _ROLE_LANES.get(role)
        if lane is None:
            raise ValueError(f"unknown role {role!r}")
        row = executor.execute(
            "SELECT cell_id, lane_role FROM project_cells "
            "WHERE project_key = ? AND lane_role = ? "
            f"AND state IN ({placeholders}) ORDER BY rowid DESC LIMIT 1",
            (project_key, lane, *_LIVE_STATES),
        ).fetchone()
        missing = f"project {project_key!r} has no live {role} cell"
    else:
        row = executor.execute(
            "SELECT cell_id, lane_role FROM project_cells "
            f"WHERE cell_id = ? AND project_key = ? AND state IN ({placeholders})",
            (cell_id, project_key, *_LIVE_STATES),
        ).fetchone()
        missing = f"project {project_key!r} has no live cell {cell_id!r}"
    if row is None and role is not None:
        # Correction 760829dc packet 4: a role grant is keyed by
        # (project, role), not by a cell, so it needs no live cell. The
        # role's next launch -- a new cell for the lane -- carries it.
        return GrantTarget(
            project_key=project_key,
            cell_id=None,
            role=role,
            relaunch=None,
            next_launch_via=(
                f"the {role} role's next launch: the project has no live "
                f"{role} cell now, so the next cell that holds the role "
                "(start-lane, a cell replacement) launches with the grant"
            ),
        )
    held = None if row is None else LANE_GRANT_ROLES.get(str(row["lane_role"]))
    if row is None or held is None:
        raise GrantRefused("cell_not_found", f"{missing} -- nothing was written")
    resolved = str(row["cell_id"])
    relaunch = command_names.render("rotate-lead", "--cell", resolved)
    if role is not None:
        # A role grant is keyed by (project, role), never by this cell's
        # id -- it follows the role onto whatever cell holds it next, a
        # replacement included.
        launch_via = (
            f"the lead's next launch: `{relaunch}` at the natural handoff, "
            "or any restart, restore or cell replacement -- a role grant "
            "follows the role onto whatever cell holds it next"
        )
    else:
        # A cell grant is keyed by this cell's own id: a replacement cell
        # gets a new id, so the grant does not follow it (grant --role
        # instead if it should).
        launch_via = (
            f"the lead's next launch: `{relaunch}` at the natural handoff, "
            "or any restart or restore of this cell -- a cell grant does "
            "NOT survive cell replacement (grant --role instead if it "
            "should)"
        )
    return GrantTarget(
        project_key=project_key,
        cell_id=resolved,
        role=held,
        relaunch=relaunch,
        next_launch_via=launch_via,
    )


def _reviewer_next_launch(project_key: str) -> str:
    start = command_names.render(
        "start-lane", "--project", project_key, "--lane", "review"
    )
    return (
        "the Reviewer's next launch. No command replaces a live Reviewer "
        f"(`{start}` answers seat_alive while it runs): once its session "
        f"ends, `{start}` or the daemon's review-lane maintenance tick "
        "relaunches it with the grant"
    )


def run_grant(
    database: Any,
    store: AccountCredentialStore,
    accounts: Any,
    *,
    project_key: str,
    account_alias: str,
    cell_id: str | None = None,
    role: str | None = None,
    projects: Collection[str] | None = None,
    separate_from: Collection[str] = (),
) -> dict[str, Any]:
    """Record one grant and return its receipt (never a credential,
    never a fingerprint). Restarts nothing. ``projects`` (the configured
    project keys) refuses ``unknown_project`` before anything else: a
    role grant needs no live cell, so no cell row proves the project.

    INFRA-608: ``separate_from`` records the grant's separation rule (the
    roles of this project whose account this seat's account must never
    be). It is checked when a manual ``/login`` is adopted
    (``seat_login_adoption``) and reported there; it never refuses."""

    scope = "cell" if cell_id is not None else "role"
    receipt: dict[str, Any] = {
        "ok": False,
        "command": "grant",
        "project": project_key,
        "cell_id": cell_id,
        "role": role,
        "scope": scope,
        "account_alias": account_alias,
        "effective_at": None,
        "replay": False,
        "separate_from": sorted(set(separate_from)),
    }
    try:
        if projects is not None and project_key not in projects:
            raise GrantRefused(
                "unknown_project",
                f"{project_key!r} is not a configured project -- nothing was written",
            )
        known = known_account_aliases(accounts)
        # Resolve read-only first so a missing cell is named before the
        # alias; the authoritative resolve repeats inside the write.
        resolve_target(database, project_key=project_key, cell_id=cell_id, role=role)
        if account_alias not in known:
            raise GrantRefused(
                "destination_unknown_alias",
                f"{account_alias!r} is not an accounts.yaml account alias -- "
                "nothing was written",
            )
        try:
            enrolled = store.exists(account_alias)
        except (KeychainReadError, OSError) as error:
            raise GrantRefused(
                "credential_not_enrolled",
                f"account {account_alias!r}'s credential could not be probed "
                f"({type(error).__name__}) -- nothing was written",
            ) from error
        if not enrolled:
            enroll = command_names.render(
                "credential", "enroll", "--account", account_alias
            )
            raise GrantRefused(
                "credential_not_enrolled",
                f"account {account_alias!r} has no enrolled credential; run "
                f"`claude setup-token` for it, then `{enroll}` and paste the "
                "token at its prompt -- nothing was written",
            )
        # One BEGIN IMMEDIATE: the previous-grant read and the append
        # cannot interleave with an identical concurrent grant.
        with database.transaction() as connection:
            target = resolve_target(
                connection, project_key=project_key, cell_id=cell_id, role=role
            )
            previous = (
                cell_scoped_grant(connection, str(target.cell_id))
                if scope == "cell"
                else role_scoped_grant(
                    connection, project_key, target.role, cell_id=target.cell_id or ""
                )
            )
            replay = (
                previous is not None
                and previous.account_alias == account_alias
                and set(previous.separate_from) == set(separate_from)
                # INFRA-608: an adopted ``seat_login`` grant is the same
                # account on a different credential; this token grant
                # converts it rather than replaying.
                and previous.credential_source is None
            )
            record = None
            if not replay:
                record = EventStore(database).append(
                    connection,
                    grant_event(
                        project_key=project_key,
                        cell_id=target.cell_id,
                        role=target.role,
                        account_alias=account_alias,
                        target=scope,
                        previous_account_alias=(
                            None if previous is None else previous.account_alias
                        ),
                        separate_from=tuple(separate_from),
                    ),
                )
            # Only a live cell can shadow a role grant with its own.
            effective = (
                None
                if target.cell_id is None
                else current_grant(connection, target.cell_id)
            )
    except GrantRefused as refusal:
        receipt.update(reason=refusal.reason, detail=refusal.detail, origin="grant")
        return receipt
    receipt.update(
        ok=True,
        cell_id=target.cell_id,
        role=target.role,
        effective_at="next_launch",
        relaunch=target.relaunch,
        next_launch_via=target.next_launch_via,
        previous_account_alias=(None if previous is None else previous.account_alias),
    )
    # A role grant never overrides a cell's own ``--cell`` grant.
    shadow = (
        effective.account_alias
        if effective is not None
        and effective.scope == "cell"
        and effective.account_alias != account_alias
        else None
    )
    if shadow is not None:
        receipt["shadowed_by_cell_grant"] = shadow
    subject = (
        f"cell {target.cell_id!r}"
        if scope == "cell"
        else f"project {project_key!r} role {target.role!r}"
    )
    shadow_note = (
        f". Cell {target.cell_id!r} keeps its own --cell grant ({shadow!r})"
        if shadow is not None
        else ""
    )
    if record is None:
        assert previous is not None
        receipt.update(
            replay=True,
            granted_at=previous.recorded_at,
            detail=(
                f"{subject} is already granted {account_alias!r}; nothing was written"
            ),
        )
        return receipt
    receipt.update(
        granted_at=record.occurred_at,
        detail=(
            f"{subject} launches with {account_alias!r}'s credential from "
            f"{target.next_launch_via}; nothing was restarted{shadow_note}"
        ),
    )
    return receipt


def _carries(row: Any, cell_id: str, grant_id: str) -> bool:
    """Whether a ``managed_launches`` row's command starts with the
    seat-credential wrapper naming exactly this cell and grant."""

    wrapper = None if row is None else find_seat_credential_prefix(row["command"])
    return (
        wrapper is not None
        and wrapper.cell_id == cell_id
        and wrapper.grant_id == grant_id
    )


def _refusal(executor: Any, cell_id: str, grant_id: str, launch_id: str) -> Any:
    """The wrapper refusal recorded for one (cell, grant, launch row)."""

    return executor.execute(
        "SELECT result_json FROM control_operations WHERE kind = ? "
        "AND dedup_key = ? LIMIT 1",
        (
            "lead.launch_failed",
            credential_failure_key(cell_id, grant_id, launch_id),
        ),
    ).fetchone()


def launch_status(executor: Any, grant: SeatGrant) -> dict[str, Any]:
    """Whether the cell's newest managed launch runs ``grant``, by
    IDENTITY (correction 760829dc packet 3), never by time or row
    position, and only on POSITIVE evidence (security critique B1).
    Read-only.

    Judged on the cell's newest ``managed_launches`` row (by rowid), in
    this order:

    - ``credential_missing`` / ``credential_unreadable``: a wrapper for
      ``grant`` recorded a refusal keyed to exactly this row's
      ``launch_id`` (``credential_failure_key``). Every wrapper names
      the launch it runs for in its argv (``--launch``): the seater
      pre-allocates the id its row is recorded under, so a pane that
      refuses before the row commits is still this row's; a relaunch
      that records no row before its respawn (``restart-stalled-lead``,
      ``adopt-hooks``, ``restore-channel``/``rehome-lead``) names the
      row it relaunches, which may still carry the previous seat's pid
      -- or the previous grant's wrapper, when the grant changed since.
      A refusing wrapper never starts claude, so the refusal wins over
      both (correction 57590d49 packet 1).
    - ``pending_relaunch``: the row's command does not carry the
      seat-credential wrapper naming exactly ``grant.event_id``.
    - ``effective``: it carries the wrapper and has a causally verified
      ``seat_pid`` -- the existing proof that a live claude root for
      THIS launch exists (``managed_launches.associate_seat_pid`` at the
      seat's channel registration, or the verified respawn pid
      ``restart-stalled-lead``/``adopt-hooks`` record).
    - ``unverified``: no proof and no refusal for this launch: the seat
      has not registered yet, or the wrapper refused without a record
      (its grant was unreadable, the command was not a claude launch,
      exec failed, or the record was lost). The pane line names which.

    A refusal keyed to any other row never applies (critique B2 and B1
    of correction 57590d49). ``clear`` is the supported command sequence
    that settles it (``None`` when effective). A superseded grant's
    event id never becomes current again, so the identity comparison is
    exact."""

    cell_id = grant.cell_id
    relaunch = relaunch_command(cell_id, grant.project_key)
    newest = newest_launch_row(executor, cell_id)
    launch_id = NO_LAUNCH_ID if newest is None else str(newest["launch_id"])
    failure = _refusal(executor, cell_id, grant.event_id, launch_id)
    if failure is not None:
        result = json.loads(str(failure["result_json"]))
        status = str(result.get("credential_status") or "credential_missing")
        return {
            "status": status,
            "clear": credential_clear(grant.account_alias, cell_id, grant.project_key),
        }
    if not _carries(newest, cell_id, grant.event_id):
        return {"status": "pending_relaunch", "clear": f"relaunch the seat: {relaunch}"}
    if newest["seat_pid"] is not None:
        return {"status": "effective", "clear": None}
    board = command_names.render("board", "--project", grant.project_key)
    return {
        "status": "unverified",
        "clear": (
            "wait for the seat to register (its channel registration proves "
            f"it is running; `{board}` shows it), or read the seat's pane: if "
            "it says `seat not started`, follow the clear it names, then "
            f"relaunch the seat: {relaunch}"
        ),
    }


def grant_status(executor: Any, cell_id: str) -> dict[str, Any] | None:
    """The grant in force for one cell and whether its running launch
    carries it, or ``None`` when the cell has no grant."""

    grant = current_grant(executor, cell_id)
    if grant is None:
        return None
    return {
        "account_alias": grant.account_alias,
        "scope": grant.scope,
        "role": grant.role,
        "granted_at": grant.recorded_at,
        "grant_event_id": grant.event_id,
        **launch_status(executor, grant),
    }


def list_grants(executor: Any, project_key: str) -> list[dict[str, Any]]:
    """Every grant key in force for the project (newest per key), with the
    live cells it applies to and each one's effective/pending status."""

    rows = executor.execute(
        "SELECT event_id, aggregate_type, aggregate_id, occurred_at, payload_json "
        "FROM events WHERE event_type = ? ORDER BY sequence",
        (GRANT_EVENT,),
    ).fetchall()
    newest: dict[tuple[str, str], Any] = {}
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        if payload.get("project_key") != project_key:
            continue
        newest[(str(row["aggregate_type"]), str(row["aggregate_id"]))] = (
            row,
            payload,
        )
    placeholders = ", ".join("?" for _ in _LIVE_STATES)
    live = [
        str(row["cell_id"])
        for row in executor.execute(
            "SELECT cell_id FROM project_cells WHERE project_key = ? "
            f"AND state IN ({placeholders}) ORDER BY rowid",
            (project_key, *_LIVE_STATES),
        ).fetchall()
    ]
    reviewer = f"{REVIEWER_SEAT_CELL_PREFIX}{project_key}"
    if executor.execute(
        "SELECT 1 FROM worker_bindings WHERE cell_id = ? LIMIT 1", (reviewer,)
    ).fetchone():
        live.append(reviewer)
    result = []
    for (_, _), (row, payload) in sorted(
        newest.items(), key=lambda item: str(item[1][0]["occurred_at"])
    ):
        scope = str(payload.get("target") or "cell")
        cells = []
        for cell in live:
            grant = current_grant(executor, cell)
            if grant is None or grant.event_id != str(row["event_id"]):
                continue
            cells.append({"cell_id": cell, **launch_status(executor, grant)})
        result.append(
            {
                "scope": scope,
                "role": payload.get("role"),
                "cell_id": payload.get("cell_id"),
                "account_alias": payload.get("account_alias"),
                "granted_at": str(row["occurred_at"]),
                "applies_to": cells,
                # INFRA-608: the separation rule, and whether this grant
                # was adopted from a manual /login (and in which seat).
                "separate_from": list(payload.get("separate_from") or []),
                "source": payload.get("source") or "grant",
                "adopted_from_seat": payload.get("seat"),
            }
        )
    return result


__all__ = [
    "GrantRefused",
    "GrantTarget",
    "grant_status",
    "launch_status",
    "list_grants",
    "resolve_target",
    "run_grant",
]
