"""Deterministic whole-line pagination for Photon detail replies (INFRA-250)."""

from __future__ import annotations

from hermes_orchestrator.remote.photon_pages import page_of, paginate


def test_short_text_is_a_single_page_with_no_footer() -> None:
    pages = paginate("a\nb\nc", page_size=300)

    assert pages == ("a\nb\nc",)


def test_empty_text_is_one_empty_page() -> None:
    assert paginate("") == ("",)
    assert page_of("", 1) == ""


def test_splits_only_on_whole_line_boundaries() -> None:
    text = "\n".join(f"line{index:03d}" for index in range(60))

    pages = paginate(text, page_size=100)

    assert len(pages) > 1
    for page in pages:
        body = page.rsplit("\n", 1)[0] if len(pages) > 1 else page
        for line in body.splitlines():
            # every non-footer line is a whole source line, never a
            # fragment of one
            assert line == "" or line.startswith("line")


def test_every_page_is_at_most_page_size_including_the_footer() -> None:
    text = "\n".join(f"line{index:03d}" for index in range(200))

    pages = paginate(text, page_size=100)

    assert len(pages) > 1
    for page in pages:
        assert len(page) <= 100


def test_footer_present_only_when_more_than_one_page() -> None:
    single = paginate("only one short line", page_size=300)
    assert len(single) == 1
    assert "(1/1)" not in single[0]

    text = "\n".join(f"line{index:03d}" for index in range(60))
    multi = paginate(text, page_size=100)
    assert len(multi) > 1
    for index, page in enumerate(multi, start=1):
        assert page.endswith(f"({index}/{len(multi)})")


def test_footer_disabled_omits_the_page_marker() -> None:
    text = "\n".join(f"line{index:03d}" for index in range(60))

    pages = paginate(text, page_size=100, footer=False)

    assert len(pages) > 1
    for page in pages:
        assert "(" not in page or "line" in page.split("(")[-1]
        assert len(page) <= 100


def test_a_single_line_longer_than_a_page_is_hard_wrapped() -> None:
    long_line = "x" * 950

    pages = paginate(long_line, page_size=300)

    assert len(pages) > 1
    for page in pages:
        assert len(page) <= 300
    # Reconstructing the wrapped body (stripping each page's own footer)
    # recovers exactly the original line: nothing was dropped.
    body = "".join(
        page.rsplit("\n", 1)[0] if len(pages) > 1 else page for page in pages
    )
    assert body == long_line


def test_boundary_exact_page_size_stays_one_page() -> None:
    exact = "a" * 300

    pages = paginate(exact, page_size=300)

    assert len(pages) == 1
    assert pages[0] == exact


def test_boundary_one_char_over_page_size_splits() -> None:
    over = "a" * 301

    pages = paginate(over, page_size=300)

    assert len(pages) > 1


def test_pagination_is_deterministic() -> None:
    text = "\n".join(f"field-{index}: value" for index in range(40))

    first = paginate(text, page_size=120)
    second = paginate(text, page_size=120)

    assert first == second


def test_page_of_returns_the_requested_page() -> None:
    text = "\n".join(f"line{index:03d}" for index in range(60))
    pages = paginate(text, page_size=100)

    assert page_of(text, 1, page_size=100) == pages[0]
    assert page_of(text, len(pages), page_size=100) == pages[-1]


def test_page_of_out_of_range_reports_page_count_without_leaking_content() -> None:
    text = "secret-field: do-not-leak\n" * 5

    message = page_of(text, 999, page_size=100)

    assert message.startswith("No page 999; ")
    assert message.endswith(" page(s).")
    assert "secret-field" not in message
    assert "do-not-leak" not in message


def test_page_of_rejects_page_zero_and_negative() -> None:
    assert page_of("abc", 0).startswith("No page 0; ")
    assert page_of("abc", -1).startswith("No page -1; ")
