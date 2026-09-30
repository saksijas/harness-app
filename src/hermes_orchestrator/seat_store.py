"""INFRA-406: seed a seat-private credential store at launch.

The model in one paragraph. An account's STORED login (its Keychain item
with the refresh grant, plus its ``.claude.json``) lives in the account's
own directory and is written only by a deliberate native login there. A
running seat never launches from that directory: it launches from a
SEAT-PRIVATE directory, ``<seat_root>/<slot alias>``
(:class:`~hermes_orchestrator.profiles.SeatStoreLayout`), whose Keychain
item is a different item by construction (Claude Code names the item
after the launch directory). :class:`SeatStoreSeed` fills that private
store from the stored login immediately before every launch.

Two rules carry the whole design:

1. **The stored login is read, never written.** ``seed`` calls exactly
   one method of the store port on the account directory --
   ``read`` -- and reads the account's ``.claude.json``. It has no code
   path that writes, moves, preserves or deletes anything there.
2. **The seat store is disposable, except for a human login.** It holds
   an ACCESS-ONLY mirror (never a refresh grant, so nothing a seat does
   can rotate or invalidate the stored login) and it is re-seeded at
   every launch and on an interval. Every seat-store problem -- a
   half-made directory, a missing symlink, a stale or foreign mirror --
   is repaired by running ``seed`` again. What a seed never overwrites
   is a seat store SOMEBODY ELSE owns. It owns an EMPTY one; one whose
   live credential is still the mirror this seed itself last wrote
   (recorded by the newest ``seat_store.seeded`` event); and any
   access-only one that NOTHING ELSE CLAIMS -- no completed account
   switch is bound to that seat (critique of ``6c3a5d3d``, F2:
   ownership is positive proof of another owner, never "not named in my
   journal"). Anything else was put there by somebody else and is
   honored with zero credential
   writes: a COMPLETE credential is a human who ran ``/login`` in the
   pane (:attr:`SeedStatus.LOGIN_PRESENT`), and a foreign access-only
   mirror is a COMPLETED ACCOUNT SWITCH, whose own owner switch keeps
   it fresh through ``AccountSwitch.refresh_mirror``
   (:attr:`SeedStatus.SWITCHED`; INFRA-413 correction 2f9d56fb packet 1
   -- the seed used to revert such a seat to its slot's own account on
   the very next maintenance tick). The deliberate way to hand the slot
   back to its account, in both cases, is ``seat-store reseed --alias X
   --replace-login`` (``seed(..., replace_login=True)``).

Review-contract statement (``docs/review-contract.md`` sections 1-2):

- **Entry point.** :meth:`SeatStoreSeed.seed`, the service method the
  managed launch path composes immediately before it creates the seat's
  workspace (start-lane, rotate, restore all reach that one boundary).
- **State change.** Seat directory contents (``0700`` directory, a
  private ``.claude.json`` copy, ``projects``/``plugins``/``skills``
  links), then the seat's store item (one ``write_access_only``), then
  its ``seat_store.seeded`` event on aggregate ``seat_store:<slot
  alias>`` in its own short transaction. Nothing external runs under
  the state database's single writer (critique of ``6c3a5d3d``, F3):
  the keychain write is bounded by ``security``'s own 30-second
  timeout, and holding ``BEGIN IMMEDIATE`` across it starved the hook
  gates, which wait 5 s and refuse CLOSED on ``database is locked``.
  The two agree without a shared transaction because the ownership rule
  converges on its own: a store write whose event never committed reads
  back as exactly the mirror this seed was about to write, so the next
  seed owns it and journals then. The payload is
  non-secret: slot alias, account alias, the stored login's directory
  and its grant-VERSION digest (``account_switch._grant_version``,
  exactly what INFRA-388 journals), the mirror's version digest and
  expiry, and two booleans. A skipped seed records that decision as one
  deduplicated ``seat_store.seed_skipped`` event on the same aggregate
  -- both kinds of skip, a completed switch's mirror and a human
  ``/login`` (``reason=login_present``, critique F8).
- **Identity.** ``(slot alias, account alias, stored-login grant
  version)`` read at seed time.
- **Replay.** When the seat store already holds the access-only mirror
  of that exact grant version, the directory is already complete, and
  the slot's newest ``seat_store.seeded`` event already names the same
  identity, ``seed`` writes NOTHING (no store write, no file, no event)
  and answers ``replay=True``.
- **Crash between steps.** Every step is idempotent and ordered
  directory -> store -> event, so the next ``seed`` converges: a missing
  link is made, a missing store item is written, and a store write whose
  event never landed still reads as exactly the mirror this
  seed was about to write, so the next seed still owns it and journals
  the event (``store_written=false``). If the stored login ROTATED in
  between, that store is no longer any recorded mirror -- and the seed
  adopts it anyway, because nothing else claims the seat (critique F2).
- **Competing seed** (two processes, one slot): both compute the same
  mirror from the same stored login; files land by atomic replace and
  the store write is a whole-item upsert, so whichever writes last
  leaves a valid store. No lock. If the stored login advanced between
  the two reads the older mirror may land last -- still a valid token of
  the right account, converged by the next seed.
- **Refusal (zero writes anywhere).** ``account_login_missing`` -- the
  account's store has no access token; cleared by logging that account
  in natively on its own directory, then launching again.
  ``seat_root_overlaps_account_dir`` -- cleared by fixing ``seat_root``
  in ``config/seats.yaml``. ``stored_login_unresolved`` -- cleared by
  adding the alias to ``config/accounts.yaml`` or setting
  ``stored_logins: profiles``. ``seat_dir_not_private`` -- the seat
  directory does not resolve to itself (a symlink, most dangerously one
  pointing into an account directory); cleared by removing that path,
  then ``seat-store reseed --alias X``. A DISABLED layout is not a refusal: ``seed``
  answers ``disabled`` and touches nothing, so the launch path may call
  it unconditionally; neither is ``login_present`` or ``switched``
  (rule 2), which are normal, honored states that leave the seat able
  to launch.

No token, refresh grant, email or account id is journaled, logged,
returned or placed in an exception by this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import stat
import tempfile
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from hermes_orchestrator.account_switch import (
    CredentialStorePort,
    _credential_complete,
    _expires_at_datetime,
    _grant_version,
    _latest_bound_for_seat,
    _live_version,
    hand_back_event_for_seat,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import (
    SEAT_ROOT_OVERLAPS_ACCOUNT_DIR,
    SEATS_STORED_LOGIN_UNRESOLVED,
    SeatStoreLayout,
)

__all__ = [
    "AGGREGATE_TYPE",
    "LOGIN_ARTIFACT",
    "SEEDED_EVENT",
    "SHARED_DIRECTORIES",
    "SKIPPED_EVENT",
    "LaunchSeeder",
    "SeatDirNotPrivate",
    "SeatStoreSeed",
    "SeedRefusal",
    "SeedResult",
    "SeedStatus",
    "build_seat_store_seed",
    "launch_seeder",
    "seed_every_slot",
]

AGGREGATE_TYPE = "seat_store"
SEEDED_EVENT = "seat_store.seeded"
#: Correction 2f9d56fb packet 1: the per-seat record of a seed that
#: DECLINED to write, and why -- the seat store is owned by somebody
#: else. ``reason`` is the honored status:
#: ``switched`` (a completed account switch's mirror) or
#: ``login_present`` (a human ``/login``; critique of ``6c3a5d3d``, F8 --
#: that half used to journal nothing, so a slot pinned by hand was
#: invisible). Journaled
#: on the same aggregate as :data:`SEEDED_EVENT`, deduplicated on
#: ``(reason, live_version)`` against the slot's newest seat-store event
#: so a skip is visible once and not once per maintenance tick.
SKIPPED_EVENT = "seat_store.seed_skipped"

LOGIN_ARTIFACT = ".claude.json"

#: Shared with the slot's existing directory by symlink so ``--resume``,
#: auto-memory and transcripts keep working. None carries a credential.
SHARED_DIRECTORIES: tuple[str, ...] = ("projects", "plugins", "skills")

#: The ONLY keys carried from an account's ``.claude.json`` into a seat.
#: An ALLOW-LIST, deliberately: ``.claude.json`` also carries
#: ``mcpServers[*].env`` (API keys), ``customApiKeyResponses`` and
#: ``primaryApiKey``, none of which are a seat's business, and a
#: deny-list would copy whatever key the client adds next.
#:
#: ``projects`` is NOT here (INFRA-406 second critique, finding 4):
#: ``projects[<dir>]`` carries the per-project ``mcpServers`` (with
#: ``env``), ``allowedTools``/``enabledMcpjsonServers`` and the prompt
#: ``history``, so copying it would copy one level down exactly what
#: the top-level allow-list keeps out. The only entry a seat needs
#: there -- ``hasTrustDialogAccepted`` for the managed repo paths --
#: is written by :class:`~hermes_orchestrator.profiles.ProfileBootstrap`
#: against the directory the seat launches from.
_COPIED_KEYS: frozenset[str] = frozenset(
    {
        "hasCompletedOnboarding",
        "theme",
        "bypassPermissionsModeAccepted",
        "oauthAccount",
    }
)

#: Dropped from the SEAT's own document when its identity moves to
#: another account: a usage reading cached for the previous account is
#: not this seat's reading (the dashboard and the adoption barrier read
#: it per directory). Never copied in either -- it is not allow-listed.
_NOT_COPIED_KEYS: tuple[str, ...] = ("cachedUsageUtilization",)

_REFRESH_ONLY_FIELDS = ("refreshToken", "refreshTokenExpiresAt")


class SeedStatus(StrEnum):
    #: The seat store now mirrors the stored login (``replay`` says
    #: whether anything had to be written).
    SEEDED = "seeded"
    #: ``config/seats.yaml`` absent or ``enabled: false``: nothing done.
    DISABLED = "disabled"
    #: The seat store already holds a COMPLETE credential (a refresh
    #: grant), i.e. a human ran ``/login`` in that pane. The operator
    #: rule is that a manual login is honored and never reverted, so the
    #: seed wrote no credential and no directory content. It records the
    #: decision once, like every other skip (critique F8): a
    #: deduplicated :data:`SKIPPED_EVENT` with ``reason=login_present``.
    #: Cleared (the slot handed back to its account) by
    #: ``hermes-orchestrator seat-store reseed --alias X --replace-login``.
    LOGIN_PRESENT = "login_present"
    #: Correction 2f9d56fb packet 1: the seat store holds an access-only
    #: mirror this seed did not write -- a COMPLETED ACCOUNT SWITCH owns
    #: it, and that switch's own ``refresh_mirror`` (driven by
    #: ``credential_renewal``) is what keeps it fresh. The seed wrote no
    #: credential and no directory content, and recorded the decision
    #: once as :data:`SKIPPED_EVENT`. Cleared (the slot handed back to
    #: its own account) by ``hermes-orchestrator seat-store reseed
    #: --alias X --replace-login``.
    SWITCHED = "switched"
    #: See :class:`SeedRefusal`. Zero writes.
    REFUSED = "refused"


class SeedRefusal(StrEnum):
    """Every way a seed refuses, and what clears it."""

    #: The account's stored login has no access token (never logged in,
    #: or logged out). Cleared by: a native login of that account on its
    #: own directory; the next launch then seeds.
    ACCOUNT_LOGIN_MISSING = "account_login_missing"
    #: Cleared by: fixing ``seat_root`` in ``config/seats.yaml``.
    SEAT_ROOT_OVERLAPS_ACCOUNT_DIR = SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    #: ``stored_logins: accounts`` names no canonical directory for this
    #: alias, so there is no stored login to copy. The alias keeps
    #: launching from its ``profiles.yaml`` directory meanwhile. Cleared
    #: by: adding the alias to ``config/accounts.yaml``, or setting
    #: ``stored_logins: profiles``.
    STORED_LOGIN_UNRESOLVED = SEATS_STORED_LOGIN_UNRESOLVED
    #: ``<seat_root>/<alias>`` does not RESOLVE to itself -- it is a
    #: symlink (or lies behind one) pointing somewhere else, so writing
    #: there would write into that other directory. Cleared by: removing
    #: that path, then ``seat-store reseed --alias X``.
    SEAT_DIR_NOT_PRIVATE = "seat_dir_not_private"


class SeatDirNotPrivate(ValueError):
    """The seat directory does not resolve to itself. Carries a path and
    the clearing step, never a credential value."""

    def __init__(self, config_dir: Path) -> None:
        super().__init__(
            f"{SeedRefusal.SEAT_DIR_NOT_PRIVATE}: {config_dir} does not "
            "resolve to itself"
        )
        self.config_dir = config_dir


@dataclass(frozen=True, slots=True)
class SeedResult:
    """The non-secret outcome of one :meth:`SeatStoreSeed.seed`."""

    status: SeedStatus
    slot_alias: str
    account_alias: str
    #: The seat's launch directory; ``None`` when disabled or refused for
    #: the layout.
    config_dir: Path | None = None
    refusal: SeedRefusal | None = None
    #: What clears ``refusal``, in words an agent can act on.
    detail: str = ""
    #: ``_grant_version`` of the stored login read at seed time.
    credential_grant_version: str | None = None
    store_written: bool = False
    dir_changed: bool = False
    #: True when the seed found everything already in place and wrote
    #: nothing at all.
    replay: bool = False
    #: True when the seat store already held a credential this seed left
    #: exactly as it found it: a human's complete login
    #: (:attr:`SeedStatus.LOGIN_PRESENT`) or a completed account switch's
    #: mirror (:attr:`SeedStatus.SWITCHED`).
    login_preserved: bool = False
    #: ``False`` when the settings installer was asked and installed
    #: nothing; ``None`` when no installer is wired (nothing to report).
    settings_installed: bool | None = None
    #: Correction 1d541f3b packet 2: this seed wrote its own account's
    #: mirror over a seat a COMPLETED ACCOUNT SWITCH still bound (the
    #: documented hand-back, ``seat-store reseed --alias X
    #: --replace-login``), and journaled the
    #: ``account_switch.handed_back`` that ends that binding.
    handed_back: bool = False

    @property
    def ok(self) -> bool:
        """Whether the launch may proceed (seeded OR disabled)."""

        return self.status is not SeedStatus.REFUSED

    @property
    def launches_private(self) -> bool:
        """The ONE rule for which directory a launch uses (final
        critique, A-1): the seat-private directory only when it is
        logged in (``seeded`` or ``login_present``) AND its hooks are
        not known to be missing. Every other outcome launches from the
        slot's ``profiles.yaml`` directory exactly as it does today."""

        return (
            self.status
            in (
                SeedStatus.SEEDED,
                SeedStatus.LOGIN_PRESENT,
                # A switched seat runs FROM its private directory -- that
                # is the store the switch wrote -- so sending it back to
                # the profiles.yaml directory would launch it on the
                # account it was switched away from.
                SeedStatus.SWITCHED,
            )
            and self.settings_installed is not False
        )


