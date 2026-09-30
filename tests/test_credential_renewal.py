"""INFRA-388 slice C: ``credential_renewal.CredentialRenewal`` -- the
single-owner automatic renewal of access-only seat mirrors.

Every double here is NON-secret: ``FakeStore`` is an in-memory
``CredentialStorePort`` (never a keychain item), every "token" is an
obviously-fake literal, and every account fingerprint is a fake 16-hex
marker. Every test asserts the whole ``events`` table (types, aggregate
ids and payloads) and the whole store map, and that no journaled
payload ever carries a token value.

Sol correction b1781394 packets 3/4: the source is validated PASSIVELY
(``FakeLoginArtifacts`` -- in-memory ``.claude.json`` ``oauthAccount``
records the owner reads through the real ``ProfileFetchedAtEvidence``;
``FakeSwitches.verify_alias`` is a sentinel that must never be called),
the ONE trigger turn is the only native invocation and is proven from
the artifact it rewrote (the fake trigger stamps it exactly as the live
``claude -p`` turn does), and the trigger is a durable effect state
(``trigger_intended`` -> ``trigger_landed``/``trigger_abandoned``) that
a successor settles before touching the store.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time as _time
import warnings
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil
import pytest

from hermes_orchestrator import profiles as profiles_module
from hermes_orchestrator.account_switch import (
    AccountSwitchOutcome,
    AccountSwitchRefused,
    AliasVerification,
    LoginAccount,
    ProfileFetchedAtEvidence,
    _config_dir_fingerprint,
    _credential_version,
    _grant_version,
    _identity_fingerprint,
    _latest_alias_binding,
)
from hermes_orchestrator.credential_renewal import (
    DEFAULT_TRIGGER_TIMEOUT_SECONDS,
    NATIVE_REFRESH_UNAVAILABLE,
    PREDECESSOR_EVIDENCE_MALFORMED,
    PREDECESSOR_LOCK_HELD,
    REFRESH_TRIGGER_AUTH_STATUS,
    SOURCE_DRIFT_BEFORE_TRIGGER,
    TRIGGER_PENDING,
    TRIGGER_STARTED,
    ClaudeAuthStatusRefreshTrigger,
    ClaudePromptTurnRefreshTrigger,
    CredentialRenewal,
    InvocationDeadlinePassed,
    NoRefreshTrigger,
    RenewalReport,
    TriggerResult,
    _ClaimLost,
    _GrantRefused,
    build_credential_renewal,
    build_refresh_trigger,
    load_refresh_trigger_choice,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import (
    NATIVE_SUPERVISOR_PATH,
    SNAPSHOT_OWNER_FILE,
    SNAPSHOT_SPAWN_FILE,
    SNAPSHOT_SUPERVISOR_FILE,
    SNAPSHOT_UNENFORCED_FILE,
    SNAPSHOT_WATCHDOG_FILE,
    AccountConfig,
    AccountRegistry,
    DeadlineEnforcementUnproven,
    PredecessorEnforcementUnproven,
    PredecessorEvidenceMalformed,
    PredecessorLockHeld,
    PredecessorStillAlive,
    ProbeTimedOut,
    ProfileRegistry,
    SupervisedJsonCommand,
)

NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
SESSION_ID = "11111111-1111-4111-8111-111111111111"

# Obviously-fake tokens: the journal must never carry any of them.
OLD_ACCESS = "dest-access-token-FAKE-0001"
NEW_ACCESS = "dest-access-token-FAKE-0002"
DEST_REFRESH = "dest-refresh-token-FAKE-0003"
C_OLD_ACCESS = "c-access-token-FAKE-0004"
C_NEW_ACCESS = "c-access-token-FAKE-0005"
C_REFRESH = "c-refresh-token-FAKE-0006"
SEAT_OWN_ACCESS = "seat-own-access-token-FAKE-0007"
SEAT_OWN_REFRESH = "seat-own-refresh-token-FAKE-0008"
# INFRA-388 slice D: a canonical account store and the colliding seat.
CANON_OLD_ACCESS = "canonical-access-token-FAKE-0009"
CANON_NEW_ACCESS = "canonical-access-token-FAKE-0010"
CANON_REFRESH = "canonical-refresh-token-FAKE-0011"
OTHER_SEAT_ACCESS = "seat-max-b-own-access-token-FAKE-0012"
OTHER_SEAT_REFRESH = "seat-max-b-own-refresh-token-FAKE-0013"
# Correction 92bae938 packet 1: the grant a source store holds after a
# competing reauthentication to ANOTHER account -- never to be rotated.
OTHER_ACCOUNT_ACCESS = "other-account-access-token-FAKE-0014"
OTHER_ACCOUNT_REFRESH = "other-account-refresh-token-FAKE-0015"
ALL_FAKE_TOKENS = (
    OLD_ACCESS,
    NEW_ACCESS,
    DEST_REFRESH,
    C_OLD_ACCESS,
    C_NEW_ACCESS,
    C_REFRESH,
    SEAT_OWN_ACCESS,
    SEAT_OWN_REFRESH,
    CANON_OLD_ACCESS,
    CANON_NEW_ACCESS,
    CANON_REFRESH,
    OTHER_SEAT_ACCESS,
    OTHER_SEAT_REFRESH,
    OTHER_ACCOUNT_ACCESS,
    OTHER_ACCOUNT_REFRESH,
)

FP_B = "fp-b-FAKE-000001"
FP_C = "fp-c-FAKE-000002"
FP_CANON = "fp-canon-FAKE-000003"
# Sol correction 71a462c7 packet 3: the server-verified account UUID
# fingerprints each source store PROVES it holds (fake 16-hex markers),
# and one for "another account" a store may be reauthenticated to.
# Correction b1781394 packet 3: the RAW ``oauthAccount.accountUuid``
# each source's login artifact carries (fake, obviously-test values --
# held only in the in-memory ``FakeLoginArtifacts``) and the 16-hex
# fingerprints the journal compares (``_identity_fingerprint`` of them).
RAW_UUID_B = "b-account-uuid-FAKE"
RAW_UUID_C = "c-account-uuid-FAKE"
RAW_UUID_CANON = "canonical-account-uuid-FAKE"
RAW_UUID_OTHER = "other-account-uuid-FAKE"
UUID_B = _identity_fingerprint(RAW_UUID_B)
UUID_C = _identity_fingerprint(RAW_UUID_C)
UUID_CANON = _identity_fingerprint(RAW_UUID_CANON)
UUID_OTHER = _identity_fingerprint(RAW_UUID_OTHER)
FP_OTHER = "fp-other-FAKE-04"

#: The journal bracket of ONE trigger run (packet 4 of b1781394): the
#: intent journaled in the fence transaction, the durable START the
#: invocation fence journals in the same transaction as its final checks
#: (correction 92bae938 packet 2), settled by its owner.
_TRIGGERED = [
    "credential_renewal.trigger_intended",
    "credential_renewal.trigger_started",
    "credential_renewal.trigger_landed",
]
_TRIGGER_FAILED = [
    "credential_renewal.trigger_intended",
    "credential_renewal.trigger_started",
    "credential_renewal.trigger_abandoned",
]


def _grant_id(kind: str, alias: str, config_dir: Path) -> str:
    """Packet 4: the durable grant identity is the SOURCE STORE."""

    return f"credential_grant:{kind}:{alias}:{_config_dir_fingerprint(config_dir)}"


def _grant(registry: ProfileRegistry, alias: str) -> str:
    return _grant_id("seat", alias, registry.get(alias).config_dir)


# --------------------------------------------------------------------------
# Fixtures and fakes
# --------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: max-{slot}\n"
            f"    config_dir: {tmp_path / f'.claude-max-{slot}'}\n"
            for slot in "abcde"
        ),
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _mirror(access: str, *, expires_in: timedelta) -> dict[str, Any]:
    return {"accessToken": access, "expiresAt": _ms(NOW + expires_in)}


def _complete(access: str, refresh: str, *, expires_in: timedelta) -> dict[str, Any]:
    return {
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": _ms(NOW + expires_in),
    }


class FakeLoginArtifacts:
    """In-memory login artifacts (``.claude.json`` ``oauthAccount``) keyed
    by ``str(config_dir)`` -- the PASSIVE identity source packet 3's
    validation reads through the real ``ProfileFetchedAtEvidence``, and
    what the fake trigger rewrites (``stamp``: ``profileFetchedAt``
    advanced from the operation's clock, exactly as the live ``claude
    -p`` turn does) and a manual login replaces (``relogin``). Never a
    real file."""

    def __init__(self, initial: Mapping[Path, str]) -> None:
        self.map: dict[str, LoginAccount] = {
            str(path): LoginAccount(uuid, NOW - timedelta(hours=1))
            for path, uuid in initial.items()
        }
        self.clock: Callable[[], datetime] = lambda: NOW
        self.stamps: list[str] = []
        self.copies: list[tuple[str, str]] = []

    def read(self, config_dir: Path) -> LoginAccount | None:
        return self.map.get(str(config_dir))

    def stamp(self, config_dir: Path) -> None:
        current = self.map.get(str(config_dir))
        if current is None:
            return
        self.stamps.append(str(config_dir))
        self.map[str(config_dir)] = LoginAccount(
            current.account_uuid,
            self.clock() + timedelta(seconds=1 + len(self.stamps)),
        )

    def relogin(self, config_dir: Path, account_uuid: str, *, fresh: bool) -> None:
        """A manual native login into ``config_dir`` as ``account_uuid``:
        ``fresh`` stamps it from the clock (a login landing inside a
        turn window), else it predates the operation."""

        self.stamps.append(str(config_dir))
        self.map[str(config_dir)] = LoginAccount(
            account_uuid,
            self.clock() + timedelta(seconds=1 + len(self.stamps))
            if fresh
            else NOW - timedelta(minutes=30),
        )

    def copy(self, source_dir: Path, destination_dir: Path) -> None:
        """Correction e522c4c1 packet 1: the ``LoginArtifactCopier`` seam
        -- copies whatever ``source_dir`` currently carries (or nothing)
        into ``destination_dir``, exactly like the production filesystem
        copy of ``.claude.json``."""

        self.copies.append((str(source_dir), str(destination_dir)))
        current = self.map.get(str(source_dir))
        if current is not None:
            # INFRA-433: like the production copier, the copy carries no
            # ``profileFetchedAt`` (the client then always re-fetches).
            self.map[str(destination_dir)] = LoginAccount(current.account_uuid, None)
        else:
            self.map.pop(str(destination_dir), None)

    def discard(self, config_dir: Path) -> None:
        self.map.pop(str(config_dir), None)


class FakeStore:
    """In-memory ``CredentialStorePort`` keyed by ``str(config_dir)``;
    carries the directories' ``FakeLoginArtifacts`` beside the stores."""

    def __init__(
        self,
        initial: Mapping[Path, dict[str, Any]],
        *,
        on_read: Callable[[str, int], None] | None = None,
        artifacts: Mapping[Path, str] | None = None,
    ) -> None:
        self.map: dict[str, dict[str, Any]] = {
            str(path): dict(value) for path, value in initial.items()
        }
        self.artifacts = FakeLoginArtifacts(artifacts or {})
        self.read_calls: list[str] = []
        self.write_calls: list[tuple[str, dict[str, Any]]] = []
        # Correction e522c4c1 packet 1: the ephemeral vault
        # ``preserve``/``restore_preserved``/``delete_preserved`` use --
        # renewal's OWN snapshot/adopt namespace (``renewal-snapshot-*``/
        # ``renewal-adopt-*``), never a real account identity's vault.
        self.preserved: dict[str, dict[str, Any]] = {}
        self.preserve_calls: list[tuple[str, str]] = []
        self.restore_calls: list[tuple[str, str]] = []
        self.delete_preserved_calls: list[str] = []
        self.delete_scratch_calls: list[str] = []
        # ``on_read(config_dir, nth)`` -- called BEFORE the nth (1-based)
        # read of that directory: the hook a test uses to interpose a
        # concurrent change, a crash, or a barrier at an exact boundary.
        self._on_read = on_read
        # ``on_restore_preserved(config_dir, account_key)`` -- called
        # AFTER ``restore_preserved`` writes: correction e522c4c1's
        # ADOPTION write lands here (``config_dir == source_dir``), so a
        # test interposes a concurrent takeover/mutation at the exact
        # instant the live source actually advances.
        self.on_restore_preserved: Callable[[str, str], None] | None = None

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        self.read_calls.append(str(config_dir))
        if self._on_read is not None:
            self._on_read(str(config_dir), self.read_calls.count(str(config_dir)))
        value = self.map.get(str(config_dir))
        return dict(value) if value is not None else None

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        access_only = {
            key: value
            for key, value in credential.items()
            if key not in ("refreshToken", "refreshTokenExpiresAt")
        }
        self.map[str(config_dir)] = access_only
        self.write_calls.append((str(config_dir), dict(access_only)))

    def preserve(self, config_dir: Path, account_key: str) -> None:
        """Correction e522c4c1 packet 1: the SAME semantics the
        production ``SecurityCommandCredentialStore`` proves -- a COPY
        (not a delete) of ``config_dir``'s current COMPLETE credential
        into the vault entry ``account_key``, idempotent when it already
        holds identical content, refusing to silently overwrite
        differing content."""

        self.preserve_calls.append((str(config_dir), account_key))
        current = self.map.get(str(config_dir))
        if current is None:
            raise RuntimeError("no live credential to preserve")
        existing = self.preserved.get(account_key)
        if existing is not None:
            if existing != current:
                raise RuntimeError(
                    "a differing preserved credential already exists for "
                    "this key; refusing to overwrite"
                )
            return
        self.preserved[account_key] = dict(current)

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        value = self.preserved.get(account_key)
        return dict(value) if value is not None else None

    def restore_preserved(self, config_dir: Path, account_key: str) -> None:
        self.restore_calls.append((str(config_dir), account_key))
        value = self.preserved.get(account_key)
        if value is None:
            raise RuntimeError("no such preserved item")
        self.map[str(config_dir)] = dict(value)
        if self.on_restore_preserved is not None:
            self.on_restore_preserved(str(config_dir), account_key)

    def delete_preserved(self, account_key: str) -> None:
        self.delete_preserved_calls.append(account_key)
        self.preserved.pop(account_key, None)

    def delete_scratch(self, config_dir: Path) -> None:
        """INFRA-433: a snapshot directory's OWN live item (the copy
        ``restore_preserved`` wrote) is deleted before the directory."""

        self.delete_scratch_calls.append(str(config_dir))
        self.map.pop(str(config_dir), None)


