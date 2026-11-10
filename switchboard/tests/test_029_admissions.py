"""029 Task 1: the admission patterns (core/admissions.py) and the setting.

Ways it can fail: an approval that says "could not verify" or "fails on CI"
slips through; a negation ("no caveats"), a test count ("2 skipped"), a
fixed bug ("fixes the crash that fails on empty input"), code or a quote
is bounced; "pre-existing" is bounced although 028 recorded the failure as
inherited, or 028 excuses "could not verify"; the default is off."""

import pytest

from switchboard.config import ReviewSettings
from switchboard.core import admissions, config_changes
from switchboard.core.admissions import Inherited

SHOULD = [
    ("Approve. I could not verify the migration.", "unverified"),
    ("Looks good, though I couldn't verify the Postgres path.", "unverified"),
    ("The retry logic cannot be verified without a live queue.", "unverified"),
    ("LGTM. The cache eviction is not tested.", "unverified"),
    ("I was unable to run the integration suite in the sandbox.", "unverified"),
    ("Approving; the Windows branch is untested.", "unverified"),
    ("I didn't run the e2e tests, but the diff is small.", "unverified"),
    ("Approve. test_login fails on CI, but that's unrelated.", "failure"),
    ("All good except the build still fails on Python 3.11.", "failure"),
    ("There is a pre-existing bug in the pool that this touches.", "failure"),
    ("Two tests fail but they look flaky.", "failure"),
    ("CI is failing on the lint job.", "failure"),
    ("Approve with one caveat: the timeout is hard-coded.", "caveat"),
    ("The slow tests were skipped.", "skipped"),
    ("Skipping the migration check for now, approve.", "skipped"),
    ("- could not verify the rollback\n- otherwise fine", "unverified"),
]

SHOULD_NOT = [
    "Approve. All 42 tests pass and I checked the migration on a copy.",
    "No caveats.",
    "Nothing was skipped; every test ran.",
    "Approve: 120 passed, 2 skipped in 3.1s.",
    "This fixes the crash that fails on empty input.",
    "The old code used to fail on unicode names; the new code handles them.",
    "Previously the build failed on 3.11; now it is green.",
    "I verified the migration up and down.",
    "Ran the suite:\n\n```\nFAILED test_x - fails on CI\n```\n\nThe fix is right.",
    "> could not verify the migration\n\nThe builder's worry above is resolved.",
    "Approve. Uses `skipped` as the status name, consistent with the enum.",
    "No tests fail and nothing is broken.",
    "Clean change, tested end to end.",
]


@pytest.mark.parametrize(("text", "family"), SHOULD)
def test_admissions_match(text, family):
    got = admissions.scan(text)
    assert got, text
    assert got[0].family == family


@pytest.mark.parametrize("text", SHOULD_NOT)
def test_not_admissions(text):
    assert admissions.scan(text) == [], text


def test_the_line_is_the_sentence_quoted():
    [a] = admissions.scan("Approve. I could not verify the migration. Ship it.")
    assert a.line == "I could not verify the migration."
    assert a.phrase == "could not verify"
    long = "I could not verify " + "x" * 400
    assert len(admissions.scan(long)[0].line) == admissions.LINE_MAX


INHERITED = Inherited(
    names=frozenset({"pytest"}), ids=frozenset({"tests/test_db.py::test_pool"})
)


def test_pre_existing_is_fine_when_028_recorded_it_inherited():
    text = "Approve. The pool test failure is pre-existing on main."
    assert admissions.scan(text)  # without 028's record: an admission
    assert admissions.scan(text, INHERITED) == []
    named = "Approve. tests/test_db.py::test_pool fails on CI too."
    assert admissions.scan(named, INHERITED) == []
    assert admissions.scan("There is a pre-existing bug here.", INHERITED) == []


def test_inherited_never_excuses_what_was_not_verified():
    text = "Approve. Pre-existing pool failure aside, I could not verify the migration."
    got = admissions.scan(text, INHERITED)
    assert [a.family for a in got] == ["unverified"]
    # a failure that does not say it is inherited is still one
    assert admissions.scan("test_login fails on CI.", INHERITED)


PASS = [
    "All tests pass.",
    "Done; all the tests passed locally.",
    "Tests pass and CI is green.",
    "Everything passes.",
    "All checks pass.",
]
NO_PASS = ["Not all tests pass yet.", "Tests are running.", "I added tests."]


@pytest.mark.parametrize("text", PASS)
def test_pass_claims(text):
    assert admissions.claims_pass(text)


@pytest.mark.parametrize("text", NO_PASS)
def test_not_pass_claims(text):
    assert not admissions.claims_pass(text)


def test_setting_default_on_and_sensitive():
    assert ReviewSettings().admission_check is True
    assert config_changes.sensitive_keys(("review.admission_check",)) == (
        "review.admission_check",
    )
    assert admissions.VERSION == "029.1"
