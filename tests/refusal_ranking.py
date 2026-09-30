"""INFRA-561: the refusal-code frequency ranking, checked in so it reproduces.

The ranking behind ``docs/infra-561-batch1-notes.md``: for every code in a
pending list (by default ``PENDING_CLEAR`` as it is on ``origin/main``, the
pre-batch base), count the ``events`` rows whose ``payload_json`` holds the
code as an EXACT string value at any depth under any key. The exact-value
walk avoids both a fixed-key lookup (which misses nested ``cause`` fields)
and a substring scan (which false-matches prose such as review text).

The ``literal sites`` column counts the source lines under
``src/hermes_orchestrator`` (the registry module itself excluded) that hold
the code as a double-quoted string literal -- every raise site, tuple entry
and comparison that names it, not only the ones the AST scanner reads.

The query is one read-only statement, on a ``mode=ro`` connection that can
never write::

    SELECT payload_json FROM events

Run it from a checkout (never writes live state)::

    uv run python -m tests.refusal_ranking \\
        --db ~/.local/share/hermes-orchestrator/state.db --ref origin/main
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import types
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

#: The one statement the ranking reads.
RANKING_QUERY = "SELECT payload_json FROM events"

_REFUSALS_PATH = "src/hermes_orchestrator/refusals.py"
_PACKAGE = Path(__file__).resolve().parent.parent / "src" / "hermes_orchestrator"


def string_values(value: object) -> Iterator[str]:
    """Every string value in a decoded JSON document, at any depth."""

    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from string_values(item)


def rank(payloads: Iterable[str], pending: Iterable[str]) -> list[tuple[str, int]]:
    """``(code, events)`` for every pending code with at least one hit,
    most frequent first (ties by code). One event counts once per code."""

    codes = frozenset(pending)
    counts: Counter[str] = Counter()
    for raw in payloads:
        try:
            document = json.loads(raw)
        except (TypeError, ValueError):
            continue
        counts.update(codes.intersection(string_values(document)))
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def read_only_payloads(database: Path) -> Iterator[str]:
    """``payload_json`` of every event, through a read-only connection."""

    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        for (payload,) in connection.execute(RANKING_QUERY):
            yield payload
    finally:
        connection.close()


def pending_at(ref: str, repo: Path) -> frozenset[str]:
    """``PENDING_CLEAR``'s codes as they are at git ``ref``."""

    source = subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:{_REFUSALS_PATH}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    name = f"_refusals_at_{abs(hash(ref))}"
    module = types.ModuleType(name)
    sys.modules[name] = module  # dataclasses resolve their own module
    try:
        exec(compile(source, f"{ref}:{_REFUSALS_PATH}", "exec"), module.__dict__)
    finally:
        sys.modules.pop(name, None)
    return frozenset(module.PENDING_CLEAR)


def literal_sites(codes: Iterable[str], package: Path = _PACKAGE) -> dict[str, int]:
    """Per code, the source lines holding it as a ``"code"`` literal."""

    counts = dict.fromkeys(codes, 0)
    for path in sorted(package.rglob("*.py")):
        if path.name == "refusals.py":
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            for code in counts:
                if f'"{code}"' in line:
                    counts[code] += 1
    return counts


def table(
    ranking: list[tuple[str, int]],
    registered: Iterable[str],
    sites: dict[str, int],
) -> str:
    """The notes' markdown table: rank, code, live events, literal sites,
    batch status."""

    done = frozenset(registered)
    lines = [
        "| rank | code | live events | literal sites | status |",
        "|---|---|---|---|---|",
    ]
    for position, (code, count) in enumerate(ranking, start=1):
        status = "registered" if code in done else "pending"
        lines.append(
            f"| {position} | {code} | {count} | {sites.get(code, 0)} | {status} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    from hermes_orchestrator.refusals import REFUSALS

    pending = pending_at(args.ref, args.repo)
    ranking = rank(read_only_payloads(args.db.expanduser()), pending)
    print(f"pending codes at {args.ref}: {len(pending)}")
    print(f"pending codes with a live hit: {len(ranking)}")
    sites = literal_sites(code for code, _ in ranking)
    print(table(ranking, REFUSALS, sites))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