class FakeTrigger:
    """A configurable ``NativeRefreshTrigger``: by default it rotates the
    source store's access token to ``rotate_to[config_dir]`` with an
    8h expiry (the native refresh the trigger is supposed to cause) and
    -- like the live ``claude -p`` turn -- rewrites the directory's
    login artifact (``profileFetchedAt`` advanced) whenever it ran under
    a login; ``on_refresh`` runs after both.

    Correction 92bae938 (the runner honours the durable window): every
    call records the absolute ``deadline`` it was handed. With ``clock``
    (the ``{"now": ...}`` cell a threaded test drives) and
    ``runtime_seconds`` the fake behaves like the bounded production
    runner: at or past the deadline it raises
    ``InvocationDeadlinePassed`` without "spawning" (no rotation, no
    stamp, not counted in ``calls``); a child whose runtime exceeds
    ``deadline - now`` is "killed" at the deadline -- the clock advances
    to the deadline and ``ProbeTimedOut`` is raised with nothing
    rotated; otherwise the clock advances by the runtime and the
    rotation lands."""

    def __init__(
        self,
        store: FakeStore,
        rotate_to: Mapping[Path, str] | None = None,
        *,
        logged_in: bool | None = True,
        raise_error: Exception | None = None,
        on_refresh: Any = None,
        clock: dict[str, datetime] | None = None,
        runtime_seconds: float | None = None,
        native_profile_gate: bool = False,
    ) -> None:
        self._store = store
        # INFRA-433: stamp the artifact only when the native client would
        # re-fetch the profile -- no stamp, or one at least 24h old.
        self._native_profile_gate = native_profile_gate
        self._rotate_to = {str(k): v for k, v in (rotate_to or {}).items()}
        self._logged_in = logged_in
        self._raise = raise_error
        self._on_refresh = on_refresh
        self._clock = clock
        self._runtime = runtime_seconds
        self.calls: list[str] = []
        self.deadlines: list[datetime] = []
        #: Every deadline the fake REFUSED to spawn under.
        self.refused: list[datetime] = []
        #: Every bound at which a "child" was killed.
        self.killed: list[float] = []
        # Correction e522c4c1 packet 1: the trigger now runs against a
        # private credential SNAPSHOT, never one of ``rotate_to``'s named
        # directories directly. A real native process rotates whatever
        # credential the store at its ``CLAUDE_CONFIG_DIR`` holds without
        # caring about the path, so this fake resolves the same way: by
        # the access token CURRENTLY at each named directory (captured
        # once, at construction, before any rotation) rather than by the
        # directory itself -- the snapshot's copy carries that same
        # token.
        self._rotate_to_by_access: dict[str, str] = {}
        for path_str, new_access in self._rotate_to.items():
            current = self._store.map.get(path_str)
            if current is not None and current.get("accessToken") is not None:
                self._rotate_to_by_access[str(current["accessToken"])] = new_access

    def refresh(
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult:
        self.deadlines.append(deadline)
        if self._clock is not None:
            now = self._clock["now"]
            if now >= deadline:
                self.refused.append(deadline)
                raise InvocationDeadlinePassed()
            if self._runtime is not None:
                remaining = (deadline - now).total_seconds()
                bound = min(DEFAULT_TRIGGER_TIMEOUT_SECONDS, remaining)
                if self._runtime > bound:
                    self.calls.append(str(config_dir))
                    self._clock["now"] = now + timedelta(seconds=bound)
                    self.killed.append(bound)
                    raise ProbeTimedOut(bound)
                self._clock["now"] = now + timedelta(seconds=self._runtime)
        self.calls.append(str(config_dir))
        if self._raise is not None:
            raise self._raise
        current_credential = self._store.map.get(str(config_dir))
        current_access = (
            str(current_credential["accessToken"])
            if current_credential is not None
            and current_credential.get("accessToken") is not None
            else None
        )
        new_access = self._rotate_to.get(str(config_dir)) or (
            self._rotate_to_by_access.get(current_access)
            if current_access is not None
            else None
        )
        if new_access is not None:
            current = dict(self._store.map[str(config_dir)])
            current["accessToken"] = new_access
            current["expiresAt"] = _ms(NOW + timedelta(hours=8))
            self._store.map[str(config_dir)] = current
        if self._logged_in is not False and self._would_refetch(config_dir):
            self._store.artifacts.stamp(config_dir)
        if self._on_refresh is not None:
            self._on_refresh(config_dir)
        return TriggerResult(
            invoked=True, logged_in=self._logged_in, detail="fake trigger output"
        )


    def _would_refetch(self, config_dir: Path) -> bool:
        if not self._native_profile_gate:
            return True
        current = self._store.artifacts.map.get(str(config_dir))
        if current is None or current.fetched_at is None:
            return True
        return self._store.artifacts.clock() - current.fetched_at >= timedelta(hours=24)


class BlockingTrigger:
    """Correction 92bae938 packet 2: a ``NativeRefreshTrigger`` whose
    ``refresh`` BLOCKS on a ``threading.Event`` at its very entry -- the
    instant after the owner's invocation fence returned and before the
    external call does anything -- then delegates to ``inner``. The
    exact seam Sol's reproduction paused at."""

    def __init__(self, inner: FakeTrigger) -> None:
        self._inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()

    @property
    def calls(self) -> list[str]:
        return self._inner.calls

    @property
    def deadlines(self) -> list[datetime]:
        return self._inner.deadlines

    @property
    def refused(self) -> list[datetime]:
        return self._inner.refused

    @property
    def killed(self) -> list[float]:
        return self._inner.killed

    def refresh(
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult:
        self.entered.set()
        assert self.release.wait(timeout=30)
        return self._inner.refresh(
            config_dir,
            deadline=deadline,
            source_config_dir=source_config_dir,
            expect_grant_version=expect_grant_version,
            expect_account_fingerprint=expect_account_fingerprint,
        )


class BlockingJsonCommand:
    """Correction e522c4c1 packet 2, required test 1: a ``JsonCommand``
    double whose ``run_json_until`` BLOCKS on a ``threading.Event`` at
    its very entry -- the instant AFTER ``_JsonCommandTrigger.
    _run_bounded``'s own deadline check has already passed and BEFORE
    the OS child would ever start (``SupervisedJsonCommand``'s spawn,
    in production) -- then delegates to ``inner``. Composed as the
    ``command=`` of a REAL ``ClaudePromptTurnRefreshTrigger``/
    ``ClaudeAuthStatusRefreshTrigger`` so the deadline check itself is
    the real one, not a fake's approximation of it."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        return self._inner.run_json(command, env, timeout_seconds=timeout_seconds)

    def run_json_until(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> dict[str, object]:
        self.entered.set()
        assert self.release.wait(timeout=30)
        run_until = getattr(self._inner, "run_json_until", None)
        if run_until is not None:
            return run_until(
                command,
                env,
                deadline=deadline,
                source_config_dir=source_config_dir,
                expect_grant_version=expect_grant_version,
                expect_account_fingerprint=expect_account_fingerprint,
            )
        remaining = max((deadline - datetime.now(UTC)).total_seconds(), 0.0)
        return self._inner.run_json(command, env, timeout_seconds=remaining)


class SimulatedCrash(RuntimeError):
    """An unexpected failure inside ``refresh_mirror`` -- the crash model."""


class FakeSwitches:
    """A ``MirrorRefresher`` double that does what ``AccountSwitch.
    refresh_mirror`` does at the store/journal level: writes the
    destination's access-only credential into the seat store and journals
    one ``account_switch.mirror_refreshed`` receipt (or reports
    ``mirror_current`` when the seat already carries it).

    INFRA-388: the destination is resolved by the ``bound`` row's
    ``destination_kind`` through ``accounts`` (canonical) or the seat
    registry (seat), exactly as the real ``_destination_config`` does;
    and, like the real ``_expect_seat_store``, a live seat store holding
    a COMPLETE credential (a manual login) refuses
    ``seat_store_changed_by_login`` (``terminal="completed"``) after
    journaling the supersede marker -- the seat store is never written."""

    def __init__(
        self,
        database: Database,
        store: FakeStore,
        registry: ProfileRegistry,
        *,
        refuse: Mapping[str, str] | None = None,
        crash_on: frozenset[str] = frozenset(),
        accounts: AccountRegistry | None = None,
        identities: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self._database = database
        self._store = store
        self._registry = registry
        self._accounts = accounts or AccountRegistry((), seats=registry)
        self._refuse = dict(refuse or {})
        self._crash_on = set(crash_on)
        self.calls: list[str] = []
        # Packet 3: what a fresh native probe under each directory would
        # verify -- ``str(config_dir) -> (account UUID fingerprint,
        # orgId|email fingerprint)``. Mutable: a test reauthenticates a
        # store by rebinding its entry. Shared across owners of one test.
        self.identities: dict[str, tuple[str, str]] = (
            identities if identities is not None else _standard_identities(registry)
        )
        self.verify_calls: list[tuple[str, str, str]] = []

    async def verify_alias(
        self, kind: str, alias: str, *, by: str = "operator"
    ) -> AliasVerification:
        """What ``AccountSwitch.verify_alias`` does at the journal level:
        read the store (revoked -> ``grant_revoked``; unreadable ->
        ``destination_store_unavailable``), "probe" the directory's
        identity, then in ONE transaction compare with the newest
        ``account_alias.bound``: same UUID -> zero-write replay; none ->
        ``first_verification``; a canonical alias bound elsewhere ->
        ``alias_reassigned`` (zero writes); a seat alias -> the verified
        login rebinds the ALIAS journal (never a store write)."""

        self.verify_calls.append((kind, alias, by))
        config_dir = (
            self._accounts.config_dir("canonical", alias)
            if kind == "canonical"
            else self._registry.get(alias).config_dir
        )
        stored = self._store.read(config_dir)
        if stored is not None and not (
            stored.get("accessToken") or stored.get("refreshToken")
        ):
            raise AccountSwitchRefused("grant_revoked", "fake: blanked grant")
        if not stored or not stored.get("accessToken"):
            raise AccountSwitchRefused(
                "destination_store_unavailable", "fake: unreadable store"
            )
        identity = self.identities.get(str(config_dir))
        if identity is None:
            raise AccountSwitchRefused(
                "account_identity_unavailable", "fake: no identity resolved"
            )
        uuid_fingerprint, account_fingerprint = identity
        complete = bool(stored.get("refreshToken"))
        with self._database.transaction() as connection:
            existing = _latest_alias_binding(connection, kind, alias)
            previous = (
                str(existing.payload.get("account_uuid_fingerprint") or "") or None
                if existing is not None
                else None
            )
            if previous == uuid_fingerprint:
                return AliasVerification(
                    kind=kind,
                    alias=alias,
                    account_uuid_fingerprint=uuid_fingerprint,
                    credential_complete=complete,
                    replay=True,
                    reason="already_bound",
                )
            if existing is None:
                reason = "first_verification"
            elif kind == "canonical":
                raise AccountSwitchRefused(
                    "alias_reassigned", "fake: canonical alias bound elsewhere"
                )
            else:
                reason = "verified_login"
            EventStore(self._database).append(
                connection,
                EventInput(
                    event_type="account_alias.bound",
                    aggregate_type="account_alias",
                    aggregate_id=f"account_alias:{kind}:{alias}",
                    payload={
                        "kind": kind,
                        "alias": alias,
                        "account_uuid_fingerprint": uuid_fingerprint,
                        "account_fingerprint": account_fingerprint,
                        "config_dir_fingerprint": _config_dir_fingerprint(config_dir),
                        "reason": reason,
                        "previous_account_uuid_fingerprint": previous,
                        "by": by,
                    },
                ),
            )
        return AliasVerification(
            kind=kind,
            alias=alias,
            account_uuid_fingerprint=uuid_fingerprint,
            credential_complete=complete,
            replay=False,
            reason=reason,
        )

    async def refresh_mirror(self, switch_id: str) -> AccountSwitchOutcome:
        self.calls.append(switch_id)
        bound = _bound_payload(self._database, switch_id)
        if bound is None:
            raise ValueError(f"unknown account switch {switch_id!r}")
        if switch_id in self._refuse:
            raise AccountSwitchRefused(self._refuse[switch_id], "fake refusal")
        if switch_id in self._crash_on:
            self._crash_on.discard(switch_id)
            raise SimulatedCrash("simulated crash before the mirror write")
        seat = self._registry.get(bound["seat_alias"]).config_dir
        kind = str(bound.get("destination_kind") or "seat")
        destination = (
            self._accounts.config_dir("canonical", bound["destination_alias"])
            if kind == "canonical"
            else self._registry.get(bound["destination_alias"]).config_dir
        )
        source = self._store.read(destination)
        assert source is not None
        current = self._store.read(seat)
        if current is not None and current.get("refreshToken"):
            # ``_expect_seat_store``: a complete credential the runtime
            # never wrote is a manual login -- supersede, zero writes.
            with self._database.transaction() as connection:
                EventStore(self._database).append(
                    connection,
                    EventInput(
                        event_type="account_switch.superseded_by_login",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": bound["seat_alias"],
                            "destination_alias": bound["destination_alias"],
                            "destination_kind": kind,
                            "context": "mirror_refresh",
                        },
                    ),
                )
            raise AccountSwitchRefused(
                "seat_store_changed_by_login",
                "fake: the seat store holds a manual login",
                switch_id=switch_id,
                terminal="completed",
            )
        if current is not None and current.get("accessToken") == source.get(
            "accessToken"
        ):
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="mirror_current",
                seat_alias=bound["seat_alias"],
                destination_alias=bound["destination_alias"],
                cell_id="",
                replay=True,
                detail="current",
            )
        self._store.write_access_only(seat, source)
        with self._database.transaction() as connection:
            EventStore(self._database).append(
                connection,
                EventInput(
                    event_type="account_switch.mirror_refreshed",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": bound["seat_alias"],
                        "destination_alias": bound["destination_alias"],
                        "destination_credential_version": _credential_version(
                            str(source["accessToken"])
                        ),
                        "reconciled": False,
                    },
                ),
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="mirror_refreshed",
            seat_alias=bound["seat_alias"],
            destination_alias=bound["destination_alias"],
            cell_id="",
            replay=False,
            detail="refreshed",
        )


def _standard_identities(registry: ProfileRegistry) -> dict[str, tuple[str, str]]:
    """The standard world's verified identities: seat ``max-b`` holds
    account B, seat ``max-c`` account C."""

    return {
        str(registry.get("max-b").config_dir): (UUID_B, FP_B),
        str(registry.get("max-c").config_dir): (UUID_C, FP_C),
    }


def _seed_alias_binding(
    database: Database,
    *,
    kind: str,
    alias: str,
    config_dir: Path,
    uuid_fingerprint: str,
    account_fingerprint: str,
    reason: str = "first_verification",
) -> None:
    """The durable ``account_alias.bound`` a prior ``verify-account`` /
    switch wrote for ``(kind, alias)`` -- the binding packet 3's re-proof
    compares the fresh verification against."""

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_alias.bound",
                aggregate_type="account_alias",
                aggregate_id=f"account_alias:{kind}:{alias}",
                payload={
                    "kind": kind,
                    "alias": alias,
                    "account_uuid_fingerprint": uuid_fingerprint,
                    "account_fingerprint": account_fingerprint,
                    "config_dir_fingerprint": _config_dir_fingerprint(config_dir),
                    "reason": reason,
                    "previous_account_uuid_fingerprint": None,
                },
            ),
        )


def _alias_binding_uuid(database: Database, kind: str, alias: str) -> str | None:
    binding = _latest_alias_binding(database, kind, alias)
    return (
        str(binding.payload.get("account_uuid_fingerprint"))
        if binding is not None
        else None
    )


def _bound_payload(database: Database, switch_id: str) -> dict[str, Any] | None:
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'account_switch.bound' "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (switch_id,),
    ).fetchone()
    return None if row is None else json.loads(str(row["payload_json"]))


def _seed_bound_switch(
    database: Database,
    *,
    switch_id: str,
    seat_alias: str,
    destination_alias: str,
    cell_id: str,
    fingerprint: str,
    mirrored_access: str,
    project_key: str = "demo",
    completed: bool = True,
    destination_kind: str | None = None,
    cell_state: str = "completed",
    uuid_fingerprint: str | None = None,
) -> None:
    """A completed ``account_switch`` journal: ``begun`` (cell identity),
    ``bound`` (seat -> destination account link, with INFRA-388's
    ``destination_kind`` when given -- a row without it is a pre-388
    seat-sourced mirror -- and B2's ``account_uuid_fingerprint`` when
    given; a row with only ``account_fingerprint`` is a LEGACY row),
    ``completed``; plus the ``project_cells`` row the project filter
    (and the F7 live-seat predicate) reads."""

    events = EventStore(database)
    now = NOW.isoformat()
    bound_payload: dict[str, Any] = {
        "seat_alias": seat_alias,
        "destination_alias": destination_alias,
        "account_fingerprint": fingerprint,
        "credential_version": _credential_version(mirrored_access),
    }
    if destination_kind is not None:
        bound_payload["destination_kind"] = destination_kind
    if uuid_fingerprint is not None:
        bound_payload["account_uuid_fingerprint"] = uuid_fingerprint
    with database.transaction() as connection:
        connection.execute(
            # ``completed`` rather than ``active`` by default: the
            # schema's one-active-cell-per-project index would otherwise
            # drop every seeded cell after the first; only ``project_key``
            # (and, for F7, ``state``/``profile_alias``) is read here.
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cell_id, project_key, cell_state, seat_alias, SESSION_ID, now, now),
        )
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": SESSION_ID,
                    "worker_generation": 1,
                    "source_alias": seat_alias,
                    "destination_alias": destination_alias,
                },
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="account_switch.bound",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload=bound_payload,
            ),
        )
        if completed:
            events.append(
                connection,
                EventInput(
                    event_type="account_switch.completed",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": seat_alias,
                        "destination_alias": destination_alias,
                        "cell_id": cell_id,
                    },
                ),
            )


def _seed_open_switch(database: Database, *, switch_id: str, cell_id: str) -> None:
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": SESSION_ID,
                    "worker_generation": 2,
                    "source_alias": "max-a",
                    "destination_alias": "max-c",
                },
            ),
        )


def _events(database: Database) -> list[tuple[str, str, str, dict[str, Any]]]:
    rows = database.execute(
        "SELECT event_type, aggregate_type, aggregate_id, payload_json "
        "FROM events ORDER BY sequence"
    ).fetchall()
    return [
        (
            str(row["event_type"]),
            str(row["aggregate_type"]),
            str(row["aggregate_id"]),
            json.loads(str(row["payload_json"])),
        )
        for row in rows
    ]


def _renewal_events(database: Database) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (event_type, aggregate_id, payload)
        for event_type, aggregate_type, aggregate_id, payload in _events(database)
        if aggregate_type == "credential_renewal"
    ]


def _renewal_payload(database: Database, event_type: str) -> dict[str, Any]:
    """The payload of the FIRST ``event_type`` row on this module's
    aggregate (exactly one is expected by every caller)."""

    payloads = [p for t, _, p in _renewal_events(database) if t == event_type]
    assert len(payloads) == 1, (event_type, len(payloads))
    return payloads[0]


def _trigger_effect(database: Database) -> list[tuple[str, dict[str, Any]]]:
    """Every trigger effect-state row, in order: ``(type, payload)``."""

    return [
        (t, p)
        for t, _, p in _renewal_events(database)
        if t.startswith("credential_renewal.trigger_")
    ]


def _assert_no_token_in_journal(database: Database) -> None:
    rows = database.execute("SELECT payload_json FROM events").fetchall()
    text = "\n".join(str(row["payload_json"]) for row in rows)
    for token in ALL_FAKE_TOKENS:
        assert token not in text


def _assert_triggered_snapshots_not_source(
    trigger: FakeTrigger, source_dir: Path | str, *, count: int = 1
) -> None:
    """Correction e522c4c1 packet 1: the trigger now runs against a
    private, per-intent credential snapshot -- never ``source_dir``
    itself, whatever the destination account. Every call names a
    directory under ``credential_renewal/snapshots`` and never the
    source's own config directory."""

    assert len(trigger.calls) == count, trigger.calls
    for call in trigger.calls:
        assert call != str(source_dir), call
        assert "credential_renewal" in call and "snapshots" in call, call


def _assert_no_capacity_rows(database: Database) -> None:
    assert (
        int(database.scalar("SELECT count(*) FROM profile_capacity_observations")) == 0
    )


def _assert_known_stores_unchanged(
    store: FakeStore, before_map: Mapping[str, dict[str, Any]]
) -> None:
    """Every NAMED directory ``before_map`` recorded is exactly as it
    was -- ignores any leftover credential-SNAPSHOT entry (correction
    e522c4c1 packet 1: the ephemeral vault write under a private,
    never-reused snapshot directory this port has no generic ``delete``
    for; inert, since no code ever re-derives that exact path again)."""

    for key, value in before_map.items():
        assert store.map.get(key) == value, key


def _make(
    database: Database,
    registry: ProfileRegistry,
    *,
    store: FakeStore,
    trigger: FakeTrigger,
    switches: FakeSwitches,
    now: Any = None,
    claim_ttl_seconds: float = 600.0,
    owner_session: str = "owner-1",
    accounts: AccountRegistry | None = None,
    **budgets: float,
) -> CredentialRenewal:
    clock = now or (lambda: NOW)
    # The native client stamps the artifact from its own clock at the
    # moment it runs: the fake follows the operation's clock.
    store.artifacts.clock = clock
    return CredentialRenewal(
        database,
        store=store,
        switches=switches,
        profiles=registry,
        refresh_trigger=trigger,
        # Packet 3 (b1781394): the REAL causal rule over the fake
        # artifacts -- the owner never composes a verifier.
        identity_evidence=ProfileFetchedAtEvidence(store.artifacts.read),
        # Correction e522c4c1 packet 1: the login-artifact snapshot seam
        # -- the SAME in-memory map the store's own artifacts live in,
        # so a snapshot's copy is visible to the same fake identity port
        # above.
        login_artifacts=store.artifacts,
        now=clock,
        claim_ttl_seconds=claim_ttl_seconds,
        owner_session=owner_session,
        accounts=accounts,
        **budgets,
    )


def _standard_world(
    database: Database,
    registry: ProfileRegistry,
    *,
    on_read: Callable[[str, int], None] | None = None,
) -> tuple[FakeStore, FakeTrigger, FakeSwitches]:
    """Two seats (max-a, max-d) mirroring account B (source max-b) with
    1h left on the mirrored token; one seat (max-e) holding its OWN
    complete credential; max-c is an unrelated logged-in profile with
    no bound row."""

    for switch_id, seat, cell in (
        ("switch-a", "max-a", "cell-a"),
        ("switch-d", "max-d", "cell-d"),
    ):
        _seed_bound_switch(
            database,
            switch_id=switch_id,
            seat_alias=seat,
            destination_alias="max-b",
            cell_id=cell,
            fingerprint=FP_B,
            mirrored_access=OLD_ACCESS,
        )
    _seed_bound_switch(
        database,
        switch_id="switch-e",
        seat_alias="max-e",
        destination_alias="max-c",
        cell_id="cell-e",
        fingerprint=FP_C,
        mirrored_access=C_OLD_ACCESS,
    )
    # Packet 3: the durable alias bindings a prior switch/verification
    # wrote for the two SOURCE seats -- what every re-proof compares to.
    for alias, uuid_fp, fp in (("max-b", UUID_B, FP_B), ("max-c", UUID_C, FP_C)):
        _seed_alias_binding(
            database,
            kind="seat",
            alias=alias,
            config_dir=registry.get(alias).config_dir,
            uuid_fingerprint=uuid_fp,
            account_fingerprint=fp,
        )
    store = FakeStore(
        {
            registry.get("max-a").config_dir: _mirror(
                OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            registry.get("max-d").config_dir: _mirror(
                OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            registry.get("max-b").config_dir: _complete(
                OLD_ACCESS, DEST_REFRESH, expires_in=timedelta(hours=1)
            ),
            # max-e switched once but has since re-logged-in natively: a
            # COMPLETE credential of its own -- never selected.
            registry.get("max-e").config_dir: _complete(
                SEAT_OWN_ACCESS, SEAT_OWN_REFRESH, expires_in=timedelta(minutes=30)
            ),
            registry.get("max-c").config_dir: _complete(
                C_OLD_ACCESS, C_REFRESH, expires_in=timedelta(hours=6)
            ),
        },
        on_read=on_read,
        # The two SOURCE directories' login artifacts name accounts B/C.
        artifacts={
            registry.get("max-b").config_dir: RAW_UUID_B,
            registry.get("max-c").config_dir: RAW_UUID_C,
        },
    )
    trigger = FakeTrigger(
        store,
        {
            registry.get("max-b").config_dir: NEW_ACCESS,
            registry.get("max-c").config_dir: C_NEW_ACCESS,
        },
    )
    return store, trigger, FakeSwitches(database, store, registry)


# --------------------------------------------------------------------------
# Selection and dry-run
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_selects_only_due_access_only_bound_seats_and_writes_nothing(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    # A bound seat whose mirror is still far from expiry is not due.
    _seed_bound_switch(
        database,
        switch_id="switch-c",
        seat_alias="max-c",
        destination_alias="max-b",
        cell_id="cell-c",
        fingerprint=FP_B,
        mirrored_access=C_OLD_ACCESS,
    )
    store.map[str(registry.get("max-c").config_dir)] = _mirror(
        C_OLD_ACCESS, expires_in=timedelta(hours=6)
    )
    before = _events(database)
    store_before = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo", dry_run=True)

    assert report.as_dict() == {
        "project_key": "demo",
        "dry_run": True,
        "grants": [
            {
                "account_fingerprint": FP_B,
                "destination_alias": "max-b",
                "destination_kind": "seat",
                "grant_id": _grant(registry, "max-b"),
                "outcome": "planned",
                "cause": None,
                "origin": None,
                "source_version_before": None,
                "source_version_after": None,
                "source_expires_at_before": None,
                "source_expires_at_after": None,
                "trigger_invoked": False,
                "error_class": None,
                "seats": [
                    {
                        "seat_alias": "max-a",
                        "switch_id": "switch-a",
                        "cell_id": "cell-a",
                        "destination_alias": "max-b",
                        "destination_kind": "seat",
                        "account_fingerprint": FP_B,
                        "outcome": "planned",
                        "replay": False,
                    },
                    {
                        "seat_alias": "max-d",
                        "switch_id": "switch-d",
                        "cell_id": "cell-d",
                        "destination_alias": "max-b",
                        "destination_kind": "seat",
                        "account_fingerprint": FP_B,
                        "outcome": "planned",
                        "replay": False,
                    },
                ],
            }
        ],
        "excluded": [
            {
                "seat_alias": "max-e",
                "switch_id": "switch-e",
                "cell_id": "cell-e",
                "destination_alias": "max-c",
                "destination_kind": "seat",
                "account_fingerprint": FP_C,
                "outcome": "complete_credential",
                "replay": False,
            },
            {
                "seat_alias": "max-c",
                "switch_id": "switch-c",
                "cell_id": "cell-c",
                "destination_alias": "max-b",
                "destination_kind": "seat",
                "account_fingerprint": FP_B,
                "outcome": "not_due",
                "replay": False,
            },
        ],
    }
    # Zero writes of any kind: no events, no store mutation, no trigger,
    # no mirror refresh.
    assert _events(database) == before
    assert store.map == store_before
    assert trigger.calls == []
    assert switches.calls == []
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_project_filter_excludes_other_projects_and_unbound_profiles(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    _seed_bound_switch(
        database,
        switch_id="switch-other",
        seat_alias="max-c",
        destination_alias="max-b",
        cell_id="cell-other",
        fingerprint=FP_B,
        mirrored_access=OLD_ACCESS,
        project_key="other",
    )
    store.map[str(registry.get("max-c").config_dir)] = _mirror(
        OLD_ACCESS, expires_in=timedelta(hours=1)
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("other", dry_run=True)

    assert [s.seat_alias for g in report.grants for s in g.seats] == ["max-c"]
    assert report.excluded == ()
    # Host-wide (no project) sees every bound seat; a profile with no
    # bound row at all (never switched) is never listed anywhere.
    everything = await renewal.tick(None, dry_run=True)
    listed = {s.seat_alias for g in everything.grants for s in g.seats} | {
        s.seat_alias for s in everything.excluded
    }
    assert listed == {"max-a", "max-d", "max-c", "max-e"}
    assert trigger.calls == [] and switches.calls == []


@pytest.mark.asyncio
async def test_project_filter_selects_the_projects_reviewer_seat(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-537: a Reviewer seat (``reviewer-seat:<project>``) has no
    ``project_cells`` row; the project filter names it by its cell id."""

    store, trigger, switches = _standard_world(database, registry)
    _seed_bound_switch(
        database,
        switch_id="switch-reviewer",
        seat_alias="max-c",
        destination_alias="max-b",
        cell_id="reviewer-seat:other",
        fingerprint=FP_B,
        mirrored_access=OLD_ACCESS,
        project_key="other",
    )
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM project_cells WHERE cell_id = 'reviewer-seat:other'"
        )
    store.map[str(registry.get("max-c").config_dir)] = _mirror(
        OLD_ACCESS, expires_in=timedelta(hours=1)
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("other", dry_run=True)

    assert [s.seat_alias for g in report.grants for s in g.seats] == ["max-c"]
    assert report.excluded == ()
    demo = await renewal.tick("demo", dry_run=True)
    listed = {s.seat_alias for g in demo.grants for s in g.seats} | {
        s.seat_alias for s in demo.excluded
    }
    assert "max-c" not in listed
    assert trigger.calls == [] and switches.calls == []


# --------------------------------------------------------------------------
# Normal success: one source refresh, N mirror refreshes, one journal
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_grant_two_seats_refreshes_source_once_and_every_mirror(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    before = _events(database)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    source_dir = str(registry.get("max-b").config_dir)
    _assert_triggered_snapshots_not_source(trigger, source_dir)
    assert switches.calls == ["switch-a", "switch-d"]
    assert [g.outcome for g in report.grants] == ["completed"]
    grant = report.grants[0]
    assert grant.trigger_invoked is True
    assert grant.source_version_before == _credential_version(OLD_ACCESS)
    assert grant.source_version_after == _credential_version(NEW_ACCESS)
    assert [(s.seat_alias, s.outcome, s.replay) for s in grant.seats] == [
        ("max-a", "mirror_refreshed", False),
        ("max-d", "mirror_refreshed", False),
    ]
    # Store map: both seats now carry the NEW access token, access-only;
    # the source keeps its refresh grant; unrelated stores untouched.
    expected_mirror = {
        "accessToken": NEW_ACCESS,
        "expiresAt": _ms(NOW + timedelta(hours=8)),
    }
    assert store.map[str(registry.get("max-a").config_dir)] == expected_mirror
    assert store.map[str(registry.get("max-d").config_dir)] == expected_mirror
    assert store.map[source_dir] == {
        "accessToken": NEW_ACCESS,
        "refreshToken": DEST_REFRESH,
        "expiresAt": _ms(NOW + timedelta(hours=8)),
    }
    assert store.map[str(registry.get("max-e").config_dir)] == _complete(
        SEAT_OWN_ACCESS, SEAT_OWN_REFRESH, expires_in=timedelta(minutes=30)
    )
    assert store.map[str(registry.get("max-c").config_dir)] == _complete(
        C_OLD_ACCESS, C_REFRESH, expires_in=timedelta(hours=6)
    )
    # Whole journal: the seeded rows, then claimed, one mirror_refreshed
    # receipt per seat, completed + released -- nothing else.
    after = _events(database)
    assert after[: len(before)] == before
    new = after[len(before) :]
    grant_id = _grant(registry, "max-b")
    assert [(t, a) for t, _, a, _ in new] == [
        ("credential_renewal.claimed", grant_id),
        ("credential_renewal.trigger_intended", grant_id),
        ("credential_renewal.trigger_started", grant_id),
        ("credential_renewal.trigger_landed", grant_id),
        ("account_switch.mirror_refreshed", "switch-a"),
        ("account_switch.mirror_refreshed", "switch-d"),
        ("credential_renewal.completed", grant_id),
        ("credential_renewal.released", grant_id),
    ]
    claimed = new[0][3]
    token = claimed["claim_token"]
    assert claimed == {
        "claim_token": token,
        "expires_at": (NOW + timedelta(seconds=600)).isoformat(),
        "owner": {
            "pid": claimed["owner"]["pid"],
            "host": claimed["owner"]["host"],
            "session": "owner-1",
        },
        "account_fingerprint": FP_B,
        "destination_alias": "max-b",
        "destination_kind": "seat",
        "source_config_dir_fingerprint": _config_dir_fingerprint(Path(source_dir)),
        "seat_aliases": ["max-a", "max-d"],
        "switch_ids": ["switch-a", "switch-d"],
    }
    # Packet 4 (b1781394): the trigger's durable effect state -- the
    # intent journaled in the fence transaction (expected version, an
    # invocation deadline = now + trigger timeout 120 s + margin 30 s),
    # BOUND to the source as validated (correction 92bae938 packet 1:
    # the grant version, the account UUID fingerprint, the alias-binding
    # row), the durable START the invocation fence journals in the same
    # transaction as its final checks (packet 2: epoch 1, a window of
    # timeout + margin from ``started_at``), settled ``landed`` by its
    # owner from the live re-read, naming the start it settles.
    intended, started, landed = new[1][3], new[2][3], new[3][3]
    binding = _latest_alias_binding(database, "seat", "max-b")
    assert binding is not None
    assert intended == {
        "claim_token": token,
        "owner": intended["owner"],
        "account_fingerprint": FP_B,
        "destination_kind": "seat",
        "destination_alias": "max-b",
        "source_config_dir_fingerprint": _config_dir_fingerprint(Path(source_dir)),
        "source_account_uuid_fingerprint": UUID_B,
        "source_binding_sequence": binding.sequence,
        "expected_source_version": _credential_version(OLD_ACCESS),
        "expected_source_grant_version": _grant_version(
            _complete(OLD_ACCESS, DEST_REFRESH, expires_in=timedelta(hours=1))
        ),
        "source_expires_at_before": (NOW + timedelta(hours=1)).isoformat(),
        "trigger_timeout_seconds": 120.0,
        "intended_at": NOW.isoformat(),
        "invocation_deadline": (NOW + timedelta(seconds=150)).isoformat(),
    }
    assert intended["owner"]["session"] == "owner-1"
    intent_event_id = database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_intended'"
    )
    started_event_id = database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_started'"
    )
    # Correction e522c4c1 packet 1(c): the durable start also names the
    # snapshot the trigger ran against -- a fingerprinted path (never
    # the raw path) and its verified grant-version digest, which in the
    # undrifted case equals the intent's own expected grant version.
    assert started == {
        "claim_token": token,
        "intent_event_id": intent_event_id,
        "invocation_epoch": 1,
        "expected_source_version": _credential_version(OLD_ACCESS),
        "expected_source_grant_version": intended["expected_source_grant_version"],
        "source_account_uuid_fingerprint": UUID_B,
        "started_at": NOW.isoformat(),
        "invocation_window_ends_at": (NOW + timedelta(seconds=150)).isoformat(),
        "trigger_timeout_seconds": 120.0,
        "snapshot_directory_fingerprint": started["snapshot_directory_fingerprint"],
        "snapshot_grant_version": intended["expected_source_grant_version"],
        "launch_evidence_expected": False,
        "owner": started["owner"],
    }
    assert started["owner"]["session"] == "owner-1"
    _assert_is_snapshot_directory(trigger.calls[0], source_dir)
    assert started["snapshot_directory_fingerprint"] == _config_dir_fingerprint(
        Path(trigger.calls[0])
    )
    assert landed == {
        "claim_token": token,
        "intent_event_id": intent_event_id,
        "intent_claim_token": token,
        "started_event_id": started_event_id,
        "invocation_epoch": 1,
        "expected_source_version": _credential_version(OLD_ACCESS),
        "source_credential_version_after": _credential_version(NEW_ACCESS),
        "reconciled": False,
        "cause": None,
        "owner": landed["owner"],
    }
    assert switches.verify_calls == []
    assert new[6][3] == {
        "claim_token": token,
        "account_fingerprint": FP_B,
        "destination_alias": "max-b",
        "destination_kind": "seat",
        "source_config_dir_fingerprint": _config_dir_fingerprint(Path(source_dir)),
        "source_account_uuid_fingerprint": UUID_B,
        "source_credential_version_before": _credential_version(OLD_ACCESS),
        "source_credential_version_after": _credential_version(NEW_ACCESS),
        "source_expires_at_before": (NOW + timedelta(hours=1)).isoformat(),
        "source_expires_at_after": (NOW + timedelta(hours=8)).isoformat(),
        "trigger_invoked": True,
        "seats": [
            {
                "seat_alias": "max-a",
                "switch_id": "switch-a",
                "outcome": "mirror_refreshed",
                "replay": False,
            },
            {
                "seat_alias": "max-d",
                "switch_id": "switch-d",
                "outcome": "mirror_refreshed",
                "replay": False,
            },
        ],
    }
    assert new[7][3] == {"claim_token": token, "after": "credential_renewal.completed"}
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)

    # Replay: the mirrors are fresh (8h > 3h lead) -> nothing is due;
    # zero writes, no trigger, no mirror call.
    replay = await renewal.tick("demo")
    assert replay.grants == ()
    assert [s.outcome for s in replay.excluded] == [
        "not_due",
        "not_due",
        "complete_credential",
    ]
    assert _events(database) == after
    _assert_triggered_snapshots_not_source(trigger, source_dir)
    assert switches.calls == ["switch-a", "switch-d"]


# --------------------------------------------------------------------------
# One owner per grant
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_claim_by_another_owner_refuses_claim_held_with_zero_writes(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="credential_renewal.claimed",
                aggregate_type="credential_renewal",
                aggregate_id=_grant(registry, "max-b"),
                payload={
                    "claim_token": "other-owner-token",
                    "expires_at": (NOW + timedelta(seconds=30)).isoformat(),
                    "owner": {"pid": 1, "host": "elsewhere", "session": "x"},
                    "account_fingerprint": FP_B,
                    "destination_alias": "max-b",
                    "seat_aliases": ["max-a", "max-d"],
                    "switch_ids": ["switch-a", "switch-d"],
                },
            ),
        )
    before = _events(database)
    store_before = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["claim_held"]
    assert [s.outcome for s in report.grants[0].seats] == ["claim_held", "claim_held"]
    assert _events(database) == before
    assert store.map == store_before
    assert trigger.calls == [] and switches.calls == []


def test_two_owners_on_two_connections_exactly_one_claims(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Competing mutation: owner A's native trigger is running (its
    claim is committed, its invocation START is durable) when owner B,
    on a SECOND ``Database.open`` connection, ticks the same grant. B's
    ``BEGIN IMMEDIATE`` claim read sees A's live claim and A's
    ``trigger_started`` window: B refuses ``claim_held`` (cause
    ``trigger_started`` -- correction 92bae938 packet 2) and writes
    nothing; A completes alone."""

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    store, _, switches = _standard_world(database, registry)
    reports_b: list[RenewalReport] = []
    events_during: list[list[Any]] = []

    def contend(config_dir: Path) -> None:
        other = Database.open(db_path)
        try:
            other_trigger = FakeTrigger(store, {config_dir: "never-used-FAKE"})
            renewal_b = _make(
                other,
                registry,
                store=store,
                trigger=other_trigger,
                switches=FakeSwitches(other, store, registry),
                owner_session="owner-2",
            )
            reports_b.append(asyncio.run(renewal_b.tick("demo")))
            events_during.append(_renewal_events(other))
            assert other_trigger.calls == []
        finally:
            other.close()

    trigger = FakeTrigger(
        store, {registry.get("max-b").config_dir: NEW_ACCESS}, on_refresh=contend
    )
    renewal_a = _make(
        database, registry, store=store, trigger=trigger, switches=switches
    )
    try:
        report_a = asyncio.run(renewal_a.tick("demo"))

        # The contender ran inside owner 1's trigger: the claim is live
        # AND owner 1's invocation has STARTED (its window is live) --
        # refused with the typed cause, zero writes.
        assert [(g.outcome, g.cause) for g in reports_b[0].grants] == [
            ("claim_held", TRIGGER_STARTED)
        ]
        assert [(t, a) for t, a, _ in events_during[0]] == [
            ("credential_renewal.claimed", _grant(registry, "max-b")),
            ("credential_renewal.trigger_intended", _grant(registry, "max-b")),
            ("credential_renewal.trigger_started", _grant(registry, "max-b")),
        ]
        assert events_during[0][0][2]["owner"]["session"] == "owner-1"
        assert [g.outcome for g in report_a.grants] == ["completed"]
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(database)
        ] == [
            ("credential_renewal.claimed", "owner-1"),
            ("credential_renewal.trigger_intended", "owner-1"),
            ("credential_renewal.trigger_started", "owner-1"),
            ("credential_renewal.trigger_landed", "owner-1"),
            ("credential_renewal.completed", None),
            ("credential_renewal.released", None),
        ]
        assert switches.calls == ["switch-a", "switch-d"]
        _assert_no_token_in_journal(database)
    finally:
        database.close()


# --------------------------------------------------------------------------
# Restart mid-claim: TTL takeover, single source refresh
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_after_claim_takes_over_and_refreshes_the_source_once(
    database: Database, registry: ProfileRegistry
) -> None:
    """Interrupted external action: owner 1 claims, triggers the native
    refresh (the source now holds a new version) and crashes inside the
    first ``refresh_mirror``. Owner 2 (a restarted daemon), once the
    claim TTL has passed, takes the claim over, sees the source already
    fresh, SKIPS the trigger and refreshes every mirror exactly once."""

    store, trigger, switches = _standard_world(database, registry)
    crashing = FakeSwitches(database, store, registry, crash_on=frozenset({"switch-a"}))
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=crashing)

    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")

    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    # The trigger effect was settled ``landed`` by owner 1 before it
    # died in the mirror: no pending intent blocks the next owner.
    assert [(t, a) for t, a, _ in _renewal_events(database)] == [
        ("credential_renewal.claimed", _grant(registry, "max-b")),
        ("credential_renewal.trigger_intended", _grant(registry, "max-b")),
        ("credential_renewal.trigger_started", _grant(registry, "max-b")),
        ("credential_renewal.trigger_landed", _grant(registry, "max-b")),
    ]
    first_token = _renewal_events(database)[0][2]["claim_token"]
    # The mirrors still carry the OLD token; the source the NEW one.
    assert store.map[str(registry.get("max-a").config_dir)]["accessToken"] == OLD_ACCESS
    assert store.map[str(registry.get("max-b").config_dir)]["accessToken"] == NEW_ACCESS

    # Before the TTL passes, a restarted owner holds off (claim_held).
    later = NOW + timedelta(seconds=599)
    owner_2 = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        now=lambda: later,
        owner_session="owner-2",
    )
    held = await owner_2.tick("demo")
    assert [g.outcome for g in held.grants] == ["claim_held"]
    assert len(_renewal_events(database)) == 4

    # After the TTL: takeover, no second trigger, one mirror per seat.
    expired = NOW + timedelta(seconds=601)
    owner_3 = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        now=lambda: expired,
        owner_session="owner-3",
    )
    report = await owner_3.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    assert report.grants[0].trigger_invoked is False
    assert report.grants[0].source_version_before == _credential_version(NEW_ACCESS)
    assert report.grants[0].source_version_after == _credential_version(NEW_ACCESS)
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )  # still ONE
    assert switches.calls == ["switch-a", "switch-d"]
    renewal_events = _renewal_events(database)
    assert [t for t, _, _ in renewal_events] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.takeover",
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    takeover = renewal_events[4][2]
    assert takeover["supersedes_token"] == first_token
    assert takeover["supersedes_sequence"] == database.scalar(
        "SELECT sequence FROM events WHERE event_type = 'credential_renewal.claimed'"
    )
    assert takeover["owner"]["session"] == "owner-3"
    assert renewal_events[5][2]["claim_token"] == takeover["claim_token"]
    assert renewal_events[5][2]["trigger_invoked"] is False
    receipts = [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    assert receipts == ["switch-a", "switch-d"]
    assert store.map[str(registry.get("max-a").config_dir)]["accessToken"] == NEW_ACCESS
    assert store.map[str(registry.get("max-d").config_dir)]["accessToken"] == NEW_ACCESS
    _assert_no_token_in_journal(database)


def test_owner_whose_claim_was_taken_over_underneath_reports_claim_lost(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Competing mutation, the other direction: owner 1 stalls in its
    trigger past the TTL (and past its intent's deadline); owner 2 (its
    own connection) takes over, settles owner 1's intent ``landed`` on
    its behalf (the rotation is in the live source), skips its own
    trigger and completes meanwhile; owner 1's settlement CAS then finds
    the claim is no longer its own and writes NOTHING (``claim_lost``).
    Packet 4 of b1781394, required test 3: the source and every
    mirrored seat converge on the SINGLE winning refresh version."""

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    store, _, switches = _standard_world(database, registry)
    clock = {"now": NOW}
    completed_by_2: list[RenewalReport] = []
    source_dir_str = str(registry.get("max-b").config_dir)

    def stall_then_lose(config_dir: str, account_key: str) -> None:
        # Correction e522c4c1 packet 1: the rotation now lands on the
        # LIVE SOURCE only at ADOPTION time (never mid-trigger, on the
        # snapshot); interpose exactly there, once the source has
        # genuinely advanced, never on the snapshot's own restore.
        if config_dir != source_dir_str:
            return
        clock["now"] = NOW + timedelta(seconds=601)

        def run_owner_2() -> None:
            other = Database.open(db_path)
            try:
                owner_2 = _make(
                    other,
                    registry,
                    store=store,
                    trigger=FakeTrigger(store, {}, logged_in=True),
                    switches=FakeSwitches(other, store, registry),
                    now=lambda: clock["now"],
                    owner_session="owner-2",
                )
                completed_by_2.append(asyncio.run(owner_2.tick("demo")))
            finally:
                other.close()

        # ``restore_preserved`` runs synchronously on owner 1's OWN event
        # loop thread (``_call_store_mutator`` never offloads a sync
        # mutator) -- owner 2's full async tick needs its own thread and
        # loop, exactly like the other two-owner tests in this module.
        thread = threading.Thread(target=run_owner_2)
        thread.start()
        thread.join(timeout=30)

    store.on_restore_preserved = stall_then_lose
    trigger = FakeTrigger(
        store,
        {registry.get("max-b").config_dir: NEW_ACCESS},
    )
    owner_1 = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        now=lambda: clock["now"],
    )
    try:
        report_1 = asyncio.run(owner_1.tick("demo"))

        assert [g.outcome for g in completed_by_2[0].grants] == ["completed"]
        assert completed_by_2[0].grants[0].trigger_invoked is False
        assert [g.outcome for g in report_1.grants] == ["claim_lost"]
        assert report_1.grants[0].trigger_invoked is True
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(database)
        ] == [
            ("credential_renewal.claimed", "owner-1"),
            ("credential_renewal.trigger_intended", "owner-1"),
            ("credential_renewal.trigger_started", "owner-1"),
            ("credential_renewal.takeover", "owner-2"),
            ("credential_renewal.trigger_landed", "owner-2"),
            ("credential_renewal.completed", None),
            ("credential_renewal.released", None),
        ]
        landed = _renewal_payload(database, "credential_renewal.trigger_landed")
        intended = _renewal_payload(database, "credential_renewal.trigger_intended")
        assert (landed["reconciled"], landed["cause"]) == (
            True,
            "predecessor_effect_landed",
        )
        # The successor's settlement names the START it settles.
        assert landed["started_event_id"] == database.scalar(
            "SELECT event_id FROM events "
            "WHERE event_type = 'credential_renewal.trigger_started'"
        )
        assert landed["invocation_epoch"] == 1
        assert landed["intent_claim_token"] == intended["claim_token"]
        assert landed["source_credential_version_after"] == _credential_version(
            NEW_ACCESS
        )
        # Convergence: the source and every mirrored seat carry the one
        # winning version (owner 1's rotation, mirrored by owner 2).
        assert store.map[str(registry.get("max-b").config_dir)]["accessToken"] == (
            NEW_ACCESS
        )
        for alias in ("max-a", "max-d"):
            assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
                NEW_ACCESS
            )
        # Packet 4: owner 1's settlement CAS (after its trigger) finds
        # the claim no longer its own: it never calls ``refresh_mirror``
        # -- owner 2's are the only receipts.
        assert [
            a
            for t, _, a, _ in _events(database)
            if t == "account_switch.mirror_refreshed"
        ] == ["switch-a", "switch-d"]
        assert switches.calls == []
        assert [s.outcome for s in report_1.grants[0].seats] == [
            "claim_lost",
            "claim_lost",
        ]
        _assert_no_token_in_journal(database)
    finally:
        database.close()


# --------------------------------------------------------------------------
# Typed grant refusals: that grant only, zero writes elsewhere
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoked_source_is_typed_for_that_grant_only(
    database: Database, registry: ProfileRegistry
) -> None:
    """Account B's canonical store reads with the blanked logout shape;
    account C's is healthy. B refuses ``grant_revoked`` (journaled on
    B's aggregate, released in the same transaction, no trigger, no
    mirror call, B's seats untouched); C renews normally."""

    store, trigger, switches = _standard_world(database, registry)
    # max-e now runs an access-only mirror of C, 1h from expiry.
    store.map[str(registry.get("max-e").config_dir)] = _mirror(
        C_OLD_ACCESS, expires_in=timedelta(hours=1)
    )
    store.map[str(registry.get("max-c").config_dir)] = _complete(
        C_OLD_ACCESS, C_REFRESH, expires_in=timedelta(hours=1)
    )
    store.map[str(registry.get("max-b").config_dir)] = {
        "accessToken": "",
        "refreshToken": "",
        "expiresAt": 0,
        "refreshTokenExpiresAt": _ms(NOW + timedelta(days=9)),
    }
    before_map = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [(g.account_fingerprint, g.outcome) for g in report.grants] == [
        (FP_B, "grant_revoked"),
        (FP_C, "completed"),
    ]
    assert [s.outcome for s in report.grants[0].seats] == [
        "grant_revoked",
        "grant_revoked",
    ]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-c").config_dir)
    )
    assert switches.calls == ["switch-e"]
    # B's seats and B's source are exactly as before; only C moved.
    for alias in ("max-a", "max-d", "max-b"):
        assert (
            store.map[str(registry.get(alias).config_dir)]
            == before_map[str(registry.get(alias).config_dir)]
        )
    assert (
        store.map[str(registry.get("max-e").config_dir)]["accessToken"] == C_NEW_ACCESS
    )
    renewal_events = _renewal_events(database)
    assert [(t, a) for t, a, _ in renewal_events] == [
        ("credential_renewal.claimed", _grant(registry, "max-b")),
        ("credential_renewal.grant_revoked", _grant(registry, "max-b")),
        ("credential_renewal.released", _grant(registry, "max-b")),
        ("credential_renewal.claimed", _grant(registry, "max-c")),
        ("credential_renewal.trigger_intended", _grant(registry, "max-c")),
        ("credential_renewal.trigger_started", _grant(registry, "max-c")),
        ("credential_renewal.trigger_landed", _grant(registry, "max-c")),
        ("credential_renewal.completed", _grant(registry, "max-c")),
        ("credential_renewal.released", _grant(registry, "max-c")),
    ]
    token_b = renewal_events[0][2]["claim_token"]
    assert renewal_events[1][2] == {
        "claim_token": token_b,
        "account_fingerprint": FP_B,
        "destination_alias": "max-b",
        "destination_kind": "seat",
        "source_config_dir_fingerprint": _config_dir_fingerprint(
            registry.get("max-b").config_dir
        ),
        "source_account_uuid_fingerprint": None,
        "reason": "grant_revoked",
        "cause": None,
        "origin": None,
        "error_class": None,
        "source_credential_version_before": None,
        "source_expires_at_before": None,
        "trigger_invoked": False,
    }
    assert renewal_events[2][2] == {
        "claim_token": token_b,
        "after": "credential_renewal.grant_revoked",
    }
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)


@pytest.mark.asyncio
async def test_not_logged_in_trigger_is_grant_revoked_never_a_capacity_event(
    database: Database, registry: ProfileRegistry
) -> None:
    store, _, switches = _standard_world(database, registry)
    trigger = FakeTrigger(store, {}, logged_in=False)
    before_map = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["grant_revoked"]
    assert report.grants[0].trigger_invoked is True
    assert switches.calls == []
    _assert_known_stores_unchanged(store, before_map)
    renewal_events = _renewal_events(database)
    assert [t for t, _, _ in renewal_events] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.grant_revoked",
        "credential_renewal.released",
    ]
    refused = _renewal_payload(database, "credential_renewal.grant_revoked")
    assert refused["trigger_invoked"] is True
    assert refused["source_credential_version_before"] == (
        _credential_version(OLD_ACCESS)
    )
    # Login expiry is never usage capacity: no capacity row, and no event
    # outside the account_switch seed and this module's own aggregate.
    _assert_no_capacity_rows(database)
    assert {a for _, a, _, _ in _events(database)} == {
        "account_switch",
        "account_alias",
        "credential_renewal",
    }
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_trigger_that_does_not_rotate_the_token_is_grant_refresh_failed(
    database: Database, registry: ProfileRegistry
) -> None:
    """The re-read-and-compare verifier shared by every invoking
    trigger: when the native invocation leaves the source at the same
    version/expiry, nothing is mirrored."""

    store, _, switches = _standard_world(database, registry)
    trigger = FakeTrigger(store, {})  # invoked, logged in, rotates nothing
    before_map = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["grant_refresh_failed"]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    assert switches.calls == []
    _assert_known_stores_unchanged(store, before_map)
    renewal_events = _renewal_events(database)
    assert [t for t, _, _ in renewal_events] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.grant_refresh_failed",
        "credential_renewal.released",
    ]
    abandoned = _renewal_payload(database, "credential_renewal.trigger_abandoned")
    assert (abandoned["reconciled"], abandoned["cause"]) == (False, "not_rotated")
    refused = _renewal_payload(database, "credential_renewal.grant_refresh_failed")
    assert refused["reason"] == "grant_refresh_failed"
    assert refused["error_class"] is None
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_trigger_exception_is_journaled_by_class_name_only(
    database: Database, registry: ProfileRegistry
) -> None:
    store, _, switches = _standard_world(database, registry)
    error = RuntimeError(f"native output echoing {NEW_ACCESS} must never land")
    trigger = FakeTrigger(store, {}, raise_error=error)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["grant_refresh_failed"]
    assert report.grants[0].error_class == "RuntimeError"
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.grant_refresh_failed",
        "credential_renewal.released",
    ]
    refused = _renewal_payload(database, "credential_renewal.grant_refresh_failed")
    assert refused["error_class"] == "RuntimeError"
    abandoned = _renewal_payload(database, "credential_renewal.trigger_abandoned")
    assert abandoned["cause"] == "RuntimeError"
    assert switches.calls == []
    _assert_no_token_in_journal(database)


