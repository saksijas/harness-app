"""The doc-page output contract, `switchboard.doc_page/1` (087 T2; spec §2,
R9-R12, R28).

The diagrammer persona answers one tool-less call per page with one JSON
object. It never writes HTML: every text field is plain text with two inline
marks (`code` and **bold**), and Core renders and escapes it (T5).

Two steps read a reply:

- :func:`parse` finds the object (a ```json fence or a bare object, the jam
  distil way) and validates its shape against the strict models below. A
  wrong key, a wrong type, a reply cut at ``max_tokens`` or over 400 KB is a
  ``ValueError`` with one line.
- :func:`check` holds the rules a shape cannot: the section order and the
  required parts per page, the ID shapes and their uniqueness, the
  cross-references, the "for reviewing agents" sha against the doc's, each §
  anchor against the doc's headings, the bounds (R12) and the Mermaid
  refusals. It returns the reasons, empty when the page is good.

:func:`read` does both and is what the job calls. Core's own values (the
base sha, the doc path, the version, the date, the owner) are put on the page
by :func:`stamp`; the model's ``meta`` is ignored.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

SCHEMA_ID = "switchboard.doc_page/1"
PAGE_KINDS = ("briefing", "spec", "review", "questions")

REPLY_MAX = 400 * 1024
STRING_MAX = 4 * 1024
MERMAID_MAX = 8 * 1024
FIGURES_MAX = 40
TABLE_COLUMNS_MAX = 12
TABLE_ROWS_MAX = 200
REASONS_MAX = 40
NESTING_MAX = 64
CANDIDATES_MAX = 8
RESCANS = 8

DECISION_ID = re.compile(r"D\d{1,4}")
# Q1, or an audience-prefixed variant (T1, PQ2); never a lone C, D, E or P.
QUESTION_ID = re.compile(r"(?![CDEP]\d)[A-Z]{1,3}\d{1,4}")
FIGURE_ID = re.compile(r"[PE]\d{1,4}")
ITEM_ID = re.compile(r"C\d{1,4}")
ANCHOR = re.compile(r"§\d{1,3}(?:\.\d{1,3})*")
_ANCHOR_IN_TEXT = re.compile(r"§\s?\d{1,3}(?:\.\d{1,3})*")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# R12: what a Mermaid source may not hold. `click` and `href` anywhere as a
# word; `call` only in its callback form (`call fn(`), since `click` is
# refused anyway and "call" is an ordinary word in a label; any directive
# (`%%{`), markup, a script scheme, a URL, an entity code or front matter.
_MERMAID_REFUSED = (
    (re.compile(r"\bclick\b", re.I), "click"),
    (re.compile(r"\bhref\b", re.I), "href"),
    (re.compile(r"\bcall\s+[A-Za-z_$][\w$.]*\s*\(", re.I), "a callback call"),
    (re.compile(r"%%\s*\{"), "an init directive"),
    (re.compile(r"<"), "<"),
    (re.compile(r"javascript:", re.I), "javascript:"),
    (re.compile(r"://"), "a URL"),
    # Mermaid decodes `#60;` and `#lt;` in labels into the characters.
    (re.compile(r"#\d+;"), "an entity code (#60;)"),
    (re.compile(r"#[A-Za-z]+;"), "an entity name (#lt;)"),
    # A `---` YAML front-matter block is a config directive by another name.
    (re.compile(r"\A\s*---"), "a front-matter block"),
)


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("is blank")
    return value


Text = str
Line = Annotated[str, AfterValidator(_not_blank)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)


# --- blocks ------------------------------------------------------------------------


class Paragraph(_Strict):
    type: Literal["paragraph"]
    text: Line


class ListBlock(_Strict):
    type: Literal["list"]
    ordered: bool = False
    items: list[Line] = Field(min_length=1)


class Table(_Strict):
    type: Literal["table"]
    columns: list[Line] = Field(min_length=1)
    rows: list[list[Text]]
    caption: Text | None = None


class Figure(_Strict):
    type: Literal["figure"]
    id: str
    kind: Literal["erDiagram", "flowchart", "sequenceDiagram", "stateDiagram"]
    source: Line
    caption: Line


class Callout(_Strict):
    type: Literal["callout"]
    tone: Literal["info", "attention", "danger"]
    text: Line


class ExampleTable(_Strict):
    columns: list[Line] = Field(min_length=1)
    rows: list[list[Text]]


class Example(_Strict):
    type: Literal["example"]
    title: Line
    before: Text | None = None
    after: Text | None = None
    table: ExampleTable | None = None
    rule: Text | None = None
    synthetic: Literal[True]


class Checklist(_Strict):
    type: Literal["checklist"]
    items: list[Line] = Field(min_length=1)


Block = Annotated[
    Paragraph | ListBlock | Table | Figure | Callout | Example | Checklist,
    Field(discriminator="type"),
]


# --- questions, decisions, items ---------------------------------------------------


class Audience(_Strict):
    kind: Literal["team", "product", "customer", "partner"]
    label: Text | None = None


class Question(_Strict):
    id: str
    context: Line
    question: Line
    why_it_matters: Line
    options: list[Line] = Field(min_length=2)
    recommendation: Line
    assumed_answer: Line
    if_different: Line
    audience: Audience
    status: Literal["open", "default", "partly", "answered"]
    answered_by: Text | None = None
    answered_at: Text | None = None


class Decision(_Strict):
    id: str
    title: Line
    detail: Line
    by: Line
    when: Line
    for_: list[str] = Field(default_factory=list, alias="for")
    status: Literal["decided", "proposed", "default"] = "decided"


class Item(_Strict):
    """A call or comment item everyone cites (C1, C2...)."""

    id: str
    text: Line


class Behaviour(_Strict):
    title: Line
    before: Line
    after: Line


class Subsection(_Strict):
    title: Line
    blocks: list[Block] = Field(min_length=1)


class Section(_Strict):
    """A briefing or review section, or a spec page tab. `key` names it (the
    page's order is checked by :func:`check`); `title` is the heading."""

    key: str
    title: Line
    spec_ref: str | None = None
    blocks: list[Block] = Field(default_factory=list)
    subsections: list[Subsection] = Field(default_factory=list)
    items: list[Item] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    behaviours: list[Behaviour] = Field(default_factory=list)


class Meta(_Strict):
    """Core's values. Whatever the model sends here is replaced by
    :func:`stamp`."""

    base_sha: str | None = None
    doc_path: str | None = None
    version: str | None = None
    made_at: str | None = None
    owner: str | None = None


# --- the briefing ------------------------------------------------------------------


class Sources(_Strict):
    base_sha: Line
    doc_path: Line
    anchors: list[str] = Field(min_length=1)
    model_revision: Text | None = None
    relied_on: list[Line] = Field(default_factory=list)
    touched: list[Line] = Field(default_factory=list)


class ForReviewingAgents(_Strict):
    sources: Sources
    claims: list[Line] = Field(min_length=1)
    feedback: list[Line] = Field(min_length=1)


class _PageBase(_Strict):
    schema_: Literal["switchboard.doc_page/1"] = Field(alias="schema")
    kicker: Line
    title: Line
    lead: Line
    meta: Meta = Field(default_factory=Meta)


class Briefing(_PageBase):
    page: Literal["briefing"]
    sections: list[Section]
    for_reviewing_agents: ForReviewingAgents


# --- the spec page -----------------------------------------------------------------


class AssumedAnswers(_Strict):
    date: Line
    items: list[Line] = Field(min_length=1)


class SpecPage(_PageBase):
    page: Literal["spec"]
    tabs: list[Section]
    assumed_answers: AssumedAnswers
    before_approval: list[Line] = Field(min_length=1)
    out_of_scope: list[Line] = Field(min_length=1)


# --- the engineering review --------------------------------------------------------


class Review(_PageBase):
    page: Literal["review"]
    sections: list[Section]


# --- the questions brief -----------------------------------------------------------


class BriefAudience(_Strict):
    kind: Literal["product", "customer", "partner"]
    label: Line
    customer: Text | None = None


class Fact(_Strict):
    text: Line
    source: Line


class BeforeCall(_Strict):
    how_to_run: Line
    known_today: list[Fact] = Field(min_length=1)


class BriefQuestion(_Strict):
    id: str
    question: Line
    context: Line
    example: Example
    backup: Line
    why_it_matters: Line
    options: list[Line] = Field(min_length=2)
    recommendation: Line
    assumed_answer: Line
    ref: str
    if_different: Line


class Topic(_Strict):
    title: Line
    questions: list[BriefQuestion] = Field(min_length=1)


class QuestionsBrief(_PageBase):
    page: Literal["questions"]
    who: Line
    topic: Line
    audience: BriefAudience
    before_call: BeforeCall
    flow: Figure
    topics: list[Topic] = Field(min_length=1)
    leave_with: list[Line] = Field(min_length=1)


Page = Annotated[
    Briefing | SpecPage | Review | QuestionsBrief, Field(discriminator="page")
]
_PAGE = TypeAdapter(Page)


# --- the doc the page is about -----------------------------------------------------


@dataclass(frozen=True)
class DocFacts:
    """Core's facts about the doc a page is made from. `headings` is the set
    of § anchors the doc has (:func:`anchors_of`). `question_ids` is the
    questions the doc's other pages asked: a questions brief's `ref` must be
    one of them (unchecked when empty)."""

    base_sha: str
    doc_path: str
    headings: frozenset[str]
    version: str
    made_at: str
    question_ids: frozenset[str] = frozenset()


_HEADING = re.compile(r"#{1,6}\s+(.*)")
_NUMBERED = re.compile(r"§?\s?(\d{1,3}(?:\.\d{1,3})*)(?:[.)]?\s|[.)]?$)")


def anchors_of(markdown: str) -> frozenset[str]:
    """The § anchors of a Markdown doc's headings: `## §2 Title`, `## 2. Title`
    and `### 2.3 Title` give §2, §2 and §2.3. Headings inside code fences are
    not headings."""
    found: set[str] = set()
    in_code = False
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = _HEADING.fullmatch(stripped)
        if not m:
            continue
        n = _NUMBERED.match(m.group(1).strip())
        if n:
            found.add("§" + n.group(1))
    return frozenset(found)


def stamp(page: Any, doc: DocFacts, *, owner: str | None = None) -> Any:
    """The page with Core's meta in place of the model's, and Core's base sha
    and doc path in a briefing's sources (check() proved the sha equal)."""
    meta = Meta(
        base_sha=doc.base_sha,
        doc_path=doc.doc_path,
        version=doc.version,
        made_at=doc.made_at,
        owner=owner,
    )
    update: dict[str, Any] = {"meta": meta}
    if isinstance(page, Briefing):
        fra = page.for_reviewing_agents
        sources = fra.sources.model_copy(
            update={"base_sha": doc.base_sha, "doc_path": doc.doc_path}
        )
        update["for_reviewing_agents"] = fra.model_copy(update={"sources": sources})
    return page.model_copy(update=update)


# --- reading a reply ---------------------------------------------------------------


def _fence_regions(text: str) -> list[tuple[int, int]]:
    """(start, end) of each ``` fenced block's body, paired in order with
    str.find (linear; no regex backtracking)."""
    regions: list[tuple[int, int]] = []
    i = text.find("```")
    while i != -1:
        close = text.find("```", i + 3)
        if close == -1:
            break
        regions.append((i + 3, close))
        i = text.find("```", close + 3)
    return regions


def _scan(text: str, start: int) -> tuple[list[tuple[int, int]], int | None]:
    """One linear, string-aware pass from `start`: the (start, end) spans of
    the top-level `{...}` objects, and where an object that never closes
    begins (None when every object closes). ValueError past NESTING_MAX."""
    spans: list[tuple[int, int]] = []
    depth = 0
    open_at = 0
    in_str = escape = False
    find = text.find
    i = find("{", start)
    if i == -1:
        return spans, None
    n = len(text)
    while i < n:
        ch = text[i]
        if depth == 0:
            if ch == "{":
                depth, open_at = 1, i
            else:
                j = find("{", i)
                if j == -1:
                    break
                i = j
                continue
        elif in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > NESTING_MAX:
                raise ValueError(f"the reply nests deeper than {NESTING_MAX} levels")
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                spans.append((open_at, i + 1))
        i += 1
    return spans, (open_at if depth else None)


def _candidates(text: str) -> tuple[list[str], bool]:
    """(JSON object texts in `text`, the most likely last; whether the reply
    was cut short). Objects inside ``` fences win when there are any. One
    linear scan; an object that never closes (a stray `{` in prose, or a
    reply cut at max_tokens) is skipped and the scan resumes after it, at
    most RESCANS times. The reply counts as cut short when an object that
    never closes begins before every candidate (the objects nested in a cut
    page are not the page)."""
    spans: list[tuple[int, int]] = []
    first_unclosed: int | None = None
    pos = 0
    for _ in range(RESCANS):
        found, unclosed = _scan(text, pos)
        spans.extend(found)
        if unclosed is None:
            break
        if first_unclosed is None:
            first_unclosed = unclosed
        pos = unclosed + 1
    regions = _fence_regions(text)
    fenced = [sp for sp in spans if any(a <= sp[0] and sp[1] <= b for a, b in regions)]
    chosen = (fenced or spans)[-CANDIDATES_MAX:]
    cut = first_unclosed is not None and all(a > first_unclosed for a, _ in chosen)
    return [text[a:b] for a, b in chosen], cut


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"the key {k[:40]!r} appears twice")
        out[k] = v
    return out


