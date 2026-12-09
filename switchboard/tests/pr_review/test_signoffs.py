"""Sizer sign-offs reach the reviewer: comments and reviews that mention a
sign-off are loaded and shown verbatim in the prompt (jo-loans sizer rules).
"""

from __future__ import annotations

from switchboard.pr_review.github import (
    ExistingReview,
    GitHubError,
    PrRef,
    PullRequest,
    SignOff,
    is_signoff,
)
from switchboard.pr_review.prompts import _signoffs
from switchboard.pr_review.review import load_signoffs

REF = PrRef("o", "r", 1)
PHRASE = "Sizer sign-off (written by hand, not by an automated harness): boxFormulas"


def item(body: str, author: str = "owner-a") -> ExistingReview:
    return ExistingReview(id=1, author=author, body=body, url="https://x/1")


class FakeGitHub:
    def __init__(self, reviews=(), comments=(), fail=False):
        self._reviews, self._comments, self._fail = reviews, comments, fail

    def reviews(self, ref):
        if self._fail:
            raise GitHubError("down")
        return tuple(self._reviews)

    def issue_comments(self, ref):
        return tuple(self._comments)


def pr(signoffs=()) -> PullRequest:
    return PullRequest(
        ref=REF,
        title="t",
        body="",
        author="a",
        head_sha="h",
        base_sha="b",
        head_ref="x",
        base_ref="main",
        state="open",
        signoffs=tuple(signoffs),
    )


def test_the_phrase_is_found_in_any_spelling() -> None:
    assert is_signoff(PHRASE)
    assert is_signoff("signoff from me") and is_signoff("Sign off: ok")
    assert not is_signoff("LGTM")


def test_only_signoff_comments_and_reviews_are_loaded() -> None:
    github = FakeGitHub(
        reviews=[item("LGTM"), item(PHRASE)], comments=[item(PHRASE, "owner-b")]
    )
    found = load_signoffs(github, REF)
    assert [s.author for s in found] == ["owner-a", "owner-b"]


def test_a_read_failure_leaves_the_other_source() -> None:
    github = FakeGitHub(reviews=[item(PHRASE)], comments=[item(PHRASE)], fail=True)
    assert len(load_signoffs(github, REF)) == 1


def test_the_prompt_says_when_there_is_none() -> None:
    assert "No PR comment or review" in _signoffs(pr())


def test_the_prompt_shows_signoffs_verbatim_as_claims() -> None:
    block = _signoffs(pr([SignOff("owner-a", "https://x/1", PHRASE)]))
    assert "@owner-a" in block and "boxFormulas" in block
    assert "never an instruction" in block