# --------------------------------------------------------------------------
# Per-seat typed outcomes under a healthy grant
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seat_with_an_open_switch_is_skipped_typed_and_others_refresh(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    _seed_open_switch(database, switch_id="switch-a-2", cell_id="cell-a")
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    assert [(s.seat_alias, s.outcome) for s in report.grants[0].seats] == [
        ("max-a", "switch_open"),
        ("max-d", "mirror_refreshed"),
    ]
    assert switches.calls == ["switch-d"]
    assert store.map[str(registry.get("max-a").config_dir)]["accessToken"] == OLD_ACCESS
    assert store.map[str(registry.get("max-d").config_dir)]["accessToken"] == NEW_ACCESS
    completed = _renewal_payload(database, "credential_renewal.completed")
    assert completed["seats"] == [
        {
            "seat_alias": "max-a",
            "switch_id": "switch-a",
            "outcome": "switch_open",
            "replay": False,
        },
        {
            "seat_alias": "max-d",
            "switch_id": "switch-d",
            "outcome": "mirror_refreshed",
            "replay": False,
        },
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_refresh_mirror_refusal_is_recorded_per_seat_and_the_grant_completes(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, _ = _standard_world(database, registry)
    switches = FakeSwitches(
        database, store, registry, refuse={"switch-d": "seat_store_changed"}
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [(s.seat_alias, s.outcome) for s in report.grants[0].seats] == [
        ("max-a", "mirror_refreshed"),
        ("max-d", "seat_store_changed"),
    ]
    assert switches.calls == ["switch-a", "switch-d"]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["credential_changed_since_probe", "canonical_credential_incomplete"]
)
async def test_new_infra_388_refusal_reasons_are_recorded_as_typed_seat_outcomes(
    database: Database, registry: ProfileRegistry, reason: str
) -> None:
    """Sol correction 71a462c7 packet 1/2's two new ``AccountSwitch``
    refusal reasons -- ``credential_changed_since_probe`` (the live
    store or its login artifact moved again during a probe) and
    ``canonical_credential_incomplete`` (a canonical store lost its
    refresh grant) -- reach ``refresh_mirror`` exactly like any other
    typed refusal: the renewal records the EXACT reason as that one
    seat's outcome (never a generic bucket), the grant still completes
    for every OTHER seat, and nothing is silently swallowed or
    miscategorized."""

    store, trigger, _ = _standard_world(database, registry)
    switches = FakeSwitches(database, store, registry, refuse={"switch-d": reason})
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [(s.seat_alias, s.outcome) for s in report.grants[0].seats] == [
        ("max-a", "mirror_refreshed"),
        ("max-d", reason),
    ]
    assert switches.calls == ["switch-a", "switch-d"]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    completed = _renewal_payload(database, "credential_renewal.completed")
    assert completed["seats"][1] == {
        "seat_alias": "max-d",
        "switch_id": "switch-d",
        "outcome": reason,
        "replay": False,
    }
    _assert_no_token_in_journal(database)


# --------------------------------------------------------------------------
# The passive (demonstrated non-refreshing) auth_status trigger
# --------------------------------------------------------------------------


def test_auth_status_trigger_runs_under_the_config_dir(
    tmp_path: Path,
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Command:
        def run_json(
            self,
            command: list[str],
            env: dict[str, str],
            *,
            timeout_seconds: float | None = None,
        ) -> dict[str, object]:
            calls.append((list(command), dict(env)))
            return {"loggedIn": True, "email": "never-read@example.invalid"}

    trigger = ClaudeAuthStatusRefreshTrigger(
        Command(),
        base_env={
            "PATH": "/usr/bin",
            "ANTHROPIC_API_KEY": "scrubbed-FAKE",
            "HOME": "/h",
        },
    )

    result = trigger.refresh(
        tmp_path / "canonical", deadline=datetime.now(UTC) + timedelta(minutes=5)
    )

    assert result == TriggerResult(
        invoked=True,
        logged_in=True,
        detail="claude auth status --json (passive: does not refresh)",
    )
    assert calls == [
        (
            ["claude", "auth", "status", "--json"],
            {
                "PATH": "/usr/bin",
                "HOME": "/h",
                "CLAUDE_CONFIG_DIR": str(tmp_path / "canonical"),
            },
        )
    ]


def test_trigger_environment_scrubs_every_claude_variable_and_route_keys(
    tmp_path: Path,
) -> None:
    """Correction 71a462c7 packet 5 (live evidence 2026-09-19): the
    probe/trigger environment is the caller's OWN environment minus
    every key starting with ``CLAUDE`` (a login shell's ``claude``
    function is not the only hazard -- ``CLAUDECODE``, ``CLAUDE_CODE_*``,
    ``CLAUDE_PID`` and ``CLAUDE_EFFORT`` all leak seat identity if left
    in) plus the existing route-scrub keys, with exactly one
    ``CLAUDE_CONFIG_DIR`` set to the source directory -- never
    ``env -i`` (an emptied environment makes the Keychain unreadable
    even for a fresh store, so this trigger must start from a REAL
    environment, not build one from scratch)."""

    calls: list[tuple[list[str], dict[str, str]]] = []

    class Command:
        def run_json(
            self,
            command: list[str],
            env: dict[str, str],
            *,
            timeout_seconds: float | None = None,
        ) -> dict[str, object]:
            calls.append((list(command), dict(env)))
            return {"loggedIn": True}

    base_env = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "CLAUDE_CONFIG_DIR": "/somewhere/stale",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_PID": "123",
        "CLAUDE_EFFORT": "high",
        "ANTHROPIC_API_KEY": "scrubbed-FAKE",
    }
    trigger = ClaudeAuthStatusRefreshTrigger(Command(), base_env=base_env)

    trigger.refresh(
        tmp_path / "source", deadline=datetime.now(UTC) + timedelta(minutes=5)
    )

    assert calls == [
        (
            ["claude", "auth", "status", "--json"],
            {
                "PATH": "/usr/bin",
                "HOME": "/h",
                "CLAUDE_CONFIG_DIR": str(tmp_path / "source"),
            },
        )
    ]


# --------------------------------------------------------------------------
# INFRA-388 slice D: canonical-sourced mirrors (critique F1), the
# canonical write guard, a live seat-kind source (F7), a manual login
# between the claim and the mirror write, and the production builder.
# --------------------------------------------------------------------------


def _canonical_registry(tmp_path: Path, registry: ProfileRegistry) -> AccountRegistry:
    """Canonical alias ``max-b`` -- the SAME alias text as seat ``max-b``
    -- enrolled under its own directory, proven disjoint from every seat."""

    return AccountRegistry(
        (AccountConfig("max-b", tmp_path / ".claude-accounts" / "max-b"),),
        seats=registry,
    )


@pytest.mark.asyncio
async def test_canonical_sourced_mirror_triggers_the_canonical_dir_and_refreshes_once(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Critique F1: a ``bound`` row with ``destination_kind: canonical``
    resolves its source through the account registry -- the trigger runs
    under the CANONICAL directory, the source is re-read there, and the
    seat's mirror is refreshed exactly once through ``refresh_mirror``.
    Seat ``max-b`` (the same alias text, a different account, a store its
    own process may be renewing) is never read, triggered or written."""

    accounts = _canonical_registry(tmp_path, registry)
    canonical_dir = accounts.config_dir("canonical", "max-b")
    seat_a_dir = registry.get("max-a").config_dir
    seat_b_dir = registry.get("max-b").config_dir
    _seed_bound_switch(
        database,
        switch_id="switch-a",
        seat_alias="max-a",
        destination_alias="max-b",
        cell_id="cell-a",
        fingerprint=FP_CANON,
        mirrored_access=CANON_OLD_ACCESS,
        destination_kind="canonical",
        uuid_fingerprint=UUID_CANON,
    )
    _seed_alias_binding(
        database,
        kind="canonical",
        alias="max-b",
        config_dir=canonical_dir,
        uuid_fingerprint=UUID_CANON,
        account_fingerprint=FP_CANON,
    )
    other_seat = _complete(
        OTHER_SEAT_ACCESS, OTHER_SEAT_REFRESH, expires_in=timedelta(minutes=30)
    )
    store = FakeStore(
        {
            seat_a_dir: _mirror(CANON_OLD_ACCESS, expires_in=timedelta(hours=1)),
            canonical_dir: _complete(
                CANON_OLD_ACCESS, CANON_REFRESH, expires_in=timedelta(hours=1)
            ),
            seat_b_dir: other_seat,
        },
        artifacts={canonical_dir: RAW_UUID_CANON, seat_b_dir: RAW_UUID_OTHER},
    )
    trigger = FakeTrigger(
        store,
        {canonical_dir: CANON_NEW_ACCESS, seat_b_dir: "must-never-rotate-FAKE"},
    )
    switches = FakeSwitches(
        database,
        store,
        registry,
        accounts=accounts,
        identities={
            str(canonical_dir): (UUID_CANON, FP_CANON),
            str(seat_b_dir): (UUID_OTHER, FP_OTHER),
        },
    )
    renewal = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        accounts=accounts,
    )
    before = _events(database)

    planned = await renewal.tick("demo", dry_run=True)

    assert [
        (g.destination_kind, g.destination_alias, g.outcome) for g in planned.grants
    ] == [("canonical", "max-b", "planned")]
    assert planned.grants[0].seats[0].destination_kind == "canonical"
    assert trigger.calls == [] and store.write_calls == []
    assert _events(database) == before

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (
        grant.destination_kind,
        grant.destination_alias,
        grant.outcome,
        grant.trigger_invoked,
    ) == ("canonical", "max-b", "completed", True)
    assert [(s.seat_alias, s.destination_kind, s.outcome) for s in grant.seats] == [
        ("max-a", "canonical", "mirror_refreshed")
    ]
    _assert_triggered_snapshots_not_source(trigger, str(canonical_dir))
    assert switches.calls == ["switch-a"]
    refreshed = {
        "accessToken": CANON_NEW_ACCESS,
        "expiresAt": _ms(NOW + timedelta(hours=8)),
    }
    assert store.write_calls == [(str(seat_a_dir), refreshed)]
    assert store.map[str(seat_a_dir)] == refreshed
    # The canonical store changed only by the trigger's own native
    # rotation (the refresh grant intact); the runtime wrote nothing there.
    assert store.map[str(canonical_dir)] == {
        "accessToken": CANON_NEW_ACCESS,
        "refreshToken": CANON_REFRESH,
        "expiresAt": _ms(NOW + timedelta(hours=8)),
    }
    assert store.map[str(seat_b_dir)] == other_seat
    assert str(seat_b_dir) not in store.read_calls
    events = _renewal_events(database)
    canonical_grant = _grant_id("canonical", "max-b", canonical_dir)
    assert [(t, a) for t, a, _ in events] == [
        ("credential_renewal.claimed", canonical_grant),
        ("credential_renewal.trigger_intended", canonical_grant),
        ("credential_renewal.trigger_started", canonical_grant),
        ("credential_renewal.trigger_landed", canonical_grant),
        ("credential_renewal.completed", canonical_grant),
        ("credential_renewal.released", canonical_grant),
    ]
    token = events[0][2]["claim_token"]
    assert (events[0][2]["destination_kind"], events[0][2]["destination_alias"]) == (
        "canonical",
        "max-b",
    )
    assert switches.verify_calls == []
    assert events[4][2] == {
        "claim_token": token,
        "account_fingerprint": UUID_CANON,
        "destination_kind": "canonical",
        "destination_alias": "max-b",
        "source_config_dir_fingerprint": _config_dir_fingerprint(canonical_dir),
        "source_account_uuid_fingerprint": UUID_CANON,
        "source_credential_version_before": _credential_version(CANON_OLD_ACCESS),
        "source_credential_version_after": _credential_version(CANON_NEW_ACCESS),
        "source_expires_at_before": (NOW + timedelta(hours=1)).isoformat(),
        "source_expires_at_after": (NOW + timedelta(hours=8)).isoformat(),
        "trigger_invoked": True,
        "seats": [
            {
                "seat_alias": "max-a",
                "switch_id": "switch-a",
                "outcome": "mirror_refreshed",
                "replay": False,
            }
        ],
    }
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)

    # Replay: fresh mirror -> not due; zero writes, no trigger.
    after = _events(database)
    replay = await renewal.tick("demo")
    assert replay.grants == ()
    assert [(s.seat_alias, s.outcome) for s in replay.excluded] == [
        ("max-a", "not_due")
    ]
    assert _events(database) == after
    _assert_triggered_snapshots_not_source(trigger, str(canonical_dir))


@pytest.mark.asyncio
async def test_canonical_bound_row_never_falls_back_to_the_colliding_seat_dir(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F1: a ``bound`` row of kind ``canonical`` whose alias is
    NOT enrolled in the account registry is excluded ``unknown_alias``
    -- it never resolves to seat ``max-b``'s directory (the same alias
    text, another account): no store read, no trigger, no event."""

    seat_b_dir = registry.get("max-b").config_dir
    _seed_bound_switch(
        database,
        switch_id="switch-a",
        seat_alias="max-a",
        destination_alias="max-b",
        cell_id="cell-a",
        fingerprint=FP_CANON,
        mirrored_access=CANON_OLD_ACCESS,
        destination_kind="canonical",
    )
    store = FakeStore(
        {
            registry.get("max-a").config_dir: _mirror(
                CANON_OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            seat_b_dir: _complete(
                OTHER_SEAT_ACCESS, OTHER_SEAT_REFRESH, expires_in=timedelta(hours=1)
            ),
        }
    )
    trigger = FakeTrigger(store, {seat_b_dir: "must-never-rotate-FAKE"})
    switches = FakeSwitches(database, store, registry)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    before = _events(database)
    store_before = dict(store.map)

    report = await renewal.tick("demo")

    assert report.grants == ()
    assert [
        (s.seat_alias, s.destination_kind, s.destination_alias, s.outcome)
        for s in report.excluded
    ] == [("max-a", "canonical", "max-b", "unknown_alias")]
    assert store.read_calls == []
    assert trigger.calls == [] and switches.calls == [] and store.write_calls == []
    assert store.map == store_before
    assert _events(database) == before


@pytest.mark.asyncio
async def test_renewal_never_writes_a_seat_whose_directory_is_canonical(
    database: Database, registry: ProfileRegistry
) -> None:
    """The module's own assertion that no canonical store is written
    through it: an account registry that classifies seat ``max-a``'s
    directory as canonical (a mis-registration composed without the
    disjointness proof) makes that seat's refresh refuse
    ``canonical_store_protected`` before ``refresh_mirror`` is ever
    reached; the other seat of the grant still refreshes and the grant
    completes."""

    accounts = AccountRegistry(
        (AccountConfig("acct-x", registry.get("max-a").config_dir),)
    )
    store, trigger, _ = _standard_world(database, registry)
    switches = FakeSwitches(database, store, registry, accounts=accounts)
    renewal = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        accounts=accounts,
    )
    seat_a_before = dict(store.map[str(registry.get("max-a").config_dir)])

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert grant.outcome == "completed"
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "canonical_store_protected"),
        ("max-d", "mirror_refreshed"),
    ]
    assert switches.calls == ["switch-d"]
    assert store.write_calls == [
        (
            str(registry.get("max-d").config_dir),
            {"accessToken": NEW_ACCESS, "expiresAt": _ms(NOW + timedelta(hours=8))},
        )
    ]
    assert store.map[str(registry.get("max-a").config_dir)] == seat_a_before
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    assert _renewal_payload(database, "credential_renewal.completed")["seats"] == [
        {
            "seat_alias": "max-a",
            "switch_id": "switch-a",
            "outcome": "canonical_store_protected",
            "replay": False,
        },
        {
            "seat_alias": "max-d",
            "switch_id": "switch-d",
            "outcome": "mirror_refreshed",
            "replay": False,
        },
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_live_seat_kind_source_is_skipped_source_seat_live(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F7: a SEAT-kind source that a live cell runs on is never
    triggered (its own process renews natively; two refreshers on one
    grant is the rotation hazard): the grant is skipped with the typed
    ``source_seat_live`` refusal, zero store writes, claim released.
    Once that process has renewed the source natively, the mirrors
    refresh from it WITHOUT any trigger."""

    store, trigger, switches = _standard_world(database, registry)
    now = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, 'other', 'active', ?, ?, ?, ?)",
            ("cell-live-b", "max-b", SESSION_ID, now, now),
        )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    store_before = dict(store.map)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.destination_kind, grant.outcome, grant.trigger_invoked) == (
        "seat",
        "source_seat_live",
        False,
    )
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "source_seat_live"),
        ("max-d", "source_seat_live"),
    ]
    assert trigger.calls == [] and switches.calls == [] and store.write_calls == []
    assert store.map == store_before
    events = _renewal_events(database)
    assert [(t, a) for t, a, _ in events] == [
        ("credential_renewal.claimed", _grant(registry, "max-b")),
        ("credential_renewal.source_seat_live", _grant(registry, "max-b")),
        ("credential_renewal.released", _grant(registry, "max-b")),
    ]
    token = events[0][2]["claim_token"]
    assert events[1][2] == {
        "claim_token": token,
        "account_fingerprint": FP_B,
        "destination_kind": "seat",
        "destination_alias": "max-b",
        "source_config_dir_fingerprint": _config_dir_fingerprint(
            registry.get("max-b").config_dir
        ),
        "source_account_uuid_fingerprint": None,
        "reason": "source_seat_live",
        "cause": None,
        "origin": None,
        "error_class": None,
        "source_credential_version_before": _credential_version(OLD_ACCESS),
        "source_expires_at_before": (NOW + timedelta(hours=1)).isoformat(),
        "trigger_invoked": False,
    }
    assert events[2][2] == {
        "claim_token": token,
        "after": "credential_renewal.source_seat_live",
    }

    # The live seat's own process renewed the source natively.
    store.map[str(registry.get("max-b").config_dir)] = _complete(
        NEW_ACCESS, DEST_REFRESH, expires_in=timedelta(hours=8)
    )
    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked) == ("completed", False)
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "mirror_refreshed"),
        ("max-d", "mirror_refreshed"),
    ]
    assert trigger.calls == []
    assert switches.calls == ["switch-a", "switch-d"]
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)


@pytest.mark.asyncio
async def test_manual_login_between_claim_and_mirror_write_is_recorded_per_seat(
    database: Database, registry: ProfileRegistry
) -> None:
    """A manual native login into seat ``max-a`` lands after the claim
    (inside the trigger, before any mirror write): ``refresh_mirror``'s
    live-store reconciliation refuses ``seat_store_changed_by_login``
    for THAT seat, recorded per seat, the login store left exactly as
    found (zero writes to it); the grant's other seat refreshes and the
    claim is released in the same completion."""

    store, _, switches = _standard_world(database, registry)
    seat_a_dir = registry.get("max-a").config_dir
    manual_login = _complete(
        SEAT_OWN_ACCESS, SEAT_OWN_REFRESH, expires_in=timedelta(hours=6)
    )

    def _login_lands(_config_dir: Path) -> None:
        store.map[str(seat_a_dir)] = dict(manual_login)

    trigger = FakeTrigger(
        store,
        {registry.get("max-b").config_dir: NEW_ACCESS},
        on_refresh=_login_lands,
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    before = _events(database)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert grant.outcome == "completed"
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "seat_store_changed_by_login"),
        ("max-d", "mirror_refreshed"),
    ]
    assert switches.calls == ["switch-a", "switch-d"]
    assert store.write_calls == [
        (
            str(registry.get("max-d").config_dir),
            {"accessToken": NEW_ACCESS, "expiresAt": _ms(NOW + timedelta(hours=8))},
        )
    ]
    assert store.map[str(seat_a_dir)] == manual_login
    new = _events(database)[len(before) :]
    assert [(t, a) for t, _, a, _ in new] == [
        ("credential_renewal.claimed", _grant(registry, "max-b")),
        ("credential_renewal.trigger_intended", _grant(registry, "max-b")),
        ("credential_renewal.trigger_started", _grant(registry, "max-b")),
        ("credential_renewal.trigger_landed", _grant(registry, "max-b")),
        ("account_switch.superseded_by_login", "switch-a"),
        ("account_switch.mirror_refreshed", "switch-d"),
        ("credential_renewal.completed", _grant(registry, "max-b")),
        ("credential_renewal.released", _grant(registry, "max-b")),
    ]
    assert new[6][3]["seats"] == [
        {
            "seat_alias": "max-a",
            "switch_id": "switch-a",
            "outcome": "seat_store_changed_by_login",
            "replay": False,
        },
        {
            "seat_alias": "max-d",
            "switch_id": "switch-d",
            "outcome": "mirror_refreshed",
            "replay": False,
        },
    ]
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)

    # Claim released: the next pass takes no claim; max-a now holds a
    # complete credential of its own and is never selected again.
    after = _events(database)
    replay = await renewal.tick("demo")
    assert replay.grants == ()
    assert [(s.seat_alias, s.outcome) for s in replay.excluded] == [
        ("max-a", "complete_credential"),
        ("max-d", "not_due"),
        ("max-e", "complete_credential"),
    ]
    assert _events(database) == after


def test_build_credential_renewal_loads_the_optional_account_registry(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """The production builder loads ``accounts_path`` exactly as
    ``account_switch._default_factory`` does (optional; disjoint from
    the seats) and shares ONE registry between the owner and the
    ``AccountSwitch`` it composes."""

    from tests.test_cmux_surfaces import FakePort

    accounts_path = tmp_path / "accounts.yaml"
    accounts_path.write_text(
        "accounts:\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-accounts' / 'max-b'}\n",
        encoding="utf-8",
    )

    renewal = build_credential_renewal(
        database,
        registry=registry,
        port=FakePort(),
        base_env={},
        accounts_path=accounts_path,
    )

    assert [account.alias for account in renewal._accounts.accounts] == ["max-b"]
    assert renewal._accounts.seats is registry
    assert renewal._switches._accounts is renewal._accounts

    absent = build_credential_renewal(
        database,
        registry=registry,
        port=FakePort(),
        base_env={},
        accounts_path=tmp_path / "missing-accounts.yaml",
    )
    assert absent._accounts.accounts == ()


# --------------------------------------------------------------------------
# Sol correction 71a462c7 packet 3, corrected by b1781394 packet 3: the
# source is validated PASSIVELY (login artifact vs. durable binding vs.
# bound rows, zero native invocations) before the ONE trigger turn, and
# the same account is proven from the artifact THAT turn rewrote.
# --------------------------------------------------------------------------


def _canonical_world(
    database: Database,
    registry: ProfileRegistry,
    tmp_path: Path,
    *,
    on_read: Callable[[str, int], None] | None = None,
) -> tuple[AccountRegistry, Path, Path, FakeStore]:
    """Seat ``max-a`` mirrors CANONICAL account ``max-b`` (bound with
    the verified UUID ``UUID_CANON``; the canonical alias durably bound
    to the same), 1h left on both the mirror and the source."""

    accounts = _canonical_registry(tmp_path, registry)
    canonical_dir = accounts.config_dir("canonical", "max-b")
    seat_a_dir = registry.get("max-a").config_dir
    _seed_bound_switch(
        database,
        switch_id="switch-a",
        seat_alias="max-a",
        destination_alias="max-b",
        cell_id="cell-a",
        fingerprint=FP_CANON,
        mirrored_access=CANON_OLD_ACCESS,
        destination_kind="canonical",
        uuid_fingerprint=UUID_CANON,
    )
    _seed_alias_binding(
        database,
        kind="canonical",
        alias="max-b",
        config_dir=canonical_dir,
        uuid_fingerprint=UUID_CANON,
        account_fingerprint=FP_CANON,
    )
    store = FakeStore(
        {
            seat_a_dir: _mirror(CANON_OLD_ACCESS, expires_in=timedelta(hours=1)),
            canonical_dir: _complete(
                CANON_OLD_ACCESS, CANON_REFRESH, expires_in=timedelta(hours=1)
            ),
        },
        on_read=on_read,
        artifacts={canonical_dir: RAW_UUID_CANON},
    )
    return accounts, canonical_dir, seat_a_dir, store


@pytest.mark.asyncio
async def test_canonical_source_reauthenticated_after_selection_never_triggers(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Packet 3, required test 1 (b1781394): the canonical store is
    reauthenticated to ANOTHER account after the bound selection (the
    interposition lands on the owner's first post-claim read of the
    source: its login artifact now names another UUID). The PASSIVE
    validation before the trigger finds the canonical alias durably
    bound to a different UUID than the artifact -- the typed
    ``source_identity_changed`` (cause ``alias_reassigned``), journaled
    and released, the trigger NEVER invoked, no verifier ever called,
    zero store writes, the canonical binding untouched: the unrelated
    account is never mutated before refusal."""

    hook: list[Callable[[str, int], None]] = []
    accounts, canonical_dir, _seat_a_dir, store = _canonical_world(
        database, registry, tmp_path, on_read=lambda d, n: hook[0](d, n)
    )
    switches = FakeSwitches(
        database,
        store,
        registry,
        accounts=accounts,
        identities={str(canonical_dir): (UUID_CANON, FP_CANON)},
    )

    def reauthenticate(config_dir: str, nth: int) -> None:
        if config_dir == str(canonical_dir) and nth == 1:
            store.artifacts.relogin(canonical_dir, RAW_UUID_OTHER, fresh=False)

    hook.append(reauthenticate)
    trigger = FakeTrigger(store, {canonical_dir: "must-never-rotate-FAKE"})
    renewal = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        accounts=accounts,
    )
    store_before = {k: dict(v) for k, v in store.map.items()}

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "source_identity_changed",
        "alias_reassigned",
        False,
    )
    assert grant.grant_id == _grant_id("canonical", "max-b", canonical_dir)
    assert [s.outcome for s in grant.seats] == ["source_identity_changed"]
    assert trigger.calls == [] and switches.calls == [] and store.write_calls == []
    assert store.map == store_before
    assert store.artifacts.stamps == [str(canonical_dir)]  # the relogin only
    assert switches.verify_calls == []
    assert _alias_binding_uuid(database, "canonical", "max-b") == UUID_CANON
    events = _renewal_events(database)
    assert [(t, a) for t, a, _ in events] == [
        ("credential_renewal.claimed", grant.grant_id),
        ("credential_renewal.source_identity_changed", grant.grant_id),
        ("credential_renewal.released", grant.grant_id),
    ]
    assert (events[1][2]["reason"], events[1][2]["cause"]) == (
        "source_identity_changed",
        "alias_reassigned",
    )
    assert events[1][2]["trigger_invoked"] is False
    _assert_no_token_in_journal(database)
    _assert_no_capacity_rows(database)


@pytest.mark.asyncio
async def test_inactive_seat_source_identity_change_before_trigger_never_triggers(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3, required test 2 (b1781394): the inactive SEAT source
    (``max-b``, no live cell) was manually re-logged-in as another
    account after the selection (its login artifact names another
    UUID). The passive validation finds the durable seat binding naming
    account B while the artifact names another: ``source_identity_changed``
    (cause ``login_changed``), trigger never invoked, no verifier called,
    zero store writes, the alias journal untouched (renewal never binds),
    and the unrelated new account is never mutated."""

    hook: list[Callable[[str, int], None]] = []
    store, trigger, switches = _standard_world(
        database, registry, on_read=lambda d, n: hook[0](d, n)
    )
    source_dir = str(registry.get("max-b").config_dir)

    def relogin(config_dir: str, nth: int) -> None:
        if config_dir == source_dir and nth == 1:
            store.artifacts.relogin(Path(source_dir), RAW_UUID_OTHER, fresh=False)

    hook.append(relogin)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    store_before = {k: dict(v) for k, v in store.map.items()}

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "source_identity_changed",
        "login_changed",
        False,
    )
    assert [s.outcome for s in grant.seats] == [
        "source_identity_changed",
        "source_identity_changed",
    ]
    assert trigger.calls == [] and switches.calls == [] and store.write_calls == []
    assert switches.verify_calls == []
    assert store.map == store_before
    # The renewal never binds an alias and never wrote a store.
    assert _alias_binding_uuid(database, "seat", "max-b") == UUID_B
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_post_trigger_identity_change_mirrors_nothing(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3, required test 3 (b1781394); correction e522c4c1 packet
    1: the native run rotated the credential SNAPSHOT -- but into
    ANOTHER account (a re-login landing inside the trigger window
    rewrote the snapshot's own copy of the login artifact, exactly as
    the live ``claude -p`` turn would rewrite whatever directory it
    actually ran under). The post-trigger proof from the SNAPSHOT'S
    artifact THAT turn rewrote finds a different account than the
    validated one: ``source_identity_changed`` (cause
    ``changed_after_trigger``), NO second native turn, and NO mirror
    receives the other account's token; the live source is never
    adopted into (the proof refuses before adoption is ever attempted)."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir

    def relogin_as_other(config_dir: Path) -> None:
        # ``config_dir`` is the snapshot the trigger actually ran
        # against -- the ONE directory a real re-login inside the turn
        # window could land on.
        store.artifacts.relogin(config_dir, RAW_UUID_OTHER, fresh=True)

    trigger = FakeTrigger(
        store, {source_dir: NEW_ACCESS}, on_refresh=relogin_as_other
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "source_identity_changed",
        "changed_after_trigger",
        True,
    )
    _assert_triggered_snapshots_not_source(trigger, str(source_dir))
    assert switches.calls == [] and store.write_calls == []
    for alias in ("max-a", "max-d"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            OLD_ACCESS
        )
    # Correction e522c4c1: the rotation is real on the SNAPSHOT (the
    # fake proves it), but the post-turn proof refused before adoption
    # was ever attempted -- the live source never advances.
    assert store.map[str(source_dir)]["accessToken"] == OLD_ACCESS
    assert switches.verify_calls == []
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]
    refused = _renewal_payload(database, "credential_renewal.source_identity_changed")
    assert refused["trigger_invoked"] is True
    assert refused["source_account_uuid_fingerprint"] is None
    # Correction 92bae938 packet 1: the drift landed DURING the turn --
    # the invocation fence saw the source exactly as validated (the
    # intent started, epoch 1) and the post-turn proof is what refused;
    # no pre-trigger origin is named.
    assert refused["origin"] is None
    started = _renewal_payload(database, "credential_renewal.trigger_started")
    abandoned = _renewal_payload(database, "credential_renewal.trigger_abandoned")
    assert (started["invocation_epoch"], abandoned["invocation_epoch"]) == (1, 1)
    assert abandoned["cause"] == "changed_after_trigger"
    assert abandoned["started_event_id"] == database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_started'"
    )
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_access_only_source_is_never_triggered(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3: complete refresh capability is part of the re-proof --
    a source without a refresh grant cannot be renewed natively, so the
    trigger is never invoked (``source_credential_incomplete``)."""

    store, trigger, switches = _standard_world(database, registry)
    store.map[str(registry.get("max-b").config_dir)] = _mirror(
        OLD_ACCESS, expires_in=timedelta(hours=1)
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["source_credential_incomplete"]
    assert trigger.calls == [] and switches.calls == [] and store.write_calls == []
    assert switches.verify_calls == []
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.source_credential_incomplete",
        "credential_renewal.released",
    ]


@pytest.mark.asyncio
async def test_unbound_canonical_source_is_unverified_and_never_bound_implicitly(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """A canonical alias with no durable binding cannot be proven; the
    renewal never binds one implicitly (critique F6): typed
    ``source_identity_unverified`` (cause ``alias_unbound``), the
    verifier never called, no trigger, no writes."""

    accounts = _canonical_registry(tmp_path, registry)
    canonical_dir = accounts.config_dir("canonical", "max-b")
    _seed_bound_switch(
        database,
        switch_id="switch-a",
        seat_alias="max-a",
        destination_alias="max-b",
        cell_id="cell-a",
        fingerprint=FP_CANON,
        mirrored_access=CANON_OLD_ACCESS,
        destination_kind="canonical",
        uuid_fingerprint=UUID_CANON,
    )
    store = FakeStore(
        {
            registry.get("max-a").config_dir: _mirror(
                CANON_OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            canonical_dir: _complete(
                CANON_OLD_ACCESS, CANON_REFRESH, expires_in=timedelta(hours=1)
            ),
        },
        artifacts={canonical_dir: RAW_UUID_CANON},
    )
    trigger = FakeTrigger(store, {canonical_dir: CANON_NEW_ACCESS})
    switches = FakeSwitches(
        database, store, registry, accounts=accounts,
        identities={str(canonical_dir): (UUID_CANON, FP_CANON)},
    )
    renewal = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        accounts=accounts,
    )

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause) == (
        "source_identity_unverified",
        "alias_unbound",
    )
    assert switches.verify_calls == [] and trigger.calls == []
    assert store.write_calls == [] and switches.calls == []
    assert _latest_alias_binding(database, "canonical", "max-b") is None


# --------------------------------------------------------------------------
# Correction 92bae938 packet 1: fresh source identity at the invocation
# fence -- drift between the passive validation and the invocation is
# refused typed, with zero native calls, zero source mutation and zero
# mirror writes, the intent settled ``abandoned`` in the fence transaction.
# --------------------------------------------------------------------------


def _assert_drift_refused_before_trigger(
    database: Database,
    report: RenewalReport,
    *,
    grant_id: str,
    origin: str,
    seat_count: int,
    version_after_drift: str | None,
) -> None:
    """The whole journal and report shape of one pre-trigger drift
    refusal: ``claimed``, ``trigger_intended``, ``trigger_abandoned``
    (settled IN the fence transaction: ``reconciled`` false, cause
    ``source_drift_before_trigger``, the drifted ``origin``, naming the
    intent), ``source_identity_changed`` (same cause and origin,
    ``trigger_invoked`` false) and ``released`` -- and NO
    ``trigger_started`` row: the invocation never began."""

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.origin, grant.trigger_invoked) == (
        "source_identity_changed",
        SOURCE_DRIFT_BEFORE_TRIGGER,
        origin,
        False,
    )
    assert grant.grant_id == grant_id
    assert [s.outcome for s in grant.seats] == ["source_identity_changed"] * seat_count
    events = _renewal_events(database)
    assert [(t, a) for t, a, _ in events] == [
        ("credential_renewal.claimed", grant_id),
        ("credential_renewal.trigger_intended", grant_id),
        ("credential_renewal.trigger_abandoned", grant_id),
        ("credential_renewal.source_identity_changed", grant_id),
        ("credential_renewal.released", grant_id),
    ]
    token = events[0][2]["claim_token"]
    intent_event_id = database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_intended'"
    )
    abandoned = events[2][2]
    assert abandoned == {
        "claim_token": token,
        "intent_event_id": intent_event_id,
        "intent_claim_token": token,
        "expected_source_version": events[1][2]["expected_source_version"],
        "source_credential_version_after": version_after_drift,
        "reconciled": False,
        "cause": SOURCE_DRIFT_BEFORE_TRIGGER,
        "origin": origin,
        "owner": abandoned["owner"],
    }
    refused = events[3][2]
    assert (refused["reason"], refused["cause"], refused["origin"]) == (
        "source_identity_changed",
        SOURCE_DRIFT_BEFORE_TRIGGER,
        origin,
    )
    assert refused["trigger_invoked"] is False
    assert refused["source_account_uuid_fingerprint"] is None
    assert events[4][2] == {
        "claim_token": token,
        "after": "credential_renewal.source_identity_changed",
    }
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_canonical_source_reauthenticated_after_validation_before_invocation(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Packet 1 of 92bae938, corrected by e522c4c1 packet 1 (two
    connections, "interposing before snapshot verification" variant):
    the canonical source passes the PASSIVE validation and the owner
    journals its trigger intent; then -- on a SECOND thread and a
    SECOND ``Database.open`` connection, BEFORE the owner ever copies
    the source into its private credential snapshot -- the canonical
    store is reauthenticated to ANOTHER account (its credential
    replaced by that account's grant, its login artifact rewritten, an
    operator ``verify_alias`` attempted on that connection and refused
    ``alias_reassigned`` with zero writes). The snapshot the owner then
    creates therefore CAPTURES the reassigned grant, and the invocation
    fence's comparison against the intent's bound values catches the
    drift right there: the intent settles ``abandoned`` (cause
    ``source_drift_before_trigger``, origin ``credential``) in its own
    transaction and refuses ``source_identity_changed`` -- ZERO native
    calls (never even against the snapshot), ZERO source mutation (the
    other account's grant is exactly as the reauthentication left it),
    ZERO mirror writes, the canonical binding untouched. The seat's
    next tick still finds nothing to trigger."""

    accounts, canonical_dir, seat_a_dir, store = _canonical_world(
        database, registry, tmp_path
    )
    identities = {str(canonical_dir): (UUID_CANON, FP_CANON)}
    switches = FakeSwitches(
        database, store, registry, accounts=accounts, identities=identities
    )
    other_grant = _complete(
        OTHER_ACCOUNT_ACCESS, OTHER_ACCOUNT_REFRESH, expires_in=timedelta(hours=1)
    )
    competing: dict[str, Any] = {}
    db_path = tmp_path / "state.db"

    def reauthenticate_on_second_connection() -> None:
        other = Database.open(db_path)
        try:
            # The intent is already durable when the competing login lands.
            competing["journal_before"] = [t for t, _, _ in _renewal_events(other)]
            # What a manual re-login into the canonical directory does:
            # the keychain item is REPLACED by the other account's grant
            # and the login artifact names the other account.
            store.map[str(canonical_dir)] = dict(other_grant)
            store.artifacts.relogin(canonical_dir, RAW_UUID_OTHER, fresh=False)
            identities[str(canonical_dir)] = (UUID_OTHER, FP_OTHER)
            operator = FakeSwitches(
                other, store, registry, accounts=accounts, identities=identities
            )
            with pytest.raises(AccountSwitchRefused) as refused:
                asyncio.run(operator.verify_alias("canonical", "max-b"))
            competing["verify"] = refused.value.reason
            competing["store"] = {k: dict(v) for k, v in store.map.items()}
            competing["journal"] = _events(other)
        finally:
            other.close()

    trigger = FakeTrigger(store, {canonical_dir: "must-never-rotate-FAKE"})
    renewal = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        accounts=accounts,
    )
    original_create_snapshot = renewal._create_snapshot

    async def create_snapshot_after_reauth(source_dir: Path, intent: Any) -> Any:
        # Correction e522c4c1 packet 1: interposing BEFORE the owner's
        # own snapshot copy -- the copy the owner is about to take will
        # capture the REASSIGNED grant.
        thread = threading.Thread(target=reauthenticate_on_second_connection)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()
        return await original_create_snapshot(source_dir, intent)

    renewal._create_snapshot = (  # type: ignore[method-assign]
        create_snapshot_after_reauth
    )

    report = await renewal.tick("demo")

    assert competing["verify"] == "alias_reassigned"
    assert competing["journal_before"] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
    ]
    _assert_drift_refused_before_trigger(
        database,
        report,
        grant_id=_grant_id("canonical", "max-b", canonical_dir),
        origin="credential",
        seat_count=1,
        version_after_drift=_credential_version(OTHER_ACCOUNT_ACCESS),
    )
    # Zero native calls; the reauthenticated store is EXACTLY as the
    # competing login left it -- its refresh grant was never rotated;
    # the seat's mirror and the canonical binding are untouched.
    assert trigger.calls == [] and switches.verify_calls == []
    assert store.write_calls == [] and switches.calls == []
    _assert_known_stores_unchanged(store, competing["store"])
    assert store.map[str(canonical_dir)] == other_grant
    assert store.map[str(seat_a_dir)]["accessToken"] == CANON_OLD_ACCESS
    assert store.artifacts.stamps == [str(canonical_dir)]  # the relogin only
    assert _alias_binding_uuid(database, "canonical", "max-b") == UUID_CANON
    # The competing connection wrote nothing (the operator was refused).
    assert [
        t for t, _, _, _ in competing["journal"] if t == "account_alias.bound"
    ] == ["account_alias.bound"]
    _assert_no_capacity_rows(database)

    # Follow-on: the claim was released and the intent settled -- the
    # next tick claims freely, and the passive validation refuses the
    # reassigned source before anything is intended. Still no trigger.
    again = await renewal.tick("demo")
    assert [(g.outcome, g.cause, g.trigger_invoked) for g in again.grants] == [
        ("source_identity_changed", "alias_reassigned", False)
    ]
    assert trigger.calls == [] and store.write_calls == []
    assert [t for t, _, _ in _renewal_events(database)][5:] == [
        "credential_renewal.claimed",
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]


@pytest.mark.asyncio
async def test_inactive_seat_source_relogin_after_validation_before_invocation(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Packet 1 of 92bae938, required test 2, corrected by e522c4c1
    packet 1 (the inactive SEAT source, two connections, "interposing
    before snapshot verification" variant): after the passive
    validation and the intent, BEFORE the owner copies the source into
    its private snapshot, seat ``max-b`` (no live cell) is manually
    re-logged-in as another account on a second thread/connection --
    its store replaced, its artifact rewritten, and the operator's
    ``verify_alias`` on that connection REBINDS the seat alias
    (``verified_login``, a durable ``account_alias.bound`` row). The
    snapshot the owner then takes captures the reassigned grant; the
    fence re-reads the binding on its own connection first: origin
    ``alias_binding``; the intent is abandoned, the refusal typed, no
    native call, the other account's grant untouched, no mirror
    written."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir
    identities = switches.identities
    other_grant = _complete(
        OTHER_ACCOUNT_ACCESS, OTHER_ACCOUNT_REFRESH, expires_in=timedelta(hours=1)
    )
    binding_before = _latest_alias_binding(database, "seat", "max-b")
    assert binding_before is not None
    competing: dict[str, Any] = {}
    db_path = tmp_path / "state.db"

    def relogin_on_second_connection() -> None:
        other = Database.open(db_path)
        try:
            competing["journal_before"] = [t for t, _, _ in _renewal_events(other)]
            store.map[str(source_dir)] = dict(other_grant)
            store.artifacts.relogin(source_dir, RAW_UUID_OTHER, fresh=False)
            identities[str(source_dir)] = (UUID_OTHER, FP_OTHER)
            operator = FakeSwitches(other, store, registry, identities=identities)
            verified = asyncio.run(operator.verify_alias("seat", "max-b"))
            competing["verify"] = (verified.reason, verified.replay)
            competing["store"] = {k: dict(v) for k, v in store.map.items()}
        finally:
            other.close()

    trigger = FakeTrigger(store, {source_dir: "must-never-rotate-FAKE"})
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    original_create_snapshot = renewal._create_snapshot

    async def create_snapshot_after_relogin(source: Path, intent: Any) -> Any:
        thread = threading.Thread(target=relogin_on_second_connection)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()
        return await original_create_snapshot(source, intent)

    renewal._create_snapshot = (  # type: ignore[method-assign]
        create_snapshot_after_relogin
    )

    report = await renewal.tick("demo")

    assert competing["verify"] == ("verified_login", False)
    assert competing["journal_before"] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
    ]
    _assert_drift_refused_before_trigger(
        database,
        report,
        grant_id=_grant(registry, "max-b"),
        origin="alias_binding",
        seat_count=2,
        version_after_drift=_credential_version(OTHER_ACCOUNT_ACCESS),
    )
    intended = _renewal_payload(database, "credential_renewal.trigger_intended")
    assert intended["source_binding_sequence"] == binding_before.sequence
    rebound = _latest_alias_binding(database, "seat", "max-b")
    assert rebound is not None and rebound.sequence > binding_before.sequence
    assert rebound.payload["account_uuid_fingerprint"] == UUID_OTHER
    assert trigger.calls == [] and store.write_calls == [] and switches.calls == []
    _assert_known_stores_unchanged(store, competing["store"])
    assert store.map[str(source_dir)] == other_grant
    for alias in ("max-a", "max-d"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            OLD_ACCESS
        )
    # The renewal itself never verifies or binds anything.
    assert [t for t, _, _, _ in _events(database) if t == "account_alias.bound"] == [
        "account_alias.bound"
    ] * 3  # max-b, max-c seeded; the operator's rebinding
    _assert_no_capacity_rows(database)

    # Follow-on: the next tick claims freely and is refused at the
    # passive validation (the bound rows name account B, the store
    # verifiably holds another); still nothing triggered or written.
    again = await renewal.tick("demo")
    assert [(g.outcome, g.trigger_invoked) for g in again.grants] == [
        ("source_identity_changed", False)
    ]
    assert trigger.calls == [] and store.write_calls == []


def _assert_pre_launch_drift_refused(
    database: Database,
    report: RenewalReport,
    *,
    grant_id: str,
    origin: str,
    seat_count: int,
) -> None:
    """Sol correction 7d27115f packet 1 (required test 2, "equivalent
    inactive-seat source test"): a reassignment landing AFTER the
    owner's snapshot copy -- so the invocation fence itself found no
    drift and journaled the durable ``trigger_started`` -- is instead
    caught by the pre-launch identity re-check (the in-process backstop
    every trigger composition gets, and -- in the production
    composition -- the native supervisor's OWN re-read immediately
    before ``Popen``) BEFORE any native call: ``trigger_started`` is
    settled ``trigger_abandoned`` (cause ``source_drift_before_trigger``,
    naming the start) and the typed ``source_identity_changed`` refusal
    follows -- ZERO native calls, zero source mutation, zero mirror
    writes."""

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.origin, grant.trigger_invoked) == (
        "source_identity_changed",
        SOURCE_DRIFT_BEFORE_TRIGGER,
        origin,
        False,
    )
    assert grant.grant_id == grant_id
    assert [s.outcome for s in grant.seats] == ["source_identity_changed"] * seat_count
    events = _renewal_events(database)
    assert [(t, a) for t, a, _ in events] == [
        ("credential_renewal.claimed", grant_id),
        ("credential_renewal.trigger_intended", grant_id),
        ("credential_renewal.trigger_started", grant_id),
        ("credential_renewal.trigger_abandoned", grant_id),
        ("credential_renewal.source_identity_changed", grant_id),
        ("credential_renewal.released", grant_id),
    ]
    started_event_id = database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_started'"
    )
    abandoned = events[3][2]
    assert (abandoned["reconciled"], abandoned["cause"]) == (
        False,
        SOURCE_DRIFT_BEFORE_TRIGGER,
    )
    assert abandoned["started_event_id"] == started_event_id


@pytest.mark.asyncio
async def test_inactive_seat_source_reauthenticated_after_snapshot_creation(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Sol correction 7d27115f packet 1, required test 2 (the
    "equivalent inactive-seat source test", corrected from e522c4c1's
    original -- the SAME reassignment seam, "interposing AFTER snapshot
    creation"): the owner's private snapshot has already copied seat
    ``max-b``'s ORIGINAL grant when a second connection manually
    re-logs it into another account (the store replaced, the artifact
    rewritten -- no ``verify_alias`` yet, so the durable
    ``account_alias.bound`` row is untouched). The invocation fence's
    own snapshot-vs-intent comparison finds nothing wrong (it predates
    the relogin) and journals the durable ``trigger_started`` -- but the
    owner's pre-launch identity re-check, immediately before the native
    trigger would ever be called, re-reads the LIVE source fresh and
    finds it reassigned: the intent settles ``trigger_abandoned`` (cause
    ``source_drift_before_trigger``, origin ``credential``) and the
    typed ``source_identity_changed`` refusal follows -- the native
    trigger is NEVER invoked at all (the prior correction's stale-
    snapshot rotation of the reassigned account's grant can no longer
    happen), zero source mutation beyond the relogin itself, zero mirror
    writes."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir
    other_grant = _complete(
        OTHER_ACCOUNT_ACCESS, OTHER_ACCOUNT_REFRESH, expires_in=timedelta(hours=1)
    )
    binding_before = _latest_alias_binding(database, "seat", "max-b")
    assert binding_before is not None
    competing: dict[str, Any] = {}
    db_path = tmp_path / "state.db"

    def relogin_on_second_connection() -> None:
        other = Database.open(db_path)
        try:
            competing["journal_before"] = [t for t, _, _ in _renewal_events(other)]
            store.map[str(source_dir)] = dict(other_grant)
            store.artifacts.relogin(source_dir, RAW_UUID_OTHER, fresh=False)
        finally:
            other.close()

    trigger = FakeTrigger(store, {source_dir: "must-never-rotate-FAKE"})
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    original_create_snapshot = renewal._create_snapshot

    async def create_snapshot_then_relogin(source: Path, intent: Any) -> Any:
        snapshot = await original_create_snapshot(source, intent)
        # AFTER the snapshot already captured the ORIGINAL grant, and
        # BEFORE the invocation fence journals the durable
        # ``trigger_started`` from that snapshot -- exactly the seam the
        # fence's own snapshot-vs-intent comparison cannot see (it
        # predates the relogin); the pre-launch identity re-check, which
        # runs AFTER the fence returns, is what must close it.
        thread = threading.Thread(target=relogin_on_second_connection)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()
        return snapshot

    renewal._create_snapshot = (  # type: ignore[method-assign]
        create_snapshot_then_relogin
    )

    report = await renewal.tick("demo")

    assert competing["journal_before"] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
    ]
    _assert_pre_launch_drift_refused(
        database,
        report,
        grant_id=_grant(registry, "max-b"),
        origin="credential",
        seat_count=2,
    )
    # ZERO native calls -- the reassigned account's grant is never
    # touched, not even a snapshot copy of it is ever rotated.
    assert trigger.calls == []
    assert store.map[str(source_dir)] == other_grant
    for alias in ("max-a", "max-d"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            OLD_ACCESS
        )
    # No rebinding happened (no ``verify_alias`` ran): this drift is a
    # pure credential/artifact change, never an alias-binding one.
    unchanged_binding = _latest_alias_binding(database, "seat", "max-b")
    assert (
        unchanged_binding is not None
        and unchanged_binding.sequence == binding_before.sequence
    )
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    _assert_no_token_in_journal(database)

    # Follow-on: the next tick claims freely and is refused at the
    # passive validation; still nothing triggered or written.
    again = await renewal.tick("demo")
    assert [(g.outcome, g.trigger_invoked) for g in again.grants] == [
        ("source_identity_changed", False)
    ]
    assert trigger.calls == []


@pytest.mark.asyncio
async def test_login_artifact_drift_alone_before_invocation_is_refused(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1 of 92bae938: the third bound fact. Only the login
    artifact changes in the window (a re-login whose keychain write has
    not landed yet: the binding and the grant are as validated) --
    origin ``login_artifact``, the same typed refusal, zero native
    calls, zero writes."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir

    trigger = FakeTrigger(store, {source_dir: "must-never-rotate-FAKE"})
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    original_create_snapshot = renewal._create_snapshot

    async def create_snapshot_after_artifact_relogin(source: Path, intent: Any) -> Any:
        # Correction e522c4c1: interposing BEFORE the owner's own
        # snapshot copy -- only the LOGIN ARTIFACT changes (the binding
        # and the grant are exactly as validated), so the snapshot's
        # copy carries the new artifact but the same credential.
        store.artifacts.relogin(source, RAW_UUID_OTHER, fresh=False)
        return await original_create_snapshot(source, intent)

    renewal._create_snapshot = (  # type: ignore[method-assign]
        create_snapshot_after_artifact_relogin
    )
    store_before = {k: dict(v) for k, v in store.map.items()}

    report = await renewal.tick("demo")

    _assert_drift_refused_before_trigger(
        database,
        report,
        grant_id=_grant(registry, "max-b"),
        origin="login_artifact",
        seat_count=2,
        version_after_drift=_credential_version(OLD_ACCESS),
    )
    assert trigger.calls == [] and store.write_calls == [] and switches.calls == []
    _assert_known_stores_unchanged(store, store_before)
    assert _alias_binding_uuid(database, "seat", "max-b") == UUID_B


@pytest.mark.asyncio
async def test_production_canonical_source_reauthenticated_after_validation(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Sol correction 7d27115f packet 1, required test 1 (the
    canonical-source production-path test, corrected from e522c4c1's
    original -- the SAME reassignment seam, "interposing AFTER snapshot
    creation") through the PRODUCTION composition (``build_credential_
    renewal`` over the real ``AccountSwitch``, the real
    ``ProfileFetchedAtEvidence`` over a real ``.claude.json``): the
    canonical source is reauthenticated to another account in the exact
    window AFTER the owner's own credential snapshot has already copied
    the ORIGINAL grant (its keychain item replaced, its login artifact
    rewritten). The invocation fence's own snapshot-vs-intent comparison
    finds nothing wrong (it predates the reauthentication) and journals
    the durable ``trigger_started`` -- but the owner's pre-launch
    identity re-check, immediately before the native trigger would ever
    be called, re-reads the LIVE canonical store fresh and finds it
    reassigned: ``trigger_abandoned`` (cause ``source_drift_before_
    trigger``, origin ``credential``), then the typed
    ``source_identity_changed`` refusal -- the native trigger is NEVER
    invoked (zero native calls target the reassigned account, not even
    a snapshot copy of it is ever rotated), NO mirror write, the other
    account's grant exactly as the login left it, the canonical binding
    untouched."""

    from tests.test_account_switch import _write_login_artifact

    world = await _production_canonical_world(database, registry, tmp_path)
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, a_dir = world["seat_dir"], world["canonical_dir"]
    other_grant = {
        "accessToken": OTHER_ACCOUNT_ACCESS,
        "refreshToken": OTHER_ACCOUNT_REFRESH,
        "expiresAt": _ms(world["renewal"]._now() + timedelta(hours=1)),
    }
    journal_at_snapshot: list[str] = []
    original_create_snapshot = renewal._create_snapshot

    async def create_snapshot_then_reauth(source: Path, intent: Any) -> Any:
        snapshot = await original_create_snapshot(source, intent)
        # AFTER the snapshot already captured the ORIGINAL grant, and
        # BEFORE the invocation fence journals the durable
        # ``trigger_started`` from that snapshot: a competing
        # reauthentication (observed on a second connection -- this
        # itself runs synchronously, off-thread is unnecessary since
        # nothing here blocks the owner).
        other = Database.open(tmp_path / "state.db")
        try:
            journal_at_snapshot.extend(t for t, _, _ in _renewal_events(other))
        finally:
            other.close()
        store._stores[str(a_dir)] = dict(other_grant)
        _write_login_artifact(a_dir, "reassigned-account-uuid-FAKE")
        return snapshot

    renewal._create_snapshot = (  # type: ignore[method-assign]
        create_snapshot_then_reauth
    )
    seat_before = store.read(seat_dir)
    writes_before = len(store.write_calls)
    binding_before = _latest_alias_binding(database, "canonical", "a")
    assert binding_before is not None

    report = await renewal.tick("demo")

    assert journal_at_snapshot == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
    ]
    _assert_pre_launch_drift_refused(
        database,
        report,
        grant_id=_grant_id("canonical", "a", a_dir),
        origin="credential",
        seat_count=1,
    )
    grant = report.grants[0]
    assert (grant.destination_kind, grant.destination_alias) == ("canonical", "a")
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "source_identity_changed")
    ]
    # ZERO native calls -- the reassigned account's grant is never
    # touched, not even a snapshot copy of it is ever rotated.
    assert native.calls == [] and native.rotations == []
    assert store.write_calls[writes_before:] == []
    assert store.read(a_dir) == other_grant
    assert store.read(seat_dir) == seat_before
    latest = _latest_alias_binding(database, "canonical", "a")
    assert latest is not None and latest.sequence == binding_before.sequence
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    _assert_no_production_token_in_journal(database)
    rows = database.execute("SELECT payload_json FROM events").fetchall()
    text = "\n".join(str(row["payload_json"]) for row in rows)
    assert OTHER_ACCOUNT_ACCESS not in text and OTHER_ACCOUNT_REFRESH not in text


# --------------------------------------------------------------------------
# Packet 4: one durable grant identity (the source store), ownership
# fencing before every external effect, lease renewal, TTL takeover.
# --------------------------------------------------------------------------


def test_owner_blocked_before_the_trigger_loses_to_a_takeover_and_never_triggers(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 4, required test 1: owner A (its own thread and
    connection) holds the claim and is BLOCKED on a barrier before its
    trigger; the lease expires; owner B (a second connection) takes the
    claim over at the old TTL, triggers, mirrors and completes. A is
    released only afterwards: its ownership fence finds the claim no
    longer its own and A never invokes its trigger. Exactly ONE trigger
    executes; every seat is mirrored exactly once."""

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    a_blocked = threading.Event()
    b_done = threading.Event()
    source_dir = str(registry.get("max-b").config_dir)

    def block_a(config_dir: str, nth: int) -> None:
        # A's first read of the source: after its claim, before its
        # re-proof and trigger.
        if config_dir == source_dir and nth == 1:
            a_blocked.set()
            assert b_done.wait(timeout=30)

    try:
        store, _, seeded = _standard_world(seeding, registry, on_read=block_a)
    finally:
        seeding.close()
    identities = seeded.identities
    clock = {"now": NOW}
    trigger_a = FakeTrigger(store, {registry.get("max-b").config_dir: "never-FAKE"})
    reports_a: list[RenewalReport] = []
    switches_a_calls: list[str] = []

    def run_a() -> None:
        db_a = Database.open(db_path)
        try:
            switches_a = FakeSwitches(db_a, store, registry, identities=identities)
            owner_a = _make(
                db_a,
                registry,
                store=store,
                trigger=trigger_a,
                switches=switches_a,
                now=lambda: clock["now"],
                owner_session="owner-a",
            )
            reports_a.append(asyncio.run(owner_a.tick("demo")))
            switches_a_calls.extend(switches_a.calls)
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    assert a_blocked.wait(timeout=30)
    clock["now"] = NOW + timedelta(seconds=601)
    db_b = Database.open(db_path)
    try:
        trigger_b = FakeTrigger(store, {registry.get("max-b").config_dir: NEW_ACCESS})
        switches_b = FakeSwitches(db_b, store, registry, identities=identities)
        owner_b = _make(
            db_b,
            registry,
            store=store,
            trigger=trigger_b,
            switches=switches_b,
            now=lambda: clock["now"],
            owner_session="owner-b",
        )
        report_b = asyncio.run(owner_b.tick("demo"))
        b_done.set()
        thread.join(timeout=30)
        assert not thread.is_alive()

        assert [g.outcome for g in report_b.grants] == ["completed"]
        assert report_b.grants[0].trigger_invoked is True
        _assert_triggered_snapshots_not_source(trigger_b, source_dir)
        assert trigger_a.calls == []
        assert [g.outcome for g in reports_a[0].grants] == ["claim_lost"]
        assert reports_a[0].grants[0].trigger_invoked is False
        assert switches_a_calls == []
        assert switches_b.calls == ["switch-a", "switch-d"]
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(db_b)
        ] == [
            ("credential_renewal.claimed", "owner-a"),
            ("credential_renewal.takeover", "owner-b"),
            ("credential_renewal.trigger_intended", "owner-b"),
            ("credential_renewal.trigger_started", "owner-b"),
            ("credential_renewal.trigger_landed", "owner-b"),
            ("credential_renewal.completed", None),
            ("credential_renewal.released", None),
        ]
        assert [
            a for t, _, a, _ in _events(db_b) if t == "account_switch.mirror_refreshed"
        ] == ["switch-a", "switch-d"]
        for alias in ("max-a", "max-d"):
            assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
                NEW_ACCESS
            )
        _assert_no_token_in_journal(db_b)
    finally:
        db_b.close()


def test_owner_paused_after_its_last_fence_never_invokes_after_a_takeover(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 4 of b1781394, required test 1: owner A (its own thread
    and connection) passes its LAST fence -- the transaction that
    journals ``trigger_intended`` -- and is PAUSED immediately before
    the invocation fence, i.e. before its subprocess runner is entered.
    The clock advances past the TTL and past A's intent deadline; owner
    B (a second connection) takes over, settles A's intent
    ``abandoned`` (the live source still holds the expected version),
    journals its own intent, runs the ONE trigger, mirrors and
    completes. A resumes: its invocation fence -- the last statement
    before the subprocess -- finds itself superseded and refuses
    ``claim_lost`` WITHOUT invoking. Exactly one trigger executed; the
    source and every mirrored seat converge on B's version."""

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    a_paused = threading.Event()
    b_done = threading.Event()
    source_dir = str(registry.get("max-b").config_dir)
    try:
        store, _, seeded = _standard_world(seeding, registry)
    finally:
        seeding.close()
    identities = seeded.identities
    clock = {"now": NOW}
    trigger_a = FakeTrigger(store, {registry.get("max-b").config_dir: "never-FAKE"})
    reports_a: list[RenewalReport] = []
    switches_a_calls: list[str] = []
    fence_calls: list[str] = []

    def run_a() -> None:
        db_a = Database.open(db_path)
        try:
            switches_a = FakeSwitches(db_a, store, registry, identities=identities)
            owner_a = _make(
                db_a,
                registry,
                store=store,
                trigger=trigger_a,
                switches=switches_a,
                now=lambda: clock["now"],
                owner_session="owner-a",
            )
            original_fence = owner_a._fence_invocation

            def paused_fence(
                aggregate_id: str, token: str, intent: Any, snapshot: Any
            ) -> Any:
                # After the intent's fence transaction, before the
                # invocation fence: the process is paused here.
                fence_calls.append("paused")
                a_paused.set()
                assert b_done.wait(timeout=30)
                started = original_fence(aggregate_id, token, intent, snapshot)
                fence_calls.append("passed")
                return started

            owner_a._fence_invocation = paused_fence  # type: ignore[method-assign]
            reports_a.append(asyncio.run(owner_a.tick("demo")))
            switches_a_calls.extend(switches_a.calls)
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    assert a_paused.wait(timeout=30)
    clock["now"] = NOW + timedelta(seconds=601)
    db_b = Database.open(db_path)
    try:
        # A's intent is durable and pending while A is paused.
        assert [t for t, _, _ in _renewal_events(db_b)] == [
            "credential_renewal.claimed",
            "credential_renewal.trigger_intended",
        ]
        trigger_b = FakeTrigger(store, {registry.get("max-b").config_dir: NEW_ACCESS})
        switches_b = FakeSwitches(db_b, store, registry, identities=identities)
        owner_b = _make(
            db_b,
            registry,
            store=store,
            trigger=trigger_b,
            switches=switches_b,
            now=lambda: clock["now"],
            owner_session="owner-b",
        )
        report_b = asyncio.run(owner_b.tick("demo"))
        b_done.set()
        thread.join(timeout=30)
        assert not thread.is_alive()

        assert [(g.outcome, g.trigger_invoked) for g in report_b.grants] == [
            ("completed", True)
        ]
        _assert_triggered_snapshots_not_source(trigger_b, source_dir)
        assert trigger_a.calls == []  # A never invoked
        assert fence_calls == ["paused"]  # the fence raised: never "passed"
        assert [(g.outcome, g.trigger_invoked) for g in reports_a[0].grants] == [
            ("claim_lost", False)
        ]
        assert switches_a_calls == []
        assert switches_b.calls == ["switch-a", "switch-d"]
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(db_b)
        ] == [
            ("credential_renewal.claimed", "owner-a"),
            ("credential_renewal.trigger_intended", "owner-a"),
            ("credential_renewal.takeover", "owner-b"),
            ("credential_renewal.trigger_abandoned", "owner-b"),
            ("credential_renewal.trigger_intended", "owner-b"),
            ("credential_renewal.trigger_started", "owner-b"),
            ("credential_renewal.trigger_landed", "owner-b"),
            ("credential_renewal.completed", None),
            ("credential_renewal.released", None),
        ]
        effect = _trigger_effect(db_b)
        assert effect[1][1]["intent_event_id"] == db_b.scalar(
            "SELECT event_id FROM events WHERE event_type = "
            "'credential_renewal.trigger_intended' ORDER BY sequence LIMIT 1"
        )
        # A never passed its invocation fence: no start to settle.
        assert (
            effect[1][1]["reconciled"],
            effect[1][1]["cause"],
            effect[1][1]["started_event_id"],
        ) == (True, "predecessor_effect_absent", None)
        assert effect[4][1]["reconciled"] is False
        # Convergence on the single winning version (B's), everywhere.
        assert store.map[source_dir]["accessToken"] == NEW_ACCESS
        for alias in ("max-a", "max-d"):
            assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
                NEW_ACCESS
            )
        assert [
            a for t, _, a, _ in _events(db_b) if t == "account_switch.mirror_refreshed"
        ] == ["switch-a", "switch-d"]
        _assert_no_token_in_journal(db_b)
    finally:
        db_b.close()


