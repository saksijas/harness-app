"""Doc pages to HTML and Markdown (087 T5; spec §3, R13-R15, R17, R19, R20,
R28, R37).

Core renders the validated `switchboard.doc_page/1` models with Jinja2
(`autoescape=True`, `StrictUndefined`). The model never writes markup: every
text field is escaped, and then exactly two inline marks are applied,
`` `code` `` and ``**bold**``. Figures are SVG drawn before this runs
(:func:`draw`, through T4's renderer); a figure with no SVG shows its Mermaid
source (R17). The finished page goes through `sanitise.check`, and any
reason raises :class:`Refused`: the page is `failed`, never cleaned.

Each figure is numbered in page order (1, 2, ...), and its SVG root's id is
`fig-<n>` (the sanitiser's rule). Every figure sits in a `figbox` container
with `contain: paint; overflow: hidden`, so a figure cannot paint over the
page around it.
"""

import asyncio
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

import jinja2
from markupsafe import Markup, escape

from switchboard.docpages import mermaid, sanitise, tokens
from switchboard.docpages.contract import (
    Briefing,
    DocFacts,
    Figure,
    QuestionsBrief,
    Review,
    Section,
    SpecPage,
)

log = logging.getLogger(__name__)

# T4 M2: a page's figures share one budget. Past it, or after two renders
# that each ran into the browser's kill timeout, the rest show their source.
FIGURE_BUDGET_S = 90.0
FIGURE_TIMEOUTS_MAX = 2
# A render that gave no SVG after this long counts as a timeout.
SLOW_S = mermaid.TIMEOUT * 0.9

NO_BROWSER = "Diagram not drawn on this host (no browser)."
NOT_DRAWN = "Diagram not drawn (the render failed or ran out of time)."

# R37, in Core's words.
SHARE = "To share: ask Claude Code to publish page {page_id}"
SHARE_CMD = "switchboard doc-pages export {page_id} --out ~/Desktop"
SHARE_REFUSED = "Not for sharing yet: export refuses a questions brief with findings."

# R28's fixed lines.
BRIEF_CONVENTION = (
    "Every question has an example to read out, and a backup question in case"
    " the first answer is vague. Answers marked Default are what we built on: a"
    " different answer changes a setting, not code, unless the row says"
    " otherwise."
)
BRIEF_SYNTHETIC = (
    "The sample numbers here are synthetic: ask them to replace them with a real case."
)
BRIEF_FLOW_CHECK = (
    "Check that they work in this order. If not, the rest of this doc changes."
)

STATUS_LABEL = {
    "open": "Open",
    "default": "Default",
    "partly": "Partly answered",
    "answered": "Answered",
}
DECISION_LABEL = {"decided": "Decided", "proposed": "Proposed", "default": "Default"}
PAGE_NAMES = {
    "briefing": "Briefing",
    "spec": "Spec",
    "review": "Engineering review",
    "questions": "Questions brief",
}
AUDIENCE_LABEL = {
    "team": "Team",
    "product": "Product",
    "customer": "Customer",
    "partner": "Partner",
}

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_ROOT_ID = re.compile(r'\A<svg\b[^>]*?\sid="(fig-\d+)"')
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_NUMBER = re.compile(r"[-+]?[$€£]?\d[\d,.]*(?:\s?%|[kKmM]B?)?")


class Refused(Exception):
    """The rendered page failed the sanitiser (or Core's own figure rules)."""

    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons[:3]) or "refused")


# --- figures -------------------------------------------------------------------------


def _blocks_figures(blocks: Iterable[Any]) -> Iterator[Figure]:
    for b in blocks:
        if isinstance(b, Figure):
            yield b


def _section_figures(s: Section) -> Iterator[Figure]:
    yield from _blocks_figures(s.blocks)
    for sub in s.subsections:
        yield from _blocks_figures(sub.blocks)


def figures_of(page: Any) -> list[Figure]:
    """The page's figures in page order; figure `n` is index `n - 1`."""
    if isinstance(page, QuestionsBrief):
        return [page.flow]
    sections = page.tabs if isinstance(page, SpecPage) else page.sections
    return [f for s in sections for f in _section_figures(s)]


