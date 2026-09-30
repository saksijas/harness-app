"""INFRA-587: one long-lived Claude setup token per ``accounts.yaml``
account, stored once, and handed to a granted seat at launch.

Storage. The token lives in the macOS Keychain only, as the
generic-password item ``service=`` :data:`ACCOUNT_CREDENTIAL_SERVICE`,
``account=<alias>`` (the existing :class:`~hermes_orchestrator.keychain.
Keychain` port; the value is written through ``security -i`` on stdin
and read back through a pipe, never an argv). The service is outside
``standard_mcp.SECRET_SERVICE_PREFIX``, so ``mcp-keychain-exec`` can never
be pointed at it. Nothing here writes a seat folder, a config file, an
event payload or a log line with the value: the journal carries the
alias and a non-reversible credential-version marker (the same
``sha256[:16]`` rule as ``account_switch._credential_version``).

Launch. :func:`seat_credential_exec` is what a granted seat's command
runs first (``cmux.seat_credential_prefix``: the command names the CELL
and the grant's event id, never the account or the value). At exec time
it reads the cell's current grant from the journal, reads that account's
token from the Keychain and ``execvpe``\\ s the wrapped command with its
caller's environment plus ``CLAUDE_CODE_OAUTH_TOKEN`` and nothing else
(the environment contract in ``docs/infra-587-grant.md``). A refusal
(exit 78) is recorded as a ``lead.launch_failed`` control operation
keyed by the launch's identity (cell, grant event id, session), which
``grant list`` and ``explain`` read back as the seat's typed status.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TextIO

from hermes_orchestrator import command_names
from hermes_orchestrator.account_switch import (
    _config_dir_fingerprint,
)
from hermes_orchestrator.account_switch import (
    _credential_version as credential_version,
)
from hermes_orchestrator.cmux import managed_route_prefix_length
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.keychain import (
    Keychain,
    KeychainItemMissing,
    KeychainReadError,
    KeychainWriteError,
)
from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

#: The Keychain service every enrolled account token is stored under.
ACCOUNT_CREDENTIAL_SERVICE = "harness-account-oauth"
#: The one variable the token is delivered as.
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
ENROLLED_EVENT = "account_credential.enrolled"
GRANT_EVENT = "account_grant.recorded"
_CREDENTIAL_AGGREGATE = "account_credential"
_GRANT_AGGREGATE = "project_cell"
_ROLE_GRANT_AGGREGATE = "project_role"
#: ``sysexits.h`` ``EX_CONFIG``, as ``mcp-keychain-exec`` uses it: the
#: seat is not started because its credential is unavailable.
CREDENTIAL_UNAVAILABLE_EXIT = 78

#: A ``claude setup-token`` token: the ``sk-ant-oat<nn>-`` prefix and a
#: URL-safe body, bounded on both sides by a non-token character. A
#: cheap shape check only -- nothing is sent anywhere.
_SETUP_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{20,1024}(?![A-Za-z0-9_-])"
)
#: A terminal control sequence (CSI, OSC, or a two-byte escape) as Ink
#: writes around ``claude setup-token``'s banner.
_ANSI = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)
#: What follows a token that was hard-wrapped across lines: the rest of
#: the line is empty and the next line is nothing but token characters.
_WRAPPED_REST = re.compile(r"[ \t]*\r?\n[ \t]*[A-Za-z0-9_-]+[ \t]*(?:\r?\n|$)")


class CredentialRefused(ValueError):
    """A credential or grant pre-condition failed; nothing was written.
    The message never carries a token."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class AccountCredentialStore(Protocol):
    def exists(self, alias: str) -> bool: ...

    def read(self, alias: str) -> str: ...

    def replace(self, alias: str, token: str) -> None: ...


class KeychainAccountCredentials:
    """:class:`AccountCredentialStore` over the macOS Keychain."""

    def __init__(self, keychain: Keychain | None = None) -> None:
        self._keychain = keychain if keychain is not None else Keychain()

    def exists(self, alias: str) -> bool:
        return self._keychain.exists(ACCOUNT_CREDENTIAL_SERVICE, alias)

    def read(self, alias: str) -> str:
        return self._keychain.read_classified(ACCOUNT_CREDENTIAL_SERVICE, alias)

    def replace(self, alias: str, token: str) -> None:
        self._keychain.replace(ACCOUNT_CREDENTIAL_SERVICE, alias, token)