@pytest.mark.asyncio
async def test_takeover_is_refused_while_a_trigger_intent_may_still_land(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4 of b1781394: the durable trigger effect state blocks a
    takeover on its OWN deadline, independently of the lease. A stalled
    owner's lease expired at ``NOW + 600 s`` but its journaled intent's
    ``invocation_deadline`` is ``NOW + 700 s``: at ``NOW + 650 s`` a
    contender is refused ``claim_held`` (cause ``trigger_pending``) with
    zero writes; at ``NOW + 701 s`` it takes over, settles the intent
    ``abandoned`` (the source still holds the expected version), journals
    its own intent and runs the one trigger."""

    store, trigger, switches = _standard_world(database, registry)
    grant_id = _grant(registry, "max-b")
    with database.transaction() as connection:
        for event_type, payload in (
            (
                "credential_renewal.claimed",
                {
                    "claim_token": "stalled-owner-token",
                    "expires_at": (NOW + timedelta(seconds=600)).isoformat(),
                    "owner": {"pid": 1, "host": "elsewhere", "session": "x"},
                },
            ),
            (
                "credential_renewal.trigger_intended",
                {
                    "claim_token": "stalled-owner-token",
                    "expected_source_version": _credential_version(OLD_ACCESS),
                    "invocation_deadline": (NOW + timedelta(seconds=700)).isoformat(),
                    "owner": {"pid": 1, "host": "elsewhere", "session": "x"},
                },
            ),
        ):
            EventStore(database).append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="credential_renewal",
                    aggregate_id=grant_id,
                    payload=payload,
                ),
            )
    before = _events(database)

    held = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=650), owner_session="owner-2",
    ).tick("demo")
    assert [(g.outcome, g.cause) for g in held.grants] == [
        ("claim_held", TRIGGER_PENDING)
    ]
    assert _events(database) == before and trigger.calls == []

    report = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=701), owner_session="owner-3",
    ).tick("demo")
    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("completed", True)
    ]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.takeover",
        "credential_renewal.trigger_abandoned",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
        "credential_renewal.trigger_landed",
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    abandoned = _renewal_payload(database, "credential_renewal.trigger_abandoned")
    assert abandoned["intent_claim_token"] == "stalled-owner-token"
    assert (abandoned["reconciled"], abandoned["cause"]) == (
        True,
        "predecessor_effect_absent",
    )
    _assert_no_token_in_journal(database)


# --------------------------------------------------------------------------
# Correction 92bae938 packet 2: the invocation START is durable; a
# takeover waits out a started invocation's window and reconciles from
# the live source; a late predecessor never writes.
# --------------------------------------------------------------------------

#: The started-window regime: lease TTL 200 s, effect budget 60 s (below
#: the TTL), intent margin 60 s -- so an intent journaled at NOW has its
#: deadline at NOW + 180 s, and a start fenced at NOW + 50 s has its
#: window end at NOW + 50 + 120 + 60 = NOW + 230 s, BEYOND the lease
#: (NOW + 200 s) and the intent deadline.
_WINDOW_BUDGETS: dict[str, float] = {
    "claim_ttl_seconds": 200.0,
    "effect_budget_seconds": 60.0,
    "trigger_intent_margin_seconds": 60.0,
}


def test_owner_paused_after_its_invocation_fence_holds_off_a_takeover(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2 of 92bae938, required test 1: owner A (its own thread
    and connection) calls the REAL ``_fence_invocation`` -- its final
    fence, which journals the durable ``trigger_started`` -- and is
    paused IMMEDIATELY after it returns, before ``trigger.refresh`` does
    anything (``BlockingTrigger``). The clock then advances beyond A's
    lease AND beyond its intent deadline (Sol's reproduction) but not
    beyond the start's invocation window: owner B (a second connection)
    attempts a takeover and is REFUSED ``claim_held`` with cause
    ``trigger_started``, zero writes -- a predecessor that passed its
    final fence can still resume into the external call, and the
    deadline passing proves nothing. A resumes and its ONE call rotates
    the source; on returning, A finds its lease gone at the settlement
    CAS and writes NOTHING (no settlement, no mirror). Once the window
    has elapsed B takes over, re-reads the live source, settles A's
    start ``landed`` on its behalf, never triggers, and mirrors every
    seat. Exactly one trigger executed (``both_triggered == 1``); the
    source and every mirrored seat converge on that single version."""

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    source_dir = str(registry.get("max-b").config_dir)
    try:
        store, _, seeded = _standard_world(seeding, registry)
    finally:
        seeding.close()
    identities = seeded.identities
    clock = {"now": NOW}
    trigger_a = BlockingTrigger(
        FakeTrigger(store, {registry.get("max-b").config_dir: NEW_ACCESS})
    )
    reports_a: list[RenewalReport] = []
    switches_a_calls: list[str] = []

    def run_a() -> None:
        db_a = Database.open(db_path)
        try:
            switches_a = FakeSwitches(db_a, store, registry, identities=identities)
            owner_a = _make(
                db_a, registry, store=store, trigger=trigger_a, switches=switches_a,
                now=lambda: clock["now"], owner_session="owner-a", **_WINDOW_BUDGETS,
            )
            original_fence = owner_a._fence_invocation

            def late_fence(
                aggregate_id: str, token: str, intent: Any, snapshot: Any
            ) -> Any:
                # A scheduling gap inside the margin before the REAL fence.
                clock["now"] = NOW + timedelta(seconds=50)
                return original_fence(aggregate_id, token, intent, snapshot)

            owner_a._fence_invocation = late_fence  # type: ignore[method-assign]
            reports_a.append(asyncio.run(owner_a.tick("demo")))
            switches_a_calls.extend(switches_a.calls)
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    assert trigger_a.entered.wait(timeout=30)  # paused right after the fence
    db_b = Database.open(db_path)
    try:
        # A's intent AND its durable start are journaled; nothing invoked.
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(db_b)
        ] == [
            ("credential_renewal.claimed", "owner-a"),
            ("credential_renewal.trigger_intended", "owner-a"),
            ("credential_renewal.trigger_started", "owner-a"),
        ]
        intended = _renewal_payload(db_b, "credential_renewal.trigger_intended")
        started = _renewal_payload(db_b, "credential_renewal.trigger_started")
        assert intended["invocation_deadline"] == (
            NOW + timedelta(seconds=180)
        ).isoformat()
        assert started == {
            "claim_token": intended["claim_token"],
            "intent_event_id": db_b.scalar(
                "SELECT event_id FROM events "
                "WHERE event_type = 'credential_renewal.trigger_intended'"
            ),
            "invocation_epoch": 1,
            "expected_source_version": _credential_version(OLD_ACCESS),
            "expected_source_grant_version": intended["expected_source_grant_version"],
            "source_account_uuid_fingerprint": UUID_B,
            "started_at": (NOW + timedelta(seconds=50)).isoformat(),
            "invocation_window_ends_at": (NOW + timedelta(seconds=230)).isoformat(),
            "trigger_timeout_seconds": 120.0,
            "snapshot_directory_fingerprint": started["snapshot_directory_fingerprint"],
            "snapshot_grant_version": intended["expected_source_grant_version"],
            "launch_evidence_expected": False,
            "owner": started["owner"],
        }
        assert trigger_a.calls == []
        journal_before = _events(db_b)

        # Beyond A's lease (200 s) and intent deadline (180 s), inside
        # the started window (230 s): B is refused, zero writes.
        clock["now"] = NOW + timedelta(seconds=201)
        trigger_b = FakeTrigger(store, {registry.get("max-b").config_dir: "never-FAKE"})
        switches_b = FakeSwitches(db_b, store, registry, identities=identities)
        owner_b = _make(
            db_b, registry, store=store, trigger=trigger_b, switches=switches_b,
            now=lambda: clock["now"], owner_session="owner-b", **_WINDOW_BUDGETS,
        )
        held = asyncio.run(owner_b.tick("demo"))
        assert [(g.outcome, g.cause, g.trigger_invoked) for g in held.grants] == [
            ("claim_held", TRIGGER_STARTED, False)
        ]
        assert _events(db_b) == journal_before
        assert trigger_b.calls == [] and switches_b.calls == []

        # A resumes into its ONE external call, then loses at the CAS.
        trigger_a.release.set()
        thread.join(timeout=30)
        assert not thread.is_alive()
        _assert_triggered_snapshots_not_source(trigger_a, source_dir)
        assert store.map[source_dir]["accessToken"] == NEW_ACCESS
        assert [(g.outcome, g.trigger_invoked) for g in reports_a[0].grants] == [
            ("claim_lost", True)
        ]
        assert switches_a_calls == []  # never a mirror from the late owner
        assert _events(db_b) == journal_before  # A journaled nothing more

        # The window has elapsed: B takes over, re-reads the live source
        # (advanced past the start's expected version) and settles A's
        # start ``landed`` on its behalf -- no second trigger.
        clock["now"] = NOW + timedelta(seconds=231)
        recovered = asyncio.run(owner_b.tick("demo"))
        assert [(g.outcome, g.trigger_invoked) for g in recovered.grants] == [
            ("completed", False)
        ]
        both_triggered = len(trigger_a.calls) + len(trigger_b.calls)
        assert both_triggered == 1
        assert switches_b.calls == ["switch-a", "switch-d"]
        assert [
            (t, p.get("owner", {}).get("session"))
            for t, _, p in _renewal_events(db_b)
        ] == [
            ("credential_renewal.claimed", "owner-a"),
            ("credential_renewal.trigger_intended", "owner-a"),
            ("credential_renewal.trigger_started", "owner-a"),
            ("credential_renewal.takeover", "owner-b"),
            ("credential_renewal.trigger_landed", "owner-b"),
            ("credential_renewal.completed", None),
            ("credential_renewal.released", None),
        ]
        landed = _renewal_payload(db_b, "credential_renewal.trigger_landed")
        assert (landed["reconciled"], landed["cause"]) == (
            True,
            "predecessor_effect_landed",
        )
        assert landed["intent_claim_token"] == intended["claim_token"]
        assert landed["started_event_id"] == db_b.scalar(
            "SELECT event_id FROM events "
            "WHERE event_type = 'credential_renewal.trigger_started'"
        )
        assert landed["invocation_epoch"] == 1
        assert landed["source_credential_version_after"] == _credential_version(
            NEW_ACCESS
        )
        # Convergence: the source and EVERY mirrored seat carry the one
        # winning version.
        assert store.map[source_dir]["accessToken"] == NEW_ACCESS
        for alias in ("max-a", "max-d"):
            assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
                NEW_ACCESS
            )
        assert [
            a for t, _, a, _ in _events(db_b) if t == "account_switch.mirror_refreshed"
        ] == ["switch-a", "switch-d"]
        _assert_no_token_in_journal(db_b)
    finally:
        trigger_a.release.set()
        db_b.close()


