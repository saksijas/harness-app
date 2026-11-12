"""082: the ticket judge's pure rules (spec 2026-11-12-082 D3, D4), a table.

Ways they can fail, written before the code: an answer that is not one
readable JSON object is reused; a confidence out of 0..1, a boolean or a
word is read; a prose or fenced answer with the JSON at its end is lost; an
unavailable, non-candidate or low-confidence key is reused; keywords come
from URLs, paths or fenced code."""

import pytest

from switchboard.linear import ticket_judge as tj

PARSE = [
    ('{"ticket": "ENG-1", "confidence": 0.9, "reason": "same"}',
     ("ENG-1", 0.9, "same")),
    ('Sure.\n```json\n{"ticket": "eng-1", "confidence": "0.8"}\n```',
     ("ENG-1", 0.8, "")),
    ('{"ticket": null, "confidence": 0.1, "reason": "x"}', (None, 0.1, "x")),
    ('{"ticket": "none", "confidence": 1}', (None, 1.0, "")),
    ('{"ticket": "ENG-1", "confidence": 1.5}', None),
    ('{"ticket": "ENG-1", "confidence": true}', None),
    ('{"ticket": "ENG-1", "confidence": "high"}', None),
    ('{"ticket": "not a key", "confidence": 0.9}', None),
    ('{"confidence": 0.9}', None),
    ("ENG-1, I am sure", None),
    ("", None),
    # the LAST readable object wins
    ('{"ticket": "ENG-1", "confidence": 0.9} then {"ticket": "ENG-2",'
     ' "confidence": 0.95}', ("ENG-2", 0.95, "")),
]  # fmt: skip


@pytest.mark.parametrize(("text", "want"), PARSE)
def test_parse_reply(text, want):
    assert tj.parse_reply(text) == want


def _cand(key: str, available: bool = True) -> tj.Candidate:
    return tj.Candidate(
        key=key, issue_id="i", title="t", url="u", state="Todo",
        state_type="unstarted", assignee_id=None, created_at="c", score=3,
        title_hits=1, available=available, note=None if available else "theirs",
    )  # fmt: skip


CANDS = [_cand("ENG-1"), _cand("ENG-2", available=False)]
DECIDE = [
    (("ENG-1", 0.7, "same"), "ENG-1"),
    (("ENG-1", 0.69, "close"), "new"),
    (("ENG-2", 0.99, "same"), "new"),  # unavailable: never reused
    (("ENG-3", 0.99, "same"), "new"),  # not a candidate
    ((None, 0.9, "different"), "new"),
    (None, "new"),  # unreadable
]


@pytest.mark.parametrize(("reply", "choice"), DECIDE)
def test_decide(reply, choice):
    assert tj.decide(reply, CANDS)[0] == choice


def test_keywords_skip_urls_paths_and_code():
    text = (
        "Fix the checkout timeout https://github.com/acme/app/pull/4010 in"
        " /opt/app/services/payments.py ```traceback overflowing```"
    )
    assert tj.keywords_of(text) == ["checkout", "timeout"]
