"""INFRA-456: notice, once, that a stored login changed account with no
deliberate login behind it.

INFRA-416 (``identity_notice``) answers "are two aliases one account?".
This answers a different question about ONE alias over time: "is the
account this alias's STORED login names still the one it named, or the
one a deliberate login put there?" -- the silent drift INFRA-406 found,
where a store's identity was rewritten by something other than the
operator's own ``/login`` + ``verify-account``.

The durable evidence, all passive, all already journaled or journaled
here:

* the CURRENT identity: the fingerprint of ``oauthAccount.accountUuid``
  in the alias's ONE stored-login document -- the same read, the same
  directory (``profiles.registry_for_stored_logins``) and the same
  :func:`~hermes_orchestrator.account_switch._identity_fingerprint`
  INFRA-416 uses. Never a native turn, a credential store, a Keychain
  item or a subprocess;
* the BASELINE: this module's own :data:`BASELINE_EVENT`, one per
  ``(alias, stored-login directory)`` whenever the baseline moves --
  first sight of the alias (trust on first use), a deliberate login, or
  the operator's answer to a notice. ``Each seat alias has a durable
  identity to compare against`` (acceptance 2) is exactly this row;
* the DELIBERATE LOGIN (acceptance 1): the newest ``account_alias.bound``
  whose ``config_dir_fingerprint`` is this directory's. It is written by
  ``verify-account`` (the operator's post-``/login`` binding), by a
  completed account switch's seat rebind, and by the manual-login
  supersede path -- every one of them through the ONE writer
  ``AccountSwitch._journal_alias_binding``, which already journals the
  directory and the verified account fingerprint. A change of the
  stored identity is EXPLAINED when that binding names the new identity.
* the ADOPTED LOGIN (INFRA-608): the newest :data:`ADOPTED_LOGIN_EVENT`
  (``seat_login.adopted``, written by ``seat_login_adoption``) whose
  ``config_dir_fingerprint`` is this directory's, whose
  ``account_uuid_fingerprint`` names the new identity and which was
  journaled AFTER the current baseline also EXPLAINS the change (an
  older adoption never explains a later rewrite): the operator's
  manual ``/login`` was adopted as the seat's grant, and that
  adoption's own notice is the one Coordinator notice.
  The adoption calls :func:`explain_adopted_login` in its transaction, so
  this module's writer moves the baseline and resolves a drift notice
  raised first; the tick then finds nothing to say.

Per alias, per tick:

* no readable document -> no news, no write (never a cure either);
* no baseline yet -> one :data:`BASELINE_EVENT` (``first_seen``);
* identity == baseline -> nothing (a pending notice for it is resolved
  ``cleared``: the change was undone);
* identity != baseline, explained by the newest binding -> one
  :data:`BASELINE_EVENT` (``deliberate_login``) and, if a notice is
  pending, its resolution -- ONE transaction. This is also the clearing
  step: ``verify-account`` after the login binds it, and the next tick
  clears the notice by itself;
* identity != baseline, unexplained -> ONE non-gating operator decision
  (:data:`IDENTITY_CHANGED_CATEGORY`) plus its ``operator_decision.raised``
  entry and one :data:`CHANGE_EVENT` recording what was observed -- ONE
  transaction. Its ``request_key`` names the alias and the BASELINE
  event, never an identity, so every later tick finds it pending and
  writes nothing (acceptance 4, deduplicated);
* the operator APPROVED that decision ("Mine") while the change still
  stands -> one :data:`BASELINE_EVENT` (``operator_acknowledged``) moves
  the baseline to the identity the :data:`CHANGE_EVENT` observed -- not
  to whatever the document says now, so a SECOND change between the
  raise and the answer is still news and raises its own notice;
* the operator REJECTED it ("Not mine") -> the baseline stays; quiet
  while the store still shows the rejected change, a notice again (same
  key, new row) once it shows yet another account;
* an UNFINISHED account switch of this seat onto exactly the current
  identity (a ``seat``-kind directory only: the one a switch rewrites)
  -> nothing: the switch binds when it completes, and an abandon
  restores the baseline.

It never writes a credential, a login document or a binding, never
gates anything (the category is in
:data:`~hermes_orchestrator.operator_decisions.NON_GATING_DECISION_CATEGORIES`)
and wakes nothing when answered (``LANELESS_DECISION_CATEGORIES``).
Fingerprints (16-hex, non-reversible, the shape ``account_alias.bound``
already journals) appear only in this module's own two journal events;
the decision row and its raised entry carry alias names only.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator.account_switch import (
    ClaudeJsonUsageCache,
    _config_dir_fingerprint,
    _identity_fingerprint,
    _open_switches_on,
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

#: The decision category, non-gating and laneless (operator_decisions).
IDENTITY_CHANGED_CATEGORY = "credential_identity_changed"

#: The durable per-directory baseline: which account this alias's stored
#: login is EXPECTED to name.
BASELINE_EVENT = "stored_login.identity_recorded"

#: The journal entry of an UNEXPLAINED change, written with the notice.
CHANGE_EVENT = "stored_login.identity_changed"

#: The tick resolved a notice by itself (``resolved_by``), the
#: ``credential_identity_notice.resolved`` shape.
NOTICE_RESOLVED_EVENT = "credential_identity_change_notice.resolved"
NOTICE_RESOLVED_ANSWER = "cleared"
NOTICE_RESOLVED_BY = "daemon credential maintenance tick"
#: INFRA-608: the census adoption resolved it inside its own transaction.
ADOPTION_RESOLVED_BY = "usage census seat login adoption"

AGGREGATE_TYPE = "stored_login"

#: The binding event this module reads as "a deliberate login". Kept in
#: sync with ``account_switch._ALIAS_BOUND`` by the test suite.
DELIBERATE_LOGIN_EVENT = "account_alias.bound"

#: INFRA-608: a manual ``/login`` adopted as the seat's grant (written by
#: ``seat_login_adoption``); explains the change it adopted.
ADOPTED_LOGIN_EVENT = "seat_login.adopted"

#: Baseline reasons.
FIRST_SEEN = "first_seen"
DELIBERATE_LOGIN = "deliberate_login"
ADOPTED_LOGIN = "adopted_login"
OPERATOR_ACKNOWLEDGED = "operator_acknowledged"

#: Why a pending notice resolved when the baseline moved, per reason.
_RESOLVED_WHY = {
    DELIBERATE_LOGIN: (
        "a deliberate login (account_alias.bound for this directory) "
        "now names the stored login's account"
    ),
    ADOPTED_LOGIN: (
        "an adopted manual login (seat_login.adopted for this directory) "
        "now names the stored login's account; its adoption notice is the "
        "one to answer"
    ),
}

NOTICE_ISSUE_ID = "credential-stores"
NOTICE_PROJECT_KEY = "hermes"
NOTICE_CELL_ID = "daemon"
NOTICE_SESSION_ID = "credential-maintenance"


#: How the operator answers "Mine" -- the clearing step when no
#: ``verify-account`` kind can bind the stored-login directory.
APPROVE_COMMAND = (
    'hermes-orchestrator hermes-command --json \'{"intent": '
    '"apply_operator_decision", "decision_id": "<this decision>", '
    '"status": "approved", "answer": "mine", '
    '"source_message": "operator: that login was mine"}\''
)


def clearing_command(kind: str | None, alias: str) -> str:
    """The operator-runnable step that clears this alias's notice.

    ``seat``/``canonical``: the ``verify-account`` that journals the new
    login as deliberate (``account_alias.bound`` for exactly this
    directory). ``None``: no ``verify-account`` kind binds this directory
    -- e.g. ``config/seats.yaml`` enabled with ``stored_logins:
    profiles``, where ``--kind seat`` binds the seat-private LAUNCH
    directory instead -- so the step is approving the notice, which
    records the observed account as the alias's expected one."""

    if kind is None:
        return (
            "approve this notice (no verify-account kind binds this "
            f"stored-login directory in this layout): {APPROVE_COMMAND}"
        )
    command = (
        "python -m hermes_orchestrator.account_switch verify-account "
        f"--kind {kind} --alias {alias}"
    )
    if kind == "canonical":
        command += (
            " (add --reassign --reason '<why>' when it refuses "
            "alias_reassigned: the alias was bound to the previous account)"
        )
    return command


