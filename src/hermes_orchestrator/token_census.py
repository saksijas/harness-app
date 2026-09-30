"""Per-task cost telemetry for the daily usage census (INFRA-555).

INFRA-555 is the "Token S3" slice of the INFRA-552 token-baseline
methodology: it takes the read-only reconnaissance script the operator
already ran by hand (``~/.local/share/hermes-orchestrator/operator-
tools/token-baseline.py``, NOT tracked in this repo -- see
``docs/infra-555-candidate-notes.md`` for what was read there) and turns
it into a tracked, tested module that extends the parent's price-weighted
accounting into the daily census: weighted cost per merged candidate (per
project and role), children's share of that cost, cache-rewrite causes,
and context-size percentiles.

Weights, relative to uncached input (INFRA-552's own docstring, verified
against ``token-baseline.py``'s ``W`` table): output 5x, cache write
1.25x (5m TTL) / 2x (1h TTL), cache read 0.1x. Roles: children (sub-
agent transcripts), PR2 Builder, AO Builder, Coordinator, Reviewers
(folding the live script's separate ``ao-reviewer``/``pr2-reviewer``
seat categories together, matching the issue's stated role list), other.

Cost per merged candidate is joined from ``review.settled`` control-
operation receipts (:mod:`hermes_orchestrator.control_operations`,
written by :mod:`hermes_orchestrator.reviews`), not
``ci_merge_ledger``: the ledger's own docstring says it tracks merges
whose CI outcome is "not yet resolved" and is not a durable record once
resolved, while a ``review.settled`` receipt with ``permanent=True`` is
never deleted and stays queryable for as long as the census needs. The
join is read-only, via a ``mode=ro`` SQLite URI connection -- this
module never opens the live state db for writing.

Transcripts are read exactly as ``token-baseline.py`` read them: every
``~/.claude-max-*/projects/**/*.jsonl`` file, filtered to those touched
within the census window.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator.transcript_lines import GuardedLines, iter_lines

# ---------------------------------------------------------------------
# Weights and role/cause vocabulary (INFRA-552 parent methodology).
# ---------------------------------------------------------------------

#: Weighted-cost multipliers, relative to uncached input tokens.
WEIGHTS: dict[str, float] = {
    "in": 1.0,
    "cw5": 1.25,
    "cw1h": 2.0,
    "cr": 0.1,
    "out": 5.0,
}

#: A cache write is charged as a TTL expiry/rewrite candidate only past
#: this gap since the previous turn -- the literal 5-minute ephemeral
#: cache TTL the parent methodology's ``cw5`` weight is named for.
CACHE_TTL_SECONDS = 300.0

#: Raw seat/transcript category (what ``classify_seat`` returns) -> the
#: role bucket the census reports. The live script kept ``ao-reviewer``
#: and ``pr2-reviewer`` distinct; the issue's role list asks for one
#: "Reviewers" bucket, so both fold together here.
ROLE_LABELS: dict[str, str] = {
    "child": "children",
    "coordinator": "Coordinator",
    "pr2-builder": "PR2 Builder",
    "ao-builder": "AO Builder",
    "ao-reviewer": "Reviewers",
    "pr2-reviewer": "Reviewers",
    "other-session": "other",
}

#: Cache-write causes named in the parent methodology, in report order.
CAUSE_LABELS: tuple[str, ...] = (
    "incremental",
    "full_rewrite_after_ttl",
    "large_addition",
    "prefix_invalidation",
    "compaction",
)


# ---------------------------------------------------------------------
# One accounted assistant turn.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Turn:
    """One deduped, usage-bearing assistant turn from a transcript."""

    session_key: tuple[str, str]
    at: float
    in_tok: int
    cw5: int
    cw1h: int
    cr: int
    out: int
    is_child: bool
    seat_role: str
    #: The assistant message's own ``model`` field for this turn (e.g.
    #: ``"claude-sonnet-5"``), empty string if the record carried none.
    #: Added for INFRA-557 (child-mix baseline), which needs the model
    #: actually used per turn/session; defaulted so existing callers
    #: that construct a ``Turn`` without it (this module's own tests)
    #: keep working unchanged.
    model: str = ""

    @property
    def write(self) -> int:
        return self.cw5 + self.cw1h

    @property
    def context(self) -> int:
        """Total prefix this turn processed: everything it read (fresh
        input + cache read) plus whatever it freshly wrote to cache."""
        return self.in_tok + self.cr + self.cw5 + self.cw1h

    def weighted_cost(self) -> float:
        return (
            self.in_tok * WEIGHTS["in"]
            + self.cw5 * WEIGHTS["cw5"]
            + self.cw1h * WEIGHTS["cw1h"]
            + self.cr * WEIGHTS["cr"]
            + self.out * WEIGHTS["out"]
        )

    def role_label(self) -> str:
        key = "child" if self.is_child else self.seat_role
        return ROLE_LABELS.get(key, "other")


# ---------------------------------------------------------------------
# Seat/role classification (mirrors token-baseline.py's ``role()``).
# ---------------------------------------------------------------------


def classify_seat(path: Path, seat_roles: Mapping[str, str]) -> tuple[bool, str]:
    """Return ``(is_child, raw_role)`` for one transcript path.

    A ``subagents/`` path segment is always a child (sub-agent)
    transcript, exactly like ``token-baseline.py``'s
    ``"/subagents/" in path``. Otherwise the transcript's own filename
    stem is matched against ``seat_roles`` (a session-id-prefix -> seat
    role mapping, e.g. ``{"d1b20230": "coordinator"}``): this is the
    live script's ``SEATS`` table, deliberately NOT hardcoded into this
    module (those are live session UUIDs, host-specific data, not
    portable source -- see ``docs/infra-555-candidate-notes.md``), so
    it is supplied externally via ``--seat-map`` at run time. No match
    -> ``"other-session"``.
    """

    if "subagents" in path.parts:
        return True, "child"
    stem = path.stem
    for prefix, seat_role in seat_roles.items():
        if stem.startswith(prefix):
            return False, seat_role
    return False, "other-session"


# ---------------------------------------------------------------------
# Transcript scanning.
# ---------------------------------------------------------------------


def _parse_cache_creation(usage: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(cache_write_5m, cache_write_1h)`` tokens for one usage
    object, exactly like ``token-baseline.py``: the 1h figure comes
    straight from ``cache_creation.ephemeral_1h_input_tokens``; the 5m
    figure is whatever remains of the flat ``cache_creation_input_
    tokens`` total after subtracting it, covering transcripts whose
    only breakdown is that flat total."""

    cache_creation = usage.get("cache_creation")
    cache_creation = cache_creation if isinstance(cache_creation, dict) else {}
    cw1h = int(cache_creation.get("ephemeral_1h_input_tokens", 0) or 0)
    total_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    cw5 = int(cache_creation.get("ephemeral_5m_input_tokens", total_write - cw1h) or 0)
    return cw5, cw1h


