"""INFRA-388: the independent launcher of the credential-renewal native
refresh trigger's OS child (the "native supervisor").

:class:`~hermes_orchestrator.credential_renewal.CredentialRenewal`
journals a durable ``invocation_window_ends_at`` and promises every
successor that no predecessor process can begin, continue or land an
effect past the ABSOLUTE deadline inside that window. This module is
what makes that promise true without depending on the owning process --
or on ANY single process -- staying alive and scheduled.

It is a stdlib-only script (``psutil`` is used when importable, never
required for correctness of a kill) launched BY FILE PATH, never
``-m``::

    python <resolved path of this file> \\
        --deadline <ISO-8601 UTC> --spawn-file <path> \\
        [--status-file <path> --status-nonce <hex>] \\
        [--owner-fence-dir <snapshot dir>] \\
        [--source-config-dir <live source dir> \\
         --expect-grant-version <digest> --expect-account <fingerprint> \\
         --expect-directory-identity <digest>] \\
        -- <argv...>

Process chain (correction 0f0fd0fc, second pass -- the earlier
supervisor -> trampoline -> exec-gate chain is REPLACED by this shorter
one; ``docs/infra-388-credential-renewal.md`` carries the full
interval-by-interval enforcer table)::

    owner --Popen--> SUPERVISOR --Popen--> GATE --execvp--> native child
                          |                (one pid, one pgid, one record)
                          +------Popen--> WATCHDOG (independent sibling)

* **One recorded process group.** The GATE is started with
  ``start_new_session=True`` (``pgid == pid``), blocked reading one go
  byte. Its identity is written to ``--spawn-file`` ONCE, before the
  final live check and before go, and is never rewritten: ``execvp``
  keeps pid, pgid and session, so the record names the native child's
  whole group for the entire time anything native can run. Every
  enforcer kills that ONE group, unconditionally, by ``killpg``.
* **No intermediate stage.** The supervisor is the gate's direct parent
  and waits for it itself, bounded by the absolute deadline; there is
  no process between them whose stall could defeat the bound.
* **More than one independent enforcer at the absolute deadline.**
  (1) the supervisor ``killpg``s the recorded group AT the deadline;
  (2) the WATCHDOG -- its own session, armed (ready byte received)
  BEFORE go is written -- ``killpg``s the same group at the same
  absolute deadline whether or not the supervisor is alive, stopped or
  killed; (3) the gate arms a kernel interval timer
  (``setitimer(ITIMER_REAL)``, preserved across ``execve``, default
  action terminate) for the leader itself -- best effort only, since a
  child may reset it. After the window, a successor's
  :func:`~hermes_orchestrator.profiles.recover_predecessor_launch`
  kills the same recorded groups again and PROVES them dead before it
  may authorize anything.
* **Group death is proven at group level.** Never "the leader is gone":
  ``killpg(pgid, 0)`` raising ``ESRCH`` (or, where the platform reports
  a group holding only unreaped zombies differently, an enumeration
  finding no live member) -- see :func:`group_is_gone`. The group is
  ``killpg``'d on EVERY exit path, including after the leader exits by
  itself, so a same-group descendant never outlives the invocation.
* **The verdict travels out of band.** The child's own exit code is
  never passed through: the supervisor's exit code is one of the
  ``EXIT_*`` values below (a child's non-zero exit is always
  :data:`EXIT_CHILD_FAILED`), and the authoritative outcome -- with the
  child's real return code -- is the ``--status-file`` JSON document
  (``outcome``, ``nonce``, ``child_returncode``). A caller that finds no
  status for ITS nonce must read that as "unclassified: an effect may
  still land", never as a failure that spawned nothing.
* **No outcome claims an enforcement that did not happen.**
  :data:`EXIT_DEADLINE_PASSED` is returned only after the recorded
  group is proven dead; :data:`EXIT_DEADLINE_UNENFORCED` (plus a durable
  ``unenforced.json`` marker a successor blocks on) whenever that proof
  could not be obtained.

I1 ordering is unchanged: invocation fence (the owner's, in the DB) ->
verified snapshot -> durable records (``supervisor.json``, the lock
file's pgid, ``spawn.json``, ``watchdog.json``) -> FINAL live identity
check -> clock re-check -> go. The native child always runs against the
SNAPSHOT directory (``argv``'s own ``CLAUDE_CONFIG_DIR``); the live
check only ever decides WHETHER to release it.

The exclusive ``fcntl.flock`` on ``<owner-fence-dir>/.owner.lock`` is
held from before the owner-fence marker re-check until go has been
written: a successor's recovery takes the SAME lock before it removes
the marker, so a predecessor either already holds it (the successor
waits, kills the recorded holder, then kills by record) or finds the
marker gone under it (:data:`EXIT_SNAPSHOT_FENCED`, nothing spawned).

Test-only flags (absent in every real invocation) pause this process at
an exact seam: ``--pause-before-lock`` (before anything durable),
``--pause-before-check`` (after ``supervisor.json``/lock, before the
marker re-check) and ``--pause-after-spawn`` (the gate exists, its
record does not yet).

Known limitation, scoped honestly: ``killpg`` reaches every descendant
that STAYS in the recorded process group. A descendant that calls
``setsid()``/``setpgid()`` itself leaves the group and is reached by no
enforcer here; the native CLI does not daemonize, and the adoption CAS
plus the invocation fence (never this kill) are what keep such an
escapee's result from being adopted.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover - present in every real deployment
    psutil = None  # type: ignore[assignment]

# -- outcome vocabulary ------------------------------------------------------
#
# The supervisor's exit code is ALWAYS one of these (or an interpreter
# crash code below 100, which a caller must treat as unclassified). A
# native child's own exit code is never passed through (critique I-2):
# it is carried only in the status file's ``child_returncode``.

#: The native child ran and exited by itself with code 0 before the
#: deadline; its recorded group was then killed and proven dead.
EXIT_COMPLETED = 0

#: ``execvp`` of the native command failed inside the gate: nothing
#: native ever executed (the out-of-band replacement for the shell-style
#: 126/127 a child could otherwise have collided with).
EXIT_EXEC_FAILED = 122

#: The native child ran and exited by itself with a NON-ZERO code (or
#: died of a signal this launcher did not send at the deadline); its
#: group was killed and proven dead. The real code is in the status.
EXIT_CHILD_FAILED = 123

#: Spawned, and the recorded process group is PROVEN dead at the
#: absolute deadline: this pass killed it (or found it already gone)
#: and ``killpg(pgid, 0)`` reported no such group. Never returned on a
#: kill that was merely attempted.
EXIT_DEADLINE_PASSED = 124

#: Nothing native ever executed: the deadline had passed before go, the
#: watchdog could not be armed, the go pipe was already broken, or the
#: gate itself declined (its own clock re-check) -- reported by the gate
#: over its close-on-exec report pipe, never inferred from an exit code.
EXIT_NEVER_SPAWNED = 125

#: The final live identity check found the source reassigned: the gate
#: was killed before go, nothing native executed.
EXIT_SOURCE_DRIFT = 126

#: The owner-fence marker was gone under this process's own lock: a
#: successor has reclaimed the snapshot. Nothing was spawned.
EXIT_SNAPSHOT_FENCED = 127

#: The recorded group could NOT be proven dead within the bounded wait
#: after the kill. The opposite of :data:`EXIT_DEADLINE_PASSED`: an
#: effect may still land. A durable ``unenforced.json`` marker is
#: written beside the owner fence so a successor has something to block
#: on. Callers map this -- and every unclassified exit -- to "no
#: settlement, no adoption, evidence retained".
EXIT_DEADLINE_UNENFORCED = 128

OUTCOME_COMPLETED = "completed"
OUTCOME_EXEC_FAILED = "exec_failed"
OUTCOME_DEADLINE_KILLED = "deadline_killed"
OUTCOME_NEVER_SPAWNED = "never_spawned"
OUTCOME_SOURCE_DRIFT = "source_drift"
OUTCOME_SNAPSHOT_FENCED = "snapshot_fenced"
OUTCOME_UNENFORCED = "unenforced"

#: How long a killer polls for the recorded GROUP to be proven dead
#: after ``SIGKILL`` (re-sending it each poll). ``SIGKILL`` cannot be
#: blocked, so this only ever covers kernel reap latency.
GROUP_DEATH_WAIT_SECONDS = 4.0
_GROUP_DEATH_POLL_SECONDS = 0.02
#: How long the supervisor drains the killed child's pipes before it
#: stops caring about them (only an escaped descendant can hold them).
_DRAIN_WAIT_SECONDS = 1.0
#: Critique I-3: the worst-case time the supervisor needs AFTER the
#: absolute deadline before it has written its verdict and exited --
#: drain, group-death proof, marker and status writes. A caller's own
#: margin must exceed this (``profiles.SupervisedJsonCommand`` enforces
#: it) or it would pre-empt the very verdict it is waiting for.
POST_DEADLINE_BOUND_SECONDS = _DRAIN_WAIT_SECONDS + GROUP_DEATH_WAIT_SECONDS + 1.0
#: Slack when classifying "the leader died of a signal AT the deadline"
#: (the gate's own interval timer fires a hair before this process's
#: wait does).
_DEADLINE_SIGNAL_SLACK_SECONDS = 1.0
#: ``create_time`` comparison tolerance, and the sentinel recorded when
#: no trustworthy creation time could be read (treated as unverifiable:
#: a killer then kills unconditionally rather than skipping).
_CREATE_TIME_TOLERANCE_SECONDS = 2.0
UNKNOWN_CREATE_TIME = 0.0
_WATCHDOG_POLL_SECONDS = 0.1
#: The supervisor's own wait re-reads the wall clock at least this often.
_WAIT_SLICE_SECONDS = 0.5

#: Kept in sync with ``hermes_orchestrator.profiles`` (this module is
#: stdlib-only and imports nothing from the package).
_OWNER_MARKER_NAME = ".owner"
_OWNER_LOCK_NAME = ".owner.lock"
_SUPERVISOR_RECORD_NAME = "supervisor.json"
WATCHDOG_RECORD_NAME = "watchdog.json"
UNENFORCED_MARKER_NAME = "unenforced.json"

_PAUSE_MAX_WAIT_SECONDS = 60.0
_PAUSE_POLL_SECONDS = 0.02

#: The sentinel encoded for "no credential" / "no login artifact".
_NO_VALUE = "none"

#: The single byte that releases the gate (and the byte the watchdog
#: sends once armed). Any other outcome on those pipes -- EOF, a dead
#: writer -- means "never execute".
_GO_BYTE = b"\x01"
#: The gate's out-of-band reports over its close-on-exec report pipe: a
#: successful ``execvp`` closes the pipe with NOTHING written.
_REPORT_DECLINED = b"N"
_REPORT_EXEC_FAILED = b"E"


def parse_deadline(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _sha256_16(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _credential_version(access_token: str) -> str:
    return _sha256_16(access_token)


def identity_fingerprint(value: str) -> str:
    """Correction 7d27115f packet 1: the SAME non-reversible fingerprint
    rule as :func:`hermes_orchestrator.account_switch._identity_fingerprint`
    -- factored here, stdlib-only, so this file needs no package import."""

    return _sha256_16(value)


def grant_version(credential: dict[str, object] | None) -> str | None:
    """Correction 7d27115f packet 1: the SAME digest rule as
    :func:`hermes_orchestrator.account_switch._grant_version` -- factored
    here, stdlib-only. ``None`` without a usable access token."""

    if not credential or not credential.get("accessToken"):
        return None
    refresh = credential.get("refreshToken")
    refresh_digest = _sha256_16(str(refresh)) if refresh else ""
    material = "|".join(
        (
            _credential_version(str(credential["accessToken"])),
            "1" if refresh else "0",
            refresh_digest,
        )
    )
    return _sha256_16(material)


def _keychain_service(config_dir: Path) -> str:
    return "Claude Code-credentials-" + hashlib.sha256(
        str(config_dir).encode("utf-8")
    ).hexdigest()[:8]


def read_live_credential(config_dir: Path) -> dict[str, object] | None:
    """Correction 7d27115f packet 1: reads the LIVE store exactly as
    ``hermes_orchestrator.account_switch.
    SecurityCommandCredentialStore.read`` does -- the same
    ``security find-generic-password`` idiom, the same
    service-name derivation -- but stdlib-only (``subprocess`` +
    ``hashlib`` + ``json``), so this module needs no package import.
    ``None`` on any failure (no item, unreadable, malformed): read-only,
    never raises."""

    account = os.environ.get("USER", "")
    service = _keychain_service(config_dir)
    try:
        completed = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-a",
                account,
                "-w",
                "-s",
                service,
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    oauth = value.get("claudeAiOauth") if isinstance(value, dict) else None
    return dict(oauth) if isinstance(oauth, dict) else None


def read_live_login_account_uuid(config_dir: Path) -> str | None:
    """Correction 7d27115f packet 1: reads ``oauthAccount.accountUuid``
    from ``<config_dir>/.claude.json`` exactly as
    ``hermes_orchestrator.account_switch.ClaudeJsonUsageCache.
    read_login_account_uuid`` does -- stdlib-only, plain file I/O."""

    try:
        raw = (config_dir / ".claude.json").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    account = document.get("oauthAccount")
    if not isinstance(account, dict):
        return None
    value = account.get("accountUuid")
    return value if isinstance(value, str) and value else None


def directory_identity_fingerprint(path: Path) -> str:
    """Sol correction c7fe139d packet 1(B): the PHYSICAL identity of the
    directory at ``path`` -- its resolved realpath together with its
    ``(st_dev, st_ino)`` -- fingerprinted the same non-reversible way as
    every other identity fact this module compares. Distinct from
    :func:`grant_version`/:func:`identity_fingerprint` (the credential's
    and the login artifact's own content): this catches a FILE-LEVEL
    swap of the directory itself (a symlink retarget, or the same path
    recreated as a different inode) that leaves the grant version and
    account fingerprint of whatever now lives there unchanged from what
    was expected only by coincidence. ``None``/unreadable path becomes
    the sentinel :data:`_NO_VALUE`, exactly like the other two facts."""

    try:
        real = os.path.realpath(str(path))
        stat_result = os.stat(real)
    except OSError:
        return _NO_VALUE
    material = f"{real}:{stat_result.st_dev}:{stat_result.st_ino}"
    return _sha256_16(material)


def live_source_identity(source_config_dir: Path) -> tuple[str, str]:
    """Correction 7d27115f packet 1: the LIVE source's current
    ``(grant_version, account_fingerprint)``, encoded so ``None`` (no
    credential / no login artifact) becomes the sentinel :data:`_NO_VALUE`
    -- comparable directly against ``--expect-grant-version``/
    ``--expect-account`` without a separate "was anything expected at
    all" branch."""

    version = grant_version(read_live_credential(source_config_dir))
    account_uuid = read_live_login_account_uuid(source_config_dir)
    fingerprint = identity_fingerprint(account_uuid) if account_uuid else None
    return version or _NO_VALUE, fingerprint or _NO_VALUE




# -- durable records ---------------------------------------------------------


def _fsync_directory(directory: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_json_atomic(path: Path, record: dict[str, object]) -> None:
    """Write-then-rename, DURABLY: the temporary file is fsynced before
    the rename and the directory after it, so a power loss can leave the
    old content or the new one -- never an empty or truncated record a
    successor would have to read as permanently malformed."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_directory(path.parent)


def _write_spawn_record(
    path: Path,
    *,
    pid: int,
    pgid: int,
    create_time: float,
    deadline: str,
    argv: list[str],
) -> None:
    _write_json_atomic(
        path,
        {
            "pid": pid,
            "pgid": pgid,
            "create_time": create_time,
            "deadline": deadline,
            "argv": argv,
        },
    )


def _write_supervisor_record(
    path: Path, *, pid: int, pgid: int, create_time: float
) -> None:
    """Written as this process's FIRST action, before any check: a
    successor's evidence that a supervisor may exist. (The gate and the
    watchdog lead their OWN groups; this record names only the
    supervisor itself.)"""

    _write_json_atomic(path, {"pid": pid, "pgid": pgid, "create_time": create_time})


def write_unenforced_marker(
    directory: Path,
    *,
    reason: str,
    written_by: str,
    pid: int | None = None,
    pgid: int | None = None,
    create_time: float | None = None,
    deadline: str | None = None,
    spawn_record_absent: bool = False,
) -> None:
    """Critique C3: the durable "the deadline may NOT have been
    enforced" marker. While it exists a successor's recovery must PROVE
    the recorded group dead (from the identity embedded here, or from
    ``spawn.json``) after the window has elapsed; with no usable
    identity at all it stays refused until an operator resolves it.
    Never overwrites an existing marker's identity with a weaker one.

    ``spawn_record_absent`` is set ONLY by the owner, and only when --
    AFTER it has reaped its supervisor -- no ``spawn.json`` exists at
    all (absent, never merely unparseable). ``spawn.json`` is written
    before go and only by that supervisor, so this is the durable fact
    "go was never written and never can be": an unreleased gate can
    only read EOF. It lets a successor converge without an operator
    after a supervisor that died before it recorded anything."""

    path = directory / UNENFORCED_MARKER_NAME
    record: dict[str, object] = {
        "reason": reason,
        "written_by": written_by,
        "written_at": time.time(),
        "pid": pid,
        "pgid": pgid,
        "create_time": create_time,
        "deadline": deadline,
        "spawn_record_absent": bool(spawn_record_absent) and pid is None,
    }
    if pid is None:
        with contextlib.suppress(OSError, ValueError):
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("pid") is not None:
                return
    _write_json_atomic(path, record)


def _wait_for_sentinel(path: Path | None) -> None:
    if path is None:
        return
    deadline = time.monotonic() + _PAUSE_MAX_WAIT_SECONDS
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(_PAUSE_POLL_SECONDS)


def _acquire_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _write_lock_pgid(fd: int, pgid: int, create_time: float) -> None:
    """The supervisor's OWN ``pgid`` (and, second token, its creation
    time) as the plain-text content of ``.owner.lock``, written UNDER
    THE LOCK before any check: a third, non-JSON source of killable
    evidence a successor consults when the structured records are
    malformed. Never authoritative on its own."""

    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{pgid} {create_time!r}".encode("ascii"))
        os.fsync(fd)


def read_lock_file_identity(lock_path: Path) -> tuple[int, float] | None:
    """``(pgid, create_time)`` from the lock file's plain text, or
    ``None`` on absence/parse failure. A single-integer file (no
    creation time) yields :data:`UNKNOWN_CREATE_TIME` -- unverifiable,
    so a killer fails toward killing."""

    try:
        tokens = lock_path.read_text(encoding="utf-8").split()
    except OSError:
        return None
    if not tokens:
        return None
    try:
        pgid = int(tokens[0])
    except ValueError:
        return None
    create_time = UNKNOWN_CREATE_TIME
    if len(tokens) > 1:
        with contextlib.suppress(ValueError):
            create_time = float(tokens[1])
    return pgid, create_time


def read_lock_file_pgid(lock_path: Path) -> int | None:
    identity = read_lock_file_identity(lock_path)
    return identity[0] if identity is not None else None


def _release_lock(fd: int | None) -> None:
    if fd is None:
        return
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def _process_create_time(pid: int) -> float:
    """The TRUE creation time of ``pid`` (independent of how long this
    caller was paused before asking), or :data:`UNKNOWN_CREATE_TIME`
    when it cannot be read -- never "now", which a pause would turn
    into a value that fails verification and SKIPS a kill."""

    if psutil is not None:
        with contextlib.suppress(Exception):
            return float(psutil.Process(pid).create_time())
    return UNKNOWN_CREATE_TIME


# -- the one kill primitive every enforcer shares ------------------------------


def _leader_pid_reused(pid: int, create_time: float) -> bool:
    """``True`` only when ``pid`` is alive AND verifiably a DIFFERENT
    process than the recorded one. The kernel never hands out a pid
    while a process group with that id still exists, so a reused leader
    pid proves the ORIGINAL group is entirely gone -- and that a
    ``killpg`` now would hit an unrelated group. Anything unverifiable
    (no ``psutil``, no recorded creation time, a zombie, any error) is
    ``False``: fail toward killing."""

    if psutil is None or create_time <= UNKNOWN_CREATE_TIME:
        return False
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
        live = float(process.create_time())
    except Exception:
        return False
    return abs(live - create_time) >= _CREATE_TIME_TOLERANCE_SECONDS


def _no_live_member(pgid: int) -> bool:
    """Enumerate: ``True`` when no NON-ZOMBIE process belongs to group
    ``pgid``. Needed because a group holding only unreaped zombies does
    not report ``ESRCH`` on every platform (macOS answers ``EPERM``;
    Linux answers success). ``False`` when it cannot be decided."""

    if psutil is None:
        return False
    try:
        pids = psutil.pids()
    except Exception:
        return False
    for pid in pids:
        try:
            if os.getpgid(pid) != pgid:
                continue
        except OSError:
            continue  # gone, or a zombie the platform no longer resolves
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                continue
        except psutil.NoSuchProcess:
            continue
        except Exception:
            return False
        return False
    return True


def group_is_gone(pid: int, pgid: int, create_time: float) -> bool:
    """Critique I-1: GROUP death, never leader liveness. ``True`` only
    when no live process can still be in the recorded group:
    ``killpg(pgid, 0)`` says ``ESRCH``; or the leader pid has verifiably
    been reused (the original group cannot exist any more); or an
    enumeration finds no live member (zombie-only group)."""

    if _leader_pid_reused(pid, create_time):
        return True
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return _no_live_member(pgid)


def kill_group(pid: int, pgid: int, create_time: float) -> None:
    """``SIGKILL`` the WHOLE recorded group, unconditionally -- alive
    leader or not (a same-group descendant outlives its leader). The
    only refusals: a nonsensical/own pgid (never signal this process's
    own group) and a leader pid verifiably reused by another process."""

    if pgid <= 1 or pgid == os.getpgrp():
        return
    if _leader_pid_reused(pid, create_time):
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def kill_group_and_prove_dead(
    pid: int,
    pgid: int,
    create_time: float,
    *,
    wait_seconds: float = GROUP_DEATH_WAIT_SECONDS,
) -> bool:
    """Kill the recorded group and return ``True`` only once it is
    PROVEN gone (:func:`group_is_gone`); ``SIGKILL`` is re-sent on every
    poll (a member forked during the first ``killpg`` is caught by the
    next). ``False`` after ``wait_seconds``: the caller must never claim
    the group was killed."""

    end = time.monotonic() + wait_seconds
    while True:
        kill_group(pid, pgid, create_time)
        if group_is_gone(pid, pgid, create_time):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(_GROUP_DEATH_POLL_SECONDS)


# -- the supervisor ----------------------------------------------------------


@dataclass(slots=True)
class _Verdict:
    """Where the out-of-band verdict goes (critique I-2)."""

    status_file: Path | None
    nonce: str | None

    def finish(
        self, outcome: str, exit_code: int, *, child_returncode: int | None = None
    ) -> int:
        if self.status_file is not None:
            _write_json_atomic(
                self.status_file,
                {
                    "outcome": outcome,
                    "exit_code": exit_code,
                    "nonce": self.nonce,
                    "supervisor_pid": os.getpid(),
                    "child_returncode": child_returncode,
                    "written_at": time.time(),
                },
            )
        return exit_code


def _read_report(fd: int) -> bytes:
    """The gate's out-of-band report, read once the gate is dead: EOF
    with nothing written means ``execvp`` succeeded (the pipe is
    close-on-exec) -- or the gate was killed before it got that far,
    which a caller treats identically (assume spawned)."""

    try:
        readable, _, _ = select.select([fd], [], [], 1.0)
        if not readable:
            return b""
        return os.read(fd, 1)
    except OSError:
        return b""


def run(
    argv: list[str],
    *,
    deadline: datetime,
    spawn_file: Path,
    status_file: Path | None = None,
    status_nonce: str | None = None,
    owner_fence_dir: Path | None = None,
    source_config_dir: Path | None = None,
    expect_grant_version: str | None = None,
    expect_account_fingerprint: str | None = None,
    expect_directory_identity: str | None = None,
    pause_before_lock: Path | None = None,
    pause_before_check: Path | None = None,
    pause_after_spawn: Path | None = None,
) -> int:
    """The supervisor. In order, with NO native code able to run before
    the last step:

    1. ``supervisor.json``, then the exclusive ``.owner.lock`` (its
       content: this process's pgid), then the owner-fence marker
       re-check (gone -> :data:`EXIT_SNAPSHOT_FENCED`) and the clock
       (passed -> :data:`EXIT_NEVER_SPAWNED`).
    2. ``Popen`` the GATE -- own session, blocked on the go pipe -- and
       durably record it at ``spawn_file`` (``pid == pgid``). This is
       the ONE group every enforcer kills; the record is never
       rewritten.
    3. ``Popen`` the WATCHDOG -- own session -- and wait for its ready
       byte: the second, independent deadline enforcer is armed BEFORE
       anything can execute. Not armed by the deadline -> the gate is
       killed, :data:`EXIT_NEVER_SPAWNED`.
    4. The FINAL live identity check (drift -> the gate is killed
       before go, :data:`EXIT_SOURCE_DRIFT`), then the clock once more
       immediately before go (passed, or the go pipe already broken ->
       :data:`EXIT_NEVER_SPAWNED`).
    5. go; the lock is released.
    6. Wait for the gate/child, bounded by the ABSOLUTE deadline with
       no grace (critique C1). On ANY return from that wait -- exit,
       timeout, anything -- ``killpg`` the recorded group and prove it
       dead (critique I-1). Proven -> ``completed``/``deadline_killed``;
       not proven -> the ``unenforced.json`` marker and
       :data:`EXIT_DEADLINE_UNENFORCED`.

    The child's own exit code never becomes this process's (critique
    I-2); whether anything native executed at all is reported by the
    gate over a close-on-exec pipe, never inferred from a code."""

    verdict = _Verdict(status_file, status_nonce)
    lock_fd: int | None = None
    go_write_fd: int | None = None
    report_read_fd: int | None = None
    try:
        _wait_for_sentinel(pause_before_lock)

        if owner_fence_dir is not None:
            own_create_time = _process_create_time(os.getpid())
            _write_supervisor_record(
                owner_fence_dir / _SUPERVISOR_RECORD_NAME,
                pid=os.getpid(),
                pgid=os.getpgrp(),
                create_time=own_create_time,
            )
            lock_fd = _acquire_lock(owner_fence_dir / _OWNER_LOCK_NAME)
            _write_lock_pgid(lock_fd, os.getpgrp(), own_create_time)

        _wait_for_sentinel(pause_before_check)

        if owner_fence_dir is not None and not (
            owner_fence_dir / _OWNER_MARKER_NAME
        ).is_file():
            return verdict.finish(OUTCOME_SNAPSHOT_FENCED, EXIT_SNAPSHOT_FENCED)

        deadline_ts = deadline.timestamp()
        if time.time() >= deadline_ts:
            return verdict.finish(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)

        # -- 2. the gate: exists, blocked, recorded ----------------------
        go_read_fd, go_write_fd = os.pipe()
        report_read_fd, report_write_fd = os.pipe()
        own_path = str(Path(__file__).resolve())
        gate = subprocess.Popen(
            [
                sys.executable,
                own_path,
                "--exec-gate",
                "--go-fd",
                str(go_read_fd),
                "--report-fd",
                str(report_write_fd),
                "--deadline",
                deadline.isoformat(),
                "--spawn-file",
                str(spawn_file),
                "--",
                *argv,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=(go_read_fd, report_write_fd),
            start_new_session=True,
        )
        os.close(go_read_fd)
        os.close(report_write_fd)
        gate_pid = gate.pid
        gate_create_time = _process_create_time(gate_pid)

        def _kill_gate_group() -> bool:
            dead = kill_group_and_prove_dead(gate_pid, gate_pid, gate_create_time)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                gate.communicate(timeout=_DRAIN_WAIT_SECONDS)
            return dead or group_is_gone(gate_pid, gate_pid, gate_create_time)

        def _never_released(outcome: str, exit_code: int) -> int:
            # The go byte was never written and never will be: closing
            # the write end is EOF to the gate, which can then never
            # exec -- true whether or not the kill below takes.
            nonlocal go_write_fd
            if go_write_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(go_write_fd)
                go_write_fd = None
            _kill_gate_group()
            return verdict.finish(outcome, exit_code)

        _wait_for_sentinel(pause_after_spawn)

        _write_spawn_record(
            spawn_file,
            pid=gate_pid,
            pgid=gate_pid,
            create_time=gate_create_time,
            deadline=deadline.isoformat(),
            argv=argv,
        )

        # -- 3. the watchdog: armed before anything can execute ----------
        ready_read_fd, ready_write_fd = os.pipe()
        watchdog_argv = [
            sys.executable,
            own_path,
            "--watchdog",
            "--ready-fd",
            str(ready_write_fd),
            "--watch-pid",
            str(gate_pid),
            "--watch-create-time",
            repr(gate_create_time),
            "--deadline",
            deadline.isoformat(),
            "--spawn-file",
            str(spawn_file),
        ]
        if owner_fence_dir is not None:
            watchdog_argv += ["--owner-fence-dir", str(owner_fence_dir)]
        watchdog_argv += ["--", *argv[:1]]
        try:
            watchdog = subprocess.Popen(
                watchdog_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(ready_write_fd,),
                start_new_session=True,
            )
        except OSError:
            os.close(ready_read_fd)
            os.close(ready_write_fd)
            return _never_released(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)
        os.close(ready_write_fd)
        with contextlib.suppress(OSError):
            _write_json_atomic(
                spawn_file.with_name(WATCHDOG_RECORD_NAME),
                {
                    "pid": watchdog.pid,
                    "pgid": watchdog.pid,
                    "create_time": _process_create_time(watchdog.pid),
                },
            )
        armed = False
        try:
            readable, _, _ = select.select(
                [ready_read_fd], [], [], max(deadline_ts - time.time(), 0.0)
            )
            armed = bool(readable) and os.read(ready_read_fd, 1) == _GO_BYTE
        finally:
            os.close(ready_read_fd)
        if not armed:
            kill_group(watchdog.pid, watchdog.pid, UNKNOWN_CREATE_TIME)
            return _never_released(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)

        # -- 4. the FINAL live check, then the clock ---------------------
        drifted = False
        if source_config_dir is not None:
            live_version, live_account = live_source_identity(source_config_dir)
            live_directory = directory_identity_fingerprint(source_config_dir)
            drifted = (
                live_version != (expect_grant_version or _NO_VALUE)
                or live_account != (expect_account_fingerprint or _NO_VALUE)
                or (
                    expect_directory_identity is not None
                    and live_directory != expect_directory_identity
                )
            )
        if drifted:
            return _never_released(OUTCOME_SOURCE_DRIFT, EXIT_SOURCE_DRIFT)
        if time.time() >= deadline_ts:
            # Minor (critique P11): re-read the clock IMMEDIATELY before
            # go -- a pause anywhere above must not release the gate
            # into a window that has already closed.
            return _never_released(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)

        # -- 5. go -------------------------------------------------------
        try:
            os.write(go_write_fd, _GO_BYTE)
        except OSError:
            # EPIPE: the gate is already gone (its own deadline, or a
            # successor's kill). It never read go, so nothing executed.
            return _never_released(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)
        os.close(go_write_fd)
        go_write_fd = None
        _release_lock(lock_fd)
        lock_fd = None

        # -- 6. wait to the ABSOLUTE deadline; kill; prove ----------------
        # The deadline is a WALL-clock instant; ``communicate``'s timeout
        # runs on the monotonic clock, which a suspended host does not
        # advance. Wait in short slices and re-read the wall clock, as
        # the watchdog does, so this enforcer is never the one a system
        # sleep defeats (a timed-out ``communicate`` loses no output).
        stdout = stderr = ""
        timed_out = False
        while True:
            remaining = deadline_ts - time.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                stdout, stderr = gate.communicate(
                    timeout=min(remaining, _WAIT_SLICE_SECONDS)
                )
                break
            except subprocess.TimeoutExpired:
                continue
        returned_at = time.time()
        # EVERY path: the recorded group is killed now -- at the
        # deadline when the wait timed out, right after the leader's
        # own exit otherwise (a same-group descendant must not outlive
        # it) -- and proven dead at GROUP level.
        kill_group(gate_pid, gate_pid, gate_create_time)
        if timed_out:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                gate.communicate(timeout=_DRAIN_WAIT_SECONDS)
        proven = kill_group_and_prove_dead(gate_pid, gate_pid, gate_create_time)
        if not proven:
            if owner_fence_dir is not None:
                write_unenforced_marker(
                    owner_fence_dir,
                    reason="group_survived_kill",
                    written_by="supervisor",
                    pid=gate_pid,
                    pgid=gate_pid,
                    create_time=gate_create_time,
                    deadline=deadline.isoformat(),
                )
            return verdict.finish(OUTCOME_UNENFORCED, EXIT_DEADLINE_UNENFORCED)

        report = _read_report(report_read_fd)
        if report == _REPORT_DECLINED:
            return verdict.finish(OUTCOME_NEVER_SPAWNED, EXIT_NEVER_SPAWNED)
        if report == _REPORT_EXEC_FAILED:
            sys.stderr.write(stderr or "")
            return verdict.finish(OUTCOME_EXEC_FAILED, EXIT_EXEC_FAILED)
        returncode = gate.returncode
        killed_at_deadline = timed_out or returncode is None or (
            returncode < 0
            and returned_at >= deadline_ts - _DEADLINE_SIGNAL_SLACK_SECONDS
        )
        if killed_at_deadline:
            # Output of a process killed mid-flight is never forwarded.
            return verdict.finish(OUTCOME_DEADLINE_KILLED, EXIT_DEADLINE_PASSED)
        sys.stdout.write(stdout or "")
        sys.stderr.write(stderr or "")
        sys.stdout.flush()
        return verdict.finish(
            OUTCOME_COMPLETED,
            EXIT_COMPLETED if returncode == 0 else EXIT_CHILD_FAILED,
            child_returncode=returncode,
        )
    finally:
        _release_lock(lock_fd)
        for fd in (go_write_fd, report_read_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


def gate_run(
    argv: list[str], *, go_fd: int, report_fd: int | None, deadline: datetime
) -> int:
    """The GATE: ``Popen``'d by :func:`run` in its OWN session
    (``pgid == pid``) and durably recorded BEFORE it can be released. It
    blocks reading ONE go byte, bounded by the absolute ``deadline`` --
    an independent bound of its own: a supervisor that stalls or dies
    before go leaves this process to time out (or read EOF) and exit
    having executed nothing. On go it arms a kernel interval timer for
    the absolute deadline (preserved across ``execve``; default action:
    terminate -- a third, best-effort enforcer for the leader), re-reads
    the clock, and ``execvp``s the native command IN PLACE: same pid,
    same pgid, same session, so the record already written stays exact.

    Anything other than a successful ``execvp`` is reported OUT OF BAND
    on ``report_fd`` (made close-on-exec here, so success is "EOF,
    nothing written"): a child's own exit code can therefore never be
    mistaken for this stage declining."""

    def _report(code: bytes) -> None:
        if report_fd is None:
            return
        with contextlib.suppress(OSError):
            os.write(report_fd, code)

    if report_fd is not None:
        with contextlib.suppress(OSError):
            os.set_inheritable(report_fd, False)
    deadline_ts = deadline.timestamp()
    go_byte = b""
    try:
        readable, _, _ = select.select(
            [go_fd], [], [], max(deadline_ts - time.time(), 0.0)
        )
        if readable:
            go_byte = os.read(go_fd, 1)
    except OSError:
        go_byte = b""
    with contextlib.suppress(OSError):
        os.close(go_fd)
    if go_byte != _GO_BYTE:
        _report(_REPORT_DECLINED)
        return EXIT_NEVER_SPAWNED
    remaining = deadline_ts - time.time()
    if remaining <= 0:
        _report(_REPORT_DECLINED)
        return EXIT_NEVER_SPAWNED
    with contextlib.suppress(OSError, ValueError, AttributeError):
        signal.setitimer(signal.ITIMER_REAL, remaining)
    if time.time() >= deadline_ts:
        _report(_REPORT_DECLINED)
        return EXIT_NEVER_SPAWNED
    # The interpreter ignores these; an ignored disposition survives
    # ``execve``. Hand the native command the defaults it would get from
    # a plain ``subprocess`` launch.
    for name in ("SIGPIPE", "SIGXFSZ"):
        signum = getattr(signal, name, None)
        if signum is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signum, signal.SIG_DFL)
    try:
        os.execvp(argv[0], argv)
    except OSError as error:
        _report(_REPORT_EXEC_FAILED)
        print(
            f"native_supervisor: exec-gate failed to exec {argv[0]!r}: "
            f"{type(error).__name__}",
            file=sys.stderr,
        )
        return EXIT_EXEC_FAILED
    return EXIT_EXEC_FAILED  # pragma: no cover - execvp never returns on success


def watchdog_run(
    *,
    ready_fd: int,
    watch_pid: int,
    watch_create_time: float,
    deadline: datetime,
    owner_fence_dir: Path | None,
) -> int:
    """The WATCHDOG: an independent sibling of the gate, in its OWN
    session, holding nothing but the recorded group's identity and the
    absolute deadline. It signals "armed", then polls the wall clock in
    short slices: the recorded group gone -> exit; the deadline reached
    -> ``killpg`` the group, prove it dead, exit (writing the
    ``unenforced.json`` marker when it cannot). It never depends on the
    supervisor, the owner or the gate making progress, and none of them
    depends on it: stalling or killing ANY single process leaves another
    live enforcer for the same group at the same absolute instant."""

    with contextlib.suppress(OSError):
        os.write(ready_fd, _GO_BYTE)
    with contextlib.suppress(OSError):
        os.close(ready_fd)
    deadline_ts = deadline.timestamp()
    pgid = watch_pid
    while True:
        if group_is_gone(watch_pid, pgid, watch_create_time):
            return 0
        remaining = deadline_ts - time.time()
        if remaining <= 0:
            break
        time.sleep(min(_WATCHDOG_POLL_SECONDS, remaining))
    if kill_group_and_prove_dead(watch_pid, pgid, watch_create_time):
        return 0
    if owner_fence_dir is not None:
        with contextlib.suppress(OSError):
            write_unenforced_marker(
                owner_fence_dir,
                reason="group_survived_kill",
                written_by="watchdog",
                pid=watch_pid,
                pgid=pgid,
                create_time=watch_create_time,
                deadline=deadline.isoformat(),
            )
    return EXIT_DEADLINE_UNENFORCED


@dataclass(frozen=True, slots=True)
class ParsedArgs:
    deadline: datetime
    spawn_file: Path
    argv: list[str]
    gate: bool = False
    watchdog: bool = False
    go_fd: int | None = None
    report_fd: int | None = None
    ready_fd: int | None = None
    watch_pid: int | None = None
    watch_create_time: float = UNKNOWN_CREATE_TIME
    status_file: Path | None = None
    status_nonce: str | None = None
    owner_fence_dir: Path | None = None
    source_config_dir: Path | None = None
    expect_grant_version: str | None = None
    expect_account_fingerprint: str | None = None
    expect_directory_identity: str | None = None
    pause_before_lock: Path | None = None
    pause_before_check: Path | None = None
    pause_after_spawn: Path | None = None


_FLAG_ARGS = {
    "--deadline": "deadline",
    "--spawn-file": "spawn_file",
    "--status-file": "status_file",
    "--status-nonce": "status_nonce",
    "--go-fd": "go_fd",
    "--report-fd": "report_fd",
    "--ready-fd": "ready_fd",
    "--watch-pid": "watch_pid",
    "--watch-create-time": "watch_create_time",
    "--owner-fence-dir": "owner_fence_dir",
    "--source-config-dir": "source_config_dir",
    "--expect-grant-version": "expect_grant_version",
    "--expect-account": "expect_account_fingerprint",
    "--expect-directory-identity": "expect_directory_identity",
    "--pause-before-lock": "pause_before_lock",
    "--pause-before-check": "pause_before_check",
    "--pause-after-spawn": "pause_after_spawn",
}
_PATH_FIELDS = (
    "status_file",
    "owner_fence_dir",
    "source_config_dir",
    "pause_before_lock",
    "pause_before_check",
    "pause_after_spawn",
)
_INT_FIELDS = ("go_fd", "report_fd", "ready_fd", "watch_pid")

#: Bare boolean mode flags: the gate stage and the watchdog.
_GATE_FLAG = "--exec-gate"
_WATCHDOG_FLAG = "--watchdog"


def parse_args(argv: list[str]) -> ParsedArgs:
    if "--" not in argv:
        raise ValueError("native_supervisor: missing -- <command>")
    split = argv.index("--")
    own, child_argv = argv[:split], argv[split + 1 :]
    if not child_argv:
        raise ValueError("native_supervisor: empty command")
    values: dict[str, str] = {}
    gate = watchdog = False
    index = 0
    while index < len(own):
        token = own[index]
        if token == _GATE_FLAG:
            gate = True
            index += 1
            continue
        if token == _WATCHDOG_FLAG:
            watchdog = True
            index += 1
            continue
        field = _FLAG_ARGS.get(token)
        if field is not None and index + 1 < len(own):
            values[field] = own[index + 1]
            index += 2
            continue
        raise ValueError(f"native_supervisor: unrecognized argument {token!r}")
    if "deadline" not in values or "spawn_file" not in values:
        raise ValueError("native_supervisor: --deadline and --spawn-file are required")
    if gate and "go_fd" not in values:
        raise ValueError("native_supervisor: --exec-gate requires --go-fd")
    if watchdog and ("ready_fd" not in values or "watch_pid" not in values):
        raise ValueError(
            "native_supervisor: --watchdog requires --ready-fd and --watch-pid"
        )
    fields: dict[str, object] = {}
    for name in _PATH_FIELDS:
        if name in values:
            fields[name] = Path(values[name])
    for name in _INT_FIELDS:
        if name in values:
            fields[name] = int(values[name])
    for name in (
        "status_nonce",
        "expect_grant_version",
        "expect_account_fingerprint",
        "expect_directory_identity",
    ):
        if name in values:
            fields[name] = values[name]
    if "watch_create_time" in values:
        fields["watch_create_time"] = float(values["watch_create_time"])
    return ParsedArgs(
        deadline=parse_deadline(values["deadline"]),
        spawn_file=Path(values["spawn_file"]),
        argv=child_argv,
        gate=gate,
        watchdog=watchdog,
        **fields,  # type: ignore[arg-type]
    )


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        parsed = parse_args(raw)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    if parsed.gate:
        assert parsed.go_fd is not None  # enforced by parse_args above
        return gate_run(
            parsed.argv,
            go_fd=parsed.go_fd,
            report_fd=parsed.report_fd,
            deadline=parsed.deadline,
        )
    if parsed.watchdog:
        assert parsed.ready_fd is not None and parsed.watch_pid is not None
        return watchdog_run(
            ready_fd=parsed.ready_fd,
            watch_pid=parsed.watch_pid,
            watch_create_time=parsed.watch_create_time,
            deadline=parsed.deadline,
            owner_fence_dir=parsed.owner_fence_dir,
        )
    return run(
        parsed.argv,
        deadline=parsed.deadline,
        spawn_file=parsed.spawn_file,
        status_file=parsed.status_file,
        status_nonce=parsed.status_nonce,
        owner_fence_dir=parsed.owner_fence_dir,
        source_config_dir=parsed.source_config_dir,
        expect_grant_version=parsed.expect_grant_version,
        expect_account_fingerprint=parsed.expect_account_fingerprint,
        expect_directory_identity=parsed.expect_directory_identity,
        pause_before_lock=parsed.pause_before_lock,
        pause_before_check=parsed.pause_before_check,
        pause_after_spawn=parsed.pause_after_spawn,
    )


if __name__ == "__main__":
    raise SystemExit(main())
