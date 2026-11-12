"""The doc-page sanitiser (087 spec R18).

An allowlist walker over the stdlib `html.parser`. It never cleans: it
returns the reasons a page or figure is refused, and an empty list means it
passes. Core's templates are autoescaped, so this is the second line; a
refusal means a bug or a hostile figure, and the page becomes `failed`.

Parser differentials are closed by refusing what the two parsers could
disagree on rather than modelling the browser:
- every literal `<` in the input must start a tag the parser reported (a raw
  `<` kept as text, or hidden in a raw-text element such as `<style>` or an
  SVG `<title>`, is refused; Core escapes every `<` in text);
- elements nest strictly, every end tag matches, and only `meta` and `hr`
  are void; a self-closed HTML element (`<div/>`) is refused;
- comments, processing instructions, CDATA and declarations other than the
  one leading `<!doctype html>` are refused;
- C0 control characters (but tab, LF, FF, CR) and DEL are refused anywhere;
- style text is checked raw and entity-decoded (SVG style is foreign content,
  where a browser decodes entities), with comments and whitespace removed.

Reasons name the line, element and attribute, never the value.
"""

from __future__ import annotations

import bisect
import html
import re
import sys
from html.parser import HTMLParser

# CPython before 3.13.6 accepts `=+` as the attribute value indicator, so
# `title=="x onclick=alert(1)"` reads as one title where a browser sees an
# onclick. The raw-tag grammar below refuses it on any version; this guard
# keeps the parser this module was reviewed against.
if sys.version_info < (3, 13, 6):  # pragma: no cover - the pinned runtime is newer
    raise RuntimeError("docpages.sanitise needs CPython 3.13.6 or newer")

PAGE_CAP = 2 * 1024 * 1024
MAX_REASONS = 50

# The CSP a page repeats in a <meta> (the served header without `sandbox`
# and `frame-ancestors`, which a <meta> CSP ignores). Templates use this
# constant; a <meta> CSP with any other value is refused.
META_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;"
    " base-uri 'none'; form-action 'none'"
)

SIBLING_PAGES = ("briefing", "spec", "review", "questions")


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


HTML_ELEMENTS = _words(
    "header main nav section article aside footer h1 h2 h3 h4 p ul ol li dl"
    " dt dd table thead tbody tr th td caption figure figcaption pre code"
    " strong em a span div small hr blockquote details summary"
)
HEAD_ELEMENTS = frozenset({"meta", "title", "style"})
VOID = frozenset({"meta", "hr"})
TEXT_ONLY = frozenset({"title", "desc", "style"})

# R18's SVG list, plus `symbol`: Mermaid's sequence diagram always emits its
# actor icons as <symbol>s. A symbol draws nothing unless a <use> points at
# it, and <use> is refused.
SVG_ELEMENTS = _words(
    "svg g path rect circle ellipse line polyline polygon text tspan defs"
    " marker symbol title desc style"
)

HTML_GLOBAL_ATTRS = frozenset(
    {"id", "class", "title", "lang", "dir", "role", "hidden", "tabindex", "style"}
)
HTML_ATTRS = {
    "a": frozenset({"href"}),
    "th": frozenset({"colspan", "rowspan", "scope", "headers", "abbr"}),
    "td": frozenset({"colspan", "rowspan", "headers"}),
    "ol": frozenset({"start", "reversed", "type"}),
    "details": frozenset({"open"}),
}
NO_ATTRS = frozenset({"head", "title", "style"})

SVG_ATTRS = _words(
    "id class style role name version tabindex viewbox preserveaspectratio"
    " width height x y x1 y1 x2 y2 cx cy r rx ry d points transform dx dy"
    " rotate textlength lengthadjust fill fill-opacity fill-rule clip-rule"
    " stroke stroke-width stroke-opacity stroke-dasharray stroke-dashoffset"
    " stroke-linecap stroke-linejoin stroke-miterlimit opacity display"
    " visibility color vector-effect paint-order font-family font-size"
    " font-style font-weight letter-spacing word-spacing text-anchor"
    " dominant-baseline alignment-baseline baseline-shift marker-start"
    " marker-mid marker-end markerwidth markerheight markerunits refx refy"
    " orient"
)
# Attributes that may hold `url(#local-id)`, and nothing else with `url(`.
SVG_URL_REF_ATTRS = frozenset(
    {"fill", "stroke", "marker-start", "marker-mid", "marker-end"}
)
SVG_XMLNS = {
    "xmlns": "http://www.w3.org/2000/svg",
    "xmlns:xlink": "http://www.w3.org/1999/xlink",
}