def _parse_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def scan_transcript_turns(
    path: Path,
    *,
    profile_alias: str,
    seat_roles: Mapping[str, str],
    since: float,
) -> list[Turn]:
    """Every deduped, in-window assistant usage turn in one transcript,
    sorted chronologically.

    Deduped per ``requestId`` the same way
    :func:`hermes_orchestrator.baseline_scorecard.scan_usage` dedupes a
    whole-file total (a streamed request's last line wins) -- but this
    keeps one record PER TURN with its own timestamp and cache
    breakdown, rather than only a file total, because both cache-write-
    cause classification and context-size percentiles need turn-level
    detail that a file total cannot give."""

    # INFRA-612: streamed, never read whole; a read error at any point
    # is no turns at all, exactly as an up-front read error was.
    try:
        lines = GuardedLines(iter_lines(path))
    except OSError:
        return []

    is_child, seat_role = classify_seat(path, seat_roles)
    order: list[str] = []
    by_request: dict[str, Turn] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        request_id = record.get("requestId")
        if not isinstance(usage, dict) or not isinstance(request_id, str):
            continue
        at = _parse_timestamp(record.get("timestamp"))
        if at is None or at < since:
            continue
        cw5, cw1h = _parse_cache_creation(usage)
        turn = Turn(
            session_key=(profile_alias, str(path)),
            at=at,
            in_tok=int(usage.get("input_tokens", 0) or 0),
            cw5=cw5,
            cw1h=cw1h,
            cr=int(usage.get("cache_read_input_tokens", 0) or 0),
            out=int(usage.get("output_tokens", 0) or 0),
            is_child=is_child,
            seat_role=seat_role,
            model=str(message.get("model") or ""),
        )
        if request_id not in by_request:
            order.append(request_id)
        by_request[request_id] = turn
    if lines.failed is not None:
        return []

    turns = [by_request[rid] for rid in order]
    turns.sort(key=lambda t: t.at)
    return turns


