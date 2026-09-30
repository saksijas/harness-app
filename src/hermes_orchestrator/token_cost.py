"""Fleet token-cost snapshot, folded into the daemon (INFRA-439).

Replaces the standalone ``com.josystem.token-cost`` launchd job and its
``operator-tools/token-cost.py`` script, which ran once a day
(``StartCalendarInterval`` 23:51) outside every harness contract: its own
private schedule, appending to a file nothing else in the codebase read or
tested. INFRA-559 runs it as the daemon's ``token-cost`` background job
(``config/jobs.yaml``, daily 23:51, a child process with a timeout):
the launcher's ``token-cost --record`` subcommand calls
:func:`token_cost_tick`, which self-gates on the SAME append-only trend
file the launchd job wrote (``usage/token-history.jsonl`` under the state
dir) rather than a new timer, a new durable column or a new table -- the
boundary in INFRA-439 ("token-cost snapshots may keep a small append-only
record; no new machinery beyond that").

Zero model tokens: every read is a local Claude Code transcript file
already on disk under ``~/.claude-max-*``. No ``claude -p`` call, no
network call, no account touched -- unlike ``usage-census.py``'s ``claude
-p /usage`` probe (INFRA-434 S4's concern, out of scope here; see
``docs/infra-439-candidate-notes.md``).

Token accounting reuses :func:`hermes_orchestrator.baseline_scorecard.
scan_usage`, the same per-``requestId``-deduped transcript scanner
INFRA-305 built (review-contract section 5: an existing mechanism was
searched for and found before writing a new one). The original script
counted every streamed ``message.usage`` line as its own message and
summed its tokens undeduped, which double-counts a turn that streamed
several partial usage updates under one ``requestId``; ``scan_usage``
keeps only the last (complete) line per request, so the folded snapshot's
figures are more accurate than the script's, not merely relocated -- see
the candidate notes for the resulting discontinuity in the trend file.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator.baseline_scorecard import scan_usage
from hermes_orchestrator.transcript_lines import tail_lines

#: Matches the launchd job's own cadence (``token-cost.py 24 --record``
#: daily at 23:51). A fixed 24h accounting window every time this fires,
#: not "since the last snapshot" -- the same shape the script had.
DEFAULT_WINDOW_HOURS = 24.0

#: The tick runs far more often than daily (every daemon maintenance
#: pass), so it must self-gate. 23h30m rather than a bare 24h tolerates
#: normal tick jitter without ever firing twice in the same day.
MIN_SNAPSHOT_INTERVAL = timedelta(hours=23, minutes=30)

#: Same relative path under the state dir the launchd job's
#: ``usage/token-history.jsonl`` used -- the daemon appends to the SAME
#: durable record, not a fresh one.
TREND_RELATIVE_PATH = Path("usage") / "token-history.jsonl"


@dataclass(frozen=True, slots=True)
class TokenCostSnapshot:
    """One fleet-wide token accounting window, the same shape the
    launchd job's ``--record`` line wrote."""

    at: str
    window_hours: float
    cache_read: int
    output: int
    messages: int
    by_kind: dict[str, dict[str, int]]
    top_sessions: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "window_hours": self.window_hours,
            "cache_read": self.cache_read,
            "output": self.output,
            "messages": self.messages,
            "by_kind": self.by_kind,
            "top_sessions": list(self.top_sessions),
        }


def _profile_config_dirs(claude_home: Path) -> list[Path]:
    """Every ``~/.claude-max-*`` profile config dir, sorted for a
    deterministic scan order. Unscoped to ``config/profiles.yaml`` on
    purpose, exactly like the script: an ad hoc profile the registry
    does not yet know about still shows up in the fleet total."""

    try:
        return sorted(p for p in claude_home.glob(".claude-max-*") if p.is_dir())
    except OSError:
        return []


def _transcript_kind(path: Path) -> str:
    return "subagent" if path.stem.startswith("agent-") else "lead/coordinator"