_ID = r"[A-Za-z0-9_][A-Za-z0-9_.:-]*"
# The raw text of every tag, independent of what the parser made of it: a
# name, then attributes separated by HTML whitespace, each bare or with a
# double-quoted value. Core's autoescape and Mermaid's serialiser both emit
# exactly this; `==`, unquoted or single-quoted values, `<p/onclick>` and
# attributes on end tags do not match.
_HWS = "[ \t\n\f\r]"
_RAW_START = re.compile(
    rf'<[A-Za-z][A-Za-z0-9-]*(?:{_HWS}+[A-Za-z_:][A-Za-z0-9_:.-]*(?:="[^"]*")?)*'
    rf"{_HWS}*/?>"
)
_RAW_END = re.compile(rf"</[A-Za-z][A-Za-z0-9-]*{_HWS}*>")
_FIG_ID = re.compile(r"fig-[0-9]+")
# Refused in figure CSS: a figure must not lift itself over the page.
FIGURE_CSS_DENY = ("position", "z-index", "inset")
# The only properties a rule on the figure root (or its style attribute) may
# set. Mermaid sets these four on `#fig-N`, and `max-width` in the attribute.
# Anything else (overflow, transform, translate, margin, width, background)
# could move or grow the figure over the page.
ROOT_CSS_ALLOW = frozenset(
    {"font-family", "font-size", "fill", "color", "stroke", "max-width"}
)
# Root <svg> attributes that would place or transform the figure box.
ROOT_ATTR_DENY = frozenset({"x", "y", "transform"})
_HREF = re.compile(rf"(?:(?:{'|'.join(SIBLING_PAGES)})\.html(?:#{_ID})?|#{_ID})")
_URL_REF = re.compile(rf"\s*url\(#{_ID}\)\s*")
_ARIA_DATA = re.compile(r"(?:aria|data)-[a-z0-9-]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_WS = re.compile(r"[\s\x00-\x20]+")
_URL_WS = re.compile(r"[\t\n\r]")
_DATA_SCHEME = re.compile(r"(?<![a-z0-9+.\-])data:")
_VIEWPORT = re.compile(r"[a-z0-9=,.\- ]*")
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.S)

# Refused in any style text (R18's list, then the other ways CSS loads a
# resource without `url(`, then `<`, which is markup in SVG foreign content).
CSS_DENY = (
    "url(",
    "@import",
    "expression(",
    "\\",
    "javascript:",
    "-moz-binding",
    "vbscript:",
    "image-set(",
    "image(",
    "src(",
    "@font-face",
    "<",
)


def _scheme(value: str) -> bool:
    low = value.lower()
    squeezed = _WS.sub("", low)
    if "javascript:" in squeezed or "vbscript:" in squeezed:
        return True
    return bool(_DATA_SCHEME.search(_URL_WS.sub("", low)))


def _css(text: str, *, sheet: bool = False) -> list[str]:
    """Problems in style text: a `style` attribute, or a <style> (`sheet`),
    where at-rules other than `@import` and `@font-face` may appear."""
    out: list[str] = []
    for form in dict.fromkeys((text, html.unescape(text))):
        low = form.lower()
        bare = _CSS_COMMENT.sub("", low)
        for probe in (low, bare, _WS.sub("", bare)):
            for bad in CSS_DENY:
                if bad in probe and bad not in out:
                    out.append(bad)
            if not sheet and "@" in probe and "@" not in out:
                out.append("@")
    return [f"style holds {b!r}" for b in out]


def _figure_css(text: str) -> list[str]:
    out = []
    for form in dict.fromkeys((text, html.unescape(text))):
        squeezed = _WS.sub("", form.lower())
        out += [f"figure style holds {b!r}" for b in FIGURE_CSS_DENY if b in squeezed]
    return list(dict.fromkeys(out))


def _root_decls(body: str) -> str | None:
    """None when every declaration sets an allowed root property."""
    for decl in html.unescape(body).split(";"):
        if not decl.strip():
            continue
        prop = decl.split(":", 1)[0].strip().lower()
        if ":" not in decl or prop not in ROOT_CSS_ALLOW:
            return "figure root style sets a property other than the allowed ones"
    return None