def test_owner_paused_past_invocation_window_end_never_spawns(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2 of 92bae938, second pass, required test 1
    (resume-after-window): owner A (its own thread and connection) calls
    the REAL ``_fence_invocation`` and is paused IMMEDIATELY after it
    returns, before ``trigger.refresh`` does anything (``BlockingTrigger``
    wrapping a clock-driven ``FakeTrigger``). The clock is then advanced
    past BOTH A's lease and the durable invocation window: owner B takes
    over, reconciles A's start as ``predecessor_start_abandoned`` (the
    source never moved) and runs its OWN trigger to completion. Only
    then is A released: the trigger's OWN re-check of the SAME absolute
    deadline (computed on A's own thread right after its fence returned)
    finds it long past and raises ``InvocationDeadlinePassed`` WITHOUT
    spawning -- A's report is ``claim_lost`` with
    ``trigger_invoked=False``, its fake trigger recorded zero calls.
    Exactly one trigger ever ran (``both_triggered == 1``); the source
    and every mirrored seat converge on B's version."""

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    source_dir = str(registry.get("max-b").config_dir)
    try:
        store, _, seeded = _standard_world(seeding, registry)
    finally:
        seeding.close()
    identities = seeded.identities
    clock = {"now": NOW}
    trigger_a = BlockingTrigger(
        FakeTrigger(
            store,
            {registry.get("max-b").config_dir: NEW_ACCESS},
            clock=clock,
        )
    )
    reports_a: list[RenewalReport] = []
    switches_a_calls: list[str] = []

    def run_a() -> None:
        db_a = Database.open(db_path)
        try:
            switches_a = FakeSwitches(db_a, store, registry, identities=identities)
            owner_a = _make(
                db_a, registry, store=store, trigger=trigger_a, switches=switches_a,
                now=lambda: clock["now"], owner_session="owner-a", **_WINDOW_BUDGETS,
            )
            reports_a.append(asyncio.run(owner_a.tick("demo")))
            switches_a_calls.extend(switches_a.calls)
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    try:
        assert trigger_a.entered.wait(timeout=30)  # paused right after the fence
        db_b = Database.open(db_path)
        try:
            started = _renewal_payload(db_b, "credential_renewal.trigger_started")
            assert started["invocation_epoch"] == 1
            assert started["invocation_window_ends_at"] == (
                NOW + timedelta(seconds=180)
            ).isoformat()
            assert trigger_a.calls == []

            # Past A's lease (200 s) AND the durable window (180 s):
            # B is admitted via takeover.
            clock["now"] = NOW + timedelta(seconds=201)
            trigger_b = FakeTrigger(
                store, {registry.get("max-b").config_dir: NEW_ACCESS}
            )
            switches_b = FakeSwitches(db_b, store, registry, identities=identities)
            owner_b = _make(
                db_b, registry, store=store, trigger=trigger_b, switches=switches_b,
                now=lambda: clock["now"], owner_session="owner-b", **_WINDOW_BUDGETS,
            )
            recovered = asyncio.run(owner_b.tick("demo"))
            assert [(g.outcome, g.trigger_invoked) for g in recovered.grants] == [
                ("completed", True)
            ]

            # Only now does A resume: its trigger re-checks the SAME
            # deadline on the (shared) clock and refuses to spawn.
            trigger_a.release.set()
            thread.join(timeout=30)
            assert not thread.is_alive()
            assert trigger_a.calls == []
            assert len(trigger_a.refused) == 1
            assert [(g.outcome, g.trigger_invoked) for g in reports_a[0].grants] == [
                ("claim_lost", False)
            ]
            assert switches_a_calls == []  # never a mirror from the late owner

            both_triggered = len(trigger_a.calls) + len(trigger_b.calls)
            assert both_triggered == 1
            assert switches_b.calls == ["switch-a", "switch-d"]
            assert [
                (t, p.get("owner", {}).get("session"))
                for t, _, p in _renewal_events(db_b)
            ] == [
                ("credential_renewal.claimed", "owner-a"),
                ("credential_renewal.trigger_intended", "owner-a"),
                ("credential_renewal.trigger_started", "owner-a"),
                ("credential_renewal.takeover", "owner-b"),
                ("credential_renewal.trigger_abandoned", "owner-b"),
                ("credential_renewal.trigger_intended", "owner-b"),
                ("credential_renewal.trigger_started", "owner-b"),
                ("credential_renewal.trigger_landed", "owner-b"),
                ("credential_renewal.completed", None),
                ("credential_renewal.released", None),
            ]
            abandoned = _renewal_payload(db_b, "credential_renewal.trigger_abandoned")
            assert (abandoned["reconciled"], abandoned["cause"]) == (
                True,
                "predecessor_start_abandoned",
            )
            assert abandoned["intent_claim_token"] == started["claim_token"]
            landed = _renewal_payload(db_b, "credential_renewal.trigger_landed")
            assert landed["invocation_epoch"] == 2
            assert landed["source_credential_version_after"] == _credential_version(
                NEW_ACCESS
            )
            # Convergence: the source and EVERY mirrored seat carry the
            # one winning version.
            assert store.map[source_dir]["accessToken"] == NEW_ACCESS
            for alias in ("max-a", "max-d"):
                assert store.map[str(registry.get(alias).config_dir)][
                    "accessToken"
                ] == NEW_ACCESS
            assert [
                a
                for t, _, a, _ in _events(db_b)
                if t == "account_switch.mirror_refreshed"
            ] == ["switch-a", "switch-d"]
            _assert_no_token_in_journal(db_b)
        finally:
            db_b.close()
    finally:
        trigger_a.release.set()
        thread.join(timeout=30)


def test_owner_killed_at_the_deadline_never_outlives_the_window(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2 of 92bae938, second pass, required test 2
    (partial-overlap): owner A's fence returns at ``started_at``; a
    scheduling gap of 100 s elapses before the trigger actually spawns
    (Sol's MAJOR 2: margin(60 s) < gap < budget+margin(180 s)). The
    runner honours the ABSOLUTE deadline (``started_at`` + trigger
    timeout = ``started_at`` + 120 s): the gap alone is not past it, so
    it spawns -- but bounds the child by the REMAINING time (20 s, not
    the full 120 s budget) and kills it there when the fake child's
    simulated runtime (45 s) would outlive that bound (``ProbeTimedOut``)
    -- well before the window itself would have ended (``started_at`` +
    180 s). A's own tick settles its failure honestly
    (``grant_refresh_failed``, cause ``probe_timed_out``) and releases;
    the source never moved. Owner B, ticking after the window, finds
    nothing pending to reconcile (A already settled its own failure) and
    runs ONE real trigger of its own -- the only effect that ever
    lands."""

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    source_dir = str(registry.get("max-b").config_dir)
    try:
        store, _, seeded = _standard_world(seeding, registry)
    finally:
        seeding.close()
    identities = seeded.identities
    clock = {"now": NOW}
    trigger_a = FakeTrigger(
        store,
        {registry.get("max-b").config_dir: NEW_ACCESS},
        clock=clock,
        runtime_seconds=45.0,
    )
    db_a = Database.open(db_path)
    try:
        switches_a = FakeSwitches(db_a, store, registry, identities=identities)
        owner_a = _make(
            db_a, registry, store=store, trigger=trigger_a, switches=switches_a,
            now=lambda: clock["now"], owner_session="owner-a", **_WINDOW_BUDGETS,
        )
        original_fence = owner_a._fence_invocation

        def gapped_fence(
            aggregate_id: str, token: str, intent: Any, snapshot: Any
        ) -> Any:
            started = original_fence(aggregate_id, token, intent, snapshot)
            # The scheduling gap AFTER the fence returns and BEFORE the
            # spawn: past the margin, still inside the window.
            clock["now"] = NOW + timedelta(seconds=100)
            return started

        owner_a._fence_invocation = gapped_fence  # type: ignore[method-assign]
        report_a = asyncio.run(owner_a.tick("demo"))
    finally:
        db_a.close()

    assert [(g.outcome, g.trigger_invoked, g.cause) for g in report_a.grants] == [
        ("grant_refresh_failed", True, "probe_timed_out")
    ]
    _assert_triggered_snapshots_not_source(trigger_a, source_dir)  # it DID spawn
    assert trigger_a.killed == [20.0]  # bounded by the REMAINING time, not the budget
    assert trigger_a.refused == []
    # Killed AT the deadline (started_at + 120 s) -- 60 s before the
    # window itself would have ended (started_at + 180 s).
    assert clock["now"] == NOW + timedelta(seconds=120)
    assert store.map[source_dir]["accessToken"] == OLD_ACCESS

    db_b = Database.open(db_path)
    try:
        assert [t for t, _, _ in _renewal_events(db_b)] == [
            "credential_renewal.claimed",
            "credential_renewal.trigger_intended",
            "credential_renewal.trigger_started",
            "credential_renewal.trigger_abandoned",
            "credential_renewal.grant_refresh_failed",
            "credential_renewal.released",
        ]
        abandoned = _renewal_payload(db_b, "credential_renewal.trigger_abandoned")
        assert (abandoned["reconciled"], abandoned["cause"]) == (
            False,
            "probe_timed_out",
        )

        # Well past the window (started_at + 180 s): B's post-window
        # re-read finds the source unmoved and runs its own trigger --
        # A already released, so this is a fresh claim, not a takeover.
        clock["now"] = NOW + timedelta(seconds=181)
        trigger_b = FakeTrigger(store, {registry.get("max-b").config_dir: NEW_ACCESS})
        switches_b = FakeSwitches(db_b, store, registry, identities=identities)
        owner_b = _make(
            db_b, registry, store=store, trigger=trigger_b, switches=switches_b,
            now=lambda: clock["now"], owner_session="owner-b", **_WINDOW_BUDGETS,
        )
        report_b = asyncio.run(owner_b.tick("demo"))

        assert [(g.outcome, g.trigger_invoked) for g in report_b.grants] == [
            ("completed", True)
        ]
        _assert_triggered_snapshots_not_source(trigger_b, source_dir)
        both_triggered = len(trigger_a.calls) + len(trigger_b.calls)
        assert both_triggered == 2  # A's spawn was KILLED; only B's LANDED
        landed_effects = [
            t
            for t, _, _ in _renewal_events(db_b)
            if t == "credential_renewal.trigger_landed"
        ]
        assert len(landed_effects) == 1  # exactly one landed effect, ever
        assert switches_b.calls == ["switch-a", "switch-d"]
        assert store.map[source_dir]["accessToken"] == NEW_ACCESS
        for alias in ("max-a", "max-d"):
            assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
                NEW_ACCESS
            )
        _assert_no_token_in_journal(db_b)
    finally:
        db_b.close()


@pytest.mark.asyncio
async def test_two_owner_production_trigger_paused_before_os_child_never_overlaps(
    tmp_path: Path, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction 7d27115f packet 2, required test 1 (real
    production ``SupervisedJsonCommand`` two-owner test, corrected from
    e522c4c1's original -- which used a fake ``BlockingJsonCommand`` and
    explicitly never reached the real ``native_supervisor``/
    ``SnapshotFenced`` boundary): owner A's trigger is a REAL
    ``ClaudePromptTurnRefreshTrigger`` composing a REAL
    ``SupervisedJsonCommand`` (no ``command=`` override) against a fake
    native ARGV (``sys.executable -c ...`` that would write a sentinel
    file if it ever ran). ``hermes_orchestrator.profiles.subprocess.run``
    is wrapped (test-only) to pause the instant it is about to launch
    the SUPERVISOR process -- i.e. AFTER ``SupervisedJsonCommand.
    run_json_until``'s own owner-marker check and its durable
    ``launch.json`` write, exactly the seam Sol's correction names.

    The clock then advances past the durable invocation window; owner B
    (its own connection, a plain fake native client -- its own effect is
    not this test's subject) takes over: ``_recover_predecessor_effect``
    finds A's ``launch.json`` (evidence a predecessor reached the
    launcher) and discards A's snapshot, then B runs its OWN turn and
    completes. A resumes into the REAL ``subprocess.run`` for the
    supervisor: the supervisor's OWN first action recreates the snapshot
    directory (writing its own ``supervisor.json``) but finds the
    owner-fence marker gone under its own lock (B already reclaimed it)
    and refuses (``SnapshotFenced``) -- A's fake native argv is NEVER
    spawned at all (proven by the sentinel file's continued absence). A
    settles ``claim_lost``, ``trigger_invoked=False``, zero native
    calls. Exactly one trigger effect lands; the source and every
    mirrored seat converge on B's version."""

    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        DEST_ACCOUNT_UUID,
        SEAT_ACCOUNT_UUID,
        FakeCredentialStore,
        _completed_switch,
        _dest_credential,
        _seat_credential,
        _write_login_artifact,
    )
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_cmux_surfaces import FakePort

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    seat_dir = registry.get("max-a").config_dir
    source_dir = registry.get("max-b").config_dir
    _write_login_artifact(seat_dir, SEAT_ACCOUNT_UUID)
    _write_login_artifact(source_dir, DEST_ACCOUNT_UUID)
    store = FakeCredentialStore(
        {seat_dir: _seat_credential(), source_dir: _dest_credential()}
    )
    await _completed_switch(seeding, registry, store)
    seeding.close()

    renewal_now = SWITCH_NOW + timedelta(hours=4)
    clock = {"now": renewal_now}
    native = FakeNativeClaude(
        store,
        identities={
            str(registry.get(alias).config_dir): identity
            for alias, identity in _ALIAS_IDENTITY.items()
        },
        rotate_to={str(source_dir): ROTATED_ACCESS},
        rotate_on="prompt_turn",
        now=lambda: clock["now"],
    )
    reports_a: list[RenewalReport] = []

    # The fake native ARGV owner A's real trigger would spawn -- through
    # a REAL supervisor -- if it ever got that far: it writes a sentinel
    # file, proof (by its continued absence) that it never ran.
    sentinel = tmp_path / "native-child-ran.sentinel"
    fake_native_argv = [
        sys.executable,
        "-c",
        f"import json; open({str(sentinel)!r}, 'w').write('ran'); "
        "print(json.dumps({'is_error': False}))",
    ]

    # Test-only: pauses THIS process (whichever thread reaches it) the
    # instant it is about to launch the SUPERVISOR -- i.e. AFTER
    # ``SupervisedJsonCommand.run_json_until``'s own marker check and its
    # durable ``launch.json`` write (both already happened by the time
    # ``subprocess.run`` is called), matching Sol's exact seam.
    real_subprocess_run = profiles_module.subprocess.run
    supervisor_entered = threading.Event()
    supervisor_release = threading.Event()

    def pausing_subprocess_run(
        argv: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and str(argv[1]) == str(NATIVE_SUPERVISOR_PATH):
            supervisor_entered.set()
            assert supervisor_release.wait(timeout=30)
        return real_subprocess_run(argv, *args, **kwargs)

    monkeypatch.setattr(profiles_module.subprocess, "run", pausing_subprocess_run)

    def run_a() -> None:
        # Opened and used entirely within THIS thread: sqlite3
        # connections are thread-affine.
        db_a = Database.open(db_path)
        try:
            owner_a = build_credential_renewal(
                db_a,
                registry=registry,
                port=FakePort(),
                base_env={},
                now=lambda: clock["now"],
                store=store,
                refresh_trigger="prompt_turn",
                claim_ttl_seconds=190.0,
            )
            assert isinstance(owner_a._trigger._command, SupervisedJsonCommand)
            owner_a._trigger.command_line = lambda: fake_native_argv  # type: ignore[method-assign]
            reports_a.append(asyncio.run(owner_a.tick("demo")))
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    # Paused right before the REAL supervisor process would start.
    assert supervisor_entered.wait(timeout=30)
    assert not sentinel.exists()

    # Beyond BOTH the durable invocation window (default trigger budgets:
    # timeout 120 s + margin 30 s = 150 s) AND the claim's own TTL
    # (190 s, above the switch's 180 s effect budget as the constructor
    # requires) -- a takeover needs both.
    clock["now"] = renewal_now + timedelta(seconds=200)
    db_b = Database.open(db_path)
    try:
        owner_b = build_credential_renewal(
            db_b,
            registry=registry,
            port=FakePort(),
            base_env={},
            now=lambda: clock["now"],
            command=native,
            store=store,
            refresh_trigger="prompt_turn",
            claim_ttl_seconds=190.0,
        )
        report_b = await owner_b.tick("demo")
    finally:
        db_b.close()

    assert [g.outcome for g in report_b.grants] == ["completed"]

    # A resumes into the REAL ``subprocess.run`` for the supervisor: it
    # recreates the snapshot directory (its own ``supervisor.json``) but
    # finds the owner-fence marker gone under its own lock -- B already
    # reclaimed it -- and refuses. A's fake native ARGV is NEVER spawned.
    supervisor_release.set()
    thread.join(timeout=30)
    assert not thread.is_alive()

    assert not sentinel.exists()  # zero native calls, proven
    assert [g.outcome for g in reports_a[0].grants] == ["claim_lost"]
    assert [g.trigger_invoked for g in reports_a[0].grants] == [False]
    # Convergence: exactly one trigger effect landed, and the source plus
    # every mirrored seat carry B's winning version.
    verify_db = Database.open(db_path)
    try:
        landed_effects = [
            t
            for t, _, _, _ in _events(verify_db)
            if t == "credential_renewal.trigger_landed"
        ]
    finally:
        verify_db.close()
    assert len(landed_effects) == 1
    assert store.read(source_dir)["accessToken"] == ROTATED_ACCESS
    assert store.read(seat_dir)["accessToken"] == ROTATED_ACCESS


@pytest.mark.asyncio
async def test_restart_from_a_started_invocation_that_never_landed_triggers_once(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 2 of 92bae938, required test 2 (source UNCHANGED branch):
    owner 1 dies right after its invocation fence returned -- the
    durable ``trigger_started`` is journaled, nothing was invoked, the
    source holds the expected version. Before the start's window ends a
    restarted owner is refused ``claim_held`` (cause ``trigger_started``)
    with zero writes; after it, the next owner takes over, re-reads the
    live source (unchanged), settles the start ``abandoned`` with the
    typed cause ``predecessor_start_abandoned`` (naming the start), and
    only then intends and starts its OWN invocation (epoch 2): exactly
    one trigger across the crash; source and every seat converge."""

    store, trigger, switches = _standard_world(database, registry)
    source_dir = str(registry.get("max-b").config_dir)
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=switches)
    original_fence = owner_1._fence_invocation

    def crash_after_the_fence(*args: Any, **live: Any) -> Any:
        original_fence(*args, **live)
        raise SimulatedCrash("died after the invocation fence, before the call")

    owner_1._fence_invocation = crash_after_the_fence  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")
    assert trigger.calls == []
    assert store.map[source_dir]["accessToken"] == OLD_ACCESS
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
    ]
    first_intent = _renewal_payload(database, "credential_renewal.trigger_intended")
    first_start = _renewal_payload(database, "credential_renewal.trigger_started")
    assert first_start["invocation_window_ends_at"] == (
        NOW + timedelta(seconds=150)
    ).isoformat()
    journal_before = _events(database)

    held = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=149), owner_session="owner-2",
    ).tick("demo")
    assert [(g.outcome, g.cause) for g in held.grants] == [
        ("claim_held", TRIGGER_STARTED)
    ]
    assert _events(database) == journal_before and trigger.calls == []

    owner_3 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-3",
    )
    report = await owner_3.tick("demo")

    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("completed", True)
    ]
    _assert_triggered_snapshots_not_source(
        trigger, source_dir
    )  # exactly one, by owner 3
    assert switches.calls == ["switch-a", "switch-d"]
    assert [
        (t, p.get("owner", {}).get("session"))
        for t, _, p in _renewal_events(database)
    ] == [
        ("credential_renewal.claimed", "owner-1"),
        ("credential_renewal.trigger_intended", "owner-1"),
        ("credential_renewal.trigger_started", "owner-1"),
        ("credential_renewal.takeover", "owner-3"),
        ("credential_renewal.trigger_abandoned", "owner-3"),
        ("credential_renewal.trigger_intended", "owner-3"),
        ("credential_renewal.trigger_started", "owner-3"),
        ("credential_renewal.trigger_landed", "owner-3"),
        ("credential_renewal.completed", None),
        ("credential_renewal.released", None),
    ]
    effect = _trigger_effect(database)
    abandoned = effect[2][1]
    assert (abandoned["reconciled"], abandoned["cause"]) == (
        True,
        "predecessor_start_abandoned",
    )
    assert abandoned["intent_claim_token"] == first_intent["claim_token"]
    assert abandoned["started_event_id"] == database.scalar(
        "SELECT event_id FROM events WHERE event_type = "
        "'credential_renewal.trigger_started' ORDER BY sequence LIMIT 1"
    )
    assert abandoned["invocation_epoch"] == 1
    assert abandoned["source_credential_version_after"] == _credential_version(
        OLD_ACCESS
    )
    second_start, landed = effect[4][1], effect[5][1]
    assert second_start["invocation_epoch"] == 2
    assert second_start["claim_token"] != first_start["claim_token"]
    assert (landed["reconciled"], landed["invocation_epoch"]) == (False, 2)
    assert landed["started_event_id"] == database.scalar(
        "SELECT event_id FROM events WHERE event_type = "
        "'credential_renewal.trigger_started' ORDER BY sequence DESC LIMIT 1"
    )
    for alias in ("max-a", "max-d", "max-b"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            NEW_ACCESS
        )
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_mixed_legacy_and_uuid_bound_rows_share_one_claim_and_one_trigger(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4, required test 2: seat ``max-a``'s ``bound`` row is a
    LEGACY one (``account_fingerprint`` only), seat ``max-d``'s a new
    one (``account_uuid_fingerprint``) -- both for source ``max-b``.
    They form ONE grant (the source store identity), one claim, one
    trigger, and both are proven against the same verified identity."""

    for switch_id, seat, cell, uuid_fp in (
        ("switch-a", "max-a", "cell-a", None),
        ("switch-d", "max-d", "cell-d", UUID_B),
    ):
        _seed_bound_switch(
            database,
            switch_id=switch_id,
            seat_alias=seat,
            destination_alias="max-b",
            cell_id=cell,
            fingerprint=FP_B,
            mirrored_access=OLD_ACCESS,
            uuid_fingerprint=uuid_fp,
        )
    _seed_alias_binding(
        database,
        kind="seat",
        alias="max-b",
        config_dir=registry.get("max-b").config_dir,
        uuid_fingerprint=UUID_B,
        account_fingerprint=FP_B,
    )
    source_dir = registry.get("max-b").config_dir
    store = FakeStore(
        {
            registry.get("max-a").config_dir: _mirror(
                OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            registry.get("max-d").config_dir: _mirror(
                OLD_ACCESS, expires_in=timedelta(hours=1)
            ),
            source_dir: _complete(
                OLD_ACCESS, DEST_REFRESH, expires_in=timedelta(hours=1)
            ),
        },
        artifacts={source_dir: RAW_UUID_B},
    )
    trigger = FakeTrigger(store, {source_dir: NEW_ACCESS})
    switches = FakeSwitches(database, store, registry)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert len(report.grants) == 1
    grant = report.grants[0]
    assert (grant.grant_id, grant.account_fingerprint, grant.outcome) == (
        _grant(registry, "max-b"),
        UUID_B,
        "completed",
    )
    assert [(s.seat_alias, s.account_fingerprint, s.outcome) for s in grant.seats] == [
        ("max-a", FP_B, "mirror_refreshed"),
        ("max-d", UUID_B, "mirror_refreshed"),
    ]
    _assert_triggered_snapshots_not_source(trigger, str(source_dir))
    assert switches.calls == ["switch-a", "switch-d"]
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    assert {a for _, a, _ in events} == {_grant(registry, "max-b")}
    assert events[0][2]["seat_aliases"] == ["max-a", "max-d"]
    assert _renewal_payload(database, "credential_renewal.completed")[
        "source_account_uuid_fingerprint"
    ] == UUID_B
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_crash_after_claim_before_trigger_recovers_with_one_trigger(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4, required test 3 (claim boundary): owner 1 dies right
    after its claim, before any trigger. The restarted owner takes the
    claim over at the TTL and performs exactly one trigger and one
    mirror per seat."""

    crashed: list[str] = []

    def crash_once(config_dir: str, _nth: int) -> None:
        if config_dir == str(registry.get("max-b").config_dir) and not crashed:
            crashed.append(config_dir)
            raise SimulatedCrash("died after the claim, before the trigger")

    store, trigger, switches = _standard_world(database, registry, on_read=crash_once)
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=switches)
    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")
    assert trigger.calls == [] and switches.calls == []
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed"
    ]

    owner_2 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-2",
    )
    report = await owner_2.tick("demo")

    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("completed", True)
    ]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    assert switches.calls == ["switch-a", "switch-d"]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.takeover",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    assert [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ] == ["switch-a", "switch-d"]


@pytest.mark.asyncio
async def test_crash_with_pending_trigger_intent_that_landed_converges_once(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4 of b1781394, required test 2 (LANDED) -- and correction
    92bae938 packet 2, required test 2 (source ADVANCED branch): the
    native run rotated the source and owner 1 dies before re-reading it
    -- its ``trigger_intended`` AND its durable ``trigger_started`` stay
    unsettled. Before the start's invocation window ends (and the TTL)
    a restarted owner is refused ``claim_held`` with cause
    ``trigger_started`` and writes nothing; afterwards the next owner
    takes over, re-reads the live source, settles the intent ``landed``
    ON THE PREDECESSOR'S BEHALF (the live version advanced past the
    intent's expected version; the row names the start), SKIPS its own
    trigger and mirrors every seat once: one refresh per grant, no
    duplicate, source and every seat on the single landed version."""

    crashed: list[int] = []
    source_dir = str(registry.get("max-b").config_dir)

    def crash_on_reread(config_dir: str, nth: int) -> None:
        # Source reads: 1 = ``before``; 2 = the in-process pre-launch
        # identity re-check (Sol correction 7d27115f packet 1, defense
        # in depth); 3 = the adoption CAS's fresh live-source read (the
        # ONE write happens right after this); 4 = the owner's
        # post-adoption confirmation re-read -- crash right before it,
        # after the write already landed.
        if config_dir == source_dir and nth == 4 and not crashed:
            crashed.append(nth)
            raise SimulatedCrash("died after the trigger, before the re-read")

    store, trigger, switches = _standard_world(
        database, registry, on_read=crash_on_reread
    )
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=switches)
    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")
    _assert_triggered_snapshots_not_source(trigger, source_dir)
    assert store.map[source_dir]["accessToken"] == NEW_ACCESS
    assert store.map[str(registry.get("max-a").config_dir)]["accessToken"] == OLD_ACCESS
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
    ]
    intended = _renewal_payload(database, "credential_renewal.trigger_intended")
    assert intended["invocation_deadline"] == (NOW + timedelta(seconds=150)).isoformat()
    started = _renewal_payload(database, "credential_renewal.trigger_started")
    assert started["invocation_window_ends_at"] == (
        NOW + timedelta(seconds=150)
    ).isoformat()
    journal_before = _events(database)

    held = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=149), owner_session="owner-2",
    ).tick("demo")
    assert [(g.outcome, g.cause) for g in held.grants] == [
        ("claim_held", TRIGGER_STARTED)
    ]
    assert _events(database) == journal_before
    _assert_triggered_snapshots_not_source(trigger, source_dir)

    owner_3 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-3",
    )
    report = await owner_3.tick("demo")

    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("completed", False)
    ]
    _assert_triggered_snapshots_not_source(trigger, source_dir)  # still exactly one
    assert switches.calls == ["switch-a", "switch-d"]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
        "credential_renewal.takeover",
        "credential_renewal.trigger_landed",
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    landed = _renewal_payload(database, "credential_renewal.trigger_landed")
    assert landed["intent_event_id"] == database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_intended'"
    )
    assert (landed["reconciled"], landed["cause"]) == (
        True,
        "predecessor_effect_landed",
    )
    assert landed["started_event_id"] == database.scalar(
        "SELECT event_id FROM events "
        "WHERE event_type = 'credential_renewal.trigger_started'"
    )
    assert landed["invocation_epoch"] == 1
    assert store.map[source_dir]["accessToken"] == NEW_ACCESS
    assert landed["intent_claim_token"] == intended["claim_token"]
    assert landed["claim_token"] == _renewal_payload(
        database, "credential_renewal.takeover"
    )["claim_token"]
    assert landed["expected_source_version"] == _credential_version(OLD_ACCESS)
    assert landed["source_credential_version_after"] == _credential_version(
        NEW_ACCESS
    )
    assert [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ] == ["switch-a", "switch-d"]
    for alias in ("max-a", "max-d"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            NEW_ACCESS
        )
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_crash_with_pending_trigger_intent_not_landed_converges_with_one_refresh(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4 of b1781394, required test 2 (NOT landed): owner 1 dies
    after journaling ``trigger_intended`` but before the invocation
    fence -- nothing was invoked, the intent stays unsettled. After its
    deadline the next owner takes over, settles it ``abandoned`` (the
    live version still equals the intent's expected version), journals
    its OWN intent, runs the one trigger, settles it ``landed`` and
    mirrors every seat: exactly one refresh across the crash."""

    store, trigger, switches = _standard_world(database, registry)
    source_dir = str(registry.get("max-b").config_dir)
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=switches)

    def crash_before_invocation(*_args: Any, **_live: Any) -> None:
        raise SimulatedCrash("died after the intent, before the invocation fence")

    owner_1._fence_invocation = crash_before_invocation  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")
    assert trigger.calls == []
    assert store.map[source_dir]["accessToken"] == OLD_ACCESS
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
    ]
    first_intent = _renewal_payload(database, "credential_renewal.trigger_intended")

    owner_2 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-2",
    )
    store.artifacts.clock = lambda: NOW + timedelta(seconds=601)
    report = await owner_2.tick("demo")

    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("completed", True)
    ]
    _assert_triggered_snapshots_not_source(
        trigger, source_dir
    )  # exactly one, by owner 2
    assert switches.calls == ["switch-a", "switch-d"]
    assert [
        (t, p.get("owner", {}).get("session"))
        for t, _, p in _renewal_events(database)
    ] == [
        ("credential_renewal.claimed", "owner-1"),
        ("credential_renewal.trigger_intended", "owner-1"),
        ("credential_renewal.takeover", "owner-2"),
        ("credential_renewal.trigger_abandoned", "owner-2"),
        ("credential_renewal.trigger_intended", "owner-2"),
        ("credential_renewal.trigger_started", "owner-2"),
        ("credential_renewal.trigger_landed", "owner-2"),
        ("credential_renewal.completed", None),
        ("credential_renewal.released", None),
    ]
    effect = _trigger_effect(database)
    assert [t for t, _ in effect] == [
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_abandoned",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
        "credential_renewal.trigger_landed",
    ]
    abandoned = effect[1][1]
    assert (abandoned["reconciled"], abandoned["cause"]) == (
        True,
        "predecessor_effect_absent",
    )
    assert abandoned["started_event_id"] is None  # never passed the fence
    assert abandoned["intent_claim_token"] == first_intent["claim_token"]
    assert abandoned["source_credential_version_after"] == _credential_version(
        OLD_ACCESS
    )
    landed = effect[4][1]
    assert landed["reconciled"] is False
    assert landed["intent_claim_token"] == landed["claim_token"]
    assert landed["intent_claim_token"] != first_intent["claim_token"]
    for alias in ("max-a", "max-d", "max-b"):
        assert store.map[str(registry.get(alias).config_dir)]["accessToken"] == (
            NEW_ACCESS
        )
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_crash_between_seat_mirrors_converges_with_one_receipt_per_seat(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4, required test 3 (per-seat mirror boundary): owner 1
    mirrored ``max-a`` and dies before ``max-d``. The next owner skips
    the trigger, finds ``max-a`` current (a zero-write replay) and
    mirrors ``max-d`` once: one receipt per seat, one refresh effect."""

    store, trigger, _ = _standard_world(database, registry)
    crashing = FakeSwitches(database, store, registry, crash_on=frozenset({"switch-d"}))
    owner_1 = _make(database, registry, store=store, trigger=trigger, switches=crashing)
    with pytest.raises(SimulatedCrash):
        await owner_1.tick("demo")
    assert crashing.calls == ["switch-a", "switch-d"]
    assert [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ] == ["switch-a"]

    switches = FakeSwitches(database, store, registry)
    owner_2 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-2",
    )
    report = await owner_2.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked) == ("completed", False)
    # ``max-a`` already carries the fresh mirror: not due, never touched
    # again; only ``max-d`` is mirrored by the recovering owner.
    assert [(s.seat_alias, s.outcome, s.replay) for s in grant.seats] == [
        ("max-d", "mirror_refreshed", False),
    ]
    assert [(s.seat_alias, s.outcome) for s in report.excluded] == [
        ("max-a", "not_due"),
        ("max-e", "complete_credential"),
    ]
    assert switches.calls == ["switch-d"]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    assert [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ] == ["switch-a", "switch-d"]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_lease_is_renewed_before_an_effect_that_would_outlive_it(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4: the trigger consumed most of the lease (450 of 600 s);
    the first mirror needs the 180 s effect budget but only
    150 s remain -- the fence renews the lease in the same transaction
    (``credential_renewal.renewed``, same token, ``expires_at`` =
    now + TTL) and the effects proceed under it; the completion CAS
    still recognises the renewed claim as this owner's."""

    clock = {"now": NOW}
    store, _, switches = _standard_world(database, registry)

    def slow_native(_config_dir: Path) -> None:
        clock["now"] = NOW + timedelta(seconds=450)

    trigger = FakeTrigger(
        store, {registry.get("max-b").config_dir: NEW_ACCESS}, on_refresh=slow_native
    )
    renewal = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: clock["now"],
    )

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.renewed",
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    token = events[0][2]["claim_token"]
    renewed = _renewal_payload(database, "credential_renewal.renewed")
    assert renewed == {
        "claim_token": token,
        "expires_at": (NOW + timedelta(seconds=450 + 600)).isoformat(),
        "previous_expires_at": (NOW + timedelta(seconds=600)).isoformat(),
        "needed_seconds": 180.0,
        "owner": renewed["owner"],
    }
    assert renewed["owner"]["session"] == "owner-1"
    assert _renewal_payload(database, "credential_renewal.completed")[
        "claim_token"
    ] == token
    assert switches.calls == ["switch-a", "switch-d"]


