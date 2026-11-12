"""087 T3: the doc-page sanitiser (`docpages.sanitise`, spec R18).

The sanitiser is an allowlist walker. A page or figure that fails it is
`failed`, never cleaned. It is the second line: Core's templates are
autoescaped, so a refusal means a bug or a hostile figure.

The ways it could fail, written first:
1. a script runs: `<script>`, an `on*` handler, a `javascript:`/`vbscript:`
   URL, or a nested `<svg><script>`;
2. the page loads something: `src`, `srcset`, `xlink:href`, `<use href>`,
   `<image>`, `<link>`, CSS `url()`/`@import`/`image-set()`, `@font-face`,
   `<meta http-equiv=refresh>`, `<base href>`, a `data:` URL, `srcdoc`;
3. a form or control is served (`form`, `input`, `button`, `formaction`,
   `action`);
4. a parser differential: `html.parser` sees text where a browser sees a tag.
   Mutation XSS through SVG foreign content (`<svg><style>` and
   `<svg><title>` are raw text to the parser but markup to a browser), a
   `</style>` breakout, a comment or CDATA hiding markup, a raw `<` the
   parser kept as text, a self-closed `<div/>`, end tags out of order,
   null bytes and control characters in names or values;
5. an encoding trick gets past a string check: attribute case
   (`JaVaScRiPt:`), entities (`&#106;avascript:`, `&#x6A;`, named), and
   whitespace (`java\\tscript:`, newlines, leading spaces); CSS escapes
   (`\\75 rl(`) and comments (`ur/**/l(`);
6. a figure's `<style>` restyles the page around it (hiding a banner),
   because an inline SVG's style is page-wide;
7. a false refusal: Core's own page shape or a real Mermaid 11 figure fails;
8. a page over 2 MiB is served.

The real Mermaid figures in `tests/fixtures/087_sanitise/` were made once
with `mermaid@11.4.1` in headless Chrome (`securityLevel: "strict"`,
`htmlLabels: false`, `theme: "base"`), one per kind T4 renders. T4's own
`tests/e2e/fixtures/doc_pages/figure-*.svg` are checked too once they land.
"""

from pathlib import Path

import pytest

from switchboard.docpages import sanitise

TESTS = Path(__file__).parent
MERMAID = sorted((TESTS / "fixtures" / "087_sanitise").glob("mermaid-*.svg"))
T4_FIGURES = sorted((TESTS / "e2e" / "fixtures" / "doc_pages").glob("figure-*.svg"))

GOOD_STYLE = (
    ":root{--bg:#fff;--text:#111}"
    "@media (prefers-color-scheme: dark){:root{--bg:#000}}"
    'body{font-family:"Inter Variable",Inter,system-ui,sans-serif;'
    "background:var(--bg)}"
    "main > section{padding:16px}"
    "/* panels */ .tab:target{display:block}"
    ".tabs:has(:target) #tab-overview{display:none}"
)

FIGURE = (
    '<svg xmlns="http://www.w3.org/2000/svg" id="fig-1" viewBox="0 0 10 10"'
    ' role="img" aria-roledescription="flowchart-v2" style="max-width: 10px;">'
    "<style>#fig-1{fill:#333}#fig-1 .node rect,#fig-1 text.actor&gt;tspan"
    "{stroke:#000}</style>"
    '<defs><marker id="fig-1-end" orient="auto" refX="5" refY="5"'
    ' markerWidth="8" markerHeight="8"><path d="M0,0 L10,5 L0,10 z"/></marker>'
    "</defs>"
    '<g class="root"><rect x="1" y="1" width="8" height="8" rx="2"/>'
    '<path d="M1 1L9 9" marker-end="url(#fig-1-end)" style="stroke-width: 1;"/>'
    '<text x="2" y="5"><tspan dy="1">a &lt; b &amp; c</tspan></text></g>'
    "<title>Flow</title><desc>Plan to page</desc></svg>"
)