async def draw(
    page: Any,
    renderer: "mermaid.Renderer | None",
    *,
    budget: float = FIGURE_BUDGET_S,
    timeouts_max: int = FIGURE_TIMEOUTS_MAX,
    slow: float = SLOW_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, str | None]:
    """The SVG of each figure by id (None: not drawn). Figures are drawn one
    at a time in page order, as `renderer.render(kind, source, n)`. Once the
    page's budget is spent, or `timeouts_max` renders have timed out, the
    rest are not tried."""
    out: dict[str, str | None] = {}
    start = clock()
    timeouts = 0
    for n, fig in enumerate(figures_of(page), 1):
        left = budget - (clock() - start)
        if renderer is None or left <= 0 or timeouts >= timeouts_max:
            out[fig.id] = None
            continue
        began = clock()
        try:
            svg = await asyncio.wait_for(renderer.render(fig.kind, fig.source, n), left)
        except TimeoutError:
            log.warning("doc page figure %d: the page's figure budget ran out", n)
            svg, timeouts = None, timeouts + 1
        except Exception as exc:
            log.warning("doc page figure %d could not be drawn: %r", n, exc)
            svg = None
        else:
            if svg is None and clock() - began >= slow:
                timeouts += 1
        out[fig.id] = svg
    if timeouts >= timeouts_max:
        log.warning("doc page figures: %d timeouts; the rest show source", timeouts)
    return out


def _figure_views(
    page: Any, figures: Mapping[str, str | None]
) -> dict[str, dict[str, Any]]:
    views: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for n, fig in enumerate(figures_of(page), 1):
        if fig.id in views:
            problems.append(f"figure {fig.id[:16]!r} appears twice")
            continue
        svg = figures.get(fig.id)
        if svg is not None:
            m = _ROOT_ID.match(svg)
            if m is None or m.group(1) != f"fig-{n}":
                problems.append(f"figure {fig.id[:16]!r}: its SVG root is not fig-{n}")
                svg = None
        views[fig.id] = {"n": n, "svg": Markup(svg) if svg is not None else None}
    if problems:
        raise Refused(problems)
    return views


# --- text --------------------------------------------------------------------------