@dataclass(frozen=True, slots=True)
class DriftReport:
    """What one pass did, in request keys and alias names only."""

    recorded: tuple[str, ...] = ()
    raised: tuple[str, ...] = ()
    already_pending: tuple[str, ...] = ()
    resolved: tuple[str, ...] = ()
    acknowledged: tuple[str, ...] = ()

    @property
    def wrote(self) -> bool:
        return bool(self.recorded or self.raised or self.resolved or self.acknowledged)


@dataclass(frozen=True, slots=True)
class _Baseline:
    event_id: str
    fingerprint: str
    sequence: int


@dataclass(frozen=True, slots=True)
class _Plan:
    """One step for one alias. ``action`` is ``none``, ``record``,
    ``resolve`` (the change was undone), ``raise`` or ``acknowledge``."""

    action: str
    reason: str | None = None
    fingerprint: str | None = None
    evidence: Mapping[str, Any] | None = None
    pending_decision_id: str | None = None
    request_key: str | None = None


def _request_key(alias: str, baseline_event_id: str) -> str:
    return f"{IDENTITY_CHANGED_CATEGORY}:{alias}:{baseline_event_id}"


def _baseline(executor: Any, alias: str, directory: str) -> _Baseline | None:
    row = executor.execute(
        "SELECT sequence, event_id, payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.config_dir_fingerprint') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (BASELINE_EVENT, AGGREGATE_TYPE, alias, directory),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    return _Baseline(
        str(row["event_id"]),
        str(payload["account_uuid_fingerprint"]),
        int(row["sequence"]),
    )