BODY = (
    '<header><p class="kicker">Briefing</p><h1>Plan &lt;087&gt;</h1>'
    '<p class="lead">Doc pages</p></header>'
    '<nav role="tablist" aria-label="Sections">'
    '<a role="tab" href="#tab-decisions">Decisions</a>'
    '<a href="spec.html">Spec</a> <a href="questions.html#q-3">Q3</a>'
    '<a href="briefing.html">B</a> <a href="review.html#r">R</a></nav>'
    '<main><section id="tab-decisions" class="tab"><h2>Decisions</h2>'
    '<div class="tablewrap" tabindex="0"><table><caption>Rulings</caption>'
    '<thead><tr><th scope="col">ID</th><th scope="col">What</th></tr></thead>'
    '<tbody><tr><td class="num">R18</td><td colspan="1">Allowlist '
    '<span class="pill" data-status="decided">decided</span></td></tr>'
    "</tbody></table></div>"
    f'<figure class="fig">{FIGURE}<figcaption class="figcap">Flow</figcaption>'
    "</figure>"
    "<ul><li><strong>a</strong> <em>b</em> <code>c()</code></li></ul>"
    '<ol start="2"><li>x</li></ol><dl><dt>t</dt><dd>d</dd></dl>'
    '<pre class="mermaid-source">flowchart LR\n  A --&gt; B</pre>'
    "<blockquote>q</blockquote><hr><small>s</small>"
    "<details open><summary>More</summary><p>javascript is a word; the "
    "metadata: field; a &lt;script&gt; tag in text</p></details>"
    "</section><aside>x</aside><article>y</article></main>"
    '<footer><p class="meta">made by Core</p></footer>'
)


def page(body: str = BODY, head: str = "", style: str = GOOD_STYLE) -> str:
    return (
        '<!doctype html>\n<html lang="en"><head>'
        f'<meta http-equiv="Content-Security-Policy" content="{sanitise.META_CSP}">'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Plan 087 &mdash; briefing</title>{head}"
        f"<style>{style}</style></head><body>{body}</body></html>"
    )


def svg(inner: str, attrs: str = "") -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" id="fig-9"{attrs}>{inner}</svg>'


# -- 7. no false refusal ----------------------------------------------------


def test_core_shaped_page_passes():
    assert sanitise.check(page()) == []


def test_bare_figure_passes():
    assert sanitise.check_svg(FIGURE) == []


@pytest.mark.parametrize("path", MERMAID + T4_FIGURES, ids=lambda p: p.name)
def test_real_mermaid_11_figure_passes(path):
    text = path.read_text()
    assert sanitise.check_svg(text) == []
    assert sanitise.check(page(body=f'<figure class="fig">{text}</figure>')) == []


def test_mermaid_fixtures_cover_four_kinds():
    assert {p.stem.rsplit("-", 1)[1] for p in MERMAID} == {
        "flowchart",
        "sequence",
        "state",
        "er",
    }


def test_doctype_case_and_uppercase_tags_pass():
    text = (
        page()
        .replace("<!doctype html>", "<!DOCTYPE HTML>")
        .replace("<main>", "<MAIN>")
        .replace("</main>", "</MAIN>")
    )
    assert sanitise.check(text) == []


# -- the R18 table, refused rows --------------------------------------------
#
# Each refused row is checked as written, then with three variants where the
# row is a string check: the value's case changed, entity-encoded, and with
# whitespace or a tab inside. A variant must be refused too.