# ---------------------------------------------------------------------
# Cache-write cause classification.
# ---------------------------------------------------------------------


def classify_cache_write(turn: Turn, prev: Turn | None) -> str | None:
    """Best-effort cause for one turn's cache-write event, or ``None``
    when the turn wrote no cache at all.

    This is a heuristic over deduped token counts, not a certainty --
    the transcript records what was written and read, not the
    underlying cache-hit decision -- documented explicitly here and in
    ``docs/infra-555-candidate-notes.md``:

    * No prior turn in the session -> ``incremental`` (a session's
      first write is a cold-start baseline, not a rewrite).
    * Gap since the previous turn exceeds the 5-minute ephemeral TTL
      AND this turn barely read cache while writing back roughly the
      previous turn's whole context -> ``full_rewrite_after_ttl``.
    * This turn's total context is markedly smaller than the previous
      turn's, yet it still wrote a large fresh cache -> ``compaction``
      (history was summarized down, then re-cached). Checked before
      ``prefix_invalidation`` below since a shrunken context is the
      more specific signal, even though a compacted turn's cache read
      also collapsed.
    * Short gap, but cache-read collapsed relative to what the
      previous turn had healthily cached, WITHOUT the context itself
      shrinking -> ``prefix_invalidation`` (TTL expiry cannot explain
      a collapse this soon; something earlier in the prompt changed
      instead).
    * Cache read stayed healthy but the write itself is unusually
      large relative to the previous context -> ``large_addition``.
    * Otherwise -> ``incremental``.
    """

    write = turn.write
    if write <= 0:
        return None
    if prev is None:
        return "incremental"

    gap = turn.at - prev.at
    prev_context = max(prev.context, 1)

    if (
        gap > CACHE_TTL_SECONDS
        and turn.cr < 0.5 * prev_context
        and write >= 0.5 * prev_context
    ):
        return "full_rewrite_after_ttl"

    # Checked before ``prefix_invalidation``: a context that shrank by
    # more than half is the more specific signal (history was summarized
    # down), even though it ALSO satisfies "cache read collapsed" below.
    if turn.context < 0.5 * prev_context and write >= 0.3 * turn.context:
        return "compaction"

    prev_cache_healthy = prev.cr >= 0.5 * prev_context
    if gap <= CACHE_TTL_SECONDS and prev_cache_healthy and turn.cr < 0.2 * prev_context:
        return "prefix_invalidation"

    if turn.cr >= 0.5 * prev_context and write > 3 * prev_context:
        return "large_addition"

    return "incremental"


# ---------------------------------------------------------------------
# Context-size percentiles.
# ---------------------------------------------------------------------


def percentile(values: Iterable[float], pct: float) -> float:
    """Linear-interpolation percentile (the common "R type 7" default),
    ``0.0`` for an empty series."""

    data = sorted(values)
    if not data:
        return 0.0
    if len(data) == 1:
        return float(data[0])
    rank = (len(data) - 1) * (pct / 100.0)
    lower = int(rank)
    upper = min(lower + 1, len(data) - 1)
    if lower == upper:
        return float(data[lower])
    fraction = rank - lower
    return data[lower] * (1 - fraction) + data[upper] * fraction


# ---------------------------------------------------------------------
# Project resolution.
# ---------------------------------------------------------------------