def build_token_cost_snapshot(
    *,
    now: datetime,
    claude_home: Path,
    window_hours: float = DEFAULT_WINDOW_HOURS,
) -> TokenCostSnapshot:
    """Pure fleet scan: no gating, no write. Reads every transcript
    under every ``~/.claude-max-*`` profile modified within
    ``window_hours`` of ``now`` and sums deduped usage per (profile,
    session) and per kind (``lead/coordinator`` vs ``subagent``,
    exactly as the script classified them: a ``agent-*.jsonl`` stem is
    a subagent's own transcript)."""

    cutoff = now.timestamp() - window_hours * 3600
    by_session: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    by_kind: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])

    for profile_dir in _profile_config_dirs(claude_home):
        try:
            transcripts = list((profile_dir / "projects").rglob("*.jsonl"))
        except OSError:
            continue
        profile_alias = profile_dir.name.removeprefix(".claude-")
        for transcript in transcripts:
            try:
                if transcript.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            scan = scan_usage(transcript)
            if scan.status in ("missing", "unreadable", "unsupported"):
                continue
            totals = scan.totals
            if totals.requests == 0:
                continue
            kind = _transcript_kind(transcript)
            session_key = (profile_alias, transcript.stem[:8])
            for bucket in (by_session[session_key], by_kind[kind]):
                bucket[0] += totals.cache_read_input_tokens
                bucket[1] += totals.output_tokens
                bucket[2] += totals.requests

    total_cache_read = sum(v[0] for v in by_session.values())
    total_output = sum(v[1] for v in by_session.values())
    total_messages = sum(v[2] for v in by_session.values())

    top_sessions = tuple(
        {
            "profile": profile,
            "session": session,
            "cache_read": c,
            "messages": n,
            "ctx_per_msg": c // max(n, 1),
        }
        for (profile, session), (c, _o, n) in sorted(
            by_session.items(), key=lambda kv: -kv[1][0]
        )[:8]
    )

    return TokenCostSnapshot(
        at=now.isoformat(timespec="seconds"),
        window_hours=window_hours,
        cache_read=total_cache_read,
        output=total_output,
        messages=total_messages,
        by_kind={
            kind: {
                "cache_read": c,
                "output": o,
                "messages": n,
                "ctx_per_msg": c // max(n, 1),
            }
            for kind, (c, o, n) in by_kind.items()
        },
        top_sessions=top_sessions,
    )


def _last_snapshot_at(trend_path: Path) -> datetime | None:
    """The ``at`` timestamp of the last recorded line, or ``None`` when
    the file is absent, empty, or its last line is unreadable -- every
    case reads as "due", never as an error, so a corrupt or missing
    trend file can never wedge the snapshot shut."""

    # INFRA-612: the trend file only ever grows; read its last line
    # from the end instead of the whole file.
    try:
        tail = tail_lines(trend_path, 1)
    except OSError:
        return None
    if not tail:
        return None
    last_line = tail[-1].strip()
    try:
        record = json.loads(last_line)
    except ValueError:
        return None
    at = record.get("at") if isinstance(record, dict) else None
    if not isinstance(at, str):
        return None
    try:
        parsed = datetime.fromisoformat(at)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def token_cost_tick(
    *,
    state_dir: Path,
    now: datetime | None = None,
    claude_home: Path | None = None,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    min_interval: timedelta = MIN_SNAPSHOT_INTERVAL,
) -> TokenCostSnapshot | None:
    """The ``token-cost --record`` job's entry point (INFRA-439/559).

    Self-gated: reads the trend file's own last ``at`` line rather than
    keeping a new durable "last ran" column, so it appends at most once
    per ``min_interval`` even when the job is replayed or run by hand.
    Returns the snapshot that was appended, or ``None`` when it is not
    yet due -- never raises: a transcript-tree read failure is contained
    by :func:`build_token_cost_snapshot`'s own per-file handling, and
    this function's own file I/O errors are the caller's (the job child
    exits non-zero and the JobRunner records it).
    """

    now = now or datetime.now(UTC)
    trend_path = state_dir / TREND_RELATIVE_PATH
    last_at = _last_snapshot_at(trend_path)
    if last_at is not None and now - last_at < min_interval:
        return None

    snapshot = build_token_cost_snapshot(
        now=now,
        claude_home=claude_home or Path.home(),
        window_hours=window_hours,
    )
    trend_path.parent.mkdir(parents=True, exist_ok=True)
    with trend_path.open("a") as handle:
        handle.write(json.dumps(snapshot.as_dict()) + "\n")
    return snapshot