def _load(raw: str) -> Any:
    """json.loads with duplicate keys refused and the text proven UTF-8.
    ValueError, one line."""
    try:
        data = json.loads(raw, object_pairs_hook=_no_duplicates)
    except RecursionError:
        raise ValueError("the reply nests too deeply") from None
    except ValueError as exc:
        raise ValueError(f"not valid JSON ({str(exc).splitlines()[0][:120]})") from None
    try:
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, RecursionError):
        raise ValueError("the reply holds text that is not UTF-8") from None
    return data


def _one_line(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:6]:
        loc = ".".join(str(p) for p in err["loc"]) or "page"
        parts.append(f"{loc}: {err['msg']}")
    more = len(exc.errors()) - len(parts)
    if more > 0:
        parts.append(f"and {more} more")
    return "; ".join(parts)[:1000]


def parse(text: str) -> Any:
    """The last valid `switchboard.doc_page/1` object in the reply.
    ValueError, one line, when there is none. Bounded: one linear scan, at
    most CANDIDATES_MAX json.loads, nesting at most NESTING_MAX."""
    if len(text.encode("utf-8", "surrogatepass")) > REPLY_MAX:
        raise ValueError("the reply is over 400 KB")
    if "{" not in text:
        raise ValueError("no switchboard.doc_page/1 object in the reply")
    candidates, cut = _candidates(text)
    last = ""
    for raw in reversed(candidates):
        try:
            data = _load(raw)
        except ValueError as exc:
            last = str(exc)
            continue
        try:
            return _PAGE.validate_python(data)
        except ValidationError as exc:
            last = _one_line(exc)
        except RecursionError:
            last = "the reply nests too deeply"
    if not candidates or cut:
        raise ValueError(
            "no complete switchboard.doc_page/1 object: the reply was cut "
            "short or is not valid JSON"
        )
    raise ValueError(f"no valid switchboard.doc_page/1 object: {last}")