def _encoded_project_dir(transcript_path: Path) -> str | None:
    parts = transcript_path.parts
    try:
        idx = parts.index("projects")
    except ValueError:
        return None
    if idx + 1 >= len(parts):
        return None
    return parts[idx + 1]


def resolve_project(
    transcript_path: Path, project_repo_names: Mapping[str, str]
) -> str:
    """Best-effort project alias for one transcript, from the encoded
    cwd directory Claude Code names it under (``.../projects/<encoded
    cwd>/...``, the real working directory with every ``/`` turned into
    ``-``).

    Matched against ``project_repo_names`` (alias -> that project's
    repo directory basename, from ``config/projects.yaml``'s
    ``repo_path``): the alias whose repo basename is the LONGEST
    matching substring of the encoded name wins, so an issue worktree
    like ``...-hermes-orchestrator-issue-INFRA-302`` still resolves to
    the ``hermes-orchestrator``-rooted project it was cut from, and a
    project whose repo name is itself a substring of another's is not
    shadowed by the shorter one. No match -> ``"unknown"``."""

    encoded = _encoded_project_dir(transcript_path)
    if encoded is None:
        return "unknown"
    best_alias = "unknown"
    best_len = -1
    for alias, repo_name in project_repo_names.items():
        needle = repo_name.replace("/", "-").replace("_", "-")
        if needle and needle in encoded and len(needle) > best_len:
            best_alias = alias
            best_len = len(needle)
    return best_alias


def load_project_repo_names(config_path: Path) -> dict[str, str]:
    """Minimal ``config/projects.yaml`` reader: alias -> repo directory
    basename, for :func:`resolve_project`.

    Deliberately does not import ``hermes_orchestrator.config``: that
    loader validates and merges the whole runtime settings tree
    (accounts, roles, policies, ...) and can refuse to load outside a
    fully configured operator host. This reads only the one
    ``projects: {<alias>: {repo_path: ...}}`` shape it needs, and
    tolerates a missing/unreadable/malformed file by returning ``{}``
    (every transcript then resolves to ``"unknown"`` rather than
    crashing the census)."""

    import yaml

    try:
        text = config_path.read_text()
    except OSError:
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    if not isinstance(data, dict):
        return {}
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return {}

    repo_root = config_path.resolve().parent.parent
    out: dict[str, str] = {}
    for alias, cfg in projects.items():
        if not isinstance(cfg, dict):
            continue
        repo_path_raw = cfg.get("repo_path")
        if not isinstance(repo_path_raw, str):
            continue
        name = repo_root.name if repo_path_raw == "." else Path(repo_path_raw).name
        out[str(alias)] = name
    return out


# ---------------------------------------------------------------------
# Merged-candidate join (read-only, review.settled receipts).
# ---------------------------------------------------------------------


