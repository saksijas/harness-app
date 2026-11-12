# 087 T4
"""Doc-page figures: Mermaid source pre-rendered to SVG (spec R16, R17, R20).

The served doc page has no script, so each figure is drawn once, when the
page is made, in the same fenced headless Chrome `core/mockup_render.py`
runs (`mockup_render.flags`: a dead proxy for every host, a resolver that
finds no name, a throwaway 0700 profile and HOME, Chrome's own sandbox on,
its own process group, killed whole after TIMEOUT). Only the mode differs:
`--dump-dom` with script on, where mockups take a `--screenshot` with none.

The figure source is model output, so it is untrusted:
- the render page is Core's. A CSP meta tag first: nothing loads, and the
  only script that runs is the one inline script whose sha256 the CSP names
  (Mermaid's bytes, then Core's runner). Mermaid is the vendored build
  (`web-ui/dist/vendor/mermaid-<version>.min.js`, written by
  `scripts/vendor-mermaid.mjs`), read from the dashboard dir and refused when
  its sha256 is not MERMAID_SHA256;
- `securityLevel: "strict"` (no click handlers, labels encoded) and
  `htmlLabels: false` (labels are SVG text, no `foreignObject`), with every
  key that shapes the output in CONFIG's `secure` list, so an init directive
  cannot change them; a source with a directive (`%%{`) is refused before
  any of this;
- the source goes in as a JSON string (with `<` escaped, so it cannot close
  the script), never as markup;
- the SVG comes out through `--dump-dom` as the text of Core's textarea,
  between markers made from a per-render nonce the source cannot know;
- the root's id is `fig-<n>` (the figure's number on its page);
- the result must be exactly one `<svg>…</svg>` of at most MAX_SVG bytes,
  and it must pass the sanitiser's `check_svg` (docpages/sanitise.py).
A render that fails in any way is None and a log line, never an exception;
the page then shows the figure's source (R17).

Results are cached as `<doc_pages_dir>/_svg/<key>.svg`, where the key is the
sha256 of (Mermaid version, kind, source, figure number, render config:
the theme), and a
cached SVG is checked again before it is used.
"""

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
from base64 import b64encode
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from switchboard.core import mockup_render, mockups
from switchboard.docpages import sanitise

if TYPE_CHECKING:
    from switchboard.config import Settings

log = logging.getLogger(__name__)

MERMAID_VERSION = "11.4.1"
# sha256 of node_modules/mermaid/dist/mermaid.min.js from mermaid@11.4.1 (the
# lockfile pins the tarball's sha512). A bump changes both, and
# web-ui/scripts/vendor-mermaid.mjs's VERSION.
MERMAID_SHA256 = "a43bc1afd446f9c4cc66ac5dd45d02e8d65e26fc5344ec0ef787f88d6ddb6f9e"
MAX_MERMAID_JS = 16 * 1024 * 1024
TIMEOUT = mockup_render.TIMEOUT
VIRTUAL_TIME_MS = 15000
MAX_SOURCE = 8 * 1024  # R12
MAX_SVG = 1024 * 1024
MAX_DOM = 2 * MAX_MERMAID_JS  # the dumped page holds Mermaid's script too

# The figure kinds (R10) and the first words a source of each may start with.
KINDS: dict[str, tuple[str, ...]] = {
    "erDiagram": ("erDiagram",),
    "flowchart": ("flowchart", "graph"),
    "sequenceDiagram": ("sequenceDiagram",),
    "stateDiagram": ("stateDiagram", "stateDiagram-v2"),
}