def _svg_scope(text: str, svg_id: str | None) -> str | None:
    """None when every rule of an SVG <style> is scoped to `#svg_id` and
    reaches only the figure's own descendants."""
    if svg_id is None:
        return "svg style without an svg id"
    if not _FIG_ID.fullmatch(svg_id):
        return "svg style under an svg id it cannot be scoped to"
    decoded = html.unescape(text)
    if "/*" in text or "/*" in decoded:
        return "svg style holds a comment"
    bare = decoded
    if "@" in bare:
        return "svg style holds an at-rule"
    head = re.compile(rf"#{re.escape(svg_id)}(?![A-Za-z0-9_\-])")
    for chunk in bare.split("}"):
        if not chunk.strip():
            continue
        if chunk.count("{") != 1:
            return "svg style is malformed"
        selectors, body = chunk.split("{", 1)
        if any(c in selectors for c in "~+\"'"):
            return "svg style selector reaches outside the figure"
        for sel in selectors.split(","):
            sel = sel.strip()
            if not head.match(sel):
                return "svg style rule is not scoped to the svg id"
            # A rule on the figure root itself (no descendant or child
            # combinator after the id) must not lift it over the page.
            # Descendants are SVG shapes, where position and z-index do
            # nothing (Mermaid styles its tooltip classes with them).
            # A selector with a `(` after the id (`:not( .a)`, `:not(g>g)`)
            # can still match the root, so it counts as a root rule.
            rest = sel[head.match(sel).end() :]
            if "(" in rest or not re.search(r"[\s>]", rest):
                why = _root_decls(body)
                if why:
                    return why
            elif re.search(r"fixed|sticky", _WS.sub("", html.unescape(body).lower())):
                return "svg style fixes a figure shape to the page"
    return None