def known_account_aliases(accounts: Any) -> set[str]:
    return set() if accounts is None else {a.alias for a in accounts.accounts}


def extract_setup_token(text: str) -> str:
    """The one ``claude setup-token`` token in ``text`` -- a pasted value
    or the command's whole piped output, banner, terminal control codes
    and all. Refuses (``malformed_token``, never echoing ``text``) when
    there is not exactly one, or when it looks hard-wrapped across lines
    (the part before the break alone would pass the shape check)."""

    plain = _ANSI.sub("", text)
    matches = list(_SETUP_TOKEN.finditer(plain))
    if len(matches) != 1:
        raise CredentialRefused(
            "malformed_token",
            f"the input holds {len(matches)} `claude setup-token` tokens "
            "(sk-ant-oatNN-...), not exactly one -- nothing was written",
        )
    match = matches[0]
    if _WRAPPED_REST.match(plain, match.end()) is not None:
        raise CredentialRefused(
            "malformed_token",
            "the token looks wrapped across two lines; join it into one line, "
            "then paste it at the prompt or pipe it -- nothing was written",
        )
    return match.group(0)


def enroll(
    database: Any,
    store: AccountCredentialStore,
    accounts: Any,
    *,
    alias: str,
    token: str,
) -> dict[str, Any]:
    """Store (or replace) one account's setup token and journal the
    enrolment. Refusals write nothing. The receipt never carries the
    token or its version marker.

    Replay is decided from the STORED value: when the Keychain already
    holds exactly this token nothing is written there, and the journal
    is appended to only if its newest enrolment names another version
    (an item placed by hand, say)."""

    if alias not in known_account_aliases(accounts):
        # The value is not echoed: a token mistakenly given as
        # ``--account <TOK>`` must never reach the output.
        raise CredentialRefused(
            "destination_unknown_alias",
            "the --account value is not an accounts.yaml account alias (not "
            "echoed) -- nothing was written",
        )
    token = extract_setup_token(token)
    version = credential_version(token)
    try:
        try:
            stored: str | None = store.read(alias)
        except KeychainItemMissing:
            stored = None
        journaled = _newest_enrolled_version(database, alias) == version
        if stored == token and journaled:
            return {
                "ok": True,
                "command": "credential enroll",
                "account_alias": alias,
                "replaced": False,
                "replay": True,
                "enrolled_at": _newest_enrolments(database).get(alias),
            }
        replaced = stored is not None and stored != token
        if stored != token:
            store.replace(alias, token)
    except (KeychainReadError, KeychainWriteError, OSError) as error:
        raise CredentialRefused(
            "credential_store_failed",
            f"the Keychain read or write failed ({type(error).__name__})",
        ) from error
    event = EventInput(
        event_type="account_credential.enrolled",
        aggregate_type=_CREDENTIAL_AGGREGATE,
        aggregate_id=alias,
        payload={
            "alias": alias,
            "credential_version": version,
            "replaced": replaced,
        },
        actor="operator",
    )
    with database.transaction() as connection:
        record = EventStore(database).append(connection, event)
    return {
        "ok": True,
        "command": "credential enroll",
        "account_alias": alias,
        "replaced": replaced,
        "replay": False,
        "enrolled_at": record.occurred_at,
    }


def _newest_enrolled_version(executor: Any, alias: str) -> str | None:
    row = executor.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (ENROLLED_EVENT, _CREDENTIAL_AGGREGATE, alias),
    ).fetchone()
    if row is None:
        return None
    value = json.loads(str(row["payload_json"])).get("credential_version")
    return None if value is None else str(value)


def _newest_enrolments(executor: Any) -> dict[str, str]:
    rows = executor.execute(
        "SELECT aggregate_id, occurred_at FROM events WHERE event_type = ? "
        "ORDER BY sequence",
        (ENROLLED_EVENT,),
    ).fetchall()
    return {str(row["aggregate_id"]): str(row["occurred_at"]) for row in rows}


def list_credentials(
    executor: Any, store: AccountCredentialStore, accounts: Any
) -> list[dict[str, Any]]:
    """Every ``accounts.yaml`` alias: enrolled (the Keychain item exists,
    probed without reading it) and when it was last enrolled."""

    enrolled_at = _newest_enrolments(executor)
    result = []
    for alias in sorted(known_account_aliases(accounts)):
        try:
            present: bool | None = store.exists(alias)
        except (KeychainReadError, OSError):
            present = None
        result.append(
            {
                "account_alias": alias,
                "enrolled": present,
                "enrolled_at": enrolled_at.get(alias),
            }
        )
    return result


