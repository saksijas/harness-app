"""Tests for hermes_orchestrator.provider_routes (INFRA-192).

Mirrors tests/test_profiles.py: a four-profile YAML fixture in tmp_path
plus a RecordingCommand fake for run_json. No network, no real claude
subprocess, no operator ~/.claude* directories or real config/*.yaml.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.claude import FABLE_CAP_FALLBACK
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.provider_routes import (
    BEDROCK,
    FIRST_PARTY_MAX,
    MAX_ROUTE_SCRUBBED_KEYS,
    SESSION_CAP_FALLBACK,
    SESSION_WINDOW_MAX,
    ProviderProbe,
    ProviderRoute,
    ProviderRoutes,
    classify,
    launch,
    parse_banner_reset,
    parse_fable_capacity,
    parse_limit_reset,
    resolve_executable,
    session_reset_horizon,
    shell_init,
)


def test_parse_fable_capacity_accepts_exact_success() -> None:
    result = parse_fable_capacity(
        "CAPACITY_OK\n", now=datetime(2026, 9, 2, 5, tzinfo=UTC)
    )

    assert result.state == "available"
    assert result.resets_at is None


def test_parse_fable_capacity_uses_provider_reset_clock() -> None:
    result = parse_fable_capacity(
        "You've hit your Fable 5 limit · resets 12:20am (America/Chicago)",
        now=datetime(2026, 9, 2, 5, 5, tzinfo=UTC),
    )

    assert result.state == "capped"
    assert result.resets_at == datetime(2026, 9, 2, 5, 20, tzinfo=UTC)
    assert result.limit_kind == "fable"


def test_parse_fable_capacity_monthly_spend_records_no_horizon() -> None:
    # INFRA-180: the exact live surface text. It DOES contain a
    # parseable "resets 12:20am (America/Chicago)" clock, but that
    # clock names the unrelated session limit, not the monthly-spend
    # cap, so it must never become resets_at -- only a newer
    # authoritative provider observation clears a monthly-spend cap.
    result = parse_fable_capacity(
        "You've hit your monthly spend limit · your session limit "
        "resets 12:20am (America/Chicago) · /usage-credits to adjust "
        "your monthly spend limit.",
        now=datetime(2026, 9, 2, 5, 5, tzinfo=UTC),
    )

    assert result.state == "capped"
    assert result.resets_at is None
    assert result.limit_kind == "monthly_spend"
    assert "account action" in result.detail


def test_parse_fable_capacity_refuses_unknown_or_horizonless_failures() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="unrecognized"):
        parse_fable_capacity("network unavailable", now=now)
    # A session/usage cap names no weekly-Fable horizon and must not
    # borrow the conservative Fable fallback; with no usable reset it is
    # refused (INFRA-382 acceptance: a missing reset never rotates).
    with pytest.raises(ValueError, match="no usable reset"):
        parse_fable_capacity("You've hit your usage limit", now=now)


# INFRA-382 correction 423324f1 packet 2: parse_fable_capacity recognized
# exact session-limit text but always returned limit_kind=None (the
# generic non-"fable" match branch), so the real provider-probe
# --fable-capacity inserted it directly into the literal model='fable'
# slot the weekly-Fable/monthly-spend families share instead of its own
# 'fable:session' dimension. Session text must come back typed
# limit_kind="session", with INFRA-402's single clamped session horizon
# (provider_routes.session_reset_horizon) -- never the generic match
# branch's ``limit_kind="fable" if kind == "fable" else None``.
def test_parse_fable_capacity_session_limit_returns_typed_session_kind() -> None:
    now = datetime(2026, 9, 18, 18, 0, tzinfo=UTC)  # 1:00pm America/Chicago

    result = parse_fable_capacity(
        "You've hit your session limit · resets 1:50pm (America/Chicago)",
        now=now,
    )

    assert result.state == "capped"
    assert result.limit_kind == "session"
    assert result.resets_at == datetime(2026, 9, 18, 18, 50, tzinfo=UTC)


def test_parse_fable_capacity_session_limit_on_stderr_is_still_typed_session() -> None:
    now = datetime(2026, 9, 18, 18, 0, tzinfo=UTC)

    result = parse_fable_capacity(
        "",
        stderr="You've hit your session limit · resets 1:50pm (America/Chicago)\n",
        now=now,
    )

    assert result.state == "capped"
    assert result.limit_kind == "session"
    assert result.resets_at == datetime(2026, 9, 18, 18, 50, tzinfo=UTC)


def test_parse_fable_capacity_session_limit_clamps_an_elapsed_clock() -> None:
    """INFRA-382-on-402: a STALE session banner, re-read after its own
    quoted reset passed, resolves as TOMORROW's occurrence -- the false
    ~22h50m cap. Under INFRA-402's single policy that horizon is outside
    the session window, so the cap takes the flat hour instead: still a
    typed session limit (never a refusal, never an ~22h horizon)."""

    # 3:00pm America/Chicago: the quoted 1:50pm reset already elapsed
    # over an hour ago.
    now = datetime(2026, 9, 18, 20, 0, tzinfo=UTC)

    result = parse_fable_capacity(
        "You've hit your session limit · resets 1:50pm (America/Chicago)",
        now=now,
    )

    assert result.state == "capped"
    assert result.limit_kind == "session"
    assert result.resets_at == now + SESSION_CAP_FALLBACK
    assert result.resets_at is not None
    assert result.resets_at - now <= SESSION_WINDOW_MAX


def test_parse_fable_capacity_session_limit_with_no_reset_is_refused() -> None:
    """INFRA-382 acceptance: a session cap that quotes no usable reset
    is not proof of a cap, so the probe refuses it (as on main) instead
    of inventing a flat-hour horizon."""

    now = datetime(2026, 9, 18, 18, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="no usable reset"):
        parse_fable_capacity("You've hit your session limit", now=now)


# INFRA-302: the live generic terminal outcome both exhausted classic
# seats showed. It names the Fable family but no version and no reset,
# so it maps to the same conservative one-week cap the managed
# stream-event path already applies (cells._FABLE_CAP_FALLBACK).
GENERIC_FABLE_LIMIT = "You've reached your Fable limit."


def test_parse_fable_capacity_generic_fable_limit_applies_weekly_fallback() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    result = parse_fable_capacity(GENERIC_FABLE_LIMIT, now=now)

    assert result.state == "capped"
    assert result.limit_kind == "fable"
    assert result.resets_at == now + FABLE_CAP_FALLBACK
    assert result.resets_at == datetime(2026, 9, 9, 5, tzinfo=UTC)
    assert "no reset" in result.detail


def test_parse_fable_capacity_provider_reset_beats_weekly_fallback() -> None:
    now = datetime(2026, 9, 2, 5, 5, tzinfo=UTC)

    result = parse_fable_capacity(
        "You've reached your Fable limit · resets 12:20am (America/Chicago)",
        now=now,
    )

    assert result.state == "capped"
    assert result.limit_kind == "fable"
    assert result.resets_at == datetime(2026, 9, 2, 5, 20, tzinfo=UTC)
    assert result.resets_at < now + FABLE_CAP_FALLBACK


# INFRA-302 (observed live): outside a neutral cwd the probe's stdout is
# the exact protocol reply while a project-local permission warning
# lands on stderr. stdout is the protocol; stderr is diagnostics only.
PERMISSION_WARNING = (
    "Warning: project-local .claude/settings.json permissions were ignored "
    "because --dangerously-skip-permissions is set\n"
)


def test_parse_fable_capacity_stdout_protocol_ignores_diagnostic_stderr() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    result = parse_fable_capacity("CAPACITY_OK\n", stderr=PERMISSION_WARNING, now=now)

    assert result.state == "available"
    assert result.resets_at is None


def test_parse_fable_capacity_stderr_never_makes_bad_stdout_healthy() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    # The pre-INFRA-302 concatenation would have refused this as
    # unrecognized; separated streams must still refuse it.
    with pytest.raises(ValueError, match="unrecognized"):
        parse_fable_capacity("", stderr=PERMISSION_WARNING, now=now)
    with pytest.raises(ValueError, match="unrecognized"):
        parse_fable_capacity(
            "CAPACITY_OK plus trailing prose", stderr=PERMISSION_WARNING, now=now
        )
    # stderr saying CAPACITY_OK is not the protocol reply.
    with pytest.raises(ValueError, match="unrecognized"):
        parse_fable_capacity("", stderr="CAPACITY_OK\n", now=now)


def test_parse_fable_capacity_limit_prose_on_stderr_is_still_a_cap() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    result = parse_fable_capacity("", stderr=GENERIC_FABLE_LIMIT + "\n", now=now)

    assert result.state == "capped"
    assert result.limit_kind == "fable"
    assert result.resets_at == now + FABLE_CAP_FALLBACK


def test_parse_fable_capacity_auth_failure_stays_refused_with_diagnostics() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="unrecognized"):
        parse_fable_capacity(
            "", stderr="Not logged in · Please run /login\n", now=now
        )


# INFRA-302 (merger correction packet 4): CAPACITY_OK stdout with a recognized
# limit on stderr is contradictory evidence and must be refused.
def test_parse_fable_capacity_rejects_capacity_ok_with_fable_limit_stderr() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="contradictory"):
        parse_fable_capacity(
            "CAPACITY_OK\n", stderr=GENERIC_FABLE_LIMIT, now=now
        )


def test_parse_fable_capacity_rejects_capacity_ok_with_monthly_spend_stderr() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="contradictory"):
        parse_fable_capacity(
            "CAPACITY_OK\n",
            stderr=(
                "You've hit your monthly spend limit · your session limit "
                "resets 12:20am (America/Chicago) · /usage-credits to adjust "
                "your monthly spend limit."
            ),
            now=now,
        )


def test_parse_fable_capacity_accepts_capacity_ok_with_benign_stderr() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    result = parse_fable_capacity(
        "CAPACITY_OK\n",
        stderr=(
            "Warning: project-local .claude/settings.json permissions were ignored "
            "because --dangerously-skip-permissions is set\n"
        ),
        now=now,
    )

    assert result.state == "available"
    assert result.resets_at is None


# INFRA-302 (merger correction packet 3): parse_limit_reset extracts the
# provider-quoted exact reset from a Fable-family limit line.
def test_parse_limit_reset_returns_none_for_non_fable_limits() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    # Generic Fable line with no reset returns None (no reset time).
    assert parse_limit_reset(GENERIC_FABLE_LIMIT, now=now) is None
    # Monthly-spend limit returns None (wrong family).
    assert (
        parse_limit_reset(
            "You've hit your monthly spend limit · your session limit "
            "resets 12:20am (America/Chicago) · /usage-credits",
            now=now,
        )
        is None
    )
    # Session limit (unrelated family) returns None.
    assert parse_limit_reset("You've hit your usage limit", now=now) is None


def test_parse_limit_reset_extracts_exact_reset_from_fable_line() -> None:
    now = datetime(2026, 8, 26, 0, 0, tzinfo=UTC)

    reset = parse_limit_reset(
        "You've reached your Fable limit · resets 12:20am (America/Chicago)",
        now=now,
    )

    assert reset == datetime(2026, 8, 26, 5, 20, tzinfo=UTC)


def test_parse_limit_reset_raises_on_unknown_timezone() -> None:
    now = datetime(2026, 9, 2, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="unknown timezone"):
        parse_limit_reset(
            "You've reached your Fable limit · resets 12:20am (Unknown/Zone)",
            now=now,
        )


# INFRA-382-on-402: the ONE session horizon policy. The bug INFRA-382
# packet 3 found -- parse_limit_reset/_resolve_reset silently rolling an
# elapsed session clock forward to "tomorrow", a false ~22h50m cap (a
# stale footer captured before 1:50pm America/Chicago, inspected at 3pm
# the same day) -- is solved by BOUNDING the horizon to the session
# window rather than by refusing: every stale quote below is still a
# limit, and none of them can ever exceed SESSION_WINDOW_MAX. A banner
# that quotes NO usable reset never gets a horizon at all (INFRA-382
# acceptance: a missing reset does not rotate).
SESSION_RESET_TEXT = "You've hit your session limit · resets 1:50pm (America/Chicago)"


def _session_horizon(text: str, *, now: datetime) -> datetime:
    return session_reset_horizon(parse_banner_reset(text, now=now), now=now)


def test_session_horizon_is_the_exact_reset_when_still_future() -> None:
    # 2026-09-18T18:00:00Z == 1:00pm America/Chicago (CDT, UTC-5):
    # still 50 minutes ahead of the quoted 1:50pm reset.
    now = datetime(2026, 9, 18, 18, 0, tzinfo=UTC)

    assert _session_horizon(SESSION_RESET_TEXT, now=now) == datetime(
        2026, 9, 18, 18, 50, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("text", "now"),
    [
        # 3:00pm America/Chicago: the quoted 1:50pm reset elapsed over an
        # hour ago, so it re-reads as 1:50pm TOMORROW (the ~22h50m bug).
        (SESSION_RESET_TEXT, datetime(2026, 9, 18, 20, 0, tzinfo=UTC)),
        # Exactly 1:50pm America/Chicago: the boundary itself is never
        # "still future", so it also re-reads as tomorrow.
        (SESSION_RESET_TEXT, datetime(2026, 9, 18, 18, 50, tzinfo=UTC)),
        # A stale DAYTIME clock: 12:06pm read against "resets 12:05am".
        (
            "You've hit your session limit · resets 12:05am (America/Chicago)",
            datetime(2026, 9, 18, 17, 6, tzinfo=UTC),
        ),
    ],
)
def test_session_horizon_clamps_every_stale_quote(text: str, now: datetime) -> None:
    horizon = _session_horizon(text, now=now)

    assert horizon == now + SESSION_CAP_FALLBACK
    assert horizon - now <= SESSION_WINDOW_MAX


@pytest.mark.parametrize(
    "text",
    [
        # No reset clause at all.
        "You've hit your session limit",
        # A zone ``zoneinfo`` cannot resolve.
        "You've hit your session limit · resets 1:50pm (Mars/Olympus)",
        # Two reset clauses: ambiguous, so no instant is quoted.
        "You've hit your session limit · resets 1:50pm (America/Chicago) "
        "or resets 2:00pm (America/Chicago)",
    ],
)
def test_session_banner_with_no_usable_reset_gets_no_horizon(text: str) -> None:
    now = datetime(2026, 9, 18, 18, 0, tzinfo=UTC)

    assert parse_banner_reset(text, now=now) is None
    with pytest.raises(ValueError, match="no usable reset"):
        parse_fable_capacity(text, now=now)


def test_session_horizon_crosses_local_midnight_correctly() -> None:
    # 2026-09-18T04:57:00Z == 11:57pm America/Chicago on 2026-09-17
    # (CDT, UTC-5): a reset quoted as 12:05am is 8 minutes away on the
    # other side of local midnight -- inside the session window, so it
    # is taken exactly.
    now = datetime(2026, 9, 18, 4, 57, tzinfo=UTC)

    assert _session_horizon(
        "You've hit your session limit · resets 12:05am (America/Chicago)",
        now=now,
    ) == datetime(2026, 9, 18, 5, 5, tzinfo=UTC)


@pytest.fixture
def profile_config(tmp_path: Path) -> Path:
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
    return path


@pytest.fixture
def registry(profile_config: Path) -> ProfileRegistry:
    return ProfileRegistry.load(profile_config)


class RecordingCommand:
    def __init__(self, result: dict[str, object]) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        self.calls.append((command, env))
        return self.result


class FailingCommand:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        raise self.error


def _write_providers_yaml(
    tmp_path: Path,
    *,
    filename: str = "providers.yaml",
    default_max_alias: str = "max-a",
    with_bedrock: bool = True,
    bedrock_config_dir: Path | None = None,
    aws_profile: str | None = "work",
    aws_region: str | None = "us-east-1",
    claude_executable: str | None = None,
) -> Path:
    path = tmp_path / filename
    lines = [f"default_max_alias: {default_max_alias}\n"]
    if claude_executable is not None:
        lines.append(f"claude_executable: {claude_executable}\n")
    if with_bedrock:
        config_dir = bedrock_config_dir or (tmp_path / ".claude-bedrock")
        lines.append("bedrock:\n")
        lines.append(f"  config_dir: {config_dir}\n")
        if aws_profile is not None:
            lines.append(f"  aws_profile: {aws_profile}\n")
        if aws_region is not None:
            lines.append(f"  aws_region: {aws_region}\n")
    path.write_text("".join(lines), encoding="utf-8")
    return path


@pytest.fixture
def routes(tmp_path: Path, registry: ProfileRegistry) -> ProviderRoutes:
    return ProviderRoutes.load(_write_providers_yaml(tmp_path), registry)


@pytest.fixture
def routes_no_bedrock(tmp_path: Path, registry: ProfileRegistry) -> ProviderRoutes:
    path = _write_providers_yaml(
        tmp_path, with_bedrock=False, filename="no-bedrock.yaml"
    )
    return ProviderRoutes.load(path, registry)


# --- 1. ProviderRoutes.load --------------------------------------------------


def test_load_names_order_with_and_without_bedrock(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    no_bedrock_path = _write_providers_yaml(
        tmp_path, with_bedrock=False, filename="no-bedrock.yaml"
    )
    no_bedrock_routes = ProviderRoutes.load(no_bedrock_path, registry)
    with_bedrock_routes = ProviderRoutes.load(_write_providers_yaml(tmp_path), registry)

    assert no_bedrock_routes.bedrock_configured is False
    assert no_bedrock_routes.names == ("default", "max-a", "max-b", "max-c", "max-d")
    assert with_bedrock_routes.bedrock_configured is True
    assert with_bedrock_routes.names == (
        "default",
        "max-a",
        "max-b",
        "max-c",
        "max-d",
        "bedrock",
    )


def test_relative_bedrock_config_dir_resolves_against_yaml_parent(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    path = tmp_path / "providers-relative.yaml"
    path.write_text(
        "default_max_alias: max-a\nbedrock:\n  config_dir: relative-bedrock-dir\n",
        encoding="utf-8",
    )

    routes = ProviderRoutes.load(path, registry)

    expected = (tmp_path / "relative-bedrock-dir").resolve(strict=False)
    assert routes.route("bedrock").config_dir == expected


def test_load_refuses_malformed_configurations(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    bedrock_dir = tmp_path / ".claude-bedrock"
    collide_dir = tmp_path / ".claude-max-a"
    cases = [
        (
            "bad-top-key.yaml",
            "default_max_alias: max-a\nextra_key: 1\n",
            "unsupported keys",
        ),
        (
            "bad-bedrock-key.yaml",
            f"default_max_alias: max-a\nbedrock:\n  config_dir: {bedrock_dir}\n"
            "  extra: 1\n",
            "unsupported keys",
        ),
        (
            "missing-alias.yaml",
            "claude_executable: /usr/local/bin/claude\n",
            "default_max_alias",
        ),
        ("unknown-alias.yaml", "default_max_alias: max-z\n", "unknown profile alias"),
        (
            "colliding-config-dir.yaml",
            f"default_max_alias: max-a\nbedrock:\n  config_dir: {collide_dir}\n",
            "must not be a Claude Max profile",
        ),
        (
            "spaced-profile.yaml",
            f"default_max_alias: max-a\nbedrock:\n  config_dir: {bedrock_dir}\n"
            f'  aws_profile: "has space"\n',
            "plain AWS name",
        ),
        (
            "bad-region.yaml",
            f"default_max_alias: max-a\nbedrock:\n  config_dir: {bedrock_dir}\n"
            f'  aws_region: "not a region"\n',
            "plain AWS name",
        ),
    ]
    for filename, content, match in cases:
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            ProviderRoutes.load(path, registry)


def test_bedrock_aws_profile_rejects_credential_shaped_value(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    path = _write_providers_yaml(tmp_path, aws_profile="AKIAFAKEPLACEHOLDER1")

    with pytest.raises(ValueError, match="plain AWS name"):
        ProviderRoutes.load(path, registry)


# --- 2. route() and metadata() -----------------------------------------------


def test_route_unknown_and_unconfigured_bedrock_raise(
    routes: ProviderRoutes, routes_no_bedrock: ProviderRoutes
) -> None:
    with pytest.raises(ValueError, match="unknown"):
        routes.route("Not A Route")
    with pytest.raises(ValueError, match="not configured"):
        routes_no_bedrock.route("bedrock")


def test_route_kind_subscription_and_metadata(
    routes: ProviderRoutes, registry: ProfileRegistry
) -> None:
    default_route = routes.route("default")
    bedrock_route = routes.route("bedrock")

    assert default_route.kind == FIRST_PARTY_MAX
    assert default_route.subscription is True
    assert default_route.config_dir == registry.get(routes.default_max_alias).config_dir
    assert bedrock_route.kind == BEDROCK
    assert bedrock_route.subscription is False

    metadata = {entry["route"]: entry for entry in routes.metadata()}
    assert metadata["bedrock"]["subscription"] is False
    assert metadata["default"]["subscription"] is True
    for entry in metadata.values():
        assert set(entry) == {
            "route",
            "kind",
            "subscription",
            "config_dir",
            "aws_profile",
            "aws_region",
        }


# --- 3. launch_env for the Max routes -----------------------------------------


def test_launch_env_max_routes(
    routes: ProviderRoutes, registry: ProfileRegistry
) -> None:
    base = {key: "placeholder" for key in MAX_ROUTE_SCRUBBED_KEYS}
    base["PATH"] = "/usr/bin"
    base["HOME"] = "/home/placeholder"
    base["CLAUDE_CONFIG_DIR"] = "/somewhere/else"

    for name in ("default", "max-a", "max-b", "max-c", "max-d"):
        env = routes.launch_env(name, base)
        alias = routes.default_max_alias if name == "default" else name
        assert env["CLAUDE_CONFIG_DIR"] == str(registry.get(alias).config_dir)
        assert env["CLAUDE_CONFIG_DIR"] != "/somewhere/else"
        assert env["PATH"] == "/usr/bin"
        assert env["HOME"] == "/home/placeholder"
        for key in MAX_ROUTE_SCRUBBED_KEYS:
            assert key not in env


# --- 4. cwd independence -------------------------------------------------------


def test_launch_env_is_independent_of_cwd(
    routes: ProviderRoutes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subdir = tmp_path / "sub"
    subdir.mkdir()
    base_root = {"PATH": "/usr/bin", "PWD": str(tmp_path)}
    base_sub = {"PATH": "/usr/bin", "PWD": str(subdir)}

    monkeypatch.chdir(tmp_path)
    env_from_root = routes.launch_env("max-a", base_root)
    monkeypatch.chdir(subdir)
    env_from_sub = routes.launch_env("max-a", base_sub)

    # PWD is an unrelated key passed through as-is (it legitimately differs
    # here); the route itself must never differ by directory.
    assert env_from_root["CLAUDE_CONFIG_DIR"] == env_from_sub["CLAUDE_CONFIG_DIR"]
    assert env_from_root["PWD"] == str(tmp_path)
    assert env_from_sub["PWD"] == str(subdir)


def test_launch_env_never_consults_getcwd(
    routes: ProviderRoutes, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise() -> str:
        raise AssertionError("launch_env must not call os.getcwd")

    monkeypatch.setattr("os.getcwd", _raise)

    assert routes.launch_env("max-a", {"PATH": "/usr/bin"})["CLAUDE_CONFIG_DIR"]


# --- 5. Bedrock route env ------------------------------------------------------


def test_bedrock_launch_env_strips_overrides_and_static_credentials(
    routes: ProviderRoutes,
) -> None:
    base = {
        "PATH": "/usr/bin",
        "ANTHROPIC_API_KEY": "placeholder",
        "ANTHROPIC_AUTH_TOKEN": "placeholder",
        "ANTHROPIC_BASE_URL": "https://placeholder.example",
        "AWS_ACCESS_KEY_ID": "placeholder",
        "AWS_SECRET_ACCESS_KEY": "placeholder",
        "AWS_SESSION_TOKEN": "placeholder",
        "AWS_BEARER_TOKEN_BEDROCK": "placeholder",
    }
    bedrock_route = routes.route("bedrock")

    env = routes.launch_env("bedrock", base)

    assert env["CLAUDE_CONFIG_DIR"] == str(bedrock_route.config_dir)
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["AWS_PROFILE"] == bedrock_route.aws_profile
    assert env["AWS_REGION"] == bedrock_route.aws_region
    assert env["AWS_DEFAULT_REGION"] == bedrock_route.aws_region
    assert env["PATH"] == "/usr/bin"
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
    ):
        assert key not in env


def test_bedrock_launch_env_omits_aws_selection_keys_when_unconfigured(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    path = _write_providers_yaml(tmp_path, aws_profile=None, aws_region=None)
    routes = ProviderRoutes.load(path, registry)

    env = routes.launch_env("bedrock", {"PATH": "/usr/bin"})

    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    for key in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        assert key not in env


# --- 6. classify ----------------------------------------------------------------


_MAX_ROUTE = ProviderRoute(name="max-a", kind=FIRST_PARTY_MAX, config_dir=Path("/x"))
_BEDROCK_ROUTE = ProviderRoute(name="bedrock", kind=BEDROCK, config_dir=Path("/y"))
_MAX_OK = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "subscriptionType": "max",
}
_BEDROCK_OK = {"loggedIn": True, "authMethod": "third_party", "apiProvider": "bedrock"}


@pytest.mark.parametrize(
    ("route", "status", "reason", "ok"),
    [
        (_MAX_ROUTE, _MAX_OK, "first_party_max", True),
        (
            _MAX_ROUTE,
            {**_MAX_OK, "apiProvider": "bedrock", "authMethod": "third_party"},
            "max_route_reports_bedrock",
            False,
        ),
        (
            _MAX_ROUTE,
            {**_MAX_OK, "apiProvider": "vertex", "authMethod": "third_party"},
            "max_route_reports_vertex",
            False,
        ),
        (
            _MAX_ROUTE,
            {**_MAX_OK, "subscriptionType": "pro"},
            "not_max_subscription",
            False,
        ),
        (_MAX_ROUTE, {**_MAX_OK, "loggedIn": False}, "not_logged_in", False),
        (_BEDROCK_ROUTE, _BEDROCK_OK, "bedrock", True),
        (
            _BEDROCK_ROUTE,
            {**_BEDROCK_OK, "apiProvider": "firstParty", "authMethod": "claude.ai"},
            "bedrock_route_reports_subscription",
            False,
        ),
        (
            _BEDROCK_ROUTE,
            {**_BEDROCK_OK, "subscriptionType": "max"},
            "bedrock_route_reports_subscription",
            False,
        ),
        (
            _BEDROCK_ROUTE,
            {**_BEDROCK_OK, "apiProvider": "vertex"},
            "bedrock_route_reports_vertex",
            False,
        ),
    ],
)
def test_classify(
    route: ProviderRoute, status: dict[str, object], reason: str, ok: bool
) -> None:
    verdict = classify(route, status)

    assert verdict.ok is ok
    assert verdict.reason == reason


# --- 7. ProviderProbe.check ------------------------------------------------------


def test_probe_check_env_matches_route(routes: ProviderRoutes) -> None:
    base_env = {"PATH": "/usr/bin", "CLAUDE_CODE_USE_BEDROCK": "1"}
    max_command = RecordingCommand(_MAX_OK)
    max_health = ProviderProbe(routes, max_command, base_env=base_env).check("max-a")
    assert max_health.ok is True
    assert max_command.calls[0][0] == ["claude", "auth", "status", "--json"]
    assert max_command.calls[0][1] == routes.launch_env("max-a", base_env)
    assert "CLAUDE_CODE_USE_BEDROCK" not in max_command.calls[0][1]

    bedrock_command = RecordingCommand(_BEDROCK_OK)
    bedrock_base = {"PATH": "/usr/bin"}
    bedrock_probe = ProviderProbe(routes, bedrock_command, base_env=bedrock_base)
    bedrock_health = bedrock_probe.check("bedrock")
    assert bedrock_health.ok is True
    assert bedrock_command.calls[0][1]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert bedrock_command.calls[0][1] == routes.launch_env("bedrock", bedrock_base)


def test_check_all_covers_every_route_name(routes: ProviderRoutes) -> None:
    probe = ProviderProbe(
        routes, RecordingCommand(_MAX_OK), base_env={"PATH": "/usr/bin"}
    )

    results = probe.check_all()

    assert tuple(result.route for result in results) == routes.names


def test_probe_check_reports_probe_failed_on_command_errors(
    routes: ProviderRoutes,
) -> None:
    for error in (subprocess.CalledProcessError(1, ["claude"]), ValueError("bad")):
        probe = ProviderProbe(
            routes, FailingCommand(error), base_env={"PATH": "/usr/bin"}
        )
        health = probe.check("max-a")
        assert health.ok is False
        assert health.reason == "probe_failed"


def test_route_health_as_record_has_only_documented_keys_and_no_identity(
    routes: ProviderRoutes,
) -> None:
    status = {
        **_MAX_OK,
        "email": "placeholder@example.com",
        "orgName": "placeholder-org",
    }
    probe = ProviderProbe(routes, RecordingCommand(status), base_env={})

    record = probe.check("max-a").as_record()

    assert set(record) == {
        "route",
        "kind",
        "ok",
        "reason",
        "reported_provider",
        "reported_auth_method",
    }
    assert "email" not in json.dumps(record)
    assert "placeholder@example.com" not in json.dumps(record)


# --- 8. launch ---------------------------------------------------------------------


def test_launch_refuses_on_mismatch_without_leaking_env(routes: ProviderRoutes) -> None:
    probe = ProviderProbe(
        routes, RecordingCommand(_BEDROCK_OK), base_env={"PATH": "/usr/bin"}
    )
    base_env = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "placeholder-secret"}
    calls: list[tuple[str, list[str], dict[str, str]]] = []

    code, message = launch(
        routes,
        "max-a",
        ["--flag"],
        base_env=base_env,
        executable="claude",
        probe=probe,
        execve=lambda *args: calls.append(args),
    )

    assert code == 3
    assert "max-a" in message
    assert "max_route_reports_bedrock" in message
    assert "placeholder-secret" not in message
    assert calls == []


def test_launch_unknown_route_returns_2(routes: ProviderRoutes) -> None:
    probe = ProviderProbe(routes, RecordingCommand({}), base_env={})

    code, message = launch(
        routes, "not-a-route", [], base_env={}, executable="claude", probe=probe
    )

    assert code == 2
    assert "not-a-route" in message


def test_launch_success_execs_exactly_once_with_route_launch_env(
    routes: ProviderRoutes,
) -> None:
    base_env = {"PATH": "/usr/bin"}
    probe = ProviderProbe(routes, RecordingCommand(_MAX_OK), base_env=base_env)
    calls: list[tuple[str, list[str], dict[str, str]]] = []

    code, message = launch(
        routes,
        "max-a",
        ["--flag", "value"],
        base_env=base_env,
        executable="claude",
        probe=probe,
        execve=lambda *args: calls.append(args),
    )

    assert code == 0
    assert message == ""
    expected_env = routes.launch_env("max-a", base_env)
    assert calls == [("claude", ["claude", "--flag", "value"], expected_env)]


# --- 9. resolve_executable -----------------------------------------------------------


def test_resolve_executable_prefers_configured_and_expands_tilde(
    tmp_path: Path, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    path = _write_providers_yaml(tmp_path, claude_executable="~/bin/claude")
    routes = ProviderRoutes.load(path, registry)

    resolved = resolve_executable(routes, which=lambda _name: None)

    assert resolved == str(tmp_path / "bin" / "claude")


def test_resolve_executable_via_which(routes: ProviderRoutes) -> None:
    resolved = resolve_executable(routes, which=lambda name: f"/usr/local/bin/{name}")
    assert resolved == "/usr/local/bin/claude"

    with pytest.raises(ValueError, match="not found on PATH"):
        resolve_executable(routes, which=lambda _name: None)


# --- 10. shell_init -------------------------------------------------------------------


def test_shell_init_defines_forwarding_functions_for_every_route(
    routes: ProviderRoutes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTINEL_SECRET", "placeholder-secret-value")

    snippet = shell_init(routes, ["/opt/hermes tools/launch", "--flag"])

    for name in ("default", "max-a", "max-b", "max-c", "max-d", "bedrock"):
        function = "claude" if name == "default" else f"claude-{name}"
        assert f"{function}() {{" in snippet
        assert f"claude-launch --route {name}" in snippet
    assert "'/opt/hermes tools/launch' --flag" in snippet
    assert "$PWD" not in snippet
    assert "case " not in snippet
    assert "placeholder-secret-value" not in snippet


def test_shell_init_omits_bedrock_function_when_not_configured(
    routes_no_bedrock: ProviderRoutes,
) -> None:
    snippet = shell_init(routes_no_bedrock, ["hermes-orchestrator"])

    assert "claude-bedrock() {" not in snippet
    assert "claude() {" in snippet


@pytest.mark.parametrize('suffix', [
    ' · resets someday',
    ' · resets 12:20am (America/Chicago) · resets 1:20am (America/Chicago)',
    ' · your session limit resets 12:20am (America/Chicago)',
])
def test_fable_exact_reset_refuses_malformed_or_unrelated_clocks(suffix):
    from hermes_orchestrator.provider_routes import parse_limit_reset

    with pytest.raises(ValueError):
        parse_limit_reset("You've reached your Fable limit" + suffix,
                          now=datetime(2026, 8, 26, tzinfo=UTC))


@pytest.mark.parametrize('diagnostic', [
    "You've reached your Fable limit.",
    "You've hit your monthly spend limit.",
    'Authentication failed',
])
def test_healthy_probe_refuses_conflicting_diagnostics(diagnostic):
    with pytest.raises(ValueError):
        parse_fable_capacity('CAPACITY_OK', stderr=diagnostic,
                             now=datetime(2026, 8, 26, tzinfo=UTC))


@pytest.mark.parametrize("failure", [False, True])
def test_launch_enters_canonical_cwd_and_restores_on_return(routes, tmp_path, failure):
    original = Path.cwd()
    destination = tmp_path.resolve()
    base_env = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "must-be-scrubbed"}
    probe = ProviderProbe(routes, RecordingCommand(_MAX_OK), base_env=base_env)
    calls = []

    def execute(executable, argv, env):
        calls.append((Path.cwd(), argv, env))
        if failure:
            raise OSError("exec failed")

    def run():
        return launch(
            routes,
            "max-a",
            ["--resume", "session"],
            base_env=base_env,
            executable="claude",
            probe=probe,
            execve=execute,
            cwd=destination,
        )

    if failure:
        with pytest.raises(OSError):
            run()
    else:
        assert run() == (0, "")
    assert Path.cwd() == original
    assert calls == [
        (
            destination,
            ["claude", "--resume", "session"],
            routes.launch_env("max-a", base_env),
        )
    ]


@pytest.mark.parametrize("kind", ["relative", "missing", "symlink"])
def test_launch_refuses_unproven_cwd(routes, tmp_path, kind):
    cwd = Path("relative") if kind == "relative" else tmp_path / "missing"
    if kind == "symlink":
        cwd.symlink_to(tmp_path, target_is_directory=True)
    calls = []
    probe = ProviderProbe(routes, RecordingCommand(_MAX_OK), base_env={})
    result = launch(
        routes,
        "max-a",
        [],
        base_env={},
        executable="claude",
        probe=probe,
        cwd=cwd,
        execve=lambda *args: calls.append(args),
    )
    assert result[0] == 2
    assert calls == []


# --- INFRA-402: the reset instant a usage-limit banner quotes --------------

_MONTHLY_BANNER = (
    "You've hit your monthly spend limit · raise it at "
    "claude.ai/settings/usage?from=cc_cli_limit_message · your session "
    "limit resets 3:10pm (America/Chicago)"
)


def test_banner_reset_is_the_next_local_occurrence_in_utc() -> None:
    from hermes_orchestrator.provider_routes import parse_banner_reset

    # 13:00 CDT on 2026-09-20: 3:10pm is still ahead the same local day.
    now = datetime(2026, 9, 20, 18, 0, tzinfo=UTC)

    assert parse_banner_reset(_MONTHLY_BANNER, now=now) == datetime(
        2026, 9, 20, 20, 10, tzinfo=UTC
    )
    assert parse_banner_reset(
        "You've hit your session limit · resets 6:20pm (America/Chicago)", now=now
    ) == datetime(2026, 9, 20, 23, 20, tzinfo=UTC)


def test_banner_reset_uses_the_zones_own_calendar_day_across_a_day_boundary() -> None:
    """01:00Z on 2026-09-21 is still 20:00 on 2026-09-20 in Chicago:
    ``resets 9pm`` is one hour away (the LOCAL 20th), never the UTC
    date's 9pm a day later; and a clock the local day has already
    passed rolls to the local 21st."""

    from hermes_orchestrator.provider_routes import parse_banner_reset

    now = datetime(2026, 9, 21, 1, 0, tzinfo=UTC)

    assert parse_banner_reset(
        "You've hit your session limit · resets 9pm (America/Chicago)", now=now
    ) == datetime(2026, 9, 21, 2, 0, tzinfo=UTC)
    assert parse_banner_reset(_MONTHLY_BANNER, now=now) == datetime(
        2026, 9, 21, 20, 10, tzinfo=UTC
    )
    # Exactly the quoted instant has already arrived: the NEXT one.
    assert parse_banner_reset(
        "You've hit your session limit · resets 8:00pm (America/Chicago)", now=now
    ) == datetime(2026, 9, 22, 1, 0, tzinfo=UTC)


def test_banner_reset_is_dst_safe_in_both_directions() -> None:
    """The next day's wall clock, not +24h: across the 2026-11-01
    fall-back the gap between two 6:20pm readings is 25 hours, across
    the 2026-03-08 spring-forward it is 23."""

    from hermes_orchestrator.provider_routes import parse_banner_reset

    banner = "You've hit your session limit · resets 6:20pm (America/Chicago)"

    # 23:00 CDT on 2026-10-31 (UTC-5); 6:20pm on 11-01 is CST (UTC-6).
    assert parse_banner_reset(
        banner, now=datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    ) == datetime(2026, 11, 2, 0, 20, tzinfo=UTC)
    # 23:00 CST on 2026-03-07 (UTC-6); 6:20pm on 03-08 is CDT (UTC-5).
    assert parse_banner_reset(
        banner, now=datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
    ) == datetime(2026, 3, 8, 23, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        # A banner with no reset clause is still a limit; it quotes no instant.
        "You've hit your monthly spend limit",
        "You've hit your session limit",
        # A clock with no zone, an unknown zone, a malformed clock.
        "You've hit your session limit · resets 6:20pm",
        "You've hit your session limit · resets 6:20pm (Mars/Olympus)",
        "You've hit your session limit · resets 13:75pm (America/Chicago)",
        # Two reset clauses: ambiguous.
        "You've hit your monthly spend limit · your session limit resets "
        "3:10pm (America/Chicago) · your weekly limit resets 9:00am "
        "(America/Chicago)",
        # Prose that merely mentions a banner is not a limit line at all.
        "failed: Agent terminated early due to an API error: You've hit your "
        "session limit · resets 6:20pm (America/Chicago)",
        "The session limit resets 6:20pm (America/Chicago).",
    ],
)
def test_banner_reset_is_none_without_exactly_one_usable_reset(text: str) -> None:
    from hermes_orchestrator.provider_routes import parse_banner_reset

    now = datetime(2026, 9, 20, 18, 0, tzinfo=UTC)

    assert parse_banner_reset(text, now=now) is None


def test_banner_reset_rejoins_a_zone_broken_by_a_wrapped_row() -> None:
    from hermes_orchestrator.provider_routes import parse_banner_reset

    assert parse_banner_reset(
        "You've hit your session limit · resets 6:20pm (America/Chi cago)",
        now=datetime(2026, 9, 20, 18, 0, tzinfo=UTC),
    ) == datetime(2026, 9, 20, 23, 20, tzinfo=UTC)


def test_banner_reset_refuses_a_naive_clock() -> None:
    from hermes_orchestrator.provider_routes import parse_banner_reset

    with pytest.raises(ValueError):
        parse_banner_reset(_MONTHLY_BANNER, now=datetime(2026, 9, 20, 18, 0))