def _newest_binding_row(executor: Any, directory: str) -> Any:
    return executor.execute(
        "SELECT sequence, event_id, payload_json FROM events "
        "WHERE event_type = ? "
        "AND json_extract(payload_json, '$.config_dir_fingerprint') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (DELIBERATE_LOGIN_EVENT, directory),
    ).fetchone()


def _newest_binding(executor: Any, directory: str) -> tuple[str, str] | None:
    """``(event_id, account_uuid_fingerprint)`` of the newest deliberate
    login bound to this DIRECTORY, whatever kind/alias journaled it."""

    row = _newest_binding_row(executor, directory)
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    bound = payload.get("account_uuid_fingerprint")
    return (str(row["event_id"]), str(bound)) if bound else None


def newest_binding_by_switch_after(
    executor: Any, directory: str, after_sequence: int
) -> bool:
    """INFRA-608: whether the newest deliberate-login binding of this
    DIRECTORY was journaled by an account switch (``by:
    "account_switch"``) after journal ``after_sequence`` -- the seat
    store was rewritten by the switch machinery, not by the operator
    typing ``/login``."""

    row = _newest_binding_row(executor, directory)
    if row is None or int(row["sequence"]) <= after_sequence:
        return False
    return json.loads(str(row["payload_json"])).get("by") == "account_switch"


def _adopted_login(executor: Any, directory: str) -> tuple[str, str, int] | None:
    """``(event_id, account_uuid_fingerprint, sequence)`` of the newest
    adopted manual login of this DIRECTORY (INFRA-608)."""

    row = executor.execute(
        "SELECT sequence, event_id, payload_json FROM events WHERE event_type = ? "
        "AND json_extract(payload_json, '$.config_dir_fingerprint') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (ADOPTED_LOGIN_EVENT, directory),
    ).fetchone()
    if row is None:
        return None
    bound = json.loads(str(row["payload_json"])).get("account_uuid_fingerprint")
    if not bound:
        return None
    return (str(row["event_id"]), str(bound), int(row["sequence"]))