@dataclass(frozen=True, slots=True)
class SeatGrant:
    """The grant in force for one cell. ``scope`` is ``"cell"`` (a
    ``grant --cell`` for exactly this cell) or ``"role"`` (a ``grant
    --role`` for the project lane role, inherited by whichever cell holds
    that role -- so a replacement cell keeps it)."""

    cell_id: str
    project_key: str
    role: str | None
    account_alias: str
    recorded_at: str
    event_id: str
    scope: str = "cell"
    #: INFRA-608: roles of the same project whose granted account this
    #: grant's account must never be (``grant --separate-from``). Checked
    #: when a manual login is adopted and reported; it never blocks.
    separate_from: tuple[str, ...] = ()
    #: INFRA-608: :data:`SEAT_LOGIN_CREDENTIAL` for a grant adopted from a
    #: manual ``/login`` -- the seat's own stored login is the credential
    #: when the launch runs in exactly that seat's directory
    #: (:attr:`seat_config_dir_fingerprint`); ``None`` for an operator
    #: ``grant`` (the account's enrolled token).
    credential_source: str | None = None
    seat_config_dir_fingerprint: str | None = None


#: ``project_cells.lane_role`` -> the grant role name: the one mapping
#: (``account_grant`` inverts it).
LANE_GRANT_ROLES = {"development": "builder", "harness": "harness"}
GRANT_ROLES = ("builder", "harness", "reviewer")
#: INFRA-608: a grant adopted from a manual ``/login`` in a seat: the
#: seat's own stored login is the credential (never a copy of a canonical
#: store, so using it cannot revoke anyone else's refresh grant).
SEAT_LOGIN_CREDENTIAL = "seat_login"


def launch_dir_fingerprint(config_dir: str | os.PathLike[str]) -> str:
    """The fingerprint a ``seat_login`` grant names its seat directory by:
    ``account_switch._config_dir_fingerprint`` of the RESOLVED path, so
    the census's registered spelling and the launch's ``CLAUDE_CONFIG_DIR``
    agree. Never the path itself."""

    return _config_dir_fingerprint(Path(os.path.realpath(config_dir)))


def role_grant_key(project_key: str, role: str) -> str:
    return f"{project_key}:{role}"