# R20: one render, light, with the Jo light tokens (web-ui/src/styles/
# tokens.css): figures sit on a light --surface-1 card in both themes. The
# font is the system stack, not Inter: labels are measured in the render
# browser, where Inter is not installed.
THEME_VARIABLES = {
    "background": "#fdfefd",  # --surface-1
    "mainBkg": "#effaf2",  # --accent-bubble
    "primaryColor": "#effaf2",  # --accent-bubble
    "primaryBorderColor": "#005c17",  # --accent
    "primaryTextColor": "#0a0a0a",  # --text
    "secondaryColor": "#f3f4f3",  # --surface-2
    "secondaryBorderColor": "#828282",  # --control-border
    "secondaryTextColor": "#0a0a0a",
    "tertiaryColor": "#e0e1e0",  # --surface-3
    "tertiaryBorderColor": "#828282",
    "tertiaryTextColor": "#0a0a0a",
    "lineColor": "#646464",  # --text-3
    "textColor": "#0a0a0a",
    "noteBkgColor": "#f3f4f3",
    "noteBorderColor": "#828282",
    "noteTextColor": "#323232",  # --text-2
    "fontFamily": 'ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif',
    "fontSize": "14px",
}
CONFIG = {
    "startOnLoad": False,
    "securityLevel": "strict",
    "htmlLabels": False,
    "flowchart": {"htmlLabels": False},
    "theme": "base",
    "themeVariables": THEME_VARIABLES,
    # Keys a source's `%%{init}` directive may not change (Mermaid's own
    # defaults first). An init that re-enabled HTML labels or set themeCSS or
    # a font could put foreignObject, <img> or url(http…) into the SVG.
    "secure": [
        "secure",
        "securityLevel",
        "startOnLoad",
        "maxTextSize",
        "suppressErrorRendering",
        "maxEdges",
        "htmlLabels",
        "flowchart",
        "sequence",
        "er",
        "state",
        "themeCSS",
        "themeVariables",
        "fontFamily",
        "altFontFamily",
        "theme",
        "darkMode",
    ],
}
MAX_FIGURE = 999  # a page holds at most 40 (R12)

_OUT_OPEN = '<textarea id="sb-out">'
_RUNNER = """
;(async () => {
  const out = document.getElementById("sb-out");
  const mark = %(nonce)s;
  try {
    mermaid.initialize(%(config)s);
    const r = await mermaid.render(%(svg_id)s, %(source)s);
    out.textContent = mark + "<" + r.svg + ">" + mark;
  } catch (e) {
    out.textContent = mark + "!" + String((e && e.message) || e).slice(0, 300);
  }
})();
"""

Check = Callable[[str], list[str]]


class Renderer(Protocol):
    async def render(self, kind: str, source: str, n: int) -> str | None:
        """The SVG of figure `n` of a page (`kind` from KINDS; the root's id
        is `fig-<n>`, the sanitiser's rule), or None."""
        ...


def _js(value: object) -> str:
    """A JSON literal safe inside an inline <script>."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def cache_key(kind: str, source: str, n: int) -> str:
    """sha256 of (Mermaid version, kind, source, figure number, render
    config). The number is in the SVG (its ids), so it is in the key."""
    data = json.dumps([MERMAID_VERSION, kind, source, n, CONFIG], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def prepared(kind: str, source: str) -> str | None:
    """The source to render, with the kind's header when it has none; None
    for an unknown kind, a source over MAX_SOURCE, or one with a directive
    (`%%{`: the validator refuses it too, R12; CONFIG's `secure` is the
    third line)."""
    if kind not in KINDS or len(source.encode("utf-8")) > MAX_SOURCE:
        return None
    if "%%{" in source:
        return None
    for line in source.splitlines():
        words = line.split()
        if not words or words[0].startswith("%%"):
            continue
        if words[0] in KINDS[kind]:
            return source
        break
    return f"{kind}\n{source}"


def page(mermaid_js: str, source: str, n: int, nonce: str) -> str:
    """Core's render page: the CSP meta first, Core's textarea, then the one
    inline script (Mermaid, then the runner) the CSP allows by hash."""
    runner = _RUNNER % {
        "nonce": _js(nonce),
        "config": _js(CONFIG),
        "svg_id": _js(f"fig-{n}"),
        "source": _js(source),
    }
    script = mermaid_js.replace("</script", "<\\/script") + runner
    digest = b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
    csp = (
        f"default-src 'none'; script-src 'sha256-{digest}';"
        " style-src 'unsafe-inline'; img-src data:; font-src data:"
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
        f"</head><body>{_OUT_OPEN}</textarea><script>{script}</script>"
        "</body></html>"
    )


def extract(dom: str, nonce: str) -> str | None:
    """The SVG between Core's markers in the dumped DOM, or None."""
    start = dom.find(_OUT_OPEN)
    if start < 0:
        return None
    start += len(_OUT_OPEN)
    end = dom.find("</textarea>", start)
    if end < 0:
        return None
    text = html.unescape(dom[start:end])
    head, tail = nonce + "<", ">" + nonce
    if not (text.startswith(head) and text.endswith(tail)):
        if text.startswith(nonce + "!"):
            # The first line only ("Parse error on line 3:"): the lines after
            # it quote the model's source.
            first = text[len(nonce) + 1 :].splitlines()[:1]
            log.warning(
                "mermaid could not draw the figure: %s", (first or [""])[0][:120]
            )
        return None
    svg = text[len(head) : -len(tail)].strip()
    if svg.count(nonce):
        return None
    return svg