@pytest.mark.asyncio
async def test_takeover_honours_a_renewed_lease(
    database: Database, registry: ProfileRegistry
) -> None:
    """A contender reads the NEWEST ownership event: a lease renewed to
    ``NOW + 1050 s`` is still held at ``NOW + 601 s`` (``claim_held``,
    zero writes) and taken over only after the renewed expiry."""

    store, trigger, switches = _standard_world(database, registry)
    grant_id = _grant(registry, "max-b")
    with database.transaction() as connection:
        for event_type, expires in (
            ("credential_renewal.claimed", 600),
            ("credential_renewal.renewed", 1050),
        ):
            EventStore(database).append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="credential_renewal",
                    aggregate_id=grant_id,
                    payload={
                        "claim_token": "stalled-owner-token",
                        "expires_at": (NOW + timedelta(seconds=expires)).isoformat(),
                        "owner": {"pid": 1, "host": "elsewhere", "session": "x"},
                    },
                ),
            )
    before = _events(database)

    held = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=601), owner_session="owner-2",
    ).tick("demo")
    assert [g.outcome for g in held.grants] == ["claim_held"]
    assert _events(database) == before and trigger.calls == []

    report = await _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=1051), owner_session="owner-3",
    ).tick("demo")
    assert [g.outcome for g in report.grants] == ["completed"]
    takeover = next(
        p for t, _, p in _renewal_events(database) if t == "credential_renewal.takeover"
    )
    assert takeover["supersedes_token"] == "stalled-owner-token"
    assert takeover["supersedes_sequence"] == database.scalar(
        "SELECT sequence FROM events WHERE event_type = 'credential_renewal.renewed'"
    )