class _Walker(HTMLParser):
    def __init__(self, text: str, *, figure: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.figure = figure
        self.reasons: list[str] = []
        self.stack: list[tuple[str, str]] = []  # (tag, "html" | "svg")
        self.starts: set[int] = set()
        self.seen_doctype = False
        self.seen_root = False
        self.seen_body = False
        self.root_closed = False
        self.svg_id: str | None = None
        self.style: list[str] | None = None
        self.text = text
        self.html_ids: set[str] = set()
        self.svg_ids: set[str] = set()
        self.page_ids: set[str] = set()  # ids of HTML elements only
        self.anchors: list[tuple[int, str]] = []  # (line, id) of href="#id"
        self.head_first_csp: bool | None = None
        self._lines = [0] + [m.end() for m in re.finditer("\n", text)]

    # -- bookkeeping

    def _at(self) -> int:
        line, col = self.getpos()
        return self._lines[line - 1] + col

    def _mark(self) -> None:
        self.starts.add(self._at())

    def refuse(self, why: str) -> None:
        self.reasons.append(f"line {self.getpos()[0]}: {why}")

    @staticmethod
    def _name(name: str) -> str:
        return _CONTROL.sub("?", name)[:40]

    def _ns(self) -> str:
        return self.stack[-1][1] if self.stack else "doc"

    def _parent(self) -> str | None:
        return self.stack[-1][0] if self.stack else None

    # -- tags

    def handle_starttag(self, tag, attrs):
        self._mark()
        self._raw_start()
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag, attrs):
        self._mark()
        self._raw_start()
        self._start(tag, attrs, closed=True)

    def _raw_start(self) -> None:
        if not _RAW_START.fullmatch(self.get_starttag_text() or ""):
            self.refuse("a tag outside the plain tag grammar")

    def _start(self, tag, attrs, *, closed):
        tag_n = self._name(tag)
        ns = self._ns()
        parent = self._parent()
        if self.root_closed:
            self.refuse(f"<{tag_n}> after the root element")
            return
        if parent in TEXT_ONLY:
            # SVG <title>/<desc> are HTML integration points in a browser: an
            # element in one is parsed as HTML, not SVG.
            self.refuse(f"element <{tag_n}> inside <{parent}>")
            return
        if ns == "svg":
            new_ns = "svg"
            if tag not in SVG_ELEMENTS or tag == "svg":
                # A nested <svg> is a second viewport a rule could move.
                self.refuse(f"element <{tag_n}> is not allowed in svg")
                return
        elif tag == "svg" and ((self.figure and ns == "doc") or self._in_body()):
            new_ns = "svg"
            if ns == "doc":
                self.seen_root = True
        elif self.figure:
            self.refuse(f"element <{tag_n}> is not allowed (a figure is one <svg>)")
            return
        else:
            new_ns = "html"
            if not self._html_place(tag, parent):
                return
        if new_ns == "svg" and tag == "svg" and ns != "svg":
            self.svg_id = dict(attrs).get("id")
            self._figure_root(attrs)
        if parent == "head" and self.head_first_csp is None:
            got = dict(attrs)
            self.head_first_csp = tag == "meta" and set(got) == {
                "http-equiv",
                "content",
            }
        self._ids(attrs, new_ns, root=new_ns == "svg" and tag == "svg" and ns != "svg")
        self._attrs(tag, attrs, new_ns)
        if tag == "style":
            self.style = []
        if closed:
            if new_ns == "html" and tag not in VOID:
                self.refuse(f"self-closed <{tag_n}/>")
            if tag == "style":
                self._end_style(new_ns)
            return
        if new_ns == "html" and tag in VOID:
            return
        self.stack.append((tag, new_ns))

    def _figure_root(self, attrs) -> None:
        got = dict(attrs)
        if not _FIG_ID.fullmatch(got.get("id") or ""):
            self.refuse("figure <svg> id is not fig-<n>")
        why = _root_decls(got.get("style") or "")
        if why:
            self.refuse(f"figure <svg style>: {why}")
        for name in ROOT_ATTR_DENY & set(got):
            self.refuse(f"figure <svg {name}> places the figure")

    def _ids(self, attrs, ns: str, *, root: bool) -> None:
        for name, value in attrs:
            if name != "id" or value is None:
                continue
            if value in self.html_ids or (
                (ns == "html" or root) and value in self.svg_ids
            ):
                self.refuse("a repeated id")
            # Ids inside figures may repeat across figures: Mermaid names its
            # sequence markers `arrowhead` in every figure. They may not
            # repeat a page id, or a figure root id.
            (self.html_ids if ns == "html" or root else self.svg_ids).add(value)
            if ns == "html":
                self.page_ids.add(value)

    def _in_body(self) -> bool:
        return any(t == "body" for t, _ in self.stack)

    def _html_place(self, tag: str, parent: str | None) -> bool:
        tag_n = self._name(tag)
        if parent is None:
            if tag != "html" or self.seen_root:
                self.refuse(f"<{tag_n}> at the top level (the page is one <html>)")
                return False
            if not self.seen_doctype:
                self.refuse("no <!doctype html> before <html>")
            self.seen_root = True
            return True
        if parent == "html":
            if (
                tag not in ("head", "body")
                or any(t == tag for t, _ in self.stack)
                or (tag == "head" and self.seen_body)
            ):
                self.refuse(f"<{tag_n}> directly in <html>")
                return False
            if tag == "body":
                self.seen_body = True
            return True
        if parent == "head":
            if tag not in HEAD_ELEMENTS:
                self.refuse(f"element <{tag_n}> is not allowed in <head>")
                return False
            return True
        if tag in HTML_ELEMENTS:
            return True
        self.refuse(f"element <{tag_n}> is not allowed")
        return False

    def handle_endtag(self, tag):
        self._mark()
        tag_n = self._name(tag)
        if not self.stack or self.stack[-1][0] != tag:
            top = self.stack[-1][0] if self.stack else None
            self.refuse(
                f"end tag </{tag_n}> does not match "
                + (f"<{self._name(top)}>" if top else "an open element")
            )
            return
        if not _RAW_END.match(self.text, self._at()):
            self.refuse("an end tag outside the plain tag grammar")
        _, ns = self.stack.pop()
        if tag == "style":
            self._end_style(ns)
        if not self.stack:
            self.root_closed = True

    def _end_style(self, ns: str) -> None:
        text = "".join(self.style or [])
        self.style = None
        svg_id = self.svg_id if ns == "svg" else None
        for why in _css(text, sheet=True):
            self.refuse(f"<style> {why[6:]}")
        if ns == "svg":
            why = _svg_scope(text, svg_id)
            if why:
                self.refuse(why)

    # -- attributes

    def _attrs(self, tag: str, attrs, ns: str) -> None:
        tag_n = self._name(tag)
        names = [a for a, _ in attrs]
        if len(set(names)) != len(names):
            self.refuse(f"<{tag_n}> repeats an attribute")
        if ns == "html" and tag == "meta":
            self._meta(attrs)
            return
        for name, value in attrs:
            value = "" if value is None else value
            where = f"<{tag_n} {self._name(name)}>"
            if not self._allowed(tag, name, value, ns):
                self.refuse(f"attribute {where} is not allowed")
                continue
            if _CONTROL.search(value):
                self.refuse(f"attribute {where} holds a control character")
            if name in SVG_XMLNS and ns == "svg":
                continue
            if name == "href" and _scheme(value):
                self.refuse(f"attribute {where} holds a script or data URL")
            if name == "href" and value.startswith("#"):
                self.anchors.append((self.getpos()[0], value[1:]))
            if name == "style":
                for why in _css(value):
                    self.refuse(f"attribute {where} {why[6:]}")
                if ns == "svg":
                    for why in _figure_css(value):
                        self.refuse(f"attribute {where} {why}")
            elif "url(" in _WS.sub("", value.lower()) and not self._url_ref(
                name, value, ns
            ):
                self.refuse(f"attribute {where} holds url()")

    @staticmethod
    def _url_ref(name: str, value: str, ns: str) -> bool:
        return (
            ns == "svg"
            and name in SVG_URL_REF_ATTRS
            and bool(_URL_REF.fullmatch(value))
        )

    def _allowed(self, tag: str, name: str, value: str, ns: str) -> bool:
        if name.startswith("on"):
            return False
        if _ARIA_DATA.fullmatch(name):
            return True
        if ns == "svg":
            if name in SVG_XMLNS:
                return tag == "svg" and value == SVG_XMLNS[name]
            return name in SVG_ATTRS
        if tag in NO_ATTRS:
            return False
        if name == "href":
            return tag == "a" and bool(_HREF.fullmatch(value))
        if tag == "html":
            return name in ("lang", "dir")
        return name in HTML_GLOBAL_ATTRS or name in HTML_ATTRS.get(tag, ())

    def _meta(self, attrs) -> None:
        got = {k: ("" if v is None else v) for k, v in attrs}
        if self._parent() != "head":
            self.refuse("<meta> outside <head>")
            return
        ok = False
        if set(got) == {"charset"}:
            ok = got["charset"].lower() == "utf-8"
        elif set(got) == {"name", "content"} and got["name"].lower() == "viewport":
            ok = bool(_VIEWPORT.fullmatch(got["content"].lower()))
        elif set(got) == {"http-equiv", "content"}:
            ok = (
                got["http-equiv"].lower() == "content-security-policy"
                and got["content"] == META_CSP
            )
        if not ok:
            self.refuse("<meta> other than charset, viewport and Core's CSP")

    # -- everything else

    def handle_data(self, data):
        if self.style is not None:
            self.style.append(data)
        if _CONTROL.search(data):
            self.refuse("text holds a control character")
        if data.strip() and (not self.stack or self.stack[-1][0] in ("html", "head")):
            self.refuse("text outside the page body")

    def handle_comment(self, data):
        self._mark()
        self.refuse("an HTML comment")

    def handle_pi(self, data):
        self._mark()
        self.refuse("a processing instruction")

    def unknown_decl(self, data):
        self._mark()
        self.refuse("a CDATA section or unknown declaration")

    def handle_decl(self, decl):
        self._mark()
        first = not self.seen_doctype and not self.seen_root and not self.stack
        if self.figure or not first or decl.lower().split() != ["doctype", "html"]:
            self.refuse("a declaration other than one leading <!doctype html>")
        self.seen_doctype = True