REFUSED_BODY = {
    # elements (R18 row 3)
    "script": "<script>alert(1)</script>",
    "script_upper": "<SCRIPT>alert(1)</SCRIPT>",
    "script_spaced": "<script >alert(1)</script >",
    "iframe": '<iframe src="x"></iframe>',
    "iframe_srcdoc": '<iframe srcdoc="&lt;script&gt;alert(1)&lt;/script&gt;"></iframe>',
    "object": '<object data="x"></object>',
    "embed": '<embed src="x">',
    "form": '<form action="https://x"><p>x</p></form>',
    "input": "<input>",
    "button": "<button>x</button>",
    "select": "<select></select>",
    "textarea": "<textarea>&lt;/textarea&gt;</textarea>",
    "link": '<link rel="stylesheet" href="https://x/a.css">',
    "base": '<base href="https://evil.example/">',
    "img": '<img src="x" alt="">',
    "img_data": '<img src="data:image/png;base64,AAAA">',
    "video": "<video></video>",
    "audio": "<audio></audio>",
    "source": "<source>",
    "noscript": "<noscript><p>x</p></noscript>",
    "math": "<math><mi>x</mi></math>",
    "template": "<template><p>x</p></template>",
    "xmp": "<xmp><p>x</p></xmp>",
    "unknown_element": "<blink>x</blink>",
    "svg_element_outside_svg": '<path d="M0 0"></path>',
    # svg-only refusals
    "svg_script": svg("<script>alert(1)</script>"),
    "svg_nested_script": svg(svg("<script>alert(1)</script>")),
    "svg_foreignobject": svg("<foreignObject><p>x</p></foreignObject>"),
    "svg_use_href": svg('<use href="#a"></use>'),
    "svg_use_xlink": svg('<use xlink:href="https://x/s.svg#a"></use>'),
    "svg_image": svg('<image href="https://x/a.png"></image>'),
    "svg_animate": svg('<animate attributeName="href" to="javascript:alert(1)"/>'),
    "svg_animatetransform": svg("<animateTransform/>"),
    "svg_set": svg('<set attributeName="onmouseover" to="alert(1)"/>'),
    "svg_a": svg('<a href="#x"><text>x</text></a>'),
    "svg_html_breakout_p": svg("<p>x</p>"),
    "svg_html_breakout_img": svg('<img src="x">'),
    "svg_filter": svg("<filter></filter>"),
    "svg_pattern": svg("<pattern></pattern>"),
    # on* attributes (row 4)
    "onclick": '<p onclick="alert(1)">x</p>',
    "onload_upper": '<div ONLOAD="alert(1)">x</div>',
    "onerror_svg": svg('<rect onerror="alert(1)"/>'),
    "onbegin_svg": svg('<g onbegin="alert(1)"></g>'),
    "on_no_value": "<p onclick>x</p>",
    # href (row 5)
    "href_js": '<a href="javascript:alert(1)">x</a>',
    "href_js_case": '<a href="JaVaScRiPt:alert(1)">x</a>',
    "href_js_entity": '<a href="&#106;avascript:alert(1)">x</a>',
    "href_js_hex_entity": '<a href="&#x6A;avascript&colon;alert(1)">x</a>',
    "href_js_tab": '<a href="java\tscript:alert(1)">x</a>',
    "href_js_newline": '<a href="java\nscript:alert(1)">x</a>',
    "href_js_entity_tab": '<a href="java&#9;script:alert(1)">x</a>',
    "href_js_leading_space": '<a href=" javascript:alert(1)">x</a>',
    "href_vbscript": '<a href="vbscript:msgbox(1)">x</a>',
    "href_data": '<a href="data:text/html,&lt;script&gt;">x</a>',
    "href_http": '<a href="https://example.com/">x</a>',
    "href_protocol_relative": '<a href="//example.com/">x</a>',
    "href_other_page": '<a href="index.html">x</a>',
    "href_sibling_path": '<a href="../spec.html">x</a>',
    "href_sibling_query": '<a href="spec.html?x=1">x</a>',
    "href_sibling_case": '<a href="Spec.html">x</a>',
    "href_empty_hash": '<a href="#">x</a>',
    "href_empty": '<a href="">x</a>',
    "href_unquoted_js": "<a href=javascript:alert(1)>x</a>",
    "href_duplicate": '<a href="#ok" href="javascript:alert(1)">x</a>',
    "href_on_div": '<div href="#x">x</div>',
    # URL-loading attributes (row 6)
    "src": '<p src="x">x</p>',
    "srcset": '<p srcset="x 1x">x</p>',
    "xlink_href": svg('<rect xlink:href="#a"/>'),
    "xlink_href_case": svg('<rect XLINK:HREF="#a"/>'),
    "action": '<p action="x">x</p>',
    "formaction": '<p formaction="x">x</p>',
    "ping": '<a href="#x" ping="https://x">x</a>',
    "background": '<table background="x.png"><tr><td>x</td></tr></table>',
    "srcdoc_attr": '<div srcdoc="x">x</div>',
    "target": '<a href="#x" target="_blank">x</a>',
    "unknown_attribute": '<p contenteditable="true">x</p>',
    "xmlns_other": svg("", attrs=' xmlns:x="https://evil.example/"'),
    "svg_xmlns_wrong": '<svg xmlns="https://evil.example/" id="fig-9"></svg>',
    # style attribute (row 7)
    "style_url": '<p style="background:url(https://x/a.png)">x</p>',
    "style_url_case": '<p style="background:URL(https://x/a.png)">x</p>',
    "style_url_entity": '<p style="background:&#117;rl(x)">x</p>',
    "style_url_space": '<p style="background:url (x)">x</p>',
    "style_url_escape": '<p style="background:\\75 rl(x)">x</p>',
    "style_url_comment": '<p style="background:ur/**/l(x)">x</p>',
    "style_import": "<p style=\"@import 'x'\">x</p>",
    "style_expression": '<p style="width:expression(alert(1))">x</p>',
    "style_expression_case": '<p style="width:EXPRESSION(alert(1))">x</p>',
    "style_backslash": "<p style=\"content:'\\\\'\">x</p>",
    "style_js": '<p style="behavior:javascript:alert(1)">x</p>',
    "style_moz_binding": '<p style="-moz-binding:x">x</p>',
    "style_image_set": "<p style=\"background:image-set('x.png' 1x)\">x</p>",
    "style_svg_url_attr": svg('<rect style="fill:url(#a)"/>'),
    # any value (row 8)
    "svg_fill_url_external": svg('<rect fill="url(https://x/a.svg#p)"/>'),
    "svg_fill_url_js": svg('<rect fill="url(javascript:alert(1))"/>'),
    "svg_marker_url_other_attr": svg('<rect x="url(#a)"/>'),
    # comments, PIs, CDATA, declarations (row 10)
    "comment": "<!-- x -->",
    "comment_hiding_markup": "<!--><script>alert(1)</script>-->",
    "conditional_comment": "<!--[if IE]><script>alert(1)</script><![endif]-->",
    "bogus_comment": "</ x>",
    "processing_instruction": "<?xml-stylesheet href='x.css'?>",
    "cdata_in_body": "<![CDATA[<script>alert(1)</script>]]>",
    "cdata_in_svg_text": svg("<text><![CDATA[x]]></text>"),
    "second_doctype": "<!DOCTYPE html>",
    "entity_decl": '<!ENTITY x "y">',
    # mutation XSS and parser differentials (failure mode 4)
    "svg_style_breakout": svg('<style><img src=x onerror="alert(1)"></style>'),
    "svg_style_close_breakout": svg(
        "<style></style><img src=x onerror=alert(1)><style></style>"
    ),
    "svg_style_entity_lt": svg("<style>&lt;img src=x onerror=alert(1)&gt;</style>"),
    "svg_style_entity_url": svg("<style>#fig-9{fill:&#117;rl(x)}</style>"),
    "svg_style_entity_backslash": svg("<style>#fig-9{fill:&#92;75 rl(x)}</style>"),
    "svg_title_breakout": svg('<title><img src=x onerror="alert(1)"></title>'),
    "svg_desc_breakout": svg('<desc><p onclick="alert(1)">x</p></desc>'),
    "svg_desc_style": svg("<desc><style>#fig-9{fill:red}</style></desc>"),
    "svg_desc_svg": svg("<desc><svg><text>x</text></svg></desc>"),
    "svg_title_tspan": svg("<title><tspan>x</tspan></title>"),
    "svg_style_unscoped": svg("<style>body .banner{display:none}</style>"),
    "svg_style_unscoped_second": svg("<style>#fig-9{fill:red},.banner{x:y}</style>"),
    "svg_style_prefix_id": svg("<style>#fig-91{fill:red}</style>"),
    "svg_style_at_rule": svg("<style>@font-face{src:local(x)}</style>"),
    "svg_style_dotted_id": (
        '<svg xmlns="http://www.w3.org/2000/svg" id="fig.x">'
        "<style>#fig.x{fill:red}</style></svg>"
    ),
    "svg_style_no_id": '<svg xmlns="http://www.w3.org/2000/svg"><style>#a{}</style></svg>',
    "raw_lt_in_text": "<p>a <b</p>",
    "raw_lt_before_tag_name": "<p>< script>alert(1)</p>",
    "raw_lt_in_attribute": '<p title="<img src=x onerror=alert(1)>">x</p>',
    "self_closed_div": "<div/>x",
    "self_closed_script_like": "<p/><p>x</p>",
    "end_tag_mismatch": "<div><span>x</div></span>",
    "stray_end_tag": "</div>",
    "unclosed_element": "<div>x",
    "unclosed_tag_at_eof": '<p title="x',
    "null_in_attr_name": '<p on\x00click="alert(1)">x</p>',
    "null_in_value": '<a href="java\x00script:alert(1)">x</a>',
    "null_in_text": "<p>a\x00b</p>",
    "control_char": "<p>a\x01b</p>",
    "nbsp_entity_attr_name": '<p onclick&#61;"x">x</p>',
    "html_style_breakout": "<style></style><script>alert(1)</script>",
    "style_in_body_close_breakout": "<style>p{}</style ><script>x</script>",
    "svg_style_cdata_hiding": svg("<style><![CDATA[</style><img src=x>]]></style>"),
}


