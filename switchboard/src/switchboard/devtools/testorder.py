"""pytest plugin: run the longest test files first (035).

`uv run sb-test` passes `-p switchboard.devtools.testorder`. With xdist's
`--dist load --maxschedchunk 2` the workers take two tests at a time in
collection order, so the files that take longest (a 230 s test, a 570 s file)
start at once, spread over the workers, instead of last on one worker, which
would set the wall time on its own.

The order comes from `tests/durations.json` under the rootdir: seconds per
test file, written by `sb-test full --record-durations`. A file with no record
counts as the median. Tests keep their order inside a file, and files with the
same time keep their collection order, so every worker collects the same
order (xdist checks it). No file, no change.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import pytest

DURATIONS = "tests/durations.json"


def load(rootpath: Path) -> dict[str, float]:
    path = rootpath / DURATIONS
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): float(v) for k, v in data.items() if isinstance(v, int | float)}


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> None:
    durations = load(config.rootpath)
    if not durations:
        return
    median = statistics.median(durations.values())

    def seconds(item: pytest.Item) -> float:
        return durations.get(item.nodeid.split("::", 1)[0], median)

    items.sort(key=lambda item: -seconds(item))  # stable: file order kept
