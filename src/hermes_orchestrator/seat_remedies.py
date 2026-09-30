"""The ONE rendering of what an operator runs when a seat-routed
project's ready reviewer channel has no exact bound Reviewer seat.

INFRA-397 correction (slice B packet 2): ``duo-check``'s
``probe_merger_seat`` and ``roles status``' review-lane seat view report
the SAME two typed states -- ``seat_unbound`` and
``seat_generation_stale``, derived by ``claude_merger_delivery.
seat_not_ready_reason`` from the deliverer's own rule -- so they must
name the same remedy in the same words. The text lived on
``duo_check.seat_not_bound_remedy`` (INFRA-417, correction c4d82b8f),
where the second reader could not reach it without dragging
``codex_rpc`` and ``channel_hub`` into a pure read. It lives here now,
in a leaf module with no orchestrator imports at all, and ``duo_check``
re-exports it under its own name so every existing caller and test is
unchanged.

The only thing the two surfaces do differ in is the command PREFIX:
``duo-check`` prints bare subcommands inside its own report, while
``roles status``' ``clearing_command`` is a line an agent copies and
runs. That is one ``prefix`` argument, never a second spelling of the
words -- :data:`CLI_PREFIX` is the launcher name ``roles status`` uses.

Why ``rotate`` and never ``bind`` (INFRA-417 correction c4d82b8f): the
command named here must SUCCEED in the state it is named for, not
merely parse. Both states are reached only with an existing
``reviewer_channels`` row, and ``SeatReviewerChannels.bind_seat_in``
refuses ``stale_channel`` for any existing channel that is not already
on the seat being named. ``rotate`` is the command that moves a ready
channel onto a different seat, so it is the one named, with the
``--expected-generation`` it requires.

With an active seat (``seat_generation_stale``) the caller holds both
its session and its WORKER generation and names the exact runnable
command. With none (``seat_unbound``) there is no session to name, so
the remedy names ``register`` first and marks what the operator fills
in.
"""

from __future__ import annotations

#: The launcher name ``roles status`` prefixes every printed command
#: with, so ``seat.clearing_command`` is a line an agent can run as-is.
#: INFRA-394 renamed the system to Harness and made ``harness`` a
#: first-class alias on the same entry point; ``hermes-orchestrator``
#: stays the printed spelling until stage 5 retires it, and this is the
#: one place that choice is made for these commands.
CLI_PREFIX = "hermes-orchestrator "

#: What the ``seat_unbound`` remedy writes where the operator must fill
#: in the session it registers, and that session's worker generation.
_SESSION_PLACEHOLDER = "<session-id>"
_PROFILE_PLACEHOLDER = "<alias>"
_GENERATION_PLACEHOLDER = "<that session's worker generation>"


def start_lane_command(project_key: str, *, prefix: str = "") -> str:
    """Launch (or probe) the project's MANAGED review lane.

    Never named without its caution: the probe matches the session id in
    the process's argv, which a hand-run Reviewer does not carry, so
    beside a live ``managed: false`` seat this launches a SECOND
    Reviewer and rotates the channel away from the working session.
    """

    return f"{prefix}start-lane --project {project_key} --lane review"


def register_command(
    project_key: str,
    *,
    session_id: str = _SESSION_PLACEHOLDER,
    profile: str = _PROFILE_PLACEHOLDER,
    prefix: str = "",
) -> str:
    """Register a hand-launched Reviewer session as the project's seat."""

    return (
        f"{prefix}reviewer-seat register --project {project_key} "
        f"--session {session_id} --profile {profile}"
    )


def rotate_command(
    project_key: str,
    session_id: str,
    generation: object,
    *,
    prefix: str = "",
) -> str:
    """Move the ready reviewer channel onto ``session_id``'s seat.

    ``generation`` is the seat's own WORKER generation (what
    ``--expected-generation`` compares against), never the channel's,
    which bumps independently on every rotation.
    """

    return (
        f"{prefix}reviewer-seat rotate --project {project_key} "
        f"--session {session_id} --expected-generation {generation}"
    )


def seat_not_bound_remedy(
    project_key: str,
    *,
    session_id: str | None = None,
    generation: int | None = None,
    prefix: str = "",
) -> str:
    """The remedy sentence for ``seat_unbound`` (no session/generation)
    or ``seat_generation_stale`` (both given). See the module docstring.
    """

    if session_id is None or generation is None:
        return (
            f"run `{start_lane_command(project_key, prefix=prefix)}`, or "
            "register a session -- "
            f"`{register_command(project_key, prefix=prefix)}` -- and "
            "rotate the channel onto it: "
            "`"
            + rotate_command(
                project_key,
                _SESSION_PLACEHOLDER,
                _GENERATION_PLACEHOLDER,
                prefix=prefix,
            )
            + "`"
        )
    return (
        f"run `{rotate_command(project_key, session_id, generation, prefix=prefix)}` "
        "to move the ready channel onto that seat (or "
        f"`{start_lane_command(project_key, prefix=prefix)}` to relaunch "
        "the seat under management)"
    )
