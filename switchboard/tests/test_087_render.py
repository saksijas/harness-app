"""087 T5: doc pages rendered to HTML and Markdown (`docpages.render`; spec
§3, R13-R15, R17, R19, R20, R28, R37).

The ways it could fail, written first:
1. agent text reaches the page as markup: a field is not escaped, or an
   inline mark (`code`, **bold**) is applied before escaping and lets a tag
   through, or bold is read inside code;
2. a template breaks a sanitiser rule (the CSP <meta> not first in <head>,
   an element left open, a comment, a self-closed element, a #link to
   nothing, a repeated id), so every page of that kind fails;
3. a figure is not wrapped in the `contain: paint; overflow: hidden` box,
   or its SVG root is not `fig-<n>` for its place on the page (ids repeat
   or a figure takes another's styles);
4. a hostile figure (script, or a wrong root id) is served instead of the
   page failing;
5. a figure with no SVG vanishes instead of showing its Mermaid source with
   Core's note (R17);
6. the figure render has no page deadline: 40 figures at the 20 s kill
   timeout hold a page for over 13 minutes (T4 M2);
7. the spec tabs need script, or with no fragment no panel shows (R15);
8. the questions brief loses a part of the call sheet (the fixed lines, the
   ruled answer box, the soft-finding banner, the share line), or its
   Markdown lets text start a link, an HTML tag, a new block or close the
   Mermaid fence;
9. the share footer (R37) names a page id that is not Core's, or offers
   export on a soft-flagged brief;
10. the rendered fixtures T9 shoots drift from what the code renders.

The fixture pages are T2's `tests/e2e/fixtures/doc_pages/*.json`, drawn with
T4's real Mermaid SVGs (`figure-*.svg`, renumbered to their place). The
rendered pages are written to `web-ui/e2e/fixtures/087/` for T9's shots and
summarised in `tests/e2e/artifacts/doc_pages_render.e2e.json`;
`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites both.
"""

import asyncio
import hashlib
import json
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from markupsafe import escape

from switchboard.docpages import contract, render, sanitise

TESTS = Path(__file__).parent
FIXTURES = TESTS / "e2e" / "fixtures" / "doc_pages"
ARTIFACT = TESTS / "e2e" / "artifacts" / "doc_pages_render.e2e.json"
WEB_FIXTURES = TESTS.parent / "web-ui" / "e2e" / "fixtures" / "087"
KINDS = ("briefing", "spec", "review", "questions")
PAGE_ID = "dp_0123456789ab"
OWNER = "Operator"
BANNER = "Not for sharing yet: 1 finding (code term in Q1 example)"
SVGS = {
    kind: (FIXTURES / f"figure-{kind}.svg").read_text("utf-8")
    for kind in ("flowchart", "sequenceDiagram", "erDiagram", "stateDiagram")
}

# Every key whose value is structure (an id, a kind, a key the templates and
# the contract read), not prose. Every other string is agent text.
STRUCTURE = frozenset(
    {"schema", "page", "type", "kind", "tone", "status", "key", "id", "for"}
    | {"ref", "base_sha", "doc_path", "anchors", "recommendation"}
)
HOSTILE = (
    "</style><script>alert(1)</script><img src=x onerror=alert(1)>"
    ' " onmouseover="alert(2) \' javascript:alert(3) <!-- c --> ]]>'
    " {{ 7*7 }} {% raw %} **<b>bold</b>** `<i>code</i>` &amp; &lt;"
    " [link](https://evil.example/x) <https://evil.example> # h | x"
    "\n- item\n```"
)
UPDATE = os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1"


# --- helpers (imported by test_087_sanitise.py) -------------------------------


def doc_facts() -> contract.DocFacts:
    d = json.loads((FIXTURES / "doc.json").read_text("utf-8"))
    return contract.DocFacts(
        base_sha=d["base_sha"],
        doc_path=d["doc_path"],
        headings=frozenset(d["headings"]),
        version=d["version"],
        made_at=d["made_at"],
        question_ids=frozenset(d["question_ids"]),
    )


