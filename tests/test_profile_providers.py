"""Provider-tagged profile slots: any mix of Claude and Codex accounts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.profiles import (
    AccountRequirement,
    ProfileConfig,
    ProfileHealth,
    ProfilePool,
    ProfileRegistry,
    SeatStoreLayout,
    registry_for_launch,
)
from hermes_orchestrator.role_topology import (
    DesiredTopology,
    LaneAccountRequirements,
    RoleAssignment,
    RoleTemplate,
)

NOW = datetime(2026, 9, 29, tzinfo=UTC)


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "profiles.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _healthy_pool(
    registry: ProfileRegistry, requirements: object | None = None
) -> ProfilePool:
    pool = ProfilePool(registry, now=lambda: NOW, requirements=requirements)  # type: ignore[arg-type]
    for profile in registry.all_profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


class _FixedRequirements:
    def __init__(self, table: dict[tuple[str, str], AccountRequirement]) -> None:
        self._table = table

    def requirement(self, project_key: str, lane_role: str) -> AccountRequirement:
        return self._table.get((project_key, lane_role), AccountRequirement())


def test_provider_defaults_to_claude_and_codex_is_accepted(tmp_path: Path) -> None:
    registry = ProfileRegistry.load(
        _write(
            tmp_path,
            "profiles:\n"
            "  - alias: claude-a\n    config_dir: claude-a\n"
            "  - alias: codex-a\n    config_dir: codex-a\n    provider: codex\n"
            "  - alias: codex-b\n    config_dir: codex-b\n    provider: codex\n",
        )
    )

    assert [p.provider for p in registry.all_profiles] == ["claude", "codex", "codex"]
    # Claude-only consumers read ``profiles`` and never see a Codex slot.
    assert [p.alias for p in registry.profiles] == ["claude-a"]
    assert [p.alias for p in registry.profiles_for("codex")] == ["codex-a", "codex-b"]
    assert registry.get("codex-b").provider == "codex"


def test_only_codex_accounts_is_a_valid_registry(tmp_path: Path) -> None:
    registry = ProfileRegistry.load(
        _write(
            tmp_path,
            "profiles:\n"
            "  - alias: codex-a\n    config_dir: codex-a\n    provider: codex\n"
            "  - alias: codex-b\n    config_dir: codex-b\n    provider: codex\n",
        )
    )

    assert registry.profiles == ()
    assert len(registry.all_profiles) == 2


def test_unknown_provider_and_unknown_keys_refuse(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="provider must be one of"):
        ProfileRegistry.load(
            _write(
                tmp_path,
                "profiles:\n  - alias: a\n    config_dir: a\n    provider: gemini\n",
            )
        )
    with pytest.raises(ValueError, match="may set only provider"):
        ProfileRegistry.load(
            _write(tmp_path, "profiles:\n  - alias: a\n    config_dir: a\n    x: 1\n")
        )


def test_launch_env_sets_the_providers_home_variable(tmp_path: Path) -> None:
    registry = ProfileRegistry(
        (
            ProfileConfig("claude-a", tmp_path / "claude-a"),
            ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex"),
        )
    )
    base = {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/stale", "CODEX_HOME": "/stale"}

    claude_env = registry.launch_env("claude-a", base)
    codex_env = registry.launch_env("codex-a", base)

    assert claude_env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-a")
    assert "CODEX_HOME" not in claude_env
    assert codex_env["CODEX_HOME"] == str(tmp_path / "codex-a")
    assert "CLAUDE_CONFIG_DIR" not in codex_env


def test_seat_store_layout_leaves_codex_slots_untouched(tmp_path: Path) -> None:
    codex = ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex")
    slots = ProfileRegistry((ProfileConfig("claude-a", tmp_path / "claude-a"), codex))
    layout = SeatStoreLayout(slots, enabled=True, seat_root=tmp_path / "seats")

    launched = registry_for_launch(slots, layout)

    assert launched.get("codex-a") == codex
    assert launched.get("claude-a").config_dir == layout.launch_dir("claude-a")
    assert launched.get("claude-a").config_dir != slots.get("claude-a").config_dir


def test_pool_without_requirements_never_seats_a_codex_account(tmp_path: Path) -> None:
    registry = ProfileRegistry(
        (
            ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex"),
            ProfileConfig("claude-a", tmp_path / "claude-a"),
        )
    )
    pool = _healthy_pool(registry)

    lease = pool.acquire("proj")

    assert lease is not None and lease.profile_alias == "claude-a"


@pytest.mark.parametrize(
    ("mix", "lanes", "expected"),
    [
        # 1 Claude + 1 Codex: the lead on Claude, the reviewer on Codex.
        (
            [("claude-a", "claude"), ("codex-a", "codex")],
            [("development", "claude"), ("review", "codex")],
            ["claude-a", "codex-a"],
        ),
        # 2 Codex: both lanes on Codex.
        (
            [("codex-a", "codex"), ("codex-b", "codex")],
            [("development", "codex"), ("review", "codex")],
            ["codex-a", "codex-b"],
        ),
        # 1 Codex + 2 Claude: two Claude leads, one Codex reviewer.
        (
            [("claude-a", "claude"), ("codex-a", "codex"), ("claude-b", "claude")],
            [("development", "claude"), ("harness", "claude"), ("review", "codex")],
            ["claude-a", "claude-b", "codex-a"],
        ),
        # 2 Claude.
        (
            [("claude-a", "claude"), ("claude-b", "claude")],
            [("development", "claude"), ("review", "claude")],
            ["claude-a", "claude-b"],
        ),
    ],
)
def test_pool_seats_each_lane_on_its_providers_accounts(
    tmp_path: Path,
    mix: list[tuple[str, str]],
    lanes: list[tuple[str, str]],
    expected: list[str],
) -> None:
    registry = ProfileRegistry(
        tuple(
            ProfileConfig(alias, tmp_path / alias, provider=provider)  # type: ignore[arg-type]
            for alias, provider in mix
        )
    )
    requirements = _FixedRequirements(
        {("proj", lane): AccountRequirement(provider) for lane, provider in lanes}
    )
    pool = _healthy_pool(registry, requirements)

    seated = []
    for lane, _provider in lanes:
        lease = pool.acquire("proj", lane)
        assert lease is not None, pool.last_refusal
        seated.append(lease.profile_alias)

    assert seated == expected


def test_a_missing_provider_is_named_in_the_refusal(tmp_path: Path) -> None:
    registry = ProfileRegistry((ProfileConfig("max-a", tmp_path / "max-a"),))
    requirements = _FixedRequirements({("proj", "review"): AccountRequirement("codex")})
    pool = _healthy_pool(registry, requirements)

    assert pool.acquire("proj", "review") is None
    assert pool.last_refusal is not None
    assert "is a codex account" in pool.last_refusal


def test_replacement_stays_on_the_lanes_provider(tmp_path: Path) -> None:
    registry = ProfileRegistry(
        (
            ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex"),
            ProfileConfig("claude-a", tmp_path / "claude-a"),
            ProfileConfig("codex-b", tmp_path / "codex-b", provider="codex"),
        )
    )
    requirements = _FixedRequirements(
        {("proj", "development"): AccountRequirement("codex")}
    )
    pool = _healthy_pool(registry, requirements)
    lease = pool.acquire("proj")
    assert lease is not None and lease.profile_alias == "codex-a"

    assert pool.eligible_replacements("proj", "codex-a") == ("codex-b",)
    replacement = pool.reserve_replacement("proj", "codex-a")
    assert replacement is not None and replacement.profile_alias == "codex-b"


def _template(
    name: str, kind: str, runtime: str, constraint: str | None
) -> RoleTemplate:
    return RoleTemplate(
        name=name,
        kind=kind,
        purpose=name,
        runtime=runtime,
        model="m",
        role_package="p",
        profile_constraint=constraint,
    )


def _assignment(
    project_key: str | None, role: str, kind: str, lane_role: str
) -> RoleAssignment:
    return RoleAssignment(
        project_key=project_key,
        role=role,
        kind=kind,
        required=True,
        lane_role=lane_role,
    )


def test_lane_requirements_follow_the_topology() -> None:
    topology = DesiredTopology(
        version=2,
        templates={
            "lead": _template("lead", "implementer", "claude-code", "max-*"),
            "pinned": _template("pinned", "implementer", "claude-code", "max-d"),
            "codex-merger": _template("codex-merger", "merger", "codex", None),
            "hermes": _template("hermes", "orchestrator", "hermes", None),
        },
        assignments=(
            _assignment("ao", "lead", "implementer", "development"),
            _assignment("ao", "codex-merger", "merger", "merger"),
            _assignment("pr2", "pinned", "implementer", "development"),
            _assignment(None, "hermes", "orchestrator", "orchestrator"),
        ),
        defaults={"merger": "codex-merger"},
    )
    lanes = LaneAccountRequirements(topology)

    assert lanes.requirement("ao", "development") == AccountRequirement("claude")
    assert lanes.requirement("ao", "review") == AccountRequirement("codex")
    # A template's seat pin never narrows the pool: the account grant
    # (INFRA-587) chooses the account, the topology only the provider.
    assert lanes.requirement("pr2", "development") == AccountRequirement("claude")
    # Not assigned explicitly: completed from ``defaults:``.
    assert lanes.requirement("pr2", "review") == AccountRequirement("codex")
    # Not described at all: any Claude account, as before tagging.
    assert lanes.requirement("pr2", "harness") == AccountRequirement()
    assert LaneAccountRequirements(None).requirement("x", "development") == (
        AccountRequirement()
    )


def test_provider_match_and_the_infra_579_constraint_compose(tmp_path: Path) -> None:
    """The lane's provider narrows first (LaneAccountRequirements); the
    template's ``profile_constraint`` narrows within it (INFRA-579)."""

    registry = ProfileRegistry(
        (
            ProfileConfig("max-a", tmp_path / "max-a"),
            ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex"),
            ProfileConfig("codex-b", tmp_path / "codex-b", provider="codex"),
        )
    )
    requirements = _FixedRequirements(
        {
            ("p", "review"): AccountRequirement("codex"),
            ("q", "review"): AccountRequirement("codex"),
        }
    )
    pool = _healthy_pool(registry, requirements)

    lease = pool.acquire("p", "review", profile_constraint="codex-b")

    assert lease is not None and lease.profile_alias == "codex-b"
    # A constraint that only a wrong-provider account satisfies seats
    # nothing: the provider match is never bypassed.
    assert pool.acquire("q", "review", profile_constraint="max-*") is None
