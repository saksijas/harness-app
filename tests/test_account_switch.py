"""INFRA-370: AccountSwitch -- switch a Builder seat's Claude account in
place, by durably preserving its stored credentials and mirroring a
destination account's, while a running session continues uninterrupted.

Every fake here is a NON-secret double: ``FakeCredentialStore`` never
touches a real keychain item or the live state dir, every "token" used
below is an obviously-fake test literal, and every account "email"/
"account id" is an obviously-fake test literal too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import threading
import time as _time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.account_switch import (
    IDENTITY_TURN_ARGV,
    AccountIdentity,
    AccountSwitch,
    AccountSwitchOutcome,
    AccountSwitchRefused,
    AuthStatus,
    ClaudeAuthStatusIdentity,
    ClaudePromptTurnIdentity,
    IdentityTurn,
    _config_dir_fingerprint,
    _credential_version,
    _grant_version,
    _identity_fingerprint,
    _mutation_still_pending,
    identity_turn_environment,
    open_switch_for_cell,
    open_switch_identity_in,
)
from hermes_orchestrator.cells import ProfileCapacityEvidence
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxAdoptionBarrier, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_rotation import remove_cell_from_queue_in
from hermes_orchestrator.profiles import (
    AccountConfig,
    AccountRegistry,
    ProfileRegistry,
    capacity_admission_refusal,
    capacity_model_for_limit_kind,
)
from hermes_orchestrator.work_claims import WorkerBindings
from tests.test_cmux_surfaces import LEAD, FakeAuthStatusCommand, FakePort

SEAT_TOKEN = "seat-access-token-FAKE-0001"
SEAT_REFRESH = "seat-refresh-token-FAKE-0002"
DEST_TOKEN = "dest-access-token-FAKE-0003"
DEST_REFRESH = "dest-refresh-token-FAKE-0004"

# Fake, obviously-test accountUuid values: each profile's LOGIN ARTIFACT
# (``.claude.json`` ``oauthAccount.accountUuid``, the authoritative
# identity, packet 4d) and the running process's own usage-cache record.
SEAT_ACCOUNT_UUID = "seat-account-uuid-FAKE"
DEST_ACCOUNT_UUID = "dest-account-uuid-FAKE"
_ALIAS_LOGIN_UUID = {
    "max-a": SEAT_ACCOUNT_UUID,
    "max-b": DEST_ACCOUNT_UUID,
    "max-c": "c-account-uuid-FAKE",
    "max-d": "d-account-uuid-FAKE",
}

NOW = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
SESSION_ID = "11111111-1111-4111-8111-111111111111"

# Fake, obviously-test account identities (never a real email/org id).
# ``config_directory`` is left ``None`` (the extra identity-probe-match
# check is skipped) except in the dedicated
# ``test_identity_probe_mismatch_refuses`` test, which sets it to an
# intentionally wrong path.
SEAT_IDENTITY = AccountIdentity(
    org_id="org-seat", email="seat-account@example.invalid", config_directory=None
)
DEST_IDENTITY = AccountIdentity(
    org_id="org-dest", email="dest-account@example.invalid", config_directory=None
)
_ALIAS_IDENTITY = {
    "max-a": SEAT_IDENTITY,
    "max-b": DEST_IDENTITY,
    "max-c": AccountIdentity(
        org_id="org-c", email="c-account@example.invalid", config_directory=None
    ),
    "max-d": AccountIdentity(
        org_id="org-d", email="d-account@example.invalid", config_directory=None
    ),
}

# PR2's exact shape (from the lead brief).
PR2_CELL_ID = "68da578c-605a-4d73-a383-632cbe954e00"
PR2_SESSION_ID = "f1a4df62-2659-4d51-ab5c-c9090711ca2e"
PR2_LEAD_REF = CmuxSurfaceRef(
    workspace_uuid="workspace2-0000-4000-8000-000000000002",
    surface_uuid="surface2-00000-4000-8000-000000000002",
)


# --------------------------------------------------------------------------
# Fixtures / shared seeding helpers (adapted from tests/test_cells.py's
# ``_seed_active_cell`` / ``_seed_worker_binding_with_package`` /
# ``_bind_lead_for`` / ``_seed_fable_observation`` -- copied, not
# imported, per the lead brief; read-only reuse of test_cells.py itself).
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
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    loaded = ProfileRegistry.load(path)
    # Every profile is a LOGGED-IN one: its temp ``.claude.json`` carries
    # the login artifact (and, like a freshly authorized profile, no
    # ``cachedUsageUtilization`` until a test or the live process writes
    # one).
    for alias, account_uuid in _ALIAS_LOGIN_UUID.items():
        _write_login_artifact(loaded.get(alias).config_dir, account_uuid)
    return loaded


def _bind_lead_for(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    ref: CmuxSurfaceRef,
    binding_ids: str = "binding-1",
) -> object:
    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: binding_ids,
    )
    return bindings.bind_lead(
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        ref=ref,
    )


def _seed_switchable_cell(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    profile_alias: str = "max-a",
    session_id: str = SESSION_ID,
    state: str = "handoff_required",
    ref: CmuxSurfaceRef = LEAD,
    binding_ids: str = "binding-1",
) -> int:
    """Seed a durable cell shaped exactly like what ``_prove_seat`` re-
    proves: ``project_cells``, an active ``worker_bindings`` generation,
    an active lead ``cmux_surface_bindings`` row, and a ``profile_leases``
    row. Returns the worker generation bound."""

    now = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cell_id, project_key, state, profile_alias, session_id, now, now),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at) "
            "VALUES (?, ?, 'active', ?)",
            (profile_alias, project_key, now),
        )
    binding = WorkerBindings(database, events=EventStore(database)).bind(
        cell_id=cell_id, session_id=session_id, profile_alias=profile_alias
    )
    _bind_lead_for(
        database,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        ref=ref,
        binding_ids=binding_ids,
    )
    return int(binding.generation)


def _seed_capacity_observation(
    database: Database,
    alias: str,
    *,
    state: str,
    observed_at: datetime,
    resets_at: datetime | None = None,
    source: str = "operator_attestation",
    limit_kind: str | None = None,
    model: str = "fable",
) -> None:
    """``model`` defaults to the pre-INFRA-382 literal ``'fable'`` so
    every existing call site keeps writing exactly the row it always
    did. INFRA-382 (Sol correction 64d8dfec packet 2) callers pass
    ``model=capacity_model_for_limit_kind("fable", "session")`` to seed
    a session observation in its own independent dimension instead."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES (?, ?, ?, ?, ?, ?, 'test', ?)",
            (
                alias,
                model,
                state,
                source,
                observed_at.isoformat(),
                resets_at.isoformat() if resets_at else None,
                limit_kind,
            ),
        )


def _seed_child(
    database: Database,
    *,
    session_id: str,
    child_id: str = "child-1",
    state: str = "started",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, stop_observed) "
            "VALUES (?, ?, 1, ?, ?, 1)",
            (session_id, child_id, state, NOW.isoformat()),
        )


def _seed_live_rotation_attempt(
    database: Database, *, cell_id: str, handoff_id: str = "handoff-1"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id) VALUES (?, ?)",
            (cell_id, handoff_id),
        )
        EventStore(database).append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id=handoff_id,
                payload={"cell_id": cell_id, "claim_token": "tok-1"},
            ),
        )


def _seed_dispatch_rotation_row(database: Database, *, cell_id: str) -> None:
    """Mirrors ``cells._request_rotation_in``: a cell merely PARKED in
    the queue (no ownership event), e.g. a capped PR2-shaped seat --
    must NOT trip ``rotation_in_progress``."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id) VALUES (?, NULL)",
            (cell_id,),
        )


def _usage_payload(
    account_uuid: str,
    *,
    fetched_at_ms: float | None = None,
    five_hour_utilization: int = 10,
) -> dict[str, Any]:
    """A ``cachedUsageUtilization`` object shaped exactly like the
    schema confirmed live on 2.1.274 (read-only capture, key names
    only, by the coordinator on their own profile)."""

    return {
        "accountUuid": account_uuid,
        "fetchedAtMs": fetched_at_ms
        if fetched_at_ms is not None
        else _time.time() * 1000,
        "utilization": {
            "five_hour": {
                "utilization": five_hour_utilization,
                "resets_at": "2026-09-17T18:00:00Z",
            },
            "seven_day": {"utilization": 20, "resets_at": "2026-09-24T00:00:00Z"},
            "spend": {
                "percent": 5,
                "severity": "ok",
                "enabled": True,
                "used": {"amount_minor": 100, "currency": "USD", "exponent": 2},
            },
            "extra_usage": {"spend_limit_reached": False},
            "limits": [],
        },
    }


def _meter_usage(
    account_uuid: str,
    *,
    week_percent: int,
    week_resets_at: datetime,
    session_percent: int = 10,
    session_resets_at: datetime | None = None,
    fetched_at_ms: float | None = None,
) -> dict[str, Any]:
    """INFRA-510: a ``cachedUsageUtilization`` object in the live schema
    (``_usage_payload``'s shape) with the two all-models meters set
    explicitly, each carrying a Date-bearing ISO ``resets_at`` -- every
    account's weekly window resets at its own instant."""

    usage = _usage_payload(account_uuid, fetched_at_ms=fetched_at_ms)
    usage["utilization"]["seven_day"] = {
        "utilization": week_percent,
        "resets_at": week_resets_at.isoformat().replace("+00:00", "Z"),
    }
    usage["utilization"]["five_hour"] = {
        "utilization": session_percent,
        "resets_at": (session_resets_at or NOW + timedelta(hours=3)).isoformat(),
    }
    # The Fable-scoped weekly limit, as the live cache lists it.
    usage["utilization"]["limits"] = [
        {
            "kind": "weekly_scoped",
            "scope": {"model": {"display_name": "Fable"}},
            "percent": 100,
            "resets_at": (NOW + timedelta(days=2)).isoformat(),
            "severity": "error",
            "is_active": True,
        }
    ]
    return usage


#: Distinct weekly reset instants per account (the live shape: max-a's
#: week resets Sep 26 21:59Z, max-c's Sep 28).
DEST_WEEK_RESET = NOW + timedelta(days=2, hours=9, minutes=59)
SEAT_WEEK_RESET = NOW + timedelta(days=4, hours=3)


def _write_claude_json(config_dir: Path, **sections: Any) -> None:
    """Merge ``sections`` into a real temp ``<config_dir>/.claude.json``
    (a ``tmp_path`` fixture path -- never the live state dir), keeping
    every other top-level key exactly as the production
    :class:`ClaudeJsonUsageCache` reads them."""

    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / ".claude.json"
    document: dict[str, Any] = {}
    if path.exists():
        document = json.loads(path.read_text(encoding="utf-8"))
    document.update(sections)
    path.write_text(json.dumps(document), encoding="utf-8")


def _write_login_artifact(config_dir: Path, account_uuid: str) -> None:
    """The legitimate login's own record -- ``oauthAccount.accountUuid``
    -- the ONLY identity source the barrier accepts (packet 4d)."""

    _write_claude_json(config_dir, oauthAccount={"accountUuid": account_uuid})


def _read_login_uuid(config_dir: Path) -> str | None:
    path = config_dir / ".claude.json"
    if not path.exists():
        return None
    account = json.loads(path.read_text(encoding="utf-8")).get("oauthAccount")
    value = account.get("accountUuid") if isinstance(account, dict) else None
    return value if isinstance(value, str) else None


def _write_usage_cache(
    config_dir: Path, cached_usage_utilization: Mapping[str, Any]
) -> None:
    """The running process's OWN ``cachedUsageUtilization`` record in the
    real temp ``.claude.json`` (adoption EVIDENCE, never identity) --
    merged, so the profile's login artifact is preserved."""

    _write_claude_json(
        config_dir, cachedUsageUtilization=dict(cached_usage_utilization)
    )


def _read_usage_cache(config_dir: Path) -> dict[str, Any] | None:
    import json as _json

    path = config_dir / ".claude.json"
    if not path.exists():
        return None
    document = _json.loads(path.read_text(encoding="utf-8"))
    value = document.get("cachedUsageUtilization")
    return value if isinstance(value, dict) else None


def _succeeding_barrier(seat_config: Path, destination_config: Path) -> FakeBarrier:
    """A barrier double whose poll succeeds on its FIRST iteration: the
    destination is guaranteed a LOGIN ARTIFACT (``oauthAccount.
    accountUuid``, written with today's fake ``DEST_ACCOUNT_UUID`` when
    the test's registry left none -- never a fabricated usage cache: a
    freshly authorized profile has no ``cachedUsageUtilization`` at
    all, packet 4d), and each poll sleep "catches up" the seat's usage
    cache to that SAME ``accountUuid`` with a strictly fresh
    ``fetchedAtMs`` -- the incumbent process's own adoption evidence
    (INFRA-370 steering point 3), never a bare Keychain-swap
    assumption."""

    if _read_login_uuid(destination_config) is None:
        _write_login_artifact(destination_config, DEST_ACCOUNT_UUID)
    destination_account_uuid = _read_login_uuid(destination_config)
    assert destination_account_uuid is not None

    def _catch_up(_attempt: int) -> None:
        _write_usage_cache(
            seat_config,
            _usage_payload(destination_account_uuid, fetched_at_ms=_time.time() * 1000),
        )

    return FakeBarrier(on_wait=_catch_up)


class FakeCredentialStore:
    """A non-secret in-memory double: keyed by ``str(config_dir)`` /
    ``account_key``, never touches a real keychain item."""

    def __init__(self, initial: Mapping[Path, dict[str, Any]] | None = None) -> None:
        self._stores: dict[str, dict[str, Any]] = {
            str(path): dict(value) for path, value in (initial or {}).items()
        }
        self._preserved: dict[str, dict[str, Any]] = {}
        self.write_calls: list[tuple[str, dict[str, Any]]] = []
        self.scratch_write_calls: list[tuple[str, dict[str, Any]]] = []
        self.preserve_calls: list[tuple[str, str]] = []
        self.restore_calls: list[tuple[str, str]] = []
        self.delete_preserved_calls: list[str] = []
        self.delete_scratch_calls: list[str] = []

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        value = self._stores.get(str(config_dir))
        return dict(value) if value is not None else None

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        access_only = {
            key: value
            for key, value in credential.items()
            if key not in ("refreshToken", "refreshTokenExpiresAt")
        }
        self._stores[str(config_dir)] = access_only
        # INFRA-434 S1: every canonical identity probe mirrors into a
        # Harness-owned scratch copy; those writes are recorded apart
        # from the real stores' (``_scratch_writes``), so ``write_calls``
        # stays the record of writes to canonical and seat stores.
        if Path(config_dir).name.startswith("identity-refetch-"):
            self.scratch_write_calls.append((str(config_dir), dict(access_only)))
            return
        self.write_calls.append((str(config_dir), dict(access_only)))

    def preserve(self, config_dir: Path, account_key: str) -> None:
        current = self._stores.get(str(config_dir))
        if current is None:
            raise RuntimeError("no live credential to preserve")
        existing = self._preserved.get(account_key)
        if existing is not None:
            if existing != current:
                raise RuntimeError(
                    "a differing preserved credential already exists for "
                    "this account; refusing to overwrite a preserved "
                    "identity"
                )
            self.preserve_calls.append((str(config_dir), account_key))
            return
        self._preserved[account_key] = dict(current)
        self.preserve_calls.append((str(config_dir), account_key))

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        value = self._preserved.get(account_key)
        return dict(value) if value is not None else None

    def restore_preserved(self, config_dir: Path, account_key: str) -> None:
        saved = self._preserved.get(account_key)
        if saved is None:
            raise RuntimeError("no preserved credential to restore")
        self._stores[str(config_dir)] = dict(saved)
        self.restore_calls.append((str(config_dir), account_key))

    def delete_preserved(self, account_key: str) -> None:
        self._preserved.pop(account_key, None)
        self.delete_preserved_calls.append(account_key)

    def delete_scratch(self, config_dir: Path) -> None:
        self._stores.pop(str(config_dir), None)
        self.delete_scratch_calls.append(str(config_dir))


def _stamp_login_artifact(config_dir: Path, fetched_at_ms: float) -> None:
    """Simulate what the bounded native prompt turn does to the profile
    it runs under (INFRA-388 B2's evidence, live verification 2026-09-19:
    ``claude -p`` re-fetches the profile; ``auth status`` is passive and
    does NOT): rewrite the login artifact's ``oauthAccount.
    profileFetchedAt``. Only an EXISTING login artifact is stamped -- a
    profile with none stays without one."""

    path = config_dir / ".claude.json"
    if not path.exists():
        return
    document = json.loads(path.read_text(encoding="utf-8"))
    account = document.get("oauthAccount")
    if not isinstance(account, dict) or not account.get("accountUuid"):
        return
    account["profileFetchedAt"] = fetched_at_ms
    document["oauthAccount"] = account
    path.write_text(json.dumps(document), encoding="utf-8")


_ARTIFACT_STAMPS = {"count": 0}


def _next_artifact_stamp_ms() -> float:
    """The default ``profileFetchedAt`` a fake probe writes: strictly
    increasing, one millisecond per probe, starting one second after
    the tests' frozen ``NOW`` -- so every probe provably ADVANCES the
    artifact (correction 71a462c7 packet 1's causal rule) while staying
    within the operation clock's plausibility skew (never a future-dated
    artifact against the frozen ``NOW``)."""

    _ARTIFACT_STAMPS["count"] += 1
    return NOW.timestamp() * 1000 + 1_000 + _ARTIFACT_STAMPS["count"]


class FakeAccountIdentity:
    """A non-secret in-memory double keyed by ``CLAUDE_CONFIG_DIR`` --
    BOTH the ``AccountIdentityPort`` and the ``IdentityTurnPort``,
    modelling the native ``claude`` exactly as the live verification of
    2026-09-19 found it:

    - :meth:`turn` (the bounded ``claude -p`` turn) is the CAUSAL probe:
      a completed turn rewrites the probed profile's login artifact
      (``profileFetchedAt``, :func:`_next_artifact_stamp_ms` by default
      -- strictly advancing per turn, after the tests' frozen ``NOW``);
      a directory whose identity is logged out answers "not logged in"
      and touches nothing. ``refresh_login_artifact=False`` models a
      turn that does NOT rewrite the artifact (the stale-artifact case).
    - :meth:`resolve` (``claude auth status --json``) is PASSIVE: it
      answers the identity fields and never touches the artifact."""

    def __init__(
        self,
        identities: Mapping[str, AccountIdentity],
        *,
        refresh_login_artifact: bool = True,
        stamp: Any = None,
    ) -> None:
        self._identities = dict(identities)
        self._refresh_login_artifact = refresh_login_artifact
        self._stamp = stamp or _next_artifact_stamp_ms
        self.resolve_calls: list[str] = []
        self.turn_calls: list[str] = []

    def _identity_for(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        return self._identities.get(profile_env.get("CLAUDE_CONFIG_DIR", ""))

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        config_dir = profile_env.get("CLAUDE_CONFIG_DIR", "")
        self.turn_calls.append(config_dir)
        identity = self._identity_for(profile_env)
        if identity is not None and not identity.logged_in:
            return IdentityTurn(logged_in=False, failure="not_logged_in")
        if self._refresh_login_artifact:
            _stamp_login_artifact(Path(config_dir), self._stamp())
        return IdentityTurn(logged_in=True)

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        self.resolve_calls.append(profile_env.get("CLAUDE_CONFIG_DIR", ""))
        return self._identity_for(profile_env)


class FakeClock:
    """An injectable monotonic clock for the per-attempt ``Deadline``
    (packet 4e): advanced only by ``_make_switch``'s fake async sleep and
    by :class:`FakeBarrier`'s simulated cmux round trips -- never by
    wall time, so total elapsed is exact and deterministic."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def read(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBarrier:
    """A configurable ``account_switch.AdoptionBarrierPort`` double.

    ``inference_sequence`` is consumed one outcome per call; once
    exhausted, every further call returns ``"healthy"``. ``on_wait`` (if
    set) is called with the 1-based poll number from :meth:`observe_wait`
    -- which ``_make_switch``'s injected async sleep calls once per poll
    sleep -- letting a test simulate the live process's own delayed
    ``.claude.json`` cache update mid-poll. ``deadlines`` records the
    ``Deadline`` each ``bounded_inference`` call received (packet 4e);
    with ``clock`` and ``inference_seconds`` set, each call draws that
    much simulated time from the shared deadline exactly like a real
    cmux round trip, and answers ``"ambiguous"`` once the budget is
    already spent, as the production barrier does.
    """

    def __init__(
        self,
        *,
        auth_status: AuthStatus | None = None,
        inference_sequence: list[str] | None = None,
        on_wait: Any = None,
        clock: FakeClock | None = None,
        inference_seconds: float = 0.0,
    ) -> None:
        self.wait_calls: list[float] = []
        self.auth_status_calls: list[Mapping[str, str]] = []
        self.bounded_calls: list[CmuxSurfaceRef] = []
        self.deadlines: list[Any] = []
        self._clock = clock
        self._inference_seconds = inference_seconds
        self._auth_status = auth_status or AuthStatus(
            logged_in=True,
            auth_method="claude.ai",
            api_provider="firstParty",
            subscription_type="max",
        )
        self._inference_sequence = list(inference_sequence or [])
        self._on_wait = on_wait
        self._wait_count = 0

    def observe_wait(self, seconds: float) -> None:
        self._wait_count += 1
        self.wait_calls.append(seconds)
        if self._on_wait is not None:
            self._on_wait(self._wait_count)

    def auth_status(self, profile_env: Mapping[str, str]) -> AuthStatus:
        self.auth_status_calls.append(dict(profile_env))
        return self._auth_status

    async def bounded_inference(
        self, pane_ref: CmuxSurfaceRef, *, deadline: Any = None
    ) -> str:
        self.bounded_calls.append(pane_ref)
        self.deadlines.append(deadline)
        if deadline is not None and self._clock is not None:
            if deadline.expired:
                return "ambiguous"
            self._clock.advance(min(self._inference_seconds, deadline.remaining()))
        if self._inference_sequence:
            return self._inference_sequence.pop(0)
        return "healthy"


def _make_switch(
    database: Database,
    registry: ProfileRegistry,
    *,
    credential_store: FakeCredentialStore,
    barrier: FakeBarrier,
    account_identity: FakeAccountIdentity | None = None,
    now: datetime = NOW,
    nonce: str = "nonce-1",
    poll_interval_seconds: float = 1.0,
    adoption_poll_deadline_seconds: float = 3.0,
    minimum_mirror_validity: timedelta = timedelta(hours=2),
    nonce_factory: Any = None,
    now_factory: Any = None,
    clock: FakeClock | None = None,
    accounts: AccountRegistry | None = None,
    identity_evidence: Any = None,
    identity_turn: Any = None,
    usage_read: Any = None,
) -> AccountSwitch:
    nonces = iter([nonce, *(f"{nonce}-{i}" for i in range(1, 50))])
    fake_clock = clock or FakeClock()

    async def _sleep(seconds: float) -> None:
        # Packet 4e: the ONLY wait in the adoption path is this awaited
        # sleep -- it advances the injected monotonic clock (so the per-
        # attempt ``Deadline`` is drawn down deterministically), lets the
        # barrier double observe the poll, and yields to the event loop
        # exactly like ``asyncio.sleep`` would. Never ``time.sleep``.
        fake_clock.advance(seconds)
        barrier.observe_wait(seconds)
        await asyncio.sleep(0)

    return AccountSwitch(
        database,
        events=EventStore(database),
        registry=registry,
        credential_store=credential_store,
        barrier=barrier,
        account_identity=account_identity or _default_identity(registry),
        rotation_queue=remove_cell_from_queue_in,
        base_env={},
        poll_interval_seconds=poll_interval_seconds,
        adoption_poll_deadline_seconds=adoption_poll_deadline_seconds,
        minimum_mirror_validity=minimum_mirror_validity,
        now=now_factory or (lambda: now),
        nonce_factory=nonce_factory or (lambda: next(nonces)),
        sleep=_sleep,
        monotonic=fake_clock.read,
        accounts=accounts,
        identity_evidence=identity_evidence,
        identity_turn=identity_turn,
        usage_read=usage_read,
    )


def _default_identity(registry: ProfileRegistry) -> FakeAccountIdentity:
    return FakeAccountIdentity(
        {
            str(registry.get(alias).config_dir): identity
            for alias, identity in _ALIAS_IDENTITY.items()
        }
    )


def _seat_credential(
    refresh: str = SEAT_REFRESH, expires_in: timedelta | None = None
) -> dict[str, Any]:
    # Comfortably past the default 2h minimum-mirror-validity margin, so
    # only a test that deliberately shortens ``expires_in`` exercises the
    # ``token_expiring_soon`` refusal.
    horizon = NOW + (expires_in if expires_in is not None else timedelta(hours=6))
    return {
        "accessToken": SEAT_TOKEN,
        "refreshToken": refresh,
        "expiresAt": int(horizon.timestamp() * 1000),
    }


def _dest_credential(
    refresh: str = DEST_REFRESH, expires_in: timedelta | None = None
) -> dict[str, Any]:
    horizon = NOW + (expires_in if expires_in is not None else timedelta(hours=6))
    return {
        "accessToken": DEST_TOKEN,
        "refreshToken": refresh,
        "expiresAt": int(horizon.timestamp() * 1000),
    }


def _all_event_text(database: Database) -> str:
    rows = database.execute("SELECT payload_json FROM events").fetchall()
    return "\n".join(str(row["payload_json"]) for row in rows)


def _assert_no_new_writes(database: Database, *, event_count_before: int) -> None:
    after = int(database.scalar("SELECT count(*) FROM events"))
    assert after == event_count_before


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


# --------------------------------------------------------------------------
# 1/2: identity refusals -- zero effects
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrong_identity_refuses_with_zero_effects(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id="not-the-real-session",
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "identity_mismatch"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == []
    assert store.preserve_calls == []


@pytest.mark.asyncio
async def test_stale_generation_refuses_with_zero_effects(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation + 1,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "stale_generation"
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_a_granted_cell_refuses_cell_has_grant_with_zero_effects(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-587: a granted cell runs on its grant's credential; a switch
    would move it onto a second account the grant never named."""

    from tests.test_account_grant import record_grant

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    record_grant(
        database,
        project_key="demo",
        cell_id="cell-demo",
        role="builder",
        account_alias="a",
        target="cell",
        previous_account_alias=None,
    )
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "cell_has_grant"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == []
    assert store.preserve_calls == []
    # The real clears: no revoke exists (correction 760829dc packet 8).
    assert "usage limit resets" in str(excinfo.value)
    assert "rotate-lead --cell cell-demo" in str(excinfo.value)
    assert "revoke" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_a_switch_open_before_the_grant_still_resumes_to_completion(
    database: Database, registry: ProfileRegistry
) -> None:
    """A grant recorded mid-switch never strands a fenced cell: the open
    switch finishes through ``resume``, which never checks the grant
    (only ``execute`` calls ``_refuse_granted_cell``)."""

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for
    from tests.test_account_grant import record_grant

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="open-nonce",
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="open-nonce",
    )
    record_grant(
        database,
        project_key="demo",
        cell_id="cell-demo",
        role="builder",
        account_alias="a",
        target="cell",
        previous_account_alias=None,
    )

    outcome = await switch.resume(switch_id)

    assert outcome.ok is True
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    completed = database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'account_switch.completed'"
    )
    assert int(completed) == 1


# --------------------------------------------------------------------------
# children active / rotation in progress -> refuse (zero effects)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_begin_with_started_child_proceeds(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: a helper child runs in the seat's own process tree
    against the same credential store, so it switches with the session.
    ``begin`` with a ``started`` child proceeds through the real entry
    point to completion, and the child's row is left alone."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_child(database, session_id=SESSION_ID, state="started")
    _seed_child(database, session_id=SESSION_ID, child_id="child-2", state="reserved")
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    states = {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION_ID,),
        ).fetchall()
    }
    assert states == {"child-1": "started", "child-2": "reserved"}


@pytest.mark.asyncio
async def test_rotation_in_progress_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_live_rotation_attempt(database, cell_id="cell-demo")
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "rotation_in_progress"
    _assert_no_new_writes(database, event_count_before=before)


@pytest.fixture
def seat_private_world(tmp_path: Path) -> Any:
    """INFRA-406: the registry ``account_switch._build_switch`` composes
    once ``config/seats.yaml`` is enabled -- slots moved onto their
    seat-private directories, with the canonical accounts registered
    separately. All directories are temp directories."""

    from hermes_orchestrator.profiles import load_launch_profiles

    config = tmp_path / "config"
    config.mkdir()
    aliases = ("max-a", "max-b", "max-c", "max-d")
    lines = ["profiles:"]
    accounts = ["accounts:"]
    for alias in aliases:
        legacy = tmp_path / f".claude-{alias}"
        legacy.mkdir()
        canonical = tmp_path / "canonical" / alias
        canonical.mkdir(parents=True)
        lines.append(f"  - {{alias: {alias}, config_dir: {legacy}}}")
        accounts.append(f"  - {{alias: {alias}, config_dir: {canonical}}}")
    (config / "profiles.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (config / "accounts.yaml").write_text(
        "\n".join(accounts) + "\n", encoding="utf-8"
    )
    (config / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {tmp_path / 'seats'}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(config / "profiles.yaml")
    registry = composed.registry
    for alias, account_uuid in _ALIAS_LOGIN_UUID.items():
        directory = registry.get(alias).config_dir
        directory.mkdir(parents=True, exist_ok=True)
        _write_login_artifact(directory, account_uuid)
    account_registry = AccountRegistry.load(
        config / "accounts.yaml", seats=registry
    )
    return type(
        "SeatPrivateWorld",
        (),
        {
            "registry": registry,
            "accounts": account_registry,
            "private": staticmethod(lambda alias: registry.get(alias).config_dir),
            "legacy": staticmethod(
                lambda alias: composed.slots.get(alias).config_dir
            ),
            "canonical": staticmethod(
                lambda alias: account_registry.config_dir("canonical", alias)
            ),
        },
    )


@pytest.mark.asyncio
async def test_a_switch_on_the_derived_registry_writes_only_the_private_seat_dir(
    database: Database, seat_private_world: Any
) -> None:
    """INFRA-406 critique gap (c). Once config/seats.yaml moves a slot,
    the switch must write exactly the directory that slot LAUNCHES from
    -- the seat-private one -- and neither the profiles.yaml directory
    it used to launch from nor the canonical directory holding the
    stored login (INFRA-388's read-only rule) may be written."""

    world = seat_private_world
    registry = world.registry
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = world.private("max-a")
    destination_config = world.private("max-b")
    assert seat_config == registry.get("max-a").config_dir != world.legacy("max-a")
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        accounts=world.accounts,
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    # The ONLY store written is the seat's private directory.
    assert [path for path, _ in store.write_calls] == [str(seat_config)]
    assert store.read(world.legacy("max-a")) is None
    assert store.read(world.canonical("max-a")) is None
    # And both of the other two directories refuse a write outright.
    for protected in (world.legacy("max-a"), world.canonical("max-a")):
        with pytest.raises(AccountSwitchRefused) as excinfo:
            switch._assert_writable_seat_store(protected)
        assert excinfo.value.reason == "canonical_store_protected"
    # The private directory is the one that passes.
    switch._assert_writable_seat_store(seat_config)


@pytest.mark.asyncio
async def test_a_hand_populated_seat_switches_away_twice(
    database: Database, seat_private_world: Any
) -> None:
    """INFRA-413 correction 1d541f3b packet 1, the CONTROL. A seat whose
    stores are populated BY HAND (a complete credential in every private
    directory, which is what a human ``/login`` in each pane leaves)
    switches away from max-a to max-b and then, running max-b's account,
    on to max-c -- through rule 3, from the destination profile's own
    store, unchanged by this correction.

    This is the shape that always worked and hid the defect: the SEEDED
    world (``tests/test_seat_store.py::
    test_a_seeded_seat_can_be_switched_away_from_twice``) holds
    access-only mirrors instead, and its second switch refused
    ``source_credential_unavailable``. Both must pass."""

    world = seat_private_world
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    seat_config = world.private("max-a")
    c_credential = dict(
        _dest_credential(),
        accessToken="c-access-token-FAKE-0011",
        refreshToken="c-refresh-token-FAKE-0012",
    )
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            world.private("max-b"): _dest_credential(),
            world.private("max-c"): c_credential,
        }
    )
    first = await _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, world.private("max-b")),
        accounts=world.accounts,
    ).execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert first.ok and first.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    # What the live process leaves in the seat it now runs.
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)
    identities = {
        str(world.registry.get(alias).config_dir): identity
        for alias, identity in _ALIAS_IDENTITY.items()
    }
    identities[str(seat_config)] = DEST_IDENTITY

    second = await _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, world.private("max-c")),
        accounts=world.accounts,
        account_identity=FakeAccountIdentity(identities),
    ).execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-c",
    )

    assert second.ok and second.phase == "completed"
    assert store.read(seat_config)["accessToken"] == c_credential["accessToken"]
    # Rule 3, unchanged: max-b's own COMPLETE store is the preserved
    # source for the account the seat was running.
    assert [key for _dir, key in store.preserve_calls]
    assert store.preserve_calls[-1][0] == str(world.private("max-b"))
    # Only the seat-private directories were ever written.
    assert {path for path, _ in store.write_calls} == {str(seat_config)}


@pytest.mark.asyncio
async def test_merely_queued_rotation_row_does_not_block(
    database: Database, registry: ProfileRegistry
) -> None:
    """A cell merely parked in ``rotation_queue`` (the ordinary capped-
    seat enqueue) has no OPEN ownership event -- exactly PR2's own
    shape -- and must not trip ``rotation_in_progress``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_dispatch_rotation_row(database, cell_id="cell-demo")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True
    assert outcome.phase == "completed"


# --------------------------------------------------------------------------
# destination unknown/stale/capped -> refuse
# --------------------------------------------------------------------------


async def _switch_to_max_b(
    database: Database, registry: ProfileRegistry, generation: int
) -> tuple[AccountSwitchOutcome, FakeCredentialStore]:
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    return outcome, store


@pytest.mark.asyncio
async def test_destination_without_meter_evidence_is_admitted(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: only an exhausted all-models meter refuses. A
    destination with no usage read and no (or only stale) Fable
    evidence is admitted -- the former ``destination_capacity_unknown``
    no longer exists."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(days=8)
    )

    outcome, _store = await _switch_to_max_b(database, registry, generation)

    assert outcome.ok is True and outcome.phase == "completed"
    verified = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'account_switch.destination_verified'"
    ).fetchone()
    assert json.loads(str(verified["payload_json"]))["capacity_resets_at"] is None


@pytest.mark.asyncio
async def test_destination_fable_exhausted_with_all_models_room_is_admitted(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510 acceptance: a destination whose Fable week is 100% (a
    live durable Fable cap AND the Fable limit at 100% in its own usage
    read) but whose all-models week and session have room is admitted.
    The journaled ``capacity_resets_at`` is the all-models weekly reset
    of the destination's own read."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database,
        "max-b",
        state="capped",
        observed_at=NOW - timedelta(minutes=5),
        resets_at=NOW + timedelta(days=2),
        limit_kind="fable",
    )
    _write_usage_cache(
        registry.get("max-b").config_dir,
        _meter_usage(
            DEST_ACCOUNT_UUID, week_percent=82, week_resets_at=DEST_WEEK_RESET
        ),
    )

    outcome, store = await _switch_to_max_b(database, registry, generation)

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read(registry.get("max-a").config_dir)["accessToken"] == DEST_TOKEN
    verified = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'account_switch.destination_verified'"
    ).fetchone()
    payload = json.loads(str(verified["payload_json"]))
    assert datetime.fromisoformat(payload["capacity_resets_at"]) == DEST_WEEK_RESET


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("week_percent", "session_percent", "meter"),
    [(100, 10, "all-models weekly"), (40, 100, "session")],
)
async def test_destination_all_models_meter_exhausted_refuses_with_zero_writes(
    database: Database,
    registry: ProfileRegistry,
    week_percent: int,
    session_percent: int,
    meter: str,
) -> None:
    """INFRA-510 acceptance: an exhausted all-models weekly or session
    meter in the destination account's usage read refuses
    ``destination_capped`` inside ``begin``, before any write -- no
    ``begun`` row, no open switch, no store call -- even with a fresh
    Fable ``available`` attestation on the alias."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    _write_usage_cache(
        registry.get("max-b").config_dir,
        _meter_usage(
            DEST_ACCOUNT_UUID,
            week_percent=week_percent,
            week_resets_at=DEST_WEEK_RESET,
            session_percent=session_percent,
            session_resets_at=NOW + timedelta(hours=2),
        ),
    )
    before = _event_count(database)
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "destination_capped"
    assert f"{meter} limit is exhausted until" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store.write_calls == [] and store.preserve_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("capped_alias", ["max-b", "max-d"])
async def test_destination_monthly_spend_cap_refuses_with_zero_writes(
    database: Database, registry: ProfileRegistry, capped_alias: str
) -> None:
    """Merger 11276617 P3: a live monthly-spend cap -- a hard account-
    level cap with no reset, outside the usage meters -- on the
    destination (``max-b``) or on a seat running its account (``max-d``,
    linked) refuses ``destination_capped`` with zero writes, even with
    all-models room."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _link_max_b_and_max_d(database)
    _seed_capacity_observation(
        database,
        capped_alias,
        state="capped",
        observed_at=NOW - timedelta(hours=1),
        limit_kind="monthly_spend",
    )
    _write_usage_cache(
        registry.get("max-b").config_dir,
        _meter_usage(
            DEST_ACCOUNT_UUID, week_percent=20, week_resets_at=DEST_WEEK_RESET
        ),
    )
    before = _event_count(database)
    store = FakeCredentialStore()
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "destination_capped"
    assert "monthly-spend capped" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store.write_calls == [] and store.preserve_calls == []


@pytest.mark.asyncio
async def test_destination_meter_exhausted_before_its_reset_only(
    database: Database, registry: ProfileRegistry
) -> None:
    """A 100% all-models week whose own reset instant has passed is no
    longer exhausted: the window cycled, so the destination is
    admitted."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _write_usage_cache(
        registry.get("max-b").config_dir,
        _meter_usage(
            DEST_ACCOUNT_UUID,
            week_percent=100,
            week_resets_at=NOW - timedelta(minutes=1),
        ),
    )

    outcome, _store = await _switch_to_max_b(database, registry, generation)

    assert outcome.ok is True and outcome.phase == "completed"


# --------------------------------------------------------------------------
# same account (by real account identity, not token hash) -> refuse
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_same_account_refuses_by_account_identity(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    store = FakeCredentialStore(
        {
            # Deliberately DIFFERENT tokens -- proves the refusal comes
            # from account identity, never a token-hash comparison.
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    same_account_identity = FakeAccountIdentity(
        {
            str(registry.get("max-a").config_dir): SEAT_IDENTITY,
            str(registry.get("max-b").config_dir): SEAT_IDENTITY,
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=same_account_identity,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "same_account"
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_account_identity_unavailable_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    no_identity = FakeAccountIdentity({})  # resolves nothing for either alias
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=no_identity,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "account_identity_unavailable"
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_identity_probe_mismatch_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-370 steering point 2's extra identity check: the probe's
    OWN ``configDirectory`` must agree with the profile it was launched
    against. A double that reports a WRONG ``config_directory`` for the
    seat is caught before ``same_account`` or anything else runs."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    mismatched_identity = FakeAccountIdentity(
        {
            str(registry.get("max-a").config_dir): AccountIdentity(
                org_id="org-seat",
                email="seat-account@example.invalid",
                config_directory="/not/the/real/config/dir",
            ),
            str(registry.get("max-b").config_dir): DEST_IDENTITY,
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=mismatched_identity,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "identity_probe_mismatch"
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_same_account_by_usage_cache_uuid_refuses_in_barrier(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-370 steering point 2's second, process-written same-account
    source: a pre-switch usage cache whose ``accountUuid`` already
    matches the destination's is caught in the barrier phase (after
    ``adopt_store`` already wrote the mirror) and rolls back exactly
    like any other refusal."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    _write_usage_cache(seat_config, _usage_payload(DEST_ACCOUNT_UUID))
    _write_usage_cache(destination_config, _usage_payload(DEST_ACCOUNT_UUID))
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "same_account"
    # The store was rolled back to the seat's original credential.
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN


# --------------------------------------------------------------------------
# preserved-item move/restore round trip
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adopt_preserves_original_seat_credential_exactly(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    original_seat_credential = _seat_credential()
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    account_key = SEAT_IDENTITY.fingerprint()
    assert account_key is not None
    preserved = store.read_preserved(account_key)
    assert preserved == original_seat_credential  # complete, refresh grant included
    # The seat's LIVE store is the access-only destination mirror.
    live = store.read(seat_config)
    assert live["accessToken"] == DEST_TOKEN
    assert "refreshToken" not in live
    # The destination profile's own store was never touched.
    assert store.read(registry.get("max-b").config_dir)["accessToken"] == DEST_TOKEN


@pytest.mark.asyncio
async def test_preserve_refuses_a_differing_existing_preserved_item(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    account_key = SEAT_IDENTITY.fingerprint()
    assert account_key is not None
    # A DIFFERENT credential already preserved under this exact account.
    store._preserved[account_key] = {
        "accessToken": "some-other-stale-token",
        "refreshToken": "some-other-stale-refresh",
        "expiresAt": 0,
    }
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "preserved_credential_conflict"
    # INFRA-535 part B: nothing proves this COMPLETE item stale, so it is
    # still refused -- naming the supported clearing command.
    assert "account-switch retire-preserved --alias max-a" in str(excinfo.value)
    assert store.delete_preserved_calls == []
    # Nothing was overwritten: the seat's live store is unchanged.
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN


# --------------------------------------------------------------------------
# store adoption then barrier fail -> rollback (preserved item restored);
# replay retries the barrier without duplicate adoption
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_barrier_failure_restores_preserved_then_a_new_switch_succeeds(
    database: Database, registry: ProfileRegistry
) -> None:
    """A barrier failure rolls the seat store back to its preserved
    original and -- critique F3 -- closes the switch (``abandoned``) in
    the same operation, so the fence lifts: a resume of it is a zero-
    write replay and a NEW ``execute`` (a fresh switch id) adopts and
    completes."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    # The pane classifies as still capped every poll -- the barrier can
    # never observe a usage-cache match either, since we never mutate the
    # seat's .claude.json in this test.
    failing_barrier = FakeBarrier(inference_sequence=["capped", "capped", "capped"])
    switch = _make_switch(
        database, registry, credential_store=store, barrier=failing_barrier
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "barrier_failed"
    assert excinfo.value.terminal == "abandoned"

    # The rollback restored the seat's original credential; the cell is
    # untouched (still handoff_required, never CAS'd to active); the
    # switch is closed (F3) so the cell is no longer fenced.
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") is None
    adoptions_before_replay = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.store_adopted'"
        )
    )
    assert adoptions_before_replay == 1

    # Resuming the abandoned switch is a zero-write replay.
    before = _event_count(database)
    replay_switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    replay = await replay_switch.resume(switch_id)
    assert replay.phase == "abandoned" and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN

    # A NEW switch (a fresh id) begins, adopts and completes: a barrier
    # that succeeds this time, plus the live process "catching up" the
    # seat's usage cache to the destination's.
    second = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        nonce="second-attempt",
    )
    outcome = await second.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True
    assert outcome.replay is False
    assert outcome.switch_id != switch_id
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    adoptions_after_replay = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.store_adopted'"
        )
    )
    # Exactly one MORE real adoption (the store was rolled back to the
    # seat's own account, so re-adopting the destination is a genuine
    # second action, not a duplicate of a still-current one).
    assert adoptions_after_replay == 2
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )


@pytest.mark.asyncio
async def test_replay_of_already_adopted_store_does_not_rewrite(
    database: Database, registry: ProfileRegistry
) -> None:
    """Once ``store_adopted`` is durably journaled -- and nothing rolled
    it back since -- a resume's ``adopt_store`` phase is a pure no-op:
    no second preserve/write pair, even before the barrier itself has
    run for this attempt (INFRA-370: comparing the seat's live
    credential VERSION against a stale ``evidence`` snapshot would
    wrongly re-trigger adoption once ``refresh_mirror`` has moved the
    mirror on; the guard is event-history-based instead, see
    ``account_switch._store_currently_adopted``)."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "no-rewrite-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)

    store.write_calls.clear()
    store.preserve_calls.clear()

    resumed = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    await resumed.resume(switch_id)

    assert store.write_calls == []
    assert store.preserve_calls == []


# --------------------------------------------------------------------------
# barrier proving via the usage cache (INFRA-370 steering point 3)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_barrier_proves_via_usage_cache_not_just_a_swapped_store(
    database: Database, registry: ProfileRegistry
) -> None:
    """An immediate Keychain swap alone must never be treated as
    adoption: the FIRST poll (before the live process has caught up)
    still shows the pre-switch usage cache and must keep polling rather
    than complete immediately."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    _write_usage_cache(destination_config, _usage_payload(DEST_ACCOUNT_UUID))

    catch_up_at_attempt = 3

    def _catch_up(attempt: int) -> None:
        if attempt >= catch_up_at_attempt:
            _write_usage_cache(
                seat_config,
                _usage_payload(DEST_ACCOUNT_UUID, fetched_at_ms=_time.time() * 1000),
            )

    barrier = FakeBarrier(on_wait=_catch_up)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        adoption_poll_deadline_seconds=5.0,
        poll_interval_seconds=1.0,
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True
    assert len(barrier.wait_calls) >= catch_up_at_attempt


@pytest.mark.asyncio
async def test_barrier_fails_when_usage_cache_never_catches_up(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    _write_usage_cache(destination_config, _usage_payload(DEST_ACCOUNT_UUID))
    # Never catches up.
    barrier = FakeBarrier()
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        adoption_poll_deadline_seconds=3.0,
        poll_interval_seconds=1.0,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "barrier_failed"
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN  # restored


# --------------------------------------------------------------------------
# expiry refusal + refresh_mirror
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_refuses_when_mirrored_token_expires_too_soon(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            # Expires in 30 minutes -- inside the 2h minimum margin.
            destination_config: _dest_credential(expires_in=timedelta(minutes=30)),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "token_expiring_soon"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert f"refresh-mirror --switch-id {switch_id}" in str(excinfo.value)
    # The barrier already proved adoption and journaled it -- only the
    # completion is refused.
    adopted = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.adopted'"
        )
    )
    assert adopted == 1
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )

    # The switch is stuck exactly here: ``adopted`` but not ``bound``.
    # Two rescue paths exist from this state (each its own dedicated
    # test): ``refresh_mirror`` (residual follow-up --
    # ``test_refresh_mirror_rescues_a_switch_stuck_expiring_soon``) and
    # ``abandon`` (``test_abandon_after_adopted_restores_original_and_
    # closes_fence``).


@pytest.mark.asyncio
async def test_refresh_mirror_is_zero_write_when_already_current(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    before = _event_count(database)
    refreshed = await switch.refresh_mirror(outcome.switch_id)
    assert refreshed.phase == "mirror_current"
    assert refreshed.replay is True
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_refresh_mirror_before_adoption_refuses_not_adopted(
    database: Database, registry: ProfileRegistry
) -> None:
    """Security-critique fix (defect 1): a switch that only reached
    ``begun`` has never preserved the seat's original credential --
    ``refresh_mirror`` must never write the destination mirror over it.
    Mirrors ``/private/tmp/infra370-probe/probe_refresh_mirror_early.py``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    original_seat_credential = _seat_credential()
    store = FakeCredentialStore({seat_config: dict(original_seat_credential)})
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "early-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.refresh_mirror(switch_id)

    assert excinfo.value.reason == "not_adopted"
    assert store.write_calls == []
    assert store.preserve_calls == []
    # The seat's original credential is completely untouched.
    assert store.read(seat_config) == original_seat_credential


@pytest.mark.asyncio
async def test_refresh_mirror_after_completion_mirrors_a_rotated_token(
    database: Database, registry: ProfileRegistry
) -> None:
    """The legitimate post-completion use: days after a switch
    completed, the destination account's own store rotates to a new
    token -- ``refresh_mirror`` re-mirrors it onto the seat, re-proving
    the seat's identity and the destination's account fingerprint
    first."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    store._stores[str(destination_config)] = {
        "accessToken": "dest-access-token-FAKE-rotated",
        "refreshToken": DEST_REFRESH,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    refreshed = await switch.refresh_mirror(outcome.switch_id)

    assert refreshed.ok is True
    assert refreshed.phase == "mirror_refreshed"
    assert store.read(seat_config)["accessToken"] == "dest-access-token-FAKE-rotated"
    assert "refreshToken" not in store.read(seat_config)
    mirror_events = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.mirror_refreshed'"
        )
    )
    assert mirror_events == 1


@pytest.mark.asyncio
async def test_refresh_mirror_refuses_when_destination_account_changed(
    database: Database, registry: ProfileRegistry
) -> None:
    """The destination alias no longer names the account ``bound``
    recorded (e.g. it was re-provisioned onto a different real
    account) -- ``refresh_mirror`` refuses rather than mirroring a
    different account's credential onto the seat."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    account_identity = _default_identity(registry)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=account_identity,
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    # The destination alias now resolves to a DIFFERENT account.
    account_identity._identities[str(destination_config)] = AccountIdentity(
        org_id="org-new-owner",
        email="new-owner@example.invalid",
        config_directory=None,
    )
    store._stores[str(destination_config)] = {
        "accessToken": "dest-access-token-FAKE-new-owner",
        "refreshToken": "dest-refresh-token-FAKE-new-owner",
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    store.write_calls.clear()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.refresh_mirror(outcome.switch_id)

    assert excinfo.value.reason == "destination_account_changed"
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_refresh_mirror_rescues_a_switch_stuck_expiring_soon(
    database: Database, registry: ProfileRegistry
) -> None:
    """The residual follow-up's required rescue path: a switch stuck at
    ``bind``'s ``token_expiring_soon`` refusal (``adopted`` but not yet
    ``bound``) -- ``refresh_mirror`` accepts it (only ``adopted``
    exists, verified against ``destination_verified``'s recorded
    fingerprint, since ``bound`` does not exist yet), re-mirrors a
    fresh long-lived token, and a following ``resume`` proceeds
    straight to ``bind`` and completes exactly once."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            destination_config: _dest_credential(expires_in=timedelta(minutes=30)),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "token_expiring_soon"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    events = switch._switch_events(switch_id)
    assert any(e.event_type == "account_switch.adopted" for e in events)
    assert not any(e.event_type == "account_switch.bound" for e in events)

    store._stores[str(destination_config)] = {
        "accessToken": "dest-access-token-FAKE-refreshed",
        "refreshToken": DEST_REFRESH,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    refreshed = await switch.refresh_mirror(switch_id)

    assert refreshed.ok is True
    assert refreshed.phase == "mirror_refreshed"
    assert store.read(seat_config)["accessToken"] == "dest-access-token-FAKE-refreshed"
    mirror_events = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.mirror_refreshed'"
        )
    )
    assert mirror_events == 1

    completed = await switch.resume(switch_id)

    assert completed.ok is True
    assert completed.phase == "completed"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    completed_events = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.completed'"
        )
    )
    assert completed_events == 1
    adopted_events = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.adopted'"
        )
    )
    assert adopted_events == 1  # the barrier never re-ran

    # A further resume is a zero-write replay.
    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)


# --------------------------------------------------------------------------
# crash before bind -> resume completes bind exactly once
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_before_bind_resume_completes_once(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    # Drive prove/fence/verify/adopt/barrier by hand, stopping BEFORE
    # ``_bind`` -- simulating a crash right after ``adopted`` journaled.
    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "crash-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    events = switch._switch_events(switch_id)
    await switch._run_barrier(switch_id, identity, events)

    completed_before = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.completed'"
        )
    )
    assert completed_before == 0
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )

    # Fresh service instance over the same database resumes and binds.
    fresh = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True
    assert outcome.replay is False
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    completed_after = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.completed'"
        )
    )
    assert completed_after == 1
    adopted_events = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.adopted'"
        )
    )
    assert adopted_events == 1  # the barrier never re-ran

    # A further resume is a zero-write replay.
    before = _event_count(database)
    replay_outcome = await fresh.resume(switch_id)
    assert replay_outcome.ok is True
    assert replay_outcome.replay is True
    _assert_no_new_writes(database, event_count_before=before)


# --------------------------------------------------------------------------
# completed switch replay -> zero writes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_completed_switch_replay_is_zero_write(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    before = _event_count(database)
    replay_outcome = await switch.resume(outcome.switch_id)
    assert replay_outcome.ok is True
    assert replay_outcome.replay is True
    _assert_no_new_writes(database, event_count_before=before)


# --------------------------------------------------------------------------
# security-critique fix, defect 2: _begin refuses a SECOND concurrent
# switch on the same cell, checked inside its own transaction
# --------------------------------------------------------------------------


def test_second_sequential_begin_on_same_cell_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    """Two sequential ``_begin`` calls for the same cell (e.g. a retried
    dispatch/operator request, or a duplicate that never saw the first
    switch's ``begun`` event) -- the second refuses ``switch_in_progress``
    with zero writes. Mirrors ``probe_double_begin.py``."""

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    store = FakeCredentialStore({registry.get("max-a").config_dir: _seat_credential()})
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )

    switch_id_1 = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="actor-1",
    )
    switch._begin(
        switch_id_1,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="actor-1",
    )
    before = _event_count(database)

    switch_id_2 = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-c",
        nonce="actor-2",
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        switch._begin(
            switch_id_2,
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
            nonce="actor-2",
        )

    assert excinfo.value.reason == "switch_in_progress"
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") == switch_id_1
    begun_rows = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = 'account_switch.begun' "
        "AND json_extract(payload_json, '$.cell_id') = 'cell-demo'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in begun_rows] == [switch_id_1]


def test_two_connections_racing_begin_only_one_wins(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Two REAL, separate sqlite connections to the SAME database file,
    each driving its own ``AccountSwitch._begin`` for the same cell at
    the same time -- ``BEGIN IMMEDIATE``'s write lock (plus the
    ``busy_timeout`` PRAGMA) serializes them, and the loser's own
    transaction-local re-read of ``open_switch_for_cell`` sees the
    winner's already-committed row: exactly one wins."""

    import threading

    db_path = tmp_path / "state.db"
    seed_database = Database.open(db_path)
    try:
        generation = _seed_switchable_cell(seed_database, profile_alias="max-a")
        for alias in ("max-b", "max-c"):
            _seed_capacity_observation(
                seed_database,
                alias,
                state="available",
                observed_at=NOW - timedelta(minutes=5),
            )
    finally:
        seed_database.close()

    from hermes_orchestrator.account_switch import _switch_id_for

    store = FakeCredentialStore()
    switch_id_a = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="racer-a",
    )
    switch_id_b = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-c",
        nonce="racer-b",
    )
    start_barrier = threading.Barrier(2)
    outcomes: dict[str, str] = {}

    def _attempt(key: str, switch_id: str, nonce: str, dest: str) -> None:
        # sqlite3 connections are thread-affine: opened AND used entirely
        # within this one worker thread.
        database = Database.open(db_path)
        try:
            switch = _make_switch(
                database, registry, credential_store=store, barrier=FakeBarrier()
            )
            start_barrier.wait()
            try:
                switch._begin(
                    switch_id,
                    cell_id="cell-demo",
                    session_id=SESSION_ID,
                    worker_generation=generation,
                    source_alias="max-a",
                    destination_alias=dest,
                    nonce=nonce,
                )
                outcomes[key] = "ok"
            except AccountSwitchRefused as error:
                outcomes[key] = error.reason
        finally:
            database.close()

    thread_a = threading.Thread(
        target=_attempt, args=("a", switch_id_a, "racer-a", "max-b")
    )
    thread_b = threading.Thread(
        target=_attempt, args=("b", switch_id_b, "racer-b", "max-c")
    )
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)

    assert sorted(outcomes.values()) == ["ok", "switch_in_progress"]
    verify_database = Database.open(db_path)
    try:
        begun_rows = verify_database.execute(
            "SELECT aggregate_id FROM events WHERE event_type = 'account_switch.begun'"
        ).fetchall()
        assert len(begun_rows) == 1
    finally:
        verify_database.close()


# --------------------------------------------------------------------------
# security-critique fix, defect 3: crash between the external write and
# the store_adopted commit converges on resume; abandon()
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_between_external_write_and_store_adopted_converges(
    database: Database, registry: ProfileRegistry
) -> None:
    """A crash that lands AFTER ``write_access_only`` actually ran but
    BEFORE the ``store_adopted`` event commits must never deadlock: the
    ``store_adopt_intended`` event journaled before the external write
    lets resume recognize "the write already happened" and complete
    only the durable commit -- WITHOUT calling ``preserve()`` again
    (which would otherwise compare the preserved original against the
    now-mirrored live credential and wrongly refuse
    ``preserved_credential_conflict`` forever). Mirrors
    ``probe_adopt_crash.py``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original_seat_credential = _seat_credential()
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "crash-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)

    # Simulate a crash: explode ONLY the final store_adopted append,
    # AFTER preserve()/write_access_only() (and the store_adopt_intended
    # append, a DIFFERENT event type) already ran.
    orig_append = switch._events.append

    def _exploding_append(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.store_adopted":
            raise RuntimeError("SIMULATED CRASH before store_adopted commits")
        return orig_append(connection, event_input)

    switch._events.append = _exploding_append  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="SIMULATED CRASH"):
            await switch._adopt_store(switch_id, identity, evidence, events)
    finally:
        switch._events.append = orig_append  # type: ignore[method-assign]

    # The external write DID happen; only the durable commit is missing.
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert store.read_preserved(evidence.seat_account_fingerprint) == (
        original_seat_credential
    )
    events_after_crash = switch._switch_events(switch_id)
    assert any(
        e.event_type == "account_switch.store_adopt_intended"
        for e in events_after_crash
    )
    assert not any(
        e.event_type == "account_switch.store_adopted" for e in events_after_crash
    )
    store.preserve_calls.clear()  # the one, legitimate pre-crash call

    # RESUME as a fresh process would: completes the missing commit,
    # never calls preserve() again, never raises
    # preserved_credential_conflict.
    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True
    assert outcome.phase == "completed"
    assert store.preserve_calls == []  # never called again post-crash
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    store_adopted_count = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.store_adopted'"
        )
    )
    assert store_adopted_count == 1


@pytest.mark.asyncio
async def test_adopt_store_resume_when_external_write_never_happened(
    database: Database, registry: ProfileRegistry
) -> None:
    """A crash that lands BEFORE ``write_access_only`` ever ran (the
    ``store_adopt_intended`` intent was journaled, but the seat's live
    credential is still its ORIGINAL fingerprint -- neither the
    recorded destination fingerprint nor anything else) falls through
    to the ORDINARY preserve+write path: ``preserve()`` is a no-op
    (the preserved item already matches the seat's current, untouched
    credential), the external write runs for the first time, and
    exactly ONE ``store_adopted`` event is ever journaled."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original_seat_credential = _seat_credential()
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "no-write-crash-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)

    # Simulate a crash exactly AT the external write: preserve() and
    # the store_adopt_intended journal both already ran, but the write
    # itself never completes -- the seat's live credential stays its
    # ORIGINAL.
    orig_write_access_only = store.write_access_only
    write_calls = {"n": 0}

    def _crashing_write_access_only(config_dir: Path, credential: Any) -> None:
        write_calls["n"] += 1
        if write_calls["n"] == 1:
            raise RuntimeError("SIMULATED CRASH during the external write")
        return orig_write_access_only(config_dir, credential)

    store.write_access_only = _crashing_write_access_only  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="SIMULATED CRASH"):
            await switch._adopt_store(switch_id, identity, evidence, events)
    finally:
        store.write_access_only = orig_write_access_only  # type: ignore[method-assign]

    # The external write never happened; the seat is untouched.
    assert store.read(seat_config) == original_seat_credential
    events_after_crash = switch._switch_events(switch_id)
    assert any(
        e.event_type == "account_switch.store_adopt_intended"
        for e in events_after_crash
    )
    assert not any(
        e.event_type == "account_switch.store_adopted" for e in events_after_crash
    )
    store.preserve_calls.clear()  # the one, legitimate pre-crash call

    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True
    assert outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    store_adopted_count = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'account_switch.store_adopted'"
        )
    )
    assert store_adopted_count == 1


@pytest.mark.asyncio
async def test_adopt_store_resume_refuses_when_seat_credential_tampered(
    database: Database, registry: ProfileRegistry
) -> None:
    """The seat's live credential, on resume, is NEITHER the recorded
    destination fingerprint NOR the preserved original -- some third,
    unexpected value (tampering, or an unrelated process writing to
    the store in between). Packet 3a's source-side check -- the live
    seat store must still be the exact version ``destination_verified``
    froze -- refuses ``source_account_changed`` BEFORE any credential
    write (the preservation included), rather than silently
    overwriting whatever the preserved item holds; zero further writes
    (no new event beyond the original intent)."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original_seat_credential = _seat_credential()
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "tampered-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)

    orig_write_access_only = store.write_access_only

    def _crashing_write_access_only(config_dir: Path, credential: Any) -> None:
        raise RuntimeError("SIMULATED CRASH during the external write")

    store.write_access_only = _crashing_write_access_only  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="SIMULATED CRASH"):
            await switch._adopt_store(switch_id, identity, evidence, events)
    finally:
        store.write_access_only = orig_write_access_only  # type: ignore[method-assign]
    store.preserve_calls.clear()  # the one, legitimate pre-crash call
    before = _event_count(database)

    # Something else -- tampering, an unrelated process -- overwrites
    # the seat's live credential with a THIRD, unexpected value: not
    # the recorded destination fingerprint, not the preserved original.
    store._stores[str(seat_config)] = {
        "accessToken": "tampered-access-token-FAKE",
        "refreshToken": "tampered-refresh-token-FAKE",
        "expiresAt": int((NOW + timedelta(hours=1)).timestamp() * 1000),
    }

    # INFRA-388: the tampered contents are not a verifiable login (the
    # seat's fresh probe resolves nothing), so the production resume
    # refuses the typed ``seat_store_changed`` -- nothing superseded,
    # nothing restored, the pending intent kept for reconciliation.
    unverifiable = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=FakeAccountIdentity({str(destination_config): DEST_IDENTITY}),
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await unverifiable.resume(switch_id)

    assert excinfo.value.reason == "seat_store_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.preserve_calls == [] and store.write_calls == []
    # The tampered value is untouched -- never silently overwritten.
    assert store.read(seat_config)["accessToken"] == "tampered-access-token-FAKE"
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    # The preserved original is untouched too.
    assert (
        store.read_preserved(evidence.seat_account_fingerprint)
        == original_seat_credential
    )


@pytest.mark.asyncio
async def test_abandon_before_adoption_restores_nothing_and_closes_fence(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    store = FakeCredentialStore({registry.get("max-a").config_dir: _seat_credential()})
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    # The destination store is empty, so ``verify_destination`` refuses --
    # AFTER ``begun`` was journaled, so the fence is still durably open
    # (a capacity refusal, by contrast, now refuses inside ``_begin`` with
    # zero writes -- see ``test_destination_capacity_missing_refuses``).
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "destination_store_unavailable"

    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None

    abandoned = await switch.abandon(switch_id, by="operator", reason="test cleanup")

    assert abandoned.ok is True
    assert abandoned.phase == "abandoned"
    assert open_switch_for_cell(database, "cell-demo") is None
    # Idempotent replay.
    before = _event_count(database)
    replay = await switch.abandon(switch_id, by="operator", reason="test cleanup")
    assert replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_abandon_after_store_adopted_restores_the_preserved_original(
    database: Database, registry: ProfileRegistry
) -> None:
    """Abandoning a switch that already durably adopted the mirror (but
    never passed the barrier) restores the seat's preserved original
    credential and releases the fence."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original_seat_credential = _seat_credential()
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(),
        }
    )
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "abandon-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN

    abandoned = await switch.abandon(switch_id, by="operator", reason="giving up")

    assert abandoned.ok is True
    assert store.read(seat_config) == original_seat_credential
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_abandon_after_adopted_restores_original_and_closes_fence(
    database: Database, registry: ProfileRegistry
) -> None:
    """Residual follow-up: abandon is now ALLOWED after the barrier
    passed (``account_switch.adopted``) as long as ``bind`` never ran --
    the rescue path an operator can choose instead of
    ``refresh_mirror`` for a switch stuck at ``bind``'s
    ``token_expiring_soon`` refusal. It restores the seat's preserved
    original credential and leaves the cell exactly as it was found
    (still ``handoff_required``), and closes the dispatch/rotation
    fence."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original_seat_credential = _seat_credential()
    # A destination token that expires too soon to complete ``bind`` --
    # leaves the switch stuck AFTER ``adopted`` without ever completing.
    store = FakeCredentialStore(
        {
            seat_config: dict(original_seat_credential),
            destination_config: _dest_credential(expires_in=timedelta(minutes=30)),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "token_expiring_soon"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN  # still mirrored

    abandoned = await switch.abandon(switch_id, by="operator", reason="giving up")

    assert abandoned.ok is True
    assert abandoned.phase == "abandoned"
    assert store.read(seat_config) == original_seat_credential
    assert open_switch_for_cell(database, "cell-demo") is None
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )


@pytest.mark.asyncio
async def test_abandon_refuses_a_completed_switch(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.abandon(outcome.switch_id, by="operator", reason="too late")

    assert excinfo.value.reason == "already_completed"


# --------------------------------------------------------------------------
# security-critique fix, defect 4: _bind re-proves the seat inside its
# own transaction before appending bound/completed
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_refuses_when_session_mutated_between_barrier_and_bind(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "mutated-session-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    events = switch._switch_events(switch_id)
    await switch._run_barrier(switch_id, identity, events)
    events = switch._switch_events(switch_id)

    # The session mutates underneath the switch between the barrier and
    # bind (e.g. a real rotation/reset the fence should have prevented,
    # but this proves bind's OWN backstop rather than relying only on
    # the fence).
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
            ("99999999-9999-4999-8999-999999999999",),
        )

    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch._bind(switch_id, identity, evidence, events)

    assert excinfo.value.reason == "identity_mismatch"
    _assert_no_new_writes(database, event_count_before=before)
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )


@pytest.mark.asyncio
async def test_bind_refuses_when_cell_state_changed_between_barrier_and_bind(
    database: Database, registry: ProfileRegistry
) -> None:
    """The cell's session/profile are untouched, but its STATE left
    both ``active`` and ``handoff_required`` between the barrier and
    bind (e.g. a dead-lead sweep marked it ``failed`` concurrently) --
    ``_bind``'s own re-proof refuses ``cell_state_changed`` with zero
    writes, distinct from the ``identity_mismatch`` session/profile
    case."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "mutated-state-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    events = switch._switch_events(switch_id)
    await switch._run_barrier(switch_id, identity, events)
    events = switch._switch_events(switch_id)

    # The cell's state leaves both live states -- session/profile stay
    # exactly as proven.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'failed' WHERE cell_id = 'cell-demo'",
        )

    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch._bind(switch_id, identity, evidence, events)

    assert excinfo.value.reason == "cell_state_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )


class _ForcedZeroRowcountCursor:
    """Wraps a real ``sqlite3.Cursor``, reporting ``rowcount == 0`` no
    matter what the real cursor says -- everything else (``fetchone``,
    ``fetchall``, ...) passes through untouched."""

    def __init__(self, real_cursor: Any) -> None:
        self._real = real_cursor

    @property
    def rowcount(self) -> int:
        return 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _ForcedZeroRowcountConnection:
    """Wraps a real ``sqlite3.Connection``; forces exactly the FIRST
    statement containing ``trigger_sql_substring`` to report
    ``rowcount == 0`` (the ``_bind`` CAS's defense-in-depth branch,
    otherwise unreachable within one ``BEGIN IMMEDIATE`` transaction --
    nothing else can write ``project_cells`` between the guard SELECT
    and this UPDATE on the same connection). Every other statement --
    including the SELECT that already proved the identity/state this
    UPDATE assumes -- executes for real, unmodified."""

    def __init__(self, real_connection: Any, *, trigger_sql_substring: str) -> None:
        self._real = real_connection
        self._trigger = trigger_sql_substring
        self.triggered = False

    def execute(self, sql: str, params: Any = ()) -> Any:
        cursor = self._real.execute(sql, params)
        if not self.triggered and self._trigger in sql:
            self.triggered = True
            return _ForcedZeroRowcountCursor(cursor)
        return cursor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@pytest.mark.asyncio
async def test_bind_cell_state_changed_rowcount_guard_fires(
    database: Database, registry: ProfileRegistry
) -> None:
    """Direct coverage of ``_bind``'s defense-in-depth ``cas.rowcount ==
    0`` branch: structurally unreachable through real execution (the
    guard SELECT and this UPDATE run on the same connection inside one
    transaction, so nothing else can write ``project_cells`` in
    between), so this forces the branch with a connection double that
    reports ``rowcount == 0`` for that ONE statement while every real
    read (including the guard SELECT proving handoff_required) and
    write still executes normally -- proving the branch, when it
    somehow fires, correctly refuses with zero further writes and
    leaves the cell exactly as the (real, successful) CAS left it."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "rowcount-guard-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    events = switch._switch_events(switch_id)
    await switch._run_barrier(switch_id, identity, events)
    events = switch._switch_events(switch_id)
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )

    real_transaction = database.transaction

    @contextlib.contextmanager
    def _forcing_transaction() -> Any:
        with real_transaction() as connection:
            yield _ForcedZeroRowcountConnection(
                connection,
                trigger_sql_substring="UPDATE project_cells SET state = 'active'",
            )

    database.transaction = _forcing_transaction  # type: ignore[method-assign]
    try:
        with pytest.raises(AccountSwitchRefused) as excinfo:
            await switch._bind(switch_id, identity, evidence, events)
    finally:
        database.transaction = real_transaction  # type: ignore[method-assign]

    assert excinfo.value.reason == "cell_state_changed"
    # The forced-lying UPDATE actually ran (and would have succeeded),
    # but raising inside the transaction rolled the WHOLE thing back --
    # the cell is durably unchanged, still handoff_required.
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'account_switch.bound'"
        )
        == 0
    )


# --------------------------------------------------------------------------
# security-critique fix, defect 5: the python -m entry point
# --------------------------------------------------------------------------


def _fake_switch_factory(
    database: Database,
    registry: ProfileRegistry,
    store: FakeCredentialStore,
    barrier: FakeBarrier,
) -> Any:
    def factory(args: Any) -> AccountSwitch:
        return _make_switch(database, registry, credential_store=store, barrier=barrier)

    return factory


def test_main_begin_prints_a_receipt_and_exits_zero(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.account_switch import main

    database = Database.open(tmp_path / "state.db")
    try:
        generation = _seed_switchable_cell(database, profile_alias="max-a")
        seat_config = registry.get("max-a").config_dir
        destination_config = registry.get("max-b").config_dir
        _seed_capacity_observation(
            database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
        )
        store = FakeCredentialStore(
            {seat_config: _seat_credential(), destination_config: _dest_credential()}
        )
        factory = _fake_switch_factory(
            database,
            registry,
            store,
            _succeeding_barrier(seat_config, destination_config),
        )

        exit_code = main(
            [
                "begin",
                "--cell-id",
                "cell-demo",
                "--session-id",
                SESSION_ID,
                "--worker-generation",
                str(generation),
                "--source-alias",
                "max-a",
                "--destination-alias",
                "max-b",
            ],
            factory=factory,
        )

        assert exit_code == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["ok"] is True
        assert printed["phase"] == "completed"
        assert printed["cell_id"] == "cell-demo"
        for secret in (SEAT_TOKEN, SEAT_REFRESH, DEST_TOKEN, DEST_REFRESH):
            assert secret not in json.dumps(printed)
    finally:
        database.close()


def test_main_exits_one_on_typed_refusal(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.account_switch import main

    database = Database.open(tmp_path / "state.db")
    try:
        generation = _seed_switchable_cell(database, profile_alias="max-a")
        _write_usage_cache(
            registry.get("max-b").config_dir,
            _meter_usage(
                DEST_ACCOUNT_UUID, week_percent=100, week_resets_at=DEST_WEEK_RESET
            ),
        )
        store = FakeCredentialStore()
        factory = _fake_switch_factory(database, registry, store, FakeBarrier())

        exit_code = main(
            [
                "begin",
                "--cell-id",
                "cell-demo",
                "--session-id",
                SESSION_ID,
                "--worker-generation",
                str(generation),
                "--source-alias",
                "max-a",
                "--destination-alias",
                "max-b",
            ],
            factory=factory,
        )

        assert exit_code == 1
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["ok"] is False
        assert printed["reason"] == "destination_capped"
    finally:
        database.close()


def test_main_resume_and_abandon_subcommands(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for, main

    database = Database.open(tmp_path / "state.db")
    try:
        generation = _seed_switchable_cell(database, profile_alias="max-a")
        _seed_capacity_observation(
            database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
        )
        store = FakeCredentialStore(
            {registry.get("max-a").config_dir: _seat_credential()}
        )
        factory = _fake_switch_factory(database, registry, store, FakeBarrier())
        switch = factory(None)

        _prove_seat(
            database,
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
        )
        nonce = "main-nonce"
        switch_id = _switch_id_for(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
            nonce=nonce,
        )
        switch._begin(
            switch_id,
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
            nonce=nonce,
        )

        resume_exit = main(["resume", "--switch-id", switch_id], factory=factory)
        assert resume_exit == 1  # the destination credential store is empty
        capsys.readouterr()

        abandon_exit = main(
            [
                "abandon",
                "--switch-id",
                switch_id,
                "--by",
                "operator",
                "--reason",
                "cli test",
            ],
            factory=factory,
        )
        assert abandon_exit == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["ok"] is True
        assert printed["phase"] == "abandoned"
        assert open_switch_for_cell(database, "cell-demo") is None
    finally:
        database.close()


def test_main_refresh_mirror_subcommand(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Security re-critique item 4: dedicated ``refresh-mirror``
    subcommand coverage through ``main`` -- a completed switch whose
    destination later rotates its token, re-mirrored via the CLI."""

    from hermes_orchestrator.account_switch import main

    database = Database.open(tmp_path / "state.db")
    try:
        generation = _seed_switchable_cell(database, profile_alias="max-a")
        seat_config = registry.get("max-a").config_dir
        destination_config = registry.get("max-b").config_dir
        _seed_capacity_observation(
            database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
        )
        store = FakeCredentialStore(
            {seat_config: _seat_credential(), destination_config: _dest_credential()}
        )
        factory = _fake_switch_factory(
            database,
            registry,
            store,
            _succeeding_barrier(seat_config, destination_config),
        )

        begin_exit = main(
            [
                "begin",
                "--cell-id",
                "cell-demo",
                "--session-id",
                SESSION_ID,
                "--worker-generation",
                str(generation),
                "--source-alias",
                "max-a",
                "--destination-alias",
                "max-b",
            ],
            factory=factory,
        )
        assert begin_exit == 0
        begun_printed = json.loads(capsys.readouterr().out.strip())
        switch_id = begun_printed["switch_id"]
        assert begun_printed["phase"] == "completed"

        # The destination rotates its own token later.
        store._stores[str(destination_config)] = {
            "accessToken": "dest-access-token-FAKE-rotated-via-cli",
            "refreshToken": DEST_REFRESH,
            "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
        }

        refresh_exit = main(
            ["refresh-mirror", "--switch-id", switch_id], factory=factory
        )

        assert refresh_exit == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["ok"] is True
        assert printed["phase"] == "mirror_refreshed"
        assert (
            store.read(seat_config)["accessToken"]
            == "dest-access-token-FAKE-rotated-via-cli"
        )
        for secret in (SEAT_TOKEN, SEAT_REFRESH, DEST_TOKEN, DEST_REFRESH):
            assert secret not in json.dumps(printed)
    finally:
        database.close()


def test_main_maps_unknown_switch_id_to_a_typed_receipt(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Security re-critique item 4: ``resume``/``refresh-mirror``/
    ``abandon`` each raise a plain ``ValueError`` (not
    ``AccountSwitchRefused``) for an unrecognized ``switch_id`` -- ``main``
    maps every one of them to the documented JSON refusal receipt under
    the typed reason ``unknown_switch`` with exit 1, never a raw
    traceback, and the receipt carries no credential material."""

    from hermes_orchestrator.account_switch import main

    database = Database.open(tmp_path / "state.db")
    try:
        store = FakeCredentialStore()
        factory = _fake_switch_factory(database, registry, store, FakeBarrier())
        bogus_switch_id = "0" * 64

        for command, extra_args in (
            ("resume", []),
            ("refresh-mirror", []),
            ("abandon", ["--by", "operator", "--reason", "cleanup"]),
        ):
            exit_code = main(
                [command, "--switch-id", bogus_switch_id, *extra_args],
                factory=factory,
            )
            captured = capsys.readouterr().out.strip()

            assert exit_code == 1, command
            printed = json.loads(captured)
            assert printed["ok"] is False
            assert printed["reason"] == "unknown_switch"
            assert bogus_switch_id in printed["detail"]
            for secret in (SEAT_TOKEN, SEAT_REFRESH, DEST_TOKEN, DEST_REFRESH):
                assert secret not in captured
    finally:
        database.close()


# --------------------------------------------------------------------------
# restart consistency: fresh service over the same DB resumes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_consistency_fresh_service_resumes(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    first = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "restart-nonce"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    first._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )

    # A brand-new AccountSwitch instance (a fresh process, same
    # Database) resumes the switch purely from durable state.
    second = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await second.resume(switch_id)

    assert outcome.ok is True
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )


# --------------------------------------------------------------------------
# no credentials (or raw account identity) in any event/receipt
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_credentials_leak_into_events_or_outcome(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    text = _all_event_text(database)
    for secret in (
        SEAT_TOKEN,
        SEAT_REFRESH,
        DEST_TOKEN,
        DEST_REFRESH,
        SEAT_IDENTITY.email,
        DEST_IDENTITY.email,
        SEAT_IDENTITY.org_id,
        DEST_IDENTITY.org_id,
    ):
        assert secret not in text
    for field in outcome.__dataclass_fields__:
        value = getattr(outcome, field)
        assert SEAT_TOKEN not in str(value)
        assert DEST_TOKEN not in str(value)
        assert SEAT_IDENTITY.email not in str(value)


@pytest.mark.asyncio
async def test_no_credentials_leak_on_barrier_failure(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert SEAT_TOKEN not in str(excinfo.value)
    assert DEST_TOKEN not in str(excinfo.value)
    text = _all_event_text(database)
    for secret in (SEAT_TOKEN, SEAT_REFRESH, DEST_TOKEN, DEST_REFRESH):
        assert secret not in text


# --------------------------------------------------------------------------
# end to end: capped PR2-shaped seat -> switch -> cell active, rotation
# queue row gone, capacity view shows the seat available, subsequent
# cap on the seat alias records both aliases (account-fingerprint group)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_pr2_shaped_capped_seat_switch(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(
        database,
        cell_id=PR2_CELL_ID,
        project_key="pr2",
        profile_alias="max-d",
        session_id=PR2_SESSION_ID,
        state="handoff_required",
        ref=PR2_LEAD_REF,
        binding_ids="pr2-binding-1",
    )
    # PR2's own shape: monthly-spend capped and parked (not owned) in
    # the rotation queue.
    _seed_capacity_observation(
        database,
        "max-d",
        state="capped",
        observed_at=NOW - timedelta(minutes=10),
        source="provider_limit",
        limit_kind="monthly_spend",
    )
    _seed_dispatch_rotation_row(database, cell_id=PR2_CELL_ID)
    _seed_capacity_observation(
        database, "max-a", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-d").config_dir
    destination_config = registry.get("max-a").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id=PR2_CELL_ID,
        session_id=PR2_SESSION_ID,
        worker_generation=generation,
        source_alias="max-d",
        destination_alias="max-a",
    )

    assert outcome.ok is True
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (PR2_CELL_ID,)
        )
        == "active"
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM rotation_queue WHERE cell_id = ?", (PR2_CELL_ID,)
        )
        == 0
    )
    evidence = ProfileCapacityEvidence(database)
    seat_view = evidence.latest("max-d", "fable")
    assert seat_view is not None
    assert seat_view.state == "available"
    assert seat_view.source == "operator_attestation"

    # A subsequent cap on the SEAT alias (max-d) is discoverable through
    # the account-fingerprint group as capping the destination too.
    assert evidence.linked_aliases("max-d") == frozenset({"max-a"})
    assert evidence.linked_aliases("max-a") == frozenset({"max-d"})
    assert evidence.account_fingerprint("max-d") == evidence.account_fingerprint(
        "max-a"
    )


# --------------------------------------------------------------------------
# Sol correction da84180a, packet 1 (shared subscriptions allowed; one
# capacity predicate; same-store mutation guard)
# --------------------------------------------------------------------------

CELL2_REF = CmuxSurfaceRef(
    workspace_uuid="44444444-4444-4444-8444-444444444444",
    surface_uuid="44444444-4444-4444-8444-555555555555",
)
SESSION_2 = "22222222-2222-4222-8222-222222222222"


def _seed_second_switchable_cell(
    database: Database, *, profile_alias: str, cell_id: str = "cell-two"
) -> int:
    return _seed_switchable_cell(
        database,
        cell_id=cell_id,
        project_key="other",
        profile_alias=profile_alias,
        session_id=SESSION_2,
        state="active",
        ref=CELL2_REF,
        binding_ids="binding-2",
    )


def _begin_only(
    switch: AccountSwitch,
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    generation: int,
    source_alias: str,
    destination_alias: str,
    nonce: str,
) -> str:
    """Journal ONLY ``account_switch.begun`` for a cell, through the
    production ``_begin`` (its own proofs included)."""

    from hermes_orchestrator.account_switch import _switch_id_for

    switch_id = _switch_id_for(
        cell_id=cell_id,
        session_id=session_id,
        worker_generation=generation,
        source_alias=source_alias,
        destination_alias=destination_alias,
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id=cell_id,
        session_id=session_id,
        worker_generation=generation,
        source_alias=source_alias,
        destination_alias=destination_alias,
        nonce=nonce,
    )
    return switch_id


@pytest.mark.asyncio
async def test_switch_onto_an_account_another_lane_uses_is_allowed(
    database: Database, registry: ProfileRegistry
) -> None:
    """User policy (packet 1 as revised): shared subscriptions across
    lanes are PERMITTED. A live lane already running on ``max-b`` (its
    own active cell + lease) never makes ``max-b`` an ineligible switch
    destination for another cell -- the switch completes."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_second_switchable_cell(database, profile_alias="max-b")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    # The other lane's occupancy of max-b is untouched.
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-two'")
        == "active"
    )
    assert (
        database.scalar(
            "SELECT project_key FROM profile_leases WHERE profile_alias = 'max-b'"
        )
        == "other"
    )


@pytest.mark.asyncio
async def test_switch_allowed_when_another_open_switch_only_reads_the_destination(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1c is about WRITERS: another open switch that merely
    mirrors FROM the same destination store (read-only) never blocks."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    generation_two = _seed_second_switchable_cell(database, profile_alias="max-c")
    for alias in ("max-b",):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    other_id = _begin_only(
        switch,
        database,
        cell_id="cell-two",
        session_id=SESSION_2,
        generation=generation_two,
        source_alias="max-c",
        destination_alias="max-b",
        nonce="reader",
    )
    assert open_switch_for_cell(database, "cell-two") == other_id

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"


@pytest.mark.asyncio
async def test_switch_refuses_while_another_open_switch_mutates_the_same_store(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1c: the real hazard is two writers on one store. An open
    switch adopting a mirror INTO ``max-a``'s store (cell-two: max-a ->
    max-b ... i.e. its SOURCE is max-a) fences (1) a switch whose
    destination is that same store and (2) a switch that would write
    the store the other one reads. Both refuse ``store_in_use`` with
    zero writes."""

    generation = _seed_switchable_cell(database, profile_alias="max-c")
    generation_two = _seed_second_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-a", "max-b", "max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    store = FakeCredentialStore(
        {
            registry.get(alias).config_dir: _seat_credential()
            for alias in ("max-a", "max-b", "max-c", "max-d")
        }
    )
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    # cell-two's open switch WRITES max-a's store (source) and READS
    # max-b's (destination).
    _begin_only(
        switch,
        database,
        cell_id="cell-two",
        session_id=SESSION_2,
        generation=generation_two,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="writer",
    )
    before = _event_count(database)

    # (1) our destination is the store being adopted into.
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-c",
            destination_alias="max-a",
        )
    assert excinfo.value.reason == "store_in_use"
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None

    # (2) our SOURCE (max-c) is not involved, but re-seat cell-demo on
    # max-b -- the store cell-two's switch is mirroring from -- and a
    # switch that would overwrite max-b refuses too.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET profile_alias = 'max-b' "
            "WHERE cell_id = 'cell-demo'"
        )
        connection.execute(
            "UPDATE worker_bindings SET profile_alias = 'max-b' "
            "WHERE cell_id = 'cell-demo'"
        )
        connection.execute(
            "UPDATE cmux_surface_bindings SET profile_alias = 'max-b' "
            "WHERE cell_id = 'cell-demo'"
        )
        connection.execute(
            "UPDATE profile_leases SET profile_alias = 'max-b' "
            "WHERE profile_alias = 'max-c'"
        )
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-b",
            destination_alias="max-d",
        )
    assert excinfo.value.reason == "store_in_use"
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store.write_calls == [] and store.restore_calls == []


@pytest.mark.asyncio
async def test_switch_refuses_while_another_open_switch_preserves_the_same_account(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1c, account level: the preserved-credential vault is keyed
    by the SEAT's account fingerprint. Two seats on the SAME underlying
    account (max-a and max-c here, one shared subscription) may both run
    -- but while one switch has verified (and is about to preserve/
    restore) that account's item, a second switch of the same account
    refuses ``store_in_use``. Critique F4: through ``execute`` that
    refusal now lands inside ``_begin``'s transaction -- no ``begun``
    row, no fence; the check at ``_verify_destination`` remains as
    defense in depth for a switch whose ``begun`` carries no fingerprint
    (driven here through ``_begin`` directly)."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    generation_two = _seed_second_switchable_cell(database, profile_alias="max-c")
    for alias in ("max-b", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-c").config_dir: _seat_credential(refresh="c-refresh"),
            registry.get("max-b").config_dir: _dest_credential(),
            registry.get("max-d").config_dir: _dest_credential(),
        }
    )
    shared = FakeAccountIdentity(
        {
            str(registry.get("max-a").config_dir): SEAT_IDENTITY,
            str(registry.get("max-c").config_dir): SEAT_IDENTITY,  # same account
            str(registry.get("max-b").config_dir): DEST_IDENTITY,
            str(registry.get("max-d").config_dir): _ALIAS_IDENTITY["max-d"],
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=shared,
    )
    first_id = _begin_only(
        switch,
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="first",
    )
    events = switch._switch_events(first_id)
    await switch._verify_destination(
        first_id, switch._identity_from_events(events), events
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-two",
            session_id=SESSION_2,
            worker_generation=generation_two,
            source_alias="max-c",
            destination_alias="max-d",
        )

    assert excinfo.value.reason == "store_in_use"
    assert first_id in str(excinfo.value)
    # F4: refused before the fence -- nothing journaled for cell-two.
    assert open_switch_for_cell(database, "cell-two") is None
    assert store.preserve_calls == [] and store.write_calls == []

    # Defense in depth: a ``begun`` row without a seat fingerprint (the
    # fence taken directly, as before F4) is still refused at its own
    # verification, with only the fence journaled.
    second_id = _begin_only(
        switch,
        database,
        cell_id="cell-two",
        session_id=SESSION_2,
        generation=generation_two,
        source_alias="max-c",
        destination_alias="max-d",
        nonce="second",
    )
    second_events = switch._switch_events(second_id)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch._verify_destination(
            second_id, switch._identity_from_events(second_events), second_events
        )
    assert excinfo.value.reason == "store_in_use"
    assert first_id in str(excinfo.value)
    assert [e.event_type for e in switch._switch_events(second_id)] == [
        "account_switch.begun"
    ]
    assert store.preserve_calls == [] and store.write_calls == []


def _selector_for(database: Database, registry: ProfileRegistry) -> Any:
    from hermes_orchestrator.profiles import ProfileHealth, ProfilePool

    pool = ProfilePool(
        registry,
        now=lambda: NOW,
        capacity_evidence=ProfileCapacityEvidence(database),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


def _begin_argv(generation: int, destination: str) -> list[str]:
    return [
        "begin",
        "--cell-id",
        "cell-demo",
        "--session-id",
        SESSION_ID,
        "--worker-generation",
        str(generation),
        "--source-alias",
        "max-a",
        "--destination-alias",
        destination,
    ]


def test_elapsed_reset_candidate_via_selector_and_cli(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Packet 1b's durable elapsed-reset rule (``profiles.
    CapacityObservation``: a capped observation whose horizon passed
    evidences availability AS OF that horizon, subject to the same
    freshness bar) still governs ``ProfilePool.
    eligible_switch_destinations``. INFRA-510 moved the account-switch
    CLI off the Fable family onto the all-models meters, so the two
    deliberately differ on stale Fable evidence:

    - horizon passed 1 minute ago (fresh): selector offers max-b AND the
      CLI switch completes;
    - horizon passed 8 days ago (stale): the selector still excludes
      max-b, while the CLI -- judging only all-models exhaustion, of
      which there is none -- completes the switch.
    """

    from hermes_orchestrator.account_switch import main

    # Fresh elapsed reset -> admitted identically.
    fresh_db = Database.open(tmp_path / "fresh" / "state.db")
    try:
        generation = _seed_switchable_cell(fresh_db, profile_alias="max-a")
        _seed_capacity_observation(
            fresh_db,
            "max-b",
            state="capped",
            observed_at=NOW - timedelta(days=9),
            resets_at=NOW - timedelta(minutes=1),
        )
        assert _selector_for(fresh_db, registry).eligible_switch_destinations(
            "max-a"
        ) == ("max-b",)
        seat_config = registry.get("max-a").config_dir
        destination_config = registry.get("max-b").config_dir
        store = FakeCredentialStore(
            {seat_config: _seat_credential(), destination_config: _dest_credential()}
        )
        factory = _fake_switch_factory(
            fresh_db,
            registry,
            store,
            _succeeding_barrier(seat_config, destination_config),
        )
        assert main(_begin_argv(generation, "max-b"), factory=factory) == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["phase"] == "completed"
    finally:
        fresh_db.close()

    # Stale elapsed reset -> the selector excludes, the switch proceeds.
    stale_db = Database.open(tmp_path / "stale" / "state.db")
    try:
        generation = _seed_switchable_cell(stale_db, profile_alias="max-a")
        _seed_capacity_observation(
            stale_db,
            "max-b",
            state="capped",
            observed_at=NOW - timedelta(days=20),
            resets_at=NOW - timedelta(days=8),
        )
        assert _selector_for(stale_db, registry).eligible_switch_destinations(
            "max-a"
        ) == ()
        seat_config = registry.get("max-a").config_dir
        destination_config = registry.get("max-b").config_dir
        # The fresh half's completed switch left the seat's cache on the
        # destination account; the seat is back on its own account here.
        _write_usage_cache(
            seat_config,
            _usage_payload(SEAT_ACCOUNT_UUID, fetched_at_ms=_time.time() * 1000 - 1),
        )
        store = FakeCredentialStore(
            {seat_config: _seat_credential(), destination_config: _dest_credential()}
        )
        factory = _fake_switch_factory(
            stale_db,
            registry,
            store,
            _succeeding_barrier(seat_config, destination_config),
        )
        assert main(_begin_argv(generation, "max-b"), factory=factory) == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["phase"] == "completed"
    finally:
        stale_db.close()


def _link_max_b_and_max_d(database: Database) -> None:
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.bound",
                aggregate_type="account_switch",
                aggregate_id="earlier-switch",
                payload={
                    "seat_alias": "max-b",
                    "destination_alias": "max-d",
                    "account_fingerprint": "feedfacefeedface",
                    "credential_version": "0000000000000000",
                },
            ),
        )


@pytest.mark.asyncio
async def test_linked_seat_all_models_exhaustion_refuses_the_destination(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: the destination account's meters are read from every
    seat directory running that account, not only the destination's
    own. ``max-d`` runs max-b's account (a completed switch linked
    them); its newer usage read shows the all-models week exhausted, so
    the operation refuses ``destination_capped`` with zero writes even
    though max-b's own older read had room."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _link_max_b_and_max_d(database)
    _write_usage_cache(
        registry.get("max-b").config_dir,
        _meter_usage(
            DEST_ACCOUNT_UUID,
            week_percent=60,
            week_resets_at=DEST_WEEK_RESET,
            fetched_at_ms=_time.time() * 1000 - 3_600_000,
        ),
    )
    _write_usage_cache(
        registry.get("max-d").config_dir,
        _meter_usage(
            "d-account-uuid-FAKE",
            week_percent=100,
            week_resets_at=DEST_WEEK_RESET,
            fetched_at_ms=_time.time() * 1000,
        ),
    )
    before = _event_count(database)
    switch = _make_switch(
        database,
        registry,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "destination_capped"
    assert "all-models weekly limit is exhausted" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_linked_fable_cap_no_longer_refuses_the_operation(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: a live Fable cap on a linked alias still excludes
    max-b from the pool selector (unchanged), but the account switch
    judges only all-models exhaustion and proceeds past admission."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-d", state="capped", observed_at=NOW - timedelta(minutes=5)
    )
    _link_max_b_and_max_d(database)
    assert _selector_for(database, registry).eligible_switch_destinations(
        "max-a"
    ) == ()

    outcome, _store = await _switch_to_max_b(database, registry, generation)

    assert outcome.ok is True and outcome.phase == "completed"


# --------------------------------------------------------------------------
# INFRA-382 (Sol correction 64d8dfec packet 2): a native session cap is its
# own durable capacity dimension -- it never supersedes an independently
# active weekly-Fable/monthly-spend cap (own or through a durable link),
# and it blocks by itself, through the exact same linkage, until its own
# exact reset.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_linked_session_cap_refused_identically_by_selector_and_operation(
    database: Database, registry: ProfileRegistry
) -> None:
    """Mirrors ``test_linked_cap_refused_identically_by_selector_and_
    operation`` exactly, but the linked alias's live cap is a SESSION
    observation (its own ``(profile_alias, model)`` slot), never the
    base ``'fable'`` slot -- proving the shared predicate (``profiles.
    capacity_admission_refusal``) and the pool selector both see
    through the durable alias->account link into the session dimension
    too, exactly as they already do for the base one."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    # max-d's OWN base ("fable") evidence admits it -- realistic (every
    # registered alias is probed) and isolates the refusal to the
    # additive session dimension this test targets, never the base
    # family's unrelated "missing evidence" rule.
    _seed_capacity_observation(
        database, "max-d", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    session_reset = NOW + timedelta(minutes=30)
    _seed_capacity_observation(
        database,
        "max-d",
        state="capped",
        observed_at=NOW - timedelta(minutes=5),
        resets_at=session_reset,
        limit_kind="session",
        model=capacity_model_for_limit_kind("fable", "session"),
    )
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.bound",
                aggregate_type="account_switch",
                aggregate_id="earlier-switch",
                payload={
                    "seat_alias": "max-b",
                    "destination_alias": "max-d",
                    "account_fingerprint": "feedfacefeedface",
                    "credential_version": "0000000000000000",
                },
            ),
        )

    assert _selector_for(database, registry).eligible_switch_destinations(
        "max-a"
    ) == ()
    before = _event_count(database)
    switch = _make_switch(
        database,
        registry,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "destination_capped"
    assert "linked account 'max-d'" in str(excinfo.value)
    assert "session-capped" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None

    # Past the session cap's own reset: the link no longer refuses
    # anything (max-d carries no OTHER live family), so max-b is
    # switchable to again -- from both the selector and the operation.
    after_reset = session_reset + timedelta(minutes=1)
    assert "max-b" in _selector_for(database, registry).eligible_switch_destinations(
        "max-a", now=after_reset
    )


@pytest.mark.asyncio
async def test_session_cap_on_destination_refuses_until_its_own_reset(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: a destination carrying BOTH a live weekly-Fable cap and
    a live durable session cap is refused on the session cap alone (the
    session meter is one of the two all-models meters); once the
    session reset has passed, the still-live Fable cap no longer
    refuses the switch."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database,
        "max-b",
        state="capped",
        observed_at=NOW - timedelta(minutes=5),
        resets_at=NOW + timedelta(days=3),
        limit_kind="fable",
    )
    session_reset = NOW + timedelta(minutes=10)
    _seed_capacity_observation(
        database,
        "max-b",
        state="capped",
        observed_at=NOW - timedelta(minutes=5),
        resets_at=session_reset,
        limit_kind="session",
        model=capacity_model_for_limit_kind("fable", "session"),
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "destination_capped"
    assert "session-capped until" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)

    switch._now = lambda: session_reset + timedelta(minutes=1)  # type: ignore[method-assign]
    with pytest.raises(AccountSwitchRefused) as past_reset:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    # Admitted: the next refusal is the empty fake store, past admission.
    assert past_reset.value.reason != "destination_capped"


# --------------------------------------------------------------------------
# Sol correction da84180a, packet 2 (exact seat linkage + phase/revision CAS
# inside every write transaction; terminal transitions mutually exclusive)
# --------------------------------------------------------------------------

_LINKAGE_MUTATIONS: list[tuple[str, str, str]] = [
    (
        "worker_generation",
        "UPDATE worker_bindings SET generation = generation + 1 "
        "WHERE cell_id = 'cell-demo'",
        "stale_generation",
    ),
    (
        "worker_cmux_binding",
        "UPDATE worker_bindings SET cmux_surface_uuid = 'surface-elsewhere' "
        "WHERE cell_id = 'cell-demo'",
        "stale_identity",
    ),
    (
        "cmux_generation",
        "UPDATE cmux_surface_bindings SET generation = generation + 1 "
        "WHERE cell_id = 'cell-demo'",
        "stale_identity",
    ),
    (
        "cmux_surface",
        "UPDATE cmux_surface_bindings SET surface_uuid = 'surface-moved' "
        "WHERE cell_id = 'cell-demo'",
        "stale_identity",
    ),
    (
        "cmux_project",
        "UPDATE cmux_surface_bindings SET project_key = 'elsewhere' "
        "WHERE cell_id = 'cell-demo'",
        "stale_identity",
    ),
    (
        "lease_lane",
        "UPDATE profile_leases SET lane_role = 'harness' WHERE profile_alias = 'max-a'",
        "stale_identity",
    ),
    (
        "cell_lane",
        "UPDATE project_cells SET lane_role = 'harness' WHERE cell_id = 'cell-demo'",
        "stale_identity",
    ),
    (
        "cell_session",
        "UPDATE project_cells SET session_id = "
        "'99999999-9999-4999-8999-999999999999' WHERE cell_id = 'cell-demo'",
        "identity_mismatch",
    ),
]


def _mutate(database: Database, sql: str) -> None:
    with database.transaction() as connection:
        connection.execute(sql)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "sql", "reason"), _LINKAGE_MUTATIONS)
async def test_stale_seat_linkage_between_proof_and_begin_refuses_zero_writes(
    database: Database, registry: ProfileRegistry, name: str, sql: str, reason: str
) -> None:
    """Packet 2, through ``AccountSwitch.execute``: the seat linkage
    proven before ``begin`` is proven AGAIN inside ``_begin``'s own
    ``BEGIN IMMEDIATE`` (``prove_seat_linkage_in``). ``execute`` calls
    the nonce factory between its initial proof and ``_begin`` -- the
    mutation lands exactly there -- and each drift refuses typed, writes
    no event, and leaves no open fence."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )

    def _mutating_nonce() -> str:
        _mutate(database, sql)
        return f"nonce-{name}"

    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        nonce_factory=_mutating_nonce,
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == reason, name
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store.write_calls == [] and store.preserve_calls == []


async def _drive_to_adopted(
    switch: AccountSwitch, database: Database, generation: int
) -> str:
    """Run a switch through the production phases up to
    ``account_switch.adopted`` (the barrier passed; bind not yet run)."""

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    nonce = "to-adopted"
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    await switch._adopt_store(switch_id, identity, evidence, events)
    await switch._run_barrier(switch_id, identity, events)
    assert [e.event_type for e in switch._switch_events(switch_id)][-1] == (
        "account_switch.adopted"
    )
    return switch_id


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "sql", "reason"), _LINKAGE_MUTATIONS)
async def test_stale_seat_linkage_between_barrier_and_bind_refuses_zero_writes(
    database: Database, registry: ProfileRegistry, name: str, sql: str, reason: str
) -> None:
    """Packet 2, through ``AccountSwitch.resume``: a switch that already
    passed the barrier is resumed; the seat mutates AFTER resume's own
    read-only re-proof and BEFORE ``_bind``'s transaction (``_bind``
    reads the clock right before opening it). The in-transaction proof
    refuses typed with zero writes -- no bound/completed event, no
    capacity row, the cell untouched."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    armed = {"mutate": False}

    def _clock() -> datetime:
        if armed["mutate"]:
            armed["mutate"] = False
            _mutate(database, sql)
        return NOW

    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        now_factory=_clock,
    )
    switch_id = await _drive_to_adopted(switch, database, generation)
    before = _event_count(database)
    armed["mutate"] = True

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == reason, name
    assert armed["mutate"] is False, "the mutation must have landed before bind"
    _assert_no_new_writes(database, event_count_before=before)
    assert (
        database.scalar(
            "SELECT count(*) FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-a'"
        )
        == 0
    )
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )


def _switch_event_types(database: Database, switch_id: str) -> list[str]:
    rows = database.execute(
        "SELECT event_type FROM events WHERE aggregate_type = 'account_switch' "
        "AND aggregate_id = ? ORDER BY sequence",
        (switch_id,),
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


def test_abandon_races_a_paused_resume_exactly_one_terminal_transition_wins(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2: a resume on connection A is paused inside the adoption
    barrier (fake barrier hook) after ``store_adopted``; an abandon on
    connection B runs to completion meanwhile (its restore and its
    ``abandoned`` row commit under one write lock); the resume is
    released. Exactly one terminal transition wins: the abandon. The
    resume's own ``adopted`` transition loses the revision CAS inside its
    transaction and writes NOTHING -- no adopted/bound/completed, no
    capacity row -- reporting the settled state as a replay; the seat
    store holds the restored original."""

    import threading

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        generation = _seed_switchable_cell(seed, profile_alias="max-a")
        _seed_capacity_observation(
            seed, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
        )
    finally:
        seed.close()
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    paused = threading.Event()
    release = threading.Event()
    outcomes: dict[str, Any] = {}

    def _pausing_barrier() -> FakeBarrier:
        inner = _succeeding_barrier(seat_config, destination_config)

        def _on_wait(attempt: int) -> None:
            paused.set()
            assert release.wait(timeout=10)
            inner._on_wait(attempt)

        return FakeBarrier(on_wait=_on_wait)

    def _resumer() -> None:
        database = Database.open(db_path)
        try:
            switch = _make_switch(
                database, registry, credential_store=store, barrier=_pausing_barrier()
            )
            try:
                outcomes["resume"] = asyncio.run(
                    switch.execute(
                        cell_id="cell-demo",
                        session_id=SESSION_ID,
                        worker_generation=generation,
                        source_alias="max-a",
                        destination_alias="max-b",
                    )
                )
            except AccountSwitchRefused as error:
                outcomes["resume"] = error.reason
        finally:
            database.close()

    resumer = threading.Thread(target=_resumer)
    resumer.start()
    assert paused.wait(timeout=10)

    database = Database.open(db_path)
    try:
        switch_id = open_switch_for_cell(database, "cell-demo")
        assert switch_id is not None
        assert _switch_event_types(database, switch_id)[-1] == (
            "account_switch.store_adopted"
        )
        abandoner = _make_switch(
            database, registry, credential_store=store, barrier=FakeBarrier()
        )
        outcomes["abandon"] = asyncio.run(
            abandoner.abandon(switch_id, by="operator", reason="race")
        )
        release.set()
        resumer.join(timeout=15)
        assert not resumer.is_alive()

        assert outcomes["abandon"].phase == "abandoned"
        assert outcomes["abandon"].replay is False
        resume_outcome = outcomes["resume"]
        assert isinstance(resume_outcome, AccountSwitchOutcome), resume_outcome
        assert resume_outcome.phase == "abandoned" and resume_outcome.replay is True
        types = _switch_event_types(database, switch_id)
        assert types.count("account_switch.abandoned") == 1
        assert "account_switch.adopted" not in types
        assert "account_switch.bound" not in types
        assert "account_switch.completed" not in types
        assert (
            database.scalar("SELECT count(*) FROM profile_capacity_observations")
            == 1  # only the seeded max-b row
        )
        assert store.read(seat_config) == original
        assert open_switch_for_cell(database, "cell-demo") is None
    finally:
        database.close()


def test_two_resumes_after_adopted_race_one_bound_one_completed(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2: two ``resume`` calls on two ``Database.open`` connections
    race from ``adopted`` into ``bind``. Exactly one wins the revision CAS
    and writes bound + completed + ONE capacity row per dimension (the
    plain ``fable`` row and, since INFRA-382 correction 423324f1 packet
    3, the independent ``fable:session`` rebind row); the other finds the
    aggregate completed inside its own transaction and reports a zero-
    write replay -- no duplicate bound/completed events, no duplicate
    capacity row in either dimension."""

    import threading

    db_path = tmp_path / "state.db"
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    seed = Database.open(db_path)
    try:
        generation = _seed_switchable_cell(seed, profile_alias="max-a")
        _seed_capacity_observation(
            seed, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
        )
        seeder = _make_switch(
            seed,
            registry,
            credential_store=store,
            barrier=_succeeding_barrier(seat_config, destination_config),
        )
        switch_id = asyncio.run(_drive_to_adopted(seeder, seed, generation))
    finally:
        seed.close()

    start = threading.Barrier(2)
    outcomes: dict[str, Any] = {}

    def _resume(key: str) -> None:
        database = Database.open(db_path)
        try:
            switch = _make_switch(
                database, registry, credential_store=store, barrier=FakeBarrier()
            )
            start.wait()
            try:
                outcomes[key] = asyncio.run(switch.resume(switch_id))
            except AccountSwitchRefused as error:
                outcomes[key] = error.reason
        finally:
            database.close()

    threads = [threading.Thread(target=_resume, args=(k,)) for k in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()

    assert all(isinstance(o, AccountSwitchOutcome) for o in outcomes.values()), outcomes
    assert sorted(o.replay for o in outcomes.values()) == [False, True]
    assert {o.phase for o in outcomes.values()} == {"completed"}
    database = Database.open(db_path)
    try:
        types = _switch_event_types(database, switch_id)
        assert types.count("account_switch.bound") == 1
        assert types.count("account_switch.completed") == 1
        assert (
            database.scalar(
                "SELECT count(*) FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable'"
            )
            == 1
        )
        # INFRA-586 migration 0139: max-b is a SEAT destination, not an
        # account, so the bind's own fable-family row names no account.
        assert (
            database.scalar(
                "SELECT account_alias FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable'"
            )
            is None
        )
        # INFRA-382 correction 423324f1 packet 3: the SAME winning bind
        # also rebinds max-a's independent session dimension exactly
        # once -- never duplicated by the losing resume either.
        assert (
            database.scalar(
                "SELECT count(*) FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable:session'"
            )
            == 1
        )
        assert (
            database.scalar(
                "SELECT account_alias FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable:session'"
            )
            is None
        )
        assert (
            database.scalar(
                "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
            )
            == "active"
        )
    finally:
        database.close()


# --------------------------------------------------------------------------
# INFRA-382 correction 423324f1 packet 3: session capacity must be
# account-stable across ``_bind``. A live native session cap recorded on
# the SOURCE alias before the switch names its PRE-switch account; left
# alone it would (a) keep refusing the seat itself after the switch and
# (b) propagate as "linked source-alias session-capped" to the freshly
# linked destination alias, which never earned that refusal. ``_bind``
# now rebinds the source alias's session dimension onto the new account
# epoch, atomically with the same transaction that journals
# ``account_switch.bound``/``completed``.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_rebinds_source_session_cap_admits_both_aliases_immediately(
    database: Database, registry: ProfileRegistry
) -> None:
    """A live session cap on ``max-a`` from its account BEFORE the switch
    must not survive it: once the switch completes, both ``max-a`` (the
    seat) and ``max-b`` (its newly linked destination) admit immediately
    -- well before the stale cap's own horizon -- because ``_bind``
    rebound ``max-a``'s session dimension in the same transaction as the
    bind itself, not merely by that horizon eventually elapsing."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    stale_session_reset = NOW + timedelta(hours=6)
    _seed_capacity_observation(
        database,
        "max-a",
        state="capped",
        observed_at=NOW - timedelta(minutes=10),
        resets_at=stale_session_reset,
        limit_kind="session",
        model=capacity_model_for_limit_kind("fable", "session"),
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True
    assert outcome.phase == "completed"

    evidence = ProfileCapacityEvidence(database)
    # Still well before the STALE session cap's own horizon: without the
    # rebind, both aliases would still refuse here.
    check_at = NOW + timedelta(minutes=1)
    assert capacity_admission_refusal("max-a", check_at, evidence=evidence) is None
    assert capacity_admission_refusal("max-b", check_at, evidence=evidence) is None

    session_row = database.execute(
        "SELECT state, limit_kind, resets_at FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND model = 'fable:session' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert session_row["state"] == "available"
    assert session_row["resets_at"] is None
    # The stale capped row is still durable history -- superseded, never
    # rewritten or deleted -- exactly like every other capacity family.
    assert (
        database.scalar(
            "SELECT count(*) FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-a' AND model = 'fable:session'"
        )
        == 2
    )


@pytest.mark.asyncio
async def test_bind_replay_after_completion_writes_no_duplicate_session_row(
    database: Database, registry: ProfileRegistry
) -> None:
    """A replayed ``resume`` after ``account_switch.completed`` is
    already journaled is a zero-write no-op through ``_settled_outcome``
    -- ``_bind`` (and its session rebind) never runs a second time, so
    both capacity dimensions stay exactly as the first, winning bind
    left them."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    def _row_counts() -> tuple[int, int]:
        fable = int(
            database.scalar(
                "SELECT count(*) FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable'"
            )
        )
        session = int(
            database.scalar(
                "SELECT count(*) FROM profile_capacity_observations "
                "WHERE profile_alias = 'max-a' AND model = 'fable:session'"
            )
        )
        return fable, session

    before_events = _event_count(database)
    before_rows = _row_counts()
    assert before_rows == (1, 1)

    replay_outcome = await switch.resume(outcome.switch_id)

    assert replay_outcome.ok is True
    assert replay_outcome.replay is True
    _assert_no_new_writes(database, event_count_before=before_events)
    assert _row_counts() == before_rows


@pytest.mark.asyncio
async def test_destination_account_session_capped_after_bind_still_refuses_both_aliases(
    database: Database, registry: ProfileRegistry
) -> None:
    """A GENUINE session cap discovered on the destination account AFTER
    the bind (e.g. the response watchdog's own next observation) must
    still propagate to every alias the durable ``account_switch.bound``
    link now names -- the source alias's session rebind at bind time
    only ever clears a STALE pre-switch cap; it never blinds a later
    linked-alias check to a real cap on either side of the link."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    session_reset = NOW + timedelta(minutes=30)
    _seed_capacity_observation(
        database,
        "max-b",
        state="capped",
        observed_at=NOW + timedelta(minutes=1),
        resets_at=session_reset,
        limit_kind="session",
        model=capacity_model_for_limit_kind("fable", "session"),
    )

    evidence = ProfileCapacityEvidence(database)
    check_at = NOW + timedelta(minutes=2)

    destination_refusal = capacity_admission_refusal(
        "max-b", check_at, evidence=evidence
    )
    assert destination_refusal is not None
    assert destination_refusal.refused_alias == "max-b"

    source_refusal = capacity_admission_refusal("max-a", check_at, evidence=evidence)
    assert source_refusal is not None
    assert source_refusal.refused_alias == "max-b"


# --------------------------------------------------------------------------
# Sol correction da84180a packet 3 (credential lifecycle: exact account/
# version at every external write, durable rollback intent/receipt,
# sequential switching) and packet 4 (identity vs adoption evidence; one
# shared deadline). Every switch below runs through ``AccountSwitch``'s
# production phases with the production ``ClaudeJsonUsageCache`` over real
# temp ``.claude.json`` files; only the keychain, the auth probe and the
# cmux pane are doubles.
# --------------------------------------------------------------------------


class _SimulatedCrash(BaseException):
    """A process death: escapes every ``except Exception`` in the
    operation (so no failure diagnostic is journaled) and unwinds the
    open write transaction exactly like a killed process would."""


async def _verified_only(
    switch: AccountSwitch,
    database: Database,
    generation: int,
    *,
    nonce: str,
    destination: str = "max-b",
) -> str:
    """Drive a switch through ``begin`` and ``verify_destination`` only --
    a crash right after ``destination_verified`` -- returning its id."""

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination,
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination,
        nonce=nonce,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    await switch._verify_destination(switch_id, identity, events)
    return switch_id


def _payloads(
    database: Database, switch_id: str, event_type: str
) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'account_switch' "
        "AND aggregate_id = ? AND event_type = ? ORDER BY sequence",
        (switch_id, event_type),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _third_party_credential() -> dict[str, Any]:
    return {
        "accessToken": "third-party-access-token-FAKE",
        "refreshToken": "third-party-refresh-token-FAKE",
        "expiresAt": int((NOW + timedelta(hours=3)).timestamp() * 1000),
    }


# -- packet 3a: the exact account/version at every external write ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["rotated_token", "reauthenticated_account"])
async def test_resume_after_destination_verified_refuses_when_destination_changed(
    database: Database, registry: ProfileRegistry, drift: str
) -> None:
    """Packet 3a: a crash after ``destination_verified`` froze account B
    at version v1; before the resume the destination reauthenticates --
    a rotated token of the same account, or account C altogether.
    ``adopt_store`` re-reads the live destination (store version, login
    artifact, auth probe) and refuses ``destination_account_changed``
    with ZERO credential writes (no preserve, no mirror); the switch
    stays open and recoverable through ``abandon``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    account_identity = _default_identity(registry)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=account_identity,
    )
    switch_id = await _verified_only(
        switch, database, generation, nonce=f"verified-{drift}"
    )
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
    ]

    store._stores[str(destination_config)] = {
        "accessToken": "dest-access-token-FAKE-reissued",
        "refreshToken": "dest-refresh-token-FAKE-reissued",
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    if drift == "reauthenticated_account":
        account_identity._identities[str(destination_config)] = AccountIdentity(
            org_id="org-c-owner", email="c-owner@example.invalid", config_directory=None
        )
        _write_login_artifact(destination_config, "c-owner-account-uuid-FAKE")
    before = _event_count(database)
    store.write_calls.clear()
    store.preserve_calls.clear()

    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=account_identity,
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await fresh.resume(switch_id)

    assert excinfo.value.reason == "destination_account_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.restore_calls == []
    assert store.read(seat_config) == original
    assert open_switch_for_cell(database, "cell-demo") == switch_id

    abandoned = await fresh.abandon(switch_id, by="operator", reason="dest changed")
    assert abandoned.phase == "abandoned" and abandoned.replay is False
    assert store.restore_calls == []  # nothing was ever adopted
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_refresh_mirror_refuses_when_seat_store_holds_third_party_contents(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3a: ``refresh_mirror`` compares the LIVE seat store with the
    mirror version this switch last wrote before overwriting; unexpected
    third-party contents refuse ``seat_store_changed`` -- typed, zero
    writes, the foreign credential untouched."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True

    store._stores[str(destination_config)] = {
        "accessToken": "dest-access-token-FAKE-rotated",
        "refreshToken": DEST_REFRESH,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    foreign = _third_party_credential()
    store._stores[str(seat_config)] = dict(foreign)
    before = _event_count(database)
    store.write_calls.clear()
    # INFRA-388: the foreign contents are NOT a verifiable login (the
    # seat's fresh probe resolves nothing), so the drift stays the typed
    # ``seat_store_changed`` and nothing is superseded either.
    unverifiable = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=FakeAccountIdentity({str(destination_config): DEST_IDENTITY}),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await unverifiable.refresh_mirror(outcome.switch_id)

    assert excinfo.value.reason == "seat_store_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == []
    assert store.read(seat_config) == foreign


# -- packet 3b: rollback intent -> restore -> verified receipt --------------


async def _crash_after_restore_before_receipt(
    database: Database, registry: ProfileRegistry, store: FakeCredentialStore
) -> str:
    """A barrier failure whose rollback restores the seat store and then
    dies BEFORE the ``rolled_back`` receipt commits: the switch's journal
    ends ``store_adopted, rollback_intended`` while the live store already
    holds the preserved original."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
    )
    orig_append = switch._events.append

    def _crash_on_receipt(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.rolled_back":
            raise _SimulatedCrash("killed after the external restore")
        return orig_append(connection, event_input)

    switch._events.append = _crash_on_receipt  # type: ignore[method-assign]
    try:
        with pytest.raises(_SimulatedCrash):
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
    finally:
        switch._events.append = orig_append  # type: ignore[method-assign]
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.store_adopted",
        "account_switch.rollback_intended",
    ]
    assert "account_switch.rolled_back" not in types
    return switch_id


@pytest.mark.asyncio
async def test_crash_after_restore_before_rollback_receipt_resume_reconciles(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3b: the intent is journaled (with the exact expected live
    and preserved versions) BEFORE the restore, and ``rolled_back`` only
    after a verified restore. A crash in between leaves ``store_adopted``
    authoritative and the intent pending; a fresh resume reads the LIVE
    store first, finds it already restored, journals the receipt WITHOUT
    a second restore, and only then re-adopts and completes."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    switch_id = await _crash_after_restore_before_receipt(database, registry, store)

    assert store.read(seat_config) == original  # the external restore DID happen
    assert len(store.restore_calls) == 1
    intent = _payloads(database, switch_id, "account_switch.rollback_intended")[-1]
    assert intent["expected_live_credential_version"] == _credential_version(DEST_TOKEN)
    assert intent["restore_credential_version"] == _credential_version(SEAT_TOKEN)
    assert intent["reason"] == "inference_capped"

    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    types = _switch_event_types(database, switch_id)
    assert types.count("account_switch.rolled_back") == 1
    assert types.count("account_switch.store_adopted") == 2
    assert types.index("account_switch.rolled_back") < types.index(
        "account_switch.store_adopt_intended", 3
    )
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[0]
    assert receipt["already_restored"] is True
    assert receipt["restored_credential_version"] == _credential_version(SEAT_TOKEN)
    assert len(store.restore_calls) == 1  # never restored twice
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN


@pytest.mark.asyncio
async def test_pending_rollback_with_disagreeing_live_store_never_binds_or_closes(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3b: with a rollback intent pending, a live seat store that
    holds NEITHER the mirror this switch wrote NOR its preserved original
    refuses ``seat_store_changed`` on resume -- nothing is restored,
    bound, rolled back or closed, and the switch stays open -- and once
    the store again reads as the durable expectation, abandon restores,
    receipts and closes. (``abandon`` while the store still holds the
    unverifiable credential closes the switch over it instead:
    correction 0aff0246 packet 3, the next test.)"""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    switch_id = await _crash_after_restore_before_receipt(database, registry, store)
    foreign = _third_party_credential()
    store._stores[str(seat_config)] = dict(foreign)
    before = _event_count(database)
    store.write_calls.clear()
    store.restore_calls.clear()
    # INFRA-388: foreign contents whose identity the seat's fresh probe
    # cannot verify are NOT a login -- the drift refusal stands unchanged.
    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=FakeAccountIdentity({str(destination_config): DEST_IDENTITY}),
    )

    with pytest.raises(AccountSwitchRefused) as resumed:
        await fresh.resume(switch_id)

    assert resumed.value.reason == "seat_store_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_config) == foreign
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    types = _switch_event_types(database, switch_id)
    for closed in ("rolled_back", "adopted", "bound", "completed", "abandoned"):
        assert f"account_switch.{closed}" not in types
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )

    # The store is reconciled back to the mirror this switch wrote (the
    # durable expectation): abandon now restores, receipts and closes.
    store._stores[str(seat_config)] = {
        "accessToken": DEST_TOKEN,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }
    outcome = await fresh.abandon(switch_id, by="operator", reason="give up")

    assert outcome.phase == "abandoned" and outcome.replay is False
    assert store.read(seat_config) == original
    assert len(store.restore_calls) == 1
    assert _switch_event_types(database, switch_id)[-2:] == [
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_abandon_with_a_pending_rollback_closes_over_an_unverifiable_store(
    database: Database, registry: ProfileRegistry
) -> None:
    """Correction 0aff0246 packet 3: the ``seat_store_changed`` refusal
    above names ``abandon``, so ``abandon`` clears that state. With the
    rollback intent pending and the seat store holding a complete
    credential the seat probe cannot verify, abandon journals exactly one
    ``account_switch.abandoned`` (closing the pending rollback intent),
    restores nothing over the credential, rebinds nothing and lifts the
    fence; a replay writes nothing."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: dict(_seat_credential()), destination_config: _dest_credential()}
    )
    switch_id = await _crash_after_restore_before_receipt(database, registry, store)
    intent_ids = _event_ids(database, switch_id, "account_switch.rollback_intended")
    foreign = _third_party_credential()
    store._stores[str(seat_config)] = dict(foreign)
    before = _event_count(database)
    bindings_before = database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'account_alias.bound'"
    )
    store.write_calls.clear()
    store.restore_calls.clear()
    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=FakeAccountIdentity({str(destination_config): DEST_IDENTITY}),
    )

    outcome = await fresh.abandon(switch_id, by="operator", reason="give up")

    assert outcome.phase == "abandoned" and outcome.replay is False
    assert _event_count(database) == before + 1
    assert _switch_event_types(database, switch_id)[-1] == "account_switch.abandoned"
    abandoned = json.loads(
        database.scalar(
            "SELECT payload_json FROM events WHERE aggregate_id = ? AND event_type = "
            "'account_switch.abandoned'",
            (switch_id,),
        )
    )
    assert abandoned["by"] == "operator" and abandoned["reason"] == "give up"
    assert abandoned["closed_over"] == "unverified_login"
    assert abandoned["closed_pending_intent_event_ids"] == intent_ids[-1:]
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_config) == foreign
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'account_alias.bound'"
        )
        == bindings_before
    )
    assert "account_switch.rolled_back" not in _switch_event_types(database, switch_id)
    assert open_switch_for_cell(database, "cell-demo") is None

    replay = await fresh.abandon(switch_id, by="operator", reason="give up")

    assert replay.phase == "abandoned" and replay.replay is True
    assert _event_count(database) == before + 1
    assert store.write_calls == [] and store.restore_calls == []


async def _fail_restore_once(
    database: Database, registry: ProfileRegistry, store: FakeCredentialStore
) -> str:
    """A barrier failure whose FIRST restore raises: the switch journals
    ``rollback_intended`` then ``rollback_restore_failed`` (never
    ``rolled_back``), refuses ``rollback_restore_failed``, and leaves the
    mirror in the seat store with the intent pending and recoverable."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
    )
    orig_restore = store.restore_preserved
    attempts = {"n": 0}

    def _flaky_restore(config_dir: Path, account_key: str) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("keychain write refused: secret-looking detail")
        orig_restore(config_dir, account_key)

    store.restore_preserved = _flaky_restore  # type: ignore[method-assign]
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert excinfo.value.reason == "rollback_restore_failed"
    assert "secret-looking" not in str(excinfo.value)
    # F3 negative: a failed restore never auto-closes -- the switch stays
    # open in its recoverable pending state.
    assert excinfo.value.terminal is None
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    types = _switch_event_types(database, switch_id)
    assert "account_switch.abandoned" not in types
    assert types[-3:] == [
        "account_switch.store_adopted",
        "account_switch.rollback_intended",
        "account_switch.rollback_restore_failed",
    ]
    failure = _payloads(database, switch_id, "account_switch.rollback_restore_failed")
    assert failure[-1]["failure"] == "RuntimeError"
    assert "secret-looking" not in _all_event_text(database)
    assert store.read(registry.get("max-a").config_dir)["accessToken"] == DEST_TOKEN
    return switch_id


@pytest.mark.asyncio
async def test_restore_failure_journals_recoverable_state_then_resume_retries(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3b: a failed restore is a typed, durable, recoverable state;
    the next resume retries the restore against the LIVE store (still the
    mirror), verifies it, journals ``rolled_back`` and continues."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    switch_id = await _fail_restore_once(database, registry, store)

    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    types = _switch_event_types(database, switch_id)
    assert types.count("account_switch.rolled_back") == 1
    assert types.index("account_switch.rolled_back") > types.index(
        "account_switch.rollback_restore_failed"
    )
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[0]
    assert receipt["already_restored"] is False
    assert len(store.restore_calls) == 1  # the successful retry
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN  # re-adopted


@pytest.mark.asyncio
async def test_restore_failure_then_abandon_retries_restore_and_closes(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3b: abandon reconciles the pending intent the same way --
    retrying the restore -- and closes only after the verified receipt."""

    seat_config = registry.get("max-a").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {
            seat_config: dict(original),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    switch_id = await _fail_restore_once(database, registry, store)
    fresh = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    outcome = await fresh.abandon(switch_id, by="operator", reason="give up")

    assert outcome.phase == "abandoned" and outcome.replay is False
    assert store.read(seat_config) == original
    assert _switch_event_types(database, switch_id)[-2:] == [
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    assert open_switch_for_cell(database, "cell-demo") is None
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )


# -- packet 3c: sequential switching ---------------------------------------


def _c_credential() -> dict[str, Any]:
    return {
        "accessToken": "c-access-token-FAKE",
        "refreshToken": "c-refresh-token-FAKE",
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }


def _identity_after_first_switch(registry: ProfileRegistry) -> FakeAccountIdentity:
    """After max-a -> max-b, a fresh auth-status probe of max-a resolves
    to account B (the seat RUNS the mirrored account now)."""

    identity = _default_identity(registry)
    identity._identities[str(registry.get("max-a").config_dir)] = DEST_IDENTITY
    return identity


async def _switch(
    database: Database,
    registry: ProfileRegistry,
    *,
    store: FakeCredentialStore,
    account_identity: FakeAccountIdentity,
    generation: int,
    destination: str,
    nonce: str,
    barrier: FakeBarrier | None = None,
) -> AccountSwitchOutcome:
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier
        or _succeeding_barrier(
            registry.get("max-a").config_dir, registry.get(destination).config_dir
        ),
        account_identity=account_identity,
        nonce=nonce,
    )
    return await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination,
    )


async def _first_switch_a_to_b(
    database: Database, registry: ProfileRegistry, store: FakeCredentialStore
) -> int:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-b", "max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    first = await _switch(
        database,
        registry,
        store=store,
        account_identity=_default_identity(registry),
        generation=generation,
        destination="max-b",
        nonce="first",
    )
    assert first.phase == "completed"
    live = store.read(registry.get("max-a").config_dir)
    assert live["accessToken"] == DEST_TOKEN and "refreshToken" not in live
    return generation


def _sequential_store(registry: ProfileRegistry) -> FakeCredentialStore:
    return FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
            registry.get("max-c").config_dir: _c_credential(),
        }
    )


@pytest.mark.asyncio
async def test_sequential_switch_preserves_the_mirrored_account_complete_credential(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3c: after max-a -> max-b the seat store is only an access-
    only mirror of B. The second switch (max-a -> max-c) never preserves
    that mirror (it would lose B's refresh grant): the authoritative
    full-credential source is B's COMPLETE credential from the prior
    switch's destination profile, preserved under B's account key."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) is None

    second = await _switch(
        database,
        registry,
        store=store,
        account_identity=_identity_after_first_switch(registry),
        generation=generation,
        destination="max-c",
        nonce="second",
    )

    assert second.phase == "completed"
    b_config = registry.get("max-b").config_dir
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) == _dest_credential()
    assert store.read_preserved(SEAT_IDENTITY.fingerprint()) == _seat_credential()
    assert store.read(b_config) == _dest_credential()  # max-b's own store untouched
    assert (str(b_config), DEST_IDENTITY.fingerprint()) in store.preserve_calls
    live = store.read(registry.get("max-a").config_dir)
    assert live["accessToken"] == "c-access-token-FAKE" and "refreshToken" not in live
    adopted = _payloads(database, second.switch_id, "account_switch.store_adopted")[-1]
    assert adopted["account_key"] == DEST_IDENTITY.fingerprint()
    assert adopted["full_credential_source"] == "profile:max-b"
    assert adopted["preserved_credential_version"] == _credential_version(DEST_TOKEN)
    assert adopted["before_credential_version"] == _credential_version(DEST_TOKEN)
    assert ProfileCapacityEvidence(database).account_fingerprint("max-a") == (
        _ALIAS_IDENTITY["max-c"].fingerprint()
    )


@pytest.mark.asyncio
async def test_sequential_switch_rollback_restores_the_complete_prior_credential(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3c: the second switch's preserved B credential is what its
    rollback restores -- the seat ends on B's COMPLETE credential
    (refresh grant included), not the access-only mirror it had."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch(
            database,
            registry,
            store=store,
            account_identity=_identity_after_first_switch(registry),
            generation=generation,
            destination="max-c",
            nonce="second",
            barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
        )

    assert excinfo.value.reason == "barrier_failed"
    assert store.read(registry.get("max-a").config_dir) == _dest_credential()
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    # F3: the verified rollback closed the switch in the same operation.
    assert excinfo.value.terminal == "abandoned"
    assert open_switch_for_cell(database, "cell-demo") is None
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[-1]
    assert receipt["restored_credential_version"] == _credential_version(DEST_TOKEN)
    assert receipt["account_key"] == DEST_IDENTITY.fingerprint()


@pytest.mark.asyncio
async def test_sequential_switch_reuses_a_preexisting_full_preservation_idempotently(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3c: a pre-existing COMPLETE preservation under B's account
    key (an earlier switch of some seat off account B) is reused as-is:
    never overwritten, never duplicated, no conflict -- even though
    max-b's live store now carries a newer token of the same account."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    older_full_b = {
        "accessToken": "dest-access-token-FAKE-older",
        "refreshToken": DEST_REFRESH,
        "expiresAt": int((NOW + timedelta(hours=1)).timestamp() * 1000),
    }
    store._preserved[DEST_IDENTITY.fingerprint()] = dict(older_full_b)
    store.preserve_calls.clear()

    second = await _switch(
        database,
        registry,
        store=store,
        account_identity=_identity_after_first_switch(registry),
        generation=generation,
        destination="max-c",
        nonce="second",
    )

    assert second.phase == "completed"
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) == older_full_b
    assert all(key != DEST_IDENTITY.fingerprint() for _, key in store.preserve_calls)
    adopted = _payloads(database, second.switch_id, "account_switch.store_adopted")[-1]
    assert adopted["full_credential_source"] == "preserved"
    assert adopted["preserved_credential_version"] == _credential_version(
        "dest-access-token-FAKE-older"
    )


@pytest.mark.asyncio
async def test_sequential_switch_refuses_when_seat_account_disagrees_with_bound_record(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3c: a seat on an access-only mirror whose fresh probe names
    an account its newest completed switch never bound refuses
    ``source_account_changed`` at verification, writing nothing."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    identity = _default_identity(registry)
    identity._identities[str(registry.get("max-a").config_dir)] = _ALIAS_IDENTITY[
        "max-d"
    ]
    store.preserve_calls.clear()
    store.write_calls.clear()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch(
            database,
            registry,
            store=store,
            account_identity=identity,
            generation=generation,
            destination="max-c",
            nonce="second",
        )

    assert excinfo.value.reason == "source_account_changed"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]
    assert store.preserve_calls == [] and store.write_calls == []
    assert store.read(registry.get("max-a").config_dir)["accessToken"] == DEST_TOKEN


@pytest.mark.asyncio
async def test_sequential_switch_refuses_when_source_profile_changed_account(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3c: with nothing preserved for B, the full credential must
    come from max-b's store -- but max-b now resolves to a different
    account, so its credential is NOT preserved as the seat's:
    ``source_account_changed`` at adoption, zero credential writes."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    identity = _identity_after_first_switch(registry)
    identity._identities[str(registry.get("max-b").config_dir)] = _ALIAS_IDENTITY[
        "max-d"
    ]
    store.preserve_calls.clear()
    store.write_calls.clear()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch(
            database,
            registry,
            store=store,
            account_identity=identity,
            generation=generation,
            destination="max-c",
            nonce="second",
        )

    assert excinfo.value.reason == "source_account_changed"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
    ]
    assert store.preserve_calls == [] and store.write_calls == []
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) is None
    assert store.read(registry.get("max-a").config_dir)["accessToken"] == DEST_TOKEN


# -- packet 4d: identity (login artifact) vs adoption evidence (fresh cache)


@pytest.mark.asyncio
async def test_fresh_destination_without_usage_cache_adopts_on_fresh_identity_evidence(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4d, the real target's shape: a newly authorized destination
    has ``oauthAccount.accountUuid`` and NO ``cachedUsageUtilization``.
    Identity comes from that login artifact (fingerprinted, never the raw
    value) and adoption completes only once the incumbent process's own
    fresh post-switch cache names it -- through ``execute`` with the
    production ``ClaudeJsonUsageCache`` over a real temp ``.claude.json``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    fresh_uuid = "e-account-uuid-FAKE-fresh"
    _write_login_artifact(destination_config, fresh_uuid)
    assert _read_usage_cache(destination_config) is None
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )

    def _catch_up(attempt: int) -> None:
        if attempt >= 2:
            _write_usage_cache(
                seat_config,
                _usage_payload(fresh_uuid, fetched_at_ms=_time.time() * 1000),
            )

    barrier = FakeBarrier(on_wait=_catch_up)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        adoption_poll_deadline_seconds=5.0,
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    assert len(barrier.wait_calls) == 2  # not proven until the fresh refresh
    verified = _payloads(
        database, outcome.switch_id, "account_switch.destination_verified"
    )[0]
    assert verified["destination_account_uuid_fingerprint"] == _identity_fingerprint(
        fresh_uuid
    )
    assert fresh_uuid not in _all_event_text(database)
    adopted = _payloads(database, outcome.switch_id, "account_switch.adopted")[0]
    assert adopted["polls"] == 2


@pytest.mark.asyncio
async def test_stale_destination_usage_cache_never_supplies_identity(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4d: the destination carries a STALE ``cachedUsageUtilization``
    from before a re-login. Identity is the login artifact's account; a
    seat cache naming the stale account (what a cache-derived identity
    would have accepted) does not adopt, the genuine fresh refresh does."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    new_uuid = "e-account-uuid-FAKE-relogged"
    stale_uuid = "e-account-uuid-FAKE-stale"
    _write_login_artifact(destination_config, new_uuid)
    _write_usage_cache(
        destination_config, _usage_payload(stale_uuid, fetched_at_ms=1.0)
    )
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )

    def _catch_up(attempt: int) -> None:
        _write_usage_cache(
            seat_config,
            _usage_payload(
                stale_uuid if attempt == 1 else new_uuid,
                fetched_at_ms=_time.time() * 1000,
            ),
        )

    barrier = FakeBarrier(on_wait=_catch_up)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        adoption_poll_deadline_seconds=5.0,
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    assert len(barrier.wait_calls) == 2
    verified = _payloads(
        database, outcome.switch_id, "account_switch.destination_verified"
    )[0]
    assert verified["destination_account_uuid_fingerprint"] == _identity_fingerprint(
        new_uuid
    )


@pytest.mark.asyncio
async def test_seat_matching_only_the_stale_destination_cache_fails_the_barrier(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4d, negative: a seat that only ever reports the destination's
    STALE cached account never adopts; the barrier fails and rolls back."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    stale_uuid = "e-account-uuid-FAKE-stale"
    _write_login_artifact(destination_config, "e-account-uuid-FAKE-relogged")
    _write_usage_cache(
        destination_config, _usage_payload(stale_uuid, fetched_at_ms=1.0)
    )
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )

    def _catch_up(_attempt: int) -> None:
        _write_usage_cache(
            seat_config, _usage_payload(stale_uuid, fetched_at_ms=_time.time() * 1000)
        )

    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(on_wait=_catch_up),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "barrier_failed"
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    # F3: the verified rollback closed the switch in the same operation.
    assert open_switch_for_cell(database, "cell-demo") is None
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[-1]
    assert receipt["reason"] == "usage_cache_accountuuid_or_fetchedatms_not_proven"


# -- packet 4e: one shared deadline, never a blocked event loop -----------


@pytest.mark.asyncio
async def test_adoption_shares_one_deadline_and_never_blocks_the_event_loop(
    database: Database, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 4e: one ``cmux_surfaces.Deadline`` per attempt is shared by
    every cache sleep and every ``bounded_inference`` call (each cmux
    round trip draws it down); every wait is awaited (``time.sleep`` is
    forbidden for the whole run); a heartbeat task beside the adoption
    keeps ticking; and total simulated elapsed never exceeds the
    configured 3.0s budget even though sleeps (1.0s) and inferences
    (0.4s) would otherwise overrun it."""

    from hermes_orchestrator import account_switch as module
    from hermes_orchestrator.cmux_surfaces import Deadline

    def _forbidden(_seconds: float) -> None:
        raise AssertionError("time.sleep must never run in the adoption path")

    monkeypatch.setattr(module.time, "sleep", _forbidden)
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    # The seat's cache never catches up: the barrier runs the budget out.
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clock = FakeClock()
    barrier = FakeBarrier(clock=clock, inference_seconds=0.4)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        clock=clock,
        poll_interval_seconds=1.0,
        adoption_poll_deadline_seconds=3.0,
    )
    ticks = 0

    async def _heartbeat() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    heartbeat = asyncio.create_task(_heartbeat())
    started = clock.read()
    try:
        with pytest.raises(AccountSwitchRefused) as excinfo:
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat

    assert excinfo.value.reason == "barrier_failed"
    assert clock.read() - started <= 3.0
    assert ticks > 0
    # The third sleep was truncated to what remained of the budget.
    assert barrier.wait_calls == pytest.approx([1.0, 1.0, 0.2])
    assert len(barrier.deadlines) == 3
    assert isinstance(barrier.deadlines[0], Deadline)
    assert all(deadline is barrier.deadlines[0] for deadline in barrier.deadlines)
    assert barrier.deadlines[0].expired
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN  # rolled back


# --------------------------------------------------------------------------
# Pre-submission critique (2026-09-17) F1-F5: blocking ports under the one
# deadline, the seat re-read in the write step, the account-level in-use
# check before the fence, barrier failure closing the switch, and the
# duplicate-resume loser at a non-terminal phase.
# --------------------------------------------------------------------------


class _WallClock:
    """A real monotonic clock for the per-attempt ``Deadline`` -- the
    F1 test measures real elapsed time against a real thread stall."""

    @staticmethod
    def read() -> float:
        return _time.monotonic()

    def advance(self, seconds: float) -> None:  # pragma: no cover - unused
        pass


class _StalledIdentity:
    """An identity port whose Nth ``resolve`` blocks its worker thread
    (exactly like a hung ``claude auth status`` subprocess) until the
    test releases it."""

    def __init__(
        self,
        inner: FakeAccountIdentity,
        *,
        stall_on_call: int,
        release: threading.Event,
    ) -> None:
        self._inner = inner
        self._stall_on_call = stall_on_call
        self._release = release
        self.calls = 0
        self.stalled = threading.Event()

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        return self._inner.turn(profile_env)

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        self.calls += 1
        if self.calls == self._stall_on_call:
            self.stalled.set()
            self._release.wait(timeout=10)
        return self._inner.resolve(profile_env)


@pytest.mark.asyncio
async def test_stalled_identity_probe_is_cut_off_by_the_shared_deadline(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F1: an identity probe that hangs (a real thread stall
    behind the port) runs off the event loop under the attempt's ONE
    ``Deadline``: a heartbeat task beside the switch keeps ticking,
    real elapsed stays within the short budget (never the stall's
    length), and the switch refuses the typed ``deadline_exhausted``
    with zero writes past the fence -- a recoverable phase a later
    resume completes from durable state."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    release = threading.Event()
    # Call 1 is ``execute``'s pre-fence seat probe (F4); call 2 is
    # ``verify_destination``'s seat probe -- that one hangs.
    identity = _StalledIdentity(
        _default_identity(registry), stall_on_call=2, release=release
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        clock=_WallClock(),  # type: ignore[arg-type]
        adoption_poll_deadline_seconds=0.3,
    )
    ticks = 0

    async def _heartbeat() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    heartbeat = asyncio.create_task(_heartbeat())
    started = _time.monotonic()
    try:
        with pytest.raises(AccountSwitchRefused) as excinfo:
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
    finally:
        release.set()
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
    elapsed = _time.monotonic() - started

    assert excinfo.value.reason == "deadline_exhausted"
    assert excinfo.value.terminal is None
    assert identity.stalled.is_set() and identity.calls == 2
    assert elapsed < 2.0  # the budget (0.3s), never the stall (up to 10s)
    assert ticks >= 5  # the loop kept serving the sibling task meanwhile
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]
    assert store.write_calls == [] and store.preserve_calls == []

    # Recoverable: a resume with a responsive probe completes it.
    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"


class _DriftingStore(FakeCredentialStore):
    """A store whose Nth read of ONE config dir returns rotated contents
    -- a third-party rotation landing between two reads."""

    def __init__(
        self,
        initial: Mapping[Path, dict[str, Any]],
        *,
        drift_config: Path,
        drift_on_read: int,
        drifted: dict[str, Any],
    ) -> None:
        super().__init__(initial)
        self._drift_config = str(drift_config)
        self._drift_on_read = drift_on_read
        self._drifted = dict(drifted)
        self.drift_reads = 0

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        if str(config_dir) == self._drift_config:
            self.drift_reads += 1
            if self.drift_reads == self._drift_on_read:
                self._stores[self._drift_config] = dict(self._drifted)
        return super().read(config_dir)


class _DriftingIdentity(FakeAccountIdentity):
    """An identity port whose Nth probe of ONE config dir resolves to a
    different account from then on."""

    def __init__(
        self,
        identities: Mapping[str, AccountIdentity],
        *,
        drift_config: Path,
        drift_on_call: int,
        drifted: AccountIdentity,
    ) -> None:
        super().__init__(identities)
        self._drift_config = str(drift_config)
        self._drift_on_call = drift_on_call
        self._drifted = drifted
        self.drift_calls = 0

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        if profile_env.get("CLAUDE_CONFIG_DIR", "") == self._drift_config:
            self.drift_calls += 1
            if self.drift_calls == self._drift_on_call:
                self._identities[self._drift_config] = self._drifted
        return super().resolve(profile_env)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("version", "source_credential_rotated"),
        ("account", "source_account_changed"),
    ],
)
async def test_adopt_store_refuses_when_the_seat_store_rotates_between_proof_and_write(
    database: Database, registry: ProfileRegistry, drift: str, reason: str
) -> None:
    """Critique F2: the write transaction re-reads the LIVE seat store
    (version) and re-probes its account immediately before the mirror
    write. The seat rotating between ``_prove_seat_store_unchanged``
    and that write refuses typed with zero store writes: no mirror
    written, no ``store_adopted``, the preserved original untouched.
    INFRA-388 critique F5: a rotated COMPLETE credential that verifies
    as the seat's OWN frozen account is the seat's native token
    rotation, not a login -- ``source_credential_rotated``: nothing is
    superseded, rebound or abandoned, the switch stays open, abandon
    closes it with nothing to restore and a new switch completes
    against the rotated credential; an account drift keeps its
    recoverable ``source_account_changed``."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    rotated = {**_seat_credential(), "accessToken": "seat-access-token-FAKE-rotated"}
    initial = {seat_config: dict(original), destination_config: _dest_credential()}
    identity: FakeAccountIdentity = _default_identity(registry)
    if drift == "version":
        # Seat reads on the execute path: execute's own pre-fence read
        # (1), verify (2), the pre-preserve proof (3) -- rotate on 3, so
        # the rotation is found by the proof that precedes preservation.
        store: FakeCredentialStore = _DriftingStore(
            initial, drift_config=seat_config, drift_on_read=3, drifted=rotated
        )
    else:
        store = FakeCredentialStore(initial)
        # Seat probes: execute's pre-fence probe (1), verify (2), the
        # pre-preserve proof (3), the write step's own re-probe (4).
        identity = _DriftingIdentity(
            {
                str(registry.get(alias).config_dir): value
                for alias, value in _ALIAS_IDENTITY.items()
            },
            drift_config=seat_config,
            drift_on_call=4,
            drifted=AccountIdentity(
                org_id="org-other",
                email="other-account@example.invalid",
                config_directory=None,
            ),
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=identity,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == reason
    assert excinfo.value.terminal is None
    assert store.write_calls == [] and store.restore_calls == []
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    if drift == "version":
        # Critique F5: the seat's own rotation -- refused before the
        # preservation, zero writes, no supersede/rebind/abandon rows.
        # Correction 71a462c7 packet 2: the login classification re-reads
        # the store once more after its own probe (read 4) before it
        # decides -- the rotated contents are exactly what it verified.
        assert isinstance(store, _DriftingStore) and store.drift_reads == 4
        assert excinfo.value.switch_id == switch_id
        assert store.read(seat_config) == rotated  # the rotation kept
        assert store.preserve_calls == [] and store._preserved == {}
        assert _switch_event_types(database, switch_id) == [
            "account_switch.begun",
            "account_switch.destination_verified",
        ]
        assert _alias_bindings(database, "seat", "max-a") == []
    else:
        assert isinstance(identity, _DriftingIdentity) and identity.drift_calls == 4
        assert _switch_event_types(database, switch_id) == [
            "account_switch.begun",
            "account_switch.destination_verified",
            "account_switch.store_adopt_intended",
        ]
        assert store.read_preserved(SEAT_IDENTITY.fingerprint()) == original
        assert store.read(seat_config) == original

    # Recoverable: abandon closes it without restoring anything (nothing
    # was adopted) and leaves both the live store and the preserved
    # item exactly as they are.
    outcome = await switch.abandon(switch_id, by="operator", reason="drift")
    assert outcome.phase == "abandoned" and outcome.replay is False
    assert store.restore_calls == [] and store.write_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None
    if drift == "version":
        # The retry: a NEW switch verifies the rotated credential,
        # preserves it and completes.
        retried = await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
        assert retried.phase == "completed" and retried.replay is False
        assert store.read_preserved(SEAT_IDENTITY.fingerprint()) == rotated
        assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    else:
        assert store.read_preserved(SEAT_IDENTITY.fingerprint()) == original


@pytest.mark.asyncio
async def test_second_seat_on_the_same_account_refuses_store_in_use_before_the_fence(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F4: two capped seats on ONE account (max-a and max-c,
    one shared subscription). The first switch takes its fence through
    ``execute`` (its ``begun`` carries the seat's probed account
    fingerprint) and dies right after; the second seat's ``execute``
    refuses ``store_in_use`` INSIDE ``_begin``'s transaction -- no
    ``begun`` event, no fence on cell-two, so its dispatch admission and
    rotation-claim gates see no open switch."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    generation_two = _seed_second_switchable_cell(database, profile_alias="max-c")
    for alias in ("max-a", "max-c"):
        _seed_capacity_observation(
            database, alias, state="capped", observed_at=NOW - timedelta(minutes=5)
        )
    for alias in ("max-b", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-c").config_dir: _seat_credential(refresh="c-refresh"),
            registry.get("max-b").config_dir: _dest_credential(),
            registry.get("max-d").config_dir: _dest_credential(),
        }
    )
    shared = FakeAccountIdentity(
        {
            str(registry.get("max-a").config_dir): SEAT_IDENTITY,
            str(registry.get("max-c").config_dir): SEAT_IDENTITY,  # same account
            str(registry.get("max-b").config_dir): DEST_IDENTITY,
            str(registry.get("max-d").config_dir): _ALIAS_IDENTITY["max-d"],
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=shared,
    )
    orig_append = switch._events.append

    def _crash_after_fence(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.destination_verified":
            raise _SimulatedCrash("killed right after the fence")
        return orig_append(connection, event_input)

    switch._events.append = _crash_after_fence  # type: ignore[method-assign]
    try:
        with pytest.raises(_SimulatedCrash):
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
    finally:
        switch._events.append = orig_append  # type: ignore[method-assign]
    first_id = open_switch_for_cell(database, "cell-demo")
    assert first_id is not None
    assert _switch_event_types(database, first_id) == ["account_switch.begun"]
    begun = _payloads(database, first_id, "account_switch.begun")[0]
    assert begun["seat_account_fingerprint"] == SEAT_IDENTITY.fingerprint()
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-two",
            session_id=SESSION_2,
            worker_generation=generation_two,
            source_alias="max-c",
            destination_alias="max-d",
        )

    assert excinfo.value.reason == "store_in_use"
    assert first_id in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-two") is None
    with database.transaction() as connection:
        assert open_switch_identity_in(connection, "cell-two") is None
    assert open_switch_for_cell(database, "cell-demo") == first_id
    assert store.preserve_calls == [] and store.write_calls == []
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-two'")
        == "active"
    )


@pytest.mark.asyncio
async def test_barrier_failure_with_verified_rollback_abandons_in_the_same_operation(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F3: a barrier failure whose rollback verifies closes the
    switch in the same operation -- exact journal ``..., store_adopted,
    rollback_intended, rolled_back, abandoned`` (by ``account_switch``,
    reason ``barrier_failed``), the refusal carries ``terminal=
    "abandoned"`` and the switch id, ``open_switch_for_cell`` is
    ``None``, and a replay (resume) is a zero-write no-op."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    refused = excinfo.value
    assert refused.reason == "barrier_failed"
    assert refused.terminal == "abandoned"
    switch_id = refused.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") is None
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
        "account_switch.store_adopt_intended",
        "account_switch.store_adopted",
        "account_switch.rollback_intended",
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    abandoned = _payloads(database, switch_id, "account_switch.abandoned")[-1]
    assert abandoned["by"] == "account_switch"
    assert abandoned["reason"] == "barrier_failed"
    assert abandoned["barrier_reason"] == "inference_capped"
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[-1]
    assert receipt["restored_credential_version"] == _credential_version(SEAT_TOKEN)
    assert store.read(seat_config) == original
    assert len(store.restore_calls) == 1
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )

    # Replay: a no-op.
    before = _event_count(database)
    outcome = await switch.resume(switch_id)
    assert outcome.ok is True
    assert outcome.phase == "abandoned" and outcome.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    assert len(store.restore_calls) == 1 and len(store.write_calls) == 1
    assert store.read(seat_config) == original
    # Abandoning it again is the same zero-write replay.
    again = await switch.abandon(switch_id, by="operator", reason="late")
    assert again.phase == "abandoned" and again.replay is True
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["destination_verified", "store_adopted", "adopted"])
async def test_duplicate_resume_at_a_non_terminal_phase_loses_stale_phase_zero_writes(
    database: Database, registry: ProfileRegistry, phase: str
) -> None:
    """Critique F5: a duplicate resume that read the aggregate at a
    NON-terminal phase while another resume drives it to the next
    (still non-terminal) phase loses that phase's revision CAS inside
    its write transaction: ``stale_phase``, zero writes -- no event, no
    store write, no restore, no capacity row -- and the switch stays
    open for the resume that is driving it."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    original = _seat_credential()
    store = FakeCredentialStore(
        {seat_config: dict(original), destination_config: _dest_credential()}
    )
    _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    winner = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    switch_id = await _verified_only(winner, database, generation, nonce="dup")
    events = winner._switch_events(switch_id)
    identity = winner._identity_from_events(events)
    evidence = await winner._verify_destination(switch_id, identity, events)
    if phase in ("store_adopted", "adopted"):
        await winner._adopt_store(switch_id, identity, evidence, events)
    if phase == "adopted":
        await winner._run_barrier(switch_id, identity, events)
    snapshot = winner._switch_events(switch_id)
    assert snapshot[-1].event_type == f"account_switch.{phase}"

    # The loser read the aggregate at exactly this revision ...
    loser = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    loser._switch_events = lambda _switch_id: list(snapshot)  # type: ignore[method-assign]

    # ... and the winner commits the NEXT non-terminal phase meanwhile.
    if phase == "destination_verified":
        # The winner journals its adoption intent and dies before the
        # external write (its own later resume recovers that); the seat
        # store is untouched, so the loser's own proofs all pass and it
        # reaches its intent transaction's CAS.
        orig_write = store.write_access_only

        def _crash(config_dir: Path, credential: Any) -> None:
            raise _SimulatedCrash("killed before the external write")

        store.write_access_only = _crash  # type: ignore[method-assign]
        try:
            with pytest.raises(_SimulatedCrash):
                await winner._adopt_store(switch_id, identity, evidence, snapshot)
        finally:
            store.write_access_only = orig_write  # type: ignore[method-assign]
        expected_next = "account_switch.store_adopt_intended"
    elif phase == "store_adopted":
        await winner._run_barrier(switch_id, identity, snapshot)
        expected_next = "account_switch.adopted"
        # The seat's cache reads as pre-switch again so the loser's own
        # barrier poll (not a same-account short-circuit) reaches its
        # ``adopted`` CAS.
        _write_usage_cache(seat_config, _usage_payload(SEAT_ACCOUNT_UUID))
    else:
        store._stores[str(destination_config)] = {
            **_dest_credential(),
            "accessToken": "dest-access-token-FAKE-rotated",
        }
        refreshed = await winner.refresh_mirror(switch_id)
        assert refreshed.phase == "mirror_refreshed"
        expected_next = "account_switch.mirror_refreshed"
    types_after_winner = _switch_event_types(database, switch_id)
    assert types_after_winner[-1] == expected_next
    before = _event_count(database)
    writes_before = list(store.write_calls)
    capacity_before = database.scalar(
        "SELECT count(*) FROM profile_capacity_observations"
    )
    seat_before = store.read(seat_config)
    preserved_before = store.read_preserved(evidence.seat_account_fingerprint)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await loser.resume(switch_id)

    assert excinfo.value.reason == "stale_phase"
    assert excinfo.value.terminal is None
    _assert_no_new_writes(database, event_count_before=before)
    assert _switch_event_types(database, switch_id) == types_after_winner
    assert store.write_calls == writes_before
    assert store.restore_calls == []
    assert store.read(seat_config) == seat_before
    assert store.read_preserved(evidence.seat_account_fingerprint) == preserved_before
    assert (
        database.scalar("SELECT count(*) FROM profile_capacity_observations")
        == capacity_before
    )
    assert open_switch_for_cell(database, "cell-demo") == switch_id


# --------------------------------------------------------------------------
# Sol correction f53b8ff7 packet 3: refresh_mirror write-ahead intent +
# live-store reconciliation; a mutating store call that outlives the
# shared deadline is an UNKNOWN outcome, never a zero-write claim.
# --------------------------------------------------------------------------


_ROTATED_DEST_TOKEN = "dest-access-token-FAKE-rotated"


def _rotated_destination_credential() -> dict[str, Any]:
    return {
        "accessToken": _ROTATED_DEST_TOKEN,
        "refreshToken": DEST_REFRESH,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }


def _event_ids(database: Database, switch_id: str, event_type: str) -> list[str]:
    rows = database.execute(
        "SELECT event_id FROM events WHERE aggregate_type = 'account_switch' "
        "AND aggregate_id = ? AND event_type = ? ORDER BY sequence",
        (switch_id, event_type),
    ).fetchall()
    return [str(row["event_id"]) for row in rows]


async def _completed_switch(
    database: Database, registry: ProfileRegistry, store: FakeCredentialStore
) -> str:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.ok is True and outcome.phase == "completed"
    return outcome.switch_id


@pytest.mark.asyncio
async def test_refresh_mirror_crash_after_write_before_receipt_reconciles_once_in_a_fresh_process(  # noqa: E501
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Required test 1: the refresh's credential write lands, then the
    process dies before ``mirror_refreshed`` commits. A FRESH process
    (its own ``Database.open`` and its own ``AccountSwitch``) reconciles
    the exact live version against the durable
    ``mirror_refresh_intended`` and appends exactly ONE receipt --
    performing no second write. A further refresh is then a zero-write
    ``mirror_current``."""

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    store._stores[str(destination_config)] = _rotated_destination_credential()
    writes_before = len(store.write_calls)

    orig_append = switch._events.append

    def _crash_on_receipt(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.mirror_refreshed":
            raise _SimulatedCrash("died after the refresh write, before its receipt")
        return orig_append(connection, event_input)

    switch._events.append = _crash_on_receipt  # type: ignore[method-assign]
    with pytest.raises(_SimulatedCrash):
        await switch.refresh_mirror(switch_id)

    # The external write landed; the intent is durable; no receipt exists.
    assert store.read(seat_config)["accessToken"] == _ROTATED_DEST_TOKEN
    assert len(store.write_calls) == writes_before + 1
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.mirror_refresh_intended"
    assert "account_switch.mirror_refreshed" not in types
    intent = _payloads(database, switch_id, "account_switch.mirror_refresh_intended")[
        -1
    ]
    assert intent["before_credential_version"] == _credential_version(DEST_TOKEN)
    assert intent["after_credential_version"] == _credential_version(
        _ROTATED_DEST_TOKEN
    )
    (intent_id,) = _event_ids(
        database, switch_id, "account_switch.mirror_refresh_intended"
    )
    database.close()

    # A fresh process: new connection, new service, same store.
    fresh_db = Database.open(db_path)
    try:
        fresh = _make_switch(
            fresh_db, registry, credential_store=store, barrier=FakeBarrier()
        )
        refreshed = await fresh.refresh_mirror(switch_id)

        assert refreshed.ok is True
        assert refreshed.phase == "mirror_refreshed"
        assert refreshed.replay is True
        assert len(store.write_calls) == writes_before + 1  # no second write
        receipts = _payloads(fresh_db, switch_id, "account_switch.mirror_refreshed")
        assert len(receipts) == 1
        assert receipts[0]["reconciled"] is True
        assert receipts[0]["intent_event_id"] == intent_id
        assert receipts[0]["destination_credential_version"] == (
            _credential_version(_ROTATED_DEST_TOKEN)
        )
        assert receipts[0]["before_credential_version"] == (
            _credential_version(DEST_TOKEN)
        )
        assert store.read(seat_config)["accessToken"] == _ROTATED_DEST_TOKEN

        again = await fresh.refresh_mirror(switch_id)
        assert again.phase == "mirror_current"
        assert len(store.write_calls) == writes_before + 1
        receipts = _payloads(fresh_db, switch_id, "account_switch.mirror_refreshed")
        assert len(receipts) == 1
    finally:
        fresh_db.close()


class _StallingStore(FakeCredentialStore):
    """A store whose next ``write_access_only`` blocks its worker thread
    (exactly like a hung ``security`` subprocess) until ``release`` is
    set -- then either lands the write or, with ``drop=True``, never
    does (the subprocess was killed before committing)."""

    def __init__(self, initial: Mapping[Path, dict[str, Any]]) -> None:
        super().__init__(initial)
        self.release = threading.Event()
        self.stall_next_write = False
        self.drop = False
        self.write_started = threading.Event()
        self.write_finished = threading.Event()

    def arm(self) -> None:
        """Arm the NEXT ``write_access_only`` call to stall. Resets
        ``write_started``/``write_finished`` so a caller's ``.wait()``
        on either one reports only the stalled call armed HERE, never a
        stale set from an earlier, unstalled write on this same store
        (``_completed_switch`` or an earlier attempt already called
        ``write_access_only`` unconditionally, which unconditionally
        sets ``write_finished`` at its own end)."""

        self.write_started.clear()
        self.write_finished.clear()
        self.stall_next_write = True

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        if self.stall_next_write:
            self.stall_next_write = False
            self.write_started.set()
            self.release.wait(timeout=10)
            if self.drop:
                self.write_finished.set()
                return
        super().write_access_only(config_dir, credential)
        self.write_finished.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("lands", [True, False], ids=["write-lands-late", "never"])
async def test_refresh_mirror_write_outliving_the_deadline_is_unknown_then_replay_converges(  # noqa: E501
    database: Database, registry: ProfileRegistry, lands: bool
) -> None:
    """Required test 2: the refresh's ``write_access_only`` outlives the
    shared deadline. The refusal is the typed
    ``credential_write_outcome_unknown`` -- pending, never a claim that
    nothing was written -- with the intent and a
    ``credential_write_outcome_unknown`` marker durable. Once the
    thread finishes (landing the write, or never landing it), replay
    converges to exactly ONE receipt: reconciled from the live store
    with no second write when it landed; completing the SAME intent
    with exactly one write when it never did."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = _StallingStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    store._stores[str(destination_config)] = _rotated_destination_credential()
    writes_before = len(store.write_calls)
    slow = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        clock=_WallClock(),  # type: ignore[arg-type]
        adoption_poll_deadline_seconds=0.3,
    )
    store.arm()
    store.drop = not lands

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await slow.refresh_mirror(switch_id)

    assert excinfo.value.reason == "credential_write_outcome_unknown"
    assert excinfo.value.terminal is None
    assert excinfo.value.switch_id == switch_id
    assert "nothing was written" not in str(excinfo.value)
    assert store.write_started.is_set()
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.mirror_refresh_intended",
        "account_switch.credential_write_outcome_unknown",
    ]
    (intent_id,) = _event_ids(
        database, switch_id, "account_switch.mirror_refresh_intended"
    )
    marker = _payloads(
        database, switch_id, "account_switch.credential_write_outcome_unknown"
    )[-1]
    assert marker["intent_event_id"] == intent_id
    assert marker["operation"] == "write_access_only"
    # The thread is still stalled: the store is untouched so far.
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN

    store.release.set()
    assert store.write_finished.wait(timeout=5)
    expected_writes = writes_before + (1 if lands else 0)
    assert len(store.write_calls) == expected_writes
    # ``write_finished`` fires a hair before the executor's own Future
    # reports ``done()`` (Sol correction 034ca33a packet 3 tracks the
    # latter); settle that tiny gap before replaying.
    while _mutation_still_pending(intent_id):
        await asyncio.sleep(0.005)

    replay = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    refreshed = await replay.refresh_mirror(switch_id)

    assert refreshed.ok is True
    assert refreshed.phase == "mirror_refreshed"
    assert refreshed.replay is lands
    assert store.read(seat_config)["accessToken"] == _ROTATED_DEST_TOKEN
    assert len(store.write_calls) == writes_before + 1  # exactly one write, ever
    receipts = _payloads(database, switch_id, "account_switch.mirror_refreshed")
    assert len(receipts) == 1
    assert receipts[0]["reconciled"] is lands
    assert receipts[0]["intent_event_id"] == intent_id
    intent_ids = _event_ids(
        database, switch_id, "account_switch.mirror_refresh_intended"
    )
    assert len(intent_ids) == 1
    again = await replay.refresh_mirror(switch_id)
    assert again.phase == "mirror_current"


@pytest.mark.asyncio
async def test_refresh_mirror_replay_while_write_still_running_refuses_without_a_second_write(  # noqa: E501
    database: Database, registry: ProfileRegistry
) -> None:
    """Sol correction 034ca33a packet 3: the exact gap the candidate
    test above (pre-correction) missed by waiting for the stalled
    worker to finish before replaying. While the FIRST
    ``write_access_only`` for a pending mirror-refresh intent is STILL
    running in its worker thread -- neither landed nor confirmed
    dropped -- an IMMEDIATE replay (a fresh ``AccountSwitch`` wrapping
    the SAME store, in this same process) must never start a second
    write and must never report success: it refuses the typed
    ``credential_write_pending``, zero writes, zero new events. Once
    the original write lands, the NEXT replay reconciles it as exactly
    one receipt -- still with no second write, ever."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = _StallingStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    store._stores[str(destination_config)] = _rotated_destination_credential()
    writes_before = len(store.write_calls)
    slow = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        clock=_WallClock(),  # type: ignore[arg-type]
        adoption_poll_deadline_seconds=0.3,
    )
    store.arm()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await slow.refresh_mirror(switch_id)

    assert excinfo.value.reason == "credential_write_outcome_unknown"
    assert store.write_started.is_set()
    (intent_id,) = _event_ids(
        database, switch_id, "account_switch.mirror_refresh_intended"
    )
    events_before_replay = _event_count(database)

    # STILL BLOCKED: an immediate replay from a fresh ``AccountSwitch``
    # wrapping the same store must not start a second write.
    replay = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    with pytest.raises(AccountSwitchRefused) as pending:
        await replay.refresh_mirror(switch_id)

    assert pending.value.reason == "credential_write_pending"
    assert pending.value.terminal is None
    assert len(store.write_calls) == writes_before  # no second write started
    assert _payloads(database, switch_id, "account_switch.mirror_refreshed") == []
    assert (
        len(_event_ids(database, switch_id, "account_switch.mirror_refresh_intended"))
        == 1
    )  # no second intent either
    _assert_no_new_writes(database, event_count_before=events_before_replay)
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN  # untouched so far

    # Release: the original write lands.
    store.release.set()
    assert store.write_finished.wait(timeout=5)
    while _mutation_still_pending(intent_id):
        await asyncio.sleep(0.005)
    assert len(store.write_calls) == writes_before + 1

    outcome = await replay.refresh_mirror(switch_id)

    assert outcome.ok is True
    assert outcome.phase == "mirror_refreshed"
    assert outcome.replay is True
    assert len(store.write_calls) == writes_before + 1  # exactly one write, ever
    receipts = _payloads(database, switch_id, "account_switch.mirror_refreshed")
    assert len(receipts) == 1
    assert receipts[0]["reconciled"] is True
    assert receipts[0]["intent_event_id"] == intent_id
    assert store.read(seat_config)["accessToken"] == _ROTATED_DEST_TOKEN


@pytest.mark.asyncio
async def test_adopt_write_outliving_the_deadline_is_unknown_then_resume_converges(
    database: Database, registry: ProfileRegistry
) -> None:
    """The same rule applied to adoption's mirror write (``_adopt_store``
    shares the helper): a write that outlives the deadline refuses
    ``credential_write_outcome_unknown`` (never ``deadline_exhausted``),
    leaves ``store_adopt_intended`` pending, and once the late write
    lands a resume reconciles the live store -- one ``store_adopted``,
    no second write, then completes."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = _StallingStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    slow = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        clock=_WallClock(),  # type: ignore[arg-type]
        adoption_poll_deadline_seconds=0.3,
    )
    store.arm()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await slow.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "credential_write_outcome_unknown"
    assert excinfo.value.terminal is None
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.store_adopt_intended",
        "account_switch.credential_write_outcome_unknown",
    ]
    (intent_id,) = _event_ids(
        database, switch_id, "account_switch.store_adopt_intended"
    )
    marker = _payloads(
        database, switch_id, "account_switch.credential_write_outcome_unknown"
    )[-1]
    assert marker["intent_event_id"] == intent_id

    store.release.set()
    assert store.write_finished.wait(timeout=5)
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert len(store.write_calls) == 1

    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await fresh.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    assert len(store.write_calls) == 1  # the late write; never a second one
    assert len(_event_ids(database, switch_id, "account_switch.store_adopted")) == 1


# --------------------------------------------------------------------------
# Sol correction f53b8ff7 packet 2, hardened by Sol correction 034ca33a
# packet 2: the production barrier composition (no pane-input ownership)
# never sends the probe -- it always answers ``probe_unavailable``, which
# is an ABSENCE of pane evidence, never a healthy one. Cache identity plus
# auth status alone can therefore never complete a switch through this
# boundary; every attempt stays the typed, recoverable
# ``adoption_uncertain`` until an ownership-bearing composition (or an
# operator) resolves it.
# --------------------------------------------------------------------------


class _ProductionBarrierUnderTest:
    """``_make_switch``'s sleep hook calls ``observe_wait``; every PORT
    method here delegates, untouched, to the PRODUCTION
    ``cmux_surfaces.CmuxAdoptionBarrier`` composed exactly as
    ``account_switch._default_factory`` does -- no ``input_ownership``."""

    def __init__(self, inner: CmuxAdoptionBarrier, *, on_wait: Any = None) -> None:
        self.inner = inner
        self._on_wait = on_wait
        self._waits = 0

    def observe_wait(self, seconds: float) -> None:
        self._waits += 1
        if self._on_wait is not None:
            self._on_wait(self._waits)

    def auth_status(self, profile_env: Mapping[str, str]) -> AuthStatus:
        return self.inner.auth_status(profile_env)

    async def bounded_inference(
        self, pane_ref: CmuxSurfaceRef, *, deadline: Any = None
    ) -> str:
        return await self.inner.bounded_inference(pane_ref, deadline=deadline)


_HEALTHY_AUTH_STATUS = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "subscriptionType": "max",
}


def _production_barrier(
    port: FakePort, *, on_wait: Any = None
) -> tuple[_ProductionBarrierUnderTest, FakeAuthStatusCommand]:
    command = FakeAuthStatusCommand(dict(_HEALTHY_AUTH_STATUS))
    return (
        _ProductionBarrierUnderTest(
            CmuxAdoptionBarrier(port, command=command), on_wait=on_wait
        ),
        command,
    )


@pytest.mark.asyncio
async def test_production_barrier_without_ownership_stays_uncertain_on_cache_evidence_alone(  # noqa: E501
    database: Database, registry: ProfileRegistry
) -> None:
    """Required test (c), corrected by Sol correction 034ca33a packet 2:
    composed like production (no ownership port), the barrier answers
    ``probe_unavailable`` on EVERY poll -- the pane is never read and
    never written. Even once the incumbent's own usage cache freshly
    names the destination account's login-artifact identity, and a
    fresh auth-status probe would read healthy, that cache-plus-status
    pair is NOT a correlated healthy inference from the incumbent
    pane/process (``probe_unavailable`` is an absence of pane evidence,
    never a healthy one) -- so the switch must NOT complete from it: it
    stays open, typed ``adoption_uncertain``, recoverable via a later
    resume or an abandon. This replaces the prior (incorrect)
    ``..._adopts_on_cache_evidence_alone`` test, whose bound acceptance
    criterion this exact scenario violated."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])

    def _catch_up(_attempt: int) -> None:
        _write_usage_cache(
            seat_config,
            _usage_payload(DEST_ACCOUNT_UUID, fetched_at_ms=_time.time() * 1000),
        )

    barrier, command = _production_barrier(port, on_wait=_catch_up)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "adoption_uncertain"
    assert excinfo.value.terminal is None
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    assert port.screen_reads == 0
    assert port.probed == [] and port.probe_nonces == []
    # Never consulted: ``proven`` never became true, so the closing
    # auth-status probe never ran either.
    assert command.calls == []
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.adoption_uncertain"
    assert "account_switch.adopted" not in types
    assert "account_switch.rollback_intended" not in types
    assert "account_switch.abandoned" not in types
    uncertain = _payloads(database, switch_id, "account_switch.adoption_uncertain")
    assert len(uncertain) == 1
    assert uncertain[-1]["probe"] == "unavailable"
    assert uncertain[-1]["usage_cache_evidence"] is True  # the cache DID catch up
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN  # never rolled back


@pytest.mark.asyncio
async def test_production_barrier_without_cache_evidence_is_adoption_uncertain(
    database: Database, registry: ProfileRegistry
) -> None:
    """Required test (c), uncertain half: no probe evidence can exist and
    the cache evidence never arrives in budget -> the typed
    ``adoption_uncertain`` refusal. Never a blind success: nothing is
    bound; and not an automatic rollback either: the switch stays open
    at ``store_adopted`` with one durable ``adoption_uncertain`` event
    (idempotent across a repeat resume). Sol correction 034ca33a packet
    2: without ownership this boundary can NEVER produce a correlated
    healthy inference, so the incumbent's cache evidence arriving later
    still does not complete the switch -- it stays typed/recoverable
    every time (see the companion
    ``..._stays_uncertain_on_cache_evidence_alone`` test for that exact
    scenario)."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, _command = _production_barrier(port)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "adoption_uncertain"
    assert excinfo.value.terminal is None
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.adoption_uncertain"
    assert "account_switch.rollback_intended" not in types
    assert "account_switch.abandoned" not in types
    assert "account_switch.adopted" not in types
    assert store.restore_calls == []
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert port.screen_reads == 0 and port.probed == []
    uncertain = _payloads(database, switch_id, "account_switch.adoption_uncertain")
    assert len(uncertain) == 1
    assert uncertain[0]["probe"] == "unavailable"
    assert uncertain[0]["usage_cache_evidence"] is False

    # A repeat resume with still no evidence: same typed refusal, no
    # second uncertain event, nothing rolled back.
    with pytest.raises(AccountSwitchRefused) as again:
        await switch.resume(switch_id)
    assert again.value.reason == "adoption_uncertain"
    assert len(_payloads(database, switch_id, "account_switch.adoption_uncertain")) == 1
    assert store.restore_calls == []

    # The incumbent's own evidence arrives later too -- still never a
    # completion: without ownership no correlated healthy inference can
    # EVER exist at this boundary, so cache evidence alone still cannot
    # complete the switch (Sol correction 034ca33a packet 2). The same
    # typed refusal recurs and the switch stays open.
    _write_usage_cache(
        seat_config,
        _usage_payload(DEST_ACCOUNT_UUID, fetched_at_ms=_time.time() * 1000 + 5_000),
    )
    with pytest.raises(AccountSwitchRefused) as still_uncertain:
        await switch.resume(switch_id)

    assert still_uncertain.value.reason == "adoption_uncertain"
    assert still_uncertain.value.terminal is None
    assert "account_switch.adopted" not in _switch_event_types(database, switch_id)
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    assert store.restore_calls == []


# --------------------------------------------------------------------------
# INFRA-510: adoption proven from the seat's own live usage meters. The
# native client stamps ``cachedUsageUtilization.accountUuid`` from the
# directory's ``oauthAccount`` (the seat's ORIGINAL login, which a switch
# never rewrites), so these fixtures model the real client: after the
# switch the seat's cache still names the SEAT's account UUID while its
# meters are the destination account's.
# --------------------------------------------------------------------------


class FakeSeatUsageRead:
    """A non-secret ``SeatUsageReadPort`` double: records the environment
    of each read and rewrites the seat's cache the way the native client
    does -- ``accountUuid`` from the seat's login artifact, meters from
    whichever account ``meters_of`` names."""

    def __init__(
        self,
        seat_config: Path,
        *,
        week_resets_at: datetime,
        week_percent: int = 82,
    ) -> None:
        self.seat_config = seat_config
        self.week_resets_at = week_resets_at
        self.week_percent = week_percent
        self.calls: list[dict[str, str]] = []
        self.timeouts: list[float] = []

    def refresh(
        self, profile_env: Mapping[str, str], *, timeout_seconds: float
    ) -> bool:
        self.calls.append(dict(profile_env))
        self.timeouts.append(timeout_seconds)
        _write_usage_cache(
            self.seat_config,
            _meter_usage(
                SEAT_ACCOUNT_UUID,
                week_percent=self.week_percent,
                week_resets_at=self.week_resets_at,
                fetched_at_ms=_time.time() * 1000 + 1_000,
            ),
        )
        return True


def _meters_world(
    database: Database,
    registry: ProfileRegistry,
    *,
    seat_week_resets_at: datetime | None = SEAT_WEEK_RESET,
    destination_week_resets_at: datetime = DEST_WEEK_RESET,
) -> tuple[int, Path, Path, FakeCredentialStore]:
    """A switchable max-a seat whose pre-switch cache shows its own
    account's week, and a max-b destination whose own read shows its
    week (distinct reset instants, distinct account UUIDs)."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    if seat_week_resets_at is not None:
        _write_usage_cache(
            seat_config,
            _meter_usage(
                SEAT_ACCOUNT_UUID,
                week_percent=88,
                week_resets_at=seat_week_resets_at,
                fetched_at_ms=_time.time() * 1000 - 60_000,
            ),
        )
    _write_usage_cache(
        destination_config,
        _meter_usage(
            DEST_ACCOUNT_UUID,
            week_percent=80,
            week_resets_at=destination_week_resets_at,
            fetched_at_ms=_time.time() * 1000 - 30_000,
        ),
    )
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    return generation, seat_config, destination_config, store


@pytest.mark.asyncio
async def test_adoption_completes_when_seat_usage_read_shows_destination(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510 acceptance: composed like production (no pane-input
    ownership -> ``probe_unavailable``), the barrier runs ONE usage read
    under the SEAT's config dir; the seat's fresh meters reset at the
    destination account's weekly instant, so adoption is proven and the
    switch completes -- including the seat's ``account_alias.bound``
    rebind INFRA-456's drift notice relies on."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, command = _production_barrier(port)
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=DEST_WEEK_RESET)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
        usage_read=usage_read,
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    switch_id = outcome.switch_id
    # The read ran once, in the seat directory only, under the scrubbed
    # identity environment (no inherited CLAUDE* marker).
    assert len(usage_read.calls) == 1
    assert 0 < usage_read.timeouts[0] <= 3.0  # the attempt's remaining budget
    env = usage_read.calls[0]
    assert env["CLAUDE_CONFIG_DIR"] == str(seat_config)
    assert [key for key in env if key.startswith("CLAUDE")] == ["CLAUDE_CONFIG_DIR"]
    assert port.probed == [] and port.screen_reads == 0
    assert len(command.calls) == 1  # the closing auth-status probe
    types = _switch_event_types(database, switch_id)
    assert "account_switch.adoption_uncertain" not in types
    assert types[-3:] == [
        "account_switch.adopted",
        "account_switch.bound",
        "account_switch.completed",
    ]
    adopted = _payloads(database, switch_id, "account_switch.adopted")[-1]
    assert adopted["proof"] == "seat_store_meters_match_destination"
    # Merger 11276617 P1: the running process was never observed (no pane
    # probe, and its own cache never named the destination) -- the read
    # the barrier ran authenticates with the seat STORE's credential, so
    # the result claims a store-level adoption, never a live one.
    assert adopted["adoption_scope"] == "seat_store"
    assert adopted["probe"] == "unavailable"
    assert adopted["seat_usage_read"] is True
    assert adopted["seat_usage_read_state"] == "ran"
    assert "credential store is proven" in outcome.detail
    assert "running session adopts it on its next credential read" in (
        outcome.detail
    )
    rebind = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'account_alias.bound' "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    rebind_payload = json.loads(str(rebind["payload_json"]))
    assert rebind_payload["kind"] == "seat" and rebind_payload["alias"] == "max-a"
    assert rebind_payload["account_uuid_fingerprint"] == _identity_fingerprint(
        DEST_ACCOUNT_UUID
    )
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert open_switch_for_cell(database, "cell-demo") is None

    # Replay: a second resume of the completed switch writes nothing and
    # runs no further usage read.
    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.ok is True and replay.replay is True
    assert _event_count(database) == before
    assert len(usage_read.calls) == 1


@pytest.mark.asyncio
async def test_adoption_stays_uncertain_while_seat_usage_read_shows_source(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510: the seat's fresh read still resets at the SOURCE
    account's weekly instant (the credential has not been adopted) --
    the switch stays open, typed ``adoption_uncertain``, nothing rolled
    back. A later resume whose read shows the destination completes it
    (the supported recovery)."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, command = _production_barrier(port)
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=SEAT_WEEK_RESET)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
        usage_read=usage_read,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "adoption_uncertain"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    assert len(usage_read.calls) == 1
    assert command.calls == []
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.adoption_uncertain"
    assert "account_switch.adopted" not in types
    assert "account_switch.rollback_intended" not in types
    uncertain = _payloads(database, switch_id, "account_switch.adoption_uncertain")
    assert uncertain[-1]["usage_meter_evidence"] is False
    assert uncertain[-1]["seat_usage_read"] is True
    assert store.restore_calls == []
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN

    # The credential is adopted later: the next resume's read shows the
    # destination's week and completes the switch.
    usage_read.week_resets_at = DEST_WEEK_RESET
    outcome = await switch.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    assert len(usage_read.calls) == 2
    adopted = _payloads(database, switch_id, "account_switch.adopted")
    assert len(adopted) == 1
    assert adopted[0]["proof"] == "seat_store_meters_match_destination"
    assert len(_payloads(database, switch_id, "account_switch.adoption_uncertain")) == 1


def _production_meter_switch(
    database: Database,
    registry: ProfileRegistry,
    store: FakeCredentialStore,
    usage_read: FakeSeatUsageRead,
) -> AccountSwitch:
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, _command = _production_barrier(port)
    return _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
        usage_read=usage_read,
    )


async def _execute_max_a_to_max_b(switch: AccountSwitch, generation: int) -> Any:
    return await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )


@pytest.mark.asyncio
async def test_meters_that_cannot_tell_the_accounts_apart_prove_nothing_on_resume(
    database: Database, registry: ProfileRegistry
) -> None:
    """Source and destination weeks reset at the same instant: the
    meters cannot distinguish the accounts. The source's reset is
    journaled on ``destination_verified`` BEFORE the credential write,
    so a resume -- whose seat cache is by then newer than
    ``store_adopted`` -- still compares against it and stays
    ``adoption_uncertain`` (critique F1)."""

    generation, seat_config, _dest, store = _meters_world(
        database, registry, seat_week_resets_at=DEST_WEEK_RESET
    )
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=DEST_WEEK_RESET)
    switch = _production_meter_switch(database, registry, store, usage_read)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)
    assert excinfo.value.reason == "adoption_uncertain"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    verified = _payloads(database, switch_id, "account_switch.destination_verified")
    assert datetime.fromisoformat(verified[0]["source_weekly_reset"]) == (
        DEST_WEEK_RESET
    )

    with pytest.raises(AccountSwitchRefused) as again:
        await switch.resume(switch_id)
    assert again.value.reason == "adoption_uncertain"
    assert len(usage_read.calls) == 2
    assert "account_switch.adopted" not in _switch_event_types(database, switch_id)
    assert store.restore_calls == []


@pytest.mark.asyncio
async def test_unknown_source_week_proves_nothing(
    database: Database, registry: ProfileRegistry
) -> None:
    """No seat cache before the credential write: the source's week is
    unknown (journaled ``None``), so even a read showing the
    destination's week proves nothing -- ``adoption_uncertain``, with
    the reason journaled -- on the first attempt and on resume."""

    generation, seat_config, _dest, store = _meters_world(
        database, registry, seat_week_resets_at=None
    )
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=DEST_WEEK_RESET)
    switch = _production_meter_switch(database, registry, store, usage_read)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)
    assert excinfo.value.reason == "adoption_uncertain"
    assert "source week unknown" in str(excinfo.value)
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    uncertain = _payloads(database, switch_id, "account_switch.adoption_uncertain")
    assert uncertain[-1]["source_weekly_reset_known"] is False
    with pytest.raises(AccountSwitchRefused) as again:
        await switch.resume(switch_id)
    assert again.value.reason == "adoption_uncertain"
    assert "account_switch.adopted" not in _switch_event_types(database, switch_id)


@pytest.mark.asyncio
async def test_seat_cache_from_before_the_seats_last_binding_is_not_the_source_week(
    database: Database, registry: ProfileRegistry
) -> None:
    """A seat cache fetched no later than the seat's newest account
    binding may describe the account it ran before: its reset is not
    journaled as the source week."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_alias.bound",
                aggregate_type="account_alias",
                aggregate_id="account_alias:seat:max-a",
                payload={
                    "kind": "seat",
                    "alias": "max-a",
                    "account_uuid_fingerprint": _identity_fingerprint(
                        SEAT_ACCOUNT_UUID
                    ),
                },
            ),
        )
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=DEST_WEEK_RESET)
    switch = _production_meter_switch(database, registry, store, usage_read)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)

    assert excinfo.value.reason == "adoption_uncertain"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    verified = _payloads(database, switch_id, "account_switch.destination_verified")
    assert verified[0]["source_weekly_reset"] is None


@pytest.mark.asyncio
async def test_adopted_destination_week_exhausted_rolls_back(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F2: the seat's fresh read shows the destination's week --
    and that week at 100%. The seat adopted an exhausted account: the
    barrier fails as capped, the preserved credential is restored and
    the switch abandoned; nothing is bound."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    usage_read = FakeSeatUsageRead(
        seat_config, week_resets_at=DEST_WEEK_RESET, week_percent=100
    )
    switch = _production_meter_switch(database, registry, store, usage_read)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)

    assert excinfo.value.reason == "barrier_failed"
    assert excinfo.value.terminal == "abandoned"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    types = _switch_event_types(database, switch_id)
    assert "account_switch.adopted" not in types
    assert "account_switch.bound" not in types
    assert types[-1] == "account_switch.abandoned"
    intents = _payloads(database, switch_id, "account_switch.rollback_intended")
    assert intents[-1]["reason"] == "destination_all_models_weekly_exhausted"
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_destination_reading_from_a_past_week_is_ignored_for_the_proof(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F3: the destination's only reading is from a week that
    already reset (an idle account's old cache). It can never match the
    seat's current week, so it is ignored and the journaled reason says
    so: ``destination_meters: past_week``."""

    generation, seat_config, _dest, store = _meters_world(
        database, registry, destination_week_resets_at=NOW - timedelta(days=5)
    )
    usage_read = FakeSeatUsageRead(
        seat_config, week_resets_at=NOW - timedelta(days=5)
    )
    switch = _production_meter_switch(database, registry, store, usage_read)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)

    assert excinfo.value.reason == "adoption_uncertain"
    assert "destination meters past_week" in str(excinfo.value)
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    uncertain = _payloads(database, switch_id, "account_switch.adoption_uncertain")
    assert uncertain[-1]["destination_meters"] == "past_week"


@pytest.mark.asyncio
async def test_resume_skips_the_usage_read_once_the_seat_store_holds_a_full_credential(
    database: Database, registry: ProfileRegistry
) -> None:
    """Merger 11276617 P2: after ``adoption_uncertain`` the live process
    (or an operator ``/login``) writes a FULL credential back into the
    seat store. A resume reaches the barrier without re-running
    adoption; the pre-spawn gate re-reads the store, finds a refresh
    token, and spawns nothing -- the read can never be a second refresh
    holder (INFRA-434 I1)."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=SEAT_WEEK_RESET)
    switch = _production_meter_switch(database, registry, store, usage_read)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)
    assert excinfo.value.reason == "adoption_uncertain"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert len(usage_read.calls) == 1

    written = store.read(seat_config)
    store._stores[str(seat_config)] = {**written, "refreshToken": "late-refresh-FAKE"}

    with pytest.raises(AccountSwitchRefused):
        await switch.resume(switch_id)

    assert len(usage_read.calls) == 1  # zero reads on the resume
    assert "account_switch.adopted" not in _switch_event_types(database, switch_id)


@pytest.mark.asyncio
async def test_resume_skips_the_usage_read_when_the_seat_store_version_changed(
    database: Database, registry: ProfileRegistry
) -> None:
    """The same gate on an access-only store that no longer holds the
    mirror this switch wrote: nothing is spawned."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=SEAT_WEEK_RESET)
    switch = _production_meter_switch(database, registry, store, usage_read)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute_max_a_to_max_b(switch, generation)
    switch_id = excinfo.value.switch_id
    assert switch_id is not None

    store._stores[str(seat_config)] = {
        "accessToken": "someone-elses-access-token-FAKE",
        "expiresAt": _dest_credential()["expiresAt"],
    }
    with pytest.raises(AccountSwitchRefused):
        await switch.resume(switch_id)

    assert len(usage_read.calls) == 1
    assert "account_switch.adopted" not in _switch_event_types(database, switch_id)


@pytest.mark.asyncio
async def test_seat_usage_read_never_runs_outside_a_seat_store(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-434 S1: no native turn in a canonical store. The read is
    gated on the directory classifying as a registered seat store;
    anything else (here forced) skips it, and the switch stays
    ``adoption_uncertain`` rather than reading elsewhere."""

    generation, seat_config, _dest, store = _meters_world(database, registry)
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, _command = _production_barrier(port)
    usage_read = FakeSeatUsageRead(seat_config, week_resets_at=DEST_WEEK_RESET)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
        usage_read=usage_read,
    )
    real_store_kind = switch._store_kind

    def _classify(config_dir: Path) -> Any:
        # Only once the barrier runs (after the mirror write).
        if config_dir == seat_config and (
            "account_switch.store_adopted" in _all_switch_types(database)
        ):
            return "canonical"
        return real_store_kind(config_dir)

    switch._store_kind = _classify  # type: ignore[method-assign]

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "adoption_uncertain"
    assert usage_read.calls == []


def _all_switch_types(database: Database) -> list[str]:
    return [
        str(row["event_type"])
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_type = 'account_switch'"
        ).fetchall()
    ]


def test_claude_usage_read_runs_the_census_read_in_the_given_dir() -> None:
    """The production port execs ``claude -p /usage`` directly (argv
    list, no shell) under the scrubbed identity environment, bounded,
    and reports only completion -- the output never travels."""

    from hermes_orchestrator.account_switch import SEAT_USAGE_READ_ARGV, ClaudeUsageRead

    seen: list[tuple[list[str], dict[str, Any]]] = []

    def _run(argv: list[str], **kwargs: Any) -> Any:
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="meters", stderr="")

    ok = ClaudeUsageRead(timeout_seconds=7.0, run=_run).refresh(
        {"CLAUDE_CONFIG_DIR": "/seat/dir", "CLAUDECODE": "1", "PATH": "/bin"},
        timeout_seconds=30.0,
    )

    assert ok is True
    argv, kwargs = seen[0]
    assert argv == list(SEAT_USAGE_READ_ARGV) == ["claude", "-p", "/usage"]
    assert kwargs["env"] == {"CLAUDE_CONFIG_DIR": "/seat/dir", "PATH": "/bin"}
    assert kwargs["timeout"] == 7.0 and "shell" not in kwargs

    # Critique F4: the child is killed at the caller's remaining budget
    # when that is shorter, and never spawned with no budget left.
    ClaudeUsageRead(timeout_seconds=60.0, run=_run).refresh(
        {"CLAUDE_CONFIG_DIR": "/seat/dir"}, timeout_seconds=2.5
    )
    assert seen[-1][1]["timeout"] == 2.5
    spawned = len(seen)
    assert (
        ClaudeUsageRead(run=_run).refresh(
            {"CLAUDE_CONFIG_DIR": "/seat/dir"}, timeout_seconds=0.0
        )
        is False
    )
    assert len(seen) == spawned

    def _timeout(argv: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 7.0)

    assert (
        ClaudeUsageRead(run=_timeout).refresh(
            {"CLAUDE_CONFIG_DIR": "/d"}, timeout_seconds=5.0
        )
        is False
    )


# --------------------------------------------------------------------------
# INFRA-388: canonical account protection, server-verified UUID binding,
# alias bindings, revoked grants, and verified manual seat logins. Every
# store is a ``FakeCredentialStore`` keyed by config dir (never a real
# keychain item); every token/UUID/email below is an obviously fake literal.
# --------------------------------------------------------------------------

CANON_A_UUID = "canonical-a-account-uuid-FAKE"
CANON_B_UUID = "canonical-b-account-uuid-FAKE"
CANON_A_TOKEN = "canonical-a-access-token-FAKE"
CANON_A_REFRESH = "canonical-a-refresh-token-FAKE"
CANON_B_TOKEN = "canonical-b-access-token-FAKE"
CANON_B_REFRESH = "canonical-b-refresh-token-FAKE"
SEAT_C_ON_A_TOKEN = "seat-c-on-a-access-token-FAKE"
SEAT_D_ON_B_TOKEN = "seat-d-on-b-access-token-FAKE"
LOGIN_B_TOKEN = "manual-login-b-access-token-FAKE"
LOGIN_B_REFRESH = "manual-login-b-refresh-token-FAKE"
LOGIN_M_UUID = "manual-login-unknown-account-uuid-FAKE"
LOGIN_M_TOKEN = "manual-login-unknown-access-token-FAKE"
LOGIN_M_REFRESH = "manual-login-unknown-refresh-token-FAKE"
CANON_A_IDENTITY = AccountIdentity(
    org_id="org-canon-a", email="canon-a@example.invalid", config_directory=None
)
CANON_B_IDENTITY = AccountIdentity(
    org_id="org-canon-b", email="canon-b@example.invalid", config_directory=None
)
LOGIN_M_IDENTITY = AccountIdentity(
    org_id="org-manual", email="manual-login@example.invalid", config_directory=None
)
ALL_FAKE_SECRETS = (
    SEAT_TOKEN,
    SEAT_REFRESH,
    DEST_TOKEN,
    DEST_REFRESH,
    CANON_A_TOKEN,
    CANON_A_REFRESH,
    CANON_B_TOKEN,
    CANON_B_REFRESH,
    SEAT_C_ON_A_TOKEN,
    SEAT_D_ON_B_TOKEN,
    LOGIN_B_TOKEN,
    LOGIN_B_REFRESH,
    LOGIN_M_TOKEN,
    LOGIN_M_REFRESH,
    CANON_A_UUID,
    CANON_B_UUID,
    LOGIN_M_UUID,
    SEAT_ACCOUNT_UUID,
    DEST_ACCOUNT_UUID,
    CANON_A_IDENTITY.email,
    CANON_B_IDENTITY.email,
    LOGIN_M_IDENTITY.email,
)


def _credential(token: str, refresh: str | None, hours: int = 6) -> dict[str, Any]:
    value: dict[str, Any] = {
        "accessToken": token,
        "expiresAt": int((NOW + timedelta(hours=hours)).timestamp() * 1000),
    }
    if refresh is not None:
        value["refreshToken"] = refresh
    return value


def _assert_no_secret_in_journal(database: Database) -> None:
    text = _all_event_text(database)
    for secret in ALL_FAKE_SECRETS:
        assert secret not in text


class StoreBackedIdentity(FakeAccountIdentity):
    """An identity double that -- like the native client run with a
    mirrored access token -- resolves the account behind whatever
    credential the probed directory's store CURRENTLY holds (token ->
    identity); its bounded turn refreshes that directory's login
    artifact on success, its ``auth status`` read stays passive."""

    def __init__(
        self,
        store: FakeCredentialStore,
        by_token: Mapping[str, AccountIdentity],
        **kwargs: Any,
    ) -> None:
        super().__init__({}, **kwargs)
        self._store = store
        self._by_token = dict(by_token)

    def _identity_for(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        config_dir = profile_env.get("CLAUDE_CONFIG_DIR", "")
        credential = self._store.read(Path(config_dir)) or {}
        return self._by_token.get(str(credential.get("accessToken") or ""))


def _token_identities() -> dict[str, AccountIdentity]:
    return {
        SEAT_TOKEN: SEAT_IDENTITY,
        DEST_TOKEN: DEST_IDENTITY,
        CANON_A_TOKEN: CANON_A_IDENTITY,
        CANON_B_TOKEN: CANON_B_IDENTITY,
        SEAT_C_ON_A_TOKEN: CANON_A_IDENTITY,
        SEAT_D_ON_B_TOKEN: CANON_B_IDENTITY,
        LOGIN_B_TOKEN: CANON_B_IDENTITY,
        LOGIN_M_TOKEN: LOGIN_M_IDENTITY,
    }


def _canonical_registry(tmp_path: Path, registry: ProfileRegistry) -> AccountRegistry:
    """Two canonical accounts under ``<tmp>/.claude-accounts/{a,b}`` --
    disjoint from every seat directory, as the loader requires."""

    return AccountRegistry(
        tuple(
            AccountConfig(alias, tmp_path / ".claude-accounts" / alias)
            for alias in ("a", "b")
        ),
        seats=registry,
    )


async def _canonical_world(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[AccountRegistry, FakeCredentialStore, StoreBackedIdentity, int]:
    """The operator's layout in miniature: seat ``max-a`` holds its own
    complete login (account S); canonical ``a``/``b`` hold complete,
    enrolled credentials of accounts A/B; legacy seats ``max-c``/``max-d``
    run A/B on their own logins (verified, with capacity evidence) --
    which is what makes A/B's capacity attributable to the canonical
    aliases. Both canonical aliases are enrolled through the production
    ``verify_alias`` (the ``verify-account`` CLI's operation)."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(b_dir, CANON_B_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-d").config_dir, CANON_B_UUID)
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-c").config_dir: _credential(
                SEAT_C_ON_A_TOKEN, "seat-c-refresh-FAKE"
            ),
            registry.get("max-d").config_dir: _credential(
                SEAT_D_ON_B_TOKEN, "seat-d-refresh-FAKE"
            ),
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            b_dir: _credential(CANON_B_TOKEN, CANON_B_REFRESH),
        }
    )
    identity = StoreBackedIdentity(store, _token_identities())
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    for kind, alias in (
        ("canonical", "a"),
        ("canonical", "b"),
        ("seat", "max-c"),
        ("seat", "max-d"),
    ):
        verified = await switch.verify_alias(kind, alias)
        assert verified.replay is False and verified.reason == "first_verification"
    assert store.write_calls == [] and store.preserve_calls == []
    return accounts, store, identity, generation


def _alias_bindings(database: Database, kind: str, alias: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'account_alias.bound' "
        "AND aggregate_id = ? ORDER BY sequence",
        (f"account_alias:{kind}:{alias}",),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _bound_uuid_fingerprints(database: Database, seat_alias: str) -> list[str]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'account_switch.bound' "
        "AND json_extract(payload_json, '$.seat_alias') = ? ORDER BY sequence",
        (seat_alias,),
    ).fetchall()
    return [
        str(json.loads(str(row["payload_json"]))["account_uuid_fingerprint"])
        for row in rows
    ]


async def _switch_to_canonical(
    database: Database,
    registry: ProfileRegistry,
    *,
    accounts: AccountRegistry,
    store: FakeCredentialStore,
    identity: StoreBackedIdentity,
    generation: int,
    destination: str,
    nonce: str,
    barrier: FakeBarrier | None = None,
) -> AccountSwitchOutcome:
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier
        or _succeeding_barrier(
            registry.get("max-a").config_dir,
            accounts.config_dir("canonical", destination),
        ),
        account_identity=identity,
        accounts=accounts,
        nonce=nonce,
    )
    return await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination,
        destination_kind="canonical",
    )


@pytest.mark.asyncio
async def test_canonical_switch_on_all_models_room_proven_by_seat_meters(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-510, the 2026-09-23 trial in miniature: canonical ``a``'s
    Fable week is exhausted (a live Fable cap on ``max-c``, the seat
    running account A) but its all-models week has room in ``max-c``'s
    own usage read -- admitted. The production barrier composition has
    no pane probe; the one usage read runs in the SEAT directory (never
    the canonical one), its meters reset at A's weekly instant, and the
    switch completes. The canonical store is never written."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    seat_dir = registry.get("max-a").config_dir
    canonical_before = store.read(a_dir)
    _seed_capacity_observation(
        database,
        "max-c",
        state="capped",
        observed_at=NOW - timedelta(minutes=1),
        resets_at=NOW + timedelta(days=2),
        limit_kind="fable",
    )
    _write_usage_cache(
        registry.get("max-c").config_dir,
        _meter_usage(CANON_A_UUID, week_percent=82, week_resets_at=DEST_WEEK_RESET),
    )
    _write_usage_cache(
        seat_dir,
        _meter_usage(
            SEAT_ACCOUNT_UUID,
            week_percent=88,
            week_resets_at=SEAT_WEEK_RESET,
            fetched_at_ms=_time.time() * 1000 - 60_000,
        ),
    )
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, _command = _production_barrier(port)
    usage_read = FakeSeatUsageRead(seat_dir, week_resets_at=DEST_WEEK_RESET)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,  # type: ignore[arg-type]
        account_identity=identity,
        accounts=accounts,
        nonce="trial",
        usage_read=usage_read,
    )

    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="a",
        destination_kind="canonical",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    assert [call["CLAUDE_CONFIG_DIR"] for call in usage_read.calls] == [str(seat_dir)]
    adopted = _payloads(database, outcome.switch_id, "account_switch.adopted")[-1]
    assert adopted["proof"] == "seat_store_meters_match_destination"
    assert store.read(a_dir) == canonical_before
    assert {path for path, _ in store.write_calls} == {str(seat_dir)}
    assert _alias_bindings(database, "seat", "max-a")[-1][
        "account_uuid_fingerprint"
    ] == _identity_fingerprint(CANON_A_UUID)
    # INFRA-586 migration 0139: a CANONICAL destination's alias is the
    # account the seat now runs, on both bind rows.
    bound_rows = database.execute(
        "SELECT model, account_alias FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'operator_attestation' "
        "ORDER BY observation_id"
    ).fetchall()
    assert {(row["model"], row["account_alias"]) for row in bound_rows} == {
        ("fable", "a"),
        ("fable:session", "a"),
    }


@pytest.mark.asyncio
async def test_canonical_destination_with_exhausted_all_models_week_refuses(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """The canonical account's all-models week, read in the seat running
    it, is exhausted: ``destination_capped`` with zero writes."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    _write_usage_cache(
        registry.get("max-c").config_dir,
        _meter_usage(CANON_A_UUID, week_percent=100, week_resets_at=DEST_WEEK_RESET),
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="a",
            nonce="capped",
        )

    assert excinfo.value.reason == "destination_capped"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.preserve_calls == []


@pytest.mark.asyncio
async def test_a_b_a_across_canonical_accounts_never_writes_a_canonical_store(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """A -> B -> A on one seat with two distinct canonical accounts: the
    canonical stores are byte-unchanged throughout (adopted FROM, never
    written), the seat ends bound to A as an access-only mirror, three
    ``bound`` rows carry A/B/A's distinct UUID fingerprints, and the
    only preserved item is the seat's ORIGINAL login (B4: an account
    with a complete canonical store is never preserved elsewhere)."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    seat_dir = registry.get("max-a").config_dir
    canonical_before = {str(a_dir): store.read(a_dir), str(b_dir): store.read(b_dir)}

    outcomes = []
    for destination, nonce in (("a", "one"), ("b", "two"), ("a", "three")):
        outcome = await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination=destination,
            nonce=nonce,
        )
        assert outcome.ok is True and outcome.phase == "completed"
        outcomes.append(outcome)

    assert {str(a_dir): store.read(a_dir), str(b_dir): store.read(b_dir)} == (
        canonical_before
    )
    assert {path for path, _ in store.write_calls} == {str(seat_dir)}
    assert store.read(seat_dir) == {
        "accessToken": CANON_A_TOKEN,
        "expiresAt": canonical_before[str(a_dir)]["expiresAt"],
    }
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    assert store.restore_calls == [] and store.delete_preserved_calls == []
    fp_a = _identity_fingerprint(CANON_A_UUID)
    fp_b = _identity_fingerprint(CANON_B_UUID)
    assert _bound_uuid_fingerprints(database, "max-a") == [fp_a, fp_b, fp_a]
    assert fp_a != fp_b
    adopted = [
        _payloads(database, o.switch_id, "account_switch.store_adopted")[-1]
        for o in outcomes
    ]
    assert [a["full_credential_source"] for a in adopted] == [
        "seat_store",
        "canonical:a",
        "canonical:b",
    ]
    assert [a["preserved_credential_version"] for a in adopted] == [
        _credential_version(SEAT_TOKEN),
        None,
        None,
    ]
    canonical_a = _alias_bindings(database, "canonical", "a")
    canonical_b = _alias_bindings(database, "canonical", "b")
    assert [b["account_uuid_fingerprint"] for b in canonical_a] == [fp_a]
    assert [b["account_uuid_fingerprint"] for b in canonical_b] == [fp_b]
    seat_bindings = _alias_bindings(database, "seat", "max-a")
    assert [b["account_uuid_fingerprint"] for b in seat_bindings] == [fp_a, fp_b, fp_a]
    assert {b["reason"] for b in seat_bindings} == {"account_switch"}
    evidence = ProfileCapacityEvidence(database)
    assert evidence.account_uuid_fingerprint("max-a") == fp_a
    assert evidence.linked_aliases("max-a") == frozenset({"max-c"})
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_rollback_of_a_canonical_sourced_seat_re_mirrors_the_canonical_store(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """B4's rollback: a seat mirroring B (whose complete credential
    lives only in canonical ``b``) fails a switch to A -- the rollback
    re-mirrors canonical ``b`` (access-only; the grant stays put) and
    the canonical stores are still byte-unchanged."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    seat_dir = registry.get("max-a").config_dir
    for destination, nonce in (("a", "one"), ("b", "two")):
        assert (
            await _switch_to_canonical(
                database,
                registry,
                accounts=accounts,
                store=store,
                identity=identity,
                generation=generation,
                destination=destination,
                nonce=nonce,
            )
        ).phase == "completed"
    canonical_before = {str(a_dir): store.read(a_dir), str(b_dir): store.read(b_dir)}

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="a",
            nonce="three",
            barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
        )

    assert excinfo.value.reason == "barrier_failed"
    assert excinfo.value.terminal == "abandoned"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    receipt = _payloads(database, switch_id, "account_switch.rolled_back")[-1]
    assert receipt["restore_source"] == "canonical:b"
    assert receipt["restored_credential_version"] == _credential_version(CANON_B_TOKEN)
    assert store.read(seat_dir) == {
        "accessToken": CANON_B_TOKEN,
        "expiresAt": canonical_before[str(b_dir)]["expiresAt"],
    }
    assert {str(a_dir): store.read(a_dir), str(b_dir): store.read(b_dir)} == (
        canonical_before
    )
    assert store.restore_calls == []  # no preserved item was ever involved
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_wrong_identity_enrolment_refuses_alias_reassigned_with_zero_writes(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """B3: canonical ``a`` is bound to account A. Its directory is then
    (wrongly) re-logged-in as a different account: a switch onto it
    refuses ``alias_reassigned`` before the fence (zero events, zero
    store writes), ``verify-account`` refuses the same way, and only an
    explicit reassignment with a journaled reason rebinds it."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    wrong = AccountIdentity(
        org_id="org-wrong", email="wrong-account@example.invalid", config_directory=None
    )
    store._stores[str(a_dir)] = _credential(
        "wrong-access-token-FAKE", "wrong-refresh-FAKE"
    )
    identity._by_token["wrong-access-token-FAKE"] = wrong
    _write_login_artifact(a_dir, "wrong-account-uuid-FAKE")
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    events_before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as switched:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="a",
            nonce="wrong",
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    with pytest.raises(AccountSwitchRefused) as verified:
        await switch.verify_alias("canonical", "a")

    assert switched.value.reason == "alias_reassigned"
    assert verified.value.reason == "alias_reassigned"
    _assert_no_new_writes(database, event_count_before=events_before)
    assert store._stores == stores_before
    assert store.write_calls == [] and store.preserve_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None

    reassigned = await switch.verify_alias(
        "canonical", "a", reassign_reason="operator re-enrolled a on purpose"
    )

    assert reassigned.replay is False and reassigned.reason == "operator_reassign"
    bindings = _alias_bindings(database, "canonical", "a")
    assert [b["reason"] for b in bindings] == [
        "first_verification",
        "operator_reassign",
    ]
    assert bindings[-1]["previous_account_uuid_fingerprint"] == _identity_fingerprint(
        CANON_A_UUID
    )
    assert bindings[-1]["account_uuid_fingerprint"] == _identity_fingerprint(
        "wrong-account-uuid-FAKE"
    )
    assert bindings[-1]["reassign_reason"] == "operator re-enrolled a on purpose"
    assert store._stores == stores_before
    assert "wrong-access-token-FAKE" not in _all_event_text(database)
    assert "wrong-account-uuid-FAKE" not in _all_event_text(database)


@pytest.mark.asyncio
async def test_verify_alias_is_a_zero_write_replay_when_already_bound(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    accounts, store, identity, _generation = await _canonical_world(
        tmp_path, database, registry
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    before = _event_count(database)

    again = await switch.verify_alias("canonical", "a")

    assert again.replay is True and again.reason == "already_bound"
    assert again.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == []


def _overlapping_registry(registry: ProfileRegistry) -> AccountRegistry:
    """The legacy overlap as a runtime composition: the seat ``max-a``
    directory ALSO registered as a canonical store (bypassing the
    loader's invariant, which refuses exactly this)."""

    return AccountRegistry(
        (AccountConfig("max-a", registry.get("max-a").config_dir),)
    )


@pytest.mark.asyncio
async def test_begin_refuses_canonical_store_protected_before_the_fence(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        accounts=_overlapping_registry(registry),
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "canonical_store_protected"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.read(seat_config) == _seat_credential()
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_preserve_and_adopt_writes_refuse_canonical_store_protected(
    database: Database, registry: ProfileRegistry
) -> None:
    """A switch begun before the seat directory became canonical: the
    resume's preservation/adoption write is refused by the one guard --
    zero store writes, the switch left open for abandon."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clean = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    switch_id = _begin_only(
        clean,
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="guarded",
    )
    protected = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        accounts=_overlapping_registry(registry),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await protected.resume(switch_id)

    assert excinfo.value.reason == "canonical_store_protected"
    assert store.write_calls == [] and store.preserve_calls == []
    assert store._preserved == {}
    assert store.read(seat_config) == _seat_credential()
    types = _switch_event_types(database, switch_id)
    assert "account_switch.store_adopt_intended" not in types
    assert "account_switch.store_adopted" not in types
    assert open_switch_for_cell(database, "cell-demo") == switch_id


@pytest.mark.asyncio
async def test_refresh_mirror_write_refuses_canonical_store_protected(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clean = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    outcome = await clean.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.phase == "completed"
    store._stores[str(destination_config)] = {
        **_dest_credential(),
        "accessToken": "dest-access-token-FAKE-rotated",
    }
    mirror_before = store.read(seat_config)
    store.write_calls.clear()
    protected = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        accounts=_overlapping_registry(registry),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await protected.refresh_mirror(outcome.switch_id)

    assert excinfo.value.reason == "canonical_store_protected"
    assert store.write_calls == []
    assert store.read(seat_config) == mirror_before
    assert "account_switch.mirror_refreshed" not in _switch_event_types(
        database, outcome.switch_id
    )


@pytest.mark.asyncio
async def test_rollback_restore_refuses_canonical_store_protected(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clean = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    switch_id = await _drive_to_adopted(clean, database, generation)
    mirror_before = store.read(seat_config)
    store.write_calls.clear()  # the one legitimate adoption write
    protected = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        accounts=_overlapping_registry(registry),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await protected.abandon(switch_id, by="operator", reason="give up")

    assert excinfo.value.reason == "canonical_store_protected"
    assert store.restore_calls == [] and store.write_calls == []
    assert store.read(seat_config) == mirror_before
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    types = _switch_event_types(database, switch_id)
    assert "account_switch.rolled_back" not in types
    assert "account_switch.abandoned" not in types
    assert open_switch_for_cell(database, "cell-demo") == switch_id


@pytest.mark.asyncio
async def test_stale_profile_fetched_at_refuses_account_identity_unverified(
    database: Database, registry: ProfileRegistry
) -> None:
    """B2: the login artifact's ``accountUuid`` counts only when its
    ``profileFetchedAt`` postdates this operation's own probe start. A
    native run that does NOT refresh it (the artifact keeps an older
    stamp) refuses ``account_identity_unverified`` -- zero events (the
    seat is verified before the fence), zero store writes."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    stale_ms = (NOW - timedelta(hours=1)).timestamp() * 1000
    _stamp_login_artifact(seat_config, stale_ms)
    _stamp_login_artifact(destination_config, stale_ms)
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    non_refreshing = FakeAccountIdentity(
        {
            str(registry.get(alias).config_dir): value
            for alias, value in _ALIAS_IDENTITY.items()
        },
        refresh_login_artifact=False,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=non_refreshing,
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "account_identity_unverified"
    assert "was not re-fetched either" in str(excinfo.value)  # INFRA-433
    _assert_no_new_writes(database, event_count_before=before)
    assert _non_scratch_writes(store) == [] and store.preserve_calls == []
    _assert_refetch_scratch_gone(database, store)
    assert non_refreshing.resolve_calls == [str(seat_config)]
    assert open_switch_for_cell(database, "cell-demo") is None

    # The same stale destination artifact, reached AFTER the fence (the
    # seat itself has no artifact to verify): refused at verification,
    # the fence written and nothing else.
    (seat_config / ".claude.json").unlink()
    with pytest.raises(AccountSwitchRefused) as at_verify:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert at_verify.value.reason == "account_identity_unverified"
    assert _non_scratch_writes(store) == [] and store.preserve_calls == []
    _assert_refetch_scratch_gone(database, store)
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]


@pytest.mark.asyncio
async def test_revoked_grant_shape_reports_grant_revoked_for_that_store_only(
    database: Database, registry: ProfileRegistry
) -> None:
    """B5: a store reading with empty access AND refresh tokens (the
    blanked on-disk shape) is ``grant_revoked`` -- for that store, with
    zero writes and zero deletes anywhere -- both through a switch and
    through the ``audit-stores`` report."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    revoked = {
        "accessToken": "",
        "refreshToken": "",
        "expiresAt": 0,
        "refreshTokenExpiresAt": int((NOW + timedelta(days=9)).timestamp() * 1000),
    }
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: dict(revoked)}
    )
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "grant_revoked"
    assert "max-b" in str(excinfo.value)
    assert store._stores == stores_before
    assert store.write_calls == [] and store.delete_preserved_calls == []

    audit = await switch.audit_stores(("seat",))

    assert [(a.alias, a.status) for a in audit] == [
        ("max-a", "ok"),
        ("max-b", "grant_revoked"),
        ("max-c", "unreadable"),
        ("max-d", "unreadable"),
    ]
    assert store._stores == stores_before
    assert store.write_calls == [] and store.delete_preserved_calls == []
    for entry in audit:
        assert DEST_TOKEN not in json.dumps(entry.as_dict())


@pytest.mark.asyncio
async def test_logged_out_probe_on_a_complete_store_is_grant_revoked(
    database: Database, registry: ProfileRegistry
) -> None:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    logged_out = FakeAccountIdentity(
        {
            str(seat_config): SEAT_IDENTITY,
            str(destination_config): AccountIdentity(
                org_id="", email="", config_directory=None, logged_in=False
            ),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=logged_out,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "grant_revoked"
    assert store.read(destination_config) == _dest_credential()
    assert store.write_calls == [] and store.delete_preserved_calls == []
    audit = await switch.audit_stores(("seat",))
    assert [(a.alias, a.status) for a in audit[:2]] == [
        ("max-a", "ok"),
        ("max-b", "grant_revoked"),
    ]


@pytest.mark.asyncio
async def test_audit_stores_reports_a_pinned_channel_entry_without_touching_it(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-430 (lead decision, 2026-09-22): Harness never rewrites a
    live profile config, so a ``hermes-control`` MCP entry frozen with
    another seat's session identity is REPORTED, per store, on the one
    zero-write listing that already reads these directories. Removing it
    is a hand step; the listing is how it is found. A store whose config
    carries no such entry reports ``None``, and the finding never
    carries a value the entry held."""

    seat_config = registry.get("max-a").config_dir
    seat_config.mkdir(parents=True, exist_ok=True)
    pinned_session = "961daddf-c0ab-4bb8-8b7f-bfe0152423d0"
    document = {
        "mcpServers": {
            "hermes-control": {
                "command": "/usr/bin/node",
                "env": {"HERMES_CONTROL_SESSION": pinned_session},
            }
        }
    }
    config_path = seat_config / ".claude.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    before = config_path.read_bytes()
    store = FakeCredentialStore({seat_config: _seat_credential()})
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    audit = await switch.audit_stores(("seat",))

    reported = {entry.alias: entry.pinned_channel_entry for entry in audit}
    assert reported["max-b"] is None
    finding = reported["max-a"]
    assert finding is not None
    assert finding["finding"] == "pinned_channel_entry"
    assert str(config_path) in finding["detail"]
    assert "claude mcp remove hermes-control" in finding["clears_with"]
    assert pinned_session not in json.dumps([entry.as_dict() for entry in audit])
    # Zero writes, here as everywhere: the config is byte-identical and
    # nothing was left beside it.
    assert config_path.read_bytes() == before
    assert sorted(entry.name for entry in seat_config.iterdir()) == [".claude.json"]
    assert store.write_calls == [] and store.delete_preserved_calls == []


def test_bound_rows_without_a_uuid_still_group_and_uuid_rows_are_preferred(
    database: Database,
) -> None:
    """Readers prefer ``account_uuid_fingerprint`` when present and fall
    back to ``account_fingerprint`` otherwise, so pre-388 rows keep
    grouping among themselves; a canonical destination never enters the
    seat map."""

    events = EventStore(database)
    with database.transaction() as connection:
        for switch_id, seat, destination, payload in (
            ("s1", "max-c", "max-d", {"account_fingerprint": "legacy-fp-0001"}),
            (
                "s2",
                "max-a",
                "b",
                {
                    "account_fingerprint": "orgid-email-fp-0002",
                    "account_uuid_fingerprint": "uuid-fp-0002",
                    "destination_kind": "canonical",
                },
            ),
            (
                "s3",
                "max-b",
                "max-e",
                {
                    "account_fingerprint": "orgid-email-fp-0003",
                    "account_uuid_fingerprint": "uuid-fp-0002",
                },
            ),
        ):
            events.append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": seat,
                        "destination_alias": destination,
                        "credential_version": "0" * 16,
                        **payload,
                    },
                ),
            )
    evidence = ProfileCapacityEvidence(database)

    assert evidence.linked_aliases("max-c") == frozenset({"max-d"})
    assert evidence.account_fingerprint("max-c") == "legacy-fp-0001"
    assert evidence.account_uuid_fingerprint("max-c") == "legacy-fp-0001"
    assert evidence.account_uuid_fingerprint("max-a") == "uuid-fp-0002"
    assert evidence.account_fingerprint("max-a") == "orgid-email-fp-0002"
    assert evidence.linked_aliases("max-a") == frozenset({"max-b", "max-e"})
    assert evidence.account_uuid_fingerprint("b") is None  # canonical, not a seat


async def _crash_before_adopt_write(
    switch: AccountSwitch,
    database: Database,
    store: FakeCredentialStore,
    *,
    generation: int,
    destination_alias: str,
    destination_kind: str,
    nonce: str,
) -> str:
    """A switch that journaled ``store_adopt_intended`` (its preservation
    done) and died before the external mirror write -- the pending
    write ``resume`` must reconcile against the LIVE store."""

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination_alias,
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias=destination_alias,
        nonce=nonce,
        destination_kind=destination_kind,
    )
    events = switch._switch_events(switch_id)
    identity = switch._identity_from_events(events)
    evidence = await switch._verify_destination(switch_id, identity, events)
    original_write = store.write_access_only

    def _crash(config_dir: Path, credential: Any) -> None:
        if _is_refetch_scratch(str(config_dir)):  # the probe's scratch copy
            return original_write(config_dir, credential)
        raise RuntimeError("SIMULATED CRASH before the mirror write")

    store.write_access_only = _crash  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="SIMULATED CRASH"):
            await switch._adopt_store(switch_id, identity, evidence, events)
    finally:
        store.write_access_only = original_write  # type: ignore[method-assign]
    assert _switch_event_types(database, switch_id)[-1] == (
        "account_switch.store_adopt_intended"
    )
    return switch_id


@pytest.mark.asyncio
async def test_manual_seat_login_mid_switch_supersedes_the_pending_write(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Operator regression: an adoption intent based on the seat's old
    credential (A) is pending; the user manually logs the seat in as B
    (a fresh, server-verified seat identity). The resume recognises B:
    refuses the stale write typed (``seat_store_changed_by_login``),
    supersedes and abandons the switch (session preserved, fence
    lifted), rebinds the SEAT alias to B (capacity grouping follows),
    leaves the new login byte-intact, and every canonical mapping and
    credential is byte-unchanged."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    switch_id = await _crash_before_adopt_write(
        switch,
        database,
        store,
        generation=generation,
        destination_alias="a",
        destination_kind="canonical",
        nonce="pending",
    )
    canonical_bindings_before = (
        _alias_bindings(database, "canonical", "a"),
        _alias_bindings(database, "canonical", "b"),
    )
    cell_before = tuple(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )

    # The manual login: a COMPLETE credential of account B, written by
    # the native client together with its login artifact.
    login = _credential(LOGIN_B_TOKEN, LOGIN_B_REFRESH)
    store._stores[str(seat_dir)] = dict(login)
    _write_login_artifact(seat_dir, CANON_B_UUID)
    stores_after_login = {k: dict(v) for k, v in store._stores.items()}
    store.write_calls.clear()
    store.preserve_calls.clear()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "abandoned"
    assert excinfo.value.switch_id == switch_id
    assert store._stores == stores_after_login
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.restore_calls == [] and store.delete_preserved_calls == []
    assert store.read(seat_dir) == login
    assert _read_login_uuid(seat_dir) == CANON_B_UUID
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    assert "account_switch.store_adopted" not in types
    superseded = _payloads(
        database, switch_id, "account_switch.superseded_by_login"
    )[-1]
    assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(CANON_B_UUID)
    assert superseded["live_credential_version"] == _credential_version(LOGIN_B_TOKEN)
    assert superseded["context"] == "adopt_pending_intent"
    seat_binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert seat_binding["kind"] == "seat"
    assert seat_binding["reason"] == "manual_login"
    assert seat_binding["account_uuid_fingerprint"] == _identity_fingerprint(
        CANON_B_UUID
    )
    assert seat_binding["superseded_switch_id"] == switch_id
    evidence = ProfileCapacityEvidence(database)
    assert evidence.account_uuid_fingerprint("max-a") == _identity_fingerprint(
        CANON_B_UUID
    )
    assert evidence.linked_aliases("max-a") == frozenset({"max-d"})
    assert (
        _alias_bindings(database, "canonical", "a"),
        _alias_bindings(database, "canonical", "b"),
    ) == canonical_bindings_before
    assert store.read(a_dir) == _credential(CANON_A_TOKEN, CANON_A_REFRESH)
    assert store.read(b_dir) == _credential(CANON_B_TOKEN, CANON_B_REFRESH)
    assert open_switch_for_cell(database, "cell-demo") is None
    assert tuple(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    ) == cell_before
    # Replay: the switch is settled; nothing more is written.
    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.phase == "abandoned" and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_renewal_intent_recorded_before_a_login_is_refused_after_it(
    database: Database, registry: ProfileRegistry
) -> None:
    """Slice C's path: ``refresh_mirror`` journaled its write-ahead
    intent and crashed before the write; the user then logs the seat in
    as an account with NO canonical enrolment. The next ``refresh_mirror``
    refuses ``seat_store_changed_by_login``, closes the intent, binds the
    seat to the verified-but-unknown account (it keeps working; nothing
    is auto-enrolled as canonical) and never touches the store."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    identity = StoreBackedIdentity(store, _token_identities())
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=identity,
    )
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert outcome.phase == "completed"
    rotated = {**_dest_credential(), "accessToken": "dest-access-token-FAKE-rotated"}
    identity._by_token["dest-access-token-FAKE-rotated"] = DEST_IDENTITY
    store._stores[str(destination_config)] = dict(rotated)
    original_write = store.write_access_only

    def _crash(config_dir: Path, credential: Any) -> None:
        if _is_refetch_scratch(str(config_dir)):  # the probe's scratch copy
            return original_write(config_dir, credential)
        raise RuntimeError("SIMULATED CRASH before the mirror write")

    store.write_access_only = _crash  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="SIMULATED CRASH"):
            await switch.refresh_mirror(outcome.switch_id)
    finally:
        store.write_access_only = original_write  # type: ignore[method-assign]
    assert _switch_event_types(database, outcome.switch_id)[-1] == (
        "account_switch.mirror_refresh_intended"
    )

    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    store._stores[str(seat_config)] = dict(login)
    _write_login_artifact(seat_config, LOGIN_M_UUID)
    stores_after_login = {k: dict(v) for k, v in store._stores.items()}
    store.write_calls.clear()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.refresh_mirror(outcome.switch_id)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "completed"  # a completed switch stays so
    assert store._stores == stores_after_login
    assert store.write_calls == [] and store.restore_calls == []
    assert _switch_event_types(database, outcome.switch_id)[-2:] == [
        "account_switch.mirror_refresh_intended",
        "account_switch.superseded_by_login",
    ]
    from hermes_orchestrator.account_switch import _pending_mirror_refresh_intent

    remaining = _pending_mirror_refresh_intent(switch._switch_events(outcome.switch_id))
    assert remaining is None
    seat_binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert seat_binding["account_uuid_fingerprint"] == (
        _identity_fingerprint(LOGIN_M_UUID)
    )
    assert seat_binding["reason"] == "manual_login"
    assert seat_binding["previous_account_uuid_fingerprint"] == _identity_fingerprint(
        DEST_ACCOUNT_UUID
    )
    canonical_rows = database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'account_alias.bound' "
        "AND json_extract(payload_json, '$.kind') = 'canonical'"
    )
    assert canonical_rows == 0
    assert ProfileCapacityEvidence(database).account_uuid_fingerprint("max-a") == (
        _identity_fingerprint(LOGIN_M_UUID)
    )
    assert open_switch_for_cell(database, "cell-demo") is None
    # A later refresh (slice C's next tick) finds the seat already bound
    # to its login and nothing pending: the same typed refusal, zero
    # writes -- never a second supersede or rebind.
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as later:
        await switch.refresh_mirror(outcome.switch_id)
    assert later.value.reason == "seat_store_changed_by_login"
    assert later.value.terminal == "completed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_after_login
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_manual_login_found_by_abandon_is_kept_and_the_switch_closes(
    database: Database, registry: ProfileRegistry
) -> None:
    """The rollback path: with the mirror adopted, the user logs the seat
    in manually; an operator abandon must NOT restore the preserved
    original over that login -- the switch closes, the login stays."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    identity = StoreBackedIdentity(store, _token_identities())
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=identity,
    )
    switch_id = await _drive_to_adopted(switch, database, generation)
    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    store._stores[str(seat_config)] = dict(login)
    _write_login_artifact(seat_config, LOGIN_M_UUID)
    store.write_calls.clear()

    outcome = await switch.abandon(switch_id, by="operator", reason="give up")

    assert outcome.phase == "abandoned" and outcome.replay is False
    assert store.read(seat_config) == login
    assert store.restore_calls == [] and store.write_calls == []
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    types = _switch_event_types(database, switch_id)
    assert "account_switch.rolled_back" not in types
    assert types[-2:] == [
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    assert open_switch_for_cell(database, "cell-demo") is None


@pytest.mark.asyncio
async def test_audit_stores_names_two_seat_kind_stores_that_are_one_account(
    database: Database, registry: ProfileRegistry
) -> None:
    """Correction 3875c832 packet 3: ``shares_identity_with`` compared
    only stores whose kind is ``canonical``, so in the live
    configuration -- no ``config/accounts.yaml``, every store kind
    ``seat`` -- it answered ``[]`` for every alias and the detector was
    dead exactly where it is needed. Two SEAT stores carrying one login
    artifact now name each other; stores of different kinds are still
    never compared (they are two directories of one alias, not two
    subscriptions).

    Fully passive: the credential store is empty, so every store reports
    ``unreadable`` and no identity probe is reached.
    """

    _write_login_artifact(registry.get("max-b").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    switch = _make_switch(
        database,
        registry,
        credential_store=FakeCredentialStore({}),
        barrier=FakeBarrier(),
    )

    report = await switch.audit_stores(kinds=("seat",))

    shares = {audit.alias: audit.shares_identity_with for audit in report}
    prints = {
        audit.alias: audit.artifact_account_uuid_fingerprint for audit in report
    }
    assert prints["max-b"] == prints["max-c"] == _identity_fingerprint(CANON_A_UUID)
    assert shares["max-b"] == ("max-c",)
    assert shares["max-c"] == ("max-b",)
    assert shares["max-a"] == () and shares["max-d"] == ()
    assert {audit.kind for audit in report} == {"seat"}


def test_main_verify_account_and_audit_stores_subcommands(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.account_switch import main

    database = Database.open(tmp_path / "state.db")
    try:
        accounts = _canonical_registry(tmp_path, registry)
        a_dir = accounts.config_dir("canonical", "a")
        _write_login_artifact(a_dir, CANON_A_UUID)
        store = FakeCredentialStore(
            {a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)}
        )
        identity = StoreBackedIdentity(store, _token_identities())

        def factory(args: Any) -> AccountSwitch:
            return _make_switch(
                database,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                account_identity=identity,
                accounts=accounts,
            )

        assert main(
            ["verify-account", "--kind", "canonical", "--alias", "a"], factory=factory
        ) == 0
        first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert first == {
            "ok": True,
            "kind": "canonical",
            "alias": "a",
            "account_uuid_fingerprint": _identity_fingerprint(CANON_A_UUID),
            "credential_complete": True,
            "replay": False,
            "reason": "first_verification",
        }
        assert main(
            ["verify-account", "--kind", "canonical", "--alias", "a"], factory=factory
        ) == 0
        again = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert again["replay"] is True and again["reason"] == "already_bound"

        assert main(
            ["verify-account", "--kind", "canonical", "--alias", "a", "--reassign"],
            factory=factory,
        ) == 1
        refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert refused["ok"] is False and refused["reason"] == "alias_reassigned"

        assert main(["audit-stores", "--kind", "canonical"], factory=factory) == 0
        audit = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert audit["ok"] is True
        assert audit["stores"] == [
            {
                "kind": "canonical",
                "alias": "a",
                "status": "ok",
                "shares_identity_with": [],
                "credential_complete": True,
                "expires_at": datetime.fromtimestamp(
                    store.read(a_dir)["expiresAt"] / 1000.0, tz=UTC
                ).isoformat(),
                "artifact_account_uuid_fingerprint_unverified": (
                    _identity_fingerprint(CANON_A_UUID)
                ),
                "bound_account_uuid_fingerprint": _identity_fingerprint(CANON_A_UUID),
                # INFRA-430: the read-only .claude.json finding, per store.
                "pinned_channel_entry": None,
            },
            {
                "kind": "canonical",
                "alias": "b",
                "status": "unreadable",
                "shares_identity_with": [],
                "credential_complete": False,
                "expires_at": None,
                "artifact_account_uuid_fingerprint_unverified": None,
                "bound_account_uuid_fingerprint": None,
                "pinned_channel_entry": None,
            },
        ]
        assert store.write_calls == [] and store.preserve_calls == []
        for secret in (CANON_A_TOKEN, CANON_A_REFRESH, CANON_A_UUID):
            assert secret not in json.dumps(audit)
    finally:
        database.close()


def test_main_verify_account_refuses_unverified_when_the_probe_fails(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sol correction c506a423 packet 1: the actual bug -- a probe
    boundary failure escaping ``ClaudePromptTurnIdentity.turn()``
    unhandled instead of refusing -- proven through the REAL entry
    point (``account_switch.main``, the ``verify-account`` CLI
    subcommand production runs) on a fresh, migrated temp db
    (``Database.open`` in a ``tmp_path``, never
    ``~/.local/share/hermes-orchestrator/state.db``), with no Keychain
    and no ``~/.claude*`` touched (``FakeCredentialStore``,
    ``StoreBackedIdentity``, a config dir under ``tmp_path``). Only the
    identity turn's own ``JsonCommand`` fails -- everything else is the
    same wiring ``test_main_verify_account_and_audit_stores_subcommands``
    uses for a successful verification."""

    from hermes_orchestrator.account_switch import (
        ClaudePromptTurnIdentity,
        main,
    )
    from hermes_orchestrator.profiles import PROBE_FAILED_KIND_SPAWN, ProbeFailed

    class MissingBinaryProbeCommand:
        """Stands in for the real ``SubprocessJsonCommand`` boundary
        when the ``claude`` executable cannot be started at all --
        exactly what it raises (a typed, redacted ``ProbeFailed``),
        without spawning a real subprocess."""

        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            raise ProbeFailed(
                "probe executable could not be started (FileNotFoundError)",
                kind=PROBE_FAILED_KIND_SPAWN,
            )

    database = Database.open(tmp_path / "state.db")
    try:
        seat_dir = registry.get("max-a").config_dir
        _write_login_artifact(seat_dir, SEAT_ACCOUNT_UUID)
        store = FakeCredentialStore({seat_dir: _credential(SEAT_TOKEN, SEAT_REFRESH)})
        identity = StoreBackedIdentity(store, _token_identities())
        events_before = _event_count(database)

        def factory(args: Any) -> AccountSwitch:
            return _make_switch(
                database,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                account_identity=identity,
                identity_turn=ClaudePromptTurnIdentity(MissingBinaryProbeCommand()),
            )

        exit_code = main(
            ["verify-account", "--kind", "seat", "--alias", "max-a"], factory=factory
        )

        refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert exit_code == 1
        assert refused["ok"] is False
        assert refused["reason"] == "account_identity_unverified"
        _assert_no_new_writes(database, event_count_before=events_before)
        assert store.write_calls == [] and store.preserve_calls == []
        assert store._stores == {str(seat_dir): _credential(SEAT_TOKEN, SEAT_REFRESH)}
    finally:
        database.close()


# --------------------------------------------------------------------------
# INFRA-388 pre-submission critique of 94b6bb9, findings F2-F6
# --------------------------------------------------------------------------


SEAT_OWN_A_TOKEN = "seat-a-own-login-a-access-token-FAKE"
SEAT_OWN_A_REFRESH = "seat-a-own-login-a-refresh-token-FAKE"
ROTATED_B_TOKEN = "canonical-b-access-token-FAKE-rotated-1"
ROTATED_B_REFRESH = "canonical-b-refresh-token-FAKE-rotated-1"
ROTATED_B2_TOKEN = "canonical-b-access-token-FAKE-rotated-2"
ROTATED_B2_REFRESH = "canonical-b-refresh-token-FAKE-rotated-2"
ROTATED_SEAT_TOKEN = "seat-access-token-FAKE-rotated-natively"
CRITIQUE_FAKE_SECRETS = (
    SEAT_OWN_A_TOKEN,
    SEAT_OWN_A_REFRESH,
    ROTATED_B_TOKEN,
    ROTATED_B_REFRESH,
    ROTATED_B2_TOKEN,
    ROTATED_B2_REFRESH,
    ROTATED_SEAT_TOKEN,
)


def _assert_no_critique_secret_in_journal(database: Database) -> None:
    _assert_no_secret_in_journal(database)
    text = _all_event_text(database)
    for secret in CRITIQUE_FAKE_SECRETS:
        assert secret not in text


def _canonical_stores(
    store: FakeCredentialStore, accounts: AccountRegistry
) -> dict[str, dict[str, Any] | None]:
    return {
        alias: store.read(accounts.config_dir("canonical", alias))
        for alias in ("a", "b")
    }


def _rotate_canonical(
    store: FakeCredentialStore,
    identity: StoreBackedIdentity,
    accounts: AccountRegistry,
    alias: str,
    *,
    token: str,
    refresh: str,
    resolves_to: AccountIdentity,
) -> None:
    """The canonical store's own ``claude`` process renewing its grant
    natively: a new complete credential, same account."""

    store._stores[str(accounts.config_dir("canonical", alias))] = _credential(
        token, refresh
    )
    identity._by_token[token] = resolves_to


def _failing_barrier() -> FakeBarrier:
    return FakeBarrier(inference_sequence=["capped", "capped", "capped"])


async def _seat_on_its_own_canonical_account(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[AccountRegistry, FakeCredentialStore, StoreBackedIdentity, int]:
    """:func:`_canonical_world`, except seat ``max-a``'s OWN complete
    login is account A -- the very account canonical ``a`` is enrolled
    for (the operator's legacy overlap: a seat that doubled as the
    account's store)."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    store._stores[str(seat_dir)] = _credential(SEAT_OWN_A_TOKEN, SEAT_OWN_A_REFRESH)
    identity._by_token[SEAT_OWN_A_TOKEN] = CANON_A_IDENTITY
    _write_login_artifact(seat_dir, CANON_A_UUID)
    return accounts, store, identity, generation


@pytest.mark.asyncio
async def test_rollback_restores_the_seats_own_grant_when_its_account_is_enrolled_canonically(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Critique F2 (blocking). Seat ``max-a``'s own complete login is
    account A, which is ALSO enrolled as canonical ``a``. Leg 1 (A -> B,
    barrier fails): the seat's own credential is preserved from the
    seat store BEFORE the overwrite (rule 1 precedes the canonical
    rule) and the rollback restores exactly it -- the whole store map
    is byte-identical afterwards, the seat keeps its own refresh grant,
    the canonical stores are never written. Leg 2 (A -> B) completes
    on an idempotent re-preservation; leg 3 (B -> A, barrier fails)
    finds an ACCESS-ONLY seat, so its rollback re-mirrors canonical
    ``b`` on leg 2's behalf and leg 2 -- the seat's newest ``bound``
    row -- keeps owning the mirror: its ``refresh_mirror`` agrees with
    the live store."""

    accounts, store, identity, generation = await _seat_on_its_own_canonical_account(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    own = _credential(SEAT_OWN_A_TOKEN, SEAT_OWN_A_REFRESH)
    a_key = CANON_A_IDENTITY.fingerprint()
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    canonical_before = _canonical_stores(store, accounts)

    def _switch(
        destination: str, nonce: str, barrier: FakeBarrier | None = None
    ) -> Any:
        return _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination=destination,
            nonce=nonce,
            barrier=barrier,
        )

    # Leg 1: the seat's OWN login (A) -> B, rolled back at the barrier.
    with pytest.raises(AccountSwitchRefused) as leg1:
        await _switch("b", "leg-1", _failing_barrier())

    assert leg1.value.reason == "barrier_failed"
    assert leg1.value.terminal == "abandoned"
    leg1_id = leg1.value.switch_id
    assert leg1_id is not None
    adopted = _payloads(database, leg1_id, "account_switch.store_adopted")[-1]
    assert adopted["full_credential_source"] == "seat_store"
    assert adopted["preserved_credential_version"] == _credential_version(
        SEAT_OWN_A_TOKEN
    )
    intent = _payloads(database, leg1_id, "account_switch.rollback_intended")[-1]
    assert intent["restore_source"] == "preserved"
    assert intent["mirror_owner_switch_id"] is None
    assert intent["restore_credential_version"] == _credential_version(
        SEAT_OWN_A_TOKEN
    )
    receipt = _payloads(database, leg1_id, "account_switch.rolled_back")[-1]
    assert receipt["restore_source"] == "preserved"
    assert receipt["restored_credential_version"] == _credential_version(
        SEAT_OWN_A_TOKEN
    )
    assert receipt["already_restored"] is False
    # The WHOLE store map: the seat is complete again (its own grant),
    # every canonical store byte-unchanged.
    assert store._stores == stores_before
    assert store._preserved == {a_key: own}
    assert store.preserve_calls == [(str(seat_dir), a_key)]
    assert store.restore_calls == [(str(seat_dir), a_key)]
    assert [path for path, _ in store.write_calls] == [str(seat_dir)]
    assert _bound_uuid_fingerprints(database, "max-a") == []
    assert _alias_bindings(database, "seat", "max-a") == []
    assert open_switch_for_cell(database, "cell-demo") is None

    # Leg 2: A -> B completes; the preservation is an idempotent reuse.
    leg2 = await _switch("b", "leg-2")
    assert leg2.phase == "completed" and leg2.replay is False
    assert store._preserved == {a_key: own}
    assert store.preserve_calls == [(str(seat_dir), a_key)] * 2
    mirror_b = {
        "accessToken": CANON_B_TOKEN,
        "expiresAt": canonical_before["b"]["expiresAt"],
    }
    assert store.read(seat_dir) == mirror_b
    assert _payloads(database, leg2.switch_id, "account_switch.store_adopted")[-1][
        "full_credential_source"
    ] == "seat_store"

    # Leg 3: B -> A fails at the barrier; the seat is access-only now,
    # so the rollback re-mirrors canonical ``b`` for leg 2 (the owner).
    with pytest.raises(AccountSwitchRefused) as leg3:
        await _switch("a", "leg-3", _failing_barrier())

    assert leg3.value.reason == "barrier_failed"
    assert leg3.value.terminal == "abandoned"
    leg3_id = leg3.value.switch_id
    assert leg3_id is not None
    adopted3 = _payloads(database, leg3_id, "account_switch.store_adopted")[-1]
    assert adopted3["full_credential_source"] == "canonical:b"
    assert adopted3["preserved_credential_version"] is None
    intent3 = _payloads(database, leg3_id, "account_switch.rollback_intended")[-1]
    assert intent3["restore_source"] == "canonical:b"
    assert intent3["mirror_owner_switch_id"] == leg2.switch_id
    receipt3 = _payloads(database, leg3_id, "account_switch.rolled_back")[-1]
    assert receipt3["restore_source"] == "canonical:b"
    assert receipt3["restored_credential_version"] == _credential_version(
        CANON_B_TOKEN
    )
    # Canonical ``b`` did not rotate in between: leg 2's mirror state is
    # already exactly what the rollback wrote, so no receipt is appended
    # there (a replayed truth is never journaled twice).
    assert _payloads(database, leg2.switch_id, "account_switch.mirror_restored") == []
    assert store.read(seat_dir) == mirror_b
    assert _canonical_stores(store, accounts) == canonical_before
    assert store._preserved == {a_key: own}
    assert store.restore_calls == [(str(seat_dir), a_key)]  # leg 1 only
    assert _bound_uuid_fingerprints(database, "max-a") == [
        _identity_fingerprint(CANON_B_UUID)
    ]
    assert open_switch_for_cell(database, "cell-demo") is None

    # Leg 2 still owns the seat's mirror: its refresh is a zero-write
    # no-op, never ``seat_store_changed``.
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    writes = len(store.write_calls)
    before = _event_count(database)
    current = await switch.refresh_mirror(leg2.switch_id)
    assert current.phase == "mirror_current" and current.replay is True
    assert len(store.write_calls) == writes
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_critique_secret_in_journal(database)


@pytest.mark.asyncio
async def test_canonical_rollback_journals_mirror_restored_on_the_owner_switch(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Critique F2, the access-only path slice C depends on: the seat
    mirrors canonical ``b`` through a completed switch (the OWNER);
    canonical ``b`` then renews natively; a later switch to ``a`` rolls
    back by re-mirroring ``b``'s CURRENT version. The rollback journals
    ``account_switch.mirror_restored`` on the owner (exact before/after
    versions, the rolled-back switch and its intent), so the owner's
    ``refresh_mirror`` -- the operation renewal drives through the
    seat's newest ``bound`` row -- is a zero-write ``mirror_current``
    and, after the next native renewal, a real ``mirror_refreshed``
    from the restored version; never ``seat_store_changed``. The
    rolled-back switch owns nothing and replays with zero writes."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    b_dir = accounts.config_dir("canonical", "b")

    def _switch(
        destination: str, nonce: str, barrier: FakeBarrier | None = None
    ) -> Any:
        return _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination=destination,
            nonce=nonce,
            barrier=barrier,
        )

    first = await _switch("a", "one")
    owner = await _switch("b", "two")
    assert first.phase == "completed" and owner.phase == "completed"
    old_b_version = _credential_version(CANON_B_TOKEN)
    rotated_version = _credential_version(ROTATED_B_TOKEN)
    # Canonical ``b`` renews natively while the seat still mirrors the
    # older version it adopted.
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B_TOKEN,
        refresh=ROTATED_B_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    canonical_before = _canonical_stores(store, accounts)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch("a", "three", _failing_barrier())

    assert excinfo.value.reason == "barrier_failed"
    assert excinfo.value.terminal == "abandoned"
    rolled_back = excinfo.value.switch_id
    assert rolled_back is not None
    intent = _payloads(database, rolled_back, "account_switch.rollback_intended")[-1]
    assert intent["restore_source"] == "canonical:b"
    assert intent["mirror_owner_switch_id"] == owner.switch_id
    assert intent["restore_credential_version"] == rotated_version
    receipt = _payloads(database, rolled_back, "account_switch.rolled_back")[-1]
    assert receipt["restore_source"] == "canonical:b"
    assert receipt["restored_credential_version"] == rotated_version
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B_TOKEN,
        "expiresAt": canonical_before["b"]["expiresAt"],
    }
    assert _canonical_stores(store, accounts) == canonical_before
    assert store.restore_calls == []
    restored = _payloads(database, owner.switch_id, "account_switch.mirror_restored")
    assert restored == [
        {
            "seat_alias": "max-a",
            "destination_alias": "b",
            "destination_kind": "canonical",
            "before_credential_version": old_b_version,
            "destination_credential_version": rotated_version,
            "destination_expires_at": _payloads(
                database, owner.switch_id, "account_switch.store_adopted"
            )[-1]["destination_expires_at"],
            "rolled_back_switch_id": rolled_back,
            "rollback_intent_event_id": _event_ids(
                database, rolled_back, "account_switch.rollback_intended"
            )[-1],
            "supersedes_intent_event_id": None,
        }
    ]
    assert _switch_event_types(database, owner.switch_id)[-2:] == [
        "account_switch.completed",
        "account_switch.mirror_restored",
    ]
    # The rolled-back switch itself owns nothing: no bound row, and the
    # seat's newest bound row is still the owner's.
    assert _switch_event_types(database, rolled_back)[-3:] == [
        "account_switch.rollback_intended",
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    assert "account_switch.bound" not in _switch_event_types(database, rolled_back)
    from hermes_orchestrator.account_switch import _latest_bound_event_for_seat

    found = _latest_bound_event_for_seat(database, "max-a")
    assert found is not None and found[0] == owner.switch_id
    assert found[1]["destination_kind"] == "canonical"
    assert found[1]["destination_alias"] == "b"

    # Slice C's path: the owner's refresh agrees with the live store.
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    writes = len(store.write_calls)
    current = await switch.refresh_mirror(owner.switch_id)
    assert current.phase == "mirror_current" and current.replay is True
    assert len(store.write_calls) == writes
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B2_TOKEN,
        refresh=ROTATED_B2_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    refreshed = await switch.refresh_mirror(owner.switch_id)
    assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
    refresh_receipt = _payloads(
        database, owner.switch_id, "account_switch.mirror_refreshed"
    )[-1]
    assert refresh_receipt["before_credential_version"] == rotated_version
    assert refresh_receipt["destination_credential_version"] == _credential_version(
        ROTATED_B2_TOKEN
    )
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B2_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    assert store.read(b_dir) == _credential(ROTATED_B2_TOKEN, ROTATED_B2_REFRESH)
    # Replays of the rolled-back switch write nothing.
    before = _event_count(database)
    replay = await switch.resume(rolled_back)
    assert replay.phase == "abandoned" and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_critique_secret_in_journal(database)


@pytest.mark.asyncio
async def test_same_second_profile_fetched_at_verifies_only_when_it_advances(
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F3, corrected by 71a462c7 packet 1: the native client
    stamps ``profileFetchedAt`` at second/millisecond resolution while
    the probe start carries microseconds. A stamp one second BEFORE the
    probe start is refused with zero writes; a probe that rewrites the
    artifact with stamps in the probe's OWN second (12:00:00.001.. against
    a start of 12:00:00.750), each strictly past the artifact's previous
    stamp, verifies -- no spurious ``account_identity_unverified`` -- and
    the switch completes. (A same-second stamp that does NOT advance is
    ``test_verify_account_binds_only_an_artifact_its_own_probe_refreshed``.)"""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    probe_started_at = NOW.replace(microsecond=750_000)
    stamp = {"ms": (NOW - timedelta(seconds=1)).timestamp() * 1000, "step": 0.0}

    def _next_stamp() -> float:
        stamp["ms"] += stamp["step"]
        return stamp["ms"]

    identity = FakeAccountIdentity(
        {
            str(registry.get(alias).config_dir): value
            for alias, value in _ALIAS_IDENTITY.items()
        },
        stamp=_next_stamp,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=identity,
        now_factory=lambda: probe_started_at,
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "account_identity_unverified"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.preserve_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None

    # The same probe start; every rewrite now lands in the probe's own
    # second (12:00:00.001, .002, ...) -- "before" the microsecond-precise
    # start, but strictly past the artifact's previous stamp each time.
    stamp["ms"] = NOW.timestamp() * 1000
    stamp["step"] = 1.0
    outcome = await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    verified = _payloads(
        database, outcome.switch_id, "account_switch.destination_verified"
    )[-1]
    assert verified["seat_account_uuid_fingerprint"] == _identity_fingerprint(
        SEAT_ACCOUNT_UUID
    )
    assert verified["destination_account_uuid_fingerprint"] == _identity_fingerprint(
        DEST_ACCOUNT_UUID
    )
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN


class _LoginDuringProbeIdentity(StoreBackedIdentity):
    """The native probe of ``trigger_config`` is a 1-3 s subprocess: on
    its ``on_call``-th run a manual login lands in ``login_config``'s
    store (a complete credential plus its login artifact) WHILE that
    probe runs -- so the probe's own answer still describes the
    pre-login state, exactly the window critique F4 names."""

    def __init__(
        self,
        store: FakeCredentialStore,
        by_token: Mapping[str, AccountIdentity],
        *,
        trigger_config: Path,
        on_call: int,
        login_config: Path,
        login: Mapping[str, Any],
        login_uuid: str,
    ) -> None:
        super().__init__(store, by_token)
        self._trigger = str(trigger_config)
        self._on_call = on_call
        self._login_config = login_config
        self._login = dict(login)
        self._login_uuid = login_uuid
        self.trigger_calls = 0
        self.landed_on_call: int | None = None

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        result = super().resolve(profile_env)
        if profile_env.get("CLAUDE_CONFIG_DIR", "") == self._trigger:
            self.trigger_calls += 1
            if self.trigger_calls == self._on_call:
                self._store._stores[str(self._login_config)] = dict(self._login)
                _write_login_artifact(self._login_config, self._login_uuid)
                self.landed_on_call = self.trigger_calls
        return result


@pytest.mark.asyncio
async def test_login_inside_the_pre_write_seat_probe_is_caught_before_the_adoption_write(  # noqa: E501
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F4 (adoption): the seat store is re-read immediately
    before ``write_access_only`` -- AFTER the seat probe subprocess that
    precedes the write. A manual login landing inside that probe window
    is caught by the final re-read: ``seat_store_changed_by_login``,
    zero store writes, the login byte-intact, the switch superseded and
    abandoned, the seat alias rebound to the verified login."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    # Seat probes on the execute path: pre-fence (1), verify (2), the
    # pre-preserve proof (3), the write step's own re-probe (4).
    identity = _LoginDuringProbeIdentity(
        store,
        _token_identities(),
        trigger_config=seat_config,
        on_call=4,
        login_config=seat_config,
        login=login,
        login_uuid=LOGIN_M_UUID,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        account_identity=identity,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "abandoned"
    assert identity.landed_on_call == 4
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_config) == login
    assert store.read(destination_config) == _dest_credential()
    # Rule 1 made the seat's original durable BEFORE the intent; the
    # login never touched it.
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
        "account_switch.store_adopt_intended",
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    superseded = _payloads(database, switch_id, "account_switch.superseded_by_login")[
        -1
    ]
    assert superseded["context"] == "adopt_write_final"
    assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert superseded["live_credential_version"] == _credential_version(LOGIN_M_TOKEN)
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_login_inside_the_pre_write_destination_probe_is_caught_before_the_refresh_write(  # noqa: E501
    database: Database, registry: ProfileRegistry
) -> None:
    """Critique F4 (mirror refresh): the seat store is re-read
    immediately before ``write_access_only`` -- AFTER the destination
    re-proof's probe subprocess. A manual login landing inside that
    window is caught by the final re-read: ``seat_store_changed_by_login``
    (``terminal="completed"``: a completed switch is never abandoned),
    zero store writes, the intent closed, the login kept and the seat
    alias rebound."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    store._stores[str(destination_config)] = _rotated_destination_credential()
    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    # Destination probes on the refresh path: the pre-intent re-proof
    # (1), the write step's own re-proof (2).
    identity = _LoginDuringProbeIdentity(
        store,
        {**_token_identities(), _ROTATED_DEST_TOKEN: DEST_IDENTITY},
        trigger_config=destination_config,
        on_call=2,
        login_config=seat_config,
        login=login,
        login_uuid=LOGIN_M_UUID,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
    )
    writes = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.refresh_mirror(switch_id)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "completed"
    assert excinfo.value.switch_id == switch_id
    assert identity.landed_on_call == 2
    assert store.write_calls == writes
    assert store.restore_calls == []
    assert store.read(seat_config) == login
    types = _switch_event_types(database, switch_id)
    assert types[-3:] == [
        "account_switch.completed",
        "account_switch.mirror_refresh_intended",
        "account_switch.superseded_by_login",
    ]
    assert "account_switch.mirror_refreshed" not in types
    superseded = _payloads(database, switch_id, "account_switch.superseded_by_login")[
        -1
    ]
    assert superseded["context"] == "refresh_mirror_write_final"
    assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    # The pending intent is closed: a further refresh is the zero-write
    # replay, never a write over the login.
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as again:
        await switch.refresh_mirror(switch_id)
    assert again.value.reason == "seat_store_changed_by_login"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == writes
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_seat_native_rotation_is_refused_as_rotated_and_a_different_account_as_login(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Critique F5. An adoption intent is pending (the write never
    landed). (1) The seat's own ``claude`` process rotates its token:
    a COMPLETE credential of an unexpected version whose fresh verified
    UUID is the seat's own frozen account -> ``source_credential_rotated``:
    zero writes, no supersede row, no ``manual_login`` rebind, no
    abandonment, the switch stays open and the intent pending;
    deterministic on replay. (2) Then a manual login as a DIFFERENT
    verified account (B) -> the existing ``superseded_by_login`` path:
    intent closed, seat rebound to B, switch abandoned, login kept."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    switch_id = await _crash_before_adopt_write(
        switch,
        database,
        store,
        generation=generation,
        destination_alias="a",
        destination_kind="canonical",
        nonce="pending",
    )
    verified = _payloads(database, switch_id, "account_switch.destination_verified")[-1]
    assert verified["seat_credential_complete"] is True
    assert verified["seat_account_uuid_fingerprint"] == _identity_fingerprint(
        SEAT_ACCOUNT_UUID
    )
    rotated = {**_seat_credential(), "accessToken": ROTATED_SEAT_TOKEN}
    identity._by_token[ROTATED_SEAT_TOKEN] = SEAT_IDENTITY
    store._stores[str(seat_dir)] = dict(rotated)
    stores_after_rotation = {k: dict(v) for k, v in store._stores.items()}
    store.write_calls.clear()
    store.preserve_calls.clear()
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as rotation:
        await switch.resume(switch_id)

    assert rotation.value.reason == "source_credential_rotated"
    assert rotation.value.terminal is None
    assert rotation.value.switch_id == switch_id
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_after_rotation
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.restore_calls == []
    assert _switch_event_types(database, switch_id)[-1] == (
        "account_switch.store_adopt_intended"
    )
    assert _alias_bindings(database, "seat", "max-a") == []
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    with pytest.raises(AccountSwitchRefused) as again:
        await switch.resume(switch_id)
    assert again.value.reason == "source_credential_rotated"
    _assert_no_new_writes(database, event_count_before=before)

    # (2) A manual login as a DIFFERENT account on the same open switch.
    login = _credential(LOGIN_B_TOKEN, LOGIN_B_REFRESH)
    store._stores[str(seat_dir)] = dict(login)
    _write_login_artifact(seat_dir, CANON_B_UUID)

    with pytest.raises(AccountSwitchRefused) as as_login:
        await switch.resume(switch_id)

    assert as_login.value.reason == "seat_store_changed_by_login"
    assert as_login.value.terminal == "abandoned"
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_dir) == login
    assert _switch_event_types(database, switch_id)[-3:] == [
        "account_switch.store_adopt_intended",
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(CANON_B_UUID)
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_critique_secret_in_journal(database)


@pytest.mark.asyncio
async def test_unbound_canonical_destination_refuses_alias_unbound_until_verified_explicitly(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Critique F6: a canonical alias is bound ONLY by an explicit
    ``verify-account --kind canonical``. Canonical ``b`` is registered
    and logged in but never verified: a switch onto it refuses
    ``alias_unbound`` before the fence (zero events, zero store writes,
    nothing bound implicitly); a switch that already passed the fence
    refuses the same way at verification and journals no binding. After
    the explicit enrolment that very switch resumes and completes."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    seat_dir = registry.get("max-a").config_dir
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(b_dir, CANON_B_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-d").config_dir, CANON_B_UUID)
    store = FakeCredentialStore(
        {
            seat_dir: _seat_credential(),
            registry.get("max-c").config_dir: _credential(
                SEAT_C_ON_A_TOKEN, "seat-c-refresh-FAKE"
            ),
            registry.get("max-d").config_dir: _credential(
                SEAT_D_ON_B_TOKEN, "seat-d-refresh-FAKE"
            ),
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            b_dir: _credential(CANON_B_TOKEN, CANON_B_REFRESH),
        }
    )
    identity = StoreBackedIdentity(store, _token_identities())
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, b_dir),
        account_identity=identity,
        accounts=accounts,
        nonce="fenced",
    )
    # Canonical ``a`` and the legacy seats are enrolled; ``b`` is NOT.
    for kind, alias in (("canonical", "a"), ("seat", "max-c"), ("seat", "max-d")):
        assert (await switch.verify_alias(kind, alias)).reason == "first_verification"
    assert _alias_bindings(database, "canonical", "b") == []
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="b",
            nonce="unbound",
        )

    assert excinfo.value.reason == "alias_unbound"
    assert excinfo.value.switch_id is None and excinfo.value.terminal is None
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_before
    assert store.write_calls == [] and store.preserve_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None
    assert _alias_bindings(database, "canonical", "b") == []

    # Defense in depth: past the fence, verification refuses the same
    # way and binds nothing.
    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="b",
        nonce="fenced",
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="b",
        nonce="fenced",
        destination_kind="canonical",
    )
    with pytest.raises(AccountSwitchRefused) as at_verify:
        await switch.resume(switch_id)
    assert at_verify.value.reason == "alias_unbound"
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]
    assert _alias_bindings(database, "canonical", "b") == []
    assert store._stores == stores_before
    assert store.write_calls == [] and store.preserve_calls == []

    # The explicit enrolment, then the same switch completes.
    enrolled = await switch.verify_alias("canonical", "b")
    assert enrolled.replay is False and enrolled.reason == "first_verification"
    outcome = await switch.resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"
    bindings = _alias_bindings(database, "canonical", "b")
    assert [(b["reason"], b["by"]) for b in bindings] == [
        ("first_verification", "operator")
    ]
    assert bindings[0]["account_uuid_fingerprint"] == _identity_fingerprint(
        CANON_B_UUID
    )
    assert store.read(seat_dir) == {
        "accessToken": CANON_B_TOKEN,
        "expiresAt": stores_before[str(b_dir)]["expiresAt"],
    }
    assert store.read(b_dir) == stores_before[str(b_dir)]
    _assert_no_secret_in_journal(database)


# --------------------------------------------------------------------------
# INFRA-388 Sol correction 71a462c7 packets 1, 2 and 7: causal identity
# evidence, the commit-boundary credential protocol, the rollback receipt.
# Every token/UUID below is an obviously fake literal; no journal may
# carry any of them.
# --------------------------------------------------------------------------

RELOGIN_B_AS_A_TOKEN = "canonical-b-relogin-as-a-access-token-FAKE"
RELOGIN_B_AS_A_REFRESH = "canonical-b-relogin-as-a-refresh-token-FAKE"
ROTATED_A_TOKEN = "canonical-a-access-token-FAKE-rotated-by-probe"
ROTATED_A_REFRESH = "canonical-a-refresh-token-FAKE-rotated-by-probe"
CORRECTION_FAKE_SECRETS = (
    RELOGIN_B_AS_A_TOKEN,
    RELOGIN_B_AS_A_REFRESH,
    ROTATED_A_TOKEN,
    ROTATED_A_REFRESH,
)


def _assert_no_correction_secret_in_journal(database: Database) -> None:
    _assert_no_critique_secret_in_journal(database)
    text = _all_event_text(database)
    for secret in CORRECTION_FAKE_SECRETS:
        assert secret not in text


def _intent_versions(intents: list[dict[str, Any]]) -> list[tuple[Any, Any]]:
    """``(before, after)`` credential versions of mirror-refresh intents."""

    return [
        (i["before_credential_version"], i["after_credential_version"])
        for i in intents
    ]


async def _run_cli(tmp_path: Path, argv: list[str], build: Any) -> int:
    """Run the production ``main`` exactly as a shell would -- on its own
    thread with its own event loop (``main`` calls ``asyncio.run``) AND
    its own connection to the test's state file (SQLite connections are
    thread-bound); ``build(database)`` composes the switch on it."""

    def _in_thread() -> int:
        from hermes_orchestrator.account_switch import main

        database = Database.open(tmp_path / "state.db")
        try:
            return main(argv, factory=lambda args: build(database))
        finally:
            database.close()

    return await asyncio.to_thread(_in_thread)


class _RotatingOnProbeIdentity(StoreBackedIdentity):
    """The native probe of ``trigger_config`` renewing THAT store's own
    credential during its ``on_call``-th run (a new token of the same
    account), after it answered from the pre-rotation token -- exactly
    the window correction 71a462c7 packet 2 names. ``armed=False``
    stops counting."""

    def __init__(
        self,
        store: FakeCredentialStore,
        by_token: Mapping[str, AccountIdentity],
        *,
        trigger_config: Path,
        on_call: int,
        rotated: Mapping[str, Any],
        resolves_to: AccountIdentity,
        **kwargs: Any,
    ) -> None:
        super().__init__(store, by_token, **kwargs)
        self._trigger = str(trigger_config)
        self._on_call = on_call
        self._rotated = dict(rotated)
        self._resolves_to = resolves_to
        self.trigger_calls = 0
        self.rotated_on_call: int | None = None
        self.armed = True

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        result = super().resolve(profile_env)
        if self.armed and profile_env.get("CLAUDE_CONFIG_DIR", "") == self._trigger:
            self.trigger_calls += 1
            if self.trigger_calls == self._on_call:
                self._store._stores[self._trigger] = dict(self._rotated)
                self._by_token[str(self._rotated["accessToken"])] = self._resolves_to
                self.rotated_on_call = self.trigger_calls
        return result


class _SelectiveRefreshIdentity(StoreBackedIdentity):
    """A store-backed probe whose bounded turn refreshes every login
    artifact EXCEPT those under ``frozen`` directories -- a native turn
    that does not rewrite the artifact there (the stale-artifact case) --
    and, with ``frozen_scratch``, INFRA-433's forced re-fetch scratch
    copies too (a client that re-fetches nowhere)."""

    def __init__(
        self,
        store: FakeCredentialStore,
        by_token: Mapping[str, AccountIdentity],
        *,
        frozen: set[Path],
        frozen_scratch: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(store, by_token, **kwargs)
        self._frozen = {str(path) for path in frozen}
        self._frozen_scratch = frozen_scratch

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        config_dir = profile_env.get("CLAUDE_CONFIG_DIR", "")
        if config_dir in self._frozen or (
            self._frozen_scratch and _is_refetch_scratch(config_dir)
        ):
            previous = self._refresh_login_artifact
            self._refresh_login_artifact = False
            try:
                return super().turn(profile_env)
            finally:
                self._refresh_login_artifact = previous
        return super().turn(profile_env)


class _LandingBeforeCommit:
    """A ``Database`` proxy standing in for "a competing native login
    paused between evidence collection and commit": forwards every call
    and, on the FIRST ``transaction()`` entered after :meth:`arm`, runs
    ``landing`` before handing out the real transaction."""

    def __init__(self, database: Database, landing: Any) -> None:
        self._database = database
        self._landing = landing
        self._armed = False
        self.landed = 0

    def arm(self) -> None:
        self._armed = True

    def transaction(self) -> Any:
        if self._armed:
            self._armed = False
            self._landing()
            self.landed += 1
        return self._database.transaction()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._database, name)


async def _crash_canonical_rollback_before_receipt(
    database: Database,
    registry: ProfileRegistry,
    *,
    accounts: AccountRegistry,
    store: FakeCredentialStore,
    identity: StoreBackedIdentity,
    generation: int,
    rotate_before_leg3: bool,
) -> tuple[AccountSwitchOutcome, str]:
    """Seat ``max-a`` mirrors canonical ``b`` through a completed switch
    (the OWNER); optionally canonical ``b`` renews natively first (so the
    owner's mirror state and the rollback's recorded restore differ); a
    switch to ``a`` then fails at the barrier and its rollback re-mirrors
    ``b``: the seat write LANDS and the process dies before the
    ``rolled_back`` receipt. Returns ``(owner, rolled_back_switch_id)``."""

    first = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="a",
        nonce="one",
    )
    owner = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="b",
        nonce="two",
    )
    assert first.phase == "completed" and owner.phase == "completed"
    if rotate_before_leg3:
        _rotate_canonical(
            store,
            identity,
            accounts,
            "b",
            token=ROTATED_B_TOKEN,
            refresh=ROTATED_B_REFRESH,
            resolves_to=CANON_B_IDENTITY,
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_failing_barrier(),
        account_identity=identity,
        accounts=accounts,
        nonce="three",
    )
    orig_append = switch._events.append

    def _crash_on_receipt(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.rolled_back":
            raise _SimulatedCrash("killed after the canonical re-mirror landed")
        return orig_append(connection, event_input)

    switch._events.append = _crash_on_receipt  # type: ignore[method-assign]
    try:
        with pytest.raises(_SimulatedCrash):
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="a",
                destination_kind="canonical",
            )
    finally:
        switch._events.append = orig_append  # type: ignore[method-assign]
    rolled_back = open_switch_for_cell(database, "cell-demo")
    assert rolled_back is not None
    types = _switch_event_types(database, rolled_back)
    assert types[-2:] == [
        "account_switch.store_adopted",
        "account_switch.rollback_intended",
    ]
    assert "account_switch.rolled_back" not in types
    return owner, rolled_back


# -- packet 1: causal identity evidence -----------------------------------


@pytest.mark.asyncio
async def test_verify_account_binds_only_an_artifact_its_own_probe_refreshed(
    tmp_path: Path, database: Database, registry: ProfileRegistry, capsys: Any
) -> None:
    """Packet 1, through ``verify_alias`` (the ``verify-account``
    operation) and the CLI: a login artifact whose ``profileFetchedAt``
    the probe did NOT advance never binds -- a stale stamp from the very
    same second as the probe start, a future-dated stamp, an old stamp
    the probe left untouched, and a probe that rewrites the artifact
    with an implausible future stamp all refuse
    ``account_identity_unverified`` with zero events and zero store
    writes. A probe that provably rewrites the artifact (stamps strictly
    advancing, even within the probe's own second) binds."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    store = FakeCredentialStore(
        {
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            registry.get("max-a").config_dir: _seat_credential(),
        }
    )
    probe_start = NOW.replace(microsecond=750_000)

    def _switch_with(
        identity: FakeAccountIdentity, on: Database | None = None
    ) -> AccountSwitch:
        return _make_switch(
            on or database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
            now_factory=lambda: probe_start,
        )

    # INFRA-433: a turn that re-fetches NOWHERE -- neither under ``a`` nor
    # in the forced re-fetch's scratch copy (``frozen_scratch``). An
    # artifact the turn left untouched (whatever its stamp) goes to the
    # forced re-fetch, which then has no causal evidence either.
    frozen = _SelectiveRefreshIdentity(
        store, _token_identities(), frozen={a_dir}, frozen_scratch=True
    )
    same_second = NOW.timestamp() * 1000  # 12:00:00.000: the probe's own second
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    for _name, stamp in (
        ("same_second_stale", same_second),
        ("future_dated", (NOW + timedelta(minutes=10)).timestamp() * 1000),
        ("old_and_unchanged", (NOW - timedelta(hours=1)).timestamp() * 1000),
    ):
        _stamp_login_artifact(a_dir, stamp)
        before = _event_count(database)
        with pytest.raises(AccountSwitchRefused, match="was not re-fetched either"):
            await _switch_with(frozen).verify_alias("canonical", "a")
        _assert_no_new_writes(database, event_count_before=before)
        assert _alias_bindings(database, "canonical", "a") == []
        assert store._stores == stores_before and _non_scratch_writes(store) == []
        _assert_refetch_scratch_gone(database, store)
    # INFRA-434 S1: the probe DID run each time -- on the scratch copy only,
    # and it refused before the passive read.
    assert len(frozen.turn_calls) == 3
    assert all(_is_refetch_scratch(path) for path in frozen.turn_calls)
    assert frozen.resolve_calls == []

    # A probe that rewrites the artifact with a FUTURE stamp is implausible
    # (the causal rule's own branch: the artifact changed).
    future = StoreBackedIdentity(
        store,
        _token_identities(),
        stamp=lambda: (NOW + timedelta(minutes=10)).timestamp() * 1000,
    )
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused, match="future-dated"):
        await _switch_with(future).verify_alias("canonical", "a")
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []

    # A probe that rewrites the artifact with a stamp older than the
    # probe start: the strict "predates" branch, unchanged by INFRA-433.
    _stamp_login_artifact(a_dir, (NOW - timedelta(hours=2)).timestamp() * 1000)
    stale_rewrite = StoreBackedIdentity(
        store,
        _token_identities(),
        stamp=lambda: (NOW - timedelta(hours=1)).timestamp() * 1000,
    )
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused, match="predates this operation's probe"):
        await _switch_with(stale_rewrite).verify_alias("canonical", "a")
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []

    # The CLI entry point, same untouched evidence, same refusal.
    _stamp_login_artifact(a_dir, same_second)
    exit_code = await _run_cli(
        tmp_path,
        ["verify-account", "--kind", "canonical", "--alias", "a"],
        lambda on: _switch_with(frozen, on),
    )
    assert exit_code == 1
    refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert refused["ok"] is False
    assert refused["reason"] == "account_identity_unverified"
    assert _alias_bindings(database, "canonical", "a") == []
    assert _non_scratch_writes(store) == []
    store.write_calls.clear()

    # A probe that provably rewrites the artifact -- stamps strictly
    # advancing, all inside the probe's own second -- binds.
    stamps = iter(NOW.timestamp() * 1000 + i for i in range(1, 50))
    refreshing = StoreBackedIdentity(
        store, _token_identities(), stamp=lambda: next(stamps)
    )
    verified = await _switch_with(refreshing).verify_alias("canonical", "a")
    assert verified.replay is False and verified.reason == "first_verification"
    assert verified.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    binding = _alias_bindings(database, "canonical", "a")[-1]
    assert binding["credential_version"] == _credential_version(CANON_A_TOKEN)
    assert binding["credential_complete"] is True
    assert binding["shared_with"] is None
    assert store._stores == stores_before and store.write_calls == []
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_switch_refuses_a_destination_artifact_the_probe_did_not_advance(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1 through ``execute``: canonical ``a`` is enrolled; its
    artifact then carries a stamp from the probe's own second that the
    native probe does NOT advance. The switch refuses
    ``account_identity_unverified`` at verification -- the fence row
    only, zero store writes -- and completes once the probe provably
    rewrites the artifact again."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    seat_dir = registry.get("max-a").config_dir
    probe_start = NOW.replace(microsecond=750_000)
    _stamp_login_artifact(a_dir, NOW.timestamp() * 1000)
    # INFRA-433: the untouched artifact goes to the forced re-fetch, which
    # re-fetches nowhere either (``frozen_scratch``).
    frozen = _SelectiveRefreshIdentity(
        store, identity._by_token, frozen={a_dir}, frozen_scratch=True
    )
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, a_dir),
        account_identity=frozen,
        accounts=accounts,
        now_factory=lambda: probe_start,
        nonce="stale-destination",
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="a",
            destination_kind="canonical",
        )

    assert excinfo.value.reason == "account_identity_unverified"
    assert "was not re-fetched either" in str(excinfo.value)
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]
    assert store._stores == stores_before
    assert _non_scratch_writes(store) == [] and store.preserve_calls == []
    _assert_refetch_scratch_gone(database, store)
    assert _alias_bindings(database, "seat", "max-a") == []

    # The same switch resumes and completes once the probe provably
    # rewrites the destination's artifact.
    resumed = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, a_dir),
        account_identity=identity,
        accounts=accounts,
    )
    outcome = await resumed.resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read(seat_dir) == {
        "accessToken": CANON_A_TOKEN,
        "expiresAt": stores_before[str(a_dir)]["expiresAt"],
    }
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_identity_evidence_port_is_the_injectable_causal_check(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 1: the causal check is a port. ``verify_alias`` takes the
    artifact snapshot before AND after its own probe and asks the port;
    a refusing port yields ``account_identity_unverified`` (zero
    writes), an accepting one binds even though the native artifact was
    never rewritten -- so a stronger live check can replace the default
    without touching any caller. The default rule
    (``ProfileFetchedAtEvidence``) is pinned exactly."""

    from hermes_orchestrator.account_switch import (
        IdentityUnverified,
        LoginAccount,
        LoginArtifactSnapshot,
        ProfileFetchedAtEvidence,
    )

    class _RecordingEvidence:
        def __init__(self, verdict: str | None) -> None:
            self.verdict = verdict
            self.snapshots: list[str] = []
            self.verifications: list[tuple[Any, Any, datetime, datetime]] = []

        def snapshot(self, config_dir: Path) -> LoginArtifactSnapshot | None:
            self.snapshots.append(str(config_dir))
            # INFRA-434 S1: the canonical artifact's account is read
            # passively from the port; the causal check runs on the
            # scratch copy's snapshots.
            return LoginArtifactSnapshot(
                login=LoginAccount(CANON_A_UUID, None), mtime_ns=None, size=None
            )

        def verified_account_uuid(
            self,
            before: Any,
            after: Any,
            *,
            probe_started_at: datetime,
            now: datetime,
            trust_fresh_profile: bool = False,
        ) -> str | None:
            self.verifications.append((before, after, probe_started_at, now))
            if self.verdict is None:
                raise IdentityUnverified("the port refused")
            return self.verdict

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    never_refreshing = StoreBackedIdentity(
        store, _token_identities(), refresh_login_artifact=False
    )
    refusing = _RecordingEvidence(None)
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=never_refreshing,
            accounts=accounts,
            identity_evidence=refusing,
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "the port refused" in str(excinfo.value)
    # The canonical artifact once, then the scratch copy around its turn.
    assert refusing.snapshots[0] == str(a_dir) and len(refusing.snapshots) == 3
    assert all(_is_refetch_scratch(path) for path in refusing.snapshots[1:])
    assert never_refreshing.resolve_calls == []  # refused before the passive read
    assert str(a_dir) not in never_refreshing.turn_calls
    assert len(refusing.verifications) == 1
    assert refusing.verifications[0][2] == NOW and refusing.verifications[0][3] == NOW
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []

    accepting = _RecordingEvidence(CANON_A_UUID)
    verified = await _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=never_refreshing,
        accounts=accounts,
        identity_evidence=accepting,
    ).verify_alias("canonical", "a")
    assert verified.reason == "first_verification"
    assert verified.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    assert accepting.snapshots[0] == str(a_dir) and len(accepting.snapshots) == 3
    assert store.write_calls == []
    _assert_refetch_scratch_gone(database, store)

    # The default rule, exactly.
    rule = ProfileFetchedAtEvidence(lambda _path: None)
    probe = NOW.replace(microsecond=750_000)

    def _snap(stamp: datetime | None, *, mtime_ns: int = 1) -> LoginArtifactSnapshot:
        return LoginArtifactSnapshot(
            login=LoginAccount("x-uuid-FAKE", stamp), mtime_ns=mtime_ns, size=10
        )

    with pytest.raises(IdentityUnverified):  # same second, unchanged
        rule.verified_account_uuid(
            _snap(NOW), _snap(NOW), probe_started_at=probe, now=NOW
        )
    with pytest.raises(IdentityUnverified):  # future-dated
        rule.verified_account_uuid(
            None, _snap(NOW + timedelta(minutes=10)), probe_started_at=probe, now=NOW
        )
    with pytest.raises(IdentityUnverified):  # predates the probe's second
        rule.verified_account_uuid(
            _snap(NOW - timedelta(seconds=2)),
            _snap(NOW - timedelta(seconds=1), mtime_ns=2),
            probe_started_at=probe,
            now=NOW,
        )
    with pytest.raises(IdentityUnverified):  # file changed, stamp not advanced
        rule.verified_account_uuid(
            _snap(NOW), _snap(NOW, mtime_ns=2), probe_started_at=probe, now=NOW
        )
    with pytest.raises(IdentityUnverified):  # no stamp at all
        rule.verified_account_uuid(None, _snap(None), probe_started_at=probe, now=NOW)
    assert (
        rule.verified_account_uuid(  # advanced, inside the probe's own second
            _snap(NOW - timedelta(seconds=1)),
            _snap(NOW, mtime_ns=2),
            probe_started_at=probe,
            now=NOW,
        )
        == "x-uuid-FAKE"
    )
    assert (
        rule.verified_account_uuid(  # pre-probe artifact had no stamp
            _snap(None), _snap(NOW, mtime_ns=2), probe_started_at=probe, now=NOW
        )
        == "x-uuid-FAKE"
    )
    assert (
        rule.verified_account_uuid(  # within the skew bound
            None,
            _snap(NOW + timedelta(minutes=4)),
            probe_started_at=probe,
            now=NOW,
        )
        == "x-uuid-FAKE"
    )
    assert (  # no artifact at all: the caller decides (require or not)
        rule.verified_account_uuid(
            _snap(NOW),
            LoginArtifactSnapshot(login=None, mtime_ns=3, size=1),
            probe_started_at=probe,
            now=NOW,
        )
        is None
    )


@pytest.mark.asyncio
async def test_access_only_canonical_store_refuses_enrolment_and_switching(
    tmp_path: Path, database: Database, registry: ProfileRegistry, capsys: Any
) -> None:
    """Packet 1: a canonical store must hold a COMPLETE credential.
    Canonical ``b`` loses its refresh grant: ``verify-account`` refuses
    ``canonical_credential_incomplete`` (even as a replay of an existing
    binding) before any probe, with zero events; a switch onto it
    refuses the same way before the fence (zero events), past the fence
    (the fence row only), and at the adoption write step when the grant
    disappears after verification (zero writes, nothing preserved). Once
    the store is complete again the very same switch completes."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    seat_dir = registry.get("max-a").config_dir
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(b_dir, CANON_B_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-d").config_dir, CANON_B_UUID)
    store = FakeCredentialStore(
        {
            seat_dir: _seat_credential(),
            registry.get("max-c").config_dir: _credential(
                SEAT_C_ON_A_TOKEN, "seat-c-refresh-FAKE"
            ),
            registry.get("max-d").config_dir: _credential(
                SEAT_D_ON_B_TOKEN, "seat-d-refresh-FAKE"
            ),
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            b_dir: _credential(CANON_B_TOKEN, CANON_B_REFRESH),
        }
    )
    identity = StoreBackedIdentity(store, _token_identities())
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, b_dir),
        account_identity=identity,
        accounts=accounts,
        nonce="fenced",
    )
    for kind, alias in (
        ("canonical", "a"),
        ("canonical", "b"),
        ("seat", "max-c"),
        ("seat", "max-d"),
    ):
        assert (await switch.verify_alias(kind, alias)).reason == "first_verification"
    # Canonical ``b``'s grant disappears (access token only).
    store._stores[str(b_dir)] = _credential(CANON_B_TOKEN, None)
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    probes_before = list(identity.resolve_calls)
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as enrol:
        await switch.verify_alias("canonical", "b")

    assert enrol.value.reason == "canonical_credential_incomplete"
    _assert_no_new_writes(database, event_count_before=before)
    assert identity.resolve_calls == probes_before  # refused before any probe
    assert store._stores == stores_before and store.write_calls == []
    assert len(_alias_bindings(database, "canonical", "b")) == 1

    from hermes_orchestrator.account_switch import _prove_seat, _switch_id_for

    exit_code = await _run_cli(
        tmp_path,
        ["verify-account", "--kind", "canonical", "--alias", "b"],
        lambda on: _make_switch(
            on,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        ),
    )
    assert exit_code == 1
    refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert refused["ok"] is False
    assert refused["reason"] == "canonical_credential_incomplete"

    # Switching onto it: refused before the fence, zero events.
    with pytest.raises(AccountSwitchRefused) as switched:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="b",
            nonce="access-only",
        )
    assert switched.value.reason == "canonical_credential_incomplete"
    assert switched.value.switch_id is None
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_before
    assert store.write_calls == [] and store.preserve_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None

    # Past the fence: the fence row only.
    _prove_seat(
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="b",
        nonce="fenced",
    )
    switch._begin(
        switch_id,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="b",
        nonce="fenced",
        destination_kind="canonical",
    )
    with pytest.raises(AccountSwitchRefused) as at_verify:
        await switch.resume(switch_id)
    assert at_verify.value.reason == "canonical_credential_incomplete"
    assert _switch_event_types(database, switch_id) == ["account_switch.begun"]
    assert store._stores == stores_before
    assert store.write_calls == [] and store.preserve_calls == []

    # Verified while complete, then the grant disappears before adoption:
    # the write step refuses with zero writes and nothing preserved.
    store._stores[str(b_dir)] = _credential(CANON_B_TOKEN, CANON_B_REFRESH)
    events = switch._switch_events(switch_id)
    switch_identity = switch._identity_from_events(events)
    await switch._verify_destination(switch_id, switch_identity, events)
    store._stores[str(b_dir)] = _credential(CANON_B_TOKEN, None)
    with pytest.raises(AccountSwitchRefused) as at_adopt:
        await switch.resume(switch_id)
    assert at_adopt.value.reason == "canonical_credential_incomplete"
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
    ]
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.read(seat_dir) == _seat_credential()

    # Complete again: the same switch completes.
    store._stores[str(b_dir)] = _credential(CANON_B_TOKEN, CANON_B_REFRESH)
    outcome = await switch.resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read(seat_dir) == {
        "accessToken": CANON_B_TOKEN,
        "expiresAt": stores_before[str(b_dir)]["expiresAt"],
    }
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_two_canonical_aliases_cannot_bind_one_verified_uuid_silently(
    tmp_path: Path, database: Database, registry: ProfileRegistry, capsys: Any
) -> None:
    """Packet 1: canonical ``a`` is bound to account A; canonical ``b``'s
    directory was (wrongly) logged in as account A too. ``verify-account
    --kind canonical --alias b`` refuses ``canonical_uuid_already_bound``
    naming ``a`` with zero writes -- the duplicate-account enrolment the
    correction observed can no longer happen silently. Only an explicit
    sharing contract (``--share-with a --reason ...``) binds, journaled
    on the binding; a contract naming a non-holder, or one without a
    reason, is refused."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(b_dir, CANON_A_UUID)
    store = FakeCredentialStore(
        {
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            b_dir: _credential(RELOGIN_B_AS_A_TOKEN, RELOGIN_B_AS_A_REFRESH),
        }
    )
    identity = StoreBackedIdentity(
        store, {**_token_identities(), RELOGIN_B_AS_A_TOKEN: CANON_A_IDENTITY}
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    assert (await switch.verify_alias("canonical", "a")).reason == "first_verification"
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as duplicate:
        await switch.verify_alias("canonical", "b")

    assert duplicate.value.reason == "canonical_uuid_already_bound"
    assert "'a'" in str(duplicate.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "b") == []
    assert store._stores == stores_before and store.write_calls == []

    # A contract naming a NON-holder, or one without a reason, is refused.
    with pytest.raises(AccountSwitchRefused) as wrong_holder:
        await switch.verify_alias(
            "canonical", "b", share_with="max-c", share_reason="not a holder"
        )
    assert wrong_holder.value.reason == "canonical_uuid_already_bound"
    with pytest.raises(AccountSwitchRefused) as no_reason:
        await switch.verify_alias("canonical", "b", share_with="a")
    assert no_reason.value.reason == "canonical_uuid_already_bound"
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "b") == []

    def _cli_switch(on: Database) -> AccountSwitch:
        return _make_switch(
            on,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        )

    exit_code = await _run_cli(
        tmp_path,
        [
            "verify-account",
            "--kind",
            "canonical",
            "--alias",
            "b",
            "--share-with",
            "a",
        ],
        _cli_switch,
    )
    assert exit_code == 1
    refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert refused["ok"] is False
    assert refused["reason"] == "canonical_uuid_already_bound"
    assert "--reason" in refused["detail"]
    _assert_no_new_writes(database, event_count_before=before)

    # The explicit, journaled sharing contract.
    exit_code = await _run_cli(
        tmp_path,
        [
            "verify-account",
            "--kind",
            "canonical",
            "--alias",
            "b",
            "--share-with",
            "a",
            "--reason",
            "one subscription enrolled under two aliases on purpose",
        ],
        _cli_switch,
    )
    assert exit_code == 0
    shared = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert shared["ok"] is True and shared["reason"] == "first_verification"
    assert shared["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)
    bindings = _alias_bindings(database, "canonical", "b")
    assert len(bindings) == 1
    assert bindings[0]["account_uuid_fingerprint"] == _identity_fingerprint(
        CANON_A_UUID
    )
    assert bindings[0]["shared_with"] == "a"
    assert bindings[0]["share_reason"] == (
        "one subscription enrolled under two aliases on purpose"
    )
    assert bindings[0]["credential_complete"] is True
    assert _alias_bindings(database, "canonical", "a")[-1]["shared_with"] is None
    # A replay is zero-write.
    before = _event_count(database)
    again = await switch.verify_alias("canonical", "b")
    assert again.replay is True and again.reason == "already_bound"
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_before and store.write_calls == []
    _assert_no_correction_secret_in_journal(database)


# -- packet 2: the expected-version protocol around probes ------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "on_call", [2, 3], ids=["pre_preservation_probe", "write_step_probe"]
)
async def test_adopt_never_mirrors_a_destination_token_its_own_probe_rotated_away(
    tmp_path: Path, database: Database, registry: ProfileRegistry, on_call: int
) -> None:
    """Packet 2: the identity probe of canonical ``a`` renews ``a``'s
    own credential while it runs (probes of ``a`` on the execute path:
    verification (1), the pre-preservation proof (2), the write step
    (3)). The post-probe re-read no longer holds the version the switch
    froze: ``credential_changed_since_probe``, zero seat writes, the
    obsolete token is never copied. Abandon, then a new switch mirrors
    ONLY the current token."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    a_dir = accounts.config_dir("canonical", "a")
    seat_dir = registry.get("max-a").config_dir
    rotated = _credential(ROTATED_A_TOKEN, ROTATED_A_REFRESH)
    rotating = _RotatingOnProbeIdentity(
        store,
        identity._by_token,
        trigger_config=a_dir,
        on_call=on_call,
        rotated=rotated,
        resolves_to=CANON_A_IDENTITY,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, a_dir),
        account_identity=rotating,
        accounts=accounts,
        nonce="rotating",
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="a",
            destination_kind="canonical",
        )

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert excinfo.value.terminal is None
    assert rotating.rotated_on_call == on_call
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_dir) == _seat_credential()
    assert store.read(a_dir) == rotated
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    types = _switch_event_types(database, switch_id)
    if on_call == 2:
        assert types == ["account_switch.begun", "account_switch.destination_verified"]
        assert store.preserve_calls == []
    else:
        assert types == [
            "account_switch.begun",
            "account_switch.destination_verified",
            "account_switch.store_adopt_intended",
        ]
        assert store.preserve_calls == [(str(seat_dir), SEAT_IDENTITY.fingerprint())]
    verified = _payloads(database, switch_id, "account_switch.destination_verified")[-1]
    assert verified["destination_credential_version"] == _credential_version(
        CANON_A_TOKEN
    )
    # A resume can never copy the obsolete version either: the destination
    # is no longer what this switch verified.
    with pytest.raises(AccountSwitchRefused) as resumed:
        await switch.resume(switch_id)
    assert resumed.value.reason == "destination_account_changed"
    assert store.write_calls == []
    assert "account_switch.store_adopted" not in _switch_event_types(
        database, switch_id
    )

    # Abandon (nothing adopted, nothing restored); a NEW switch mirrors
    # only the token the destination holds now.
    closed = await switch.abandon(switch_id, by="operator", reason="rotated by probe")
    assert closed.phase == "abandoned" and closed.replay is False
    assert store.restore_calls == [] and store.write_calls == []
    rotating.armed = False
    fresh = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_dir, a_dir),
        account_identity=rotating,
        accounts=accounts,
        nonce="after-rotation",
    )
    outcome = await fresh.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="a",
        destination_kind="canonical",
    )
    assert outcome.ok is True and outcome.phase == "completed"
    assert [cred["accessToken"] for _, cred in store.write_calls] == [ROTATED_A_TOKEN]
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_A_TOKEN,
        "expiresAt": rotated["expiresAt"],
    }
    adopted = _payloads(database, outcome.switch_id, "account_switch.store_adopted")[-1]
    assert adopted["after_credential_version"] == _credential_version(ROTATED_A_TOKEN)
    assert _credential_version(CANON_A_TOKEN) not in json.dumps(adopted)
    assert store.read(a_dir) == rotated
    _assert_no_correction_secret_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate_on", ["pre_intent_probe", "write_step_probe"])
async def test_refresh_mirror_mirrors_only_the_token_the_probe_left_behind(
    tmp_path: Path, database: Database, registry: ProfileRegistry, rotate_on: str
) -> None:
    """Packet 2: the seat mirrors canonical ``b`` (v1) through a completed
    switch; ``b`` renews natively to v2; then, during ``refresh_mirror``,
    the identity probe of ``b`` renews it AGAIN to v3. Pre-intent probe:
    the intent names the POST-probe version and exactly v3 is mirrored
    (v2 is never written). Write-step probe: the intent named v2, the
    post-probe re-read holds v3 -> ``credential_changed_since_probe``
    with zero writes and the intent pending; the next refresh supersedes
    it and mirrors exactly v3. Journal and store map agree throughout."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    b_dir = accounts.config_dir("canonical", "b")
    seat_dir = registry.get("max-a").config_dir
    owner = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="b",
        nonce="owner",
    )
    assert owner.phase == "completed"
    v1 = _credential_version(CANON_B_TOKEN)
    v2 = _credential_version(ROTATED_B_TOKEN)
    v3 = _credential_version(ROTATED_B2_TOKEN)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B_TOKEN,
        refresh=ROTATED_B_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    rotating = _RotatingOnProbeIdentity(
        store,
        identity._by_token,
        trigger_config=b_dir,
        on_call=1 if rotate_on == "pre_intent_probe" else 2,
        rotated=_credential(ROTATED_B2_TOKEN, ROTATED_B2_REFRESH),
        resolves_to=CANON_B_IDENTITY,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=rotating,
        accounts=accounts,
    )
    writes_before = len(store.write_calls)

    if rotate_on == "pre_intent_probe":
        refreshed = await switch.refresh_mirror(owner.switch_id)
        assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
        intents = _payloads(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )
        assert _intent_versions(intents) == [(v1, v3)]
    else:
        with pytest.raises(AccountSwitchRefused) as excinfo:
            await switch.refresh_mirror(owner.switch_id)
        assert excinfo.value.reason == "credential_changed_since_probe"
        assert excinfo.value.switch_id == owner.switch_id
        assert len(store.write_calls) == writes_before
        assert store.read(seat_dir)["accessToken"] == CANON_B_TOKEN
        intents = _payloads(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )
        assert _intent_versions(intents) == [(v1, v2)]
        assert (
            _payloads(database, owner.switch_id, "account_switch.mirror_refreshed")
            == []
        )
        # The next refresh supersedes the obsolete intent and mirrors v3.
        refreshed = await switch.refresh_mirror(owner.switch_id)
        assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
        intents = _payloads(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )
        assert _intent_versions(intents) == [(v1, v2), (v1, v3)]
        assert intents[1]["supersedes_intent_event_id"] == _event_ids(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )[0]
    assert rotating.rotated_on_call == (1 if rotate_on == "pre_intent_probe" else 2)
    receipts = _payloads(database, owner.switch_id, "account_switch.mirror_refreshed")
    assert [r["destination_credential_version"] for r in receipts] == [v3]
    assert receipts[0]["before_credential_version"] == v1
    assert receipts[0]["intent_event_id"] == _event_ids(
        database, owner.switch_id, "account_switch.mirror_refresh_intended"
    )[-1]
    assert [cred["accessToken"] for _, cred in store.write_calls[writes_before:]] == [
        ROTATED_B2_TOKEN
    ]
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B2_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    assert store.read(b_dir) == _credential(ROTATED_B2_TOKEN, ROTATED_B2_REFRESH)
    # v2 was never mirrored: no receipt names it and no write carried it.
    assert all(cred["accessToken"] != ROTATED_B_TOKEN for _, cred in store.write_calls)
    _assert_no_critique_secret_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "alias", "afterwards"),
    [("seat", "max-c", "verified_login"), ("canonical", "b", "alias_reassigned")],
)
async def test_competing_login_between_verify_alias_evidence_and_commit_refuses(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    kind: str,
    alias: str,
    afterwards: str,
) -> None:
    """Packet 2: ``verify_alias`` collected its evidence (store read,
    causal probe, post-probe re-read) and a competing native login lands
    in that directory right before its commit. The commit-boundary
    re-read refuses ``credential_changed_since_probe`` with zero writes
    -- no binding, not even a stale "already bound" replay. A clean
    verification afterwards describes the NEW login: a seat rebinds
    (``verified_login``); a canonical alias bound to another account
    refuses ``alias_reassigned``."""

    accounts, store, identity, _generation = await _canonical_world(
        tmp_path, database, registry
    )
    config_dir = (
        registry.get(alias).config_dir
        if kind == "seat"
        else accounts.config_dir("canonical", alias)
    )
    if kind == "seat":
        landing_credential = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
        landing_uuid = LOGIN_M_UUID
    else:
        landing_credential = _credential(RELOGIN_B_AS_A_TOKEN, RELOGIN_B_AS_A_REFRESH)
        landing_uuid = CANON_A_UUID
        identity._by_token[RELOGIN_B_AS_A_TOKEN] = CANON_A_IDENTITY

    def _land() -> None:
        store._stores[str(config_dir)] = dict(landing_credential)
        _write_login_artifact(config_dir, landing_uuid)

    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    proxy = _LandingBeforeCommit(database, _land)
    switch._database = proxy  # type: ignore[assignment]
    bindings_before = _alias_bindings(database, kind, alias)
    before = _event_count(database)
    proxy.arm()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias(kind, alias)

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert proxy.landed == 1
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, kind, alias) == bindings_before
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.read(config_dir) == landing_credential  # the login stays

    # A clean verification describes the login that actually landed.
    if afterwards == "verified_login":
        rebound = await switch.verify_alias(kind, alias)
        assert rebound.replay is False and rebound.reason == "verified_login"
        assert rebound.account_uuid_fingerprint == _identity_fingerprint(landing_uuid)
        latest = _alias_bindings(database, kind, alias)[-1]
        assert latest["credential_version"] == _credential_version(LOGIN_M_TOKEN)
        assert latest["previous_account_uuid_fingerprint"] == _identity_fingerprint(
            CANON_A_UUID
        )
    else:
        with pytest.raises(AccountSwitchRefused) as reassigned:
            await switch.verify_alias(kind, alias)
        assert reassigned.value.reason == "alias_reassigned"
        assert _alias_bindings(database, kind, alias) == bindings_before
    assert store.write_calls == []
    _assert_no_correction_secret_in_journal(database)


@pytest.mark.asyncio
async def test_competing_login_between_supersede_evidence_and_commit_refuses(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 2: an adoption intent is pending; a manual login (B) is
    detected and ``_supersede_by_login`` collects its evidence (causal
    probe, post-probe re-read); a SECOND login (M) lands right before
    its commit. The commit-boundary re-read refuses
    ``credential_changed_since_probe``: no supersede row, no rebind, no
    abandonment, the intent stays pending, the store untouched. The
    next resume supersedes with the login that is actually there (M)."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    switch_id = await _crash_before_adopt_write(
        switch,
        database,
        store,
        generation=generation,
        destination_alias="a",
        destination_kind="canonical",
        nonce="pending",
    )
    login_b = _credential(LOGIN_B_TOKEN, LOGIN_B_REFRESH)
    store._stores[str(seat_dir)] = dict(login_b)
    _write_login_artifact(seat_dir, CANON_B_UUID)
    login_m = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)

    def _second_login() -> None:
        store._stores[str(seat_dir)] = dict(login_m)
        _write_login_artifact(seat_dir, LOGIN_M_UUID)

    proxy = _LandingBeforeCommit(database, _second_login)
    switch._database = proxy  # type: ignore[assignment]
    store.write_calls.clear()
    store.preserve_calls.clear()
    before = _event_count(database)
    proxy.arm()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert excinfo.value.switch_id == switch_id
    assert excinfo.value.terminal is None
    assert proxy.landed == 1
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_dir) == login_m
    assert _switch_event_types(database, switch_id)[-1] == (
        "account_switch.store_adopt_intended"
    )
    assert _alias_bindings(database, "seat", "max-a") == []
    assert open_switch_for_cell(database, "cell-demo") == switch_id

    # The next resume supersedes with the login actually there (M).
    with pytest.raises(AccountSwitchRefused) as superseded:
        await switch.resume(switch_id)
    assert superseded.value.reason == "seat_store_changed_by_login"
    assert superseded.value.terminal == "abandoned"
    row = _payloads(database, switch_id, "account_switch.superseded_by_login")[-1]
    assert row["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert row["live_credential_version"] == _credential_version(LOGIN_M_TOKEN)
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert store.read(seat_dir) == login_m and store.write_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_secret_in_journal(database)


# -- packet 7: the rollback receipt -----------------------------------------


@pytest.mark.asyncio
async def test_canonical_rollback_crash_before_receipt_replays_from_the_recorded_restore(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 7: the seat mirrors canonical ``b`` (v1) through the
    OWNER; ``b`` renews to v2; a switch to ``a`` fails at the barrier and
    its rollback re-mirrors ``b`` -- the intent records v2, the seat
    write of v2 LANDS, the process dies before ``rolled_back``; ``b``
    renews again to v3. The replay recognizes the recorded v2 as the
    landed restore (zero writes): ``rolled_back`` names v2
    (``landed_from_intent_receipt``), ``mirror_restored`` on the owner
    records v2 with the intent's recorded expiry, and the owner's
    ``refresh_mirror`` advances the mirror from v2 to v3. On 75bd3da the
    replay refused ``seat_store_changed`` forever."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    b_dir = accounts.config_dir("canonical", "b")
    owner, rolled_back = await _crash_canonical_rollback_before_receipt(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        rotate_before_leg3=True,
    )
    v1 = _credential_version(CANON_B_TOKEN)
    v2 = _credential_version(ROTATED_B_TOKEN)
    v3 = _credential_version(ROTATED_B2_TOKEN)
    intent = _payloads(database, rolled_back, "account_switch.rollback_intended")[-1]
    assert intent["restore_source"] == "canonical:b"
    assert intent["restore_credential_version"] == v2
    assert intent["mirror_owner_switch_id"] == owner.switch_id
    landed_expiry = intent["restore_expires_at"]
    assert landed_expiry == datetime.fromtimestamp(
        store.read(b_dir)["expiresAt"] / 1000.0, tz=UTC
    ).isoformat()
    # The restore LANDED: the seat holds exactly the recorded version.
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    writes_after_crash = list(store.write_calls)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B2_TOKEN,
        refresh=ROTATED_B2_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    canonical_before = _canonical_stores(store, accounts)
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )

    replay = await switch.abandon(rolled_back, by="operator", reason="crashed rollback")

    assert replay.phase == "abandoned" and replay.replay is False
    receipts = _payloads(database, rolled_back, "account_switch.rolled_back")
    assert len(receipts) == 1
    assert receipts[0]["restore_source"] == "canonical:b"
    assert receipts[0]["restored_credential_version"] == v2
    assert receipts[0]["already_restored"] is True
    assert receipts[0]["landed_from_intent_receipt"] is True
    assert store._stores == stores_before  # zero writes on the replay
    assert store.write_calls == writes_after_crash
    assert store.restore_calls == []
    restored = _payloads(database, owner.switch_id, "account_switch.mirror_restored")
    assert restored == [
        {
            "seat_alias": "max-a",
            "destination_alias": "b",
            "destination_kind": "canonical",
            "before_credential_version": v1,
            "destination_credential_version": v2,
            "destination_expires_at": landed_expiry,
            "rolled_back_switch_id": rolled_back,
            "rollback_intent_event_id": _event_ids(
                database, rolled_back, "account_switch.rollback_intended"
            )[-1],
            "supersedes_intent_event_id": None,
        }
    ]
    assert _switch_event_types(database, rolled_back)[-3:] == [
        "account_switch.rollback_intended",
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    assert open_switch_for_cell(database, "cell-demo") is None
    from hermes_orchestrator.account_switch import _latest_bound_event_for_seat

    found = _latest_bound_event_for_seat(database, "max-a")
    assert found is not None and found[0] == owner.switch_id

    # The owner's renewal advances the mirror FROM the recorded version.
    refreshed = await switch.refresh_mirror(owner.switch_id)
    assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
    refresh_receipt = _payloads(
        database, owner.switch_id, "account_switch.mirror_refreshed"
    )[-1]
    assert refresh_receipt["before_credential_version"] == v2
    assert refresh_receipt["destination_credential_version"] == v3
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B2_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    assert _canonical_stores(store, accounts) == canonical_before
    assert [
        cred["accessToken"] for _, cred in store.write_calls[len(writes_after_crash):]
    ] == [ROTATED_B2_TOKEN]
    # Replays of the rolled-back switch stay zero-write.
    before = _event_count(database)
    again = await switch.resume(rolled_back)
    assert again.phase == "abandoned" and again.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_critique_secret_in_journal(database)


@pytest.mark.asyncio
async def test_owner_refresh_before_the_crashed_restore_replays_loses_then_converges(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 7, sequential interleaving: with the crashed restore (v2)
    unreceipted and the owner's own mirror state still v1, the owner's
    ``refresh_mirror`` LOSES -- ``seat_store_changed`` with zero writes
    and no intent (the seat provably holds something the owner never
    wrote). The replay then converges from the recorded receipt, after
    which the owner's refresh mirrors the current version (v3) from v2."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    owner, rolled_back = await _crash_canonical_rollback_before_receipt(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        rotate_before_leg3=True,
    )
    v2 = _credential_version(ROTATED_B_TOKEN)
    v3 = _credential_version(ROTATED_B2_TOKEN)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B2_TOKEN,
        refresh=ROTATED_B2_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    writes = list(store.write_calls)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as loses:
        await switch.refresh_mirror(owner.switch_id)

    assert loses.value.reason == "seat_store_changed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == writes
    assert (
        _payloads(database, owner.switch_id, "account_switch.mirror_refresh_intended")
        == []
    )

    replay = await switch.abandon(rolled_back, by="operator", reason="crashed rollback")
    assert replay.phase == "abandoned"
    receipt = _payloads(database, rolled_back, "account_switch.rolled_back")[-1]
    assert receipt["restored_credential_version"] == v2
    assert receipt["landed_from_intent_receipt"] is True
    assert store.write_calls == writes

    refreshed = await switch.refresh_mirror(owner.switch_id)
    assert refreshed.phase == "mirror_refreshed"
    refresh_receipt = _payloads(
        database, owner.switch_id, "account_switch.mirror_refreshed"
    )[-1]
    assert refresh_receipt["before_credential_version"] == v2
    assert refresh_receipt["destination_credential_version"] == v3
    assert [cred["accessToken"] for _, cred in store.write_calls[len(writes):]] == [
        ROTATED_B2_TOKEN
    ]
    assert store.read(seat_dir)["accessToken"] == ROTATED_B2_TOKEN
    _assert_no_critique_secret_in_journal(database)


def test_crashed_restore_replay_interleaved_with_the_owner_refresh_converges(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 7, concurrent interleaving on two connections: the crashed
    restore (v1, equal to the owner's mirror state) is unreceipted and
    canonical ``b`` has renewed to v2. The owner's ``refresh_mirror``
    (thread, own connection) is paused inside its pre-intent identity
    probe; the crashed switch's replay lands meanwhile (rolled_back from
    the recorded v1, nothing on the owner since its state already IS
    v1); the refresh is released and completes under its own intent/
    receipt protocol. Exactly one seat write (v2), one receipt each,
    the owner still owns the seat's mirror."""

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        accounts, store, identity, generation = asyncio.run(
            _canonical_world(tmp_path, seed, registry)
        )
        owner, rolled_back = asyncio.run(
            _crash_canonical_rollback_before_receipt(
                seed,
                registry,
                accounts=accounts,
                store=store,
                identity=identity,
                generation=generation,
                rotate_before_leg3=False,
            )
        )
    finally:
        seed.close()
    seat_dir = registry.get("max-a").config_dir
    b_dir = accounts.config_dir("canonical", "b")
    v1 = _credential_version(CANON_B_TOKEN)
    v2 = _credential_version(ROTATED_B_TOKEN)
    assert store.read(seat_dir)["accessToken"] == CANON_B_TOKEN
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B_TOKEN,
        refresh=ROTATED_B_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    writes = list(store.write_calls)
    paused = threading.Event()
    release = threading.Event()
    outcomes: dict[str, Any] = {}

    class _PausingProbe(StoreBackedIdentity):
        def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
            if profile_env.get("CLAUDE_CONFIG_DIR", "") == str(b_dir) and (
                not paused.is_set()
            ):
                paused.set()
                assert release.wait(timeout=30)
            return super().resolve(profile_env)

    def _refresher() -> None:
        database = Database.open(db_path)
        try:
            switch = _make_switch(
                database,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                account_identity=_PausingProbe(store, identity._by_token),
                accounts=accounts,
                adoption_poll_deadline_seconds=60.0,
            )
            try:
                outcomes["refresh"] = asyncio.run(
                    switch.refresh_mirror(owner.switch_id)
                )
            except AccountSwitchRefused as error:
                outcomes["refresh"] = error.reason
        finally:
            database.close()

    refresher = threading.Thread(target=_refresher)
    refresher.start()
    assert paused.wait(timeout=30)

    database = Database.open(db_path)
    try:
        replayer = _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        )
        outcomes["replay"] = asyncio.run(
            replayer.abandon(rolled_back, by="operator", reason="crashed rollback")
        )
        release.set()
        refresher.join(timeout=60)
        assert not refresher.is_alive()

        assert outcomes["replay"].phase == "abandoned"
        refresh = outcomes["refresh"]
        assert isinstance(refresh, AccountSwitchOutcome), refresh
        assert refresh.phase == "mirror_refreshed" and refresh.replay is False
        receipts = _payloads(database, rolled_back, "account_switch.rolled_back")
        assert [r["restored_credential_version"] for r in receipts] == [v1]
        assert receipts[0]["already_restored"] is True
        assert receipts[0]["landed_from_intent_receipt"] is True
        assert (
            _payloads(database, owner.switch_id, "account_switch.mirror_restored")
            == []
        )
        intents = _payloads(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )
        assert _intent_versions(intents) == [(v1, v2)]
        refreshed = _payloads(
            database, owner.switch_id, "account_switch.mirror_refreshed"
        )
        assert [
            (
                r["before_credential_version"],
                r["destination_credential_version"],
                r["reconciled"],
            )
            for r in refreshed
        ] == [(v1, v2, False)]
        assert [cred["accessToken"] for _, cred in store.write_calls[len(writes):]] == [
            ROTATED_B_TOKEN
        ]
        assert store.read(seat_dir) == {
            "accessToken": ROTATED_B_TOKEN,
            "expiresAt": store.read(b_dir)["expiresAt"],
        }
        assert open_switch_for_cell(database, "cell-demo") is None
        from hermes_orchestrator.account_switch import _latest_bound_event_for_seat

        found = _latest_bound_event_for_seat(database, "max-a")
        assert found is not None and found[0] == owner.switch_id
        _assert_no_critique_secret_in_journal(database)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_manual_login_after_a_crashed_canonical_restore_is_never_overwritten(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 7: after the crashed restore (recorded v2 landed), a manual
    login (M) lands on the seat and canonical ``b`` renews. The replay
    finds a COMPLETE credential that is neither the recorded restore,
    the current canonical version nor the mirror it wrote: the login is
    honoured (``superseded_by_login``, seat rebound to M, the switch
    abandoned) and the store is never written -- not by the replay, not
    by the owner's renewal. No ``rolled_back`` row is ever fabricated."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    owner, rolled_back = await _crash_canonical_rollback_before_receipt(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        rotate_before_leg3=True,
    )
    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    store._stores[str(seat_dir)] = dict(login)
    _write_login_artifact(seat_dir, LOGIN_M_UUID)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B2_TOKEN,
        refresh=ROTATED_B2_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    writes = list(store.write_calls)
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(rolled_back)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "abandoned"
    assert store._stores == stores_before
    assert store.write_calls == writes and store.restore_calls == []
    assert store.read(seat_dir) == login
    types = _switch_event_types(database, rolled_back)
    assert "account_switch.rolled_back" not in types
    assert types[-3:] == [
        "account_switch.rollback_intended",
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    superseded = _payloads(
        database, rolled_back, "account_switch.superseded_by_login"
    )[-1]
    assert superseded["context"] == "rollback"
    assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert superseded["live_credential_version"] == _credential_version(LOGIN_M_TOKEN)
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert _payloads(database, owner.switch_id, "account_switch.mirror_restored") == []
    assert open_switch_for_cell(database, "cell-demo") is None

    # The owner's renewal never writes over the login either.
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as owner_refresh:
        await switch.refresh_mirror(owner.switch_id)
    assert owner_refresh.value.reason == "seat_store_changed_by_login"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == writes
    assert store.read(seat_dir) == login
    # Replays stay zero-write.
    again = await switch.abandon(rolled_back, by="operator", reason="again")
    assert again.phase == "abandoned" and again.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_critique_secret_in_journal(database)


# -- live verification 2026-09-19: the causal probe is the bounded turn ----


class _RecordingTurnCommand:
    """A non-secret ``profiles.JsonCommand`` double for the identity
    turn: records every (argv, env) it is asked to run and answers a
    scripted result -- a dict, or an exception instance to raise."""

    def __init__(self, result: Any) -> None:
        self._result = result
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        self.calls.append((list(command), dict(env)))
        if isinstance(self._result, BaseException):
            raise self._result
        return dict(self._result)


_TURN_OK = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "RENEWAL_OK",
}
_TURN_NOT_LOGGED_IN = {
    "type": "result",
    "subtype": "success",
    "is_error": True,
    "result": "Not logged in \u00b7 Please run /login",
}


def test_prompt_turn_identity_runs_the_exact_bounded_turn_under_the_scrubbed_env(
    tmp_path: Path,
) -> None:
    """The identity probe contract, exactly as the live verification
    demonstrated it: argv is the one bounded ``claude -p`` turn (a list
    exec'd directly -- never a shell string, so the seat shell's
    ``claude`` function cannot rewrite the config dir); the environment
    is the launch environment with EVERY ``CLAUDE*`` variable and every
    provider-route key removed and ``CLAUDE_CONFIG_DIR`` set to exactly
    the probed directory (the ONE config-dir source), everything else
    kept -- never ``env -i``."""

    from hermes_orchestrator.profiles import (
        PROBE_FAILED_KIND_PROCESS,
        ProbeFailed,
        ProbeTimedOut,
    )

    config_dir = tmp_path / "probed"
    launch_env = {
        "HOME": "/Users/operator",
        "PATH": "/Users/operator/.local/bin:/usr/bin",
        "TERM": "xterm-256color",
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_PID": "4242",
        "CLAUDE_EFFORT": "high",
        "ANTHROPIC_API_KEY": "FAKE-never-forwarded",
        "AWS_ACCESS_KEY_ID": "FAKE-never-forwarded",
    }
    expected_env = {
        "HOME": "/Users/operator",
        "PATH": "/Users/operator/.local/bin:/usr/bin",
        "TERM": "xterm-256color",
        "CLAUDE_CONFIG_DIR": str(config_dir),
    }
    assert identity_turn_environment(launch_env) == expected_env
    with pytest.raises(ValueError):
        identity_turn_environment({"HOME": "/Users/operator"})

    command = _RecordingTurnCommand(_TURN_OK)
    probe = ClaudePromptTurnIdentity(command)
    assert probe.turn(launch_env) == IdentityTurn(logged_in=True)
    assert command.calls == [(list(IDENTITY_TURN_ARGV), expected_env)]
    argv = command.calls[0][0]
    assert argv == [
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
    assert all(isinstance(part, str) for part in argv)
    assert not any(part in argv for part in ("sh", "bash", "zsh", "-c", "-lc"))
    assert ClaudePromptTurnIdentity.command_line() == argv
    assert launch_env["CLAUDECODE"] == "1"  # the caller's environment is untouched

    # Outcomes are classified from the structured fields only; the
    # turn's text never travels with the outcome. The real CLI exits 1
    # for "Not logged in" while printing its JSON result, but
    # ``SubprocessJsonCommand.run_json`` (INFRA-390) already extracts
    # that body itself and returns it exactly as a zero-exit run's
    # would be -- the double representing this case is therefore just
    # this dict; it never raises ``CalledProcessError`` any more (see
    # the real-subprocess tests below for the actual boundary).
    not_logged_in = _RecordingTurnCommand(_TURN_NOT_LOGGED_IN)
    outcome = ClaudePromptTurnIdentity(not_logged_in).turn(launch_env)
    assert outcome == IdentityTurn(logged_in=False, failure="not_logged_in")
    assert "login" not in repr(outcome).lower()
    other_error = {"type": "result", "is_error": True, "result": "rate limited"}
    assert ClaudePromptTurnIdentity(_RecordingTurnCommand(other_error)).turn(
        launch_env
    ) == IdentityTurn(logged_in=None, failure="turn_error")
    # Sol correction c506a423 packet 1: a non-zero exit with no
    # parseable JSON body is exactly what the production runner raises
    # ``ProbeFailed(kind=PROBE_FAILED_KIND_PROCESS)`` for now (never a
    # bare ``CalledProcessError``, which ``turn()`` no longer catches).
    assert ClaudePromptTurnIdentity(
        _RecordingTurnCommand(
            ProbeFailed(
                "exited 2 with no parseable body", kind=PROBE_FAILED_KIND_PROCESS
            )
        )
    ).turn(launch_env) == IdentityTurn(logged_in=None, failure="process_failed")
    assert ClaudePromptTurnIdentity(_RecordingTurnCommand(ProbeTimedOut(60.0))).turn(
        launch_env
    ) == IdentityTurn(logged_in=None, failure="probe_timed_out")
    assert ClaudePromptTurnIdentity(_RecordingTurnCommand(FileNotFoundError())).turn(
        launch_env
    ) == IdentityTurn(logged_in=None, failure="spawn_failed")
    assert ClaudePromptTurnIdentity(_RecordingTurnCommand(ValueError("x"))).turn(
        launch_env
    ) == IdentityTurn(logged_in=None, failure="malformed_output")
    assert ClaudePromptTurnIdentity(_RecordingTurnCommand({"type": "result"})).turn(
        launch_env
    ) == IdentityTurn(logged_in=None, failure="malformed_output")
    for verdict in (
        IdentityTurn(logged_in=False, failure="not_logged_in"),
        IdentityTurn(logged_in=None, failure="turn_error"),
    ):
        assert verdict.completed is False
    assert IdentityTurn(logged_in=True).completed is True


def test_auth_status_identity_is_passive_and_carries_the_turn(tmp_path: Path) -> None:
    """The production ``AccountIdentityPort`` keeps ``claude auth status
    --json`` for the passive reads only (``orgId``/``email``,
    ``configDirectory``, ``loggedIn``) and carries the causal probe as
    its ``turn`` -- through the SAME injected runner (a composition's
    one fake ``claude``), or its own bounded runner by default -- so
    every production composition that names this class also carries the
    ``IdentityTurnPort``."""

    config_dir = tmp_path / "probed"
    launch_env = {"HOME": "/h", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": str(config_dir)}

    class _OneFakeClaude(_RecordingTurnCommand):
        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            self.calls.append((list(command), dict(env)))
            if command[1:] == ["auth", "status", "--json"]:
                return {
                    "loggedIn": True,
                    "orgId": "org-x",
                    "email": "x@example.invalid",
                    "configDirectory": env["CLAUDE_CONFIG_DIR"],
                }
            return dict(_TURN_OK)

    shared = _OneFakeClaude(None)
    identity = ClaudeAuthStatusIdentity(shared)
    assert identity.turn(launch_env) == IdentityTurn(logged_in=True)
    resolved = identity.resolve(launch_env)
    assert resolved is not None and resolved.fingerprint()
    assert [argv for argv, _ in shared.calls] == [
        list(IDENTITY_TURN_ARGV),
        ["claude", "auth", "status", "--json"],
    ]
    # The turn ran under the scrubbed environment; the passive read
    # under the launch environment as before.
    assert shared.calls[0][1] == {"HOME": "/h", "CLAUDE_CONFIG_DIR": str(config_dir)}
    assert shared.calls[1][1] == launch_env

    default = ClaudeAuthStatusIdentity()
    assert isinstance(default._turn, ClaudePromptTurnIdentity)
    explicit = ClaudePromptTurnIdentity(_RecordingTurnCommand(_TURN_OK))
    assert ClaudeAuthStatusIdentity(turn=explicit)._turn is explicit


class _ScriptedTurn:
    """An ``IdentityTurnPort`` double answering a fixed outcome and
    touching nothing -- a turn that errors, times out, or reports the
    directory not logged in."""

    def __init__(self, outcome: IdentityTurn) -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        self.calls.append(profile_env.get("CLAUDE_CONFIG_DIR", ""))
        return self.outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stamp_age", [timedelta(minutes=1), timedelta(hours=1), timedelta(hours=25)]
)
async def test_causal_evidence_comes_from_the_turn_never_from_auth_status(
    tmp_path: Path, database: Database, registry: ProfileRegistry, stamp_age: timedelta
) -> None:
    """``_probe_verified`` runs the bounded turn FIRST, then the passive
    ``auth status`` read, around its two artifact snapshots. A passive
    run alone (a turn port that touches nothing while the identity port
    answers happily) is exactly what the live verification observed for
    ``auth status`` -- an unchanged artifact -- and refuses
    ``account_identity_unverified`` with zero writes. The default
    composition (the identity double's own turn) rewrites the artifact
    and binds.

    INFRA-433: true at EVERY stamp age -- inside the client's 24h window
    too. An untouched artifact goes to the forced re-fetch, whose scratch
    copy the passive-only turn leaves untouched as well, so ``auth
    status`` answering happily never binds."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - stamp_age).timestamp() * 1000)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    identity = StoreBackedIdentity(store, _token_identities())
    passive_only = _ScriptedTurn(IdentityTurn(logged_in=True))
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
            identity_turn=passive_only,
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "was not re-fetched either" in str(excinfo.value)
    # INFRA-434 S1: the one turn runs in the scratch copy, never in a_dir.
    assert len(passive_only.calls) == 1 and _is_refetch_scratch(passive_only.calls[0])
    assert identity.resolve_calls == []  # refused before the passive read
    assert identity.turn_calls == []  # the injected port replaced the double's turn
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []
    assert _non_scratch_writes(store) == []
    _assert_refetch_scratch_gone(database, store)
    store.write_calls.clear()

    verified = await _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    ).verify_alias("canonical", "a")
    assert verified.reason == "first_verification"
    assert verified.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    # INFRA-434 S1: the passive read under the canonical directory, the
    # turn only under the scratch copy.
    assert len(identity.turn_calls) == 1 and _is_refetch_scratch(identity.turn_calls[0])
    assert identity.resolve_calls == [str(a_dir)]  # the refused run never read it
    assert store.write_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "kind", "alias", "reason", "marker"),
    [
        (
            IdentityTurn(logged_in=False, failure="not_logged_in"),
            "canonical",
            "a",
            "grant_revoked",
            "not logged in",
        ),
        (
            IdentityTurn(logged_in=False, failure="not_logged_in"),
            "seat",
            "max-a",
            "account_identity_unverified",
            "not logged in",
        ),
        (
            IdentityTurn(logged_in=None, failure="probe_timed_out"),
            "canonical",
            "a",
            "account_identity_unverified",
            "probe_timed_out",
        ),
        (
            IdentityTurn(logged_in=None, failure="turn_error"),
            "canonical",
            "a",
            "account_identity_unverified",
            "turn_error",
        ),
    ],
)
async def test_a_failed_or_logged_out_turn_refuses_typed_with_zero_writes(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    outcome: IdentityTurn,
    kind: str,
    alias: str,
    reason: str,
    marker: str,
) -> None:
    """A turn that reports the directory not logged in is
    ``grant_revoked`` when the store holds a COMPLETE credential
    (canonical ``a``) and ``account_identity_unverified`` when it does
    not (seat ``max-a`` running an access-only mirror); a turn that
    errors or times out is ``account_identity_unverified``. Every case:
    zero events, zero store writes, the passive read never runs, the
    artifact untouched."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    seat_dir = registry.get("max-a").config_dir
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(seat_dir, CANON_A_UUID)
    store = FakeCredentialStore(
        {
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            seat_dir: _credential(SEAT_C_ON_A_TOKEN, None),
        }
    )
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    artifacts_before = {
        str(d): (d / ".claude.json").read_bytes() for d in (a_dir, seat_dir)
    }
    identity = StoreBackedIdentity(store, _token_identities())
    scripted = _ScriptedTurn(outcome)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
        identity_turn=scripted,
    )
    target = a_dir if kind == "canonical" else seat_dir
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias(kind, alias)

    assert excinfo.value.reason == reason
    assert marker in str(excinfo.value)
    if kind == "canonical":
        # INFRA-434 S1: the turn ran only on the access-only scratch copy.
        assert len(scripted.calls) == 1 and _is_refetch_scratch(scripted.calls[0])
        _assert_refetch_scratch_gone(database, store)
    else:
        assert scripted.calls == [str(target)]
    assert identity.resolve_calls == []
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, kind, alias) == []
    assert store._stores == stores_before
    assert store.write_calls == [] and store.delete_preserved_calls == []
    assert {
        str(d): (d / ".claude.json").read_bytes() for d in (a_dir, seat_dir)
    } == artifacts_before
    # The passive audit still reports the store as it reads (no turn).
    audit = await switch.audit_stores((kind,))
    assert (audit[0].alias, audit[0].status) == (alias, "ok")


def test_account_switch_requires_an_identity_turn_port(
    database: Database, registry: ProfileRegistry
) -> None:
    """Composing a switch with an identity port that has no ``turn``
    and no explicit ``identity_turn`` is a composition error, not a
    production verification that silently fails closed."""

    class _PassiveOnly:
        def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
            return None

    with pytest.raises(TypeError):
        AccountSwitch(
            database,
            events=EventStore(database),
            registry=registry,
            credential_store=FakeCredentialStore({}),
            barrier=FakeBarrier(),
            account_identity=_PassiveOnly(),  # type: ignore[arg-type]
            rotation_queue=remove_cell_from_queue_in,
            base_env={},
        )
    switch = AccountSwitch(
        database,
        events=EventStore(database),
        registry=registry,
        credential_store=FakeCredentialStore({}),
        barrier=FakeBarrier(),
        account_identity=_PassiveOnly(),  # type: ignore[arg-type]
        rotation_queue=remove_cell_from_queue_in,
        base_env={},
        identity_turn=_ScriptedTurn(IdentityTurn(logged_in=True)),
    )
    assert isinstance(switch._identity_turn, _ScriptedTurn)


# --------------------------------------------------------------------------
# Sol correction b1781394 -- packets 1, 2, 6, the typed refusal origin
# (packet 5) and the passive-probe environment (packet 3)
# --------------------------------------------------------------------------

ROTATED_B3_TOKEN = "canonical-b-access-token-FAKE-rotated-3"
ROTATED_B3_REFRESH = "canonical-b-refresh-token-FAKE-rotated-3"
REPLACED_A_REFRESH = "canonical-a-refresh-token-FAKE-replaced-grant"
LOGIN_M2_UUID = "manual-login-second-account-uuid-FAKE"
LOGIN_M2_TOKEN = "manual-login-second-access-token-FAKE"
LOGIN_M2_REFRESH = "manual-login-second-refresh-token-FAKE"
LOGIN_M2_IDENTITY = AccountIdentity(
    org_id="org-manual-2", email="manual-login-2@example.invalid", config_directory=None
)
THIRD_PARTY_B1781394_TOKEN = "third-party-access-token-FAKE-b1781394"
B1781394_FAKE_SECRETS = (
    ROTATED_B3_TOKEN,
    ROTATED_B3_REFRESH,
    REPLACED_A_REFRESH,
    LOGIN_M2_UUID,
    LOGIN_M2_TOKEN,
    LOGIN_M2_REFRESH,
    LOGIN_M2_IDENTITY.email,
    THIRD_PARTY_B1781394_TOKEN,
)


def _assert_no_b1781394_secret_in_journal(database: Database) -> None:
    _assert_no_correction_secret_in_journal(database)
    _assert_no_critique_secret_in_journal(database)
    text = _all_event_text(database)
    for secret in B1781394_FAKE_SECRETS:
        assert secret not in text


def _canonical_a_only(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[AccountRegistry, FakeCredentialStore, StoreBackedIdentity, AccountSwitch]:
    """Canonical ``a`` holding account A's complete credential, never
    bound; canonical ``b`` registered but empty."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    identity = StoreBackedIdentity(store, _token_identities())
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    return accounts, store, identity, switch


# -- packet 1: canonical completeness and grant shape at the boundary ------


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_before", [False, True], ids=["first_bind", "replay"])
@pytest.mark.parametrize("mutation", ["removed", "replaced"])
async def test_verify_account_refuses_a_refresh_grant_changed_between_probe_and_commit(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    bound_before: bool,
    mutation: str,
) -> None:
    """Packet 1: between ``verify_alias``'s post-probe read and its
    final commit-boundary check, canonical ``a``'s refresh token is
    REMOVED (or replaced) while its access token stays exactly the
    same. The access-only version compare would pass; the corrected
    final check requires canonical completeness and compares the grant
    shape (:func:`_grant_version`): ``credential_changed_since_probe``
    (origin ``source``) with zero binding writes -- for a first bind
    and for what would otherwise be a stale ``already_bound`` replay
    reported over an incomplete store."""

    accounts, store, _identity, switch = _canonical_a_only(tmp_path, database, registry)
    a_dir = accounts.config_dir("canonical", "a")
    if bound_before:
        assert (await switch.verify_alias("canonical", "a")).reason == (
            "first_verification"
        )

    def _mutate_grant() -> None:
        current = store.read(a_dir)
        assert current is not None
        if mutation == "removed":
            current.pop("refreshToken")
        else:
            current["refreshToken"] = REPLACED_A_REFRESH
        store._stores[str(a_dir)] = current

    proxy = _LandingBeforeCommit(database, _mutate_grant)
    switch._database = proxy  # type: ignore[assignment]
    bindings_before = _alias_bindings(database, "canonical", "a")
    before = _event_count(database)
    proxy.arm()

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias("canonical", "a")

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert excinfo.value.origin == "source"
    assert proxy.landed == 1
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == bindings_before
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.read(a_dir)["accessToken"] == CANON_A_TOKEN

    # A clean verification describes the store that is actually there.
    if mutation == "removed":
        with pytest.raises(AccountSwitchRefused) as incomplete:
            await switch.verify_alias("canonical", "a")
        assert incomplete.value.reason == "canonical_credential_incomplete"
        assert incomplete.value.origin == "source"
        _assert_no_new_writes(database, event_count_before=before)
    else:
        again = await switch.verify_alias("canonical", "a")
        assert again.reason == (
            "already_bound" if bound_before else "first_verification"
        )
        latest = _alias_bindings(database, "canonical", "a")[-1]
        assert latest["credential_version"] == _credential_version(CANON_A_TOKEN)
        expected_grant = _grant_version(
            _credential(CANON_A_TOKEN, REPLACED_A_REFRESH if bound_before else None)
        )
        if bound_before:
            # The first binding journaled the ORIGINAL grant shape; the
            # replay journals nothing.
            assert latest["credential_grant_version"] == _grant_version(
                _credential(CANON_A_TOKEN, CANON_A_REFRESH)
            )
        else:
            assert latest["credential_grant_version"] == _grant_version(
                _credential(CANON_A_TOKEN, REPLACED_A_REFRESH)
            )
            assert latest["credential_grant_version"] != expected_grant
    assert _grant_version(_credential(CANON_A_TOKEN, CANON_A_REFRESH)) != (
        _grant_version(_credential(CANON_A_TOKEN, REPLACED_A_REFRESH))
    )
    assert _grant_version(_credential(CANON_A_TOKEN, CANON_A_REFRESH)) != (
        _grant_version(_credential(CANON_A_TOKEN, None))
    )
    assert store.write_calls == []
    _assert_no_b1781394_secret_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contract", [None, "a"], ids=["unshared_duplicate", "journaled_sharing_contract"]
)
async def test_verify_account_replay_validates_canonical_uuid_uniqueness(
    tmp_path: Path, database: Database, registry: ProfileRegistry, contract: str | None
) -> None:
    """Packet 1: canonical ``a`` is bound to account A. Canonical
    ``b``'s directory was (wrongly) logged in as A too and a PRE-EXISTING
    binding of ``b`` to A exists (an older runtime's silent duplicate).
    ``verify-account`` for EITHER alias is a replay of an existing
    binding -- and the uniqueness rule now runs before the replay
    return: with no sharing contract it refuses
    ``canonical_uuid_already_bound`` naming the other alias, zero
    writes (on 56d3fea ``already_bound`` was returned silently). Stating
    the contract now journals it (``sharing_contract``), after which
    both replays pass; a contract already journaled on ``b``'s binding
    passes both replays with zero writes."""

    accounts, store, identity, _generation = await _canonical_world(
        tmp_path, database, registry
    )
    b_dir = accounts.config_dir("canonical", "b")
    store._stores[str(b_dir)] = _credential(
        RELOGIN_B_AS_A_TOKEN, RELOGIN_B_AS_A_REFRESH
    )
    identity._by_token[RELOGIN_B_AS_A_TOKEN] = CANON_A_IDENTITY
    _write_login_artifact(b_dir, CANON_A_UUID)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    with database.transaction() as connection:
        switch._journal_alias_binding(
            connection,
            kind="canonical",
            alias="b",
            account_uuid_fingerprint=_identity_fingerprint(CANON_A_UUID),
            account_fingerprint=CANON_A_IDENTITY.fingerprint(),
            reason="first_verification",
            previous_account_uuid_fingerprint=_identity_fingerprint(CANON_B_UUID),
            extra={
                "credential_complete": True,
                "credential_version": _credential_version(RELOGIN_B_AS_A_TOKEN),
                "shared_with": contract,
                "share_reason": "legacy contract" if contract else None,
            },
        )
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    bindings_before = {
        alias: _alias_bindings(database, "canonical", alias) for alias in ("a", "b")
    }
    before = _event_count(database)

    if contract is None:
        for alias, other in (("b", "a"), ("a", "b")):
            with pytest.raises(AccountSwitchRefused) as excinfo:
                await switch.verify_alias("canonical", alias)
            assert excinfo.value.reason == "canonical_uuid_already_bound"
            assert repr(other) in str(excinfo.value)
        _assert_no_new_writes(database, event_count_before=before)
        for alias in ("a", "b"):
            assert _alias_bindings(database, "canonical", alias) == (
                bindings_before[alias]
            )
        assert store._stores == stores_before and store.write_calls == []
        # A contract naming a non-holder is still refused.
        with pytest.raises(AccountSwitchRefused) as wrong:
            await switch.verify_alias(
                "canonical", "b", share_with="max-c", share_reason="not a holder"
            )
        assert wrong.value.reason == "canonical_uuid_already_bound"
        _assert_no_new_writes(database, event_count_before=before)
        # The explicit contract is journaled -- never an implicit pass.
        shared = await switch.verify_alias(
            "canonical", "b", share_with="a", share_reason="two aliases on purpose"
        )
        assert shared.replay is False and shared.reason == "sharing_contract"
        latest = _alias_bindings(database, "canonical", "b")[-1]
        assert latest["reason"] == "sharing_contract"
        assert latest["shared_with"] == "a"
        assert latest["share_reason"] == "two aliases on purpose"
        assert latest["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)
        assert latest["previous_account_uuid_fingerprint"] == _identity_fingerprint(
            CANON_A_UUID
        )
        before = _event_count(database)

    for alias in ("b", "a"):
        again = await switch.verify_alias("canonical", alias)
        assert again.replay is True and again.reason == "already_bound"
        assert again.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    _assert_no_new_writes(database, event_count_before=before)
    assert store._stores == stores_before and store.write_calls == []
    _assert_no_b1781394_secret_in_journal(database)


# -- packet 2: intent / effect / receipt around the external stores ---------


@pytest.mark.asyncio
async def test_competing_login_after_verify_alias_final_check_never_commits_a_stale_binding(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 2: ``verify_alias`` passed its final pre-append store
    check; a competing native login (account B into canonical ``a``'s
    directory) lands right BEFORE the ``account_alias.bound`` row is
    appended. The post-effect read -- after the append, before the
    commit -- finds the drift and rolls the row back:
    ``credential_changed_since_probe``, zero rows, the stale UUID and
    version never committed. A clean verification binds the login that
    actually landed, grant shape included."""

    accounts, store, _identity, switch = _canonical_a_only(tmp_path, database, registry)
    a_dir = accounts.config_dir("canonical", "a")
    landing = _credential(LOGIN_B_TOKEN, LOGIN_B_REFRESH)
    orig_append = switch._events.append
    landed: list[int] = []

    def _login_before_the_append(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_alias.bound" and not landed:
            store._stores[str(a_dir)] = dict(landing)
            _write_login_artifact(a_dir, CANON_B_UUID)
            landed.append(1)
        return orig_append(connection, event_input)

    switch._events.append = _login_before_the_append  # type: ignore[method-assign]
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias("canonical", "a")

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert excinfo.value.origin == "source"
    assert landed == [1]
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []
    assert store.write_calls == [] and store.read(a_dir) == landing

    switch._events.append = orig_append  # type: ignore[method-assign]
    bound = await switch.verify_alias("canonical", "a")
    assert bound.replay is False and bound.reason == "first_verification"
    assert bound.account_uuid_fingerprint == _identity_fingerprint(CANON_B_UUID)
    latest = _alias_bindings(database, "canonical", "a")[-1]
    assert latest["credential_version"] == _credential_version(LOGIN_B_TOKEN)
    assert latest["credential_grant_version"] == _grant_version(landing)
    assert store.write_calls == []
    _assert_no_b1781394_secret_in_journal(database)


@pytest.mark.asyncio
async def test_competing_login_after_supersede_final_check_never_commits_stale_rows(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 2, the manual-login supersede: an adoption intent is
    pending; login B is detected and verified; a SECOND login (M2)
    lands after the supersede's final pre-append check, right before
    its rows. The post-effect read rolls the rows back
    (``credential_changed_since_probe``, origin ``seat``): no supersede
    marker, no rebind, no abandonment, the intent still pending, the
    store untouched. The next resume supersedes with the login that is
    actually there (M2)."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    identity._by_token[LOGIN_M2_TOKEN] = LOGIN_M2_IDENTITY
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    switch_id = await _crash_before_adopt_write(
        switch,
        database,
        store,
        generation=generation,
        destination_alias="a",
        destination_kind="canonical",
        nonce="pending",
    )
    store._stores[str(seat_dir)] = _credential(LOGIN_B_TOKEN, LOGIN_B_REFRESH)
    _write_login_artifact(seat_dir, CANON_B_UUID)
    login_m2 = _credential(LOGIN_M2_TOKEN, LOGIN_M2_REFRESH)
    orig_append = switch._events.append
    landed: list[int] = []

    def _second_login_before_the_rows(connection: Any, event_input: EventInput) -> Any:
        if event_input.event_type == "account_switch.superseded_by_login" and (
            not landed
        ):
            store._stores[str(seat_dir)] = dict(login_m2)
            _write_login_artifact(seat_dir, LOGIN_M2_UUID)
            landed.append(1)
        return orig_append(connection, event_input)

    switch._events.append = _second_login_before_the_rows  # type: ignore[method-assign]
    store.write_calls.clear()
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "credential_changed_since_probe"
    assert excinfo.value.origin == "seat"
    assert excinfo.value.switch_id == switch_id and excinfo.value.terminal is None
    assert landed == [1]
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.restore_calls == []
    assert store.read(seat_dir) == login_m2
    assert _switch_event_types(database, switch_id)[-1] == (
        "account_switch.store_adopt_intended"
    )
    assert _alias_bindings(database, "seat", "max-a") == []
    assert open_switch_for_cell(database, "cell-demo") == switch_id

    switch._events.append = orig_append  # type: ignore[method-assign]
    with pytest.raises(AccountSwitchRefused) as superseded:
        await switch.resume(switch_id)
    assert superseded.value.reason == "seat_store_changed_by_login"
    assert superseded.value.origin == "seat"
    assert superseded.value.terminal == "abandoned"
    row = _payloads(database, switch_id, "account_switch.superseded_by_login")[-1]
    assert row["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M2_UUID)
    assert row["live_credential_version"] == _credential_version(LOGIN_M2_TOKEN)
    binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert binding["reason"] == "manual_login"
    assert binding["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M2_UUID)
    assert store.read(seat_dir) == login_m2 and store.write_calls == []
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_no_b1781394_secret_in_journal(database)


def _land_after_the_write(
    store: FakeCredentialStore,
    seat_config: Path,
    landing: Mapping[str, Any],
    uuid: str | None,
) -> None:
    """A competing write landing on the seat store AFTER this step's
    ``write_access_only`` and BEFORE its receipt -- a manual login
    (``uuid`` given: artifact rewritten too) or a third-party access-only
    write. Fires once."""

    original = store.write_access_only
    fired: list[int] = []

    def _write(config_dir: Path, credential: Mapping[str, Any]) -> None:
        original(config_dir, credential)
        if str(config_dir) == str(seat_config) and not fired:
            store._stores[str(seat_config)] = dict(landing)
            if uuid is not None:
                _write_login_artifact(seat_config, uuid)
            fired.append(1)

    store.write_access_only = _write  # type: ignore[method-assign]


def _third_party_b1781394() -> dict[str, Any]:
    return {
        "accessToken": THIRD_PARTY_B1781394_TOKEN,
        "expiresAt": int((NOW + timedelta(hours=6)).timestamp() * 1000),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("landing", ["login", "third_party"])
async def test_adoption_write_overtaken_before_its_receipt_never_journals_a_stale_receipt(  # noqa: E501
    database: Database, registry: ProfileRegistry, landing: str
) -> None:
    """Packet 2, the adoption write: the mirror write LANDS and a
    competing write lands on top of it before ``store_adopted`` is
    journaled. The post-effect read-back finds it: a manual login
    supersedes the intent (``seat_store_changed_by_login``, context
    ``adopt_write_receipt``, no ``store_adopted``); a third-party
    access-only write refuses ``seat_store_changed`` with NO receipt --
    the intent stays pending and resume reconciles the live store
    (still neither version: refused again, zero writes). A receipt is
    never journaled for a version that is not in the store."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    if landing == "login":
        landed = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
        _land_after_the_write(store, seat_config, landed, LOGIN_M_UUID)
    else:
        landed = _third_party_b1781394()
        _land_after_the_write(store, seat_config, landed, None)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert [cred["accessToken"] for _, cred in store.write_calls] == [DEST_TOKEN]
    assert store.read(seat_config) == landed
    assert store._preserved == {SEAT_IDENTITY.fingerprint(): _seat_credential()}
    types = _switch_event_types(database, switch_id)
    assert "account_switch.store_adopted" not in types
    if landing == "login":
        assert excinfo.value.reason == "seat_store_changed_by_login"
        assert excinfo.value.origin == "seat"
        assert excinfo.value.terminal == "abandoned"
        assert types == [
            "account_switch.begun",
            "account_switch.destination_verified",
            "account_switch.store_adopt_intended",
            "account_switch.superseded_by_login",
            "account_switch.abandoned",
        ]
        superseded = _payloads(
            database, switch_id, "account_switch.superseded_by_login"
        )[-1]
        assert superseded["context"] == "adopt_write_receipt"
        assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(
            LOGIN_M_UUID
        )
        assert _alias_bindings(database, "seat", "max-a")[-1]["reason"] == (
            "manual_login"
        )
        assert open_switch_for_cell(database, "cell-demo") is None
    else:
        assert excinfo.value.reason == "seat_store_changed"
        assert excinfo.value.origin == "seat"
        assert excinfo.value.terminal is None
        assert types[-1] == "account_switch.store_adopt_intended"
        assert open_switch_for_cell(database, "cell-demo") == switch_id
        before = _event_count(database)
        with pytest.raises(AccountSwitchRefused) as again:
            await switch.resume(switch_id)
        # The live store is neither the intent's ``before`` nor its
        # ``after``: the redo's own seat proof refuses (zero writes).
        assert again.value.reason == "source_account_changed"
        assert again.value.origin == "seat"
        _assert_no_new_writes(database, event_count_before=before)
        assert [cred["accessToken"] for _, cred in store.write_calls] == [DEST_TOKEN]
        assert store.restore_calls == []
        assert open_switch_for_cell(database, "cell-demo") == switch_id
    _assert_no_b1781394_secret_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("landing", ["login", "third_party"])
async def test_refresh_write_overtaken_before_its_receipt_never_journals_a_stale_receipt(  # noqa: E501
    database: Database, registry: ProfileRegistry, landing: str
) -> None:
    """Packet 2, the mirror refresh: same boundary as the adoption write
    -- the refresh write lands, a competing write lands on top before
    ``mirror_refreshed``. A login supersedes (``terminal="completed"``:
    a completed switch is never abandoned; context
    ``refresh_mirror_write_receipt``); a third-party write leaves the
    intent pending with no receipt, and the next refresh's live-store
    reconciliation refuses ``seat_store_changed`` with zero writes."""

    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    switch_id = await _completed_switch(database, registry, store)
    store._stores[str(destination_config)] = _rotated_destination_credential()
    writes = list(store.write_calls)
    if landing == "login":
        landed = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
        _land_after_the_write(store, seat_config, landed, LOGIN_M_UUID)
    else:
        landed = _third_party_b1781394()
        _land_after_the_write(store, seat_config, landed, None)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.refresh_mirror(switch_id)

    assert [cred["accessToken"] for _, cred in store.write_calls[len(writes):]] == [
        _ROTATED_DEST_TOKEN
    ]
    assert store.read(seat_config) == landed
    types = _switch_event_types(database, switch_id)
    assert "account_switch.mirror_refreshed" not in types
    assert excinfo.value.origin == "seat"
    if landing == "login":
        assert excinfo.value.reason == "seat_store_changed_by_login"
        assert excinfo.value.terminal == "completed"
        assert types[-3:] == [
            "account_switch.completed",
            "account_switch.mirror_refresh_intended",
            "account_switch.superseded_by_login",
        ]
        superseded = _payloads(
            database, switch_id, "account_switch.superseded_by_login"
        )[-1]
        assert superseded["context"] == "refresh_mirror_write_receipt"
        assert _alias_bindings(database, "seat", "max-a")[-1]["reason"] == (
            "manual_login"
        )
    else:
        assert excinfo.value.reason == "seat_store_changed"
        assert types[-1] == "account_switch.mirror_refresh_intended"
        before = _event_count(database)
        writes_after = list(store.write_calls)
        with pytest.raises(AccountSwitchRefused) as again:
            await switch.refresh_mirror(switch_id)
        assert again.value.reason == "seat_store_changed"
        _assert_no_new_writes(database, event_count_before=before)
        assert store.write_calls == writes_after
    _assert_no_b1781394_secret_in_journal(database)


def test_unrelated_database_writer_is_not_held_behind_a_bounded_native_turn(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 2: the refresh's write-step destination re-proof is a
    bounded native turn. It is paused (thread, own connection) and,
    meanwhile, an UNRELATED writer on a second connection with a short
    busy timeout commits an event -- it must not wait behind the turn
    (on 56d3fea that turn ran inside the ``BEGIN IMMEDIATE`` transaction
    and the writer raised ``database is locked``). The refresh then
    completes under its short CAS-guarded transaction; the unrelated
    event precedes its receipt in the journal."""

    import sqlite3

    db_path = tmp_path / "state.db"
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    seed = Database.open(db_path)
    try:
        switch_id = asyncio.run(_completed_switch(seed, registry, store))
    finally:
        seed.close()
    store._stores[str(destination_config)] = _rotated_destination_credential()
    paused = threading.Event()
    release = threading.Event()
    outcomes: dict[str, Any] = {}

    class _PausingTurn(FakeAccountIdentity):
        destination_turns = 0

        def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
            if profile_env.get("CLAUDE_CONFIG_DIR", "") == str(destination_config):
                self.destination_turns += 1
                if self.destination_turns == 2:  # the write step's own re-proof
                    paused.set()
                    assert release.wait(timeout=30)
            return super().turn(profile_env)

    def _refresher() -> None:
        database = Database.open(db_path)
        try:
            switch = _make_switch(
                database,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                account_identity=_PausingTurn(
                    {
                        str(registry.get(alias).config_dir): identity
                        for alias, identity in _ALIAS_IDENTITY.items()
                    }
                ),
                adoption_poll_deadline_seconds=60.0,
            )
            try:
                outcomes["refresh"] = asyncio.run(switch.refresh_mirror(switch_id))
            except AccountSwitchRefused as error:
                outcomes["refresh"] = error.reason
        finally:
            database.close()

    refresher = threading.Thread(target=_refresher)
    refresher.start()
    assert paused.wait(timeout=30)

    writer = Database.open(db_path, busy_timeout_ms=500)
    try:
        try:
            with writer.transaction() as connection:
                unrelated = EventStore(writer).append(
                    connection,
                    EventInput(
                        event_type="unrelated.write",
                        aggregate_type="unrelated",
                        aggregate_id="writer",
                        payload={"during": "native turn"},
                    ),
                )
        except sqlite3.OperationalError as error:  # pragma: no cover - the defect
            release.set()
            refresher.join(timeout=60)
            raise AssertionError(
                "an unrelated writer waited behind the native turn"
            ) from error
        assert refresher.is_alive()  # still paused inside its turn
        release.set()
        refresher.join(timeout=60)
        assert not refresher.is_alive()

        refresh = outcomes["refresh"]
        assert isinstance(refresh, AccountSwitchOutcome), refresh
        assert refresh.phase == "mirror_refreshed" and refresh.replay is False
        receipt_sequence = int(
            writer.scalar(
                "SELECT max(sequence) FROM events WHERE aggregate_id = ? "
                "AND event_type = 'account_switch.mirror_refreshed'",
                (switch_id,),
            )
        )
        assert unrelated.sequence < receipt_sequence
        assert store.read(seat_config)["accessToken"] == _ROTATED_DEST_TOKEN
        _assert_no_secret_in_journal(writer)
    finally:
        writer.close()


# -- packet 6: exact rollback restore versions -------------------------------


async def _crash_canonical_rollback_after_an_advanced_restore(
    database: Database,
    registry: ProfileRegistry,
    *,
    accounts: AccountRegistry,
    store: FakeCredentialStore,
    identity: StoreBackedIdentity,
    generation: int,
) -> tuple[AccountSwitchOutcome, str]:
    """Seat ``max-a`` mirrors canonical ``b`` (v1) through the OWNER; ``b``
    renews to v2; a switch to ``a`` fails at the barrier and its rollback
    intent records v2; ``b`` renews AGAIN (v3) right after the intent
    commits; the rollback advances its restore version to v3, the seat
    write of v3 LANDS and the process dies before ``rolled_back``.
    Returns ``(owner, rolled_back_switch_id)``."""

    first = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="a",
        nonce="one",
    )
    owner = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="b",
        nonce="two",
    )
    assert first.phase == "completed" and owner.phase == "completed"
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B_TOKEN,
        refresh=ROTATED_B_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_failing_barrier(),
        account_identity=identity,
        accounts=accounts,
        nonce="three",
    )
    orig_append = switch._events.append

    def _rotate_after_the_intent_then_crash(
        connection: Any, event_input: EventInput
    ) -> Any:
        if event_input.event_type == "account_switch.rolled_back":
            raise _SimulatedCrash("killed after the advanced re-mirror landed")
        record = orig_append(connection, event_input)
        if event_input.event_type == "account_switch.rollback_intended":
            # The canonical store renews between the intent and the write.
            _rotate_canonical(
                store,
                identity,
                accounts,
                "b",
                token=ROTATED_B2_TOKEN,
                refresh=ROTATED_B2_REFRESH,
                resolves_to=CANON_B_IDENTITY,
            )
        return record

    switch._events.append = _rotate_after_the_intent_then_crash  # type: ignore[method-assign]
    try:
        with pytest.raises(_SimulatedCrash):
            await switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="a",
                destination_kind="canonical",
            )
    finally:
        switch._events.append = orig_append  # type: ignore[method-assign]
    rolled_back = open_switch_for_cell(database, "cell-demo")
    assert rolled_back is not None
    types = _switch_event_types(database, rolled_back)
    assert types[-3:] == [
        "account_switch.store_adopted",
        "account_switch.rollback_intended",
        "account_switch.rollback_restore_advanced",
    ]
    return owner, rolled_back


@pytest.mark.asyncio
async def test_canonical_rollback_advances_its_restore_version_before_the_write_and_replays_it(  # noqa: E501
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 6: the rollback intent records v2; ``b`` rotates to v3
    before the seat write; BEFORE writing, the rollback journals
    ``rollback_restore_advanced`` (v3, its expiry, the intent it
    advances); the write of v3 lands; the process dies before the
    receipt; ``b`` rotates again (v4). The replay recognizes the
    intermediate v3 as the landed restore (zero writes):
    ``rolled_back`` names v3 (``landed_from_intent_receipt``, the
    advance's event id), ``mirror_restored`` on the owner records v3
    with the advance's expiry, and the owner's ``refresh_mirror``
    advances the mirror from v3 to v4. On 56d3fea the replay accepted
    only v2 (the intent), v1 (the mirror) or v4 (current) and refused
    ``seat_store_changed`` forever."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    b_dir = accounts.config_dir("canonical", "b")
    owner, rolled_back = await _crash_canonical_rollback_after_an_advanced_restore(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
    )
    v1 = _credential_version(CANON_B_TOKEN)
    v2 = _credential_version(ROTATED_B_TOKEN)
    v3 = _credential_version(ROTATED_B2_TOKEN)
    v4 = _credential_version(ROTATED_B3_TOKEN)
    intent = _payloads(database, rolled_back, "account_switch.rollback_intended")[-1]
    intent_id = _event_ids(database, rolled_back, "account_switch.rollback_intended")[
        -1
    ]
    assert intent["restore_credential_version"] == v2
    advances = _payloads(
        database, rolled_back, "account_switch.rollback_restore_advanced"
    )
    advance_id = _event_ids(
        database, rolled_back, "account_switch.rollback_restore_advanced"
    )[-1]
    landed_expiry = datetime.fromtimestamp(
        store.read(b_dir)["expiresAt"] / 1000.0, tz=UTC
    ).isoformat()
    assert advances == [
        {
            "seat_alias": "max-a",
            "destination_alias": "a",
            "account_key": intent["account_key"],
            "restore_source": "canonical:b",
            # Critique of 6c3a5d3d, F4: the rollback re-mirrors from a
            # DIRECTORY, resolved once when the intent was journaled --
            # a canonical account's here, a stored login's for rule 3b,
            # which is not the same directory under
            # ``stored_logins: profiles``.
            "restore_source_dir": str(b_dir),
            "rollback_intent_event_id": intent_id,
            "previous_restore_credential_version": v2,
            "restore_credential_version": v3,
            "restore_expires_at": landed_expiry,
            "mirror_owner_switch_id": owner.switch_id,
        }
    ]
    # The advanced restore LANDED: the seat holds exactly v3.
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B2_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    writes_after_crash = list(store.write_calls)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B3_TOKEN,
        refresh=ROTATED_B3_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    canonical_before = _canonical_stores(store, accounts)
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )

    replay = await switch.abandon(rolled_back, by="operator", reason="crashed rollback")

    assert replay.phase == "abandoned" and replay.replay is False
    receipts = _payloads(database, rolled_back, "account_switch.rolled_back")
    assert len(receipts) == 1
    assert receipts[0]["restore_source"] == "canonical:b"
    assert receipts[0]["restored_credential_version"] == v3
    assert receipts[0]["already_restored"] is True
    assert receipts[0]["landed_from_intent_receipt"] is True
    assert receipts[0]["restore_advanced_event_id"] == advance_id
    assert store._stores == stores_before  # zero writes on the replay
    assert store.write_calls == writes_after_crash and store.restore_calls == []
    restored = _payloads(database, owner.switch_id, "account_switch.mirror_restored")
    assert restored == [
        {
            "seat_alias": "max-a",
            "destination_alias": "b",
            "destination_kind": "canonical",
            "before_credential_version": v1,
            "destination_credential_version": v3,
            "destination_expires_at": landed_expiry,
            "rolled_back_switch_id": rolled_back,
            "rollback_intent_event_id": intent_id,
            "supersedes_intent_event_id": None,
        }
    ]
    assert _switch_event_types(database, rolled_back)[-4:] == [
        "account_switch.rollback_intended",
        "account_switch.rollback_restore_advanced",
        "account_switch.rolled_back",
        "account_switch.abandoned",
    ]
    assert open_switch_for_cell(database, "cell-demo") is None

    # The owner's renewal advances the mirror FROM the advanced version.
    refreshed = await switch.refresh_mirror(owner.switch_id)
    assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
    receipt = _payloads(database, owner.switch_id, "account_switch.mirror_refreshed")[
        -1
    ]
    assert receipt["before_credential_version"] == v3
    assert receipt["destination_credential_version"] == v4
    assert store.read(seat_dir) == {
        "accessToken": ROTATED_B3_TOKEN,
        "expiresAt": store.read(b_dir)["expiresAt"],
    }
    assert _canonical_stores(store, accounts) == canonical_before
    assert [
        cred["accessToken"] for _, cred in store.write_calls[len(writes_after_crash):]
    ] == [ROTATED_B3_TOKEN]
    before = _event_count(database)
    again = await switch.resume(rolled_back)
    assert again.phase == "abandoned" and again.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_b1781394_secret_in_journal(database)


def test_advanced_restore_replay_racing_the_owner_refresh_revision_cas_converges(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Packet 6, concurrent with the owner's ``refresh_mirror`` (thread,
    own connection): the owner's refresh passed its seat check (the
    seat still holds v1, the owner's mirror state) and is paused inside
    its pre-intent identity probe of ``b`` (renewed to v2). Meanwhile
    the advanced-restore sequence runs to its crash (intent v2, advance
    v3, write v3 lands), ``b`` renews to v4 and the replay converges
    from the advance (``mirror_restored`` v3 on the owner). The paused
    refresh is released: its revision CAS on the owner loses
    (``stale_phase``, zero writes, no intent); a fresh refresh then
    mirrors v4 from v3 under its own intent/receipt protocol."""

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        accounts, store, identity, generation = asyncio.run(
            _canonical_world(tmp_path, seed, registry)
        )
        first = asyncio.run(
            _switch_to_canonical(
                seed,
                registry,
                accounts=accounts,
                store=store,
                identity=identity,
                generation=generation,
                destination="a",
                nonce="one",
            )
        )
        owner = asyncio.run(
            _switch_to_canonical(
                seed,
                registry,
                accounts=accounts,
                store=store,
                identity=identity,
                generation=generation,
                destination="b",
                nonce="two",
            )
        )
        assert first.phase == "completed" and owner.phase == "completed"
    finally:
        seed.close()
    seat_dir = registry.get("max-a").config_dir
    b_dir = accounts.config_dir("canonical", "b")
    v1 = _credential_version(CANON_B_TOKEN)
    v2 = _credential_version(ROTATED_B_TOKEN)
    v3 = _credential_version(ROTATED_B2_TOKEN)
    v4 = _credential_version(ROTATED_B3_TOKEN)
    assert store.read(seat_dir)["accessToken"] == CANON_B_TOKEN
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B_TOKEN,
        refresh=ROTATED_B_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    paused = threading.Event()
    release = threading.Event()
    outcomes: dict[str, Any] = {}

    class _PausingProbe(StoreBackedIdentity):
        def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
            if profile_env.get("CLAUDE_CONFIG_DIR", "") == str(b_dir) and (
                not paused.is_set()
            ):
                paused.set()
                assert release.wait(timeout=30)
            return super().resolve(profile_env)

    def _refresher() -> None:
        database = Database.open(db_path)
        try:
            probe = _PausingProbe(store, identity._by_token)
            # The native client resolves whatever token the store holds
            # at the time: later rotations must be visible to it.
            probe._by_token = identity._by_token
            switch = _make_switch(
                database,
                registry,
                credential_store=store,
                barrier=FakeBarrier(),
                account_identity=probe,
                accounts=accounts,
                adoption_poll_deadline_seconds=60.0,
            )
            try:
                outcomes["refresh"] = asyncio.run(
                    switch.refresh_mirror(owner.switch_id)
                )
            except AccountSwitchRefused as error:
                outcomes["refresh"] = error.reason
        finally:
            database.close()

    refresher = threading.Thread(target=_refresher)
    refresher.start()
    assert paused.wait(timeout=30)

    database = Database.open(db_path)
    try:
        # The rollback intent records v2 (b's current version); b renews
        # to v3 right after the intent; the advance journals v3; the
        # write of v3 lands; the process dies before the receipt.
        crash = _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=_failing_barrier(),
            account_identity=identity,
            accounts=accounts,
            nonce="three",
        )
        orig_append = crash._events.append

        def _rotate_after_the_intent_then_crash(
            connection: Any, event_input: EventInput
        ) -> Any:
            if event_input.event_type == "account_switch.rolled_back":
                raise _SimulatedCrash("killed after the advanced re-mirror landed")
            record = orig_append(connection, event_input)
            if event_input.event_type == "account_switch.rollback_intended":
                _rotate_canonical(
                    store,
                    identity,
                    accounts,
                    "b",
                    token=ROTATED_B2_TOKEN,
                    refresh=ROTATED_B2_REFRESH,
                    resolves_to=CANON_B_IDENTITY,
                )
            return record

        crash._events.append = _rotate_after_the_intent_then_crash  # type: ignore[method-assign]
        with pytest.raises(_SimulatedCrash):
            asyncio.run(
                crash.execute(
                    cell_id="cell-demo",
                    session_id=SESSION_ID,
                    worker_generation=generation,
                    source_alias="max-a",
                    destination_alias="a",
                    destination_kind="canonical",
                )
            )
        crash._events.append = orig_append  # type: ignore[method-assign]
        rolled_back = open_switch_for_cell(database, "cell-demo")
        assert rolled_back is not None
        assert store.read(seat_dir)["accessToken"] == ROTATED_B2_TOKEN
        _rotate_canonical(
            store,
            identity,
            accounts,
            "b",
            token=ROTATED_B3_TOKEN,
            refresh=ROTATED_B3_REFRESH,
            resolves_to=CANON_B_IDENTITY,
        )
        writes = list(store.write_calls)
        replayer = _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        )
        outcomes["replay"] = asyncio.run(
            replayer.abandon(rolled_back, by="operator", reason="crashed rollback")
        )
        release.set()
        refresher.join(timeout=60)
        assert not refresher.is_alive()

        assert outcomes["replay"].phase == "abandoned"
        assert outcomes["refresh"] == "stale_phase"
        receipts = _payloads(database, rolled_back, "account_switch.rolled_back")
        assert [r["restored_credential_version"] for r in receipts] == [v3]
        assert receipts[0]["landed_from_intent_receipt"] is True
        restored = _payloads(
            database, owner.switch_id, "account_switch.mirror_restored"
        )
        assert [
            (r["before_credential_version"], r["destination_credential_version"])
            for r in restored
        ] == [(v1, v3)]
        assert (
            _payloads(
                database, owner.switch_id, "account_switch.mirror_refresh_intended"
            )
            == []
        )
        assert store.write_calls == writes  # the losing refresh wrote nothing

        # A fresh refresh mirrors v4 from the advanced v3.
        refreshed = asyncio.run(replayer.refresh_mirror(owner.switch_id))
        assert refreshed.phase == "mirror_refreshed" and refreshed.replay is False
        intents = _payloads(
            database, owner.switch_id, "account_switch.mirror_refresh_intended"
        )
        assert _intent_versions(intents) == [(v3, v4)]
        refresh_receipts = _payloads(
            database, owner.switch_id, "account_switch.mirror_refreshed"
        )
        assert [
            (
                r["before_credential_version"],
                r["destination_credential_version"],
                r["reconciled"],
            )
            for r in refresh_receipts
        ] == [(v3, v4, False)]
        assert [cred["accessToken"] for _, cred in store.write_calls[len(writes):]] == [
            ROTATED_B3_TOKEN
        ]
        assert store.read(seat_dir) == {
            "accessToken": ROTATED_B3_TOKEN,
            "expiresAt": store.read(b_dir)["expiresAt"],
        }
        assert v2 not in [r["destination_credential_version"] for r in refresh_receipts]
        assert open_switch_for_cell(database, "cell-demo") is None
        _assert_no_b1781394_secret_in_journal(database)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_manual_login_after_a_crashed_advanced_restore_is_never_overwritten(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 6: after the crashed ADVANCED restore (v3 landed), a manual
    login (M) lands on the seat and ``b`` renews to v4. The replay finds
    a COMPLETE credential that is neither the advanced version, the
    intent's, the current canonical one nor the mirror: the login is
    honoured (``superseded_by_login``, seat rebound to M, the switch
    abandoned) and the store is never written -- not by the replay,
    not by the owner's renewal. No ``rolled_back`` row is fabricated."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    owner, rolled_back = await _crash_canonical_rollback_after_an_advanced_restore(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
    )
    login = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    store._stores[str(seat_dir)] = dict(login)
    _write_login_artifact(seat_dir, LOGIN_M_UUID)
    _rotate_canonical(
        store,
        identity,
        accounts,
        "b",
        token=ROTATED_B3_TOKEN,
        refresh=ROTATED_B3_REFRESH,
        resolves_to=CANON_B_IDENTITY,
    )
    writes = list(store.write_calls)
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(rolled_back)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.origin == "seat"
    assert excinfo.value.terminal == "abandoned"
    assert store._stores == stores_before
    assert store.write_calls == writes and store.restore_calls == []
    types = _switch_event_types(database, rolled_back)
    assert "account_switch.rolled_back" not in types
    assert types[-4:] == [
        "account_switch.rollback_intended",
        "account_switch.rollback_restore_advanced",
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    superseded = _payloads(database, rolled_back, "account_switch.superseded_by_login")[
        -1
    ]
    assert superseded["context"] == "rollback"
    assert superseded["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)
    assert _alias_bindings(database, "seat", "max-a")[-1]["reason"] == "manual_login"
    assert _payloads(database, owner.switch_id, "account_switch.mirror_restored") == []
    assert open_switch_for_cell(database, "cell-demo") is None

    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as owner_refresh:
        await switch.refresh_mirror(owner.switch_id)
    assert owner_refresh.value.reason == "seat_store_changed_by_login"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == writes and store.read(seat_dir) == login
    again = await switch.abandon(rolled_back, by="operator", reason="again")
    assert again.phase == "abandoned" and again.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    _assert_no_b1781394_secret_in_journal(database)


# -- packet 5 (typed origin half): the structured refusal origin -----------


@pytest.mark.asyncio
async def test_refusal_origin_is_structured_and_survives_serialization(
    tmp_path: Path, database: Database, registry: ProfileRegistry, capsys: Any
) -> None:
    """Packet 5: ``AccountSwitchRefused.origin`` is one of
    ``REFUSAL_ORIGINS`` (``seat`` / ``destination`` / ``source``), set at
    every ``grant_revoked`` raise site from the store role -- the
    full-credential-source probe raises with origin ``source`` although
    its wording begins "the full-credential source" -- carried through
    ``as_payload``/``from_payload`` and the CLI receipt with the
    human-readable detail unchanged. Seat-scoped reasons default to
    ``seat``; an unknown origin is a programming error."""

    from hermes_orchestrator.account_switch import REFUSAL_ORIGINS, _new_deadline

    assert REFUSAL_ORIGINS == ("seat", "destination", "source")
    refused = AccountSwitchRefused(
        "grant_revoked",
        "the full-credential source's store (seat 'max-b') holds a complete "
        "credential but a fresh native probe reports it logged out",
        switch_id="switch-1",
        origin="source",
    )
    payload = refused.as_payload()
    assert payload == {
        "reason": "grant_revoked",
        "detail": str(refused),
        "switch_id": "switch-1",
        "terminal": None,
        "origin": "source",
    }
    assert json.loads(json.dumps(payload)) == payload
    replayed = AccountSwitchRefused.from_payload(json.loads(json.dumps(payload)))
    assert replayed.reason == "grant_revoked" and replayed.origin == "source"
    assert str(replayed) == str(refused) and replayed.switch_id == "switch-1"
    assert AccountSwitchRefused.from_payload({"reason": "grant_revoked"}).origin is None
    assert AccountSwitchRefused("seat_store_changed", "x").origin == "seat"
    assert AccountSwitchRefused("seat_store_changed_by_login", "x").origin == "seat"
    assert AccountSwitchRefused("stale_phase", "x").origin is None
    with pytest.raises(ValueError):
        AccountSwitchRefused("grant_revoked", "x", origin="keychain")

    # The raise sites: the passive probe and the bounded turn, per role.
    accounts, store, identity, _generation = await _canonical_world(
        tmp_path, database, registry
    )
    logged_out = AccountIdentity(
        org_id="org-seat",
        email="seat-account@example.invalid",
        config_directory=None,
        logged_in=False,
    )
    identity._by_token[SEAT_TOKEN] = logged_out
    identity._by_token[CANON_A_TOKEN] = AccountIdentity(
        org_id="org-a",
        email="a@example.invalid",
        config_directory=None,
        logged_in=False,
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    budget = _new_deadline(60.0, lambda: 0.0)
    for role, origin in (
        ("full-credential source", "source"),
        ("seat", "seat"),
        ("destination", "destination"),
    ):
        with pytest.raises(AccountSwitchRefused) as probe:
            await switch._probe_account("max-a", budget=budget, role=role)
        assert probe.value.reason == "grant_revoked" and probe.value.origin == origin
        assert str(probe.value).startswith(f"the {role}'s store")
        with pytest.raises(AccountSwitchRefused) as turn:
            await switch._probe_verified(
                "seat", "max-a", budget=budget, role=role, require=True
            )
        assert turn.value.reason == "grant_revoked" and turn.value.origin == origin
    with pytest.raises(AccountSwitchRefused) as canonical:
        await switch._probe_verified(
            "canonical", "a", budget=budget, role="canonical", require=True
        )
    assert canonical.value.reason == "grant_revoked"
    assert canonical.value.origin == "source"
    assert store.write_calls == []

    # ``verify-account`` on a revoked canonical store: origin ``source``,
    # through the CLI receipt.
    a_dir = accounts.config_dir("canonical", "a")
    store._stores[str(a_dir)] = {"accessToken": "", "refreshToken": ""}

    def _cli_switch(on: Database) -> AccountSwitch:
        return _make_switch(
            on,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        )

    exit_code = await _run_cli(
        tmp_path, ["verify-account", "--kind", "canonical", "--alias", "a"], _cli_switch
    )
    assert exit_code == 1
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["ok"] is False and receipt["reason"] == "grant_revoked"
    assert receipt["origin"] == "source"
    assert "canonical 'a'" in receipt["detail"]
    with pytest.raises(AccountSwitchRefused) as seat_store:
        await switch.verify_alias("seat", "max-a")
    assert seat_store.value.origin == "seat"
    assert store.write_calls == []
    _assert_no_b1781394_secret_in_journal(database)


# -- packet 3 (environment item): passive probes under the scrubbed env ----


@pytest.mark.asyncio
async def test_passive_identity_probes_run_under_the_scrubbed_environment(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3: a daemon started from a Claude session inherits
    ``CLAUDECODE``/``CLAUDE_CODE_*``/``CLAUDE_PID`` and provider-route
    keys. Every native identity command -- the bounded turn AND the
    passive ``auth status`` reads of ``_probe_account`` and
    ``audit-stores`` -- receives the documented environment: the
    inherited one minus every ``CLAUDE*`` and route-scrub key, plus
    ``CLAUDE_CONFIG_DIR`` = exactly the probed directory. Never the raw
    launch environment."""

    accounts, store, identity, _generation = await _canonical_world(
        tmp_path, database, registry
    )

    class _RecordingEnv(StoreBackedIdentity):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.turn_envs: list[dict[str, str]] = []
            self.resolve_envs: list[dict[str, str]] = []

        def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
            self.turn_envs.append(dict(profile_env))
            return super().turn(profile_env)

        def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
            self.resolve_envs.append(dict(profile_env))
            return super().resolve(profile_env)

    recording = _RecordingEnv(store, identity._by_token)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=recording,
        accounts=accounts,
    )
    inherited = {
        "HOME": "/Users/operator",
        "PATH": "/Users/operator/.local/bin:/usr/bin",
        "TERM": "xterm-256color",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SSE_PORT": "12345",
        "CLAUDE_PID": "4242",
        "CLAUDE_EFFORT": "high",
        "CLAUDE_CONFIG_DIR": "/Users/operator/.claude-max-z",
        "ANTHROPIC_API_KEY": "FAKE-never-forwarded",
        "AWS_ACCESS_KEY_ID": "FAKE-never-forwarded",
    }
    switch._base_env = dict(inherited)
    from hermes_orchestrator.account_switch import _new_deadline

    verified = await switch.verify_alias("canonical", "a")
    assert verified.replay is True
    audits = await switch.audit_stores()
    assert {a.status for a in audits} == {"ok", "unreadable"}  # max-b has no store
    await switch._probe_account(
        "max-c", budget=_new_deadline(60.0, lambda: 0.0), role="seat"
    )

    recorded = recording.turn_envs + recording.resolve_envs
    assert len(recording.turn_envs) == 1 and len(recording.resolve_envs) >= 3
    probed_dirs = {env["CLAUDE_CONFIG_DIR"] for env in recorded}
    assert str(accounts.config_dir("canonical", "a")) in probed_dirs
    assert str(registry.get("max-c").config_dir) in probed_dirs
    assert "/Users/operator/.claude-max-z" not in probed_dirs
    for env in recorded:
        assert env == {
            "HOME": "/Users/operator",
            "PATH": "/Users/operator/.local/bin:/usr/bin",
            "TERM": "xterm-256color",
            "CLAUDE_CONFIG_DIR": env["CLAUDE_CONFIG_DIR"],
        }
        assert not any(
            key.startswith("CLAUDE") for key in env if key != "CLAUDE_CONFIG_DIR"
        )
        assert env["CLAUDE_CONFIG_DIR"] in probed_dirs
    assert inherited["CLAUDECODE"] == "1"  # the daemon's own environment is untouched
    assert store.write_calls == []


# --------------------------------------------------------------------------
# Sol correction c7fe139d packet 1(A): the durable invocation fence
# (``credential_invocation_fences``) every Hermes-side writer that can
# reassign a bound identity fact checks, on its OWN connection inside its
# OWN write transaction, immediately before its own write. These tests
# exercise only the fence CHECK itself -- ``_journal_alias_binding`` (THE
# one ``account_alias.bound`` writer) and ``_assert_writable_seat_store``
# (THE one predicate every credential-store WRITE passes) -- never the
# renewal owner's own insertion/release of the fence row, which is
# ``tests/test_credential_renewal.py``'s job.
# --------------------------------------------------------------------------


def _insert_active_fence(
    database: Database,
    *,
    alias_kind: str,
    alias: str,
    config_dir_fingerprint: str,
    expires_at: datetime,
    fence_id: str = "fence-1",
    claim_token: str = "renewal-owner-token",
    binding_sequence: int | None = None,
    expected_grant_version: str | None = "grant-v1",
    expected_account_fingerprint: str | None = "acct-v1",
) -> None:
    """Sol correction c7fe139d packet 1(A): inserts exactly the row
    ``CredentialRenewal._fence_invocation`` would, on a connection of its
    own -- modelling the renewal owner's durable invocation fence without
    driving the whole renewal machinery, since only the CHECK a writer
    makes against this table is this file's job."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO credential_invocation_fences ("
            "fence_id, aggregate_id, intent_event_id, alias_kind, alias, "
            "source_config_dir_fingerprint, binding_sequence, "
            "expected_grant_version, expected_account_fingerprint, "
            "claim_token, started_at, expires_at, state) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
            (
                fence_id,
                f"credential_grant:{alias_kind}:{alias}:{config_dir_fingerprint}",
                f"intent-{fence_id}",
                alias_kind,
                alias,
                config_dir_fingerprint,
                binding_sequence,
                expected_grant_version,
                expected_account_fingerprint,
                claim_token,
                NOW.isoformat(),
                expires_at.isoformat(),
            ),
        )


def test_journal_alias_binding_refuses_when_invocation_fence_active(
    database: Database, registry: ProfileRegistry
) -> None:
    """Sol correction c7fe139d packet 1(A), required test: Sol's exact
    repro was an ``account_alias.bound`` row appended through THIS
    writer after a renewal's last fresh read but before its native
    invocation. An active, unexpired fence over ``(seat, max-b)``
    refuses the write with the typed, zero-write ``renewal_in_progress``
    -- ``_journal_alias_binding`` never even reaches ``self._events.
    append``."""

    switch = _make_switch(
        database, registry, credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    config_dir = switch._config_dir("seat", "max-b")
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-b",
        config_dir_fingerprint=_config_dir_fingerprint(config_dir),
        expires_at=NOW + timedelta(seconds=200),
    )
    before = _event_count(database)

    with (
        pytest.raises(AccountSwitchRefused) as excinfo,
        database.transaction() as connection,
    ):
        switch._journal_alias_binding(
            connection,
            kind="seat",
            alias="max-b",
            account_uuid_fingerprint=_identity_fingerprint("some-uuid"),
            account_fingerprint="some-fingerprint",
            reason="account_switch",
            previous_account_uuid_fingerprint=None,
        )
    assert excinfo.value.reason == "renewal_in_progress"
    _assert_no_new_writes(database, event_count_before=before)


def test_journal_alias_binding_refuses_when_fence_covers_config_dir_only(
    database: Database, registry: ProfileRegistry
) -> None:
    """The OTHER match key: a fence naming a DIFFERENT alias text but
    the SAME configuration directory fingerprint (a legacy row, or a
    rollback restoring a different alias's directory) still refuses --
    the SQL's ``OR source_config_dir_fingerprint = ?`` clause, not just
    the exact ``(alias_kind, alias)`` pair."""

    switch = _make_switch(
        database, registry, credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    config_dir = switch._config_dir("seat", "max-a")
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="some-other-alias-entirely",
        config_dir_fingerprint=_config_dir_fingerprint(config_dir),
        expires_at=NOW + timedelta(seconds=200),
    )
    before = _event_count(database)

    with (
        pytest.raises(AccountSwitchRefused) as excinfo,
        database.transaction() as connection,
    ):
        switch._journal_alias_binding(
            connection,
            kind="seat",
            alias="max-a",
            account_uuid_fingerprint=_identity_fingerprint("some-uuid"),
            account_fingerprint="some-fingerprint",
            reason="account_switch",
            previous_account_uuid_fingerprint=None,
        )
    assert excinfo.value.reason == "renewal_in_progress"
    _assert_no_new_writes(database, event_count_before=before)


def test_journal_alias_binding_proceeds_once_fence_expired(
    database: Database, registry: ProfileRegistry
) -> None:
    """An EXPIRED fence never blocks: the invocation's own durable
    window is over by then too, so a crashed owner's unreleased row is
    never mistaken for a live invocation -- the write proceeds exactly
    as it would with no fence at all."""

    switch = _make_switch(
        database, registry, credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    config_dir = switch._config_dir("seat", "max-b")
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-b",
        config_dir_fingerprint=_config_dir_fingerprint(config_dir),
        expires_at=NOW - timedelta(seconds=1),
    )
    before = _event_count(database)

    with database.transaction() as connection:
        switch._journal_alias_binding(
            connection,
            kind="seat",
            alias="max-b",
            account_uuid_fingerprint=_identity_fingerprint("some-uuid"),
            account_fingerprint="some-fingerprint",
            reason="account_switch",
            previous_account_uuid_fingerprint=None,
        )
    assert _event_count(database) == before + 1


def test_assert_writable_seat_store_refuses_when_invocation_fence_active(
    database: Database, registry: ProfileRegistry
) -> None:
    """The OTHER writer packet 1(A) names: ``_assert_writable_seat_store``,
    the one predicate every credential-store WRITE (adoption, mirror
    refresh, a rollback restore) passes immediately before its mutating
    call. An active fence over the seat's own alias refuses
    ``renewal_in_progress`` -- the mutating call it guards is never
    reached."""

    switch = _make_switch(
        database, registry, credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    seat_config = registry.get("max-a").config_dir
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-a",
        config_dir_fingerprint=_config_dir_fingerprint(seat_config),
        expires_at=NOW + timedelta(seconds=200),
    )

    with (
        pytest.raises(AccountSwitchRefused) as excinfo,
        database.transaction() as connection,
    ):
        switch._assert_writable_seat_store(seat_config, connection)
    assert excinfo.value.reason == "renewal_in_progress"


def test_assert_writable_seat_store_proceeds_once_fence_expired(
    database: Database, registry: ProfileRegistry
) -> None:
    """The expiry backstop applies identically to the second writer."""

    switch = _make_switch(
        database, registry, credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    seat_config = registry.get("max-a").config_dir
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-a",
        config_dir_fingerprint=_config_dir_fingerprint(seat_config),
        expires_at=NOW - timedelta(seconds=1),
    )

    with database.transaction() as connection:
        switch._assert_writable_seat_store(seat_config, connection)
    # No exception: the write guard passed -- the caller may proceed to
    # its own mutating call (not exercised here; the guard is this
    # file's job, not the mutation it precedes).


# --------------------------------------------------------------------------
# Sol correction c7fe139d packet 2: the two ``preserve`` call sites inside
# ``_preserve_seat_credential`` (rule 1's backup of the seat's OWN complete
# credential, and rule 3's backup of the profile-mirrored SOURCE's) were the
# critique's finding -- the only mutating calls that passed no ``connection``
# to ``_assert_writable_seat_store`` and so were never fenced. These tests
# drive the PRODUCTION switch entry point (``resume``/``execute``), unlike
# the direct-call tests above, to prove the whole call chain now refuses.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preserve_seat_credential_rule_1_refuses_when_invocation_fence_active(
    database: Database, registry: ProfileRegistry
) -> None:
    """Rule 1: a seat holding its OWN complete credential is preserved
    from the seat store itself, under the seat's account key -- the
    FIRST ``preserve`` call in ``_preserve_seat_credential``. An active,
    unexpired fence over the seat's own alias (its config dir) refuses
    ``renewal_in_progress`` before ``preserve`` ever runs: zero vault
    writes, and the adopt-intent/adopted events this write would have
    produced never appear."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clean = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    switch_id = _begin_only(
        clean,
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="fence-rule1",
    )
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-a",
        config_dir_fingerprint=_config_dir_fingerprint(seat_config),
        expires_at=NOW + timedelta(seconds=200),
        fence_id="fence-rule1",
    )
    before = _event_count(database)
    protected = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await protected.resume(switch_id)

    assert excinfo.value.reason == "renewal_in_progress"
    assert store.write_calls == [] and store.preserve_calls == []
    # Whole-journal comparison: resume's own mandatory pre-write
    # re-verification (``destination_verified``, unconditional on every
    # resume, fenced or not) is the ONLY event beyond ``begun`` -- the
    # fence check itself appends nothing (it only ever SELECTs before
    # raising), and neither the vault preserve nor the adopt-intent/
    # adopted events this write would have produced ever appear.
    assert _event_count(database) == before + 1
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
    ]
    assert store.read(seat_config) == _seat_credential()
    assert open_switch_for_cell(database, "cell-demo") == switch_id


@pytest.mark.asyncio
async def test_preserve_seat_credential_rule_1_proceeds_once_fence_expired(
    database: Database, registry: ProfileRegistry
) -> None:
    """An EXPIRED fence over the seat's own alias never blocks rule 1:
    the same switch proceeds and completes exactly as it would with no
    fence at all."""

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    destination_config = registry.get("max-b").config_dir
    store = FakeCredentialStore(
        {seat_config: _seat_credential(), destination_config: _dest_credential()}
    )
    clean = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )
    switch_id = _begin_only(
        clean,
        database,
        cell_id="cell-demo",
        session_id=SESSION_ID,
        generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce="fence-rule1-expired",
    )
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-a",
        config_dir_fingerprint=_config_dir_fingerprint(seat_config),
        expires_at=NOW - timedelta(seconds=1),
        fence_id="fence-rule1-expired",
    )
    resumed = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
    )

    outcome = await resumed.resume(switch_id)

    assert outcome.phase == "completed"
    assert (str(seat_config), SEAT_IDENTITY.fingerprint()) in store.preserve_calls
    types = _switch_event_types(database, switch_id)
    assert "account_switch.store_adopted" in types


@pytest.mark.asyncio
async def test_preserve_seat_credential_rule_3_refuses_when_invocation_fence_active(
    database: Database, registry: ProfileRegistry
) -> None:
    """Rule 3: when the seat is already access-only and mirrors a SEAT
    profile (never a canonical holder, never an existing preservation),
    the complete credential is backed up from that profile's OWN store
    -- the SECOND ``preserve`` call in ``_preserve_seat_credential``.
    That source profile (``max-b`` here) may be a DIFFERENT alias from
    the switch's own source (``max-a``) with its own active fence: this
    covers exactly that case -- the fence names the SOURCE profile's
    alias, not the switch's seat alias, and still refuses
    ``renewal_in_progress`` before ``preserve`` ever runs against it."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) is None
    b_config = registry.get("max-b").config_dir
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-b",
        config_dir_fingerprint=_config_dir_fingerprint(b_config),
        expires_at=NOW + timedelta(seconds=200),
        fence_id="fence-rule3",
    )
    preserve_calls_before = list(store.preserve_calls)

    from hermes_orchestrator.account_switch import _switch_id_for

    switch_id = _switch_id_for(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-c",
        nonce="second-fenced",
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch(
            database,
            registry,
            store=store,
            account_identity=_identity_after_first_switch(registry),
            generation=generation,
            destination="max-c",
            nonce="second-fenced",
        )

    assert excinfo.value.reason == "renewal_in_progress"
    assert store.preserve_calls == preserve_calls_before  # no NEW preserve call
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) is None
    assert store.read(b_config) == _dest_credential()  # max-b's own store untouched
    # Whole-journal comparison: this second switch's own mandatory
    # pre-write re-verification (``destination_verified``, unconditional
    # on every switch, fenced or not) is the ONLY event beyond
    # ``begun`` -- neither the vault preserve nor the adopt-intent/
    # adopted events this write would have produced ever appear, and
    # the first switch's own completed journal is untouched.
    assert _event_count(database) == before + 2
    assert _switch_event_types(database, switch_id) == [
        "account_switch.begun",
        "account_switch.destination_verified",
    ]


@pytest.mark.asyncio
async def test_preserve_seat_credential_rule_3_proceeds_once_fence_expired(
    database: Database, registry: ProfileRegistry
) -> None:
    """An EXPIRED fence over the source profile's alias never blocks
    rule 3: the same second switch proceeds and completes exactly as it
    would with no fence at all."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    b_config = registry.get("max-b").config_dir
    _insert_active_fence(
        database,
        alias_kind="seat",
        alias="max-b",
        config_dir_fingerprint=_config_dir_fingerprint(b_config),
        expires_at=NOW - timedelta(seconds=1),
        fence_id="fence-rule3-expired",
    )

    second = await _switch(
        database,
        registry,
        store=store,
        account_identity=_identity_after_first_switch(registry),
        generation=generation,
        destination="max-c",
        nonce="second-unfenced",
    )

    assert second.phase == "completed"
    assert store.read_preserved(DEST_IDENTITY.fingerprint()) == _dest_credential()
    adopted = _payloads(database, second.switch_id, "account_switch.store_adopted")[-1]
    assert adopted["full_credential_source"] == "profile:max-b"


def test_preserve_check_and_write_crash_recovery_converges_without_a_stuck_lock(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """An independent reviewer's own deferred finding on Sol correction
    c7fe139d packet 2, closed: the fence check and the ``preserve``
    write it guards now share ONE open transaction (see the rule-1 and
    rule-3 backups' own comments above, in ``_preserve_seat_credential``).
    Crash recovery needs no new bookkeeping for that: a process
    abandoned strictly BETWEEN the check and ``preserve`` -- its
    connection simply closing, uncommitted, never explicitly rolled
    back, exactly like a real crash -- leaves nothing stuck. SQLite
    discards the open ``BEGIN IMMEDIATE`` the moment its connection
    closes, so a fresh connection's own check-then-``preserve`` proceeds
    immediately against the last durably committed state -- a short
    ``busy_timeout_ms`` makes a regression here (a held lock, or a
    leftover marker this predicate would have to consult) fail fast
    rather than hang."""

    db_path = tmp_path / "state.db"
    seat_config = registry.get("max-a").config_dir
    store = FakeCredentialStore({seat_config: _seat_credential()})

    crashing = Database.open(db_path)
    crashing_switch = _make_switch(
        crashing, registry, credential_store=store, barrier=FakeBarrier()
    )
    crashing._connection.execute("BEGIN IMMEDIATE")
    # The fence check runs and passes (no active fence exists yet); the
    # process dies HERE, strictly between the check and ``preserve`` --
    # the connection is simply abandoned: no commit, no rollback, no
    # graceful shutdown of any kind.
    crashing_switch._assert_writable_seat_store(seat_config, crashing._connection)
    crashing.close()

    # A fresh connection is never blocked by the abandoned transaction
    # (a real stuck lock would fail this test via the short timeout
    # below, never hang the suite): its own check-then-``preserve``
    # proceeds and completes normally, converging on the same durable
    # state a clean run would have reached.
    recovered = Database.open(db_path, busy_timeout_ms=1000)
    try:
        recovered_switch = _make_switch(
            recovered, registry, credential_store=store, barrier=FakeBarrier()
        )
        with recovered.transaction() as connection:
            recovered_switch._assert_writable_seat_store(seat_config, connection)
            store.preserve(seat_config, "acct-fp-FAKE")
        assert store.read_preserved("acct-fp-FAKE") == _seat_credential()
        # No durable marker of any kind was left by the abandoned
        # attempt: the fence table -- the ONLY durable state this
        # predicate ever consults or writes -- is untouched.
        assert (
            recovered.scalar("SELECT count(*) FROM credential_invocation_fences") == 0
        )
    finally:
        recovered.close()


@pytest.mark.asyncio
async def test_preserve_lock_hold_is_cut_off_at_the_switch_deadline_when_security_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-388, review of abce355: the two ``preserve`` call sites hold
    ``BEGIN IMMEDIATE`` across the production store's ``security`` calls.
    That hold is only acceptable if EVERY such call is cut off at the
    switch's shared deadline. The production ``preserve`` used to make
    its two READS synchronously (``subprocess.run``, 30 s each) before
    its first ``await``: a hung ``security`` held SQLite's write lock --
    and the event loop -- for up to 60 s whatever the deadline said.
    Every ``security`` call inside a mutating method is now async: with
    a hung (fake) ``security`` the call is cancelled at the deadline, the
    transaction rolls back, and a SECOND connection's own ``BEGIN
    IMMEDIATE`` gets the write lock well inside its busy timeout."""

    from hermes_orchestrator.account_switch import (
        SecurityCommandCredentialStore,
        _CredentialWriteOutcomeUnknown,
        _mutate_under_budget,
        _new_deadline,
    )

    store = SecurityCommandCredentialStore(account="fake-user")
    cancelled = asyncio.Event()

    def no_sync_security(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a synchronous security call inside a mutating method")

    async def hung_security(argv: list[str], **kwargs: Any) -> Any:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(store, "_run", no_sync_security)
    monkeypatch.setattr(store, "_run_async", hung_security)

    db_path = tmp_path / "state.db"
    holder = Database.open(db_path)
    waited: dict[str, float] = {}

    def second_writer() -> None:
        other = Database.open(db_path, busy_timeout_ms=5000)
        try:
            started = _time.monotonic()
            with other.transaction():
                waited["seconds"] = _time.monotonic() - started
        finally:
            other.close()

    try:
        started = _time.monotonic()
        writer = threading.Thread(target=second_writer)
        with pytest.raises(_CredentialWriteOutcomeUnknown), holder.transaction():
            writer.start()
            await _mutate_under_budget(
                _new_deadline(0.5, _time.monotonic),
                store.preserve,
                tmp_path / "seat",
                "acct-fp-FAKE",
            )
        held = _time.monotonic() - started
        await asyncio.to_thread(writer.join, 10)
    finally:
        holder.close()

    assert cancelled.is_set()
    assert held < 3.0, held  # the deadline (0.5 s), never the store's 30 s
    assert waited["seconds"] < 4.0, waited  # inside the 5 s busy timeout


# --------------------------------------------------------------------------
# INFRA-433: a fresh login's unchanged profile, proven by a forced re-fetch
# --------------------------------------------------------------------------

#: The ``--output-format json`` result a 2.1.278 turn prints (the field
#: set the 2.1.280 binary builds; every value here is FAKE). The old,
#: minimal shape is ``_TURN_OK``; both classify from ``is_error`` alone.
_TURN_OK_2_1_278 = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 2210,
    "duration_api_ms": 1893,
    "num_turns": 1,
    "result": "RENEWAL_OK",
    "stop_reason": "end_turn",
    "session_id": "00000000-0000-4000-8000-0000000fa4e0",
    "total_cost_usd": 0.0012,
    "usage": {"input_tokens": 12, "output_tokens": 6},
    "modelUsage": {},
    "permission_denials": [],
    "uuid": "00000000-0000-4000-8000-0000000fa4e1",
}

_DAY_MS = 86_400_000

#: The account each FAKE access token belongs to on the (fake) server --
#: what a profile re-fetch writes into ``oauthAccount.accountUuid``.
_TOKEN_OWNERS = {
    CANON_A_TOKEN: CANON_A_UUID,
    CANON_B_TOKEN: CANON_B_UUID,
    SEAT_TOKEN: SEAT_ACCOUNT_UUID,
}


class _NativeClientTurnCommand:
    """A FAKE ``claude -p`` (a ``profiles.JsonCommand``) pinning the
    native client's profile behaviour read from the 2.1.277/278/280
    binaries: at start it re-fetches the server profile ONLY when the
    cached ``oauthAccount.profileFetchedAt`` is missing or at least
    ``ttl_ms`` old, and a re-fetch writes the account the stored ACCESS
    TOKEN belongs to (``owners``) plus a fresh stamp -- never whatever
    the artifact named before. A fresher profile is left untouched. It
    then prints ``result`` (a dict, an exception to raise, or a callable
    of the config dir returning either). A failed turn touches nothing."""

    def __init__(
        self,
        result: Any,
        *,
        store: FakeCredentialStore | None = None,
        owners: Mapping[str, str] | None = None,
        now: datetime = NOW,
        ttl_ms: float = _DAY_MS,
        refetch_missing: bool = True,
    ) -> None:
        self._result = result
        self._store = store
        self._owners = dict(owners if owners is not None else _TOKEN_OWNERS)
        self._now_ms = now.timestamp() * 1000
        self._ttl_ms = ttl_ms
        self._refetch_missing = refetch_missing
        self.turns: list[str] = []
        self.refetched: list[str] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        assert command == list(IDENTITY_TURN_ARGV)
        config_dir = Path(env["CLAUDE_CONFIG_DIR"])
        self.turns.append(str(config_dir))
        result = self._result(config_dir) if callable(self._result) else self._result
        if isinstance(result, BaseException):
            raise result
        if result.get("is_error") is False:
            path = config_dir / ".claude.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            account = document["oauthAccount"]
            stamp = account.get("profileFetchedAt")
            if (stamp is None and self._refetch_missing) or (
                stamp is not None and self._now_ms - stamp >= self._ttl_ms
            ):
                if self._store is not None:
                    token = (self._store.read(config_dir) or {}).get("accessToken")
                    account["accountUuid"] = self._owners[str(token)]
                account["profileFetchedAt"] = self._now_ms
                path.write_text(json.dumps(document), encoding="utf-8")
                self.refetched.append(str(config_dir))
        return dict(result)


def _login_stamp(config_dir: Path) -> float | None:
    document = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    return document["oauthAccount"].get("profileFetchedAt")


def _is_refetch_scratch(path: str) -> bool:
    return Path(path).name.startswith("identity-refetch-")


def _assert_refetch_scratch_gone(
    database: Database, store: FakeCredentialStore
) -> None:
    """The forced re-fetch's Harness-owned scratch directory AND its
    keychain item are gone (success and every failure alike)."""

    root = Path(database.path).resolve().parent / "account_switch" / "identity-refetch"
    assert not root.exists() or list(root.iterdir()) == []
    assert not [key for key in store._stores if _is_refetch_scratch(key)]


def _non_scratch_writes(store: FakeCredentialStore) -> list[tuple[str, dict[str, Any]]]:
    return [call for call in store.write_calls if not _is_refetch_scratch(call[0])]


def _scratch_writes(store: FakeCredentialStore) -> list[dict[str, Any]]:
    return [value for _key, value in store.scratch_write_calls]


def _mismatched_canonical(
    tmp_path: Path, registry: ProfileRegistry, login_age: timedelta
) -> tuple[AccountRegistry, Path, FakeCredentialStore, float]:
    """Critique B1's state: canonical ``a`` holds account A's complete
    credential while its ``.claude.json`` names account B (a copied or
    restored artifact, or a keychain item that outlived its directory)."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_B_UUID)
    login_ms = (NOW - login_age).timestamp() * 1000
    _stamp_login_artifact(a_dir, login_ms)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    return accounts, a_dir, store, login_ms


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "login_age", [timedelta(minutes=1), timedelta(hours=23, minutes=59)]
)
async def test_a_credential_under_another_accounts_artifact_never_binds_that_account(
    tmp_path: Path, database: Database, registry: ProfileRegistry, login_age: timedelta
) -> None:
    """INFRA-433 critique B1: canonical ``a`` holds account A's credential
    under a ``.claude.json`` naming B, stamped inside the client's 24h
    window, so the canonical turn does not re-fetch. The forced re-fetch
    in a Harness-owned scratch copy (stamp removed, access-only mirror)
    writes the account the CREDENTIAL belongs to -- A -- which is not the
    B the artifact names: refused, B is never bound, the canonical store
    and artifact are untouched, and the scratch dir and keychain item are
    gone. Fails at 9d63a29a, which bound B."""

    accounts, a_dir, store, login_ms = _mismatched_canonical(
        tmp_path, registry, login_age
    )
    client = _NativeClientTurnCommand(_TURN_OK_2_1_278, store=store)
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(client),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "belongs to a different account" in str(excinfo.value)
    assert "log in again" in str(excinfo.value)
    assert str(a_dir) not in str(excinfo.value)  # M2: fingerprint, not the path
    assert _config_dir_fingerprint(a_dir) in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == []
    # INFRA-434 S1: no turn ever ran under the canonical directory; the
    # one turn and its re-fetch ran only in the scratch copy.
    assert len(client.turns) == 1 and _is_refetch_scratch(client.turns[0])
    assert client.refetched == client.turns
    assert _read_login_uuid(a_dir) == CANON_B_UUID and _login_stamp(a_dir) == login_ms
    assert store.read(a_dir) == _credential(CANON_A_TOKEN, CANON_A_REFRESH)
    scratch = _scratch_writes(store)
    assert len(scratch) == 1 and "refreshToken" not in scratch[0]
    assert [key for key, _ in store.write_calls if not _is_refetch_scratch(key)] == []
    _assert_refetch_scratch_gone(database, store)
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_a_mismatched_canonical_past_the_client_window_is_refused_off_the_store(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-433 critique B1, the stale-stamp half, as changed by
    INFRA-434 S1 (I1): before S1 the CANONICAL turn itself re-fetched
    past the client's 24h window and rewrote the canonical artifact to
    the credential's account (A). No native turn runs in a canonical
    store any more, so the artifact naming B is never rewritten: the
    scratch copy's re-fetch shows A != B and the verification refuses,
    naming the clearing login. B is never bound, and the canonical
    artifact and store are byte-identical."""

    accounts, a_dir, store, login_ms = _mismatched_canonical(
        tmp_path, registry, timedelta(hours=25)
    )
    client = _NativeClientTurnCommand(_TURN_OK, store=store)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(client),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "belongs to a different account" in str(excinfo.value)
    assert len(client.turns) == 1 and _is_refetch_scratch(client.turns[0])
    assert _read_login_uuid(a_dir) == CANON_B_UUID and _login_stamp(a_dir) == login_ms
    assert store.write_calls == []
    assert _alias_bindings(database, "canonical", "a") == []
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["2.1.278", "minimal"])
@pytest.mark.parametrize(
    "login_age",
    [
        timedelta(minutes=1),  # the fresh /login INFRA-433 reports
        timedelta(hours=23, minutes=59),
        timedelta(hours=25),  # the 2026-09-19 evidence's case
    ],
)
async def test_verify_account_binds_a_fresh_canonical_login_through_a_forced_refetch(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    shape: str,
    login_age: timedelta,
) -> None:
    """INFRA-433 acceptance through the REAL turn parser
    (``ClaudePromptTurnIdentity``) and the real ``verify_alias``
    decision: a canonical store logged in moments ago prints a
    successful turn (either result shape) that -- exactly like the
    native client -- does NOT advance its fresh ``profileFetchedAt``.
    The forced re-fetch in a scratch copy then proves the credential's
    account equals the artifact's, and it binds. INFRA-434 S1: a profile
    past the client's window binds the same way -- the canonical
    directory never gets a turn of its own. The canonical store and
    artifact are never written; the scratch dir and keychain item are
    gone."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    login_ms = (NOW - login_age).timestamp() * 1000
    _stamp_login_artifact(a_dir, login_ms)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    result = _TURN_OK_2_1_278 if shape == "2.1.278" else _TURN_OK
    client = _NativeClientTurnCommand(result, store=store)
    verified = await _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=StoreBackedIdentity(store, _token_identities()),
        accounts=accounts,
        identity_turn=ClaudePromptTurnIdentity(client),
        now_factory=lambda: NOW.replace(microsecond=750_000),
    ).verify_alias("canonical", "a")

    assert verified.reason == "first_verification"
    assert verified.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    assert len(_alias_bindings(database, "canonical", "a")) == 1
    # The canonical artifact is left exactly as /login wrote it; the
    # scratch copy (stamp stripped) is the only directory a turn ran in.
    assert _login_stamp(a_dir) == login_ms
    assert len(client.turns) == 1 and _is_refetch_scratch(client.turns[0])
    assert client.refetched == client.turns
    scratch = _scratch_writes(store)
    assert len(scratch) == 1 and "refreshToken" not in scratch[0]
    assert [key for key, _ in store.write_calls if not _is_refetch_scratch(key)] == []
    assert store.read(a_dir) == _credential(CANON_A_TOKEN, CANON_A_REFRESH)
    _assert_refetch_scratch_gone(database, store)
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
async def test_a_fresh_seat_login_verifies_through_the_same_forced_refetch(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-433 critique B1/I3: the forced re-fetch is not canonical-
    only. A seat freshly logged in by hand verifies the same way, so no
    refusal ever tells an operator to log in again when that would only
    be refused again; a seat whose credential belongs to another account
    than its artifact names (an in-place switch's mirror under a stale
    ``oauthAccount``) is refused."""

    seat_dir = registry.get("max-a").config_dir
    _write_login_artifact(seat_dir, SEAT_ACCOUNT_UUID)
    _stamp_login_artifact(seat_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = FakeCredentialStore({seat_dir: _credential(SEAT_TOKEN, SEAT_REFRESH)})
    client = _NativeClientTurnCommand(_TURN_OK, store=store)
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=StoreBackedIdentity(store, _token_identities()),
        identity_turn=ClaudePromptTurnIdentity(client),
        now_factory=lambda: NOW.replace(microsecond=750_000),
    )
    verified = await switch.verify_alias("seat", "max-a")
    assert verified.account_uuid_fingerprint == _identity_fingerprint(SEAT_ACCOUNT_UUID)
    _assert_refetch_scratch_gone(database, store)

    # The same seat now holds account B's mirrored token under the stale
    # artifact naming S: refused, never rebound to S.
    store._stores[str(seat_dir)] = _credential(CANON_B_TOKEN, None)
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias("seat", "max-a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "belongs to a different account" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    _assert_refetch_scratch_gone(database, store)


def _scratch_failure(result: Any) -> Any:
    """A turn result that succeeds under every directory except the
    forced re-fetch's scratch copy, where it answers ``result``."""

    def _answer(config_dir: Path) -> Any:
        return result if _is_refetch_scratch(str(config_dir)) else _TURN_OK

    return _answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_kwargs", "marker", "kind"),
    [
        (  # the scratch turn itself reports not logged in, after a SEAT's
            # in-place turn completed without a re-fetch (a canonical
            # store has no in-place turn since INFRA-434: its scratch turn
            # reporting not logged in is ``grant_revoked``, pinned in
            # ``test_a_fresh_canonical_login_still_refuses_a_genuine_turn_failure``).
            # Sol correction c506a423 packet 1: the real CLI's non-zero
            # exit for "Not logged in" is already extracted to this dict
            # by ``SubprocessJsonCommand.run_json`` -- it never raises
            # ``CalledProcessError`` for this case any more.
            {"result": _scratch_failure(_TURN_NOT_LOGGED_IN)},
            "not_logged_in",
            "seat",
        ),
        (
            {"result": _scratch_failure({**_TURN_OK, "is_error": True})},
            "turn_error",
            "canonical",
        ),
        ({"result": _scratch_failure(TimeoutError())}, "probe_timed_out", "canonical"),
        (  # a client that no longer re-fetches even without a stamp
            {"result": _TURN_OK, "ttl_ms": float("inf"), "refetch_missing": False},
            "logging in again will not clear",
            "canonical",
        ),
    ],
)
async def test_every_forced_refetch_failure_refuses_and_leaves_no_scratch(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    client_kwargs: dict[str, Any],
    marker: str,
    kind: str,
) -> None:
    """INFRA-433: the forced re-fetch fails closed -- a scratch turn that
    is not logged in, errors, times out, or does not re-fetch refuses
    ``account_identity_unverified`` with zero journal writes and no
    binding, and the scratch dir and its keychain item are deleted."""

    accounts = _canonical_registry(tmp_path, registry)
    if kind == "canonical":
        alias = "a"
        target = accounts.config_dir("canonical", "a")
        credential = _credential(CANON_A_TOKEN, CANON_A_REFRESH)
        account_uuid = CANON_A_UUID
    else:
        alias = "max-a"
        target = registry.get("max-a").config_dir
        credential = _credential(SEAT_TOKEN, SEAT_REFRESH)
        account_uuid = SEAT_ACCOUNT_UUID
    _write_login_artifact(target, account_uuid)
    _stamp_login_artifact(target, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = FakeCredentialStore({target: credential})
    client = _NativeClientTurnCommand(store=store, **client_kwargs)
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(client),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        ).verify_alias(kind, alias)
    assert excinfo.value.reason == "account_identity_unverified"
    assert marker in str(excinfo.value)
    assert "forced profile re-fetch" in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, kind, alias) == []
    assert len(_scratch_writes(store)) == 1
    _assert_refetch_scratch_gone(database, store)


class _FailingScratchWriteStore(FakeCredentialStore):
    """A store whose scratch mirror write raises after landing -- the
    keychain call failed with an unknown outcome."""

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        super().write_access_only(config_dir, credential)
        if _is_refetch_scratch(str(config_dir)):
            raise RuntimeError("credential store write failed")


class _PreexistingScratchItemStore(FakeCredentialStore):
    """A store where the scratch directory's keychain service already
    holds an item (a hash collision, or a leftover) -- it must never be
    overwritten or deleted."""

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        if _is_refetch_scratch(str(config_dir)):
            return {"accessToken": "someone-elses-token-FAKE"}
        return super().read(config_dir)


@pytest.mark.asyncio
async def test_a_failed_scratch_mirror_write_still_deletes_the_scratch_item(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = _FailingScratchWriteStore(
        {a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)}
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(
                _NativeClientTurnCommand(_TURN_OK, store=store)
            ),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert len(store.delete_scratch_calls) == 1
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
async def test_an_occupied_scratch_keychain_item_is_never_written_or_deleted(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = _PreexistingScratchItemStore(
        {a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)}
    )
    client = _NativeClientTurnCommand(_TURN_OK, store=store)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(client),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "already holds a credential" in str(excinfo.value)
    assert store.write_calls == [] and store.delete_scratch_calls == []
    assert store.scratch_write_calls == []
    assert client.turns == []  # no turn ran at all: never under a_dir (INFRA-434)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "reason", "marker"),
    [
        (  # an expired or revoked login: the CLI exits 1 printing its
            # JSON body, which ``SubprocessJsonCommand.run_json``
            # (Sol correction c506a423 packet 1) already extracts --
            # never a raw ``CalledProcessError`` any more.
            _TURN_NOT_LOGGED_IN,
            "grant_revoked",
            "not logged in",
        ),
        (
            {**_TURN_OK_2_1_278, "is_error": True, "result": "API Error: 401 FAKE"},
            "account_identity_unverified",
            "turn_error",
        ),
        ({"type": "result"}, "account_identity_unverified", "malformed_output"),
    ],
)
async def test_a_fresh_canonical_login_still_refuses_a_genuine_turn_failure(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    result: Any,
    reason: str,
    marker: str,
) -> None:
    """INFRA-433: a fresh profile never excuses the canonical turn. A
    freshly logged-in canonical store whose turn reports it not logged
    in (expired/revoked grant) or fails refuses typed, zero writes.
    INFRA-434 S1: that turn runs on the access-only scratch copy, which
    is gone afterwards."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            accounts=accounts,
            identity_turn=ClaudePromptTurnIdentity(
                _NativeClientTurnCommand(result, store=store)
            ),
        ).verify_alias("canonical", "a")
    assert excinfo.value.reason == reason
    assert marker in str(excinfo.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "canonical", "a") == [] and store.write_calls == []
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
async def test_the_binding_event_records_the_client_version_read_once(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-433 (security critique I4): ``verify-account`` reads
    ``claude --version`` once, under the identity turn's scrubbed
    environment, and journals only its ``X.Y.Z`` on the binding event. A
    failed read journals ``None`` and never refuses."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    reads: list[tuple[list[str], dict[str, str]]] = []

    def _version(argv: list[str], env: dict[str, str]) -> str | None:
        reads.append((argv, env))
        return "2.1.280 (Claude Code)\n"

    turn = ClaudePromptTurnIdentity(
        _NativeClientTurnCommand(_TURN_OK, store=store), version_command=_version
    )
    await _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=StoreBackedIdentity(store, _token_identities()),
        accounts=accounts,
        identity_turn=turn,
        now_factory=lambda: NOW.replace(microsecond=750_000),
    ).verify_alias("canonical", "a")
    binding = _alias_bindings(database, "canonical", "a")[-1]
    assert binding["client_version"] == "2.1.280"
    assert [argv for argv, _ in reads] == [["claude", "--version"]]
    assert reads[0][1]["CLAUDE_CONFIG_DIR"] == str(a_dir)
    _assert_no_secret_in_journal(database)

    b_dir = accounts.config_dir("canonical", "b")
    _write_login_artifact(b_dir, CANON_B_UUID)
    store._stores[str(b_dir)] = _credential(CANON_B_TOKEN, CANON_B_REFRESH)
    silent = ClaudePromptTurnIdentity(
        _NativeClientTurnCommand(_TURN_OK, store=store),
        version_command=lambda argv, env: None,
    )
    await _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=StoreBackedIdentity(store, _token_identities()),
        accounts=accounts,
        identity_turn=silent,
        now_factory=lambda: NOW.replace(microsecond=750_000),
    ).verify_alias("canonical", "b")
    assert _alias_bindings(database, "canonical", "b")[-1]["client_version"] is None


# -- INFRA-433 security re-critique of cf634307 --------------------------


def _fresh_canonical_world(
    tmp_path: Path, registry: ProfileRegistry, store_class: type = FakeCredentialStore
) -> tuple[AccountRegistry, Path, Any]:
    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(minutes=1)).timestamp() * 1000)
    store = store_class({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    return accounts, a_dir, store


def _fresh_switch(
    database: Database, registry: ProfileRegistry, accounts: AccountRegistry, store: Any
) -> AccountSwitch:
    return _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=StoreBackedIdentity(store, _token_identities()),
        accounts=accounts,
        identity_turn=ClaudePromptTurnIdentity(
            _NativeClientTurnCommand(_TURN_OK, store=store)
        ),
        now_factory=lambda: NOW.replace(microsecond=750_000),
    )


def _refetch_root(database: Database) -> Path:
    return Path(database.path).resolve().parent / "account_switch" / "identity-refetch"


def _plant_leftover(
    database: Database, store: FakeCredentialStore, suffix: str, *, age_seconds: float
) -> Path:
    """A scratch copy a SIGKILL left behind: its directory and its
    access-only keychain item, ``age_seconds`` old."""

    leftover = _refetch_root(database) / f"identity-refetch-{suffix}"
    leftover.mkdir(parents=True)
    (leftover / ".claude.json").write_text("{}", encoding="utf-8")
    store._stores[str(leftover)] = {"accessToken": f"leftover-{suffix}-FAKE"}
    stamp = _time.time() - age_seconds
    import os

    os.utime(leftover, (stamp, stamp))
    return leftover


@pytest.mark.asyncio
async def test_rerunning_verify_account_sweeps_a_sigkilled_scratch_leftover(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Re-critique I1(b): a scratch copy left by a SIGKILL (directory and
    keychain item) older than the verification budget is removed by the
    next proof -- item first, then directory -- so rerunning
    ``verify-account`` is the clearing command. A copy younger than the
    budget (a concurrent proof may still own it) is left alone."""

    accounts, _a_dir, store = _fresh_canonical_world(tmp_path, registry)
    stale = _plant_leftover(database, store, "00000000deadbeef", age_seconds=3600)
    young = _plant_leftover(database, store, "00000000cafef00d", age_seconds=0)

    verified = await _fresh_switch(database, registry, accounts, store).verify_alias(
        "canonical", "a"
    )

    assert verified.reason == "first_verification"
    assert not stale.exists() and str(stale) not in store._stores
    assert str(stale) in store.delete_scratch_calls
    assert young.is_dir() and str(young) in store._stores
    assert str(young) not in store.delete_scratch_calls
    assert sorted(p.name for p in _refetch_root(database).iterdir()) == [young.name]


class _CancelledScratchDeleteStore(FakeCredentialStore):
    """The scratch delete is interrupted by a (second) cancellation --
    ``cancels`` times in a row, then it succeeds."""

    cancels = 1

    async def delete_scratch(self, config_dir: Path) -> None:  # type: ignore[override]
        self.delete_scratch_calls.append(str(config_dir))
        if self.cancels > 0:
            self.cancels -= 1
            raise asyncio.CancelledError
        self._stores.pop(str(config_dir), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_cancel_during_scratch_cleanup_cannot_skip_it(
    tmp_path: Path, database: Database, registry: ProfileRegistry, cancels: int
) -> None:
    """Re-critique I1(c): a cancellation landing while ``finally``
    awaits the scratch delete is caught as a ``BaseException``: the
    delete is retried once and the directory step still runs, then the
    cancellation propagates. A second cancel in a row leaves the item
    AND its directory (the tombstone), which the next run sweeps."""

    accounts, _a_dir, store = _fresh_canonical_world(
        tmp_path, registry, _CancelledScratchDeleteStore
    )
    store.cancels = cancels
    switch = _fresh_switch(database, registry, accounts, store)
    with pytest.raises(asyncio.CancelledError):
        await switch.verify_alias("canonical", "a")

    assert len(store.delete_scratch_calls) == 2
    if cancels == 1:
        _assert_refetch_scratch_gone(database, store)
        return
    (leftover,) = list(_refetch_root(database).iterdir())
    assert str(leftover) in store._stores  # item and tombstone both kept
    assert "refreshToken" not in store._stores[str(leftover)]
    import os

    os.utime(leftover, (_time.time() - 3600,) * 2)
    await switch._sweep_refetch_leftovers()
    _assert_refetch_scratch_gone(database, store)


class _FailingScratchDeleteStore(FakeCredentialStore):
    """``security delete-generic-password`` fails (a locked keychain, a
    timeout, a non-zero exit) until ``fail`` is cleared."""

    fail = True

    def delete_scratch(self, config_dir: Path) -> None:
        if self.fail:
            self.delete_scratch_calls.append(str(config_dir))
            raise RuntimeError("credential store delete failed")
        super().delete_scratch(config_dir)


@pytest.mark.asyncio
async def test_a_failed_scratch_delete_keeps_the_directory_for_the_sweep(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Re-critique I1(a): the directory is removed only after a CONFIRMED
    keychain delete. A failed delete never hides the verdict, and it
    leaves the directory -- the only thing that recomputes the item's
    service -- so the sweep of a later run finds and clears both."""

    accounts, _a_dir, store = _fresh_canonical_world(
        tmp_path, registry, _FailingScratchDeleteStore
    )
    switch = _fresh_switch(database, registry, accounts, store)
    verified = await switch.verify_alias("canonical", "a")
    assert verified.reason == "first_verification"
    (leftover,) = list(_refetch_root(database).iterdir())
    assert str(leftover) in store._stores

    store.fail = False
    await switch._sweep_refetch_leftovers()  # younger than the budget: kept
    assert leftover.is_dir()
    import os

    os.utime(leftover, (_time.time() - 3600,) * 2)
    await switch._sweep_refetch_leftovers()
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
async def test_the_production_scratch_delete_confirms_its_exit_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Re-critique I1(a) and M1 at the production store (``security``
    faked at ``_run_async``): exit 0 and 44 (not found) are confirmed
    deletes, anything else raises by class only; and only an absolute
    ``identity-refetch/identity-refetch-*`` directory or a renewal
    snapshot (``credential_renewal/snapshots/<intent>``) is ever deleted."""

    from hermes_orchestrator.account_switch import (
        SecurityCommandCredentialStore,
        is_harness_scratch_dir,
    )

    store = SecurityCommandCredentialStore(account="fake-user")
    calls: list[list[str]] = []
    status = {"code": 0}

    async def fake_security(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, status["code"], "", "")

    monkeypatch.setattr(store, "_run_async", fake_security)
    scratch = tmp_path / "identity-refetch" / "identity-refetch-0123456789abcdef"
    for code in (0, 44):
        status["code"] = code
        await store.delete_scratch(scratch)
    status["code"] = 36
    with pytest.raises(RuntimeError) as excinfo:
        await store.delete_scratch(scratch)
    assert str(excinfo.value) == "credential store delete failed"
    assert len(calls) == 3

    snapshot = tmp_path / "state" / "credential_renewal" / "snapshots" / "evt-1"
    assert is_harness_scratch_dir(snapshot)
    status["code"] = 0
    await store.delete_scratch(snapshot)
    assert len(calls) == 4

    refused = [
        Path("identity-refetch") / "identity-refetch-a",  # relative
        tmp_path / ".claude-accounts" / "identity-refetch-x",  # wrong parent
        tmp_path / "identity-refetch" / "identity-refetch-a" / "..",
        tmp_path / "identity-refetch" / "IDENTITY-REFETCH-a",
        tmp_path / "snapshots" / "evt-1",  # not under credential_renewal
        tmp_path / ".claude-max-a",
    ]
    for directory in refused:
        assert not is_harness_scratch_dir(directory), directory
        with pytest.raises(RuntimeError):
            await store.delete_scratch(directory)
    assert len(calls) == 4  # no refused directory reached ``security``


@pytest.mark.asyncio
async def test_a_scratch_root_inside_a_canonical_store_is_refused_before_any_write(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Re-critique M2: the scratch write is the one write that skips
    ``_assert_writable_seat_store``, so it asserts the scratch is neither
    a canonical nor a seat store (``_store_kind(scratch) is None``) first:
    a scratch root nested in a canonical directory refuses with nothing
    copied, written or deleted."""

    accounts, a_dir, store = _fresh_canonical_world(tmp_path, registry)
    switch = _fresh_switch(database, registry, accounts, store)
    switch._refetch_scratch_root = a_dir / "identity-refetch"
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias("canonical", "a")
    assert excinfo.value.reason == "account_identity_unverified"
    assert "inside a canonical or seat store" in str(excinfo.value)
    assert str(a_dir) not in str(excinfo.value)
    assert store.write_calls == [] and store.delete_scratch_calls == []
    assert not (a_dir / "identity-refetch").exists()


class _RaisingCopier:
    def copy(self, source_dir: Path, destination_dir: Path) -> None:
        raise PermissionError(
            f"[Errno 13] Permission denied: '{source_dir}/.claude.json'"
        )

    def discard(self, config_dir: Path) -> None:
        pass


@pytest.mark.asyncio
async def test_a_scratch_copy_error_is_a_typed_refusal_without_a_path(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Re-critique M3: a copier (or pre-check read) error is a typed
    ``account_identity_unverified`` refusal naming the config-dir
    fingerprint, never the raw path an ``OSError`` carries."""

    accounts, a_dir, store = _fresh_canonical_world(tmp_path, registry)
    switch = _fresh_switch(database, registry, accounts, store)
    switch._login_artifacts = _RaisingCopier()
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.verify_alias("canonical", "a")
    message = str(excinfo.value)
    assert excinfo.value.reason == "account_identity_unverified"
    assert "could not prepare the scratch copy" in message
    assert _config_dir_fingerprint(a_dir) in message
    assert str(tmp_path) not in message and ".claude.json" not in message
    assert _scratch_writes(store) == []
    _assert_refetch_scratch_gone(database, store)


def test_scratch_copies_are_created_owner_only(tmp_path: Path) -> None:
    """Re-critique M5: the copy's directory is 0700, like its file."""

    from hermes_orchestrator.account_switch import FilesystemLoginArtifactCopier

    source = tmp_path / "source"
    _write_login_artifact(source, CANON_A_UUID)
    destination = tmp_path / "identity-refetch" / "identity-refetch-0123456789abcdef"
    destination.parent.mkdir(mode=0o700)
    FilesystemLoginArtifactCopier().copy(source, destination)
    assert destination.stat().st_mode & 0o777 == 0o700
    assert (destination / ".claude.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_no_test_can_spawn_the_real_claude_or_security(tmp_path: Path) -> None:
    """Re-critique M4: the autouse conftest guard refuses the real
    ``claude``/``security`` (a bare name on ``PATH`` or any path outside
    the temporary directory) at ``subprocess.run``/``Popen``,
    ``asyncio.create_subprocess_exec`` and ``os.exec*`` -- before
    anything is spawned (the refused paths here do not exist either, so
    nothing could run even without the guard). A fake ``claude`` a test
    writes under its own ``tmp_path`` still runs."""

    import os

    for argv in (["/nonexistent-FAKE/security", "help"], ["/nonexistent-FAKE/claude"]):
        with pytest.raises(AssertionError, match="INFRA-433 guard"):
            subprocess.run(argv, check=False)
        with pytest.raises(AssertionError, match="INFRA-433 guard"):
            subprocess.Popen(argv)
        with pytest.raises(AssertionError, match="INFRA-433 guard"):
            await asyncio.create_subprocess_exec(*argv)
        with pytest.raises(AssertionError, match="INFRA-433 guard"):
            os.execv(argv[0], argv)

    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    assert subprocess.run([str(fake)], check=False).returncode == 0


# -- INFRA-434 S1 (invariant I1): no native turn in a canonical store --


def _canonical_bytes(*dirs: Path) -> dict[str, bytes]:
    return {str(d): (d / ".claude.json").read_bytes() for d in dirs}


@pytest.mark.asyncio
async def test_verify_account_never_runs_a_native_turn_in_a_canonical_store(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-434 S1 through the ``verify-account`` CLI entry point: the
    one bounded turn runs only on the access-only scratch copy (no
    refresh grant, so the client cannot rotate the canonical grant
    outside renewal's fence). The canonical store is never written, its
    artifact is byte-identical, the binding lands, and the scratch copy
    and its keychain item are gone. A replay binds nothing new and still
    never turns in the canonical store."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _stamp_login_artifact(a_dir, (NOW - timedelta(hours=30)).timestamp() * 1000)
    store = FakeCredentialStore({a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH)})
    identity = StoreBackedIdentity(store, _token_identities())
    artifact_before = _canonical_bytes(a_dir)

    def _build(on: Database) -> AccountSwitch:
        return _make_switch(
            on,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        )

    for expected_reason in ("first_verification", "already_bound"):
        exit_code = await _run_cli(
            tmp_path, ["verify-account", "--kind", "canonical", "--alias", "a"], _build
        )
        printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert exit_code == 0 and printed["ok"] is True
        assert printed["reason"] == expected_reason
    assert len(_alias_bindings(database, "canonical", "a")) == 1
    assert identity.turn_calls and str(a_dir) not in identity.turn_calls
    assert all(_is_refetch_scratch(path) for path in identity.turn_calls)
    assert store.write_calls == [] and store.preserve_calls == []
    assert all("refreshToken" not in value for value in _scratch_writes(store))
    assert store.read(a_dir) == _credential(CANON_A_TOKEN, CANON_A_REFRESH)
    assert _canonical_bytes(a_dir) == artifact_before
    _assert_refetch_scratch_gone(database, store)
    _assert_no_secret_in_journal(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [timedelta(minutes=4), timedelta(hours=-1)])
async def test_an_expiring_canonical_token_refuses_before_any_probe(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
    remaining: timedelta,
) -> None:
    """INFRA-434 S1: a canonical access token that expires within
    ``CANONICAL_PROBE_MINIMUM_VALIDITY`` (or already has) could only be
    probed by refreshing it -- which a probe never does. ``verify-account``
    refuses ``token_expiring_soon`` naming the clearing step, with zero
    events, zero turns, zero passive reads, zero store writes (scratch
    included) and the artifact untouched."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    _write_login_artifact(a_dir, CANON_A_UUID)
    expiring = {
        "accessToken": CANON_A_TOKEN,
        "refreshToken": CANON_A_REFRESH,
        "expiresAt": int((NOW + remaining).timestamp() * 1000),
    }
    store = FakeCredentialStore({a_dir: expiring})
    identity = StoreBackedIdentity(store, _token_identities())
    artifact_before = _canonical_bytes(a_dir)
    before = _event_count(database)

    exit_code = await _run_cli(
        tmp_path,
        ["verify-account", "--kind", "canonical", "--alias", "a"],
        lambda on: _make_switch(
            on,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=identity,
            accounts=accounts,
        ),
    )

    refused = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 1 and refused["ok"] is False
    assert refused["reason"] == "token_expiring_soon"
    assert "never refreshes a canonical store" in refused["detail"]
    assert _config_dir_fingerprint(a_dir) in refused["detail"]
    assert str(a_dir) not in refused["detail"]
    _assert_no_new_writes(database, event_count_before=before)
    assert identity.turn_calls == [] and identity.resolve_calls == []
    assert store.write_calls == [] and store.scratch_write_calls == []
    assert store.read(a_dir) == expiring
    assert _canonical_bytes(a_dir) == artifact_before
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
async def test_a_switch_onto_a_canonical_destination_never_turns_in_its_store(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-434 S1 through ``AccountSwitch.execute`` (the ``begin``
    destination probe, the adoption's write-step re-probe and the bind):
    across a full switch onto canonical ``b`` no turn ever runs under a
    canonical directory; every canonical proof ran on a scratch copy,
    the seat is the only store written, and no scratch copy is left."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    canonical_dirs = {
        str(accounts.config_dir("canonical", alias)) for alias in ("a", "b")
    }
    canonical_before = {path: store.read(Path(path)) for path in canonical_dirs}
    identity.turn_calls.clear()

    outcome = await _switch_to_canonical(
        database,
        registry,
        accounts=accounts,
        store=store,
        identity=identity,
        generation=generation,
        destination="b",
        nonce="s1",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    assert not canonical_dirs & set(identity.turn_calls)
    assert any(_is_refetch_scratch(path) for path in identity.turn_calls)
    assert {path for path, _ in store.write_calls} == {
        str(registry.get("max-a").config_dir)
    }
    assert {path: store.read(Path(path)) for path in canonical_dirs} == (
        canonical_before
    )
    _assert_refetch_scratch_gone(database, store)


@pytest.mark.asyncio
async def test_the_seat_probe_of_a_canonical_dir_checks_expiry_before_any_native_read(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-434 S1 critique 2, through ``_probe_seat`` (the seat probe
    ``begin`` and adoption use, ``require=False``): a seat whose
    directory the account registry classifies as CANONICAL, with no
    login artifact and an access token about to expire, refuses
    ``token_expiring_soon`` before ANY native command -- neither the
    turn nor the passive ``auth status`` read runs, nothing is written.
    Before the fix the passive read ran first and answered."""

    from hermes_orchestrator.account_switch import _new_deadline

    seat_dir = registry.get("max-a").config_dir
    (seat_dir / ".claude.json").unlink()
    # An account registry composed against another seat set, so the
    # overlap with the switch's own seat registry is not refused at load.
    accounts = AccountRegistry((AccountConfig("a", seat_dir),))
    expiring = {
        "accessToken": CANON_A_TOKEN,
        "refreshToken": CANON_A_REFRESH,
        "expiresAt": int((NOW + timedelta(minutes=1)).timestamp() * 1000),
    }
    store = FakeCredentialStore({seat_dir: expiring})
    identity = StoreBackedIdentity(store, _token_identities())
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch._probe_seat(
            "max-a", budget=_new_deadline(3.0, FakeClock().read)
        )

    assert excinfo.value.reason == "token_expiring_soon"
    assert identity.resolve_calls == [] and identity.turn_calls == []
    assert store.write_calls == [] and store.scratch_write_calls == []
    assert store.read(seat_dir) == expiring
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_bind_names_working_clearing_steps_for_an_expiring_canonical_mirror(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-434 S1 critique 3: a switch onto canonical ``b`` whose token
    has 30 minutes left passes the 5-minute probe margin but reaches
    ``bind``'s 2h mirror-validity refusal. ``refresh_mirror`` can no
    longer freshen a canonical store by probing it, so the refusal names
    the steps that work -- one native ``claude`` session under that
    directory (by fingerprint, never the path), or ``abandon`` -- and
    ``abandon`` really clears the switch."""

    accounts, store, identity, generation = await _canonical_world(
        tmp_path, database, registry
    )
    b_dir = accounts.config_dir("canonical", "b")
    store._stores[str(b_dir)] = _credential(
        CANON_B_TOKEN, CANON_B_REFRESH, hours=0
    ) | {"expiresAt": int((NOW + timedelta(minutes=30)).timestamp() * 1000)}

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch_to_canonical(
            database,
            registry,
            accounts=accounts,
            store=store,
            identity=identity,
            generation=generation,
            destination="b",
            nonce="s1-bind",
        )

    detail = str(excinfo.value)
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None and excinfo.value.switch_id == switch_id
    assert excinfo.value.reason == "token_expiring_soon"
    assert "call refresh_mirror before completing" not in detail
    assert "operator-attended `claude` session" in detail
    assert _config_dir_fingerprint(b_dir) in detail and str(b_dir) not in detail
    assert f"abandon --switch-id {switch_id}" in detail

    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    outcome = await switch.abandon(switch_id, by="operator", reason="token expiring")
    assert outcome.phase == "abandoned"
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store.read(registry.get("max-a").config_dir) == _seat_credential()


@pytest.mark.parametrize(
    ("script", "failure"),
    [
        (None, "spawn_failed"),
        ("#!/bin/sh\nexit 2\n", "process_failed"),
        ("#!/bin/sh\necho '[1]'\n", "malformed_output"),
    ],
)
def test_real_runner_failures_keep_their_identity_turn_names(
    tmp_path: Path, script: str | None, failure: str
) -> None:
    """INFRA-390: the production ``SubprocessJsonCommand`` feeds
    ``turn()`` a typed ``ProbeFailed`` whose kind is the old name."""

    from hermes_orchestrator.profiles import SubprocessJsonCommand

    fake = tmp_path / "fake-claude"
    if script is not None:
        fake.write_text(script, encoding="utf-8")
        fake.chmod(0o755)

    class FakeClaude(ClaudePromptTurnIdentity):
        @staticmethod
        def command_line() -> list[str]:
            return [str(fake)]

    turn = FakeClaude(SubprocessJsonCommand(timeout_seconds=5.0)).turn(
        {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    )
    assert turn.logged_in is None and turn.failure == failure
