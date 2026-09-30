"""INFRA-436 slice 1: every managed lead seat launches under a context ceiling.

Measured 2026-09-22 (``docs/infra-436-diagnosis.md``): lead sessions averaged
479,037 tokens of context on every message -- 61% of the fleet's cache reads --
because the only ceiling in force was the model's own 1M window, and the mean
context of a sawtooth is the midpoint of its floor and its ceiling. These tests
drive the REAL composition path that a seat launch runs --
``_managed_launch_env`` -> ``compose_managed_resume_command`` ->
``validate_respawn_command``, and the real ``CmuxLeadSeater.ensure`` -- and
assert the BOUND (a ceiling at or below what the issue asks for, and a mean
context the measurements predict from it), never the exact spelling of a token.
"""

from __future__ import annotations

import shlex
from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import (
    AUTO_COMPACT_WINDOW_ENV,
    DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
    MAX_LEAD_CONTEXT_CEILING_TOKENS,
    MIN_LEAD_CONTEXT_CEILING_TOKENS,
    managed_resume_command_max_length,
    managed_resume_env_prefix,
    resume_command_after_managed_env_prefix,
    validate_respawn_command,
)
from hermes_orchestrator.cmux_surfaces import (
    _managed_launch_env,
    compose_managed_resume_command,
)
from hermes_orchestrator.config import PolicyConfig

# The seat fixtures and the real seater helper live with the surface
# tests; importing them by name is what makes ``bindings``/``database``
# resolvable here and keeps ONE definition of a production-shaped seat.
from tests.test_cmux_surfaces import (  # noqa: F401
    LEAD,
    SESSION,
    FakePort,
    bindings,
    database,
    demo_seat,
    seater,
)

# The restart path's own production-shaped helpers, so the respawn test
# below drives the REAL ``RestartStalledLead`` rather than a composer.
# Both modules already agree on ``SESSION``/``cell-demo``.
from tests.test_lead_restart import (
    NOW as RESTART_NOW,
)
from tests.test_lead_restart import (
    STORED_COMMAND,
    bind_lead,
    insert_registration,
    make_operation,
    root,
)
from tests.test_lead_restart import (
    FakePort as RestartPort,
)

#: What INFRA-436 asks of a lead session: ctx/msg sustained under this.
ISSUE_CONTEXT_TARGET_TOKENS = 150_000
#: The measured mean per-message context of a SUBAGENT across the live
#: fleet (7.34B cache_read over 43,157 messages). The ceiling reaches
#: the process as an environment variable, and Claude Code reads it from
#: ``process.env``, so it is process-wide and caps a lead's children
#: too -- a ceiling below this mean would force a child to compact
#: mid-task, and a compacted child has no handoff and no re-brief.
MEASURED_SUBAGENT_MEAN_CONTEXT_TOKENS = 170_107
#: The floor a compacted lead starts from, measured across five live lead
#: transcripts (first-call context of a fresh or freshly compacted session:
#: 37,061 / 55,103 / 56,861 / 58,112 tokens). The mean context of a session
#: that sawtooths between a floor and a ceiling is their midpoint -- that is
#: the relation the whole slice rests on, so the tests assert against it.
MEASURED_POST_COMPACTION_FLOOR_TOKENS = 55_000


def predicted_mean_context(ceiling: int) -> float:
    """The mean per-message context a ceiling predicts, from the measured
    floor. Replaying the real growth steps of six lead sessions under a
    150,000 ceiling produced 103,845 against this formula's 102,500."""

    return (MEASURED_POST_COMPACTION_FLOOR_TOKENS + ceiling) / 2


def test_the_policy_ceiling_is_the_one_the_policy_already_implied() -> None:
    """No new number is invented: the default ceiling is the context
    window this policy ALREADY declares for a bound model."""

    policy = PolicyConfig()

    assert policy.lead_context_ceiling_tokens == policy.context_window_tokens
    assert policy.lead_context_ceiling_tokens == DEFAULT_LEAD_CONTEXT_CEILING_TOKENS