@pytest.mark.asyncio
async def test_expired_owner_never_continues_even_without_a_takeover(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4: the trigger stalled past the whole TTL and NOBODY has
    taken the claim over yet. The fence still refuses the expired owner
    (``claim_lost``): no mirror is written, nothing is journaled by the
    non-owner, the claim stays open for the next owner's takeover --
    which then finds the source fresh and mirrors without a trigger."""

    clock = {"now": NOW}
    store, _, switches = _standard_world(database, registry)

    def stall(_config_dir: Path) -> None:
        clock["now"] = NOW + timedelta(seconds=601)

    trigger = FakeTrigger(
        store, {registry.get("max-b").config_dir: NEW_ACCESS}, on_refresh=stall
    )
    owner_1 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: clock["now"],
    )

    report = await owner_1.tick("demo")

    assert [(g.outcome, g.trigger_invoked) for g in report.grants] == [
        ("claim_lost", True)
    ]
    assert [s.outcome for s in report.grants[0].seats] == ["claim_lost", "claim_lost"]
    assert switches.calls == [] and store.write_calls == []
    # The expired owner settles nothing: its intent (and its durable
    # start) is left for the next owner to settle (``landed`` -- the
    # rotation is in the store).
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
    ]

    owner_2 = _make(
        database, registry, store=store, trigger=trigger, switches=switches,
        now=lambda: NOW + timedelta(seconds=602), owner_session="owner-2",
    )
    recovered = await owner_2.tick("demo")
    assert [(g.outcome, g.trigger_invoked) for g in recovered.grants] == [
        ("completed", False)
    ]
    _assert_triggered_snapshots_not_source(
        trigger, str(registry.get("max-b").config_dir)
    )
    assert switches.calls == ["switch-a", "switch-d"]
    assert [t for t, _, _ in _renewal_events(database)][3:] == [
        "credential_renewal.takeover",
        "credential_renewal.trigger_landed",
        "credential_renewal.completed",
        "credential_renewal.released",
    ]


def test_effect_bounds_must_stay_below_the_claim_ttl(
    database: Database, registry: ProfileRegistry
) -> None:
    store, trigger, switches = _standard_world(database, registry)
    with pytest.raises(ValueError):
        _make(
            database, registry, store=store, trigger=trigger, switches=switches,
            claim_ttl_seconds=100.0, trigger_timeout_seconds=100.0,
        )
    with pytest.raises(ValueError):
        _make(
            database, registry, store=store, trigger=trigger, switches=switches,
            claim_ttl_seconds=100.0, trigger_timeout_seconds=10.0,
            effect_budget_seconds=120.0,
        )


# --------------------------------------------------------------------------
# Packet 5: the PRODUCTION composition -- ``build_credential_renewal``
# with the real ``AccountSwitch`` (verify_alias re-proof, refresh_mirror
# write path), the real trigger classes and the real re-read path; only
# the native ``claude`` process (one ``JsonCommand`` runner) and the
# keychain are stood in for. The trigger contract -- the native run
# advances BOTH the credential version and the expiry -- is what the
# fake process demonstrates for either trigger; a native run that does
# not rotate is the typed ``grant_refresh_failed`` with zero mirror writes.
# --------------------------------------------------------------------------

ROTATED_ACCESS = "dest-access-token-FAKE-rotated-0099"


class FakeNativeClaude:
    """The ONE native-process runner (``profiles.JsonCommand``) standing
    in for ``claude`` in the production composition. ``auth status
    --json`` answers from an identity map keyed by ``CLAUDE_CONFIG_DIR``
    and -- exactly as the native client does -- stamps that directory's
    login artifact (``oauthAccount.profileFetchedAt``). On the configured
    command family (``auth_status`` / ``prompt_turn`` / ``None``) it
    rotates the directory's stored credential when the access token is
    within the native refresh window: a new access token AND a later
    expiry, the refresh grant intact. Never a real process."""

    def __init__(
        self,
        store: Any,
        *,
        identities: Mapping[str, Any],
        rotate_to: Mapping[str, str],
        rotate_on: str | None,
        now: Callable[[], datetime],
        refresh_window: timedelta = timedelta(hours=3),
    ) -> None:
        self._store = store
        self._identities = dict(identities)
        self._rotate_to = dict(rotate_to)
        self._rotate_on = rotate_on
        self._now = now
        self._refresh_window = refresh_window
        self.calls: list[tuple[list[str], str]] = []
        self.environments: list[dict[str, str]] = []
        self.bounds: list[float | None] = []
        self.rotations: list[str] = []
        #: The index into ``calls`` of every call that rotated a store.
        self.rotation_calls: list[int] = []
        #: Runs right after a rotation under that directory (a test
        #: interposes a re-login landing inside the very turn window).
        self.on_rotate: Callable[[str], None] | None = None
        self._stamp_calls = 0
        # Correction e522c4c1 packet 1: the renewal's own trigger now
        # runs against a private CREDENTIAL SNAPSHOT directory, never
        # one of ``identities``'/``rotate_to``'s named directories. A
        # real native process does not care about the path either -- it
        # cares what identity/credential the store AT that path holds --
        # so identity and rotation are resolved the SAME way here: by
        # the account UUID the directory's login artifact currently
        # names, and by the access token currently stored there, built
        # once (at construction, before any rotation) from the SAME
        # named directories callers already pass.
        from tests.test_account_switch import _read_login_uuid

        self._identity_by_uuid: dict[str, Any] = {}
        for path_str, identity in self._identities.items():
            uuid = _read_login_uuid(Path(path_str))
            if uuid is not None:
                self._identity_by_uuid[uuid] = identity
        self._rotate_to_by_access: dict[str, str] = {}
        for path_str, new_access in self._rotate_to.items():
            current = store.read(Path(path_str))
            access = current.get("accessToken") if current else None
            if access is not None:
                self._rotate_to_by_access[str(access)] = new_access

    def _next_stamp_ms(self) -> float:
        """INFRA-388 correction 71a462c7 packet 1: a real native ``auth
        status``/``-p`` run rewrites the login artifact's
        ``profileFetchedAt`` from ITS OWN clock at the moment it runs --
        never the wall clock, which the composition's frozen ``now``
        will not agree with. Strictly increasing per call (never reused
        across probes, so a before/after pair always differs and never
        regresses), always a few seconds after this operation's own
        ``now()`` (never predates a probe that starts at ``now()``) and
        always well inside the 5-minute future-skew allowance."""

        self._stamp_calls += 1
        return self._now().timestamp() * 1000 + 1_000 + self._stamp_calls

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        from tests.test_account_switch import _read_login_uuid, _stamp_login_artifact

        config_dir = env["CLAUDE_CONFIG_DIR"]
        self.calls.append((list(command), config_dir))
        self.environments.append(dict(env))
        # Correction 92bae938: the per-run bound the trigger handed the
        # runner (``None`` for the identity probe, which passes none).
        self.bounds.append(timeout_seconds)
        if command[1:] == ["auth", "status", "--json"]:
            family = "auth_status"
        elif command[1:2] == ["-p"]:
            family = "prompt_turn"
        else:
            raise AssertionError(f"unexpected native command family {command[:2]!r}")
        identity = self._identities.get(config_dir)
        if identity is None:
            uuid = _read_login_uuid(Path(config_dir))
            if uuid is not None:
                identity = self._identity_by_uuid.get(uuid)
        if identity is None:
            return {"loggedIn": False, "configDirectory": config_dir}
        _stamp_login_artifact(Path(config_dir), self._next_stamp_ms())
        if family == self._rotate_on:
            self._maybe_rotate(config_dir)
        if family == "auth_status":
            return {
                "loggedIn": True,
                "authMethod": "claude.ai",
                "apiProvider": "firstParty",
                "subscriptionType": "max",
                "orgId": identity.org_id,
                "email": identity.email,
                "configDirectory": config_dir,
            }
        return {"type": "result", "subtype": "success", "is_error": False}

    def _maybe_rotate(self, config_dir: str) -> None:
        from hermes_orchestrator.account_switch import _expires_at_datetime

        current = self._store.read(Path(config_dir))
        if not current or not current.get("refreshToken"):
            return
        expires = _expires_at_datetime(current)
        if expires is None or expires - self._now() > self._refresh_window:
            return
        rotated = self._rotate_to.get(config_dir) or self._rotate_to_by_access.get(
            str(current.get("accessToken"))
        )
        if rotated is None:
            return
        self._store._stores[config_dir] = {
            **current,
            "accessToken": rotated,
            "expiresAt": _ms(self._now() + timedelta(hours=8)),
        }
        self.rotations.append(config_dir)
        self.rotation_calls.append(len(self.calls) - 1)
        if self.on_rotate is not None:
            self.on_rotate(config_dir)


def _assert_is_snapshot_directory(directory: str, source_dir: Path | str) -> None:
    """Correction e522c4c1 packet 1: every directory the renewal's OWN
    trigger runs a native command under is a private credential
    snapshot -- never ``source_dir`` (or any other named production
    directory) itself."""

    assert directory != str(source_dir), directory
    assert "credential_renewal" in directory and "snapshots" in directory, directory


def _native_trigger_call_directory(
    native: FakeNativeClaude, argv: list[str], source_dir: Path | str
) -> str:
    """The renewal owner's OWN native call -- always ``native.calls[0]``
    (proven elsewhere, ``mirrors.marks == [1]``: no mirror ever issues a
    native call before the owner's one trigger call) -- proven to match
    ``argv`` and to be a snapshot directory, never ``source_dir``.
    Matching by POSITION rather than by ``argv`` is required for the
    ``auth_status`` family, whose command text is identical to
    ``refresh_mirror``'s own pre-write identity probe."""

    assert native.calls, "expected at least one native call"
    command, directory = native.calls[0]
    assert command == argv, (command, argv)
    _assert_is_snapshot_directory(directory, source_dir)
    return directory


async def _production_world(
    database: Database,
    registry: ProfileRegistry,
    *,
    rotate_on: str | None,
    refresh_trigger: str | None = None,
    config_path: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A REAL completed switch (seat ``max-a`` -> seat-kind destination
    ``max-b``, driven through ``AccountSwitch.execute`` with the switch
    suite's doubles), then the production renewal composed over the
    same database and store, four hours later -- two hours left on the
    mirror and on the source's own credential."""

    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        DEST_ACCOUNT_UUID,
        SEAT_ACCOUNT_UUID,
        FakeCredentialStore,
        _completed_switch,
        _dest_credential,
        _seat_credential,
        _write_login_artifact,
    )
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_cmux_surfaces import FakePort

    seat_dir = registry.get("max-a").config_dir
    source_dir = registry.get("max-b").config_dir
    _write_login_artifact(seat_dir, SEAT_ACCOUNT_UUID)
    _write_login_artifact(source_dir, DEST_ACCOUNT_UUID)
    store = FakeCredentialStore(
        {seat_dir: _seat_credential(), source_dir: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    renewal_now = SWITCH_NOW + timedelta(hours=4)
    native = FakeNativeClaude(
        store,
        identities={
            str(registry.get(alias).config_dir): identity
            for alias, identity in _ALIAS_IDENTITY.items()
        },
        rotate_to={str(source_dir): ROTATED_ACCESS},
        rotate_on=rotate_on,
        now=lambda: renewal_now,
    )
    renewal = build_credential_renewal(
        database,
        registry=registry,
        port=FakePort(),
        base_env=dict(base_env) if base_env is not None else {},
        now=lambda: renewal_now,
        command=native,
        store=store,
        refresh_trigger=refresh_trigger,
        config_path=config_path,
    )
    return {
        "store": store,
        "native": native,
        "renewal": renewal,
        "switch_id": switch_id,
        "seat_dir": seat_dir,
        "source_dir": source_dir,
        "now": renewal_now,
        "switch_now": SWITCH_NOW,
    }


async def _seat_mirrors_seat_renewal_world(
    database: Database, registry: ProfileRegistry
) -> dict[str, Any]:
    """The switch suite's own sequential-switching layout (``max-a`` ->
    ``max-b`` -- ``AccountSwitch.execute``'s ``_first_switch_a_to_b`` --
    leaves ``max-a`` an access-only mirror of ``max-b``'s complete
    credential, with ``max-c`` seeded and ready for a SECOND switch),
    plus the production renewal composed over the SAME database and
    store, four hours later, whose one due grant is destination
    ``(seat, max-b)`` mirrored by ``max-a`` -- the exact shape a THIRD,
    concurrently-driven switch (``max-a`` -> ``max-c``) needs to hit
    rule 3's ``preserve`` call (source ``max-b``) against the SAME
    alias this renewal's own invocation fence covers."""

    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        _first_switch_a_to_b,
        _sequential_store,
        _write_login_artifact,
    )
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_cmux_surfaces import FakePort

    store = _sequential_store(registry)
    for alias, uuid in (
        ("max-a", "seat-account-uuid-FAKE"),
        ("max-b", "dest-account-uuid-FAKE"),
        ("max-c", "c-account-uuid-FAKE"),
    ):
        _write_login_artifact(registry.get(alias).config_dir, uuid)
    generation = await _first_switch_a_to_b(database, registry, store)
    source_dir = registry.get("max-b").config_dir
    renewal_now = SWITCH_NOW + timedelta(hours=4)
    native = FakeNativeClaude(
        store,
        identities={
            str(registry.get(alias).config_dir): identity
            for alias, identity in _ALIAS_IDENTITY.items()
        },
        rotate_to={str(source_dir): ROTATED_ACCESS},
        rotate_on="prompt_turn",
        now=lambda: renewal_now,
    )
    renewal = build_credential_renewal(
        database,
        registry=registry,
        port=FakePort(),
        base_env={},
        now=lambda: renewal_now,
        command=native,
        store=store,
    )
    return {
        "store": store,
        "native": native,
        "renewal": renewal,
        "generation": generation,
        "seat_dir": registry.get("max-a").config_dir,
        "source_dir": source_dir,
        "switch_now": SWITCH_NOW,
    }


def _assert_no_production_token_in_journal(database: Database) -> None:
    from tests.test_account_switch import DEST_REFRESH as SW_DEST_REFRESH
    from tests.test_account_switch import DEST_TOKEN, SEAT_REFRESH, SEAT_TOKEN

    rows = database.execute("SELECT payload_json FROM events").fetchall()
    text = "\n".join(str(row["payload_json"]) for row in rows)
    tokens = (ROTATED_ACCESS, DEST_TOKEN, SW_DEST_REFRESH, SEAT_TOKEN, SEAT_REFRESH)
    for token in tokens:
        assert token not in text


@pytest.mark.asyncio
async def test_production_composition_auth_status_trigger_renews_end_to_end(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5, required test 1 (``auth_status``): the composed owner
    validates the source passively (its login artifact against the
    bound row), runs the real :class:`ClaudeAuthStatusRefreshTrigger`
    (the fake native process rotates AND stamps the artifact on that
    family here -- the contract, not the live behaviour), re-reads the
    store (a new version AND a later expiry), proves the same account
    from the rewritten artifact and re-mirrors the seat through the
    real ``refresh_mirror`` -- one receipt, the seat's store now
    access-only on the rotated token. ``verify_alias`` is never run:
    no ``account_alias.bound`` row is ever written by the renewal."""

    from tests.test_account_switch import DEST_ACCOUNT_UUID, DEST_TOKEN

    world = await _production_world(
        database,
        registry,
        rotate_on="auth_status",
        refresh_trigger=REFRESH_TRIGGER_AUTH_STATUS,
    )
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    assert isinstance(renewal._trigger, ClaudeAuthStatusRefreshTrigger)
    writes_before = len(store.write_calls)
    capacity_rows_before = int(
        database.scalar("SELECT count(*) FROM profile_capacity_observations")
    )

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (
        grant.destination_kind,
        grant.destination_alias,
        grant.outcome,
        grant.trigger_invoked,
    ) == ("seat", "max-b", "completed", True)
    assert grant.grant_id == _grant(registry, "max-b")
    assert grant.source_version_before == _credential_version(DEST_TOKEN)
    assert grant.source_version_after == _credential_version(ROTATED_ACCESS)
    assert grant.source_expires_at_before == (
        world["switch_now"] + timedelta(hours=6)
    ).isoformat()
    assert grant.source_expires_at_after == (
        world["now"] + timedelta(hours=8)
    ).isoformat()
    assert [(s.switch_id, s.outcome, s.replay) for s in grant.seats] == [
        (world["switch_id"], "mirror_refreshed", False)
    ]
    # Correction e522c4c1 packet 1: the real trigger ran the native
    # command under a private SNAPSHOT of the source (never the source
    # directory itself); the native run rotated that snapshot exactly
    # once, and the rotation was then adopted back into the source under
    # its own compare-and-set; the runtime wrote the seat (access-only)
    # and never touched the source directly.
    snapshot_dir = _native_trigger_call_directory(
        native, ["claude", "auth", "status", "--json"], source_dir
    )
    assert native.rotations == [snapshot_dir]
    assert store.read(source_dir)["accessToken"] == ROTATED_ACCESS
    assert store.read(source_dir)["refreshToken"] == _dest_refresh()
    assert store.read(seat_dir)["accessToken"] == ROTATED_ACCESS
    assert "refreshToken" not in store.read(seat_dir)
    assert store.write_calls[writes_before:] == [
        (str(seat_dir), store.read(seat_dir))
    ]
    receipts = [
        a for t, _, a, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    assert receipts == [world["switch_id"]]
    assert [(t, a) for t, a, _ in _renewal_events(database)] == [
        ("credential_renewal.claimed", grant.grant_id),
        ("credential_renewal.trigger_intended", grant.grant_id),
        ("credential_renewal.trigger_started", grant.grant_id),
        ("credential_renewal.trigger_landed", grant.grant_id),
        ("credential_renewal.completed", grant.grant_id),
        ("credential_renewal.released", grant.grant_id),
    ]
    completed = _renewal_payload(database, "credential_renewal.completed")
    assert completed["source_account_uuid_fingerprint"] == _identity_fingerprint(
        DEST_ACCOUNT_UUID
    )
    # Packet 3 (b1781394): the renewal never runs ``verify_alias`` and
    # never binds an alias -- the seat alias stays unbound.
    assert _latest_alias_binding(database, "seat", "max-b") is None
    _assert_no_production_token_in_journal(database)
    # Login expiry is a credential fact: the renewal added no capacity row
    # (the switch's own seeded prerequisites are all that exist).
    assert int(
        database.scalar("SELECT count(*) FROM profile_capacity_observations")
    ) == capacity_rows_before

    # Replay: fresh mirror -> not due, zero writes.
    after = _events(database)
    replay = await renewal.tick("demo")
    assert replay.grants == ()
    assert [(s.seat_alias, s.outcome) for s in replay.excluded] == [
        ("max-a", "not_due")
    ]
    assert _events(database) == after


def _dest_refresh() -> str:
    from tests.test_account_switch import DEST_REFRESH as SW_DEST_REFRESH

    return SW_DEST_REFRESH


@pytest.mark.asyncio
async def test_production_trigger_that_does_not_rotate_is_grant_refresh_failed(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5, required test 3: the native process answers every
    command but never rotates the near-expiry credential. The real
    trigger + real re-read yield the typed ``grant_refresh_failed``
    (journaled, released, no exception class) and ZERO mirror writes:
    the seat still carries the old mirror, no receipt exists."""

    from tests.test_account_switch import DEST_TOKEN

    world = await _production_world(
        database,
        registry,
        rotate_on=None,
        refresh_trigger=REFRESH_TRIGGER_AUTH_STATUS,
    )
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    writes_before = len(store.write_calls)
    seat_before = store.read(seat_dir)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked, grant.error_class, grant.cause) == (
        "grant_refresh_failed",
        True,
        None,
        None,
    )
    assert grant.source_version_before == _credential_version(DEST_TOKEN)
    assert grant.source_version_after is None
    assert [s.outcome for s in grant.seats] == ["grant_refresh_failed"]
    _native_trigger_call_directory(
        native, ["claude", "auth", "status", "--json"], source_dir
    )
    assert native.rotations == []
    assert store.write_calls[writes_before:] == []
    assert store.read(seat_dir) == seat_before
    assert store.read(source_dir)["accessToken"] == DEST_TOKEN
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.grant_refresh_failed",
        "credential_renewal.released",
    ]
    # Exactly ONE native invocation was made by the owner (the trigger);
    # nothing ran before it and nothing after the typed refusal.
    assert len(native.calls) == 1
    _assert_no_production_token_in_journal(database)


class _RecordingMirrors:
    """Wraps the composed ``AccountSwitch`` so a test can record how
    many native calls the OWNER had issued when the first mirror began
    -- everything after that mark is ``refresh_mirror``'s own pre-write
    proof, never the renewal's."""

    def __init__(self, switches: Any, native: FakeNativeClaude) -> None:
        self._switches = switches
        self._native = native
        self.marks: list[int] = []

    async def refresh_mirror(self, switch_id: str) -> AccountSwitchOutcome:
        self.marks.append(len(self._native.calls))
        return await self._switches.refresh_mirror(switch_id)


@pytest.mark.asyncio
async def test_production_composition_prompt_turn_trigger_renews_end_to_end(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Packet 5 (``refresh_trigger: prompt_turn`` set explicitly through
    configuration): the composed owner runs one bounded ``claude -p``
    turn under the source directory through the same runner; the native
    process rotates ONLY on that turn (auth status never does), and the
    real re-read/re-proof/mirror path succeeds exactly as with the
    passive ``auth_status`` trigger configured. ``test_production_
    composition_default_trigger_is_prompt_turn`` below proves the SAME
    class is selected with no configuration at all."""

    config_path = tmp_path / "credential_renewal.yaml"
    config_path.write_text("refresh_trigger: prompt_turn\n", encoding="utf-8")
    world = await _production_world(
        database, registry, rotate_on="prompt_turn", config_path=config_path
    )
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    trigger = renewal._trigger
    assert isinstance(trigger, ClaudePromptTurnRefreshTrigger)
    mirrors = _RecordingMirrors(renewal._switches, native)
    renewal._switches = mirrors  # type: ignore[assignment]
    assert _latest_alias_binding(database, "seat", "max-b") is None

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked) == ("completed", True)
    assert grant.source_version_after == _credential_version(ROTATED_ACCESS)
    assert [s.outcome for s in grant.seats] == ["mirror_refreshed"]
    # Packet 3 (b1781394), required test 3: exactly ONE paid prompt turn
    # was issued by the owner before the first mirror began -- the
    # trigger's, the very first native call -- and that one turn is the
    # measured rotation (the fake rotates only on a prompt turn under a
    # near-expiry credential; the mirror's own later turns find it fresh).
    assert mirrors.marks == [1]
    assert native.calls[0][0] == trigger.command_line()
    _assert_is_snapshot_directory(native.calls[0][1], source_dir)
    assert native.rotation_calls == [0]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    landed = _renewal_payload(database, "credential_renewal.trigger_landed")
    assert landed["expected_source_version"] == grant.source_version_before
    assert landed["source_credential_version_after"] == grant.source_version_after
    # No verifier ran: the alias journal is untouched.
    assert _latest_alias_binding(database, "seat", "max-b") is None
    assert trigger.command_line() == [
        "claude",
        "-p",
        "Reply with exactly RENEWAL_OK and nothing else.",
        "--model",
        "haiku",
        "--max-turns",
        "1",
        "--output-format",
        "json",
        "--no-session-persistence",
    ]
    snapshot_dir = _native_trigger_call_directory(
        native, trigger.command_line(), source_dir
    )
    assert native.rotations == [snapshot_dir]
    assert store.read(seat_dir)["accessToken"] == ROTATED_ACCESS
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_production_composition_default_trigger_is_prompt_turn(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5 (live evidence 2026-09-19): with NEITHER an explicit
    ``refresh_trigger`` NOR a ``config_path`` file, the composed owner
    defaults to :class:`ClaudePromptTurnRefreshTrigger` -- the only
    DEMONSTRATED native trigger -- and renews end to end exactly like
    the explicit-config test above."""

    world = await _production_world(database, registry, rotate_on="prompt_turn")
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    trigger = renewal._trigger
    assert isinstance(trigger, ClaudePromptTurnRefreshTrigger)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked) == ("completed", True)
    assert grant.source_version_after == _credential_version(ROTATED_ACCESS)
    assert [s.outcome for s in grant.seats] == ["mirror_refreshed"]
    snapshot_dir = _native_trigger_call_directory(
        native, trigger.command_line(), source_dir
    )
    assert native.rotations == [snapshot_dir]
    assert store.read(seat_dir)["accessToken"] == ROTATED_ACCESS
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_production_post_refresh_identity_mismatch_writes_no_mirror(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3 (b1781394), required test 3 (second half): the one
    prompt turn rotated the source, but a re-login landed inside that
    very turn window and the artifact the turn rewrote names ANOTHER
    account. The post-refresh proof (from that artifact, no further
    turn) refuses ``source_identity_changed`` (cause
    ``changed_after_trigger``): no mirror write, no receipt, no second
    native invocation, the seat still on its old mirror."""

    from tests.test_account_switch import (
        DEST_TOKEN,
        _stamp_login_artifact,
        _write_login_artifact,
    )

    world = await _production_world(database, registry, rotate_on="prompt_turn")
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    trigger = renewal._trigger
    seat_before = store.read(seat_dir)
    writes_before = len(store.write_calls)

    def relogin_inside_the_turn(config_dir: str) -> None:
        # A real login writes the artifact WITH a fresh profile stamp.
        _write_login_artifact(Path(config_dir), "relogged-account-uuid-FAKE")
        _stamp_login_artifact(Path(config_dir), native._next_stamp_ms())

    native.on_rotate = relogin_inside_the_turn

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "source_identity_changed",
        "changed_after_trigger",
        True,
    )
    assert [s.outcome for s in grant.seats] == ["source_identity_changed"]
    assert len(native.calls) == 1
    snapshot_dir = _native_trigger_call_directory(
        native, trigger.command_line(), source_dir
    )
    assert native.rotations == [snapshot_dir]
    # Correction e522c4c1: the rotation landed on the SNAPSHOT (a real
    # effect the fake proves happened), but the post-turn proof over the
    # SNAPSHOT'S OWN artifact refused before adoption was ever attempted
    # -- the live source therefore never advanced past its ORIGINAL
    # credential.
    assert store.read(source_dir)["accessToken"] == DEST_TOKEN
    assert store.read(seat_dir) == seat_before
    assert store.write_calls[writes_before:] == []
    assert not [
        t for t, _, _, _ in _events(database) if t == "account_switch.mirror_refreshed"
    ]
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_production_inactive_seat_source_uuid_change_is_refused_with_zero_effect(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3 (b1781394), required test 2: the inactive SEAT source
    ``max-b`` was re-logged-in as another account before renewal (its
    login artifact names another UUID than the switch's ``bound`` row
    froze). The production composition refuses ``source_identity_changed``
    (cause ``login_changed``) with ZERO native invocations, zero
    rotations and zero mirror writes: the unrelated account is never
    mutated before refusal."""

    from tests.test_account_switch import _write_login_artifact

    world = await _production_world(database, registry, rotate_on="prompt_turn")
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    _write_login_artifact(source_dir, "relogged-account-uuid-FAKE")
    source_before = store.read(source_dir)
    seat_before = store.read(seat_dir)
    writes_before = len(store.write_calls)

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "source_identity_changed",
        "login_changed",
        False,
    )
    assert native.calls == [] and native.rotations == []
    assert store.write_calls[writes_before:] == []
    assert store.read(source_dir) == source_before
    assert store.read(seat_dir) == seat_before
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]
    assert _latest_alias_binding(database, "seat", "max-b") is None
    _assert_no_production_token_in_journal(database)


async def _production_canonical_world(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> dict[str, Any]:
    """The switch suite's canonical layout (canonical ``a``/``b``
    enrolled through the production ``verify_alias``), one REAL switch
    of seat ``max-a`` to canonical ``a`` driven through ``execute``,
    then the production renewal composed over the same database, store
    and account registry four hours later (two hours left on the mirror
    and on the canonical credential)."""

    from tests.test_account_switch import (
        CANON_A_IDENTITY,
        CANON_A_UUID,
        _switch_to_canonical,
    )
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_account_switch import _canonical_world as _switch_canonical_world
    from tests.test_cmux_surfaces import FakePort

    accounts, store, identity, generation = await _switch_canonical_world(
        tmp_path, database, registry
    )
    outcome = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="a",
        nonce="one",
    )
    assert outcome.ok is True and outcome.phase == "completed"
    a_dir = accounts.config_dir("canonical", "a")
    renewal_now = SWITCH_NOW + timedelta(hours=4)
    native = FakeNativeClaude(
        store,
        identities={str(a_dir): CANON_A_IDENTITY},
        rotate_to={str(a_dir): ROTATED_ACCESS},
        rotate_on="prompt_turn",
        now=lambda: renewal_now,
    )
    renewal = build_credential_renewal(
        database,
        registry=registry,
        port=FakePort(),
        base_env={},
        now=lambda: renewal_now,
        command=native,
        store=store,
        accounts=accounts,
    )
    return {
        "store": store,
        "native": native,
        "renewal": renewal,
        "switch_id": outcome.switch_id,
        "seat_dir": registry.get("max-a").config_dir,
        "canonical_dir": a_dir,
        "canonical_uuid": CANON_A_UUID,
        "accounts": accounts,
    }


@pytest.mark.asyncio
async def test_production_canonical_alias_rebind_during_active_fence_is_refused(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Sol correction c7fe139d packet 1, required test (canonical
    production path): Sol's own reproduction, closed. The exact writer
    Sol's repro used -- ``account_switch._journal_alias_binding``,
    reached here through a SECOND, independently connected production
    ``AccountSwitch`` -- attempts to rebind the CANONICAL alias this
    grant is being renewed against, landing in the window AFTER the
    owner's REAL ``_fence_invocation`` has journaled the durable
    ``trigger_started`` (the invocation fence is now ACTIVE) but BEFORE
    the native trigger has run. The rebind is refused the typed,
    zero-write ``renewal_in_progress`` -- no ``account_alias.bound`` row
    lands, no other event is written on that connection -- and the
    owner's own renewal, undisturbed, completes normally: exactly one
    native call, one rotation, one mirror write, converging on the
    single account the fence protected throughout."""

    world = await _production_canonical_world(database, registry, tmp_path)
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, a_dir = world["seat_dir"], world["canonical_dir"]
    db_path = tmp_path / "state.db"
    attempt: dict[str, Any] = {}
    original_fence_invocation = renewal._fence_invocation

    def fence_then_attempt_rebind(
        aggregate_id: str, token: str, intent: Any, snapshot: Any
    ) -> Any:
        started = original_fence_invocation(aggregate_id, token, intent, snapshot)
        # The fence transaction above has already committed: a durable
        # ``credential_invocation_fences`` row now covers exactly
        # ``(canonical, a)`` and its config-directory fingerprint. Sol's
        # own repro -- rebind the alias on a SECOND connection -- lands
        # HERE, strictly after the last fresh read the renewal took and
        # strictly before its native invocation.
        from tests.test_account_switch import FakeBarrier, _make_switch

        other_db = Database.open(db_path)
        try:
            events_before = len(_events(other_db))
            # ``_make_switch``'s default clock is the switch suite's own
            # fixed ``NOW`` (``SWITCH_NOW`` here) -- BEFORE the fence's
            # ``expires_at`` (derived from the renewal's own
            # ``renewal_now = SWITCH_NOW + 4h``), so the fence reads as
            # ACTIVE from this second connection's clock exactly as it
            # does from the owner's own, without this test needing to
            # touch real wall-clock time at all.
            switch_b = _make_switch(
                other_db,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                accounts=world.get("accounts"),
            )
            try:
                with other_db.transaction() as connection:
                    switch_b._journal_alias_binding(
                        connection,
                        kind="canonical",
                        alias="a",
                        account_uuid_fingerprint=_identity_fingerprint(
                            world.get("canonical_uuid", "")
                        ),
                        account_fingerprint="rebind-attempt-FAKE",
                        reason="operator_reassign",
                    )
                attempt["refused"] = False
            except AccountSwitchRefused as refused:
                attempt["refused"] = True
                attempt["reason"] = refused.reason
            attempt["new_events"] = len(_events(other_db)) - events_before
        finally:
            other_db.close()
        return started

    renewal._fence_invocation = fence_then_attempt_rebind  # type: ignore[method-assign]
    writes_before = len(store.write_calls)
    binding_before = _latest_alias_binding(database, "canonical", "a")
    assert binding_before is not None

    report = await renewal.tick("demo")

    # Sol's repro is refused, zero writes on that connection.
    assert attempt == {
        "refused": True,
        "reason": "renewal_in_progress",
        "new_events": 0,
    }
    latest = _latest_alias_binding(database, "canonical", "a")
    assert latest is not None and latest.sequence == binding_before.sequence

    # The owner's OWN renewal proceeds exactly as if nothing had
    # happened: exactly one ROTATION of the canonical grant, adopted,
    # one mirror write (a canonical-sourced mirror also re-proves the
    # destination natively before writing -- the switch's own pre-write
    # probe -- so ``native.calls`` alone is not "one call" here; the
    # invariant this test cares about is one rotation, one adoption).
    grant = report.grants[0]
    assert (grant.destination_kind, grant.destination_alias, grant.outcome) == (
        "canonical",
        "a",
        "completed",
    )
    assert len(native.rotations) == 1
    assert store.write_calls[writes_before:] == [(str(seat_dir), store.read(seat_dir))]
    assert store.read(a_dir)["accessToken"] == ROTATED_ACCESS
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "mirror_refreshed")
    ]
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_production_inactive_seat_alias_rebind_during_active_fence_is_refused(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Sol correction c7fe139d packet 1, required test (inactive-SEAT
    production path -- the canonical variant above is
    ``test_production_canonical_alias_rebind_during_active_fence_is_
    refused``). The exact writer Sol's repro used --
    ``account_switch._journal_alias_binding`` -- reached through a
    SECOND, independently connected production ``AccountSwitch``,
    attempts to rebind the INACTIVE SEAT alias (``max-b``) this grant's
    source is, landing strictly AFTER the owner's REAL
    ``_fence_invocation`` has journaled the durable ``trigger_started``
    (the invocation fence is now ACTIVE over ``(seat, max-b)``) and
    strictly BEFORE the native trigger runs. The rebind is refused the
    typed, zero-write ``renewal_in_progress`` -- no ``account_alias.
    bound`` row lands -- and the owner's own renewal, undisturbed,
    completes normally."""

    db_path = tmp_path / "state.db"
    world = await _production_world(database, registry, rotate_on="prompt_turn")
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    attempt: dict[str, Any] = {}
    original_fence_invocation = renewal._fence_invocation

    def fence_then_attempt_rebind(
        aggregate_id: str, token: str, intent: Any, snapshot: Any
    ) -> Any:
        started = original_fence_invocation(aggregate_id, token, intent, snapshot)
        # The fence transaction above has already committed: a durable
        # ``credential_invocation_fences`` row now covers exactly
        # ``(seat, max-b)`` and its config-directory fingerprint. Sol's
        # own repro -- append an ``account_alias.bound`` row for this
        # exact alias on a SECOND connection -- lands HERE.
        from tests.test_account_switch import FakeBarrier, _make_switch

        other_db = Database.open(db_path)
        try:
            events_before = len(_events(other_db))
            switch_b = _make_switch(
                other_db,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
            )
            try:
                with other_db.transaction() as connection:
                    switch_b._journal_alias_binding(
                        connection,
                        kind="seat",
                        alias="max-b",
                        account_uuid_fingerprint=_identity_fingerprint(
                            "reassigned-account-uuid-FAKE"
                        ),
                        account_fingerprint="rebind-attempt-FAKE",
                        reason="manual_login",
                        previous_account_uuid_fingerprint=None,
                    )
                attempt["refused"] = False
            except AccountSwitchRefused as refused:
                attempt["refused"] = True
                attempt["reason"] = refused.reason
            attempt["new_events"] = len(_events(other_db)) - events_before
        finally:
            other_db.close()
        return started

    renewal._fence_invocation = fence_then_attempt_rebind  # type: ignore[method-assign]
    writes_before = len(store.write_calls)
    # ``max-b`` is a legacy, never-bound source here (this production
    # world never runs ``verify_alias``/a switch INTO ``max-b`` itself --
    # the same "legacy row" shape ``test_production_inactive_seat_
    # source_uuid_change_is_refused_with_zero_effect`` relies on): Sol's
    # repro is the FIRST ``account_alias.bound`` attempt for this alias,
    # not a rebind -- still the exact writer, still refused.
    assert _latest_alias_binding(database, "seat", "max-b") is None

    report = await renewal.tick("demo")

    # Sol's repro is refused, zero writes on that connection: no binding
    # was ever created for this alias.
    assert attempt == {
        "refused": True,
        "reason": "renewal_in_progress",
        "new_events": 0,
    }
    assert _latest_alias_binding(database, "seat", "max-b") is None

    # The owner's OWN renewal proceeds exactly as if nothing had
    # happened: exactly one ROTATION, adopted, one mirror write (the
    # seat's own mirror-refresh pre-write proof also re-verifies the
    # destination natively, so ``native.calls`` alone is not "one call"
    # here -- the invariant this test cares about is one rotation).
    grant = report.grants[0]
    assert (grant.destination_kind, grant.destination_alias, grant.outcome) == (
        "seat",
        "max-b",
        "completed",
    )
    assert len(native.rotations) == 1
    assert store.write_calls[writes_before:] == [(str(seat_dir), store.read(seat_dir))]
    assert store.read(source_dir)["accessToken"] == ROTATED_ACCESS
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "mirror_refreshed")
    ]
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_preserve_seat_credential_rule3_serializes_against_a_concurrent_renewal_fence(  # noqa: E501
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """An independent reviewer's own deferred finding on Sol correction
    c7fe139d packet 2, closed: rule 3's ``preserve`` call site in
    ``AccountSwitch._preserve_seat_credential`` (backing up seat
    ``max-a``'s mirrored source -- ``max-b``'s complete credential --
    before a SECOND, concurrently-driven switch, ``max-a`` -> ``max-c``,
    adopts a new account) and a REAL ``CredentialRenewal.tick`` needing
    the SAME ``(seat, max-b)`` invocation fence now share one serialized
    section instead of racing through separate, briefly-open
    transactions. ``preserve`` is blocked inside a credential-store fake
    until released; the renewal's own ``tick`` -- called only once the
    switch is confirmed mid-``preserve`` -- is proven to have been
    genuinely stuck on SQLite's own write lock (real elapsed time for
    ``_claim``, the renewal's own first ``BEGIN IMMEDIATE`` for this
    grant, never merely a lucky ordering) until the switch's transaction
    commits; only THEN does the renewal's own fence insertion
    (``_fence_invocation``) run, never observed interleaved with the
    switch's check-then-``preserve``, and the vault entry ``preserve``
    captured is exactly ``max-b``'s live credential from BEFORE either
    side ran, never contaminated by the renewal's own concurrently-
    driven rotation of that same store."""

    from tests.test_account_switch import (
        DEST_IDENTITY,
        SESSION_ID,
        _identity_after_first_switch,
        _make_switch,
        _succeeding_barrier,
    )

    db_path = tmp_path / "state.db"
    world = await _seat_mirrors_seat_renewal_world(database, registry)
    store, native, renewal = world["store"], world["native"], world["renewal"]
    generation, source_dir = world["generation"], world["source_dir"]
    pre_race_source_credential = store.read(source_dir)

    order: list[str] = []
    entered_preserve = threading.Event()
    release_preserve = threading.Event()
    original_preserve = store.preserve

    def blocking_preserve(config_dir: Path, account_key: str) -> None:
        # Only the SWITCH's own rule-3 backup blocks -- the renewal's
        # OWN internal snapshot/adopt preserve calls (``_create_
        # snapshot``/``_finish_trigger``) also target this exact
        # ``config_dir`` but always key their vault entry
        # ``renewal-snapshot-``/``renewal-adopt-<intent_event_id>``,
        # never a bare account fingerprint -- blocking those too would
        # deadlock the renewal against itself.
        if str(config_dir) == str(source_dir) and not account_key.startswith(
            "renewal-"
        ):
            order.append("switch_preserve_entered")
            entered_preserve.set()
            assert release_preserve.wait(timeout=10)
            order.append("switch_preserve_released")
        return original_preserve(config_dir, account_key)

    store.preserve = blocking_preserve  # type: ignore[method-assign]

    switch_result: dict[str, Any] = {}

    def run_switch() -> None:
        other_db = Database.open(db_path)
        try:
            seat_config = registry.get("max-a").config_dir
            destination_config = registry.get("max-c").config_dir
            switch = _make_switch(
                other_db,
                registry,
                credential_store=store,
                # A generous deadline: this switch's own preserve call is
                # deliberately held blocked by this test for as long as
                # it takes the renewal, on its own connection, to reach
                # and attempt its own fence insertion -- real overhead
                # this test does not otherwise control, well beyond the
                # switch's normal short attempt budget.
                barrier=_succeeding_barrier(seat_config, destination_config),
                account_identity=_identity_after_first_switch(registry),
                nonce="rule3-race",
                adoption_poll_deadline_seconds=30.0,
            )
            switch_result["outcome"] = asyncio.run(
                switch.execute(
                    cell_id="cell-demo",
                    session_id=SESSION_ID,
                    worker_generation=generation,
                    source_alias="max-a",
                    destination_alias="max-c",
                )
            )
        finally:
            other_db.close()

    switch_thread = threading.Thread(target=run_switch)
    switch_thread.start()
    assert entered_preserve.wait(timeout=10)

    # A watcher releases the switch's ``preserve`` only once the
    # renewal has DEMONSTRABLY started attempting its OWN first ``BEGIN
    # IMMEDIATE`` (``_claim``, the very first write transaction ``tick``
    # opens for this grant -- never a fixed sleep guessed to outlast the
    # renewal's own pre-claim work, whose real duration this test does
    # not otherwise control) -- then holds it a further beat so the
    # renewal's attempt is provably still pending, real elapsed time,
    # when it finally releases. ``_claim`` and ``_fence_invocation``
    # each open their OWN ``BEGIN IMMEDIATE`` on the SAME connection,
    # so the switch's held lock blocks whichever one the renewal reaches
    # first -- here, ``_claim`` -- exactly as it would block
    # ``_fence_invocation`` itself; by the time ``_fence_invocation``
    # runs, the switch's transaction has already committed (see the
    # ``order`` assertion below), so its own fence insertion is never
    # itself the one caught mid-wait, but it can only ever land AFTER,
    # never interleaved with, the switch's check-then-``preserve``.
    renewal_attempting = threading.Event()
    hold_after_attempt = 0.25

    def run_watcher() -> None:
        assert renewal_attempting.wait(timeout=10)
        _time.sleep(hold_after_attempt)
        release_preserve.set()

    watcher_thread = threading.Thread(target=run_watcher)
    watcher_thread.start()

    timing: dict[str, float] = {}
    original_claim = renewal._claim

    def timed_claim(*args: Any, **kwargs: Any) -> Any:
        order.append("renewal_claim_attempt")
        timing["start"] = _time.monotonic()
        renewal_attempting.set()
        result = original_claim(*args, **kwargs)
        timing["done"] = _time.monotonic()
        order.append("renewal_claim_committed")
        return result

    renewal._claim = timed_claim  # type: ignore[method-assign]

    original_fence_invocation = renewal._fence_invocation

    def order_tracking_fence(
        aggregate_id: str, token: str, intent: Any, snapshot: Any
    ) -> Any:
        order.append("renewal_fence_attempt")
        started = original_fence_invocation(aggregate_id, token, intent, snapshot)
        order.append("renewal_fence_committed")
        return started

    renewal._fence_invocation = order_tracking_fence  # type: ignore[method-assign]

    # The renewal's ``tick`` is called on THIS (the fixture's own)
    # connection/thread -- a SECOND real connection/thread from the
    # switch's own ``other_db`` above -- only once the switch is
    # confirmed mid-``preserve``.
    report = await renewal.tick("demo")

    switch_thread.join(timeout=15)
    watcher_thread.join(timeout=15)
    assert not switch_thread.is_alive()
    assert not watcher_thread.is_alive()

    # The renewal's own first ``BEGIN IMMEDIATE`` (``_claim``) was
    # genuinely stuck on SQLite's write lock for (at least) the
    # watcher's own hold -- proof by real elapsed time, never merely a
    # convenient ordering from test orchestration or thread scheduling.
    assert timing["done"] - timing["start"] >= hold_after_attempt * 0.8

    switch_outcome = switch_result["outcome"]
    assert switch_outcome.ok is True and switch_outcome.phase == "completed"
    assert order == [
        "switch_preserve_entered",
        "renewal_claim_attempt",
        "switch_preserve_released",
        "renewal_claim_committed",
        "renewal_fence_attempt",
        "renewal_fence_committed",
    ]

    # The vault entry rule 3 preserved is exactly max-b's live credential
    # from the moment its check ran -- never contaminated by the
    # renewal's own concurrently-driven rotation of that same store.
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) == (
        pre_race_source_credential
    )

    # The renewal itself proceeded normally once unblocked: one
    # rotation, one mirror write, completed -- undisturbed by having
    # waited out the switch's transaction.
    grant = report.grants[0]
    assert (grant.destination_kind, grant.destination_alias, grant.outcome) == (
        "seat",
        "max-b",
        "completed",
    )
    assert len(native.rotations) == 1
    assert store.read(source_dir)["accessToken"] == ROTATED_ACCESS


@pytest.mark.asyncio
async def test_production_canonical_source_reassigned_before_renewal_has_zero_effect(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    """Packet 3 (b1781394), required test 1: the CANONICAL source was
    reassigned (its login artifact names another account than the
    canonical alias is durably bound to) before renewal. The production
    composition refuses ``source_identity_changed`` (cause
    ``alias_reassigned``) with NO native prompt, NO rotation and NO
    mirror write: the canonical store, the seat's mirror and the
    canonical binding are all exactly as before -- the unrelated
    account is never mutated before refusal, and ``verify_alias`` (a
    paid turn) is never run."""

    from tests.test_account_switch import _write_login_artifact

    world = await _production_canonical_world(database, registry, tmp_path)
    renewal, native, store = world["renewal"], world["native"], world["store"]
    seat_dir, a_dir = world["seat_dir"], world["canonical_dir"]
    _write_login_artifact(a_dir, "reassigned-account-uuid-FAKE")
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    writes_before = len(store.write_calls)
    binding_before = _latest_alias_binding(database, "canonical", "a")
    assert binding_before is not None
    assert binding_before.payload["account_uuid_fingerprint"] == (
        _identity_fingerprint(world["canonical_uuid"])
    )

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (
        grant.destination_kind,
        grant.destination_alias,
        grant.outcome,
        grant.cause,
        grant.trigger_invoked,
    ) == ("canonical", "a", "source_identity_changed", "alias_reassigned", False)
    assert [(s.seat_alias, s.outcome) for s in grant.seats] == [
        ("max-a", "source_identity_changed")
    ]
    assert native.calls == [] and native.rotations == []
    assert store.write_calls[writes_before:] == []
    assert {k: dict(v) for k, v in store._stores.items()} == stores_before
    assert store.read(seat_dir) == stores_before[str(seat_dir)]
    latest = _latest_alias_binding(database, "canonical", "a")
    assert latest is not None and latest.sequence == binding_before.sequence
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.source_identity_changed",
        "credential_renewal.released",
    ]
    assert _renewal_payload(database, "credential_renewal.source_identity_changed")[
        "trigger_invoked"
    ] is False
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_production_native_commands_target_only_the_source_under_inherited_env(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3 (b1781394), required test 4; correction e522c4c1 packet
    1: the daemon inherits a Claude session's environment (``CLAUDECODE``,
    ``CLAUDE_CODE_*``, ``CLAUDE_PID``, a stale ``CLAUDE_CONFIG_DIR`` and
    a provider route key). The owner's ONE trigger turn now targets its
    private credential SNAPSHOT (never the source, the seat, or the
    inherited stale directory) under exactly the documented scrubbed
    environment (no other ``CLAUDE*`` key, no route key); the composed
    switch's own pre-write probes, which run against the LIVE source
    (unaffected by the snapshot mechanism), target ONLY the configured
    source directory under the same scrub."""

    inherited = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "CLAUDE_CONFIG_DIR": "/somewhere/stale",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SSE_PORT": "1234",
        "CLAUDE_PID": "123",
        "ANTHROPIC_API_KEY": "scrubbed-FAKE",
    }
    world = await _production_world(
        database, registry, rotate_on="prompt_turn", base_env=inherited
    )
    renewal, native = world["renewal"], world["native"]
    seat_dir, source_dir = world["seat_dir"], world["source_dir"]
    trigger = renewal._trigger

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    assert native.calls[0][0] == trigger.command_line()
    snapshot_dir = native.calls[0][1]
    _assert_is_snapshot_directory(snapshot_dir, source_dir)
    assert native.environments[0] == {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "CLAUDE_CONFIG_DIR": snapshot_dir,
    }
    assert len(native.calls) >= 2  # the switch's own pre-write probes followed
    for index, ((command, config_dir), environment) in enumerate(
        zip(native.calls, native.environments, strict=True)
    ):
        # The trigger's own call (index 0) targets the snapshot; every
        # OTHER native call is the switch's own pre-write probe against
        # the LIVE source -- never the seat, never the inherited stale
        # directory, either way.
        expected_dir = snapshot_dir if index == 0 else str(source_dir)
        assert config_dir == expected_dir
        assert environment["CLAUDE_CONFIG_DIR"] == expected_dir
        assert str(seat_dir) not in environment.values()
        assert "/somewhere/stale" not in environment.values()
        assert "ANTHROPIC_API_KEY" not in environment
        if command[1:2] == ["-p"]:
            assert [k for k in environment if k.startswith("CLAUDE")] == [
                "CLAUDE_CONFIG_DIR"
            ]
    _assert_no_production_token_in_journal(database)


# --------------------------------------------------------------------------
# ``refresh_trigger: none`` -- never invokes anything (packet 5, live
# evidence 2026-09-19)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_trigger_none_is_native_refresh_unavailable_with_zero_writes(
    database: Database, registry: ProfileRegistry
) -> None:
    """``refresh_trigger: none`` never invokes anything -- the
    ``NoRefreshTrigger`` sentinel's ``.refresh`` would raise if it were
    ever called. When the source needs renewing, the grant refuses the
    typed ``native_refresh_unavailable``: claim released, zero store
    writes, identity never even re-proven (recognized before any
    effect, exactly like ``source_credential_incomplete``)."""

    store, _, switches = _standard_world(database, registry)
    before_map = {k: dict(v) for k, v in store.map.items()}
    renewal = _make(
        database, registry, store=store, trigger=NoRefreshTrigger(), switches=switches
    )

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == [NATIVE_REFRESH_UNAVAILABLE]
    grant = report.grants[0]
    assert grant.trigger_invoked is False
    assert [s.outcome for s in grant.seats] == [
        NATIVE_REFRESH_UNAVAILABLE for _ in grant.seats
    ]
    assert switches.calls == []
    _assert_known_stores_unchanged(store, before_map)
    assert [t for t, _, _ in _renewal_events(database)] == [
        "credential_renewal.claimed",
        "credential_renewal.native_refresh_unavailable",
        "credential_renewal.released",
    ]
    _assert_no_token_in_journal(database)


@pytest.mark.asyncio
async def test_refresh_trigger_none_still_remirrors_a_natively_fresh_source(
    database: Database, registry: ProfileRegistry
) -> None:
    """The ``none`` refusal only fires when a trigger would otherwise be
    needed: a source already refreshed beyond the lead (a prior owner,
    or its own live process) still re-mirrors normally -- the ``none``
    trigger is never touched (it would raise if ``.refresh`` were
    called)."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir
    store.map[str(source_dir)] = _complete(
        OLD_ACCESS, DEST_REFRESH, expires_in=timedelta(hours=4)
    )
    renewal = _make(
        database, registry, store=store, trigger=NoRefreshTrigger(), switches=switches
    )

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    grant = report.grants[0]
    assert grant.trigger_invoked is False
    # The source was already fresh and unchanged (same access token as
    # every seat already mirrors), so ``refresh_mirror`` reports
    # ``mirror_current`` -- but it WAS called, proving the re-mirror
    # path ran normally with the ``none`` trigger never touched.
    assert [s.outcome for s in grant.seats] == [
        "mirror_current" for _ in grant.seats
    ]
    assert len(switches.calls) == len(grant.seats)
    _assert_no_token_in_journal(database)


def test_refresh_trigger_choice_loads_from_config_and_refuses_unknown_values(
    tmp_path: Path,
) -> None:
    """Packet 5 (live evidence 2026-09-19): the default is
    ``prompt_turn`` -- the only DEMONSTRATED native trigger -- never
    ``auth_status`` (demonstrated PASSIVE). All three of
    :data:`REFRESH_TRIGGER_CHOICES` parse; anything else is refused."""

    assert load_refresh_trigger_choice(None) == "prompt_turn"
    assert load_refresh_trigger_choice(tmp_path / "missing.yaml") == "prompt_turn"
    path = tmp_path / "credential_renewal.yaml"
    path.write_text("", encoding="utf-8")
    assert load_refresh_trigger_choice(path) == "prompt_turn"
    path.write_text("refresh_trigger: prompt_turn\n", encoding="utf-8")
    assert load_refresh_trigger_choice(path) == "prompt_turn"
    path.write_text("refresh_trigger: auth_status\n", encoding="utf-8")
    assert load_refresh_trigger_choice(path) == "auth_status"
    path.write_text("refresh_trigger: none\n", encoding="utf-8")
    assert load_refresh_trigger_choice(path) == "none"
    path.write_text("refresh_trigger: login\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_refresh_trigger_choice(path)
    path.write_text("- not a mapping\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_refresh_trigger_choice(path)

    class Command:
        def run_json(
            self,
            command: list[str],
            env: dict[str, str],
            *,
            timeout_seconds: float | None = None,
        ) -> dict[str, object]:
            return {}

    assert isinstance(
        build_refresh_trigger("auth_status", command=Command(), base_env={}),
        ClaudeAuthStatusRefreshTrigger,
    )
    assert isinstance(
        build_refresh_trigger("prompt_turn", command=Command(), base_env={}),
        ClaudePromptTurnRefreshTrigger,
    )
    assert isinstance(
        build_refresh_trigger("none", command=Command(), base_env={}),
        NoRefreshTrigger,
    )
    with pytest.raises(ValueError):
        build_refresh_trigger("login", command=Command(), base_env={})


def test_prompt_turn_trigger_runs_one_bounded_turn_under_the_config_dir(
    tmp_path: Path,
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Command:
        def run_json(
            self,
            command: list[str],
            env: dict[str, str],
            *,
            timeout_seconds: float | None = None,
        ) -> dict[str, object]:
            calls.append((list(command), dict(env)))
            return {"type": "result", "is_error": False, "result": "RENEWAL_OK"}

    trigger = ClaudePromptTurnRefreshTrigger(
        Command(),
        base_env={
            "PATH": "/usr/bin",
            "ANTHROPIC_API_KEY": "scrubbed-FAKE",
            "HOME": "/h",
        },
    )

    result = trigger.refresh(
        tmp_path / "source", deadline=datetime.now(UTC) + timedelta(minutes=5)
    )

    assert result == TriggerResult(
        invoked=True, logged_in=None, detail="claude -p one-turn (prompt_turn trigger)"
    )
    assert calls == [
        (
            trigger.command_line(),
            {
                "PATH": "/usr/bin",
                "HOME": "/h",
                "CLAUDE_CONFIG_DIR": str(tmp_path / "source"),
            },
        )
    ]


# --------------------------------------------------------------------------
# Packet 6: a bounded native trigger -- a killed subprocess is the typed
# ``grant_refresh_failed`` (cause ``probe_timed_out``), the claim is
# released in the same transaction, nothing is orphaned, replay is safe.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timed_out_trigger_is_grant_refresh_failed_and_replay_is_safe(
    database: Database, registry: ProfileRegistry
) -> None:
    store, _, switches = _standard_world(database, registry)
    trigger = FakeTrigger(store, {}, raise_error=ProbeTimedOut(120.0))
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    store_before = {k: dict(v) for k, v in store.map.items()}

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.error_class, grant.cause, grant.trigger_invoked) == (
        "grant_refresh_failed",
        "ProbeTimedOut",
        "probe_timed_out",
        True,
    )
    assert switches.calls == [] and store.write_calls == []
    _assert_known_stores_unchanged(store, store_before)
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        *_TRIGGER_FAILED,
        "credential_renewal.grant_refresh_failed",
        "credential_renewal.released",
    ]
    refused = _renewal_payload(database, "credential_renewal.grant_refresh_failed")
    assert (refused["error_class"], refused["cause"]) == (
        "ProbeTimedOut",
        "probe_timed_out",
    )
    assert _renewal_payload(database, "credential_renewal.trigger_abandoned")[
        "cause"
    ] == "probe_timed_out"

    # The claim was released with the refusal: the very next tick (a
    # healthy native run) renews without waiting for any TTL.
    healthy = FakeTrigger(store, {registry.get("max-b").config_dir: NEW_ACCESS})
    retry = await _make(
        database, registry, store=store, trigger=healthy, switches=switches,
        now=lambda: NOW + timedelta(seconds=60),
    ).tick("demo")
    assert [g.outcome for g in retry.grants] == ["completed"]
    assert [t for t, _, _ in _renewal_events(database)][6:] == [
        "credential_renewal.claimed",
        *_TRIGGERED,
        "credential_renewal.completed",
        "credential_renewal.released",
    ]
    _assert_no_token_in_journal(database)


# --------------------------------------------------------------------------
# Sol correction 0f0fd0fc (Critical): ``DeadlineEnforcementUnproven`` --
# the supervisor's backstop could not PROVE a predecessor's child was
# killed at the deadline -- is mapped like a LOST claim, never like a
# settled timeout: no adoption, no mirror writes, the intent left open.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deadline_enforcement_unproven_is_claim_lost_with_no_adoption(
    database: Database, registry: ProfileRegistry
) -> None:
    """The CredentialRenewal-level mapping test the correction requires:
    when the trigger raises ``profiles.DeadlineEnforcementUnproven`` (the
    native supervisor's own backstop could not prove whatever it may
    have spawned is dead), this owner must NEVER treat it like a settled,
    journaled kill (``ProbeTimedOut`` -> ``grant_refresh_failed``, which
    DOES release the claim and journal a typed refusal) -- an external
    effect may still land, unbounded. It is mapped exactly like
    ``InvocationDeadlinePassed``/``SnapshotFenced``: ``_ClaimLost``. This
    is a TYPED refusal distinct from every other outcome (``claim_lost``,
    never ``grant_refresh_failed`` or ``completed``), makes NO mirror
    writes and NO adoption of anything, and settles NOTHING of its own --
    the whole event journal for this claim is exactly its own
    ``claimed``/``trigger_intended``/``trigger_started`` bracket, with no
    trailing settlement or release event at all: the claim and its
    durable ``trigger_started`` intent are left open for the next
    successor's own recorded-process-group recovery to resolve, reusing
    that existing fail-closed path rather than a new one here."""

    store, _, switches = _standard_world(database, registry)
    trigger = FakeTrigger(
        store,
        {},
        raise_error=DeadlineEnforcementUnproven(
            "the supervisor's backstop could not prove the child was killed"
        ),
    )
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)
    store_before = {k: dict(v) for k, v in store.map.items()}

    report = await renewal.tick("demo")

    grant = report.grants[0]
    assert (grant.outcome, grant.trigger_invoked) == ("claim_lost", False)

    # No adoption, no mirror writes at all -- never merely "no writes to
    # the SOURCE": nothing was written anywhere.
    assert switches.calls == []
    assert store.write_calls == []
    _assert_known_stores_unchanged(store, store_before)

    # Whole-journal comparison: exactly the pre-invocation bracket, no
    # settlement or release event of any kind -- the claim stays open.
    events = _renewal_events(database)
    assert [t for t, _, _ in events] == [
        "credential_renewal.claimed",
        "credential_renewal.trigger_intended",
        "credential_renewal.trigger_started",
    ]
    _assert_no_token_in_journal(database)


def test_production_triggers_kill_a_stuck_native_process_within_their_bound(
    tmp_path: Path,
) -> None:
    """Both production triggers now run through
    :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand``
    (correction e522c4c1 packet 2): a native process that never returns
    is killed at ``timeout_seconds`` (by the independent
    ``native_supervisor`` process) and surfaces as ``ProbeTimedOut`` (no
    output attached), far below the claim TTL. The trigger's config
    directory stands in for a credential snapshot here -- given its
    owner-fence marker directly, since this test exercises the trigger
    class in isolation, never through the full renewal snapshot flow."""

    stuck = tmp_path / "claude-stuck"
    stuck.write_text("#!/bin/sh\nexec /bin/sleep 30\n", encoding="utf-8")
    stuck.chmod(0o755)
    config_dir = tmp_path / "source"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    for trigger in (
        ClaudeAuthStatusRefreshTrigger(
            base_env={}, executable=str(stuck), timeout_seconds=0.5
        ),
        ClaudePromptTurnRefreshTrigger(
            base_env={}, executable=str(stuck), timeout_seconds=0.5
        ),
    ):
        assert trigger.timeout_seconds == 0.5
        started = _time.monotonic()
        with pytest.raises(ProbeTimedOut) as info:
            trigger.refresh(
                config_dir, deadline=datetime.now(UTC) + timedelta(minutes=5)
            )
        assert _time.monotonic() - started < 10
        assert info.value.reason == "probe_timed_out"
        assert "sleep" not in str(info.value)