def _not_private(slot_alias: str, account_alias: str, config_dir: Path) -> SeedResult:
    """The one :attr:`SeedRefusal.SEAT_DIR_NOT_PRIVATE` result. Zero
    writes have happened when this is built."""

    return SeedResult(
        SeedStatus.REFUSED,
        slot_alias,
        account_alias,
        config_dir=config_dir,
        refusal=SeedRefusal.SEAT_DIR_NOT_PRIVATE,
        detail=(
            f"{config_dir} does not resolve to itself (a symlink, or a path "
            "that leaves the seat root), so seeding it could write into "
            "another directory; remove that path, then run: seat-store "
            f"reseed --alias {slot_alias}"
        ),
    )


class SeatStoreSeed:
    """Seeds seat-private stores. Module docstring = the contract.

    ``store`` is the INFRA-370/388
    :class:`~hermes_orchestrator.account_switch.CredentialStorePort`; this
    class calls ``read`` (account directory and seat directory) and
    ``write_access_only`` (seat directory ONLY) and nothing else.

    ``settings_installer`` is the seam for the existing hook installer
    (owned by another slice): called with the seat directory after its
    contents exist and before the store write; it may be sync or async.
    """

    def __init__(
        self,
        database: Database,
        layout: SeatStoreLayout,
        store: CredentialStorePort,
        *,
        settings_installer: Any | None = None,
    ) -> None:
        self._database = database
        self._events = EventStore(database)
        self._layout = layout
        self._store = store
        self._settings_installer = settings_installer

    @property
    def layout(self) -> SeatStoreLayout:
        return self._layout

    def is_private(self, config_dir: Path) -> bool:
        """Whether ``config_dir`` is a seat-private directory of the
        bound layout (:meth:`SeatStoreLayout.is_private`)."""

        return self._layout.is_private(config_dir)

    async def seed(
        self,
        slot_alias: str,
        account_alias: str,
        *,
        now: datetime,
        replace_login: bool = False,
        config_dir: Path | None = None,
    ) -> SeedResult:
        """Make slot ``slot_alias``'s private store an access-only mirror
        of ``account_alias``'s stored login. Idempotent; safe to call
        before every launch. ``now`` stamps the journal event only.
        Raises ``ValueError`` for an alias the layout does not know (a
        caller bug, not a runtime state).

        A seat store that already holds a COMPLETE credential -- a human
        ran ``/login`` in that pane -- is NEVER overwritten: the seed
        answers :attr:`SeedStatus.LOGIN_PRESENT` having written nothing.
        ``replace_login=True`` (only ``seat-store reseed
        --replace-login``) overwrites it deliberately.

        Correction 1d541f3b packet 2: that overwrite is the documented
        HAND-BACK of the slot, so when a completed account switch still
        binds the seat this seed also journals the
        ``account_switch.handed_back`` that ends that binding, in the
        same transaction as its own ``seat_store.seeded``
        (:meth:`_write_and_journal`, ``SeedResult.handed_back``). Without
        it the seat ran its own account again while the newest
        ``account_switch.bound`` row still named the destination, so
        every later switch away from the seat refused
        ``source_account_changed`` with no command that cleared it.

        ``config_dir`` is the directory the CALLER already resolved for
        this launch (INFRA-406 second critique, finding 3). One launch
        must resolve the layout ONCE: given it, the seed writes exactly
        the directory the launch will use instead of re-reading
        ``config/seats.yaml`` and possibly answering a different one.
        Omitted (the maintenance tick, ``seat-store reseed``), the
        layout's own directory for the slot is used."""

        layout = self._layout
        if not layout.enabled:
            return SeedResult(SeedStatus.DISABLED, slot_alias, account_alias)
        layout_refusal = layout.refusal
        if layout_refusal is not None:
            return SeedResult(
                SeedStatus.REFUSED,
                slot_alias,
                account_alias,
                refusal=SeedRefusal.SEAT_ROOT_OVERLAPS_ACCOUNT_DIR,
                detail=layout_refusal.detail,
            )
        if account_alias in layout.stored_login_unresolved:
            return SeedResult(
                SeedStatus.REFUSED,
                slot_alias,
                account_alias,
                refusal=SeedRefusal.STORED_LOGIN_UNRESOLVED,
                detail=(
                    f"config/seats.yaml sets stored_logins: accounts but "
                    f"config/accounts.yaml registers no canonical directory "
                    f"for {account_alias!r}; that slot keeps launching from "
                    "its profiles.yaml directory. Add it to "
                    "config/accounts.yaml, or set stored_logins: profiles"
                ),
            )
        paths = layout.for_slot(slot_alias)
        seat_dir = Path(config_dir) if config_dir is not None else paths.config_dir
        if not layout.is_private(seat_dir):
            # The path resolves somewhere else -- a symlink into an
            # account directory is the case that matters -- so writing
            # there would break rule 1. Refuse BEFORE the first read.
            return _not_private(slot_alias, account_alias, seat_dir)
        account_dir = layout.account_dir(account_alias)

        current = await asyncio.to_thread(self._store.read, seat_dir)
        if _credential_complete(current) and not replace_login:
            # Finding 5 of the second critique: this directory IS about
            # to be launched, so it needs its hooks whatever the store
            # holds. "Zero writes" means zero CREDENTIAL writes.
            installed = await self._install_settings(seat_dir)
            # Critique F8: the same "honored, zero credential writes"
            # decision as SWITCHED, so it leaves the same record.
            self._journal_skip(
                slot_alias=slot_alias,
                account_alias=account_alias,
                live_version=_live_version(current),
                # The stored login has not been read at this point --
                # deliberately: a seat holding a human's login is
                # honored before anything else is opened.
                mirror_version=None,
                reason=SeedStatus.LOGIN_PRESENT,
                now=now,
            )
            return SeedResult(
                SeedStatus.LOGIN_PRESENT,
                slot_alias,
                account_alias,
                config_dir=seat_dir,
                detail=(
                    f"seat {slot_alias!r} holds a login of its own; it is "
                    "honored. To hand the slot back to its account run: "
                    f"seat-store reseed --alias {slot_alias} --replace-login"
                ),
                login_preserved=True,
                settings_installed=installed,
            )

        stored = await asyncio.to_thread(self._store.read, account_dir)
        grant_version = _grant_version(stored)
        if stored is None or grant_version is None:
            return SeedResult(
                SeedStatus.REFUSED,
                slot_alias,
                account_alias,
                config_dir=seat_dir,
                refusal=SeedRefusal.ACCOUNT_LOGIN_MISSING,
                detail=(
                    f"account {account_alias!r} has no stored login; log that "
                    "account in natively on its own directory, then launch "
                    f"again. {slot_alias} keeps launching from its "
                    "profiles.yaml directory meanwhile"
                ),
            )
        mirror = {
            key: value
            for key, value in stored.items()
            if key not in _REFRESH_ONLY_FIELDS
        }
        if not replace_login and not self._owns_seat_store(slot_alias, current, mirror):
            # Correction 2f9d56fb packet 1: the store holds a mirror this
            # seed did not write -- a completed account switch moved the
            # seat onto another account and ``refresh_mirror`` keeps that
            # mirror fresh. Honor it exactly like a manual login: no
            # credential write, and no directory rewrite either (the
            # ``.claude.json`` identity belongs to the account the seat
            # now RUNS, not to the one this seed would copy). The seat is
            # still about to be launched, so its hooks are installed.
            installed = await self._install_settings(seat_dir)
            self._journal_skip(
                slot_alias=slot_alias,
                account_alias=account_alias,
                live_version=_live_version(current),
                mirror_version=_live_version(mirror),
                reason=SeedStatus.SWITCHED,
                now=now,
            )
            return SeedResult(
                SeedStatus.SWITCHED,
                slot_alias,
                account_alias,
                config_dir=seat_dir,
                detail=(
                    f"seat {slot_alias!r} runs an account this seed did not "
                    "put there (a completed account switch owns its store, "
                    "and that switch's refresh_mirror keeps it current); the "
                    "seed left it alone. To hand the slot back to its own "
                    f"account run: seat-store reseed --alias {slot_alias} "
                    "--replace-login"
                ),
                login_preserved=True,
                settings_installed=installed,
            )

        try:
            dir_changed = await asyncio.to_thread(
                self._ensure_directory, seat_dir, paths.slot_dir, account_dir
            )
        except SeatDirNotPrivate:
            # The path became a symlink after the check above: still
            # zero writes, and the same typed refusal.
            return _not_private(slot_alias, account_alias, seat_dir)
        installed = await self._install_settings(seat_dir)

        store_written = _grant_version(current) != _grant_version(mirror)
        # Correction 2f9d56fb packet 3: the credential write and its
        # journal entry are ONE unit. The store write runs inside the
        # transaction that appends the event, so a journal failure rolls
        # the whole seed back (and raises out of ``seed``) instead of
        # leaving a written seat store that no event names -- the state
        # the startup pass used to produce on every boot, silently.
        journaled, handed_back = await self._write_and_journal(
            seat_dir=seat_dir,
            slot_alias=slot_alias,
            account_alias=account_alias,
            account_dir=account_dir,
            grant_version=grant_version,
            mirror=mirror,
            store_written=store_written,
            dir_changed=dir_changed,
            now=now,
        )
        return SeedResult(
            SeedStatus.SEEDED,
            slot_alias,
            account_alias,
            config_dir=seat_dir,
            credential_grant_version=grant_version,
            store_written=store_written,
            dir_changed=dir_changed,
            replay=not (store_written or dir_changed or journaled or handed_back),
            settings_installed=installed,
            handed_back=handed_back,
        )

    async def _install_settings(self, config_dir: Path) -> bool | None:
        """Install the managed ``settings.json`` into ``config_dir``.
        ``None`` when no installer is wired (nothing to report), else
        whether it installed anything -- ``False`` means no stable
        launcher is deployed, so there was nothing safe to bind a hook
        command to."""

        if self._settings_installer is None:
            return None
        installed = self._settings_installer(config_dir)
        if inspect.isawaitable(installed):
            installed = await installed
        return installed is not False

    # -- ownership and journal ---------------------------------------------

    def _newest_seat_store_event(
        self, slot_alias: str, *event_types: str
    ) -> tuple[str, dict[str, Any]]:
        """``(event_type, payload)`` of the slot's newest seat-store event
        among ``event_types``, or ``("", {})`` when it has none.

        The two callers ask DIFFERENT questions and therefore pass
        different types (critique of ``6c3a5d3d``, F1): ownership reads
        the newest :data:`SEEDED_EVENT` -- the newest record of a mirror
        THIS seed wrote -- while the skip dedupe reads the newest event
        of either type, because what it deduplicates against is the last
        thing said about this slot. Reading one lookup for both made a
        single :data:`SKIPPED_EVENT` shadow the ``seeded`` row naming
        this seed's own mirror, so the seed refused a store holding
        exactly the version its own event recorded and never refreshed
        that slot again.

        A PLAIN read (F6): one ``SELECT`` on the autocommit connection.
        :meth:`Database.transaction` is ``BEGIN IMMEDIATE`` -- the state
        database's single WRITER lock -- which this lookup used to take
        twice per skipped slot per maintenance tick, while hook gates
        wait ``HOOK_GATE_BUSY_TIMEOUT_MS`` and refuse CLOSED on a locked
        database."""

        placeholders = ", ".join("?" for _ in event_types)
        row = self._database.execute(
            "SELECT event_type, payload_json FROM events "
            "WHERE aggregate_type=? AND aggregate_id=? "
            f"AND event_type IN ({placeholders}) ORDER BY sequence DESC LIMIT 1",
            (AGGREGATE_TYPE, slot_alias, *event_types),
        ).fetchone()
        if row is None:
            return "", {}
        payload = json.loads(row[1])
        return str(row[0]), payload if isinstance(payload, dict) else {}

    def _owns_seat_store(
        self,
        slot_alias: str,
        current: Mapping[str, Any] | None,
        mirror: Mapping[str, Any],
    ) -> bool:
        """Correction 2f9d56fb packet 1: whether THIS seed may write slot
        ``slot_alias``'s store. Four states, and nothing else:

        - the store is EMPTY (no usable access token) -- the seed fills
          it; this is the only case that existed by design;
        - the store already holds exactly the mirror this seed is about
          to write -- a replay, and also the crash window between a
          landed store write and its rolled-back journal entry;
        - the store holds the mirror the slot's newest
          ``seat_store.seeded`` event RECORDED (``mirror_version``) --
          this seed's own, now stale, mirror; refreshing it to the stored
          login's current version is the whole point of the maintenance
          tick;
        - the store holds an ACCESS-ONLY credential that NOTHING ELSE
          CLAIMS: no completed account switch is bound to this seat
          (``account_switch._latest_bound_for_seat``). Then there is no
          other owner to honor and the seed ADOPTS the slot: it writes
          the current mirror and journals it.

        That last clause is the critique of ``6c3a5d3d`` (F2): ownership
        is decided by POSITIVE proof of another owner, not by "not named
        in my journal, therefore not mine". The negative form left two
        real shapes pinned for good -- every store the pre-correction
        startup pass wrote (it journaled nothing, ever) and packet 3's
        own crash window once the stored login rotated in between --
        both of which answered ``SWITCHED`` while naming a completed
        switch that does not exist, so the slot's access token expired
        and the seat could no longer launch. It is also the seed half of
        F5a: ``account_switch`` refuses to switch away from a seat whose
        mirror no ``seat_store.seeded`` names, and only a seed that
        adopts such a store can journal one.

        A COMPLETE credential never reaches here: :meth:`seed` answers
        :attr:`SeedStatus.LOGIN_PRESENT` before this call, so the only
        other owner this can find is a completed account switch, whose
        ``refresh_mirror`` keeps its mirror fresh. For it there is no
        overwrite path at all -- not a guard around one -- so no later
        pass can revert a switch.
        """

        live = _live_version(current)
        if live is None:
            return True
        if live == _live_version(mirror):
            return True
        _event_type, payload = self._newest_seat_store_event(slot_alias, SEEDED_EVENT)
        recorded = payload.get("mirror_version")
        if recorded is not None and str(recorded) == live:
            return True
        return _latest_bound_for_seat(self._database, slot_alias) is None

    def _journal_skip(
        self,
        *,
        slot_alias: str,
        account_alias: str,
        live_version: str | None,
        mirror_version: str | None,
        reason: SeedStatus,
        now: datetime,
    ) -> bool:
        """Record ONE ``seat_store.seed_skipped`` for a seat this seed
        declined to write, deduplicated: a skip for the same reason and
        the same live mirror version that is already the slot's newest
        seat-store event says nothing again (the tick runs every few
        minutes for every slot). Returns whether an event was appended.

        Both "honored, zero credential writes" decisions journal it
        (critique F8): a completed switch's mirror
        (:attr:`SeedStatus.SWITCHED`) and a human ``/login``
        (:attr:`SeedStatus.LOGIN_PRESENT`). The second used to journal
        nothing at all, so a slot pinned to a hand-made login was
        invisible in the journal -- and it is the state an operator asks
        about, because an abandoned switch's rollback can leave a seat
        there."""

        event_type, payload = self._newest_seat_store_event(
            slot_alias, SEEDED_EVENT, SKIPPED_EVENT
        )
        if (
            event_type == SKIPPED_EVENT
            and payload.get("live_version") == live_version
            and payload.get("reason") == str(reason)
        ):
            return False
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=SKIPPED_EVENT,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=slot_alias,
                    occurred_at=now.isoformat(),
                    payload={
                        "slot_alias": slot_alias,
                        "account_alias": account_alias,
                        "reason": str(reason),
                        # Version DIGESTS only (``_live_version``), never
                        # a token: which mirror is in the store, and which
                        # one the seed would have written.
                        "live_version": live_version,
                        "declined_version": mirror_version,
                    },
                ),
            )
        return True

    async def _write_and_journal(
        self,
        *,
        seat_dir: Path,
        slot_alias: str,
        account_alias: str,
        account_dir: Path,
        grant_version: str,
        mirror: Mapping[str, Any],
        store_written: bool,
        dir_changed: bool,
        now: datetime,
    ) -> tuple[bool, bool]:
        """The seed's store write and its ``seat_store.seeded`` event.
        Returns ``(journaled, handed_back)``.

        The event is appended unless this seed changed nothing AND the
        slot's newest ``seat_store.seeded`` already names the same
        identity -- so a store write whose journal never committed gets
        its event on the next seed.

        Correction 1d541f3b packet 2: reaching here at all means this
        seed OWNS the store and is putting ``account_alias``'s own mirror
        in it. When a COMPLETED ACCOUNT SWITCH still binds the seat --
        only ``replace_login=True`` gets past
        :meth:`_owns_seat_store` with a live binding, which is exactly
        the documented hand-back ``seat-store reseed --alias X
        --replace-login`` -- that binding is ENDED here, by one
        ``account_switch.handed_back`` appended in the SAME transaction
        as the ``seat_store.seeded`` it belongs to (:func:`account_
        switch.hand_back_event_for_seat` owns its shape). Without it the
        newest ``bound`` row kept naming the destination for good: the
        seat ran its own account again while every later switch away from
        it refused ``source_account_changed``, and the operations table
        sanctioned ``--replace-login`` as the way in.

        It is journaled even on the replay path (nothing written, the
        newest ``seeded`` already names this mirror), because that is
        exactly the state a hand-back that crashed between its store
        write and its journal leaves behind -- and appending it is
        idempotent: the lookup that finds the binding honours the
        hand-back, so a second pass finds nothing to end.

        ORDER: the external store write runs FIRST, outside any
        transaction; the journal follows in its own short
        ``BEGIN IMMEDIATE``. Correction 2f9d56fb packet 3 put the write
        inside that transaction to make the two one unit; the critique
        of ``6c3a5d3d`` (F3) showed what that costs: ``security`` is
        bounded by ``SecurityCommandCredentialStore.DEFAULT_TIMEOUT_SECONDS``
        (30 s, exactly ``db.DEFAULT_BUSY_TIMEOUT_MS``) and the seed
        passes no deadline, so a slow keychain call held the state
        database's single WRITER lock for up to half a minute while hook
        gates wait ``HOOK_GATE_BUSY_TIMEOUT_MS`` (5 s) and refuse CLOSED
        on ``database is locked``. The startup pass is only WAIT-bounded,
        so a stuck seed kept that lock after ``open_runtime`` returned.

        The atomicity the transaction bought is not lost, because it was
        never what made the seed converge: a store write whose journal
        never committed reads back as exactly the mirror this seed was
        about to write, so the next seed still OWNS it
        (:meth:`_owns_seat_store`, clause 2) and journals the event that
        did not land -- and with F2's adoption clause that holds even
        after the stored login rotated in between. The reverse order
        (journal first) is the one that would be wrong: it durably
        claims a mirror the store may never receive."""

        expires_at = _expires_at_datetime(mirror)
        journal_seed = True
        previous_seed_event_id: str | None = None
        if not (store_written or dir_changed):
            row = self._database.execute(
                "SELECT event_id, payload_json FROM events WHERE aggregate_type=? "
                "AND aggregate_id=? AND event_type=? "
                "ORDER BY sequence DESC LIMIT 1",
                (AGGREGATE_TYPE, slot_alias, SEEDED_EVENT),
            ).fetchone()
            if row is not None:
                last = json.loads(row[1])
                if (
                    last.get("account_alias") == account_alias
                    and last.get("credential_grant_version") == grant_version
                ):
                    journal_seed = False
                    previous_seed_event_id = str(row[0])
        # A PLAIN read (critique of 6c3a5d3d, F6) before deciding whether
        # this seed needs the state database's single WRITER at all: the
        # common tick writes nothing and must not take that lock.
        if not journal_seed and (
            _latest_bound_for_seat(self._database, slot_alias) is None
        ):
            return False, False
        if store_written:
            written = self._store.write_access_only(seat_dir, mirror)
            if inspect.isawaitable(written):
                await written
        handed_back = False
        with self._database.transaction() as connection:
            seed_event_id = previous_seed_event_id
            if journal_seed:
                seed_event_id = self._events.append(
                    connection,
                    EventInput(
                        event_type=SEEDED_EVENT,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=slot_alias,
                        occurred_at=now.isoformat(),
                        payload={
                            "slot_alias": slot_alias,
                            "account_alias": account_alias,
                            # Correction 2f9d56fb packet 2: the directory this
                            # mirror was copied FROM -- a path and nothing
                            # else. It is the durable answer to "where is the
                            # complete credential of the account this seat
                            # runs", which an account switch away from a
                            # SEEDED seat needs and could not previously
                            # resolve (it refused source_credential_unavailable
                            # because only a completed switch recorded such a
                            # source).
                            "stored_login_dir": str(account_dir),
                            "credential_grant_version": grant_version,
                            "mirror_version": _live_version(mirror),
                            "expires_at": (
                                expires_at.isoformat()
                                if expires_at is not None
                                else None
                            ),
                            "store_written": store_written,
                            "dir_changed": dir_changed,
                        },
                    ),
                ).event_id
            hand_back = hand_back_event_for_seat(
                connection,
                slot_alias,
                account_alias=account_alias,
                seed_event_id=seed_event_id,
                now=now,
            )
            if hand_back is not None:
                self._events.append(connection, hand_back)
                handed_back = True
        return journal_seed, handed_back

    # -- directory contents --------------------------------------------------

    def _ensure_directory(
        self, config_dir: Path, slot_dir: Path, account_dir: Path
    ) -> bool:
        """Create/repair the seat directory. Returns whether anything
        changed. Reads ``account_dir/.claude.json``; writes only under
        ``config_dir``.

        The layout's own realpath check (:meth:`SeatStoreLayout.is_private`)
        is re-run here, immediately before the first write, so a path
        that became a symlink between :meth:`seed`'s check and this call
        still writes nothing."""

        if not self._layout.is_private(config_dir):
            raise SeatDirNotPrivate(config_dir)
        changed = not config_dir.is_dir()
        config_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        config_dir.mkdir(mode=0o700, exist_ok=True)
        # ``mkdir(mode=)`` applies to a directory this call creates; a
        # directory that already existed keeps whatever mode it had.
        if stat.S_IMODE(config_dir.stat().st_mode) != 0o700:
            config_dir.chmod(0o700)
            changed = True
        changed |= self._ensure_login_artifact(config_dir, account_dir)
        for name in SHARED_DIRECTORIES:
            changed |= self._ensure_shared(config_dir / name, slot_dir / name)
        return changed

    @staticmethod
    def _read_document(path: Path) -> dict[str, Any]:
        """A ``.claude.json`` as a dict; missing, unreadable or malformed
        reads as ``{}`` (a seat copy is disposable; an account without
        one simply contributes nothing)."""

        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    @staticmethod
    def _existing_document(path: Path) -> dict[str, Any] | None:
        """The seat's own ``.claude.json`` as a dict, or ``None`` when
        there is nothing usable there to keep."""

        if not path.is_file() or path.is_symlink():
            return None
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return document if isinstance(document, dict) else None

    @classmethod
    def _ensure_login_artifact(cls, config_dir: Path, account_dir: Path) -> bool:
        """The seat's PRIVATE ``.claude.json`` (a regular file, never a
        link -- the client rewrites identity and caches into it).

        - First seed (no usable seat file): the account's document
          narrowed to :data:`_COPIED_KEYS` -- onboarding, theme,
          permission acceptance and folder trust come along, so the seat
          starts without first-run prompts, and nothing else does.
        - Re-seed for the SAME account: the seat's own document is kept
          untouched (the client keeps it fresher than the account's).
        - Re-seed for ANOTHER account: the seat's document is kept but
          ``oauthAccount`` becomes the account's (the identity the mirror
          now names) and the seat's usage cache is dropped.
        """

        path = config_dir / LOGIN_ARTIFACT
        account = cls._read_document(account_dir / LOGIN_ARTIFACT)
        # ``None`` = there is no usable seat document (absent, a link, or
        # unreadable/malformed): the seat gets a fresh copy. An EMPTY but
        # valid one is kept, so a slot whose account has no document at
        # all still converges instead of rewriting on every seed.
        existing = cls._existing_document(path)
        if existing is not None:
            document = dict(existing)
        else:
            document = {
                key: value
                for key, value in account.items()
                if key in _COPIED_KEYS
            }
        if _account_uuid(document) != _account_uuid(account):
            # The mirror names another account than this document does:
            # identity follows the seeded account, the old account's
            # usage reading goes. Same account -> the seat's own (fresher)
            # ``oauthAccount`` is left exactly as the client wrote it.
            for key in _NOT_COPIED_KEYS:
                document.pop(key, None)
            if "oauthAccount" in account:
                document["oauthAccount"] = account["oauthAccount"]
            else:
                document.pop("oauthAccount", None)
        if existing is not None and document == existing:
            return False
        if path.is_symlink() or (path.exists() and not path.is_file()):
            _remove(path)
        _write_private_json(path, document)
        return True

    @staticmethod
    def _ensure_shared(link: Path, target: Path) -> bool:
        """``link`` -> the slot's existing ``target`` directory; when the
        slot has no such directory there is nothing to share and the seat
        gets a private empty one (slice A never creates anything inside
        an account directory). A real directory already in the seat is
        left alone."""

        if target.is_dir():
            if link.is_symlink() and os.readlink(link) == str(target):
                return False
            if link.is_dir() and not link.is_symlink():
                return False
            # Absent, or a stale/foreign link: replace atomically. The
            # thread id keeps two seeds of one alias in ONE process (the
            # detached startup pass and a launch-boundary seed) off each
            # other's temporary name (final critique, A-6).
            temporary = link.with_name(
                f".{link.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            os.symlink(target, temporary, target_is_directory=True)
            os.replace(temporary, link)
            return True
        if link.is_dir():  # a real directory, or a link that still resolves
            return False
        if link.is_symlink():  # dangling
            link.unlink()
        link.mkdir(mode=0o700, exist_ok=True)
        return True


def _account_uuid(document: Mapping[str, Any]) -> object:
    """``oauthAccount.accountUuid``, compared in-process only -- never
    journaled, logged or returned."""

    account = document.get("oauthAccount")
    return account.get("accountUuid") if isinstance(account, dict) else None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        os.rmdir(path)
    else:
        path.unlink()


def _write_private_json(path: Path, document: dict[str, Any]) -> None:
    """``0600`` temp file, fsync, atomic replace -- a concurrent reader
    or competing seed never sees a partial file."""

    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    descriptor, temporary = tempfile.mkstemp(
        prefix=".claude-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        os.write(descriptor, payload.encode("utf-8"))
        os.fsync(descriptor)
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)
    try:
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


#: The best-effort callable the managed launch boundary runs for the
#: slot it is about to launch: ``seed(alias, alias)`` with a fresh clock
#: against the ``config_dir`` the caller ALREADY resolved, answering the
#: directory that launch must actually use (the same one, or the slot's
#: ``profiles.yaml`` directory when a private launch would be worse than
#: today's -- see :attr:`SeedResult.launches_private`).
LaunchSeeder = Callable[[str, Path], Awaitable[Path]]


def build_seat_store_seed(
    database: Database,
    layout: SeatStoreLayout,
    *,
    store: CredentialStorePort | None = None,
    settings_installer: Any | None = None,
) -> SeatStoreSeed:
    """The production :class:`SeatStoreSeed`: the same
    ``SecurityCommandCredentialStore`` every other INFRA-388/406
    composition uses, unless the caller supplies its own port."""

    from hermes_orchestrator.account_switch import SecurityCommandCredentialStore

    return SeatStoreSeed(
        database,
        layout,
        store or SecurityCommandCredentialStore(),
        settings_installer=settings_installer,
    )


def launch_seeder(
    database: Database,
    layout: SeatStoreLayout | Callable[[], SeatStoreLayout],
    *,
    store: CredentialStorePort | None = None,
    now: Callable[[], datetime] | None = None,
    settings_installer: Any | None = None,
) -> LaunchSeeder:
    """The seam the managed launch boundary is wired with. On a DISABLED
    layout every call answers ``disabled`` without touching anything, so
    the launch path calls it unconditionally and absent
    ``config/seats.yaml`` stays byte-identical to today.

    ``layout`` may be a CALLABLE resolved per launch (INFRA-406 findings
    2/3): the ``claude-launch --route`` wrapper re-reads
    ``config/seats.yaml`` when it execs, so the daemon must read it at
    the same moment rather than binding one layout at composition --
    otherwise a file written while the daemon runs launches seats on
    private directories the daemon neither seeded nor knows about.

    ``config_dir`` is the directory the launch boundary already
    resolved for this alias, and it is what gets seeded: one launch, one
    layout resolution (second critique, finding 3). The return value is
    the directory that launch must use, decided HERE and nowhere else
    (final critique, A-1): ``config_dir`` when the seed left it logged in
    and hooked (:attr:`SeedResult.launches_private`); for every other
    outcome -- disabled, any refusal, no hooks, any exception -- the
    slot's ``profiles.yaml`` directory, so the seat launches exactly as
    it does today. Never gates: the state itself is reported by the
    maintenance step's deduplicated finding.
    """

    resolve = layout if callable(layout) else (lambda: layout)
    clock = now or (lambda: datetime.now(UTC))

    async def seed_for_launch(alias: str, config_dir: Path) -> Path:
        current = resolve()
        try:
            seeder = build_seat_store_seed(
                database,
                current,
                store=store,
                settings_installer=settings_installer,
            )
            result = await seeder.seed(
                alias, alias, now=clock(), config_dir=config_dir
            )
            if result.launches_private:
                return config_dir
        except Exception:
            pass
        return current.legacy_dir(alias)

    return seed_for_launch


async def seed_every_slot(
    seeder: SeatStoreSeed,
    aliases: tuple[str, ...],
    *,
    now: datetime,
    replace_login: bool = False,
) -> list[SeedResult]:
    """Seed every slot once, in order, never raising for one slot: the
    maintenance step that keeps every mirror fresh (INFRA-406 replaces
    the designed renewal fan-out -- the next seed simply copies whatever
    the stored login now holds). Idempotent: a slot whose mirror is
    already current is a replay that writes nothing."""

    results: list[SeedResult] = []
    for alias in aliases:
        try:
            results.append(
                await seeder.seed(
                    alias, alias, now=now, replace_login=replace_login
                )
            )
        except Exception as error:  # one bad slot never stops the others
            results.append(
                SeedResult(
                    SeedStatus.REFUSED,
                    alias,
                    alias,
                    detail=f"{type(error).__name__}: {error}",
                )
            )
    return results
