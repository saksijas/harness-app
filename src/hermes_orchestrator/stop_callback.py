"""INFRA-291 slice A: the one composite Stop callback a managed Run
registers.

With ``CMUX_CLAUDE_HOOKS_DISABLED=1`` set for a managed launch, cmux's
``cmux-claude-wrapper`` injects nothing into ``--settings``, so the only
Stop hook a managed Run ends up with is whatever the profile's
``settings.json`` binds -- this module IS that one hook's
implementation. It reproduces, in isolation, the three Stop hooks
``cmux-claude-wrapper`` would otherwise have injected for a cmux
surface --

1. ``cmux hooks claude stop`` (SYNC, 10s timeout) -- visible
   stopped/status;
2. ``cmux hooks feed --source claude`` (ASYNC/detached, 10s bound only
   on the hand-off) -- feed telemetry;
3. ``cmux hooks claude auto-name`` (ASYNC/detached), only when
   explicitly enabled -- opt-in AI naming;

-- and then ALWAYS runs the existing intake-poll decision logic last,
unconditionally. The intake decision is the sole determinant of the
callback's outcome: no sub-action failure, timeout, exception, or
missing cmux binary ever suppresses, reorders, delays beyond its own
bounded timeout, or alters it. An intake exception is not caught here
-- it propagates to the caller, exactly like ``_intake_poll`` itself
never catches a failure of its own top-level decision logic.

Reviewer correction (packet 3): the detached hand-off used to write the
whole payload synchronously into the child's ``PIPE`` stdin with no
deadline -- a real non-reading child (e.g. one that never touches
stdin) leaves the kernel pipe buffer full once the payload exceeds its
capacity (typically 64KiB), and ``Popen.stdin.write`` then blocks the
callback itself, indefinitely, before the intake decision ever runs.
``start_new_session=True`` detaches the child's process group; it does
nothing at all for the parent's own blocking write. The hand-off is now
bounded and non-blocking by construction: the payload is written to a
private temporary file (mode 0600, created under the given ``tmp_dir``
-- the state dir's own ``tmp/`` when the caller has one -- else the
platform temp directory), the file is opened and handed to the child as
its OPEN stdin file descriptor (never a pipe the parent must feed), and
the temporary path is unlinked immediately after the child inherits
that descriptor. Unlinking does not invalidate the child's already-open
descriptor -- POSIX keeps the underlying file alive for as long as any
process holds it open -- so the child can still read the exact payload
bytes at its own pace, or never read them at all, without ever holding
this callback's own return.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_STOP_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class SubActionResult:
    """One isolated sub-action's outcome -- diagnostic only.

    Never consulted to decide the callback's own outcome: every field
    here is for observability (``hooks-verify``-adjacent diagnostics,
    logs, ``stop-callback --json`` on stderr), never for control flow
    back into the intake decision.
    """

    name: str
    ran: bool
    ok: bool
    detail: str | None
    duration_ms: int


@dataclass(frozen=True, slots=True)
class StopCallbackOutcome:
    """The callback's one decision, plus every sub-action's receipt."""

    decision_json: dict[str, object]
    sub_actions: tuple[SubActionResult, ...]


def _elapsed_ms(start: datetime, end: datetime) -> int:
    return max(0, round((end - start).total_seconds() * 1000))


def _default_runner(
    argv: list[str], *, input: bytes, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        input=input,
        capture_output=True,
        timeout=timeout,
    )


def _write_payload_tempfile(payload: bytes, tmp_dir: Path | None) -> str:
    """Persist ``payload`` to a private, 0600 temporary file.

    Created under ``tmp_dir`` (created if needed) when the caller has
    one -- ordinarily the state dir's own ``tmp/`` -- else the
    platform's default temp directory. The caller is responsible for
    unlinking the returned path once the child has inherited an open
    descriptor to it.
    """

    if tmp_dir is not None:
        tmp_dir.mkdir(parents=True, exist_ok=True)
    descriptor, path = tempfile.mkstemp(
        prefix="hermes-stop-callback-",
        dir=(str(tmp_dir) if tmp_dir is not None else None),
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
    except BaseException:
        with suppress(OSError):
            os.unlink(path)
        raise
    return path


def _default_spawn_detached(
    argv: list[str], payload: bytes, *, tmp_dir: Path | None = None
) -> None:
    """Fire-and-forget one hook command; never waited on, never blocked.

    The payload is handed to the child as an already-open stdin file
    descriptor (see :func:`_write_payload_tempfile`), never a pipe this
    process must feed -- a child that never reads its stdin therefore
    cannot hold this callback's own return. ``start_new_session=True``
    additionally detaches the child from this process's session/process
    group so it survives this callback returning. The temporary path is
    unlinked right after the child inherits the descriptor; the open
    descriptor itself stays valid for the child regardless.
    """

    path = _write_payload_tempfile(bytes(payload), tmp_dir)
    try:
        with open(path, "rb") as stdin_file:
            subprocess.Popen(
                argv,
                stdin=stdin_file,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    finally:
        with suppress(OSError):
            os.unlink(path)


def _truncate(raw: bytes | None, limit: int = 2000) -> str | None:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    return text if len(text) <= limit else text[:limit] + "…"


def run_stop_callback(
    *,
    payload: bytes,
    cmux_bin: str | None,
    auto_name: bool,
    intake: Callable[[bytes], dict[str, object]],
    managed: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    spawn_detached: Callable[[list[str], bytes], None] | None = None,
    tmp_dir: Path | None = None,
    now: Callable[[], datetime] | None = None,
) -> StopCallbackOutcome:
    """Run the composite Stop callback; ``intake`` always runs last.

    ``managed`` (reviewer correction, packet 2) gates the THREE cmux
    sub-actions below as a whole: ``True`` (the default -- every
    pre-existing caller stays unchanged) runs them exactly as before;
    ``False`` skips them entirely -- no sub-action is even recorded --
    because an UNMANAGED launch's cmux wrapper already injected the
    real stop/feed/auto-name hooks directly, so this callback then
    contributes ONLY the intake decision. This is what lets one shared
    settings.json serve both launch modes of the same profile without
    ever duplicating cmux's own effects for the unmanaged one.
    """

    run = runner if runner is not None else _default_runner
    spawn = (
        spawn_detached
        if spawn_detached is not None
        else (
            lambda argv, body: _default_spawn_detached(
                argv, body, tmp_dir=tmp_dir
            )
        )
    )
    clock = now if now is not None else (lambda: datetime.now(UTC))

    sub_actions: list[SubActionResult] = []

    # Reviewer correction (packet 2): an UNMANAGED launch's cmux
    # wrapper already injected the real stop/feed/auto-name hooks
    # directly -- this callback then contributes ONLY the intake
    # decision below, and no sub-action is even recorded (never a
    # "ran=False" diagnostic implying something was skipped -- nothing
    # here was ever this callback's responsibility for an unmanaged
    # launch in the first place).
    if managed:
        # (1) SYNC: `cmux hooks claude stop`, bounded, isolated -- its
        # failure or timeout is recorded and never propagates.
        if cmux_bin:
            start = clock()
            try:
                result = run(
                    [cmux_bin, "hooks", "claude", "stop"],
                    input=bytes(payload),
                    timeout=_STOP_TIMEOUT_SECONDS,
                )
                ok = result.returncode == 0
                sub_actions.append(
                    SubActionResult(
                        name="stop",
                        ran=True,
                        ok=ok,
                        detail=(
                            None
                            if ok
                            else _truncate(result.stderr)
                            or _truncate(result.stdout)
                            or f"exit {result.returncode}"
                        ),
                        duration_ms=_elapsed_ms(start, clock()),
                    )
                )
            except subprocess.TimeoutExpired:
                sub_actions.append(
                    SubActionResult(
                        name="stop",
                        ran=True,
                        ok=False,
                        detail=f"timed out after {_STOP_TIMEOUT_SECONDS:g}s",
                        duration_ms=_elapsed_ms(start, clock()),
                    )
                )
            except Exception as error:  # isolation boundary: never propagate
                sub_actions.append(
                    SubActionResult(
                        name="stop",
                        ran=True,
                        ok=False,
                        detail=str(error),
                        duration_ms=_elapsed_ms(start, clock()),
                    )
                )
        else:
            sub_actions.append(
                SubActionResult(
                    name="stop",
                    ran=False,
                    ok=False,
                    detail="cmux_bin is not set",
                    duration_ms=0,
                )
            )

        # (2) DETACHED: `cmux hooks feed --source claude`, never awaited.
        if cmux_bin:
            start = clock()
            try:
                spawn(
                    [cmux_bin, "hooks", "feed", "--source", "claude"],
                    bytes(payload),
                )
                sub_actions.append(
                    SubActionResult(
                        name="feed",
                        ran=True,
                        ok=True,
                        detail=None,
                        duration_ms=_elapsed_ms(start, clock()),
                    )
                )
            except Exception as error:  # isolation boundary: never propagate
                sub_actions.append(
                    SubActionResult(
                        name="feed",
                        ran=True,
                        ok=False,
                        detail=str(error),
                        duration_ms=_elapsed_ms(start, clock()),
                    )
                )
        else:
            sub_actions.append(
                SubActionResult(
                    name="feed",
                    ran=False,
                    ok=False,
                    detail="cmux_bin is not set",
                    duration_ms=0,
                )
            )

        # (3) DETACHED, opt-in only: `cmux hooks claude auto-name`.
        # Skipped entirely (no sub-action recorded) when not requested
        # -- this is a deliberate disable, never a failure of an
        # available action.
        if auto_name:
            if cmux_bin:
                start = clock()
                try:
                    spawn(
                        [cmux_bin, "hooks", "claude", "auto-name"],
                        bytes(payload),
                    )
                    sub_actions.append(
                        SubActionResult(
                            name="auto-name",
                            ran=True,
                            ok=True,
                            detail=None,
                            duration_ms=_elapsed_ms(start, clock()),
                        )
                    )
                except Exception as error:  # isolation boundary: never propagate
                    sub_actions.append(
                        SubActionResult(
                            name="auto-name",
                            ran=True,
                            ok=False,
                            detail=str(error),
                            duration_ms=_elapsed_ms(start, clock()),
                        )
                    )
            else:
                sub_actions.append(
                    SubActionResult(
                        name="auto-name",
                        ran=False,
                        ok=False,
                        detail="cmux_bin is not set",
                        duration_ms=0,
                    )
                )

    # (4) ALWAYS last, unconditional, un-suppressible: the intake
    # decision. Any exception here propagates to the caller -- mirrors
    # `_intake_poll`'s own top-level decision logic, which never
    # catches a failure of itself either.
    decision = intake(bytes(payload))

    return StopCallbackOutcome(
        decision_json=decision, sub_actions=tuple(sub_actions)
    )