def fixture_page(kind: str) -> Any:
    doc = doc_facts()
    page, reasons = contract.read((FIXTURES / f"{kind}.json").read_text("utf-8"), doc)
    assert page is not None, reasons
    return contract.stamp(page, doc, owner=OWNER)


def drawn(page: Any) -> dict[str, str | None]:
    """T4's real SVG of each figure's kind, renumbered to its place."""
    return {
        f.id: re.sub(r"fig-\d+", f"fig-{n}", SVGS[f.kind])
        for n, f in enumerate(render.figures_of(page), 1)
    }


def render_fixture(kind: str, *, figures: bool = True, **kw: Any) -> str:
    page = fixture_page(kind)
    kw.setdefault("banner", BANNER if kind == "questions" else None)
    kw.setdefault("page_id", PAGE_ID)
    kw.setdefault("siblings", KINDS)
    banner = kw.pop("banner")
    kw.setdefault("not_drawn", render.NO_BROWSER)
    return render.render(
        page, doc_facts(), drawn(page) if figures else {}, banner, **kw
    )


def _poison(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {k: _poison(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_poison(v, key) for v in value]
    if isinstance(value, str) and key not in STRUCTURE:
        return f"{value} {HOSTILE}"
    return value


def hostile_page(kind: str) -> Any:
    """The fixture with the hostile string added to every agent text field
    (ids and kinds stay valid: the contract checks those). Shape-checked
    only; the hostile text is what a model could send."""
    data = _poison(json.loads((FIXTURES / f"{kind}.json").read_text("utf-8")))
    page = contract._PAGE.validate_python(data)
    return contract.stamp(page, doc_facts(), owner=OWNER)


class _Tree(HTMLParser):
    """Records each start tag with its attributes and its parent's."""

    VOID = frozenset({"meta", "hr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, dict[str, str | None]]] = []
        self.tags: list[tuple[str, dict[str, str | None], tuple[str, dict] | None]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append((tag, a, self.stack[-1] if self.stack else None))
        if tag not in self.VOID:
            self.stack.append((tag, a))

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, dict(attrs), self.stack[-1] if self.stack else None))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()

    def handle_data(self, data):
        self.text.append(data)


def tree(html: str) -> _Tree:
    t = _Tree()
    t.feed(html)
    t.close()
    return t


# --- the fixture pages -----------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("figures", [True, False], ids=["drawn", "source"])
def test_fixture_page_renders_and_passes(kind, figures):
    html = render_fixture(kind, figures=figures)
    assert sanitise.check(html) == []
    assert html.startswith('<!doctype html>\n<html lang="en">\n<head>\n')
    csp = (
        '<meta http-equiv="Content-Security-Policy"'
        f' content="{escape(sanitise.META_CSP)}">'
    )
    assert html.index("<head>\n") + 7 == html.index(csp) < html.index("<meta charset")


@pytest.mark.parametrize("kind", ["spec", "review", "questions"])  # a briefing has none
def test_every_figure_sits_in_the_paint_box(kind):
    page = fixture_page(kind)
    html = render_fixture(kind)
    t = tree(html)
    svgs = [(a, parent) for tag, a, parent in t.tags if tag == "svg"]
    assert len(svgs) == len(render.figures_of(page)) >= 1
    for n, (attrs, parent) in enumerate(svgs, 1):
        assert attrs["id"] == f"fig-{n}"
        assert parent is not None and parent[0] == "div"
        assert parent[1].get("class") == "figbox"
    css = re.search(r"\.figbox\{([^}]*)\}", html).group(1)
    assert "contain:paint" in css and "overflow:hidden" in css


def test_figure_numbers_are_per_page_and_in_order():
    page = fixture_page("review")
    ids = [f.id for f in render.figures_of(page)]
    assert ids == ["P1", "P2", "E1", "E2", "E3", "E4"]
    html = render_fixture("review")
    assert re.findall(r'<svg[^>]*\sid="(fig-\d+)"', html) == [
        f"fig-{n}" for n in range(1, 7)
    ]


def test_undrawn_figure_shows_its_source_and_the_note():
    page = fixture_page("review")
    figs = drawn(page)
    figs["E2"] = None
    del figs["E3"]
    html = render.render(
        page, doc_facts(), figs, None, page_id=PAGE_ID, not_drawn=render.NO_BROWSER
    )
    assert sanitise.check(html) == []
    assert html.count('<pre class="mermaid-source">') == 2
    assert html.count(render.NO_BROWSER) == 2
    assert "sequenceDiagram" in html
    other = render.render(page, doc_facts(), {}, None, not_drawn=render.NOT_DRAWN)
    assert other.count(render.NOT_DRAWN) == 6 and "<svg" not in other


def test_svg_with_the_wrong_root_id_is_refused():
    page = fixture_page("review")
    figs = drawn(page)
    figs["P2"] = figs["P1"]  # fig-1 again, at place 2
    with pytest.raises(render.Refused) as exc:
        render.render(page, doc_facts(), figs, None, not_drawn=render.NO_BROWSER)
    assert "fig-2" in exc.value.reasons[0]


SVG_OPEN = '<svg xmlns="http://www.w3.org/2000/svg" id="fig-1"'


@pytest.mark.parametrize(
    "bad",
    [
        f"{SVG_OPEN}><script>alert(1)</script></svg>",
        f'{SVG_OPEN} onload="alert(1)"></svg>',
        f"{SVG_OPEN}><style>body{{display:none}}</style></svg>",
        f"{SVG_OPEN}><foreignObject></foreignObject></svg>",
    ],
    ids=["script", "onload", "page-style", "foreignObject"],
)
def test_hostile_svg_fails_the_page(bad):
    page = fixture_page("questions")
    with pytest.raises(render.Refused) as exc:
        render.render(page, doc_facts(), {"P1": bad}, None, not_drawn="x")
    assert exc.value.reasons


# --- hostile text ------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_hostile_text_renders_inert(kind):
    page = hostile_page(kind)
    html = render.render(
        page, doc_facts(), {}, BANNER + HOSTILE, page_id=PAGE_ID, not_drawn=HOSTILE
    )
    assert sanitise.check(html) == []
    t = tree(html)
    tags = {tag for tag, _, _ in t.tags}
    assert not tags & {"script", "img", "b", "i"}
    assert all(not k.startswith("on") for _, a, _ in t.tags for k in a)
    assert "{{ 7*7 }}" in "".join(t.text) and "49" not in "".join(t.text)
    # the payload is on the page as text, in every field it went into
    assert "".join(t.text).count("</style><script>alert(1)</script>") >= 5
    assert html.count("<style>") == 1


def test_marks_apply_after_escaping():
    m = render.marks
    assert m("a **b** c") == "a <strong>b</strong> c"
    assert m("run `x < y` now") == "run <code>x &lt; y</code> now"
    assert m("**<b>x</b>**") == "<strong>&lt;b&gt;x&lt;/b&gt;</strong>"
    assert m("`**not bold**`") == "<code>**not bold**</code>"
    assert m("`<script>`") == "<code>&lt;script&gt;</code>"
    assert m("** spaced **") == "** spaced **"
    assert m('" onload="x') == "&#34; onload=&#34;x"
    assert m(None) == ""


# --- the spec tabs -----------------------------------------------------------------


def test_spec_tabs_are_links_to_panels():
    page = fixture_page("spec")
    html = render_fixture("spec")
    t = tree(html)
    nav = [a for tag, a, _ in t.tags if tag == "nav" and a.get("class") == "tabs"]
    assert len(nav) == 1
    tabs = [
        a["href"]
        for tag, a, parent in t.tags
        if tag == "a" and parent and parent[1].get("class") == "tabs"
    ]
    panels = [a["id"] for tag, a, _ in t.tags if a.get("class") == "panel"]
    assert tabs == [f"#tab-{s.key}" for s in page.tabs]
    assert panels == [f"tab-{s.key}" for s in page.tabs]
    assert panels[0] == "tab-overview"
    # no role="tab": without script aria-selected cannot follow the fragment
    assert 'role="tab' not in html
    # a target inside a panel shows that panel, not only a panel target
    hit = ".spec:has(.panel:target, .panel :target)"
    assert f"{hit} .panel:not(:target):not(:has(:target)){{display:none}}" in html
    assert f".spec:not({hit[5:]}) .panel:not(:first-child){{display:none}}" in html
    assert (
        ".spec:has(.panel:nth-child(3):target, .panel:nth-child(3) :target)"
        " .tabs a:nth-child(3)"
    ) in html
    assert (
        "@media print{.tabs{display:none}.spec .panel{display:block !important}}"
        in html
    )
    # the active-tab rules are by position: no agent text in the CSS
    style = html[html.index("<style>") : html.index("</style>")]
    assert "domain-schedules" not in style


_PROBE = """<script>
addEventListener("load", () => setTimeout(() => {
const want = location.hash ? document.getElementById(location.hash.slice(1)) : null;
const shown = (el) => !!el && el.getClientRects().length > 0;
const tabs = [...document.querySelectorAll(".tabs a")];
const active = tabs.findIndex((a) => getComputedStyle(a).borderBottomColor
  !== "rgba(0, 0, 0, 0)");
const panels = [...document.querySelectorAll(".panel")].filter(shown).map((p) => p.id);
document.body.setAttribute("data-probe", JSON.stringify(
  {target: shown(want), panels, active}));
}, 0));
</script></body>"""


@pytest.mark.parametrize(
    ("fragment", "panel", "tab"),
    [
        ("", "tab-overview", 0),
        ("#tab-questions", "tab-questions", 7),
        ("#ref-Q3", "tab-questions", 7),
        ("#ref-D1", "tab-decisions", 6),
        ("#s-behaviours", "tab-behaviours", 5),
        ("#figure-2", "tab-design_model", 3),
    ],
)
def test_spec_link_target_is_visible_in_chrome(tmp_path, fragment, panel, tab):
    """A link to a tab, or to anything inside one (a question, a heading, a
    figure), shows that one panel and marks its tab. Script is added to a
    test copy only (with the CSP meta removed) to read what Chrome shows,
    after load (`:target` is set once the fragment is scrolled to)."""
    import subprocess

    from switchboard.core import mockup_render

    browser = mockup_render.find_browser(None)
    if browser is None:
        pytest.skip("no Chrome or Chromium on this host")
    html = render_fixture("spec")
    html = re.sub(r'<meta http-equiv="Content-Security-Policy"[^>]*>', "", html)
    (tmp_path / "page.html").write_text(html.replace("</body>", _PROBE), "utf-8")
    args = mockup_render.flags(tmp_path, ("--dump-dom", "--virtual-time-budget=2000"))
    args[-1] += fragment
    out = subprocess.run(
        [str(browser), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
        check=False,
    ).stdout
    m = re.search(r'data-probe="([^"]*)"', out)
    assert m, "Chrome gave no probe result"
    import html as html_mod

    probe = json.loads(html_mod.unescape(m.group(1)))
    assert probe["panels"] == [panel]
    assert probe["target"] or not fragment
    assert probe["active"] == tab


def test_page_css_classes_never_style_a_figure():
    """No class selector of Core's page CSS names a class Mermaid puts in a
    figure (a page `.label` uppercased every flowchart label)."""
    css = "".join(
        (render._LOADER.get_source(render._HTML, n)[0])
        for n in ("base.html.j2", "spec.html.j2")
    )
    page_classes = set(re.findall(r"\.([A-Za-z_][\w-]*)", css)) - {"figbox"}
    figure_classes = set()
    for svg in SVGS.values():
        for value in re.findall(r'class="([^"]*)"', svg):
            figure_classes.update(value.split())
    assert not page_classes & figure_classes, page_classes & figure_classes
    html = render_fixture("review")
    assert ".figbox svg{text-transform:none;letter-spacing:normal;" in html


def test_spec_questions_are_grouped_by_audience():
    html = render_fixture("spec")
    panel = html[html.index('id="tab-questions"') :]
    panel = panel[: panel.index("</section>")]
    groups = re.findall(r"<h3>([^<]+)</h3>", panel)
    assert groups == [
        "Product · Product lead",
        "Customer · Customer finance team",
        "Team · Backend",
        "Partner · Storage partner",
    ]


# --- the questions brief -----------------------------------------------------------


def test_questions_brief_has_the_call_sheet():
    html = render_fixture("questions")
    banner = html.index('<div class="banner" role="alert">')
    assert banner < html.index("<header>")
    assert "<title>Customer call: scheduled reports questions</title>" in html
    for line in (
        render.BRIEF_CONVENTION,
        render.BRIEF_SYNTHETIC,
        render.BRIEF_FLOW_CHECK,
    ):
        assert line in html
    assert html.count('<div class="answer" role="group"') == 2
    assert html.count('<div class="line"></div>') == 6
    assert "(spec Q1)" in html and "(spec Q2)" in html
    # a soft-flagged brief: the footer says export refuses it
    assert render.SHARE_REFUSED in html and "doc-pages export" not in html


def test_share_footer_names_core_page_id():
    html = render_fixture("briefing")
    assert f"To share: ask Claude Code to publish page {PAGE_ID}" in html
    assert (
        f"<code>switchboard doc-pages export {PAGE_ID} --out ~/Desktop</code>" in html
    )
    odd = render_fixture("briefing", page_id='dp_x" onload="y')
    assert "PAGE_ID" in odd and "onload" not in odd


def test_briefing_links_only_the_ready_siblings():
    html = render_fixture("briefing", siblings=("spec", "briefing", "bogus"))
    assert re.findall(r'href="([a-z]+\.html)"', html) == ["spec.html"]
    none = render_fixture("briefing", siblings=())
    assert "Where to find the detail" not in none and '.html"' not in none


def test_briefing_has_for_reviewing_agents():
    html = render_fixture("briefing")
    for part in (
        "For reviewing agents",
        "Sources",
        "Claims worth checking",
        "Feedback that helps most",
        doc_facts().base_sha,
    ):
        assert part in html


def test_cross_references_link_only_to_ids_on_the_page():
    html = render_fixture("spec")
    for target in re.findall(r'href="#([^"]+)"', html):
        assert f'id="{target}"' in html


# --- Markdown ----------------------------------------------------------------------


def test_questions_markdown_is_the_call_sheet():
    text = render.render_md(fixture_page("questions"), doc_facts(), page_id=PAGE_ID)
    assert text.startswith("# Customer call: scheduled reports questions\n")
    for part in (
        "## Before the call",
        "## The flow we built",
        "## Questions",
        "## Leave the call with",
        "```mermaid\nflowchart LR",
        "**1. Do you need weekly reports",
        "**2. Which time zone",
        "- *Example:*",
        "- *Backup:*",
        "- *Our default:*",
        "- *Answer:*",
        "- [ ] One sample report",
        render.BRIEF_CONVENTION,
        f"`switchboard doc-pages export {PAGE_ID} --out ~/Desktop`",
    ):
        assert part in text, part
    assert "| Week | Sent |" in text and "| 1 | Mon 07:00 |" in text


def test_hostile_markdown_cannot_make_links_tags_or_blocks():
    page = hostile_page("questions")
    text = render.render_md(page, doc_facts())
    body = text.split("```", 1)[0] + text.rsplit("```", 1)[-1]
    assert "<script" not in body.replace("\\<script", "")
    assert "](https" not in body.replace("\\](https", "")
    assert "\n- item" not in body  # newlines in a field never start a block
    # the Mermaid source's own ``` cannot close the fence
    fence = re.search(r"^(`{3,})mermaid$", text, re.M).group(1)
    assert len(fence) > 3
    assert text.count(fence) == 2


def test_markdown_only_for_a_brief():
    with pytest.raises(ValueError):
        render.render_md(fixture_page("spec"), doc_facts())


# --- the figure deadline -----------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Renderer:
    """Takes `cost` seconds of the fake clock per figure and answers with
    `answer(n)`."""

    def __init__(self, clock: _Clock, cost: float, answer) -> None:
        self.clock, self.cost, self.answer = clock, cost, answer
        self.calls: list[tuple[str, int]] = []

    async def render(self, kind, source, n):
        self.calls.append((kind, n))
        self.clock.now += self.cost
        return self.answer(n)


def test_draw_numbers_figures_in_page_order():
    page = fixture_page("review")
    clock = _Clock()
    r = _Renderer(clock, 1.0, lambda n: f'<svg id="fig-{n}"></svg>')
    out = asyncio.run(render.draw(page, r, clock=clock))
    assert [n for _, n in r.calls] == [1, 2, 3, 4, 5, 6]
    assert [k for k, _ in r.calls] == ["flowchart"] * 3 + [
        "sequenceDiagram",
        "erDiagram",
        "stateDiagram",
    ]
    assert all(out[f.id] for f in render.figures_of(page))


def test_draw_stops_at_the_page_budget():
    page = fixture_page("review")
    clock = _Clock()
    r = _Renderer(clock, 40.0, lambda n: f'<svg id="fig-{n}"></svg>')
    out = asyncio.run(render.draw(page, r, budget=90.0, clock=clock))
    assert len(r.calls) == 3  # 0, 40, 80 start; at 120 the budget is gone
    assert [out[i] is None for i in ("P1", "P2", "E1", "E2", "E3", "E4")] == [
        False,
        False,
        False,
        True,
        True,
        True,
    ]


def test_draw_stops_after_two_timeouts():
    page = fixture_page("review")
    clock = _Clock()
    r = _Renderer(clock, render.SLOW_S, lambda n: None)
    out = asyncio.run(render.draw(page, r, budget=10_000, clock=clock))
    assert len(r.calls) == render.FIGURE_TIMEOUTS_MAX == 2
    assert set(out.values()) == {None}


def test_fast_failures_are_not_timeouts():
    page = fixture_page("review")
    clock = _Clock()
    r = _Renderer(clock, 0.5, lambda n: None)
    asyncio.run(render.draw(page, r, clock=clock))
    assert len(r.calls) == 6


def test_draw_cuts_a_render_at_the_budget_in_real_time():
    page = fixture_page("questions")

    class Hangs:
        cancelled = False

        async def render(self, kind, source, n):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                Hangs.cancelled = True
                raise

    out = asyncio.run(render.draw(page, Hangs(), budget=0.2))
    assert out == {"P1": None} and Hangs.cancelled


def test_draw_survives_a_renderer_error_and_no_renderer():
    page = fixture_page("questions")

    class Breaks:
        async def render(self, kind, source, n):
            raise RuntimeError("boom")

    assert asyncio.run(render.draw(page, Breaks())) == {"P1": None}
    assert asyncio.run(render.draw(page, None)) == {"P1": None}


# --- the artifacts T9 shoots -------------------------------------------------------


def test_rendered_fixtures_match_the_committed_pages():
    """web-ui/e2e/fixtures/087/<kind>.html (and questions.md) are what the
    code renders now; the artifact lists their sizes and hashes."""
    files = {f"{k}.html": render_fixture(k) for k in KINDS}
    files["questions.md"] = render.render_md(
        fixture_page("questions"), doc_facts(), page_id=PAGE_ID
    )
    summary = {
        "schema": "switchboard.e2e/doc_pages_render/1",
        "pages": {
            name: {
                "bytes": len(text.encode("utf-8")),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "figures": text.count("<svg"),
                "sanitiser_reasons": sanitise.check(text)
                if name.endswith(".html")
                else None,
            }
            for name, text in sorted(files.items())
        },
    }
    if UPDATE:
        WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (WEB_FIXTURES / name).write_text(text, "utf-8")
        ARTIFACT.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", "utf-8"
        )
    for name, text in files.items():
        path = WEB_FIXTURES / name
        assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
        assert path.read_text("utf-8") == text, f"{name} drifted"
    assert json.loads(ARTIFACT.read_text("utf-8")) == summary


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("# h", "\\# h"),
        ("> q", "\\> q"),
        ("- li", "\\- li"),
        ("+ li", "\\+ li"),
        ("* li", "\\* li"),
        ("~~~ fence", "\\~~~ fence"),
        ("``` fence", "\\``` fence"),
        ("1. li", "1\\. li"),
        ("**bold** start", "**bold** start"),
        ("`code` start", "`code` start"),
        ("a\n# not a heading", "a # not a heading"),
    ],
)
def test_markdown_field_cannot_start_a_block(text, want):
    assert render.md(text) == want