def test_the_default_ceiling_does_not_force_a_subagent_to_compact() -> None:
    """The ceiling is PROCESS-wide -- Claude Code reads it from
    ``process.env`` and a subagent runs in the lead's own process, so it
    caps children too and no process-level mechanism can exclude them.
    The default therefore has to clear the measured subagent mean, or
    every child is compacted mid-task with no handoff to carry it."""

    assert (
        PolicyConfig().lead_context_ceiling_tokens
        >= MEASURED_SUBAGENT_MEAN_CONTEXT_TOKENS
    )


def test_the_default_ceiling_meets_the_bound_the_issue_asks_for() -> None:
    """The bound, not the number: a lead launched under the default
    ceiling is predicted to sustain a mean context below 150k."""

    assert (
        predicted_mean_context(PolicyConfig().lead_context_ceiling_tokens)
        < ISSUE_CONTEXT_TARGET_TOKENS
    )


@pytest.mark.parametrize(
    "configured",
    [
        0,
        MIN_LEAD_CONTEXT_CEILING_TOKENS,
        DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
        MAX_LEAD_CONTEXT_CEILING_TOKENS,
    ],
)
def test_the_policy_admits_exactly_what_the_launch_can_carry(configured: int) -> None:
    """Every admitted ceiling composes a launch that means what the
    configuration says: either no ceiling key at all (``0``), or the
    exact configured number, inside Claude Code's own 100k-1M range."""

    policy = PolicyConfig(lead_context_ceiling_tokens=configured)
    env = _managed_launch_env(
        Path("/profiles/max-a"),
        cmux_cli="/opt/cmux/bin/cmux",
        environ={},
        auto_compact_window=policy.lead_context_ceiling_tokens,
    )

    assert env.get(AUTO_COMPACT_WINDOW_ENV) == (str(configured) if configured else None)
    assert managed_resume_env_prefix(env) is not None


@pytest.mark.parametrize(
    "rejected",
    [
        1,
        50_000,
        MIN_LEAD_CONTEXT_CEILING_TOKENS - 1,
        MAX_LEAD_CONTEXT_CEILING_TOKENS + 1,
        10_000_000,
    ],
)
def test_a_ceiling_the_binary_would_not_honour_fails_the_load(rejected: int) -> None:
    """The silent failure this closes: Claude Code does not refuse a
    ceiling outside its own range, it means something else by it -- it
    raises a sub-100k value to 100,000, and a value past the token
    grammar composes no key at all, so the seat launches with NO
    ceiling. Either way the configuration would say one thing and the
    process would do another, so it fails the load instead."""

    import pydantic

    with pytest.raises(pydantic.ValidationError):
        PolicyConfig(lead_context_ceiling_tokens=rejected)


def test_a_managed_launch_carries_the_ceiling_it_was_given() -> None:
    """The real launch-env boundary: the ceiling reaches the process as
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, bounded by what was asked for."""

    ceiling = PolicyConfig().lead_context_ceiling_tokens
    env = _managed_launch_env(
        Path("/profiles/max-a"),
        cmux_cli="/opt/cmux/bin/cmux",
        environ={},
        auto_compact_window=ceiling,
    )

    launched = int(env[AUTO_COMPACT_WINDOW_ENV])
    assert launched <= ceiling
    assert predicted_mean_context(launched) < ISSUE_CONTEXT_TARGET_TOKENS


def test_the_stored_resume_command_carries_the_ceiling_and_still_parses() -> None:
    """The STORED command carries the ceiling, and the stored string is
    still a command this harness will accept and still parses back to
    exactly the same ``claude ...`` argv the seat identity is proven
    from. Carrying it in the string is NECESSARY; it is not sufficient
    -- see the respawn test below, which drives the path that rewrites
    it."""

    env = _managed_launch_env(
        Path("/profiles/max-a"),
        cmux_cli="/opt/cmux/bin/cmux",
        environ={},
        auto_compact_window=PolicyConfig().lead_context_ceiling_tokens,
    )

    stored = compose_managed_resume_command(None, SESSION, env)

    # Composition already validates; validating again is the respawn's
    # own check, and it must not have been pushed over the bound.
    assert validate_respawn_command(stored, what="a respawn") == stored
    assert len(stored) <= managed_resume_command_max_length()
    assert f"{AUTO_COMPACT_WINDOW_ENV}=" in stored
    argv = resume_command_after_managed_env_prefix(shlex.split(stored))
    assert argv is not None
    assert argv[0] == "claude"
    assert SESSION in argv
    assert not any(token.startswith(AUTO_COMPACT_WINDOW_ENV) for token in argv)