def _rows_for(executor: Any, request_key: str) -> list[Any]:
    return executor.execute(
        "SELECT decision_id, status, answer, actor FROM operator_decisions "
        "WHERE category = ? AND request_key = ? ORDER BY rowid",
        (IDENTITY_CHANGED_CATEGORY, request_key),
    ).fetchall()


def _observed(executor: Any, decision_id: str) -> str | None:
    row = executor.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? "
        "AND json_extract(payload_json, '$.decision_id') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (CHANGE_EVENT, AGGREGATE_TYPE, decision_id),
    ).fetchone()
    if row is None:
        return None
    value = json.loads(str(row["payload_json"])).get("account_uuid_fingerprint")
    return str(value) if value else None


def seat_has_open_switch(executor: Any, alias: str) -> bool:
    """INFRA-608: whether an UNFINISHED account switch has ``alias`` as
    its seat (the same open-switch query every switch guard uses)."""

    return any(
        switch.source_alias == alias for switch in _open_switches_on(executor, None)
    )


def _open_switch_explains(executor: Any, alias: str, current: str) -> bool:
    """An UNFINISHED account switch whose seat is ``alias`` and whose
    verified destination account is ``current``: the seat store was
    rewritten on purpose and the switch has simply not bound yet (it
    binds only on completion -- e.g. it sits in ``adoption_uncertain``,
    INFRA-370). Read-only."""

    for switch in _open_switches_on(executor, None):
        if switch.source_alias != alias:
            continue
        row = executor.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = "
            "'account_switch' AND aggregate_id = ? AND event_type = "
            "'account_switch.destination_verified' ORDER BY sequence DESC LIMIT 1",
            (switch.switch_id,),
        ).fetchone()
        if row is None:
            continue
        payload = json.loads(str(row["payload_json"]))
        if payload.get("destination_account_uuid_fingerprint") == current:
            return True
    return False