def read(text: str, doc: DocFacts) -> tuple[Any | None, list[str]]:
    """(page, []) when the reply is a good page; (None, reasons) when not.
    The job's one call: a refusal's reasons go to :func:`prompt.retry_text`.
    It never raises on a reply: any surprise becomes a reason."""
    try:
        page = parse(text)
    except ValueError as exc:
        return None, [str(exc)]
    except RecursionError:
        return None, ["the reply nests too deeply"]
    try:
        found = check(page, doc)
    except (ValueError, RecursionError) as exc:
        return None, [f"the page could not be checked ({type(exc).__name__})"]
    if found:
        return None, found
    return page, []


# --- the rules a shape cannot hold -------------------------------------------------

BRIEFING_ORDER = (
    "problem", "decided", "how", "today", "fits", "open_for_you",
    "fixed_and_open", "next",
)  # fmt: skip

# (key, at least, at most); `domain-*` stands for any domain tab.
SPEC_ORDER = (
    ("overview", 1, 1),
    ("domain-*", 0, 12),
    ("current_model", 0, 1),
    ("design_model", 0, 1),
    ("target_move", 0, 1),
    ("behaviours", 1, 1),
    ("decisions", 1, 1),
    ("questions", 1, 1),
    ("phases", 1, 1),
)
REVIEW_ORDER = (
    ("decided", 1, 1),
    ("today", 1, 1),
    ("product_figures", 1, 1),
    ("engineering_figures", 1, 1),
    ("decisions", 1, 1),
    ("sketches", 0, 1),
    ("examples", 1, 1),
    ("how_tos", 0, 1),
    ("reuse_and_new", 1, 1),
    ("phases", 1, 1),
    ("contract_seams", 0, 1),
    ("out_of_scope", 1, 1),
    ("open_questions", 1, 1),
    ("sources", 1, 1),
)
_DOMAIN_KEY = re.compile(r"domain-[a-z0-9][a-z0-9-]{0,31}")
DECISION_SECTIONS = frozenset({"decided", "decisions"})
QUESTION_SECTIONS = frozenset({"open_for_you", "questions", "open_questions"})
BEHAVIOUR_SECTIONS = frozenset({"behaviours"})