_SVG_SHAPE = re.compile(r"\A<svg[\s>].*</svg>\Z", re.DOTALL)


def _default_check(svg: str) -> list[str]:
    return list(sanitise.check_svg(svg))


def acceptable(svg: str, check: Check) -> list[str]:
    """Why `svg` may not be used (empty: it may)."""
    if len(svg.encode("utf-8")) > MAX_SVG:
        return [f"over {MAX_SVG} bytes"]
    if not _SVG_SHAPE.match(svg) or svg.count("<svg") != 1:
        return ["not exactly one <svg> element"]
    return check(svg)


def vendored_path(dashboard_dir: Path) -> Path:
    return dashboard_dir / "vendor" / f"mermaid-{MERMAID_VERSION}.min.js"


def load_vendored(dashboard_dir: Path) -> str | None:
    """The vendored Mermaid build when its sha256 is MERMAID_SHA256, else
    None and a log line. Blocking."""
    path = vendored_path(dashboard_dir)
    data = mockups.read_stored(path.parent, path.name, MAX_MERMAID_JS)
    if data is None:
        log.warning("no vendored Mermaid at %s (pnpm build writes it)", path)
        return None
    sha = hashlib.sha256(data).hexdigest()
    if sha != MERMAID_SHA256:
        log.warning(
            "refusing %s: sha256 %s is not the pinned %s",
            path,
            sha[:12],
            MERMAID_SHA256[:12],
        )
        return None
    return data.decode("utf-8")


