"""The pr-review mention grammar (ported from the Harness runbook and e2e
scenario 6)."""

import pytest

from switchboard.pr_review.grammar import (
    Help,
    Mention,
    Unparsable,
    mentions_bot,
    parse_mention,
)

BOT = "U0BOT"
PR = "https://github.com/acme/widgets/pull/7"
AT = f"<@{BOT}>"


def parse(text: str):
    return parse_mention(text, bot_user=BOT)


def test_plain_link_is_a_request() -> None:
    got = parse(f"{AT} {PR}")
    assert isinstance(got, Mention)
    assert [str(p) for p in got.prs] == ["acme/widgets#7"]
    assert (got.profile, got.context, got.mode) == (None, [], None)
    assert not got.rereview and not got.full


def test_slack_formatted_link_and_dedupe() -> None:
    got = parse(
        f"{AT} <{PR}|PR 7> and {PR}/files and https://github.com/acme/widgets/pull/8"
    )
    assert isinstance(got, Mention)
    assert [p.number for p in got.prs] == [7, 8]


def test_profile_and_context() -> None:
    got = parse(f"{AT} {PR} profile:Strict context: docs/a.md, `docs/b.md`")
    assert isinstance(got, Mention)
    assert got.profile == "strict"
    assert got.context == ["docs/a.md", "docs/b.md"]


@pytest.mark.parametrize("word", ["review-thread", "review-emoji", "review-silent"])
def test_mode_words(word: str) -> None:
    got = parse(f"{AT} {PR} {word}")
    assert isinstance(got, Mention) and got.mode == word


def test_mode_word_after_context_is_not_a_path() -> None:
    got = parse(f"{AT} {PR} context: a.md, b.md review-silent")
    assert isinstance(got, Mention)
    assert got.context == ["a.md", "b.md"]
    assert got.mode == "review-silent"


def test_rereview_full_review_silent() -> None:
    got = parse(f"{AT} re-review full review-silent")
    assert isinstance(got, Mention)
    assert got.prs == [] and got.rereview and got.full
    assert got.mode == "review-silent"


def test_rereview_without_full_is_delta() -> None:
    got = parse(f"{AT} re-review")
    assert isinstance(got, Mention) and got.rereview and not got.full


def test_rereview_with_link() -> None:
    got = parse(f"{AT} rereview {PR}")
    assert isinstance(got, Mention) and got.rereview and len(got.prs) == 1


def test_mention_without_link_or_rereview_gets_help() -> None:
    got = parse(f"{AT} hello")
    assert isinstance(got, Help)
    assert "re-review" in got.text and "profile:<id>" in got.text


def test_mention_inside_quote_ignored() -> None:
    got = parse(f"&gt; {AT} {PR}\nthanks")
    assert isinstance(got, Unparsable)
    assert isinstance(parse(f"> {AT} {PR}"), Unparsable)


def test_link_inside_quote_does_not_count() -> None:
    got = parse(f"&gt; {PR}\n{AT} hi")
    assert isinstance(got, Help)


def test_other_user_mention_is_not_the_bot() -> None:
    assert isinstance(parse(f"<@U9OTHER> {PR}"), Unparsable)
    assert mentions_bot(f"<@{BOT}|reviewer> x", BOT)