# The 087 T3 security review's payloads, one row each.
REVIEW_REFUSED = {
    # 1: `=+` as the value indicator (CPython < 3.13.6 reads one title)
    "eq_eq_value": '<p title=="x onclick=alert(1)">y</p>',
    "eq_space_eq_value": '<p title= ="x" onclick="alert(1)">y</p>',
    "unquoted_value": "<p title=x>y</p>",
    "single_quoted_value": "<p title='x'>y</p>",
    "slash_separated_attr": "<p/onclick=alert(1)>y</p>",
    "ff_separated_unquoted": "<p title=x\x0conclick=alert(1)>y</p>",
    "nbsp_separated_unquoted": "<p title=x\u00a0onclick=alert(1)>y</p>",
    "end_tag_attribute": '<p>x</p title="a">',
    # 2: svg style reaching outside the figure
    "svg_style_sibling": svg("<style>#fig-9 ~ *{display:none}</style>"),
    "svg_style_adjacent": svg("<style>#fig-9+*{display:none}</style>"),
    "svg_style_not_sibling": svg("<style>#fig-9:not(#x) ~ main{display:none}</style>"),
    "svg_style_comment_in_string": svg(
        '<style>#fig-9 a{content:"/*"} body{display:none} /*"}</style>'
    ),
    "svg_style_comment_in_string2": svg(
        '<style>#fig-9 a{content:"/*"}body *{visibility:hidden}#fig-9{x:"*/"}</style>'
    ),
    "svg_style_entity_comment": svg(
        '<style>#fig-9 a{content:"&#47;*"} body{display:none} /*"}</style>'
    ),
    "svg_style_comment": svg("<style>#fig-9{fill:red} /* x */</style>"),
    "svg_style_quote_in_selector": svg('<style>#fig-9 [x="}"]{fill:red}</style>'),
    "svg_style_attr_selector_list": svg("<style>#fig-9,[id]{display:none}</style>"),
    "svg_style_is_list": svg("<style>#fig-9 :is(a,body){x:y}</style>"),
    "svg_style_nested": svg("<style>#fig-9{& ~ *{display:none}}</style>"),
    "svg_style_entity_brace": svg(
        "<style>#fig-9 a{x:y}&#125;body{display:none}</style>"
    ),
    "svg_style_root": svg("<style>:root{display:none}</style>"),
    "svg_style_media": svg("<style>@media all{body{display:none}}</style>"),
    # 3: a figure covering the page
    "figure_root_fixed": svg(
        "<g></g>",
        attrs=' style="position:fixed;inset:0;z-index:2147483647;'
        'background:white;width:100vw;height:100vh"',
    ),
    "figure_root_width": svg("<g></g>", attrs=' style="width:100vw"'),
    "figure_scoped_fixed": svg("<style>#fig-9{position:fixed}</style>"),
    "figure_scoped_z_index": svg("<style>#fig-9{z-index:9}</style>"),
    "figure_scoped_inset": svg("<style>#fig-9{inset:0}</style>"),
    "figure_inner_style_position": svg('<g style="position:absolute"></g>'),
    "figure_entity_position": svg("<style>#fig-9{&#112;osition:fixed}</style>"),
    "figure_root_hover_fixed": svg("<style>#fig-9:hover{position:fixed}</style>"),
    "figure_root_class_z": svg("<style>#fig-9.a{z-index:9}</style>"),
    # 4: ids
    "figure_id_page_id": (
        '<svg xmlns="http://www.w3.org/2000/svg" id="tab-decisions">'
        "<style>#tab-decisions{display:none}</style></svg>"
    ),
    "figure_id_not_fig_n": '<svg xmlns="http://www.w3.org/2000/svg" id="fig-a"></svg>',
    "figure_without_id": '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    "duplicate_page_id": '<p id="tab-decisions">x</p>',
    "duplicate_figure_id": FIGURE,
    "figure_inner_id_is_page_id": svg('<g id="tab-decisions"></g>'),
}
REFUSED_BODY.update(REVIEW_REFUSED)