def cell_project_role(executor: Any, cell_id: str) -> tuple[str, str] | None:
    """The ``(project_key, role)`` a cell holds, from the cell row (or
    the reviewer-seat id), or ``None`` for an unknown cell."""

    if cell_id.startswith(REVIEWER_SEAT_CELL_PREFIX):
        project = cell_id[len(REVIEWER_SEAT_CELL_PREFIX) :]
        return (project, "reviewer") if project else None
    row = executor.execute(
        "SELECT project_key, lane_role FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if row is None:
        return None
    role = LANE_GRANT_ROLES.get(str(row["lane_role"]))
    return None if role is None else (str(row["project_key"]), role)


def _newest_grant_row(executor: Any, aggregate_type: str, aggregate_id: str) -> Any:
    return executor.execute(
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (GRANT_EVENT, aggregate_type, aggregate_id),
    ).fetchone()


def _grant_from_row(row: Any, *, cell_id: str, scope: str) -> SeatGrant:
    payload = json.loads(str(row["payload_json"]))
    separate = payload.get("separate_from")
    source = payload.get("credential_source")
    seat_dir = payload.get("seat_config_dir_fingerprint")
    return SeatGrant(
        cell_id=cell_id,
        project_key=str(payload.get("project_key") or ""),
        role=payload.get("role"),
        account_alias=str(payload["account_alias"]),
        recorded_at=str(row["occurred_at"]),
        event_id=str(row["event_id"]),
        scope=scope,
        separate_from=(
            tuple(str(role) for role in separate) if isinstance(separate, list) else ()
        ),
        credential_source=str(source) if isinstance(source, str) else None,
        seat_config_dir_fingerprint=(
            str(seat_dir) if isinstance(seat_dir, str) else None
        ),
    )


def cell_scoped_grant(executor: Any, cell_id: str) -> SeatGrant | None:
    """The newest ``grant --cell`` for exactly this cell, or ``None``."""

    row = _newest_grant_row(executor, _GRANT_AGGREGATE, cell_id)
    return None if row is None else _grant_from_row(row, cell_id=cell_id, scope="cell")


def grant_by_event(executor: Any, event_id: str, *, cell_id: str) -> SeatGrant | None:
    """The grant recorded by exactly ``event_id``, or ``None`` when no
    grant event has that id."""

    row = executor.execute(
        "SELECT event_id, occurred_at, payload_json, aggregate_type FROM events "
        "WHERE event_id = ? AND event_type = ?",
        (event_id, GRANT_EVENT),
    ).fetchone()
    if row is None:
        return None
    scope = "role" if str(row["aggregate_type"]) == _ROLE_GRANT_AGGREGATE else "cell"
    return _grant_from_row(row, cell_id=cell_id, scope=scope)


def role_scoped_grant(
    executor: Any, project_key: str, role: str, *, cell_id: str = ""
) -> SeatGrant | None:
    """The newest ``grant --role`` for the project lane role, or ``None``."""

    row = _newest_grant_row(
        executor, _ROLE_GRANT_AGGREGATE, role_grant_key(project_key, role)
    )
    return None if row is None else _grant_from_row(row, cell_id=cell_id, scope="role")


def current_grant(executor: Any, cell_id: str) -> SeatGrant | None:
    """The grant in force for ``cell_id``, or ``None``: its own ``--cell``
    grant when one exists, otherwise the ``--role`` grant of the
    ``(project, role)`` the cell row holds. ``executor`` is a
    :class:`~hermes_orchestrator.db.Database` or a raw connection."""

    own = cell_scoped_grant(executor, cell_id)
    if own is not None:
        return own
    held = cell_project_role(executor, cell_id)
    if held is None:
        return None
    return role_scoped_grant(executor, held[0], held[1], cell_id=cell_id)


def grant_event(
    *,
    project_key: str,
    cell_id: str | None,
    role: str | None,
    account_alias: str,
    target: str,
    previous_account_alias: str | None,
    separate_from: Sequence[str] = (),
    adopted_login: Mapping[str, Any] | None = None,
) -> EventInput:
    """One ``account_grant.recorded`` event. ``target="cell"`` is keyed
    by the cell id; ``target="role"`` by ``project:role`` (``cell_id`` is
    ``None`` -- the grant follows the role across cell replacement).

    INFRA-608: ``separate_from`` (roles, when given) is recorded as the
    grant's separation rule. ``adopted_login`` marks a grant adopted from
    a manual ``/login`` (``seat_login_adoption``): its ``seat`` and
    ``seat_config_dir_fingerprint`` are recorded with ``source:
    "manual_login"`` and ``credential_source: "seat_login"``. Neither
    key is written when absent, so an ordinary grant's payload is
    unchanged."""

    if target == "cell":
        if not cell_id:
            raise ValueError("a cell grant names its cell")
        aggregate_type, aggregate_id = _GRANT_AGGREGATE, cell_id
    elif target == "role":
        if role not in GRANT_ROLES:
            raise ValueError(f"unknown role {role!r}")
        aggregate_type = _ROLE_GRANT_AGGREGATE
        aggregate_id = role_grant_key(project_key, role)
        cell_id = None
    else:
        raise ValueError(f"unknown grant target {target!r}")
    payload: dict[str, Any] = {
        "project_key": project_key,
        "cell_id": cell_id,
        "role": role,
        "account_alias": account_alias,
        "target": target,
        "previous_account_alias": previous_account_alias,
    }
    if separate_from:
        unknown = [name for name in separate_from if name not in GRANT_ROLES]
        if unknown:
            raise ValueError(f"unknown separation role(s) {unknown!r}")
        payload["separate_from"] = sorted(set(separate_from))
    if adopted_login is not None:
        payload.update(
            source="manual_login",
            credential_source=SEAT_LOGIN_CREDENTIAL,
            seat=str(adopted_login["seat"]),
            seat_config_dir_fingerprint=str(
                adopted_login["seat_config_dir_fingerprint"]
            ),
        )
    return EventInput(
        event_type="account_grant.recorded",
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
        actor="operator",
    )


def relaunch_command(cell_id: str, project_key: str) -> str:
    """The supported command that relaunches this seat."""

    if cell_id.startswith(REVIEWER_SEAT_CELL_PREFIX):
        start = command_names.render(
            "start-lane", "--project", project_key, "--lane", "review"
        )
        return f"`{start}` once the Reviewer session ends"
    return f"`{command_names.render('rotate-lead', '--cell', cell_id)}`"


def credential_clear(alias: str, cell_id: str, project_key: str) -> str:
    """The clear for a granted seat whose credential was unavailable at
    launch: enrol the account again, then relaunch the seat."""

    enroll_command = command_names.render("credential", "enroll", "--account", alias)
    return (
        f"`{enroll_command}` (paste the `claude setup-token` token at the "
        f"prompt), then relaunch the seat: {relaunch_command(cell_id, project_key)}"
    )


def granted_cell_switch_detail(grant: SeatGrant) -> str:
    """The ``cell_has_grant`` detail: why a granted cell is never
    account-switched, and its real clears. There is no revoke, so a
    granted cell at its usage limit waits until the limit resets, or the
    operator grants a different account and relaunches the seat."""

    regrant = command_names.render(
        "grant",
        "--project",
        grant.project_key,
        *(
            ("--role", grant.role)
            if grant.scope == "role" and grant.role
            else ("--cell", grant.cell_id)
        ),
        "--account",
        "<account-alias>",
    )
    resume = command_names.render(
        "account-switch", "resume", "--switch-id", "<switch-id>"
    )
    return (
        f"cell {grant.cell_id!r} is granted account {grant.account_alias!r} "
        f"({grant.scope} grant); an account switch would run it on a second "
        "account the grant does not name -- nothing was written. Clear: the "
        f"usage limit resets, or grant a different account (`{regrant}`) then "
        f"relaunch the seat: {relaunch_command(grant.cell_id, grant.project_key)}"
        f". A switch already begun for this cell finishes with `{resume}`"
    )


def credential_failure_key(cell_id: str, grant_id: str, launch_id: str) -> str:
    """The ``lead.launch_failed`` dedup key of one wrapper refusal: the
    grant event id and the launch id its wrapper argv names (``--grant``,
    ``--launch``), never a session, a time or a row position. A later
    launch -- a same-session resume included -- is a new row with its
    own id, so an old refusal never applies to it (security critique
    B2; pre-submission critique B1 of correction 57590d49)."""

    return f"lead.launch_failed:credential:{cell_id}:{grant_id}:{launch_id}"


#: The launch id a relaunch's wrapper names when the cell has no launch
#: row yet.
NO_LAUNCH_ID = "none"


def newest_launch_row(executor: Any, cell_id: str) -> Any:
    """The cell's newest ``managed_launches`` row (by rowid, the insert
    order), or ``None``: the launch ``grant list`` judges, the one a
    relaunch that records no row of its own relaunches (and, by its
    ``launched_at``, the moment the usage census attributes a granted
    seat from)."""

    return executor.execute(
        "SELECT launch_id, command, session_id, seat_pid, launched_at "
        "FROM managed_launches "
        "WHERE cell_id = ? ORDER BY rowid DESC LIMIT 1",
        (cell_id,),
    ).fetchone()


def seat_credential_prefix_for(
    database: Any, *, repo_root: Path, state_dir: Path
) -> Callable[..., tuple[str, ...] | None]:
    """The production ``seat_credential_prefix`` seam: a granted cell's
    launch starts with the closed wrapper (names the cell, the current
    grant's event id and the launch attempt's id only).

    ``launch_id`` is the id the caller records this launch's
    ``managed_launches`` row under -- the seater pre-allocates it
    (``cmux_surfaces._activate_lead_seat``), so a pane that refuses
    before its row commits is still keyed to it exactly. Omitted by a
    relaunch that records no row before its respawn (``restart-stalled-
    lead``, ``adopt-hooks``, ``restore-channel``/``rehome-lead``): its
    wrapper names the cell's newest row, the launch it relaunches, read
    when the command is composed."""

    from hermes_orchestrator.cmux import seat_credential_prefix

    def resolve(cell_id: str, launch_id: str | None = None) -> tuple[str, ...] | None:
        grant = current_grant(database, cell_id)
        if grant is None:
            return None
        if launch_id is None:
            newest = newest_launch_row(database, cell_id)
            launch_id = NO_LAUNCH_ID if newest is None else str(newest["launch_id"])
        return seat_credential_prefix(
            repo_root=repo_root,
            state_dir=state_dir,
            cell_id=cell_id,
            grant_id=grant.event_id,
            launch_id=launch_id,
        )

    return resolve


def _read_grant_read_only(state_dir: Path, cell_id: str) -> SeatGrant | None:
    path = state_dir / "state.db"
    if not path.is_file():
        raise OSError("state database missing")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return current_grant(connection, cell_id)
    finally:
        connection.close()


def _is_claude_executable(executable: str) -> bool:
    """``claude`` on PATH, or an absolute path whose file is ``claude``
    (a resolved configured executable) -- never a relative path."""

    return executable == "claude" or (
        os.path.isabs(executable) and Path(executable).name == "claude"
    )


def _is_own_route_launch(target: Sequence[str], state_dir: Path) -> bool:
    """The exact ``<state>/bin/hermes-orchestrator ... claude-launch``
    route launcher of THIS state dir (``managed_route_prefix_length``)."""

    if managed_route_prefix_length(target) is None:
        return False
    # ``managed_route_prefix_length`` already pins target[0] to
    # ``<target[4]>/bin/hermes-orchestrator``; pin target[4] to us.
    return Path(target[4]).resolve() == Path(state_dir).resolve()


#: The argv flags a wrapped claude launch names its session with.
_SESSION_FLAGS = ("--session-id", "--resume", "-r")


def _target_session(target: Sequence[str]) -> str:
    """The session the wrapped launch starts or resumes, or ``""``."""

    for index, token in enumerate(target[:-1]):
        if token in _SESSION_FLAGS:
            return target[index + 1]
    return ""


def _record_credential_failure(
    state_dir: Path,
    grant: SeatGrant,
    *,
    cell_id: str,
    grant_id: str,
    launch_id: str,
    session_id: str,
    reason: str,
) -> None:
    """Best-effort durable record of one wrapper refusal, through the
    existing ``lead.launch_failed`` control operation (``claude.
    control_launch_failure_recorder``'s kind), keyed to the launch it
    refused (:func:`credential_failure_key`) so ``grant list``/``explain``
    can name it.

    Never raises: the seat is refused either way, and the pane line still
    says why. The connection waits the resolved default busy timeout
    (``db.resolve_busy_timeout_ms``) like every other production caller.
    A lost record is safe for a launch that records its own row (the
    seater: that row has no pid until its seat registers, so ``grant
    list`` reads ``unverified``, never ``effective``). A relaunch that
    records no row before its respawn is keyed to the row it relaunches,
    which may still carry the previous seat's pid: there a lost record
    reads ``effective`` until the next launch (the documented residual,
    docs/infra-587-grant.md)."""

    with suppress(Exception):
        from hermes_orchestrator.control_operations import ControlOperations
        from hermes_orchestrator.db import Database

        database = Database.open(state_dir / "state.db")
        try:
            ControlOperations(database, events=EventStore(database)).record(
                kind="lead.launch_failed",
                project_key=grant.project_key or "unassigned",
                cell_id=cell_id,
                session_id=session_id or "unknown",
                result={
                    "exit_code": CREDENTIAL_UNAVAILABLE_EXIT,
                    "credential_status": reason,
                    "account_alias": grant.account_alias,
                    "grant_event_id": grant_id,
                    "launch_id": launch_id,
                    "clear": credential_clear(
                        grant.account_alias, cell_id, grant.project_key
                    ),
                },
                reason=(
                    "the seat-credential wrapper refused to start the seat: "
                    f"account {grant.account_alias!r}'s credential is "
                    "unavailable"
                ),
                dedup_key=credential_failure_key(cell_id, grant_id, launch_id),
                permanent=True,
            )
        finally:
            database.close()


def _runs_on_seat_login(grant: SeatGrant, env: Mapping[str, str]) -> bool:
    """Whether ``grant`` is a ``seat_login`` grant and this launch runs in
    exactly the seat directory it was adopted from. Anywhere else (a
    role grant that followed its role onto another seat) the account's
    enrolled token is required as for any grant."""

    if grant.credential_source != SEAT_LOGIN_CREDENTIAL:
        return False
    launch_dir = env.get("CLAUDE_CONFIG_DIR")
    return (
        bool(launch_dir)
        and grant.seat_config_dir_fingerprint is not None
        and launch_dir_fingerprint(str(launch_dir)) == grant.seat_config_dir_fingerprint
    )


def seat_credential_exec(
    *,
    state_dir: Path,
    cell_id: str,
    grant_id: str,
    command: Sequence[str],
    launch_id: str,
    store: AccountCredentialStore | None = None,
    grant_reader: Callable[[Path, str], SeatGrant | None] | None = None,
    environ: Mapping[str, str] | None = None,
    execvpe: Callable[[str, Sequence[str], Mapping[str, str]], object] | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Exec ``command`` with the cell's granted account token in its
    environment only. Returns (instead of exec'ing) only on refusal,
    with one stderr line that never carries the token.

    The environment contract (correction 760829dc packet 1): the exec'd
    command gets exactly this process's environment -- which, run as
    ``<interpreter> -m hermes_orchestrator``, is the caller's own, PATH
    included and no ``VIRTUAL_ENV`` added -- minus any inherited
    ``CLAUDE_CODE_OAUTH_TOKEN``, plus the granted one. Nothing else is
    added, removed or rewritten.

    Fails closed: a grant whose token cannot be read never starts the
    seat on some other account. ``grant_id`` is the grant event id the
    launch was composed for (``--grant``) and ``launch_id`` the launch
    attempt (``--launch``); together they key the durable failure
    record, while the credential is always the CURRENT grant's."""

    err = stderr if stderr is not None else sys.stderr
    target = list(command)
    if target and target[0] == "--":
        target = target[1:]

    def refuse(reason: str) -> int:
        print(f"seat-credential-exec {cell_id}: {reason}; seat not started", file=err)
        return CREDENTIAL_UNAVAILABLE_EXIT

    if not target or not (
        _is_claude_executable(target[0]) or _is_own_route_launch(target, state_dir)
    ):
        return refuse("the wrapped command is not a claude launch")
    try:
        grant = (grant_reader or _read_grant_read_only)(state_dir, cell_id)
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return refuse("the cell's grant could not be read")
    env = dict(os.environ if environ is None else environ)
    # Never forward a token this process merely inherited.
    env.pop(OAUTH_TOKEN_ENV, None)
    if grant is not None and _runs_on_seat_login(grant, env):
        # INFRA-608: the grant was adopted from a manual /login in THIS
        # seat directory: the seat's own stored login is the credential,
        # so the relaunch keeps the logged-in account (no token is set).
        grant = None
    if grant is not None:
        reader = store if store is not None else KeychainAccountCredentials()
        try:
            env[OAUTH_TOKEN_ENV] = reader.read(grant.account_alias)
        except (KeychainItemMissing, KeychainReadError, OSError) as error:
            status = (
                "credential_missing"
                if isinstance(error, KeychainItemMissing)
                else "credential_unreadable"
            )
            _record_credential_failure(
                state_dir,
                grant,
                cell_id=cell_id,
                grant_id=grant_id,
                launch_id=launch_id,
                session_id=_target_session(target),
                reason=status,
            )
            what = (
                "has no enrolled credential"
                if status == "credential_missing"
                else "credential could not be read"
            )
            return refuse(
                f"account {grant.account_alias!r} {what} ({status}); clear: "
                + credential_clear(grant.account_alias, cell_id, grant.project_key)
            )
    try:
        (os.execvpe if execvpe is None else execvpe)(target[0], target, env)
    except OSError as error:
        return refuse(f"cannot exec {Path(target[0]).name!r} ({type(error).__name__})")
    return 0


__all__ = [
    "ACCOUNT_CREDENTIAL_SERVICE",
    "CREDENTIAL_UNAVAILABLE_EXIT",
    "ENROLLED_EVENT",
    "GRANT_EVENT",
    "OAUTH_TOKEN_ENV",
    "SEAT_LOGIN_CREDENTIAL",
    "AccountCredentialStore",
    "CredentialRefused",
    "KeychainAccountCredentials",
    "SeatGrant",
    "credential_clear",
    "credential_failure_key",
    "credential_version",
    "current_grant",
    "enroll",
    "extract_setup_token",
    "granted_cell_switch_detail",
    "known_account_aliases",
    "launch_dir_fingerprint",
    "list_credentials",
    "newest_launch_row",
    "relaunch_command",
    "seat_credential_exec",
    "seat_credential_prefix_for",
]