def _walk(text: str, *, figure: bool) -> list[str]:
    if not isinstance(text, str):
        return ["not text"]
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return ["not valid UTF-8"]
    if size > PAGE_CAP:
        return [f"page is over {PAGE_CAP} bytes"]
    walker = _Walker(text, figure=figure)
    if _CONTROL.search(text):
        walker.reasons.append("line 1: the input holds a control character")
    walker.feed(text)
    walker.close()
    if walker.style is not None:
        walker.refuse("<style> is not closed")
    if walker.stack:
        walker.refuse(f"<{walker._name(walker.stack[-1][0])}> is not closed")
    if not walker.seen_root:
        walker.refuse("no <svg> root" if figure else "no <html> root")
    if not figure and not walker.seen_doctype:
        walker.refuse("no <!doctype html>")
    if not figure:
        # A same-page link must land on a page element: a figure must not
        # supply the anchor that `:target` tab switching follows.
        for line, target in walker.anchors:
            if target not in walker.page_ids:
                walker.reasons.append(f"line {line}: a #link to no page element")
    if not figure and not walker.head_first_csp:
        walker.refuse("<head> does not open with Core's CSP <meta>")
    lines = walker._lines
    for m in re.finditer("<", text):
        if m.start() not in walker.starts:
            line = bisect.bisect_right(lines, m.start())
            walker.reasons.append(f"line {line}: a '<' that is not a tag")
    reasons = list(dict.fromkeys(walker.reasons))
    if len(reasons) > MAX_REASONS:
        reasons = [*reasons[:MAX_REASONS], f"and {len(reasons) - MAX_REASONS} more"]
    return reasons


def check(page: str) -> list[str]:
    """The reasons a whole rendered page is refused; empty means it passes."""
    return _walk(page, figure=False)


def check_svg(svg: str) -> list[str]:
    """The reasons one figure (a single <svg> root) is refused."""
    return _walk(svg, figure=True)
