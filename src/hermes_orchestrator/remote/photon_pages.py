"""Deterministic whole-line pagination for explicit Photon detail replies
(INFRA-250).

``PhotonGateway`` still bounds every reply to ``REPLY_MAX_LENGTH`` (300
characters) via ``_screen_and_truncate`` -- that silent, single-page
truncation is what a plain ``status`` command keeps getting. Pagination
here is a SEPARATE, explicit mechanism an operator opts into with
``detail PROJECT [TOPIC] [PAGE]``: rather than silently dropping
whatever does not fit, the full report is split into a fixed sequence
of numbered pages up front, and the operator asks for one page at a
time. Splitting only ever happens on a line boundary -- a field is
never cut mid-way into view -- except for the pathological case of one
single line that is itself longer than a page, which is hard-wrapped
at the character bound so pagination can never fail to make progress.
"""

from __future__ import annotations

_MIN_PAGE_SIZE = 8


def _footer_text(index: int, total: int) -> str:
    return f"({index}/{total})"


def _hard_wrap(line: str, width: int) -> list[str]:
    """Split one line into whole chunks of at most ``width`` characters.

    Used only for the pathological single line that is longer than a
    full page on its own -- everything else splits on line boundaries.
    An empty line yields exactly one empty chunk so it is never
    dropped.
    """

    if not line:
        return [""]
    return [line[start : start + width] for start in range(0, len(line), width)]


def paginate(
    text: str, *, page_size: int = 300, footer: bool = True
) -> tuple[str, ...]:
    """Split ``text`` into whole-line pages of at most ``page_size`` chars.

    Splitting happens only at line boundaries: a page never ends
    mid-line unless the line itself exceeds ``page_size``, in which
    case that single line is hard-wrapped into consecutive full-width
    chunks. When ``footer`` is true and the result has more than one
    page, every page carries a trailing ``(i/N)`` line and that footer
    line's own length is charged against ``page_size`` -- the footer is
    never what pushes a page over the bound. The result is
    deterministic: the same input and options always produce the same
    pages.
    """

    if page_size < _MIN_PAGE_SIZE:
        raise ValueError(f"page_size must be at least {_MIN_PAGE_SIZE}")

    source_lines = text.splitlines()
    if not source_lines:
        source_lines = [""]

    def atoms_for(width: int) -> list[str]:
        # Break every source line that is too long for ``width`` on its
        # own into hard-wrapped chunks so no atom handed to ``pack``
        # ever exceeds the budget it is packed against.
        result: list[str] = []
        for line in source_lines:
            if len(line) > width:
                result.extend(_hard_wrap(line, width))
            else:
                result.append(line)
        return result

    def pack(atoms: list[str], budget: int) -> list[list[str]]:
        pages: list[list[str]] = []
        current: list[str] = []
        used = 0
        for atom in atoms:
            cost = len(atom) + (1 if current else 0)
            if current and used + cost > budget:
                pages.append(current)
                current = []
                used = 0
                cost = len(atom)
            current.append(atom)
            used += cost
        if current or not pages:
            pages.append(current)
        return pages

    if not footer:
        pages = pack(atoms_for(page_size), page_size)
        return tuple("\n".join(page) for page in pages)

    # The footer's width depends on the page count, and the page count
    # depends on how much budget (for both hard-wrapping and packing)
    # the footer leaves -- settle both by iterating until the page
    # count stops changing. Digit growth in the total is the only thing
    # that can change the footer width, so this converges in a handful
    # of steps; the bound below is just a defensive backstop.
    budget = page_size
    pages = pack(atoms_for(budget), budget)
    for _ in range(64):
        if len(pages) <= 1:
            # A single page never carries a footer.
            return tuple("\n".join(page) for page in pages)
        total_guess = len(pages)
        footer_len = len(_footer_text(total_guess, total_guess))
        next_budget = page_size - footer_len - 1
        if next_budget < 1:
            raise ValueError("page_size too small to fit the footer")
        next_pages = pack(atoms_for(next_budget), next_budget)
        if len(next_pages) == total_guess:
            pages = next_pages
            break
        budget = next_budget
        pages = next_pages
    total = len(pages)
    return tuple(
        "\n".join([*page, _footer_text(index, total)])
        for index, page in enumerate(pages, start=1)
    )


def page_of(
    text: str, page: int, *, page_size: int = 300, footer: bool = True
) -> str:
    """Return page ``page`` (1-based) of ``text``, or a not-found message.

    The not-found text is deliberately short and carries only the
    requested page number and the true page count -- never any part of
    ``text`` itself.
    """

    pages = paginate(text, page_size=page_size, footer=footer)
    if page < 1 or page > len(pages):
        return f"No page {page}; {len(pages)} page(s)."
    return pages[page - 1]