# The second security round's payloads.
REVIEW2_REFUSED = {
    # 1: a selector with `(` after the id still matches the root
    "root_not_space_fixed": svg(
        "<style>#fig-9:not( .a){position:fixed;inset:0;z-index:99}</style>"
    ),
    "root_not_child_fixed": svg(
        "<style>#fig-9:not(g>g){position:fixed;top:0;left:0}</style>"
    ),
    "root_is_fixed": svg("<style>#fig-9:is(svg){position:fixed}</style>"),
    # 2: the root covering the page without position (root allowlist)
    "root_overflow_cover": svg(
        "<style>#fig-9{overflow:visible}</style>"
        '<rect x="-5000" y="-5000" width="20000" height="20000" fill="white"/>',
        attrs=' style="max-width:10px"',
    ),
    "root_transform": svg(
        "<style>#fig-9{transform:translateY(-400px) scale(4);background:white}"
        "</style><g></g>"
    ),
    "root_translate": svg("<style>#fig-9{translate:0 -400px}</style><g></g>"),
    "root_margin": svg(
        "<style>#fig-9{margin-top:-100vh;width:100vw;height:100vh;"
        "background:white}</style><g></g>"
    ),
    "root_entity_property": svg("<style>#fig-9{&#109;argin:-100vh}</style>"),
    "root_decl_without_colon": svg("<style>#fig-9{margin}</style>"),
    "root_attr_overflow_style": svg("<g></g>", attrs=' style="overflow:visible"'),
    "root_attr_transform_style": svg(
        "<g></g>", attrs=' style="max-width:10px;transform:scale(9)"'
    ),
    "root_transform_attr": svg("<g></g>", attrs=' transform="scale(9)"'),
    "root_x_attr": svg("<g></g>", attrs=' x="-5000"'),
    "descendant_fixed": svg("<style>#fig-9 g{position:fixed;top:0}</style>"),
    "descendant_sticky": svg("<style>#fig-9 g{position:sticky}</style>"),
    "nested_svg_fixed": svg(
        "<style>#fig-9 svg{position:fixed;inset:0}</style>"
        '<svg><rect width="9" height="9"/></svg>'
    ),
    "nested_svg": svg('<svg><rect width="9" height="9"/></svg>'),
    # 3: a same-page link whose anchor a figure supplies
    "anchor_in_figure": '<a href="#fig-anchor">x</a>' + svg('<g id="fig-anchor"></g>'),
    "anchor_figure_root": '<a href="#fig-9">x</a>' + svg("<g></g>"),
    "anchor_missing": '<a href="#tab-nowhere">x</a>',
}
REFUSED_BODY.update(REVIEW2_REFUSED)
PAGE_ONLY_2 = {"anchor_in_figure", "anchor_figure_root", "anchor_missing"}