def _bold(escaped: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", escaped)


def marks(text: str | None) -> Markup:
    """Escaped text with `code` and **bold** made markup. Bold is not read
    inside code."""
    if text is None:
        return Markup("")
    out: list[str] = []
    pos = 0
    for m in _CODE.finditer(text):
        out.append(_bold(str(escape(text[pos : m.start()]))))
        out.append(f"<code>{escape(m.group(1))}</code>")
        pos = m.end()
    out.append(_bold(str(escape(text[pos:]))))
    return Markup("".join(out))


def _is_number(cell: str) -> bool:
    return bool(_NUMBER.fullmatch(cell.strip()))


def _safe_id(value: str) -> bool:
    return bool(_SAFE_ID.fullmatch(value))


def _refs(page: Any) -> set[str]:
    """The ids that get a `ref-<id>` anchor on the page: items, decisions
    and questions (the contract makes them unique per page)."""
    found: set[str] = set()
    sections: list[Section] = []
    if isinstance(page, SpecPage):
        sections = page.tabs
    elif isinstance(page, Briefing | Review):
        sections = page.sections
    for s in sections:
        for group in (s.items, s.decisions, s.questions):
            found.update(x.id for x in group if _safe_id(x.id))
    return found


def _by_audience(questions: Sequence[Any]) -> list[tuple[str, list[Any]]]:
    groups: dict[str, list[Any]] = {}
    for q in questions:
        label = (q.audience.label or "").strip() or AUDIENCE_LABEL[q.audience.kind]
        name = f"{AUDIENCE_LABEL[q.audience.kind]} · {label}"
        if label == AUDIENCE_LABEL[q.audience.kind]:
            name = label
        groups.setdefault(name, []).append(q)
    return list(groups.items())


# --- Markdown ----------------------------------------------------------------------


class Md(str):
    """Text already made safe for the Markdown template."""


_MD_ESCAPE = re.compile(r"([\\<>\[\]|&])")
# A leading block marker: a heading, quote, list, rule, or a ``` / ~~~ fence.
# A leading `**` (bold) and a single backtick (code) stay marks.
_MD_LEAD = re.compile(r"\A([#>+=\-~]|\*(?!\*)|`(?=``))")
_MD_LEAD_NUM = re.compile(r"\A(\d+)([.)])")


def md(value: Any) -> Md:
    """Agent text for Markdown: one line (newlines would start new blocks),
    with the characters that make links, HTML or table cells
    backslash-escaped. The two inline marks pass as Markdown's own."""
    if isinstance(value, Md):
        return value
    text = " ".join(str(value).split())
    text = _MD_ESCAPE.sub(r"\\\1", text)
    text = _MD_LEAD.sub(r"\\\1", text)
    text = _MD_LEAD_NUM.sub(r"\1\\\2", text)
    return Md(text)


def _md_finalize(value: Any) -> Any:
    return md("" if value is None else value)


def _md_fence(source: str) -> Md:
    """A fence longer than any backtick run in the source, so the source
    cannot close it."""
    longest = max((len(r) for r in re.findall(r"`+", source)), default=0)
    fence = "`" * max(3, longest + 1)
    body = source.replace("\r", "")
    return Md(f"{fence}mermaid\n{body}\n{fence}")


# --- environments ------------------------------------------------------------------

_LOADER = jinja2.PackageLoader("switchboard.docpages", "templates")

_HTML = jinja2.Environment(
    loader=_LOADER,
    autoescape=True,
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
_HTML.filters["marks"] = marks
_HTML.tests["number"] = _is_number

# Markdown: no HTML autoescape, but every `{{ }}` goes through `md` by
# `finalize`, so no expression can skip the escape.
_MD = jinja2.Environment(
    loader=_LOADER,
    autoescape=False,
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
    finalize=_md_finalize,
)

_TEMPLATES = {
    "briefing": "briefing.html.j2",
    "spec": "spec.html.j2",
    "review": "review.html.j2",
    "questions": "questions.html.j2",
}


def _brief_header(page: QuestionsBrief) -> str:
    return f"{page.who} call: {page.topic} questions"


def _context(page: Any, doc: DocFacts) -> dict[str, Any]:
    meta = page.meta
    return {
        "p": page,
        "doc": doc,
        "made_at": meta.made_at or doc.made_at,
        "version": meta.version or doc.version,
        "base_sha": meta.base_sha or doc.base_sha,
        "doc_path": meta.doc_path or doc.doc_path,
        "owner": meta.owner,
        "status_label": STATUS_LABEL,
        "decision_label": DECISION_LABEL,
        "audience_label": AUDIENCE_LABEL,
    }


def render(
    page: Any,
    doc: DocFacts,
    figures: Mapping[str, str | None],
    banner: str | None,
    *,
    page_id: str | None = None,
    siblings: Sequence[str] = (),
    not_drawn: str,
) -> str:
    """The page's HTML. `figures` holds each figure's SVG by figure id (None
    or missing: its source is shown with `not_drawn`). `banner` is Core's
    soft-finding line (R30). `page_id` names the page in the share footer
    (R37), and `siblings` the doc's other ready pages the page links to.
    Raises Refused when the page fails the sanitiser."""
    kind = page.page
    if kind not in _TEMPLATES:
        raise ValueError(f"no template for page kind {kind!r}")
    views = _figure_views(page, figures)
    linked = [s for s in sanitise.SIBLING_PAGES if s in siblings and s != kind]
    pid = page_id if page_id and _safe_id(page_id) else "PAGE_ID"
    ctx = _context(page, doc)
    ctx.update(
        {
            "kind": kind,
            "figs": views,
            "not_drawn": not_drawn,
            "refs": _refs(page),
            "banner": banner,
            "siblings": linked,
            "page_names": PAGE_NAMES,
            "share": SHARE.format(page_id=pid),
            "share_cmd": SHARE_CMD.format(page_id=pid),
            "share_refused": SHARE_REFUSED if banner else None,
            "token_css": Markup(tokens.css()),
            "csp": sanitise.META_CSP,
            "by_audience": _by_audience,
            "brief_header": _brief_header(page) if kind == "questions" else None,
            "brief_convention": BRIEF_CONVENTION,
            "brief_synthetic": BRIEF_SYNTHETIC,
            "brief_flow_check": BRIEF_FLOW_CHECK,
            "tab_count": len(page.tabs) if kind == "spec" else 0,
        }
    )
    html = _HTML.get_template(_TEMPLATES[kind]).render(ctx)
    reasons = sanitise.check(html)
    if reasons:
        raise Refused(reasons)
    return html


def render_md(page: Any, doc: DocFacts, *, page_id: str | None = None) -> str:
    """A questions brief as the call sheet in Markdown (R28)."""
    if not isinstance(page, QuestionsBrief):
        raise ValueError("only a questions brief has a Markdown form")
    pid = page_id if page_id and _safe_id(page_id) else "PAGE_ID"
    ctx = _context(page, doc)
    ctx.update(
        {
            "header": md(_brief_header(page)),
            "flow": _md_fence(page.flow.source),
            "share": md(SHARE.format(page_id=pid)),
            "share_cmd": Md(SHARE_CMD.format(page_id=pid)),
            "brief_convention": Md(BRIEF_CONVENTION),
            "brief_synthetic": Md(BRIEF_SYNTHETIC),
            "brief_flow_check": Md(BRIEF_FLOW_CHECK),
        }
    )
    return _MD.get_template("questions.md.j2").render(ctx)
