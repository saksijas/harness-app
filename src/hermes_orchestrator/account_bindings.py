"""INFRA-587 S587-A: which account each seat alias is bound to, read
from the journal.

There is no second representation here. The rows and the newest-wins
rule are exactly the ones
:meth:`hermes_orchestrator.account_switch.ProfileCapacityEvidence._latest_account_fingerprints`
already groups capacity by: ``account_switch.bound`` (its seat alias,
plus the destination alias when the destination is itself a seat) and
seat-kind ``account_alias.bound``, scanned in sequence order so a later
row always wins. This module only keeps more of each winning row: the
``accounts.yaml`` alias it names, and the cell/session a grant landed on.

``account_alias`` is recorded on rows written since INFRA-587. For an
older row it is derived, when possible, from the one canonical alias
whose newest binding holds the same account fingerprint; the result
says which (``account_alias_source``). Nothing here is identity: the
fingerprints are copied as journaled and never recomputed.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

_ALIAS_BOUND = "account_alias.bound"
_SWITCH_BOUND = "account_switch.bound"
#: ``account_switch.HANDED_BACK_EVENT``: a seat reseed that ends the
#: seat's switch binding (the seat runs its own stored login again).
_HANDED_BACK = "account_switch.handed_back"


@dataclass(frozen=True, slots=True)
class SeatBinding:
    """The newest binding of one seat alias."""

    alias: str
    account_alias: str | None
    #: ``"recorded"`` (the row names it), ``"derived"`` (matched against
    #: the canonical bindings), or ``None`` (unknown).
    account_alias_source: str | None
    account_fingerprint: str | None
    account_uuid_fingerprint: str | None
    reason: str | None
    cell_id: str | None
    session_id: str | None
    bound_at: str
    event_type: str
    event_id: str
    sequence: int
    #: True when an ``account_switch.handed_back`` for this seat is newer
    #: than the binding: the seat was reseeded onto its own login, which
    #: journals no ``account_alias.bound``, so the binding no longer
    #: describes what the seat runs. (The capacity reader does not look
    #: at hand-backs; this flag is what ``board`` and ``grant`` add.)
    handed_back: bool = False


def _text(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _canonical_owners(rows: list[Any]) -> dict[str, set[str]]:
    """Fingerprint -> the canonical aliases whose NEWEST binding holds it."""

    newest: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if str(row["event_type"]) != _ALIAS_BOUND:
            continue
        payload = json.loads(str(row["payload_json"]))
        alias = _text(payload, "alias")
        if payload.get("kind") == "canonical" and alias:
            newest[alias] = payload
    owners: dict[str, set[str]] = {}
    for alias, payload in newest.items():
        for key in ("account_uuid_fingerprint", "account_fingerprint"):
            fingerprint = _text(payload, key)
            if fingerprint:
                owners.setdefault(fingerprint, set()).add(alias)
    return owners


def latest_bindings(executor: Any) -> dict[str, SeatBinding]:
    """Every seat alias's newest binding, keyed by seat alias.

    ``executor`` is a :class:`~hermes_orchestrator.database.Database` or
    an open connection (anything with ``execute``). Read-only."""

    rows = executor.execute(
        "SELECT sequence, event_id, occurred_at, event_type, payload_json "
        "FROM events WHERE event_type IN (?, ?) ORDER BY sequence",
        (_SWITCH_BOUND, _ALIAS_BOUND),
    ).fetchall()
    latest: dict[str, SeatBinding] = {}
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        # The same skip rule as the capacity reader: a row with no
        # account fingerprint of either kind groups nothing.
        if not (
            _text(payload, "account_fingerprint")
            or _text(payload, "account_uuid_fingerprint")
        ):
            continue
        event_type = str(row["event_type"])
        common = {
            "account_fingerprint": _text(payload, "account_fingerprint"),
            "account_uuid_fingerprint": _text(payload, "account_uuid_fingerprint"),
            "bound_at": str(row["occurred_at"]),
            "event_type": event_type,
            "event_id": str(row["event_id"]),
            "sequence": int(row["sequence"]),
        }
        if event_type == _ALIAS_BOUND:
            alias = _text(payload, "alias")
            if payload.get("kind") != "seat" or alias is None:
                continue
            account_alias = _text(payload, "account_alias")
            latest[alias] = SeatBinding(
                alias=alias,
                account_alias=account_alias,
                account_alias_source="recorded" if account_alias else None,
                reason=_text(payload, "reason"),
                cell_id=_text(payload, "cell_id"),
                session_id=_text(payload, "session_id"),
                **common,
            )
            continue
        destination_kind = _text(payload, "destination_kind") or "seat"
        destination = _text(payload, "destination_alias")
        account_alias = destination if destination_kind == "canonical" else None
        aliases = [_text(payload, "seat_alias")]
        if destination_kind == "seat":
            aliases.append(destination)
        for alias in aliases:
            if alias is None:
                continue
            latest[alias] = SeatBinding(
                alias=alias,
                account_alias=account_alias,
                account_alias_source="recorded" if account_alias else None,
                reason="account_switch",
                cell_id=_text(payload, "cell_id"),
                session_id=_text(payload, "session_id"),
                **common,
            )
    owners = _canonical_owners(rows)
    for alias, binding in list(latest.items()):
        if binding.account_alias is not None:
            continue
        for fingerprint in (
            binding.account_uuid_fingerprint,
            binding.account_fingerprint,
        ):
            matches = owners.get(fingerprint or "", set())
            if len(matches) == 1:
                latest[alias] = replace(
                    binding,
                    account_alias=next(iter(matches)),
                    account_alias_source="derived",
                )
                break
    for row in executor.execute(
        "SELECT sequence, json_extract(payload_json, '$.seat_alias') AS seat "
        "FROM events WHERE event_type = ?",
        (_HANDED_BACK,),
    ).fetchall():
        binding = latest.get(str(row["seat"]))
        if binding is not None and int(row["sequence"]) > binding.sequence:
            latest[binding.alias] = replace(binding, handed_back=True)
    return latest


__all__ = ["SeatBinding", "latest_bindings"]