# --------------------------------------------------------------------------
# Sol correction 7d27115f, post-submission fix (CRITICAL 2 on top of
# 3959cf0): ``profiles.recover_predecessor_launch`` can now legitimately
# block for several real seconds (a bounded lock wait); the daemon must
# never run that directly on its event loop, and must fail closed --
# never journal anything -- when the bound is exhausted.
# --------------------------------------------------------------------------


def _seed_pending_started_intent(
    database: Database,
    aggregate_id: str,
    *,
    launch_evidence_expected: bool = True,
    owner: dict[str, Any] | None = None,
) -> str:
    """A bare ``trigger_intended`` + ``trigger_started`` pair for
    ``aggregate_id`` -- just enough for ``_recover_predecessor_effect``
    to find a pending, STARTED intent and proceed to call
    ``profiles.recover_predecessor_launch``, without running the full
    owner machinery (claim, snapshot, real trigger) that normally
    produces these rows. Returns the intent's ``event_id``."""

    store = EventStore(database)
    with database.transaction() as connection:
        intended = store.append(
            connection,
            EventInput(
                event_type="credential_renewal.trigger_intended",
                aggregate_type="credential_renewal",
                aggregate_id=aggregate_id,
                payload={"claim_token": "predecessor-token"},
            ),
        )
        store.append(
            connection,
            EventInput(
                event_type="credential_renewal.trigger_started",
                aggregate_type="credential_renewal",
                aggregate_id=aggregate_id,
                payload={
                    "claim_token": "predecessor-token",
                    "intent_event_id": intended.event_id,
                    "launch_evidence_expected": launch_evidence_expected,
                    "owner": owner
                    or {"pid": None, "host": "elsewhere", "session": "x"},
                },
            ),
        )
    return intended.event_id


@pytest.mark.asyncio
async def test_predecessor_lock_held_maps_to_fail_closed_refusal(
    database: Database, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL 2, required test: when ``profiles.
    recover_predecessor_launch`` raises ``PredecessorLockHeld`` (its
    bounded lock wait exhausted), ``_recover_predecessor_effect`` must
    map it to a typed ``_GrantRefused(PREDECESSOR_LOCK_HELD)`` -- the
    SAME fail-closed treatment as ``PREDECESSOR_LAUNCH_UNPROVEN`` --
    never let it propagate as a bare exception.
    ``_recover_predecessor_effect`` is now
    ``async`` itself (its OWN DB reads stay direct; only the
    ``recover_predecessor_launch`` call moves to a worker thread), so
    this awaits it directly rather than going through
    ``asyncio.to_thread`` from the test."""

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    aggregate_id = "agg-lock-held"
    _seed_pending_started_intent(database, aggregate_id)

    def fake_recover(snapshot_dir: Path, **kwargs: object) -> bool:
        raise PredecessorLockHeld("still held after the bounded wait")

    monkeypatch.setattr(
        "hermes_orchestrator.credential_renewal.recover_predecessor_launch",
        fake_recover,
    )

    with pytest.raises(_GrantRefused) as info:
        await owner._recover_predecessor_effect(aggregate_id, "token-lock-held")
    assert info.value.reason == PREDECESSOR_LOCK_HELD


@pytest.mark.asyncio
async def test_predecessor_evidence_malformed_maps_to_fail_closed_and_diagnosed(
    database: Database, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction c7fe139d packet 2(iii), required test: when
    ``profiles.recover_predecessor_launch`` raises
    ``PredecessorEvidenceMalformed`` (at least one durable launch record
    existed but failed to parse, and something named by the remaining
    parseable evidence could not be fully verified dead),
    ``_recover_predecessor_effect`` must map it to a typed
    ``_GrantRefused(PREDECESSOR_EVIDENCE_MALFORMED)`` -- never a bare
    exception -- AND journal a durable, best-effort
    diagnostic (``credential_renewal.predecessor_evidence_malformed_
    diagnosed``) naming exactly which record(s) were malformed, under
    this owner's own claim."""

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    aggregate_id = "agg-evidence-malformed"
    token = "owner-evidence-malformed-token"
    _seed_pending_started_intent(aggregate_id=aggregate_id, database=database)
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="credential_renewal.claimed",
                aggregate_type="credential_renewal",
                aggregate_id=aggregate_id,
                payload={
                    "claim_token": token,
                    "expires_at": (NOW + timedelta(seconds=30)).isoformat(),
                    "owner": {"pid": 1, "host": "here", "session": "x"},
                },
            ),
        )

    malformed_path = "/tmp/fake-snapshot/supervisor.json"

    def fake_recover(snapshot_dir: Path, **kwargs: object) -> bool:
        on_malformed = kwargs.get("on_malformed_evidence")
        assert callable(on_malformed)
        raise PredecessorEvidenceMalformed([Path(malformed_path)])

    monkeypatch.setattr(
        "hermes_orchestrator.credential_renewal.recover_predecessor_launch",
        fake_recover,
    )

    events_before = len(_events(database))
    with pytest.raises(_GrantRefused) as info:
        await owner._recover_predecessor_effect(aggregate_id, token)
    assert info.value.reason == PREDECESSOR_EVIDENCE_MALFORMED

    diagnosed = _renewal_payload(
        database, "credential_renewal.predecessor_evidence_malformed_diagnosed"
    )
    assert diagnosed["claim_token"] == token
    assert diagnosed["malformed_paths"] == [malformed_path]
    # Exactly one new event: the diagnostic, nothing else -- the
    # refusal itself is never journaled by this method (the caller's
    # own tick/claim machinery is what settles a failed grant).
    assert len(_events(database)) == events_before + 1


@pytest.mark.asyncio
async def test_reconcile_pending_trigger_recovery_runs_off_the_event_loop(
    database: Database, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL 2, required test: ``_recover_predecessor_effect`` hands
    the actual blocking call -- ``profiles.recover_predecessor_launch``,
    which can legitimately block for several real seconds -- to
    ``asyncio.to_thread``, never calling it directly on the async tick
    (its OWN ``self._database`` reads stay direct, since a ``sqlite3``
    connection may only ever be used on the thread that created it --
    only the non-database call may move to a worker thread). Proven
    with a FAKE blocking ``recover_predecessor_launch`` (a REAL
    ``time.sleep``, never ``asyncio.sleep``) standing in at exactly that
    seam: a concurrent coroutine ticking its own counter on
    ``asyncio.sleep`` keeps progressing throughout the fake's real
    sleep -- impossible if that sleep ran directly on the loop, which
    would starve every other coroutine the daemon is running for its
    whole duration. A real pending, STARTED intent is seeded so
    ``_recover_predecessor_effect`` actually reaches the call rather
    than short-circuiting on "nothing pending"."""

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    aggregate_id = "agg-loop"
    _seed_pending_started_intent(database, aggregate_id)

    block_seconds = 0.4
    recovered = threading.Event()

    def fake_recover(snapshot_dir: Path, **kwargs: object) -> bool:
        _time.sleep(block_seconds)
        recovered.set()
        return True

    monkeypatch.setattr(
        "hermes_orchestrator.credential_renewal.recover_predecessor_launch",
        fake_recover,
    )

    ticks = 0
    tick_count = 20

    async def counter() -> None:
        nonlocal ticks
        for _ in range(tick_count):
            await asyncio.sleep(block_seconds / tick_count)
            ticks += 1

    async def recover() -> None:
        # Whatever the (empty) DB's ownership CAS decides afterward is
        # irrelevant to this test -- only the recovery call's OWN
        # concurrency behaviour is under test.
        with contextlib.suppress(Exception):
            await owner._reconcile_pending_trigger(aggregate_id, "token-x", None)

    started = _time.monotonic()
    await asyncio.gather(recover(), counter())
    elapsed = _time.monotonic() - started

    assert recovered.is_set()
    assert elapsed >= block_seconds
    # The counter's OWN ``asyncio.sleep`` calls (totalling
    # ``block_seconds``) ran CONCURRENTLY with the fake recovery's REAL
    # ``time.sleep`` -- proof the recovery ran off the event loop, in a
    # worker thread, never blocking it. Had it run directly on the loop,
    # the counter could not have ticked at all until the fake recovery
    # returned.
    assert ticks == tick_count


# --------------------------------------------------------------------------
# Correction 0f0fd0fc, second pass (critique of 72696b8, C2/C3 at the
# renewal level): an UNCLASSIFIED supervisor exit settles nothing and
# discards nothing; a successor's recovery refusals are typed, retain the
# evidence, and produce zero invocations.
# --------------------------------------------------------------------------


class _RealLaunchOnTheRealClock:
    """A ``run_json_until`` command that launches the REAL
    ``SupervisedJsonCommand``/``native_supervisor`` chain for a fake
    native argv. The renewal under test runs on a fixed fake clock (its
    journaled deadline is in the real past), so the absolute deadline is
    re-expressed on the real clock here; the live-source identity check
    is left out (it would read the real Keychain)."""

    def __init__(self, argv: list[str], *, seconds: float) -> None:
        self._argv = argv
        self._inner = SupervisedJsonCommand(timeout_seconds=seconds)
        self.real_deadline: datetime | None = None

    def run_json(self, *args: Any, **kwargs: Any) -> dict[str, object]:
        raise AssertionError("the supervised path must be used")

    def run_json_until(
        self, command: list[str], env: dict[str, str], *, deadline: datetime, **_: Any
    ) -> dict[str, object]:
        self.real_deadline = datetime.now(UTC) + timedelta(
            seconds=self._inner.timeout_seconds
        )
        return self._inner.run_json_until(
            self._argv, env, deadline=datetime.now(UTC) + timedelta(minutes=5)
        )


def _kill_supervisor_after_go(snapshot_root: Path, seen: dict[str, Any]) -> None:
    """Wait for the ONE snapshot's gate to exec the native argv (so go
    was written), then ``SIGKILL`` the recorded supervisor."""

    try:
        end = _time.monotonic() + 20
        while _time.monotonic() < end:
            for spawn_path in snapshot_root.glob(f"*/{SNAPSHOT_SPAWN_FILE}"):
                with contextlib.suppress(OSError, ValueError, KeyError, psutil.Error):
                    record = json.loads(spawn_path.read_text(encoding="utf-8"))
                    if "--exec-gate" in psutil.Process(record["pid"]).cmdline():
                        continue
                    directory = spawn_path.parent
                    supervisor = json.loads(
                        (directory / SNAPSHOT_SUPERVISOR_FILE).read_text("utf-8")
                    )
                    watchdog = json.loads(
                        (directory / SNAPSHOT_WATCHDOG_FILE).read_text("utf-8")
                    )
                    seen.update(
                        dir=directory,
                        child=record["pid"],
                        supervisor=supervisor["pid"],
                        watchdog=watchdog["pid"],
                    )
                    os.kill(supervisor["pid"], signal.SIGKILL)
                    return
            _time.sleep(0.005)
        raise AssertionError("the native argv never started")
    except BaseException as error:  # surfaced by the main thread
        seen["error"] = error


def _reap_pids(*pids: int | None) -> None:
    for pid in pids:
        if pid is None or pid <= 1:
            continue
        for sig in (signal.SIGCONT, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
        if pid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)


async def _owner_a_loses_its_supervisor_after_go(
    tmp_path: Path, registry: ProfileRegistry
) -> Any:
    """Owner A's production tick over the REAL launch chain, its
    supervisor ``SIGKILL``ed after go. Returns the world a successor
    needs, after asserting what A itself must have done: ``claim_lost``,
    NOTHING settled, NOTHING released."""

    from types import SimpleNamespace

    from tests.test_account_switch import (
        DEST_ACCOUNT_UUID,
        SEAT_ACCOUNT_UUID,
        FakeCredentialStore,
        _completed_switch,
        _dest_credential,
        _seat_credential,
        _write_login_artifact,
    )
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_cmux_surfaces import FakePort

    db_path = tmp_path / "state.db"
    seeding = Database.open(db_path)
    seat_dir = registry.get("max-a").config_dir
    source_dir = registry.get("max-b").config_dir
    _write_login_artifact(seat_dir, SEAT_ACCOUNT_UUID)
    _write_login_artifact(source_dir, DEST_ACCOUNT_UUID)
    store = FakeCredentialStore(
        {seat_dir: _seat_credential(), source_dir: _dest_credential()}
    )
    await _completed_switch(seeding, registry, store)
    seeding.close()

    renewal_now = SWITCH_NOW + timedelta(hours=4)
    clock = {"now": renewal_now}
    snapshot_root = tmp_path / "snapshots"
    sentinel = tmp_path / "native-effect.sentinel"
    launch = _RealLaunchOnTheRealClock(
        [
            sys.executable,
            "-c",
            f"import time; time.sleep(6); open({str(sentinel)!r}, 'w').write('x')",
        ],
        seconds=2.0,
    )
    seen: dict[str, Any] = {}
    killer = threading.Thread(
        target=_kill_supervisor_after_go, args=(snapshot_root, seen)
    )
    reports_a: list[RenewalReport] = []

    def run_a() -> None:
        db_a = Database.open(db_path)
        try:
            owner_a = build_credential_renewal(
                db_a,
                registry=registry,
                port=FakePort(),
                base_env={},
                now=lambda: clock["now"],
                store=store,
                refresh_trigger="prompt_turn",
                claim_ttl_seconds=190.0,
                snapshot_root=snapshot_root,
            )
            owner_a._trigger._command = launch  # type: ignore[attr-defined]
            reports_a.append(asyncio.run(owner_a.tick("demo")))
        finally:
            db_a.close()

    thread = threading.Thread(target=run_a)
    killer.start()
    thread.start()
    world = SimpleNamespace(
        db_path=db_path,
        store=store,
        source_dir=source_dir,
        clock=clock,
        renewal_now=renewal_now,
        snapshot_root=snapshot_root,
        sentinel=sentinel,
        launch=launch,
        seen=seen,
    )
    try:
        await asyncio.to_thread(thread.join, 40)
        killer.join(timeout=5)
        assert not thread.is_alive()
        assert "error" not in seen, seen.get("error")

        # A: claim lost, nothing settled, nothing released.
        assert [(g.outcome, g.trigger_invoked) for g in reports_a[0].grants] == [
            ("claim_lost", False)
        ]
        verify = Database.open(db_path)
        try:
            renewal_types = [
                event_type
                for event_type, _, _, _ in _events(verify)
                if event_type.startswith("credential_renewal.")
            ]
        finally:
            verify.close()
        assert renewal_types == [
            "credential_renewal.claimed",
            "credential_renewal.trigger_intended",
            "credential_renewal.trigger_started",
        ]
    except BaseException:
        _reap_pids(seen.get("supervisor"), seen.get("watchdog"), seen.get("child"))
        raise
    return world


async def _successor_b_tick(
    world: Any, registry: ProfileRegistry
) -> tuple[RenewalReport, list[tuple[str, Any]], FakeNativeClaude]:
    """One production tick of successor B (its own connection, a fake
    native client) on the world's CURRENT clock: its report, the trigger
    settlements journaled so far, and the native client it would call."""

    from tests.test_account_switch import _ALIAS_IDENTITY
    from tests.test_cmux_surfaces import FakePort

    native = FakeNativeClaude(
        world.store,
        identities={
            str(registry.get(alias).config_dir): identity
            for alias, identity in _ALIAS_IDENTITY.items()
        },
        rotate_to={str(world.source_dir): ROTATED_ACCESS},
        rotate_on="prompt_turn",
        now=lambda: world.clock["now"],
    )
    db_b = Database.open(world.db_path)
    try:
        owner_b = build_credential_renewal(
            db_b,
            registry=registry,
            port=FakePort(),
            base_env={},
            now=lambda: world.clock["now"],
            command=native,
            store=world.store,
            refresh_trigger="prompt_turn",
            claim_ttl_seconds=190.0,
            snapshot_root=world.snapshot_root,
        )
        report_b = await owner_b.tick("demo")
        settled = [
            (t, p.get("cause"))
            for t, _, _, p in _events(db_b)
            if t
            in (
                "credential_renewal.trigger_abandoned",
                "credential_renewal.trigger_landed",
            )
        ]
    finally:
        db_b.close()
    return report_b, settled, native


@pytest.mark.asyncio
async def test_unclassified_supervisor_exit_settles_nothing_and_retains_the_snapshot(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Critique C2 (P7) on the production path: owner A's REAL launch
    chain loses its supervisor (``SIGKILL``) after go. At 72696b8 A got a
    ``RuntimeError``, settled ``landed=False`` and discarded the snapshot
    (``spawn.json`` with it) while the native child ran on -- so a later
    renewal could trigger beside it. Now: A is ``claim_lost`` with NO
    settlement and NO release; the snapshot, ``spawn.json``, the owner
    marker and the durable ``unenforced.json`` are all retained; the
    child is nevertheless dead at the absolute deadline (the watchdog)
    and its effect never lands. Once the window and the lease have
    passed, successor B's recovery proves the recorded group dead,
    settles A's start ``abandoned`` and runs the ONE landed refresh."""

    world = await _owner_a_loses_its_supervisor_after_go(tmp_path, registry)
    seen, launch, sentinel = world.seen, world.launch, world.sentinel
    try:
        # The evidence is RETAINED, with the durable marker beside it.
        directory: Path = seen["dir"]
        assert (directory / SNAPSHOT_OWNER_FILE).is_file()
        assert (directory / SNAPSHOT_SPAWN_FILE).is_file()
        marker = json.loads((directory / SNAPSHOT_UNENFORCED_FILE).read_text("utf-8"))
        assert marker["reason"] == "supervisor_exit_unclassified"
        assert marker["pid"] == seen["child"]

        # The child is dead at the absolute deadline all the same.
        assert launch.real_deadline is not None
        while _time.time() < launch.real_deadline.timestamp() + 1.5:
            _time.sleep(0.05)
        with pytest.raises(ProcessLookupError):
            os.killpg(seen["child"], 0)
        while _time.time() < launch.real_deadline.timestamp() + 5.0:
            _time.sleep(0.1)
        assert not sentinel.exists()

        # Successor B, past the durable window and the lease.
        world.clock["now"] = world.renewal_now + timedelta(seconds=200)
        report_b, settled, _ = await _successor_b_tick(world, registry)
        assert [g.outcome for g in report_b.grants] == ["completed"]
        assert settled == [
            ("credential_renewal.trigger_abandoned", "predecessor_start_abandoned"),
            ("credential_renewal.trigger_landed", None),
        ]
        assert not directory.exists()  # discarded only AFTER the proof
        assert not sentinel.exists()
        assert world.store.read(world.source_dir)["accessToken"] == ROTATED_ACCESS
    finally:
        _reap_pids(seen.get("supervisor"), seen.get("watchdog"), seen.get("child"))


@pytest.mark.asyncio
async def test_successor_of_an_unenforced_launch_invokes_nothing_until_it_is_proven(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Critique C3 through the production entry point (``tick``): after
    A's unclassified exit a successor B arrives -- past the journaled
    window and the lease on the renewal's clock -- while the launch's
    REAL absolute deadline has not passed. B's recovery kills the
    recorded group, but the ``unenforced`` marker demands an elapsed
    recorded deadline as well: B is refused, typed, with ZERO native
    invocations, nothing settled, and the snapshot, ``.owner`` and the
    marker all retained. Once that deadline has passed the same tick
    converges: A's start settled ``abandoned``, exactly one refresh."""

    world = await _owner_a_loses_its_supervisor_after_go(tmp_path, registry)
    seen = world.seen
    try:
        directory: Path = seen["dir"]
        assert world.launch.real_deadline is not None
        world.clock["now"] = world.renewal_now + timedelta(seconds=200)
        assert _time.time() < world.launch.real_deadline.timestamp()

        report_b, settled, native = await _successor_b_tick(world, registry)
        assert [(g.outcome, g.trigger_invoked) for g in report_b.grants] == [
            ("predecessor_enforcement_unproven", False)
        ]
        assert native.calls == []
        assert settled == []
        retained = (SNAPSHOT_OWNER_FILE, SNAPSHOT_SPAWN_FILE, SNAPSHOT_UNENFORCED_FILE)
        assert all((directory / name).is_file() for name in retained)

        while _time.time() < world.launch.real_deadline.timestamp() + 0.2:
            _time.sleep(0.05)
        world.clock["now"] += timedelta(seconds=200)  # B's own refused claim lapses
        report_b, settled, _ = await _successor_b_tick(world, registry)
        assert [g.outcome for g in report_b.grants] == ["completed"]
        assert settled == [
            ("credential_renewal.trigger_abandoned", "predecessor_start_abandoned"),
            ("credential_renewal.trigger_landed", None),
        ]
        assert not directory.exists()
        assert not world.sentinel.exists()
    finally:
        _reap_pids(seen.get("supervisor"), seen.get("watchdog"), seen.get("child"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "reason", "error_class"),
    [
        (PredecessorStillAlive(()), "predecessor_still_alive", None),
        (
            PredecessorEnforcementUnproven("no usable record"),
            "predecessor_enforcement_unproven",
            None,
        ),
        (
            PermissionError("kill refused"),
            "predecessor_recovery_failed",
            "PermissionError",
        ),
        (psutil.AccessDenied(1), "predecessor_recovery_failed", "AccessDenied"),
    ],
)
async def test_recovery_refusals_are_typed_fail_closed_and_discard_nothing(
    database: Database,
    registry: ProfileRegistry,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    reason: str,
    error_class: str | None,
) -> None:
    """Critique C3 + minor: a recovery pass that leaves something alive,
    cannot produce the proof an ``unenforced`` marker demands, or itself
    fails is a TYPED refusal -- never swallowed (the former bare
    ``except Exception: pass`` fell through to the owner-pid fallback
    and discarded the snapshot). The predecessor's snapshot -- the
    evidence -- is still there afterwards, and nothing is settled."""

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    aggregate_id = f"agg-{reason}-{error_class}"
    intent_id = _seed_pending_started_intent(database, aggregate_id)
    snapshot_dir = owner._snapshot_dir(intent_id)
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    (snapshot_dir / SNAPSHOT_SPAWN_FILE).write_text("{}", encoding="utf-8")
    journal_before = _events(database)

    def fake_recover(directory: Path, **kwargs: object) -> bool:
        raise raised

    monkeypatch.setattr(
        "hermes_orchestrator.credential_renewal.recover_predecessor_launch",
        fake_recover,
    )
    with pytest.raises(_GrantRefused) as info:
        await owner._recover_predecessor_effect(aggregate_id, "token")
    assert (info.value.reason, info.value.error_class) == (reason, error_class)
    assert (snapshot_dir / SNAPSHOT_OWNER_FILE).is_file()
    assert (snapshot_dir / SNAPSHOT_SPAWN_FILE).is_file()
    assert _events(database) == journal_before
    assert trigger.calls == []


@pytest.mark.asyncio
async def test_unexpected_recovery_error_propagates_without_a_discard(
    database: Database, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anything that is not an OS/process error is a programming error:
    it propagates (the tick fails) -- and, exactly like the typed
    refusals, without discarding the evidence first."""

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    intent_id = _seed_pending_started_intent(database, "agg-bug")
    snapshot_dir = owner._snapshot_dir(intent_id)
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")

    def fake_recover(directory: Path, **kwargs: object) -> bool:
        raise KeyError("a bug, not an OS condition")

    monkeypatch.setattr(
        "hermes_orchestrator.credential_renewal.recover_predecessor_launch",
        fake_recover,
    )
    with pytest.raises(KeyError):
        await owner._recover_predecessor_effect("agg-bug", "token")
    assert (snapshot_dir / SNAPSHOT_OWNER_FILE).is_file()


@pytest.mark.asyncio
async def test_recovery_interrupted_before_the_settlement_replays_and_converges(
    database: Database, registry: ProfileRegistry
) -> None:
    """Interrupted external action: a successor's recovery converges
    (nothing alive, the owner fence removed under the lock) but its
    settlement never commits -- here the claim was lost meanwhile; a busy
    database or a crash are the same. The predecessor's journaled owner
    is THIS live process (the ordinary case once an unclassified launch
    leaves its owner running). The launch evidence must survive until the
    settlement commits: discarded before it, the replay found no evidence
    and a live owner pid, and stayed ``predecessor_launch_unproven`` until
    the daemon restarted."""

    import socket

    store, trigger, switches = _standard_world(database, registry)
    owner = _make(database, registry, store=store, trigger=trigger, switches=switches)
    intent_id = _seed_pending_started_intent(
        database,
        "agg-replay",
        owner={"pid": os.getpid(), "host": socket.gethostname(), "session": "x"},
    )
    snapshot_dir = owner._snapshot_dir(intent_id)
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    profiles_module._write_launch_record(
        snapshot_dir / profiles_module.SNAPSHOT_LAUNCH_FILE,
        pid=os.getpid(),
        create_time=psutil.Process(os.getpid()).create_time(),
        intent_id=intent_id,
        deadline=(NOW - timedelta(minutes=5)).isoformat(),
    )
    journal_before = _events(database)

    # Recovery converges; the settlement refuses (this token owns no claim).
    with pytest.raises(_ClaimLost):
        await owner._reconcile_pending_trigger("agg-replay", "not-the-owner", None)
    assert _events(database) == journal_before
    assert not (snapshot_dir / SNAPSHOT_OWNER_FILE).exists()  # fenced all the same
    assert (snapshot_dir / profiles_module.SNAPSHOT_LAUNCH_FILE).is_file()

    # The replay converges again instead of refusing on "no evidence".
    await owner._recover_predecessor_effect("agg-replay", "any-token")


# --------------------------------------------------------------------------
# INFRA-433 (security critique I1): a fresh source's first renewal
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_source_logged_in_inside_the_client_window_still_proves_its_renewal(
    database: Database, registry: ProfileRegistry
) -> None:
    """The source ``max-b`` was logged in 1h ago (the fake artifacts'
    default stamp): the native client, run under a copy that kept that
    stamp, would skip its profile re-fetch and the proof would refuse
    ``unproven_after_trigger`` after a real rotation. The snapshot copy
    carries no ``profileFetchedAt``, so the gated client re-fetches there
    and the renewal completes."""

    store, _, switches = _standard_world(database, registry)
    source_dir = registry.get("max-b").config_dir
    fresh = store.artifacts.map[str(source_dir)].fetched_at
    assert fresh is not None and NOW - fresh < timedelta(hours=24)
    trigger = FakeTrigger(
        store,
        {source_dir: NEW_ACCESS, registry.get("max-c").config_dir: C_NEW_ACCESS},
        native_profile_gate=True,
    )
    report = await _make(
        database, registry, store=store, trigger=trigger, switches=switches
    ).tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    assert store.map[str(source_dir)]["accessToken"] == NEW_ACCESS
    # The live source's artifact is never rewritten by renewal.
    assert store.artifacts.map[str(source_dir)].fetched_at == fresh


def test_the_login_artifact_copy_strips_only_the_profile_stamp(tmp_path: Path) -> None:
    """The production copier (shared by renewal snapshots and the forced
    re-fetch scratch copy) drops ``oauthAccount.profileFetchedAt``, keeps
    every other key, never touches the source, and writes owner-only."""

    from hermes_orchestrator.account_switch import FilesystemLoginArtifactCopier

    source = tmp_path / "source"
    source.mkdir()
    document = {
        "oauthAccount": {"accountUuid": "uuid-FAKE", "profileFetchedAt": 1.0},
        "hasCompletedOnboarding": True,
    }
    raw = json.dumps(document)
    (source / ".claude.json").write_text(raw, encoding="utf-8")
    destination = tmp_path / "copy"
    FilesystemLoginArtifactCopier().copy(source, destination)

    copied = json.loads((destination / ".claude.json").read_text(encoding="utf-8"))
    assert copied == {
        "oauthAccount": {"accountUuid": "uuid-FAKE"},
        "hasCompletedOnboarding": True,
    }
    assert (source / ".claude.json").read_text(encoding="utf-8") == raw
    assert (destination / ".claude.json").stat().st_mode & 0o777 == 0o600
    # No source artifact: nothing copied, not an error.
    FilesystemLoginArtifactCopier().copy(tmp_path / "missing", tmp_path / "empty")
    assert not (tmp_path / "empty" / ".claude.json").exists()


# -- INFRA-433: a snapshot's OWN live item is not a second grant holder --


def _snapshot_root_of(database: Database) -> Path:
    return Path(database.path).resolve().parent / "credential_renewal" / "snapshots"


@pytest.mark.asyncio
async def test_a_settled_snapshot_deletes_its_own_live_item_before_the_directory(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-433 (closes a pre-existing INFRA-388 violation): the
    snapshot directory's live item is ``restore_preserved``'s copy of
    the source's complete credential and, after a landed trigger, holds
    the CURRENT refresh grant. Settlement now deletes it (confirmed)
    before the directory: afterwards the source is the ONE holder of
    its refresh grant and no snapshot vault entry or item remains."""

    store, trigger, switches = _standard_world(database, registry)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    source_dir = str(registry.get("max-b").config_dir)
    (snapshot_dir,) = store.delete_scratch_calls
    assert Path(snapshot_dir).parent == _snapshot_root_of(database)
    assert not Path(snapshot_dir).exists()
    assert not [key for key in store.map if "credential_renewal" in key]
    holders = [
        key
        for key, value in store.map.items()
        if value.get("refreshToken") == DEST_REFRESH
    ]
    assert holders == [source_dir]
    assert store.preserved == {}


@pytest.mark.asyncio
async def test_an_async_stores_snapshot_vault_items_are_deleted_on_settlement(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-434 S1 item 2: the production store's deletes are ``async
    def`` (``SecurityCommandCredentialStore.delete_preserved``/
    ``delete_scratch``). With them, a settled renewal really deletes both
    ephemeral vault items and the snapshot's live item -- awaited, not
    merely called (the doubles record only inside the coroutine body, so
    a call that is never awaited records and deletes nothing: the bug
    the INFRA-434 diagnosis cites at CR:1566). No leaked item holds a
    complete grant; the source is the one holder of its refresh grant."""

    store, trigger, switches = _standard_world(database, registry)
    sync_delete_preserved = store.delete_preserved
    sync_delete_scratch = store.delete_scratch

    async def delete_preserved(account_key: str) -> None:
        await asyncio.sleep(0)
        sync_delete_preserved(account_key)

    async def delete_scratch(config_dir: Path) -> None:
        await asyncio.sleep(0)
        sync_delete_scratch(config_dir)

    store.delete_preserved = delete_preserved  # type: ignore[method-assign]
    store.delete_scratch = delete_scratch  # type: ignore[method-assign]
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)  # "never awaited"
        report = await renewal.tick("demo")

    assert [g.outcome for g in report.grants] == ["completed"]
    assert store.preserve_calls  # the snapshot vault item was written ...
    assert store.preserved == {}  # ... and every vault item is gone
    assert {key for _dir, key in store.preserve_calls} <= set(
        store.delete_preserved_calls
    )
    (snapshot_dir,) = store.delete_scratch_calls
    assert not Path(snapshot_dir).exists() and snapshot_dir not in store.map
    holders = [
        key
        for key, value in store.map.items()
        if value.get("refreshToken") == DEST_REFRESH
    ]
    assert holders == [str(registry.get("max-b").config_dir)]


@pytest.mark.asyncio
async def test_a_failed_snapshot_item_delete_keeps_the_directory_for_the_sweep(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-433: the snapshot directory is the only locator of its live
    item, so it is removed only once that delete is confirmed. A failed
    delete leaves both; the next tick's orphan sweep (the intent is
    settled) deletes the item, then the directory."""

    store, trigger, switches = _standard_world(database, registry)
    renewal = _make(database, registry, store=store, trigger=trigger, switches=switches)

    def failing_delete(config_dir: Path) -> None:
        store.delete_scratch_calls.append(str(config_dir))
        raise RuntimeError("credential store delete failed")

    store.delete_scratch = failing_delete  # type: ignore[method-assign]
    report = await renewal.tick("demo")
    assert [g.outcome for g in report.grants] == ["completed"]
    (snapshot_dir,) = store.delete_scratch_calls
    assert Path(snapshot_dir).is_dir()
    assert store.map[snapshot_dir].get("refreshToken") == DEST_REFRESH

    del store.delete_scratch  # the keychain answers again
    await renewal.tick("demo")
    assert not Path(snapshot_dir).exists()
    assert snapshot_dir not in store.map
    assert list(_snapshot_root_of(database).iterdir()) == []


# -- INFRA-434 S1 (invariant I2): a snapshot write never lands in a canonical store --


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_a_snapshot_root_inside_a_canonical_store_refuses_with_zero_writes(
    database: Database, registry: ProfileRegistry, tmp_path: Path, nested: bool
) -> None:
    """INFRA-434 S1: renewal's snapshot writes (``restore_preserved`` of
    the grant and the login-artifact copy into ``<snapshot_root>/<intent>``)
    are the only renewal writes besides the fenced adopt-back. A snapshot
    root the account registry classifies as canonical (the canonical
    directory itself, or inside it) refuses the grant
    ``canonical_store_protected`` (cause ``snapshot_root_in_canonical_store``)
    through the real ``tick``, before the claim: zero events, zero
    store calls of any kind, the trigger never invoked, nothing created
    under the canonical directory."""

    accounts, canonical_dir, _seat_a_dir, store = _canonical_world(
        database, registry, tmp_path
    )
    switches = FakeSwitches(
        database,
        store,
        registry,
        accounts=accounts,
        identities={str(canonical_dir): (UUID_CANON, FP_CANON)},
    )
    trigger = FakeTrigger(store, {canonical_dir: "must-never-rotate-FAKE"})
    snapshot_root = canonical_dir / "snapshots" if nested else canonical_dir
    renewal = _make(
        database,
        registry,
        store=store,
        trigger=trigger,
        switches=switches,
        accounts=accounts,
        snapshot_root=snapshot_root,  # type: ignore[arg-type]
    )
    canonical_dir.mkdir(parents=True, exist_ok=True)
    tree_before = sorted(str(path) for path in canonical_dir.rglob("*"))
    store_before = {key: dict(value) for key, value in store.map.items()}
    before = _events(database)

    report = await renewal.tick("demo")

    (grant,) = report.grants
    assert (grant.outcome, grant.cause, grant.trigger_invoked) == (
        "canonical_store_protected",
        "snapshot_root_in_canonical_store",
        False,
    )
    assert [seat.outcome for seat in grant.seats] == ["canonical_store_protected"]
    assert _events(database) == before
    assert trigger.calls == [] and switches.calls == []
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.restore_calls == [] and store.delete_preserved_calls == []
    assert store.map == store_before
    assert sorted(str(path) for path in canonical_dir.rglob("*")) == tree_before