def _order(keys: list[str], spec: tuple[tuple[str, int, int], ...]) -> bool:
    i = 0
    for want, lo, hi in spec:
        n = 0
        while i < len(keys) and n < hi and _key_is(keys[i], want):
            i += 1
            n += 1
        if n < lo:
            return False
    return i == len(keys)


def _key_is(key: str, want: str) -> bool:
    if want == "domain-*":
        return bool(_DOMAIN_KEY.fullmatch(key))
    return key == want


def _names(spec: tuple[tuple[str, int, int], ...]) -> str:
    return ", ".join(k if lo else f"({k})" for k, lo, _ in spec)


def _figures(blocks: list[Any]) -> Iterator[Figure]:
    for b in blocks:
        if isinstance(b, Figure):
            yield b


def _section_blocks(s: Section) -> list[Any]:
    return [*s.blocks, *(b for sub in s.subsections for b in sub.blocks)]


def _strings(node: Any, path: str) -> Iterator[tuple[str, str, int]]:
    """(path, text, limit) for every string of a dumped page."""
    if isinstance(node, dict):
        is_figure = node.get("type") == "figure"
        for k, v in node.items():
            if is_figure and k == "source" and isinstance(v, str):
                yield f"{path}.{k}", v, MERMAID_MAX
            else:
                yield from _strings(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}.{i}")
    elif isinstance(node, str):
        yield path, node, STRING_MAX