def _profile_registry(tmp_path: Path) -> object:
    """A real ``ProfileRegistry`` over a real profile directory -- what
    ``production_managed_launch_evidence`` resolves a seat's config
    directory and settings hash from."""

    from hermes_orchestrator.profiles import ProfileRegistry

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text("{}", encoding="utf-8")
    document = "profiles:\n" + "".join(
        f"  - alias: max-{slot}\n"
        f"    config_dir: "
        f"{config_dir if slot == 'a' else tmp_path / f'max-{slot}-config'}\n"
        for slot in "abcd"
    )
    (tmp_path / "profiles.yaml").write_text(document, encoding="utf-8")
    return ProfileRegistry.load(tmp_path / "profiles.yaml")


#: The managed env prefix a pre-INFRA-436 seat stored, and the same
#: prefix with a ceiling token -- the two shapes a live seat can be
#: restarted from.
_MANAGED_PREFIX = (
    "env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux"
)


@pytest.mark.parametrize(
    ("stored_ceiling", "policy_ceiling", "expect_ceiling"),
    [
        # A seat bound before this slice, restarted under the policy.
        (0, DEFAULT_LEAD_CONTEXT_CEILING_TOKENS, DEFAULT_LEAD_CONTEXT_CEILING_TOKENS),
        # A seat already under the ceiling, restarted: it KEEPS it.
        (
            DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
            DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
            DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
        ),
        # A raised policy reaches the seat on its next restart.
        (DEFAULT_LEAD_CONTEXT_CEILING_TOKENS, 300_000, 300_000),
        # The documented clearing command, on the restart path.
        (DEFAULT_LEAD_CONTEXT_CEILING_TOKENS, 0, 0),
    ],
)
@pytest.mark.asyncio
async def test_the_stored_resume_command_carries_the_ceiling_across_a_respawn(
    database: object,  # noqa: F811 -- the imported fixture, by name
    bindings: object,  # noqa: F811 -- the imported fixture, by name
    tmp_path: Path,
    stored_ceiling: int,
    policy_ceiling: int,
    expect_ceiling: int,
) -> None:
    """The property the name of this test claims, driven through the
    REAL ``RestartStalledLead``: a respawn does NOT resend the stored
    command, it REPLACES the stored command's managed env prefix with
    one the evidence builder rebuilds. So a ceiling survives
    ``restart-stalled-lead``/``adopt-hooks``/``restore-channel`` only if
    the production evidence builder re-derives it -- and
    ``restart-stalled-lead`` fires on a STALLED, i.e. context-heavy,
    lead, which is exactly the seat that must not lose its cap.

    Because the value is re-derived from the CURRENT policy rather than
    read back off the stored string, the same path is also how a raised
    ceiling and the documented clearing command (policy ``0``) reach a
    seat.
    """

    from hermes_orchestrator.lead_restart import production_managed_launch_evidence

    registry = _profile_registry(tmp_path)
    binding = bind_lead(bindings)  # type: ignore[arg-type]
    stored_token = (
        f" {AUTO_COMPACT_WINDOW_ENV}={stored_ceiling}" if stored_ceiling else ""
    )
    stored = f"{_MANAGED_PREFIX}{stored_token} {STORED_COMMAND}"

    port = RestartPort()
    probes = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probes["count"] += 1
        return root(4242) if probes["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,  # type: ignore[arg-type]
            session_id=SESSION,
            connected_at=RESTART_NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,  # type: ignore[arg-type]
        bindings,  # type: ignore[arg-type]
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        resume_reader=lambda _ref: stored,
        managed_launch_evidence=production_managed_launch_evidence(
            database,  # type: ignore[arg-type]
            registry,  # type: ignore[arg-type]
            cmux_cli="/opt/cmux/bin/cmux",
            auto_compact_window=policy_ceiling,
        ),
    )

    report = await operation.run("cell-demo", wait_seconds=5)

    assert report.verified is True
    [(_ref, sent)] = port.respawn_calls
    tokens = shlex.split(sent)
    carried = [
        token for token in tokens if token.startswith(f"{AUTO_COMPACT_WINDOW_ENV}=")
    ]
    assert carried == (
        [f"{AUTO_COMPACT_WINDOW_ENV}={expect_ceiling}"] if expect_ceiling else []
    )
    # Whatever the prefix became, the seat identity the respawn is
    # proven from is untouched.
    assert resume_command_after_managed_env_prefix(tokens) == tuple(
        shlex.split(STORED_COMMAND)
    )
    assert binding.generation >= 1


