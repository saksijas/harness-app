"""The hidden HTML markers that tell the agent's own review text apart."""

from __future__ import annotations

from typing import Final

#: Every marker name read as the agent's own (Harness wrote the second).
AGENT_MARKERS: Final = ("switchboard-pr-review", "harness-pr-review")
#: The one marker this build writes.
WRITE_MARKER: Final = "switchboard-pr-review"


def marker_line(sha: str, release: str) -> str:
    return f"<!-- {WRITE_MARKER} sha={sha} release={release} -->"


def finding_marker(fid: str) -> str:
    return f"<!-- {WRITE_MARKER} finding={fid} -->"


def is_agent_body(text: str) -> bool:
    return any(f"<!-- {name}" in text for name in AGENT_MARKERS)