def _plan(
    executor: Any, alias: str, directory: str, current: str, kind: str | None
) -> _Plan:
    """What (if anything) ``alias`` needs, from durable state only. Run
    once outside any transaction (so a quiet tick opens none) and again
    inside the write transaction before acting on it."""

    baseline = _baseline(executor, alias, directory)
    if baseline is None:
        return _Plan("record", reason=FIRST_SEEN, fingerprint=current)
    key = _request_key(alias, baseline.event_id)
    rows = _rows_for(executor, key)
    pending = next((row for row in rows if row["status"] == "pending"), None)
    pending_id = None if pending is None else str(pending["decision_id"])
    newest = rows[-1] if rows else None
    # The operator's answer to this baseline's newest notice, if any.
    # ``withdraw_request`` (the harness's only self-answer) stamps actor
    # ``harness``; ``resolve`` leaves the raise-time actor, so every
    # other resolved row that is not the tick's own ``cleared`` carries
    # the OPERATOR's answer.
    answered = (
        newest
        if pending is None
        and newest is not None
        and newest["answer"] != NOTICE_RESOLVED_ANSWER
        and newest["actor"] != "harness"
        else None
    )
    if current == baseline.fingerprint:
        # The expected account: nothing to say. A notice still pending
        # for this baseline named a change that has been undone; an
        # ANSWERED one is left as answered (acknowledging a change that
        # no longer exists would only move the baseline off the truth).
        if pending_id is not None:
            return _Plan("resolve", pending_decision_id=pending_id, request_key=key)
        return _Plan("none")
    if answered is not None and answered["status"] == "approved":
        # "Mine": the operator accepts the change the notice OBSERVED.
        observed = _observed(executor, str(answered["decision_id"]))
        if observed is not None and observed != baseline.fingerprint:
            return _Plan(
                "acknowledge",
                reason=OPERATOR_ACKNOWLEDGED,
                fingerprint=observed,
                evidence={"decision_id": str(answered["decision_id"])},
            )
    binding = _newest_binding(executor, directory)
    if binding is not None and binding[1] == current:
        return _Plan(
            "record",
            reason=DELIBERATE_LOGIN,
            fingerprint=current,
            evidence={"binding_event_id": binding[0]},
            pending_decision_id=pending_id,
            request_key=key,
        )
    adopted_login = _adopted_login(executor, directory)
    # An adoption explains only a change AFTER the baseline it moved:
    # once a later baseline exists (the operator acknowledged another
    # account since), a rewrite back to the adopted account is news.
    if (
        adopted_login is not None
        and adopted_login[1] == current
        and adopted_login[2] > baseline.sequence
    ):
        return _Plan(
            "record",
            reason=ADOPTED_LOGIN,
            fingerprint=current,
            evidence={"adoption_event_id": adopted_login[0]},
            pending_decision_id=pending_id,
            request_key=key,
        )
    if kind == "seat" and _open_switch_explains(executor, alias, current):
        # Mid-switch: nothing moves and nothing is raised. Completion
        # binds (and the binding moves the baseline); an abandon restores
        # the seat's own account, which is the baseline again.
        return _Plan("none", pending_decision_id=pending_id, request_key=key)
    if pending_id is not None:
        return _Plan("none", pending_decision_id=pending_id, request_key=key)
    if answered is not None:
        # "Not mine" (or an approval with nothing to acknowledge): the
        # baseline stays. Quiet while the store still shows the change
        # that was answered; a DIFFERENT account since is news again.
        observed = _observed(executor, str(answered["decision_id"]))
        if observed is None or observed == current:
            return _Plan("none")
    return _Plan("raise", fingerprint=current, request_key=key)


def _request_for(alias: str, kind: str | None, request_key: str) -> DecisionRequest:
    command = clearing_command(kind, alias)
    where = f"{kind} stored-login directory" if kind else "stored-login directory"
    if kind is None:
        mine = (
            f"{command}. Approving records the account seen when this was "
            "raised as the alias's expected account"
        )
        restore = (
            "reject this notice, then run the claude-<alias> shell function "
            "(`hermes-orchestrator claude-shell-init`) and /login the "
            "intended account; the next tick sees the expected account "
            "again. Rejecting leaves the expected account unchanged"
        )
        recommendation = (
            f"If the new account is intended, {command}; otherwise reject it "
            "and log the intended account back in"
        )
    else:
        mine = (
            f"run {command}; the next maintenance tick sees the binding and "
            "resolves this notice by itself. Approving instead records the "
            "account seen when this was raised as the alias's expected account"
        )
        restore = (
            "run the claude-<alias> shell function "
            "(`hermes-orchestrator claude-shell-init`), /login the intended "
            f"account, then {command}. Rejecting leaves the expected account "
            "unchanged"
        )
        recommendation = (
            f"If the new account is intended, run {command}; otherwise log "
            "the intended account back in and run the same command"
        )
    return DecisionRequest(
        issue_id=NOTICE_ISSUE_ID,
        project_key=NOTICE_PROJECT_KEY,
        cell_id=NOTICE_CELL_ID,
        session_id=NOTICE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"The STORED LOGIN of alias {alias} now names a different account "
            "than it did, and no deliberate login was journaled for it. Was "
            "this change yours?"
        ),
        authority_reason=(
            "which account an alias runs is the operator's to state; the "
            "runtime never re-points or rewrites a login on its own"
        ),
        facts=(
            f"alias: {alias} ({where})",
            (
                "read passively from that alias's ONE stored-login document; "
                "no native turn, credential store or Keychain item was read "
                "and no credential was written"
            ),
            (
                "a deliberate login is an account_alias.bound binding for this "
                "directory naming the new account (verify-account after "
                "/login, or a completed account switch) or an open switch "
                "of this seat onto it; none does"
            ),
            f"what clears it: {command}",
        ),
        options=(
            DecisionOption(label="Mine (approve): keep the new login", tradeoffs=mine),
            DecisionOption(
                label="Not mine (reject): restore the alias's own login",
                tradeoffs=restore,
            ),
        ),
        recommendation=recommendation,
        delay_impact=(
            "nothing is paused: this notice gates no dispatch, no candidate "
            "submit and no launch"
        ),
        paused_scope="nothing",
        urgency=URGENCY_LOW,
        category=IDENTITY_CHANGED_CATEGORY,
        request_key=request_key,
    )