@pytest.mark.parametrize("name", sorted(REFUSED_BODY))
def test_refused_in_body(name):
    text = page(body=BODY + REFUSED_BODY[name])
    reasons = sanitise.check(text)
    assert reasons, name
    assert all(isinstance(r, str) and r for r in reasons)


PAGE_ONLY = {"duplicate_figure_id", "figure_inner_id_is_page_id"}


@pytest.mark.parametrize(
    "name",
    sorted(
        n
        for n, v in REFUSED_BODY.items()
        if v.startswith("<svg") and n not in PAGE_ONLY | PAGE_ONLY_2
    ),
)
def test_refused_as_figure(name):
    assert sanitise.check_svg(REFUSED_BODY[name]), name


def test_raw_lt_in_head_title_refused():
    text = page().replace(
        "<title>Plan 087 &mdash; briefing</title>",
        "<title>a<img src=x onerror=alert(1)></title>",
    )
    assert sanitise.check(text)


# -- the variants: case, entities, whitespace ---------------------------------
#
# Each string-checked row, with its token rewritten. `{v}` is the token.

VARIANT_ROWS = {
    "href_javascript": ('<a href="{v}alert(1)">x</a>', "javascript:"),
    "href_vbscript": ('<a href="{v}x">x</a>', "vbscript:"),
    "href_data": ('<a href="{v},x">x</a>', "data:text/html"),
    "style_attr_url": ('<p style="background:{v}x)">x</p>', "url("),
    "style_attr_expression": ('<p style="width:{v}1)">x</p>', "expression("),
    "style_attr_moz_binding": ('<p style="{v}:x">x</p>', "-moz-binding"),
    "style_attr_import": ("<p style=\"{v} 'x'\">x</p>", "@import"),
    "svg_fill_url": (svg('<rect fill="{v}https://x/a#b)"/>'), "url("),
    "svg_style_url": (svg("<style>#fig-9{{fill:{v}x)}}</style>"), "url("),
    "svg_style_import": (svg("<style>{v} 'x';</style>"), "@import"),
    "head_style_url": ("<style>p{{background:{v}x)}}</style>", "url("),
    "head_style_expression": ("<style>p{{width:{v}1)}}</style>", "expression("),
    "meta_refresh": ('<meta http-equiv="{v}" content="0;url=x">', "refresh"),
}


def _variants(token: str) -> dict[str, str]:
    mixed = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(token))
    return {
        "as_is": token,
        "case": mixed,
        "upper": token.upper(),
        "decimal_entities": "".join(f"&#{ord(c)};" for c in token),
        "hex_first": f"&#x{ord(token[0]):X};" + token[1:],
        "named_colon": token.replace(":", "&colon;"),
        "tab": token[0] + "\t" + token[1:],
        "entity_tab": token[:2] + "&#9;" + token[2:],
        "newline": token[:2] + "\n" + token[2:],
        "leading_space": " \t" + token,
    }