class ChromeMermaid:
    """Renders one figure at a time in the fenced headless browser."""

    def __init__(
        self,
        browser: Path,
        mermaid_js: str,
        *,
        cache_dir: Path | None = None,
        check: Check = _default_check,
        timeout: float = TIMEOUT,
        # Tests only, as ChromeRenderer's: one process inside a Seatbelt sandbox.
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self.browser = browser
        self.mermaid_js = mermaid_js
        self.cache_dir = cache_dir
        self.check = check
        self.timeout = timeout
        self.extra_args = extra_args
        self._one = asyncio.Lock()
        self.last_dir: Path | None = None  # the temp dir of the last render (tests)
        self.starts = 0  # browser starts (tests)

    async def render(self, kind: str, source: str, n: int) -> str | None:
        src = prepared(kind, source)
        if src is None or type(n) is not int or not 1 <= n <= MAX_FIGURE:
            log.warning(
                "mermaid figure %r refused: its kind %r, a directive, or a source"
                " over the cap",
                n,
                kind,
            )
            return None
        key = cache_key(kind, src, n)
        if (svg := await self._cached(key)) is not None:
            return svg
        async with self._one:
            svg = await self._render(src, n)
        if svg is None:
            return None
        if problems := await asyncio.to_thread(acceptable, svg, self.check):
            log.warning("mermaid SVG %s refused: %s", key[:12], "; ".join(problems[:3]))
            return None
        if self.cache_dir is not None:
            try:
                await asyncio.to_thread(self._keep, key, svg)
            except OSError as exc:
                log.warning("could not cache the mermaid SVG %s: %r", key[:12], exc)
        return svg

    async def _cached(self, key: str) -> str | None:
        if self.cache_dir is None:
            return None
        data = await asyncio.to_thread(
            mockups.read_stored, self.cache_dir, f"{key}.svg", MAX_SVG
        )
        if data is None:
            return None
        try:
            svg = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if await asyncio.to_thread(acceptable, svg, self.check):
            return None  # a corrupt or changed entry: drawn again
        return svg

    def _keep(self, key: str, svg: str) -> None:
        assert self.cache_dir is not None
        parent = self.cache_dir.parent
        if not os.path.lexists(parent):
            parent.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(FileExistsError):
                os.mkdir(parent, 0o700)
        mockups.keep(self.cache_dir, svg.encode("utf-8"), key, ".svg")

    async def _render(self, source: str, n: int) -> str | None:
        tmp = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="sb-mermaid-"))
        self.last_dir = tmp
        nonce = "sb" + secrets.token_hex(16)
        proc: asyncio.subprocess.Process | None = None
        try:
            await asyncio.to_thread(
                (tmp / "page.html").write_text,
                page(self.mermaid_js, source, n, nonce),
                "utf-8",
            )
            env = {
                "HOME": str(tmp),
                "TMPDIR": str(tmp),
                "PATH": mockup_render._ENV_PATH,
            }
            extra = ("--dump-dom", f"--virtual-time-budget={VIRTUAL_TIME_MS}")
            self.starts += 1
            proc = await asyncio.create_subprocess_exec(
                str(self.browser),
                *mockup_render.flags(tmp, (*extra, *self.extra_args)),
                cwd=tmp,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
            except TimeoutError:
                log.warning(
                    "mermaid render timed out after %.0fs; killed", self.timeout
                )
                return None
            if len(out) > MAX_DOM:
                log.warning("mermaid render dumped over %d bytes", MAX_DOM)
                return None
            # The exit status is not the test: Google Chrome under load can
            # exit 2 after the dump ("Teardown watchdog expired"). The proof
            # is this render's nonce on both sides of one complete SVG.
            svg = extract(out.decode("utf-8", "replace"), nonce) if out else None
            if svg is None:
                # Never stderr: the console can echo the model's source.
                log.warning(
                    "mermaid render gave no SVG between Core's markers (exit %s)",
                    proc.returncode,
                )
            elif proc.returncode != 0:
                log.info("mermaid render exited %s after a full dump", proc.returncode)
            return svg
        except (OSError, ValueError) as exc:
            log.warning("mermaid render could not run %s: %r", self.browser, exc)
            return None
        finally:
            if proc is not None:
                mockup_render._kill(proc.pid)  # the whole group
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        await proc.wait()
            await asyncio.to_thread(shutil.rmtree, tmp, True)


def _doc_pages_dir(settings: "Settings") -> Path:
    # Settings.doc_pages_dir is 087 T1's (the same path); read it when present.
    found = getattr(settings, "doc_pages_dir", None)
    return found if isinstance(found, Path) else settings.db_path.parent / "doc-pages"


def cache_dir(settings: "Settings") -> Path:
    return _doc_pages_dir(settings) / "_svg"


def status(settings: "Settings") -> tuple[Path | None, str | None]:
    """(the browser, the verified Mermaid build) this host would use."""
    browser = mockup_render.find_browser(settings.mockups.browser)
    return browser, load_vendored(settings.dashboard_path)


def for_settings(settings: "Settings") -> Renderer | None:
    """The daemon's figure renderer, or None (no browser, or no verified
    Mermaid build): each figure is then shown as its source."""
    browser, js = status(settings)
    if browser is None or js is None:
        if browser is None:
            log.warning("no Chrome or Chromium: doc-page figures are shown as source")
        return None
    return ChromeMermaid(browser, js, cache_dir=cache_dir(settings))


# end 087 T4
