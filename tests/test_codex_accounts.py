"""Codex profile slots: health and rate-limit capacity per CODEX_HOME."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_accounts import (
    CODEX_CAPACITY_MODEL,
    NOT_CHATGPT_SUBSCRIPTION_REASON,
    CodexCapacity,
    CodexProfileProbe,
    parse_codex_capacity,
    record_codex_capacity,
    seed_codex_profiles,
)
from hermes_orchestrator.profiles import (
    NOT_LOGGED_IN_REASON,
    PROBE_FAILED_REASON,
    AccountRequirement,
    CapacityObservation,
    ProfileConfig,
    ProfilePool,
    ProfileRegistry,
)

NOW = datetime(2026, 9, 29, 12, tzinfo=UTC)
RESET = int((NOW + timedelta(days=3)).timestamp())


def _limits(used: int, *, reached: str | None = None) -> dict[str, Any]:
    return {
        "rateLimits": {
            "primary": {"usedPercent": used, "resetsAt": RESET},
            "secondary": None,
            "rateLimitReachedType": reached,
        }
    }


class _Reader:
    def __init__(self, by_home: Mapping[str, Any]) -> None:
        self._by_home = by_home
        self.homes: list[str] = []

    def read(self, environment: Mapping[str, str]) -> Any:
        home = environment["CODEX_HOME"]
        assert "CLAUDE_CONFIG_DIR" not in environment
        self.homes.append(home)
        outcome = self._by_home[home]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _Evidence:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], CapacityObservation] = {}

    def latest(self, alias: str, model: str) -> CapacityObservation | None:
        return self.rows.get((alias, model))


class _Database:
    """Just enough of ``db.Database`` to capture the recorded rows."""

    def __init__(self, evidence: _Evidence) -> None:
        self._evidence = evidence

    def transaction(self) -> Any:
        evidence = self._evidence

        class _Tx:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def execute(self, _sql: str, params: tuple[Any, ...]) -> None:
                alias, model, state, observed_at, resets_at, *_ = params
                evidence.rows[(alias, model)] = CapacityObservation(
                    profile_alias=alias,
                    model=model,
                    state=state,
                    source="provider_limit",
                    observed_at=datetime.fromisoformat(observed_at),
                    resets_at=(
                        None if resets_at is None else datetime.fromisoformat(resets_at)
                    ),
                )

        return _Tx()


def _registry(tmp_path: Path, *aliases: str) -> ProfileRegistry:
    return ProfileRegistry(
        (
            ProfileConfig("claude-a", tmp_path / "claude-a"),
            *(
                ProfileConfig(alias, tmp_path / alias, provider="codex")
                for alias in aliases
            ),
        )
    )


def test_capacity_parse_available_capped_and_empty() -> None:
    available = parse_codex_capacity(_limits(12))
    assert available == CodexCapacity(capped=False, used_percent=12.0, resets_at=None)

    full = parse_codex_capacity(_limits(100))
    assert full is not None and full.capped
    assert full.resets_at == datetime.fromtimestamp(RESET, UTC)

    reached = parse_codex_capacity(_limits(40, reached="primary"))
    assert reached is not None and reached.capped

    assert parse_codex_capacity({"rateLimits": {}}) is None
    assert parse_codex_capacity({}) is None


def test_probe_reads_each_slot_under_its_own_codex_home(tmp_path: Path) -> None:
    registry = _registry(tmp_path, "codex-a", "codex-b", "codex-c", "codex-d")
    reader = _Reader(
        {
            str(tmp_path / "codex-a"): ({"account": {"type": "chatgpt"}}, _limits(5)),
            str(tmp_path / "codex-b"): ({"account": None}, {}),
            str(tmp_path / "codex-c"): ({"account": {"type": "apiKey"}}, {}),
            str(tmp_path / "codex-d"): OSError("boom"),
        }
    )
    probe = CodexProfileProbe(registry, base_env={}, reader=reader, now=lambda: NOW)

    reasons = {
        a: probe.read(a).health.reason
        for a in ("codex-a", "codex-b", "codex-c", "codex-d")
    }

    assert reasons == {
        "codex-a": "eligible",
        "codex-b": NOT_LOGGED_IN_REASON,
        "codex-c": NOT_CHATGPT_SUBSCRIPTION_REASON,
        "codex-d": PROBE_FAILED_REASON,
    }
    assert probe.read("codex-a").capacity == CodexCapacity(False, 5.0, None)
    with pytest.raises(ValueError, match="not a codex profile"):
        probe.read("claude-a")


def test_seeding_records_health_only_and_census_capacity_admits(
    tmp_path: Path,
) -> None:
    """Startup seeding records HEALTH; capacity is the usage census's to
    record (INFRA-602) through ``record_codex_capacity``. Until it has,
    no Codex slot seats; once it has, the uncapped one does."""

    registry = _registry(tmp_path, "codex-a", "codex-b")
    reader = _Reader(
        {
            str(tmp_path / "codex-a"): ({"account": {"type": "chatgpt"}}, _limits(100)),
            str(tmp_path / "codex-b"): ({"account": {"type": "chatgpt"}}, _limits(30)),
        }
    )
    probe = CodexProfileProbe(registry, base_env={}, reader=reader, now=lambda: NOW)
    evidence = _Evidence()
    pool = ProfilePool(
        registry,
        now=lambda: NOW,
        capacity_evidence=evidence,
        requirements=type(
            "R",
            (),
            {"requirement": lambda self, p, lane: AccountRequirement("codex")},
        )(),
    )

    seeded = seed_codex_profiles(pool, registry, base_env={}, probe=probe)

    assert [h.eligible for h in seeded] == [True, True]
    assert evidence.rows == {}
    assert pool.acquire("proj") is None
    assert "no current codex capacity evidence" in (pool.last_refusal or "")

    # What the usage census does for each Codex slot.
    for alias in ("codex-a", "codex-b"):
        reading = probe.read(alias)
        assert reading.capacity is not None
        with _Database(evidence).transaction() as connection:
            record_codex_capacity(
                connection,
                profile_alias=alias,
                capacity=reading.capacity,
                observed_at=NOW,
            )

    assert evidence.rows[("codex-a", CODEX_CAPACITY_MODEL)].state == "capped"
    lease = pool.acquire("proj")
    assert lease is not None and lease.profile_alias == "codex-b"


def test_claude_only_registry_spawns_no_codex_probe(tmp_path: Path) -> None:
    registry = ProfileRegistry((ProfileConfig("claude-a", tmp_path / "claude-a"),))
    reader = _Reader({})
    probe = CodexProfileProbe(registry, base_env={}, reader=reader)

    assert (
        seed_codex_profiles(ProfilePool(registry), registry, base_env={}, probe=probe)
        == ()
    )
    assert reader.homes == []


def test_npm_script_resolves_to_its_native_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.codex_accounts as codex_accounts

    package = tmp_path / "lib" / "codex"
    script = package / "bin" / "codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env node\n")
    vendor = package / "node_modules/@openai/codex-darwin-arm64/vendor"
    native = vendor / "aarch64-apple-darwin/bin/codex"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"\xcf\xfa\xed\xfe")
    native.chmod(0o755)
    link = tmp_path / "bin" / "codex"
    link.parent.mkdir()
    link.symlink_to(script)
    monkeypatch.setattr(codex_accounts, "CODEX_BINARY", str(tmp_path / "missing"))
    monkeypatch.setattr(codex_accounts.shutil, "which", lambda _name: str(link))

    assert codex_accounts.resolve_codex_executable() == os.path.realpath(native)

    native.unlink()
    assert codex_accounts.resolve_codex_executable() is None