@pytest.mark.parametrize(
    ("row", "variant"),
    [(r, v) for r in sorted(VARIANT_ROWS) for v in _variants("x:")],
)
def test_variant_refused(row, variant):
    template, token = VARIANT_ROWS[row]
    fragment = template.format(v=_variants(token)[variant])
    if row.startswith(("head_", "meta_")):
        text = page(head=fragment)
    else:
        text = page(body=BODY + fragment)
    assert sanitise.check(text), (row, variant, fragment)
    if fragment.startswith("<svg"):
        assert sanitise.check_svg(fragment), (row, variant, fragment)


def test_values_outside_href_may_say_data_or_javascript():
    """R18 row 8 holds for `href`; elsewhere such a value is inert text."""
    body = BODY + (
        '<p title="Raw data: rows">a</p><p title="javascript: the language">b</p>'
        '<p class="vbscript:x" data-k="data:text/html,x">c</p>'
    )
    assert sanitise.check(page(body=body)) == []


def test_figure_descendant_rules_may_position_shapes():
    """Mermaid's own tooltip classes; position does nothing on SVG shapes."""
    css = "#fig-9 .tip{position:absolute;z-index:100}#fig-9>g{z-index:1}"
    assert sanitise.check_svg(svg(f"<style>{css}</style>")) == []


def test_root_rule_may_set_mermaids_properties():
    css = (
        '#fig-9{font-family:"trebuchet ms",verdana;font-size:16px;fill:#333;'
        "color:#111;stroke:#000;max-width:20px}"
    )
    assert sanitise.check_svg(svg(f"<style>{css}</style>")) == []


def test_same_page_link_to_page_element_passes():
    body = BODY + '<p id="q-1">x</p><a href="#q-1">q</a><a href="spec.html#any">s</a>'
    assert sanitise.check(page(body=body)) == []


def test_figure_ids_may_repeat_inside_figures():
    """Mermaid names sequence markers `arrowhead` in every figure."""
    one = svg('<defs><marker id="arrowhead"></marker></defs>').replace("fig-9", "fig-7")
    two = svg('<defs><marker id="arrowhead"></marker></defs>').replace("fig-9", "fig-8")
    assert sanitise.check(page(body=BODY + one + two)) == []


def test_two_real_figures_on_one_page_pass():
    figures = "".join(p.read_text() for p in MERMAID)
    assert sanitise.check(page(body=f"<figure>{figures}</figure>")) == []


def test_csp_meta_must_open_head():
    csp = f'<meta http-equiv="Content-Security-Policy" content="{sanitise.META_CSP}">'
    late = page().replace(csp, "").replace("</title>", "</title>" + csp)
    assert sanitise.check(late)
    assert sanitise.check(page().replace(csp, ""))


def test_meta_csp_closes_base_and_forms():
    assert "base-uri 'none'" in sanitise.META_CSP
    assert "form-action 'none'" in sanitise.META_CSP


# -- <head>, meta and the page frame (rows 9 and 1) ---------------------------

REFUSED_HEAD = {
    "meta_refresh": '<meta http-equiv="refresh" content="0;url=https://x/">',
    "meta_refresh_case": '<meta HTTP-EQUIV="Refresh" content="0;url=https://x/">',
    "meta_refresh_entity": '<meta http-equiv="&#114;efresh" content="0;url=x">',
    "meta_set_cookie": '<meta http-equiv="set-cookie" content="a=b">',
    "meta_csp_other": (
        '<meta http-equiv="Content-Security-Policy" content="default-src *">'
    ),
    "meta_charset_other": '<meta charset="utf-7">',
    "meta_name_referrer": '<meta name="referrer" content="unsafe-url">',
    "meta_viewport_url": '<meta name="viewport" content="javascript:alert(1)">',
    "meta_og": '<meta property="og:image" content="https://x/a.png">',
    "meta_bare": "<meta>",
    "base_in_head": '<base href="https://evil.example/">',
    "link_in_head": '<link rel="icon" href="https://x/favicon.ico">',
    "style_import": "<style>@import url(https://x/a.css);</style>",
    "style_import_no_url": "<style>@import 'https://x/a.css';</style>",
    "style_import_case": "<style>@IMPORT 'x.css';</style>",
    "style_import_escape": "<style>@\\69mport 'x.css';</style>",
    "style_url": "<style>body{background:url(x.png)}</style>",
    "style_expression": "<style>p{width:expression(alert(1))}</style>",
    "style_moz_binding": "<style>p{-moz-binding:url(x)}</style>",
    "style_js": "<style>p{background:javascript:alert(1)}</style>",
    "style_font_face": "<style>@font-face{font-family:x;src:local(x)}</style>",
    "style_breakout": "<style></style><script>alert(1)</script><style></style>",
    "style_lt": "<style>p{}</style ><img src=x><style>",
    "style_attr_media": '<style media="x">p{}</style>',
}