def _baseline_event(
    alias: str, directory: str, plan: _Plan, correlation_id: str | None
) -> EventInput:
    return EventInput(
        event_type=BASELINE_EVENT,
        aggregate_type=AGGREGATE_TYPE,
        aggregate_id=alias,
        correlation_id=correlation_id,
        actor="daemon",
        payload={
            "alias": alias,
            "config_dir_fingerprint": directory,
            "account_uuid_fingerprint": plan.fingerprint,
            "reason": plan.reason,
            **dict(plan.evidence or {}),
        },
    )


def _resolve(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    decision_id: str,
    request_key: str,
    why: str,
    resolved_by: str = NOTICE_RESOLVED_BY,
) -> None:
    decisions.resolve_in(
        connection,
        decision_id,
        status="approved",
        answer=NOTICE_RESOLVED_ANSWER,
        source_message=why,
        next_action="nothing; the alias's expected account is current again",
    )
    events.append(
        connection,
        EventInput(
            event_type=NOTICE_RESOLVED_EVENT,
            aggregate_type="operator_decision",
            aggregate_id=decision_id,
            correlation_id=request_key,
            actor="daemon",
            payload={
                "category": IDENTITY_CHANGED_CATEGORY,
                "status": "approved",
                "answer": NOTICE_RESOLVED_ANSWER,
                "requesting_role": "daemon",
                "resolved_by": resolved_by,
                "why": why,
            },
        ),
    )


def explain_adopted_login(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    alias: str,
    config_dir: Path,
) -> None:
    """INFRA-608: inside the adoption's transaction, after its
    :data:`ADOPTED_LOGIN_EVENT` is appended: move ``alias``'s baseline to
    the adopted identity and resolve a drift notice raised for the change
    first -- through this module's own planner and writer, so the tick
    that runs next has nothing to say."""

    directory = _config_dir_fingerprint(config_dir)
    adopted = _adopted_login(connection, directory)
    if adopted is None:
        return
    plan = _plan(connection, alias, directory, adopted[1], "seat")
    report: dict[str, list[str]] = {
        name: [] for name in ("recorded", "raised", "already", "resolved", "acked")
    }
    _apply(
        connection,
        decisions,
        events,
        alias,
        directory,
        "seat",
        plan,
        report,
        resolved_by=ADOPTION_RESOLVED_BY,
    )


