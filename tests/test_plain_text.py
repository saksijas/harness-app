"""INFRA-623: plain-language hygiene for text posted to GitHub."""

from __future__ import annotations

from hermes_orchestrator.plain_text import hygiene


def test_internal_phrasing_becomes_plain_language() -> None:
    assert hygiene("Per operator ruling 12, retries are capped.") == (
        "Platform rule: retries are capped."
    )
    assert hygiene("We kept it as operator ruling 7 said.") == (
        "We kept it as a platform rule said."
    )
    text = hygiene(
        "Per Linear the scope grew; the Coordinator said stop in this thread."
    )
    assert "Linear" not in text
    assert "Coordinator" not in text
    assert "thread" not in text
    assert "Per the project tracker" in text


def test_bare_ticket_and_ruling_ids_are_glossed_once() -> None:
    text = hygiene("INFRA-623 follows INFRA-621. INFRA-623 again; see ruling 4.")
    assert text.count("INFRA-623 (an internal work item)") == 1
    assert "INFRA-621 (an internal work item)" in text
    assert "ruling 4 (a standing platform rule)" in text
    assert hygiene("Fixes INFRA-9.", glossary={"INFRA-9": "retry cap"}) == (
        "Fixes INFRA-9 (retry cap)."
    )
    assert hygiene("Uses UTF-8 and SHA-256.") == "Uses UTF-8 and SHA-256."


def test_hygiene_is_idempotent() -> None:
    sample = (
        "Per operator ruling 3, see INFRA-5 and INFRA-5, ruling 9, ruling 9.\n"
        "Per Linear, this thread agreed. INFRA-7 (already explained)."
    )
    once = hygiene(sample)
    assert hygiene(once) == once


def test_code_urls_and_path_line_refs_are_untouched() -> None:
    protected = (
        "```\nper Linear INFRA-1 this thread\n```\n"
        "`INFRA-2` and https://linear.app/x/issue/INFRA-3/per-linear "
        "and src/hermes_orchestrator/github.py:2325 and a.py:10-12 "
        "and ```unterminated INFRA-4 per Linear"
    )
    assert hygiene(protected) == protected
    mixed = hygiene("INFRA-8 then `INFRA-8` in src/x.py:3")
    assert mixed == "INFRA-8 (an internal work item) then `INFRA-8` in src/x.py:3"


def test_digit_led_team_key_is_glossed_once_and_lookalikes_untouched() -> None:
    text = hygiene("1ALL-3736 then 1ALL-3736 again.")
    assert text.count("1ALL-3736 (an internal work item)") == 1
    plain = "Dated 2026-09-29 using UTF-8 and SHA-256."
    assert hygiene(plain) == plain
    assert hygiene(text) == text


def test_mid_sentence_ruling_is_lower_case_plain_text() -> None:
    out = hygiene("Fixes 1ALL-3736 per operator ruling 12: see INFRA-605.")
    assert out == (
        "Fixes 1ALL-3736 (an internal work item) under a platform rule, "
        "see INFRA-605 (an internal work item)."
    )


def test_sentence_start_ruling_keeps_platform_rule_prefix() -> None:
    assert hygiene("Done. Per operator ruling 12, retries are capped.") == (
        "Done. Platform rule: retries are capped."
    )
    assert hygiene("Ok\nPer operator ruling 3: stop.") == "Ok\nPlatform rule: stop."