@pytest.mark.parametrize("name", sorted(REFUSED_HEAD))
def test_refused_in_head(name):
    assert sanitise.check(page(head=REFUSED_HEAD[name])), name


def test_meta_csp_is_cores():
    assert "data:" in sanitise.META_CSP  # an exact match, not the data: rule
    assert sanitise.check(page()) == []


def test_meta_outside_head_refused():
    body = BODY + '<meta charset="utf-8">'
    assert sanitise.check(page(body=body))


def test_page_without_doctype_refused():
    assert sanitise.check(page().replace("<!doctype html>\n", ""))


def test_page_with_text_outside_html_refused():
    assert sanitise.check(page() + "<p>x</p>")


def test_page_whose_root_is_not_html_refused():
    assert sanitise.check("<!doctype html><body><p>x</p></body>")


def test_figure_must_be_one_svg_root():
    assert sanitise.check_svg("<p>x</p>")
    assert sanitise.check_svg(FIGURE + FIGURE)
    assert sanitise.check_svg("<!doctype html>" + FIGURE)
    assert sanitise.check_svg('<?xml version="1.0"?>' + FIGURE)
    assert sanitise.check_svg("")


# -- size (row 11) ----------------------------------------------------------


def test_page_cap_is_two_mib():
    assert sanitise.PAGE_CAP == 2 * 1024 * 1024
    base = page(body="<p></p>")
    pad = sanitise.PAGE_CAP - len(base.encode())
    at_cap = page(body="<p>" + "a" * pad + "</p>")
    assert len(at_cap.encode()) == sanitise.PAGE_CAP
    assert sanitise.check(at_cap) == []
    over = page(body="<p>" + "a" * (pad + 1) + "</p>")
    assert sanitise.check(over) == [f"page is over {sanitise.PAGE_CAP} bytes"]


def test_cap_counts_utf8_bytes_not_characters():
    base = page(body="<p></p>")
    chars = (sanitise.PAGE_CAP - len(base.encode())) // 3 + 1
    assert sanitise.check(page(body="<p>" + "€" * chars + "</p>"))


def test_figure_over_cap_refused():
    assert sanitise.check_svg(svg("<text>" + "a" * sanitise.PAGE_CAP + "</text>"))


# -- the reasons ------------------------------------------------------------


def test_reasons_name_the_place_not_the_value():
    reasons = sanitise.check(page(body=BODY + '<a href="javascript:SECRET_xyz">x</a>'))
    assert reasons
    assert all("SECRET_xyz" not in r for r in reasons)
    assert any("href" in r for r in reasons)
    assert all(r.startswith("line ") for r in reasons)


def test_reasons_are_capped():
    body = BODY + "\n<script></script>" * 500
    reasons = sanitise.check(page(body=body))
    assert len(reasons) <= sanitise.MAX_REASONS + 1
    assert reasons[-1].startswith("and ")


def test_hostile_strings_rendered_as_text_pass():
    """Core's autoescape turns hostile copy into inert text, which passes."""
    from html import escape

    hostile = [
        "<script>alert(1)</script>",
        '" onload="alert(1)',
        "javascript:alert(1)",
        "</style><script>x</script>",
        "<svg><use href=x></svg>",
        "<!-- x -->",
    ]
    cells = "".join(
        f'<p title="{escape(h)}">{escape(h)}</p>' for h in hostile[:1]
    ) + "".join(f"<p>{escape(h)}</p>" for h in hostile)
    assert sanitise.check(page(body=BODY + cells)) == []


# 087 T5: Core's own pages, rendered from the fixtures, pass; and a page
# whose every agent field is hostile renders inert and passes.
from tests.test_087_render import (  # noqa: E402
    KINDS,
    doc_facts,
    hostile_page,
    render_fixture,
)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("figures", [True, False], ids=["drawn", "source"])
def test_rendered_fixture_pages_pass(kind, figures):
    assert sanitise.check(render_fixture(kind, figures=figures)) == []


@pytest.mark.parametrize("kind", KINDS)
def test_rendered_hostile_page_is_inert_and_passes(kind):
    from switchboard.docpages import render

    html = render.render(
        hostile_page(kind), doc_facts(), {}, None, not_drawn=render.NO_BROWSER
    )
    assert sanitise.check(html) == []
    assert "<script" not in html and "<img" not in html


# end 087 T5
