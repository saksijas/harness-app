"""031 Task 14: the docs describe Pair as retired (final review M2 checked
them for "dormant" before; Pair is gone now, B-R21).

Ways the docs can mislead, written down first:
1. README's Pair section still documents `pair.enabled` and
   `default_for_intake` as settings, or calls Pair dormant ("not live in this
   build", waiting for design B) when B retired it;
2. HOW-IT-WORKS §3a says Pair is on by default, or not that it is retired;
3. the yolo lists (README and HOW-IT-WORKS) name Pair's guards among what
   holds for every run, or forget that the guard now checks a composed build
   agent, so a reader who adds `github.com` to the sandbox domains thinks no
   yolo run can push.
Each check reads the code too, so it fails again if Pair comes back without
the docs changing (or the docs without the code)."""

from pathlib import Path

import pytest

from switchboard.config import PAIR_RETIRED
from switchboard.core import migrations
from switchboard.workflow import kinds

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
HOW = (ROOT.parent / "HOW-IT-WORKS.md").read_text()


def _between(text: str, start: str, end: str) -> str:
    at = text.index(start)
    return text[at : text.index(end, at + len(start))]


def _drops_pair_tables() -> int:
    for version, statements in migrations.MIGRATIONS:
        if "DROP TABLE IF EXISTS pair_state" in statements:
            return version
    raise AssertionError("no migration drops pair_state")


def test_pair_is_retired_in_the_code():
    assert "pair" not in kinds.KINDS
    assert PAIR_RETIRED == "pair.* is retired; remove it"


def test_readme_pair_section_says_retired():
    section = _between(README, "## Pair mode (retired)", "## Composed tasks")
    assert "is retired" in section
    assert f"Migration {_drops_pair_tables()}" in section
    assert PAIR_RETIRED in section
    assert "not live in this build" not in section
    assert "default_for_intake" not in section


def test_how_it_works_pair_section_says_retired():
    section = _between(HOW, "## 3a. Pair mode (retired)", "**The pair tools.**")
    assert "Pair is retired" in section
    assert f"migration {_drops_pair_tables()}" in section
    assert "on by default" not in section


@pytest.mark.parametrize(
    ("doc", "start", "end"),
    [
        (README, "These still hold:", "Yolo never covers the orchestrator"),
        (HOW, "- **Yolo mode (on by default):**", "Narrower **permission grants**"),
    ],
    ids=["readme", "how-it-works"],
)
def test_yolo_lists_say_where_the_pair_guard_still_acts(doc, start, end):
    text = " ".join(_between(doc, start, end).split())
    assert "composed build agent" in text
    assert "agents never publish" in text
    assert "network_allowed_domains" in text
    assert "Pair's push and gh guards, the secrets scan" not in text
    assert "yolo Deliver run" not in text