def notice_identity_changes(
    database: Database,
    profiles: ProfileRegistry,
    *,
    store_kinds: Mapping[str, str | None] | None = None,
    read_account_uuid: Callable[[Path], str | None] | None = None,
) -> DriftReport:
    """The ONE function the daemon's credential maintenance tick calls.

    ``profiles`` is ``registry_for_stored_logins``: one STORED-login
    directory per alias. ``store_kinds`` names the ``verify-account
    --kind`` that binds EXACTLY that directory: ``seat`` (the default)
    when it is the alias's launch directory, ``canonical`` for its
    ``config/accounts.yaml`` directory, ``None`` when no kind binds it.
    It shapes the clearing step, and only a ``seat`` directory -- the one
    an account switch rewrites -- is explained by an open switch.

    Replay-safe: every write re-plans inside its own ``BEGIN IMMEDIATE``
    on durable state, so two ticks (or two processes) converge on one
    baseline row and one notice; a quiet pass opens no transaction.
    """

    reader = read_account_uuid or ClaudeJsonUsageCache().read_login_account_uuid
    kinds: dict[str, str | None] = dict(store_kinds or {})
    decisions = OperatorDecisions(database)
    events = EventStore(database)
    report: dict[str, list[str]] = {
        name: [] for name in ("recorded", "raised", "already", "resolved", "acked")
    }
    for profile in profiles.profiles:
        account_uuid: str | None = None
        with suppress(OSError, ValueError):
            account_uuid = reader(profile.config_dir)
        if not account_uuid:
            continue  # no news: never a baseline, never a cure
        alias = profile.alias
        directory = _config_dir_fingerprint(profile.config_dir)
        current = _identity_fingerprint(account_uuid)
        kind = kinds.get(alias, "seat")
        # At most: acknowledge, then record/raise -- bounded, never a loop
        # on durable state that cannot converge.
        for _ in range(3):
            plan = _plan(database, alias, directory, current, kind)
            if plan.action == "none":
                if plan.pending_decision_id is not None:
                    report["already"].append(str(plan.request_key))
                break
            try:
                with database.transaction() as connection:
                    plan = _plan(connection, alias, directory, current, kind)
                    _apply(
                        connection,
                        decisions,
                        events,
                        alias,
                        directory,
                        kind,
                        plan,
                        report,
                    )
            except (sqlite3.IntegrityError, DecisionRefused):
                break  # a concurrent writer won; its rows are the truth
            if plan.action in ("none", "raise", "resolve"):
                break
    return DriftReport(
        recorded=tuple(report["recorded"]),
        raised=tuple(report["raised"]),
        already_pending=tuple(report["already"]),
        resolved=tuple(report["resolved"]),
        acknowledged=tuple(report["acked"]),
    )


def _apply(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    alias: str,
    directory: str,
    kind: str | None,
    plan: _Plan,
    report: dict[str, list[str]],
    *,
    resolved_by: str = NOTICE_RESOLVED_BY,
) -> None:
    if plan.action == "none":
        return
    if plan.action in ("record", "acknowledge"):
        events.append(
            connection, _baseline_event(alias, directory, plan, plan.request_key)
        )
        report["acked" if plan.action == "acknowledge" else "recorded"].append(alias)
        if plan.pending_decision_id is not None:
            _resolve(
                connection,
                decisions,
                events,
                plan.pending_decision_id,
                str(plan.request_key),
                _RESOLVED_WHY.get(
                    str(plan.reason),
                    f"the alias's expected account moved ({plan.reason})",
                ),
                resolved_by,
            )
            report["resolved"].append(str(plan.request_key))
        return
    if plan.action == "resolve":
        _resolve(
            connection,
            decisions,
            events,
            str(plan.pending_decision_id),
            str(plan.request_key),
            "the stored login names its expected account again",
            resolved_by,
        )
        report["resolved"].append(str(plan.request_key))
        return
    key = str(plan.request_key)
    decision, created = decisions.raise_request_in(
        connection, _request_for(alias, kind, key)
    )
    if not created:
        report["already"].append(key)
        return
    events.append(connection, raised_event(decision))
    events.append(
        connection,
        EventInput(
            event_type=CHANGE_EVENT,
            aggregate_type=AGGREGATE_TYPE,
            aggregate_id=alias,
            correlation_id=key,
            actor="daemon",
            payload={
                "alias": alias,
                "config_dir_fingerprint": directory,
                "account_uuid_fingerprint": plan.fingerprint,
                "decision_id": decision.decision_id,
            },
        ),
    )
    report["raised"].append(key)
