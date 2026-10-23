"""Final review M2: the docs do not describe Pair as live.

Ways the docs can mislead, written down first:
1. README's Pair section documents `pair.enabled` and `default_for_intake` as
   settings that act ("on for a laptop", "new deliveries start as a pair
   workflow") when nothing reads them in this build;
2. HOW-IT-WORKS says Pair "is on by default on a laptop";
3. the yolo lists (README and HOW-IT-WORKS) name Pair's push and gh guards
   among what still holds for every run, so a reader who adds `github.com`
   to the sandbox domains thinks a Deliver yolo run still cannot push.
Each check reads the code too, so it fails again if Pair goes live without
the docs changing (or the docs without the code)."""

from pathlib import Path

import pytest

from switchboard.core.models import DORMANT_WORKFLOW_KINDS

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
HOW = (ROOT.parent / "HOW-IT-WORKS.md").read_text()


def _between(text: str, start: str, end: str) -> str:
    at = text.index(start)
    return text[at : text.index(end, at + len(start))]


def test_pair_is_dormant_in_the_code():
    assert "pair" in DORMANT_WORKFLOW_KINDS


def test_readme_pair_section_says_dormant():
    section = _between(README, "## Pair mode", "## Telegram")
    assert "not live in this build" in section
    assert "roadmap 031" in section
    assert "on for a laptop" not in section
    assert "# new deliveries start as a pair workflow" not in section


def test_how_it_works_pair_section_says_dormant():
    section = _between(HOW, "## 3a. Pair mode", "**The pair tools.**")
    assert "is not live in" in section and "roadmap 031" in section
    assert "on by default" not in section


@pytest.mark.parametrize(
    ("doc", "start", "end"),
    [
        (README, "These still hold:", "Yolo never covers the orchestrator"),
        (HOW, "- **Yolo mode (on by default):**", "Narrower **permission grants**"),
    ],
    ids=["readme", "how-it-works"],
)
def test_yolo_lists_do_not_count_pair_guards_as_holding(doc, start, end):
    text = " ".join(_between(doc, start, end).split())
    assert "apply only to Pair runs" in text
    assert "network_allowed_domains" in text
    assert "Pair's push and gh guards, the secrets scan" not in text
    assert "Pair's push and gh guards and the pre-push secrets scan;" not in text
