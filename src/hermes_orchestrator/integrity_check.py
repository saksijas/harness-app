"""Full SQLite integrity check as a background job (INFRA-616).

Startup reconciliation gates admission on ``PRAGMA quick_check``, which
verifies page, freelist and record structure in time roughly linear in
the database size but skips the index-content cross-check. The full
``PRAGMA integrity_check`` -- observed to hang for 10+ minutes on a
starved host -- moves off the startup path to this command, run
periodically by the daemon's own background-job runner (the
``integrity-check`` entry in ``config/jobs.yaml``).

The check reads over a strictly read-only ``mode=ro`` connection: it
never creates, migrates, or write-locks the database, so it cannot hold
up the daemon's writers. Its outcome is recorded by the job mechanism
itself -- a non-``ok`` result exits 1 and the job row settles
``exited`` with ``last_exit_status`` 1, the full result kept in the
job's log -- so no new durable surface is introduced. A failed (or
timed-out) run is surfaced by the stall surface's
``integrity_check_failed`` trigger, i.e. in ``board``'s Stalls section
and the Coordinator-watched stall summary.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.config import default_state_dir

INTEGRITY_CHECK_JOB_NAME = "integrity-check"
INTEGRITY_CHECK_DAILY_AT = "04:30"
BUSY_TIMEOUT_MS = 30_000


@dataclass(frozen=True, slots=True)
class IntegrityResult:
    ok: bool
    messages: tuple[str, ...]
    seconds: float

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "messages": list(self.messages),
            "seconds": round(self.seconds, 3),
        }


def check_integrity(db_path: Path) -> IntegrityResult:
    """Run the full ``PRAGMA integrity_check`` over a read-only connection."""

    if not db_path.is_file():
        raise FileNotFoundError(f"no state database at {db_path}")
    started = time.monotonic()
    connection = sqlite3.connect(
        f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0
    )
    try:
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        rows = connection.execute("PRAGMA integrity_check").fetchall()
    finally:
        connection.close()
    messages = tuple(str(row[0]) for row in rows)
    return IntegrityResult(
        ok=messages == ("ok",),
        messages=messages,
        seconds=time.monotonic() - started,
    )


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="integrity-check",
        add_help=add_help,
        description=(
            "INFRA-616: full SQLite PRAGMA integrity_check of the state "
            "database over a read-only connection; exits 1 unless the "
            "result is exactly 'ok'. Startup only runs quick_check."
        ),
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="state db path, opened read-only (default: <state dir>/state.db)",
    )
    parser.add_argument("--json", action="store_true")
    return parser


def run(args: argparse.Namespace) -> int:
    state_dir = args.state_dir if args.state_dir is not None else default_state_dir()
    db_path = args.db if args.db is not None else state_dir / "state.db"
    try:
        result = check_integrity(db_path)
    except (OSError, sqlite3.Error) as error:
        print(f"integrity-check: {error}")
        return 2
    if args.json:
        print(json.dumps(result.as_dict(), sort_keys=True))
    else:
        verdict = "ok" if result.ok else "FAILED"
        print(f"integrity-check {verdict} in {result.seconds:.1f}s: {db_path}")
        if not result.ok:
            for message in result.messages:
                print(f"  {message}")
    return 0 if result.ok else 1