def test_a_launch_with_no_ceiling_stores_the_command_it_always_did() -> None:
    """The supported way to clear this: policy ``0``. The launch then
    carries no ceiling key and composes the exact command it composed
    before the ceiling existed -- byte for byte."""

    without = _managed_launch_env(
        Path("/profiles/max-a"), cmux_cli="/opt/cmux/bin/cmux", environ={}
    )
    disabled = _managed_launch_env(
        Path("/profiles/max-a"),
        cmux_cli="/opt/cmux/bin/cmux",
        environ={},
        auto_compact_window=0,
    )

    assert AUTO_COMPACT_WINDOW_ENV not in without
    assert disabled == without
    assert compose_managed_resume_command(
        None, SESSION, disabled
    ) == compose_managed_resume_command(None, SESSION, without)


@pytest.mark.parametrize("bad", ["", "abc", "-1", "16_000", "160000 ", "99999999"])
def test_an_unusable_ceiling_refuses_the_prefix_instead_of_launching_blind(
    bad: str,
) -> None:
    """A ceiling that cannot be expressed as one bare decimal token makes
    the WHOLE env prefix unexpressible, exactly as an unusable cmux binary
    path does. The caller then falls back to the plain command -- it never
    stores a half-quoted environment."""

    env = {
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/cmux/bin/cmux",
        AUTO_COMPACT_WINDOW_ENV: bad,
    }

    assert managed_resume_env_prefix(env) is None


def test_a_stored_command_without_a_ceiling_still_parses() -> None:
    """Every seat bound before this slice stored a command with no ceiling
    token. Those commands must keep parsing to the same argv, or the
    running fleet loses its seat identity the moment this lands."""

    legacy = (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux "
        f"claude --resume {SESSION} --dangerously-skip-permissions"
    )

    assert resume_command_after_managed_env_prefix(shlex.split(legacy)) == (
        "claude",
        "--resume",
        SESSION,
        "--dangerously-skip-permissions",
    )


@pytest.mark.asyncio
async def test_a_seat_created_through_the_real_seater_launches_under_the_ceiling(
    bindings: object,  # noqa: F811 -- the imported fixture, by name
) -> None:
    """Production shape: the seat is created by ``CmuxLeadSeater.ensure``
    the way the daemon creates one, and the ceiling is read back off the
    environment cmux was actually handed."""

    port = FakePort(next_refs=[LEAD])
    ceiling = PolicyConfig().lead_context_ceiling_tokens
    ensure = seater(bindings, port, auto_compact_window=ceiling)

    await ensure.ensure(**demo_seat())

    [created] = port.created
    launched = int(created["env"][AUTO_COMPACT_WINDOW_ENV])
    assert launched <= ceiling
    assert predicted_mean_context(launched) < ISSUE_CONTEXT_TARGET_TOKENS


@pytest.mark.asyncio
async def test_a_seat_created_without_a_ceiling_is_unchanged(
    bindings: object,  # noqa: F811 -- the imported fixture, by name
) -> None:
    """A seater given no ceiling hands cmux exactly the environment it
    always did -- the clearing path, proven at the seat boundary."""

    port = FakePort(next_refs=[LEAD])
    ensure = seater(bindings, port, auto_compact_window=0)

    await ensure.ensure(**demo_seat())

    [created] = port.created
    assert created["env"] == {
        "CLAUDE_CONFIG_DIR": "/profiles/max-a",
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "VITEST_BROWSER_TRACE": "off",
    }
