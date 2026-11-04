"""CC8 Task 1: the turn-end classifier (core/turn_end.py) and its settings.

Ways it can fail: a closing "shall I?" slips through; a courtesy line, a
rhetorical question answered at once, code or a follow-up recommendation
is nudged; the defaults or the SENSITIVE flag are wrong."""

import pytest

from switchboard.config import Settings, TurnEndSettings
from switchboard.core import config_changes, turn_end

SHOULD = [
    (
        "Implemented the login form and wired it to the API. Shall I add tests?",
        "permission",
    ),
    ("Done with the parser.\n\nWant me to also update the README?", "permission"),
    ("Would you like me to open the PR now?", "permission"),
    (
        "Refactor is in place. Let me know if you want me to refactor the helper "
        "as well.",
        "permission",
    ),
    ("Do you want me to proceed with the migration?", "permission"),
    ("Should I go ahead and delete the old endpoint?", "permission"),
    (
        "All green. I can add a regression test for the race if you'd like.",
        "permission",
    ),
    ("The fix is ready.\n\nProceed?", "permission"),
    ("Shall I add tests? Or ship it as is?", "permission"),
    ("Shall I add tests?\n\nThanks!", "permission"),
    ("Let me know whether I should bump the version too.", "permission"),
    ("I found the leak in the pool. **Should I fix it in this PR?**", "permission"),
    ("Can I go ahead with the rename across the repo?", "permission"),
    (
        "Two ways to do it:\n\n- **Option A**: keep the cache, invalidate on "
        "write.\n- **Option B**: drop the cache.\n\nWhich do you prefer?",
        "options",
    ),
    ("Options:\n1. Keep the retry loop\n2. Move it into the client", "options"),
    (
        "Tests pass.\n\nRecommended: switch the importer to the batch API.",
        "recommendation",
    ),
    ("I recommend we drop the legacy flag entirely.", "recommendation"),
    (
        "Summary of findings.\n\nMy recommendation is to split the module in two.",
        "recommendation",
    ),
]

SHOULD_NOT = [
    "Done. Added tests for login; all 12 pass.",
    "Should I have used a dataclass here? I did consider it, but the dict keeps "
    "the JSON shape, so I kept it.",
    "Added a `should_i_retry()` helper and its tests.",
    "Wrote the snippet:\n\n```python\n# shall I?\nprint('x')\n```\n\nAll done.",
    "Let me know if you have any questions.",
    "Shipped the fix. Let me know if anything breaks.",
    "I recommend a follow-up PR to rename the module (out of scope here).",
    "Option A was slower and Option B faster; I went with Option B and implemented it.",
    "Shall I add tests? Yes: added 4 tests in test_login.py. All pass.",
    "Fixed the bug. Should we ever need IPv6, the parser already handles it.",
    "Two options:\n\n- Option A: keep the cache\n- Option B: drop it\n\nI chose "
    "Option B and removed the cache.",
    "> Shall I add tests?\n\nThe brief asked that; I added them.",
    "Recommended: switch to the batch API. Done: the importer now uses it.",
    "",
    "Ready to merge. Thanks!",
]


@pytest.mark.parametrize(("text", "kind"), SHOULD)
def test_matches_a_closing_ask(text, kind):
    got = turn_end.classify(text)
    assert got is not None, text
    assert got.kind == kind
    assert got.phrase and got.sentence
    assert len(got.sentence) <= 200


@pytest.mark.parametrize("text", SHOULD_NOT)
def test_leaves_a_decided_turn_alone(text):
    assert turn_end.classify(text) is None, text


def test_the_phrase_names_what_matched():
    got = turn_end.classify("Implemented it. Shall I add tests?")
    assert got is not None
    assert got.phrase == "shall i"
    assert got.sentence == "Shall I add tests?"


def test_texts_and_caps():
    m = turn_end.classify("Shall I add tests?")
    assert m is not None
    normal = turn_end.nudge_text(m, away=False)
    assert normal.startswith(turn_end.NUDGE)
    assert turn_end.NUDGE == (
        "You ended by asking permission for work that's in scope. Decide and "
        "do it now, or say exactly what you need from the operator and why only "
        "they can decide."
    )
    assert 'Your message ended with: "Shall I add tests?"' in normal
    away = turn_end.nudge_text(m, away=True)
    assert away.startswith(turn_end.NUDGE_AWAY) and "away" in away
    s = TurnEndSettings()
    assert (s.nudge, s.max_nudges_per_run, s.max_nudges_away) == (True, 3, 5)
    assert turn_end.cap(s, away=False) == 3
    assert turn_end.cap(s, away=True) == 5
    assert turn_end.cap(TurnEndSettings(nudge=False), away=True) == 0


def test_settings_and_sensitive():
    assert Settings.model_fields["turn_end"].default_factory is TurnEndSettings
    assert config_changes.sensitive_keys(("turn_end.nudge",)) == ("turn_end.nudge",)