def merged_candidates_by_project(
    db_path: Path, *, since: datetime, until: datetime
) -> dict[str, int]:
    """Count merged candidates per project within ``[since, until)``,
    joined from the durable ``review.settled`` control-operation
    receipts (see this module's docstring for why that table and not
    ``ci_merge_ledger``). Opened strictly read-only via a ``mode=ro``
    SQLite URI -- never opens the live state db for writing."""

    uri = f"file:{db_path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT project_key, result_json, created_at FROM "
            "control_operations WHERE kind = 'review.settled' "
            "AND created_at >= ? AND created_at < ?",
            (since.isoformat(), until.isoformat()),
        ).fetchall()
    finally:
        connection.close()

    counts: dict[str, int] = defaultdict(int)
    seen: set[str] = set()
    for row in rows:
        try:
            result = json.loads(row["result_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(result, dict) or result.get("outcome") != "merged":
            continue
        project_key = str(row["project_key"])
        dedup = result.get("review_id") or row["created_at"]
        key = f"{project_key}:{dedup}"
        if key in seen:
            continue
        seen.add(key)
        counts[project_key] += 1
    return dict(counts)


# ---------------------------------------------------------------------
# Report assembly and rendering.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CensusResult:
    generated_at: datetime
    window_days: float
    transcripts_scanned: int
    role_cost: dict[str, float]
    project_role_cost: dict[tuple[str, str], float]
    merged_by_project: dict[str, int]
    cause_tokens: dict[str, int]
    context_sizes: tuple[int, ...]

    def total_weighted_cost(self) -> float:
        return sum(self.role_cost.values())

    def children_share(self) -> float:
        total = self.total_weighted_cost()
        return 0.0 if total <= 0 else self.role_cost.get("children", 0.0) / total

    def cause_share(self, cause: str) -> float:
        total = sum(self.cause_tokens.values())
        return 0.0 if total <= 0 else self.cause_tokens.get(cause, 0) / total

    def cost_per_merged_candidate(self, project: str, role: str) -> float | None:
        count = self.merged_by_project.get(project, 0)
        if count <= 0:
            return None
        return self.project_role_cost.get((project, role), 0.0) / count

    def context_p50(self) -> float:
        return percentile(self.context_sizes, 50)

    def context_p90(self) -> float:
        return percentile(self.context_sizes, 90)


def build_census(
    *,
    transcripts: Iterable[tuple[str, Path]],
    seat_roles: Mapping[str, str],
    project_repo_names: Mapping[str, str],
    merged_by_project: Mapping[str, int],
    since: datetime,
    window_days: float,
    generated_at: datetime | None = None,
) -> CensusResult:
    """Pure accounting: no file globbing, no db connection -- callers
    (:func:`run_census`, or a test) supply the transcript list and the
    merged-candidate counts already joined."""

    generated_at = generated_at or datetime.now(UTC)
    since_epoch = since.timestamp()

    role_cost: dict[str, float] = defaultdict(float)
    project_role_cost: dict[tuple[str, str], float] = defaultdict(float)
    cause_tokens: Counter[str] = Counter()
    context_sizes: list[int] = []
    scanned = 0

    for profile_alias, path in transcripts:
        turns = scan_transcript_turns(
            path,
            profile_alias=profile_alias,
            seat_roles=seat_roles,
            since=since_epoch,
        )
        if not turns:
            continue
        scanned += 1
        project = resolve_project(path, project_repo_names)
        prev: Turn | None = None
        for turn in turns:
            role = turn.role_label()
            cost = turn.weighted_cost()
            role_cost[role] += cost
            project_role_cost[(project, role)] += cost
            context_sizes.append(turn.context)
            cause = classify_cache_write(turn, prev)
            if cause is not None:
                cause_tokens[cause] += turn.write
            prev = turn

    return CensusResult(
        generated_at=generated_at,
        window_days=window_days,
        transcripts_scanned=scanned,
        role_cost=dict(role_cost),
        project_role_cost=dict(project_role_cost),
        merged_by_project=dict(merged_by_project),
        cause_tokens=dict(cause_tokens),
        context_sizes=tuple(context_sizes),
    )


def render_markdown(result: CensusResult) -> str:
    lines = [
        f"# Token cost census — {result.generated_at.isoformat(timespec='seconds')}",
        "",
        f"Window: {result.window_days:g} day(s). "
        f"{result.transcripts_scanned} transcript(s) scanned. Weighted cost "
        "unit = uncached-input-token equivalents (output 5x, cache write "
        "1.25x/2x, cache read 0.1x -- INFRA-552).",
        "",
        "## Weighted cost per merged candidate, by project and role",
        "",
        "| project | role | weighted cost | merged candidates | "
        "cost / merged candidate |",
        "|---|---|---|---|---|",
    ]
    projects = sorted({project for project, _role in result.project_role_cost})
    for project in projects:
        merged = result.merged_by_project.get(project, 0)
        roles = sorted(
            role for (proj, role) in result.project_role_cost if proj == project
        )
        for role in roles:
            cost = result.project_role_cost[(project, role)]
            per_candidate = result.cost_per_merged_candidate(project, role)
            per_text = (
                f"{per_candidate:,.0f}" if per_candidate is not None else "— (0 merged)"
            )
            lines.append(
                f"| {project} | {role} | {cost:,.0f} | {merged} | {per_text} |"
            )
    lines += [
        "",
        "## Role share",
        "",
        f"- children's share of total weighted cost: "
        f"{result.children_share():.1%}",
        "",
        "## Cache-write causes",
        "",
        "| cause | share of cache-write tokens |",
        "|---|---|",
    ]
    for cause in CAUSE_LABELS:
        lines.append(f"| {cause} | {result.cause_share(cause):.1%} |")
    lines += [
        "",
        "## Context size",
        "",
        f"- p50: {result.context_p50():,.0f} tokens",
        f"- p90: {result.context_p90():,.0f} tokens",
        "",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------
# Orchestration and CLI.
# ---------------------------------------------------------------------


def _iter_profile_transcripts(
    claude_home: Path, since_epoch: float
) -> Iterable[tuple[str, Path]]:
    try:
        profile_dirs = sorted(
            p for p in claude_home.glob(".claude-max-*") if p.is_dir()
        )
    except OSError:
        return
    for profile_dir in profile_dirs:
        alias = profile_dir.name.removeprefix(".claude-")
        try:
            transcripts = list((profile_dir / "projects").rglob("*.jsonl"))
        except OSError:
            continue
        for transcript in transcripts:
            try:
                if transcript.stat().st_mtime < since_epoch:
                    continue
            except OSError:
                continue
            yield alias, transcript


def _load_seat_map(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        text = path.read_text()
    except OSError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def run_census(
    *,
    claude_home: Path,
    db_path: Path,
    out_path: Path,
    projects_config: Path,
    seat_map_path: Path | None = None,
    window_days: float = 1.0,
    now: datetime | None = None,
) -> CensusResult:
    """The full census: glob transcripts, join merged candidates from
    the state db (read-only), build the report and write it to
    ``out_path``. Returns the result so a caller (or a live sanity-
    check run) can print headline numbers without re-parsing the
    markdown."""

    now = now or datetime.now(UTC)
    since = now - timedelta(days=window_days)
    seat_roles = _load_seat_map(seat_map_path)
    project_repo_names = load_project_repo_names(projects_config)
    merged = merged_candidates_by_project(db_path, since=since, until=now)
    transcripts = list(_iter_profile_transcripts(claude_home, since.timestamp()))

    result = build_census(
        transcripts=transcripts,
        seat_roles=seat_roles,
        project_repo_names=project_repo_names,
        merged_by_project=merged,
        since=since,
        window_days=window_days,
        generated_at=now,
    )

    markdown = render_markdown(result)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown)
    return result


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    """The census arguments; the launcher's ``token-census`` subcommand
    (INFRA-559, the scheduled job's command) reuses them as a parent."""

    parser = argparse.ArgumentParser(
        prog="token-census",
        add_help=add_help,
        description=(
            "Per-task cost telemetry for the daily census (INFRA-555): "
            "weighted cost per merged candidate, per project and role; "
            "children's share; cache-rewrite causes; context-size "
            "percentiles."
        ),
    )
    parser.add_argument(
        "--days",
        type=float,
        default=1.0,
        help="census window in days (default: 1, the daily census)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("usage/token-latest.md"),
        help="markdown output path (default: usage/token-latest.md)",
    )
    parser.add_argument(
        "--claude-home",
        type=Path,
        default=Path.home(),
        help="directory containing the .claude-max-* profiles (default: $HOME)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path.home() / ".local" / "share" / "hermes-orchestrator" / "state.db",
        help="state db path, opened read-only (default: the live state db)",
    )
    parser.add_argument(
        "--projects-config",
        type=Path,
        default=Path("config/projects.yaml"),
        help="config/projects.yaml path, for project resolution",
    )
    parser.add_argument(
        "--seat-map",
        type=Path,
        default=None,
        help=(
            "optional JSON file mapping a session-id prefix to a seat "
            "role (coordinator/pr2-builder/ao-builder/ao-reviewer/"
            "pr2-reviewer), the live host-specific SEATS table"
        ),
    )
    return parser


def run(args: argparse.Namespace) -> int:
    result = run_census(
        claude_home=args.claude_home,
        db_path=args.db,
        out_path=args.out,
        projects_config=args.projects_config,
        seat_map_path=args.seat_map,
        window_days=args.days,
    )
    print(render_markdown(result), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