def _all_figures(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("type") == "figure":
            yield node
        for v in node.values():
            yield from _all_figures(v)
    elif isinstance(node, list):
        for v in node:
            yield from _all_figures(v)


def _all_tables(node: Any, path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(node, dict):
        if "columns" in node and "rows" in node:
            yield path, node
        for k, v in node.items():
            yield from _all_tables(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _all_tables(v, f"{path}.{i}")


def _is_date(value: str | None) -> bool:
    if value is None or not _ISO_DATE.fullmatch(value.strip()):
        return False
    try:
        date.fromisoformat(value.strip())
    except ValueError:
        return False
    return True


def mermaid_reasons(fig_id: str, kind: str, source: str) -> list[str]:
    """Why a figure's Mermaid source is refused (R12), empty when it is not."""
    out: list[str] = []
    if len(source.encode("utf-8")) > MERMAID_MAX:
        out.append(f"{fig_id}: the Mermaid source is over 8 KB")
    for pattern, what in _MERMAID_REFUSED:
        if pattern.search(source):
            out.append(f"{fig_id}: the Mermaid source may not hold {what}")
    first = next(
        (
            ln.strip()
            for ln in source.splitlines()
            if ln.strip() and not ln.strip().startswith("%%")
        ),
        "",
    )
    head = first.split()[0] if first else ""
    if head not in (kind, f"{kind}-v2"):
        out.append(f"{fig_id}: the Mermaid source does not start with {kind}")
    return out


class _Checker:
    def __init__(self, page: Any, doc: DocFacts) -> None:
        self.page = page
        self.doc = doc
        self.reasons: list[str] = []
        self.ids: dict[str, str] = {}

    def add(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)

    def claim(self, ident: str, shape: re.Pattern[str], what: str) -> None:
        if not shape.fullmatch(ident):
            self.add(f"{ident!r} is not a {what} ID")
        if ident in self.ids:
            self.add(f"{ident} is used twice")
        self.ids[ident] = what

    def anchor(self, ref: str, where: str) -> None:
        if not ANCHOR.fullmatch(ref):
            self.add(f"{where}: {ref!r} is not a § anchor such as §2 or §2.3")
        elif ref not in self.doc.headings:
            self.add(f"{where}: {ref} is not a section of the doc")

    def anchors_in(self, text: str, where: str) -> None:
        for m in _ANCHOR_IN_TEXT.finditer(text):
            self.anchor(m.group(0).replace(" ", ""), where)

    # -- parts every page has

    def bounds(self) -> None:
        dumped = self.page.model_dump(by_alias=True, mode="json")
        for path, text, limit in _strings(dumped, "page"):
            # A Mermaid source's own bound is in mermaid_reasons.
            if limit == STRING_MAX and len(text.encode("utf-8")) > limit:
                self.add(f"{path[5:]}: over 4 KB")
        n = sum(1 for _ in _all_figures(dumped))
        if n > FIGURES_MAX:
            self.add(f"the page has {n} figures; at most {FIGURES_MAX}")
        for path, t in _all_tables(dumped, "page"):
            where = path[5:]
            cols = len(t["columns"])
            if cols > TABLE_COLUMNS_MAX:
                self.add(f"{where}: {cols} columns; at most {TABLE_COLUMNS_MAX}")
            if len(t["rows"]) > TABLE_ROWS_MAX:
                self.add(f"{where}: {len(t['rows'])} rows; at most {TABLE_ROWS_MAX}")
            for i, row in enumerate(t["rows"], 1):
                if len(row) != cols:
                    self.add(
                        f"{where}: row {i} has {len(row)} cells; the table has "
                        f"{cols} columns"
                    )
                    break
        for fig in _all_figures(dumped):
            self.claim(fig["id"], FIGURE_ID, "figure (P1 or E1)")
            for r in mermaid_reasons(fig["id"], fig["kind"], fig["source"]):
                self.add(r)

    def question(self, q: Question) -> None:
        self.claim(q.id, QUESTION_ID, "question (Q1, or T1 for an audience)")
        if q.recommendation.strip() not in [o.strip() for o in q.options]:
            self.add(f"{q.id}: the recommendation is not one of its options")
        if q.status == "answered":
            if not (q.answered_by and q.answered_by.strip() and q.answered_at):
                self.add(
                    f"{q.id}: an answered question needs answered_by and answered_at"
                )
            elif not _is_date(q.answered_at):
                self.add(f"{q.id}: answered_at is not an ISO date (YYYY-MM-DD)")

    def decision(self, d: Decision) -> None:
        self.claim(d.id, DECISION_ID, "decision (D1)")
        if not _is_date(d.when):
            self.add(f"{d.id}: when is not an ISO date (YYYY-MM-DD)")

    def sections(self, sections: list[Section], field: str) -> None:
        for s in sections:
            where = f"{field} {s.key}"
            if s.spec_ref is not None:
                self.anchor(s.spec_ref, where)
            self.anchors_in(s.title, f"{where} title")
            for sub in s.subsections:
                self.anchors_in(sub.title, f"{where} subsection title")
            if not (
                s.blocks or s.subsections or s.items or s.decisions
                or s.questions or s.behaviours
            ):  # fmt: skip
                self.add(f"{s.key}: empty; give it content")
            if s.decisions and s.key not in DECISION_SECTIONS:
                self.add(f"{s.key}: decisions belong in a decided or decisions section")
            if s.questions and s.key not in QUESTION_SECTIONS:
                self.add(f"{s.key}: questions belong in a questions section")
            if s.behaviours and s.key not in BEHAVIOUR_SECTIONS:
                self.add(f"{s.key}: behaviours belong in the behaviours tab")
            for it in s.items:
                self.claim(it.id, ITEM_ID, "call or comment item (C1)")
            for d in s.decisions:
                self.decision(d)
            for q in s.questions:
                self.question(q)

    def cross_refs(self, sections: list[Section]) -> None:
        for s in sections:
            for d in s.decisions:
                for ref in d.for_:
                    if ref not in self.ids:
                        self.add(f"{d.id}: answers {ref}, which is not on the page")

    # -- per page

    def briefing(self, p: Briefing) -> None:
        keys = [s.key for s in p.sections]
        if keys != list(BRIEFING_ORDER):
            self.add("sections: need exactly, in order: " + ", ".join(BRIEFING_ORDER))
        self.sections(p.sections, "section")
        for s in p.sections:
            if any(True for _ in _figures(_section_blocks(s))):
                self.add(f"{s.key}: a briefing has no figures")
        src = p.for_reviewing_agents.sources
        if src.base_sha.strip() != self.doc.base_sha:
            self.add(
                "for_reviewing_agents.sources.base_sha: cite the base sha you "
                "were given"
            )
        for a in src.anchors:
            self.anchor(a, "for_reviewing_agents.sources.anchors")
        for i, line in enumerate(src.relied_on):
            self.anchors_in(line, f"for_reviewing_agents.sources.relied_on.{i}")
        for i, line in enumerate(p.for_reviewing_agents.claims):
            self.anchors_in(line, f"for_reviewing_agents.claims.{i}")
        self.cross_refs(p.sections)

    def spec(self, p: SpecPage) -> None:
        keys = [t.key for t in p.tabs]
        if not _order(keys, SPEC_ORDER):
            self.add("tabs: need, in order: " + _names(SPEC_ORDER))
        if ("current_model" in keys) != ("design_model" in keys):
            self.add("tabs: current_model and design_model come together or not at all")
        self.sections(p.tabs, "tab")
        for t in p.tabs:
            blocks = _section_blocks(t)
            if t.key in ("current_model", "design_model") and not any(
                f.kind == "erDiagram" for f in _figures(blocks)
            ):
                self.add(f"{t.key}: needs at least one erDiagram figure")
            if t.key == "decisions" and not t.decisions:
                self.add("decisions: at least one decision")
            if t.key == "behaviours" and not t.behaviours:
                self.add("behaviours: at least one behaviour")
        if not _is_date(p.assumed_answers.date):
            self.add("assumed_answers.date: not an ISO date (YYYY-MM-DD)")
        self.cross_refs(p.tabs)

    def review(self, p: Review) -> None:
        keys = [s.key for s in p.sections]
        if not _order(keys, REVIEW_ORDER):
            self.add("sections: need, in order: " + _names(REVIEW_ORDER))
        self.sections(p.sections, "section")
        for s in p.sections:
            figs = list(_figures(_section_blocks(s)))
            if s.key == "product_figures" and any(f.id[:1] != "P" for f in figs):
                self.add("product_figures: holds P figures only")
            if s.key == "engineering_figures":
                if any(f.id[:1] != "E" for f in figs):
                    self.add("engineering_figures: holds E figures only")
                if not figs:
                    self.add("engineering_figures: needs at least one E figure")
            if s.key == "decisions" and not s.decisions:
                self.add("decisions: at least one decision")
            if s.key == "examples" and not any(
                isinstance(b, Example) for b in _section_blocks(s)
            ):
                self.add("examples: needs at least one worked example block")
        self.cross_refs(p.sections)

    def questions(self, p: QuestionsBrief) -> None:
        if p.flow.kind != "flowchart":
            self.add("flow: the flow we built is one flowchart figure")
        dumped = p.model_dump(by_alias=True, mode="json")
        for path, text, _ in _strings(dumped, "page"):
            if "`" in text:
                self.add(
                    f"{path[5:]}: a questions brief has no code (no backtick); "
                    "write it in plain words"
                )
        for i, f in enumerate(p.before_call.known_today):
            self.anchors_in(f.source, f"before_call.known_today.{i}.source")
        for t in p.topics:
            for q in t.questions:
                self.claim(q.id, QUESTION_ID, "question (Q1)")
                if q.recommendation.strip() not in [o.strip() for o in q.options]:
                    self.add(f"{q.id}: the recommendation is not one of its options")
                if not QUESTION_ID.fullmatch(q.ref):
                    self.add(f"{q.id}: ref {q.ref!r} is not a question ID")
                elif self.doc.question_ids and q.ref not in self.doc.question_ids:
                    self.add(
                        f"{q.id}: ref {q.ref} is not a question the doc's pages asked"
                    )


def check(page: Any, doc: DocFacts) -> list[str]:
    """The reasons a parsed page is refused (R11, R12, R28); empty when it is
    good. Each reason is one line, at most :data:`REASONS_MAX` of them."""
    c = _Checker(page, doc)
    c.bounds()
    if isinstance(page, Briefing):
        c.briefing(page)
    elif isinstance(page, SpecPage):
        c.spec(page)
    elif isinstance(page, Review):
        c.review(page)
    elif isinstance(page, QuestionsBrief):
        c.questions(page)
    else:  # pragma: no cover - parse() returns one of the four
        c.add("unknown page kind")
    return [r[:300] for r in c.reasons[:REASONS_MAX]]
