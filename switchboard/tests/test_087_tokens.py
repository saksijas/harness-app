"""087 T5: the Jo token values a doc page inlines (`docpages.tokens`, R14)
equal `web-ui/src/styles/tokens.css`.

The ways it could fail, written first:
1. a token changes in tokens.css and the doc pages keep the old value;
2. a colour token is added to the light theme and the pages never get it;
3. the page's dark block is the light one again (or the other way round);
4. the figures' light card drifts from the light `--surface-1` Mermaid was
   themed with (R20).
"""

import re
from pathlib import Path

from switchboard.docpages import mermaid, render, tokens

TOKENS_CSS = (
    Path(__file__).resolve().parents[1] / "web-ui" / "src" / "styles" / "tokens.css"
)


def _block(css: str, selector: str) -> dict[str, str]:
    start = css.index(selector + " {") + len(selector) + 2
    body = css[start : css.index("}", start)]
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    out = {}
    for decl in body.split(";"):
        if ":" in decl and decl.strip().startswith("--"):
            name, value = decl.split(":", 1)
            out[name.strip()[2:]] = " ".join(value.split())
    return out


CSS = TOKENS_CSS.read_text("utf-8")
DARK_ROOT = _block(CSS, ":root")
LIGHT_ROOT = _block(CSS, ':root[data-theme="light"]')


def test_light_values_equal_tokens_css():
    assert tokens.LIGHT == LIGHT_ROOT


def test_dark_values_equal_tokens_css():
    assert {k: DARK_ROOT[k] for k in tokens.DARK} == tokens.DARK
    assert set(tokens.DARK) == set(tokens.LIGHT)


def test_shared_values_equal_tokens_css():
    assert {k: DARK_ROOT[k] for k in tokens.SHARED} == tokens.SHARED


def test_the_page_css_carries_both_themes():
    css = tokens.css()
    light, dark = css.split("@media (prefers-color-scheme: dark)")
    assert f"--bg:{tokens.LIGHT['bg']};" in light
    assert f"--bg:{tokens.DARK['bg']};" in dark
    assert f"--bg:{tokens.DARK['bg']};" not in light
    page = render.render(*_questions(), not_drawn=render.NO_BROWSER)
    assert css in page


def test_figure_card_is_the_light_surface_mermaid_used():
    assert tokens.FIGURE["figure-card"] == LIGHT_ROOT["surface-1"]
    assert mermaid.THEME_VARIABLES["background"] == LIGHT_ROOT["surface-1"]
    assert mermaid.THEME_VARIABLES["primaryTextColor"] == LIGHT_ROOT["text"]
    assert mermaid.THEME_VARIABLES["lineColor"] == LIGHT_ROOT["text-3"]


def _questions():
    from tests.test_087_render import doc_facts, fixture_page

    return fixture_page("questions"), doc_facts(), {}, None
