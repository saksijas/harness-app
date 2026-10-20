# mockups Task 5
"""SVG and HTML mockups as PNG, for Telegram (headless Chrome or Chromium).

The browser is found from `mockups.browser` in the config, else the macOS
app bundles, else `chromium`, `chromium-browser`, `google-chrome` or
`google-chrome-stable` on PATH. None found: Telegram gets the question text
with a "mockups on the dashboard" line instead (`switchboard doctor` warns).

The agent's file is untrusted, so each render is fenced in:
- a fresh 0700 temp dir (`tempfile.mkdtemp`), removed afterwards, holding the
  browser profile, HOME, TMPDIR and the page;
- the page is Switchboard's own: a CSP meta tag first (no script; nothing
  loads but inline styles and data: images and fonts), then the agent's
  HTML in an <iframe sandbox="" srcdoc> (no script again, an opaque origin:
  it cannot navigate the page or reach a file:// URL, as a meta refresh to
  a local file would), or for an SVG an <img> of it as a data: URL (image
  mode: no script, no loads);
- JavaScript is off twice by the page (the sandbox has no allow-scripts,
  and the CSP's script-src is 'none'), not by `--blink-settings=
  scriptEnabled=false`: that switch stops `--screenshot` from writing
  anything (seen with Chromium 153's headless shell; the page fence is
  proven in tests/test_mockup_render_chrome.py);
- the network blocked twice (a dead proxy for every host, loopback
  included, and a resolver that finds no name), no extensions, sync,
  component updates or background networking;
- a minimal environment (HOME, TMPDIR, PATH), Chrome's own sandbox on (never
  `--no-sandbox`), its own process group, killed whole after TIMEOUT;
- the output must be a PNG of at most MAX_PNG bytes, else None.
A render that fails in any way is None and a log line, never an exception.
Results are cached as `<mockups_dir>/<sha256 of the source>.png`.
"""

import asyncio
import contextlib
import hashlib
import html
import logging
import os
import shutil
import signal
import tempfile
from base64 import b64encode
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from switchboard.core import mockups

if TYPE_CHECKING:
    from switchboard.config import Settings

log = logging.getLogger(__name__)

TIMEOUT = 20.0
MAX_PNG = 10 * 1024 * 1024
WIDTH, HEIGHT = 1200, 900
MAC_APPS = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
)
ON_PATH = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
CSP_META = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\';'
    " style-src 'unsafe-inline'; img-src data:; font-src data:\">"
)
_FRAME = (
    '<meta charset="utf-8"><style>'
    "html,body{margin:0;width:100%;height:100%;background:#fff}"
    "img,iframe{display:block;width:100%;height:100%;border:0}"
    "img{object-fit:contain}</style>"
)
SVG_PAGE = _FRAME + '<img alt="" src="data:image/svg+xml;base64,{data}">'
HTML_PAGE = _FRAME + '<iframe sandbox="" title="mockup" srcdoc="{data}"></iframe>'
_ENV_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class Renderer(Protocol):
    async def render(self, kind: str, data: bytes) -> bytes | None:
        """A PNG of the `kind` (svg | html) mockup `data`, or None."""
        ...


def _runnable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_browser(configured: Path | None = None) -> Path | None:
    """The configured browser (None when it is not an executable file), else
    the first one found."""
    if configured is not None:
        return configured if _runnable(configured) else None
    for app in MAC_APPS:
        if _runnable(app):
            return app
    for name in ON_PATH:
        if found := shutil.which(name):
            return Path(found)
    return None


def page(kind: str, data: bytes) -> str:
    """Switchboard's page for a mockup: the CSP meta tag first."""
    if kind == "svg":
        return CSP_META + SVG_PAGE.replace("{data}", b64encode(data).decode())
    source = html.escape(data.decode("utf-8", "replace"), quote=True)
    return CSP_META + HTML_PAGE.replace("{data}", source)


def flags(tmp: Path, extra: tuple[str, ...] = ()) -> list[str]:
    return [
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        # never the login Keychain: no "Chrome Safe Storage" prompt per render
        "--use-mock-keychain",
        "--password-store=basic",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-breakpad",
        "--mute-audio",
        "--hide-scrollbars",
        "--proxy-server=http://127.0.0.1:9",
        "--proxy-bypass-list=<-loopback>",
        "--host-resolver-rules=MAP * ~NOTFOUND",
        f"--user-data-dir={tmp / 'profile'}",
        f"--window-size={WIDTH},{HEIGHT}",
        f"--screenshot={tmp / 'out.png'}",
        *extra,
        (tmp / "page.html").as_uri(),
    ]


def _kill(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


class ChromeRenderer:
    """Renders one mockup at a time in a fenced headless browser."""

    def __init__(
        self,
        browser: Path,
        *,
        cache_dir: Path | None = None,
        timeout: float = TIMEOUT,
        # Tests only: an agent's macOS Seatbelt profile refuses the Mach
        # port Chromium's child processes check in with (one process then).
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self.browser = browser
        self.cache_dir = cache_dir
        self.timeout = timeout
        self.extra_args = extra_args
        self._one = asyncio.Lock()
        self.last_dir: Path | None = None  # the temp dir of the last render (tests)

    async def render(self, kind: str, data: bytes) -> bytes | None:
        if kind not in ("svg", "html"):
            return None
        sha = hashlib.sha256(data).hexdigest()
        if self.cache_dir is not None:
            cached = await asyncio.to_thread(
                mockups.read_stored, self.cache_dir, f"{sha}.png", MAX_PNG
            )
            if cached is not None and cached.startswith(mockups.PNG_MAGIC):
                return cached
        async with self._one:
            png = await self._render(kind, data)
        if png is not None and self.cache_dir is not None:
            try:
                await asyncio.to_thread(mockups.keep, self.cache_dir, png, sha, ".png")
            except OSError as exc:
                log.warning("could not cache the render of %s: %r", sha[:12], exc)
        return png

    async def _render(self, kind: str, data: bytes) -> bytes | None:
        tmp = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="sb-render-"))
        self.last_dir = tmp
        proc: asyncio.subprocess.Process | None = None
        try:
            await asyncio.to_thread(
                (tmp / "page.html").write_text, page(kind, data), "utf-8"
            )
            env = {"HOME": str(tmp), "TMPDIR": str(tmp), "PATH": _ENV_PATH}
            proc = await asyncio.create_subprocess_exec(
                str(self.browser),
                *flags(tmp, self.extra_args),
                cwd=tmp,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), self.timeout)
            except TimeoutError:
                log.warning("mockup render timed out after %.0fs; killed", self.timeout)
                return None
            out = tmp / "out.png"
            if proc.returncode != 0 or not out.is_file():
                tail = (err or b"")[-400:].decode("utf-8", "replace")
                log.warning("mockup render failed (exit %s): %s", proc.returncode, tail)
                return None
            png = await asyncio.to_thread(mockups.read_stored, tmp, "out.png", MAX_PNG)
            if (
                png is None
                or len(png) > MAX_PNG
                or not png.startswith(mockups.PNG_MAGIC)
            ):
                log.warning("mockup render gave no PNG of at most %d bytes", MAX_PNG)
                return None
            return png
        except (OSError, ValueError) as exc:
            log.warning("mockup render could not run %s: %r", self.browser, exc)
            return None
        finally:
            if proc is not None:
                _kill(proc.pid)  # the whole group: no helper outlives the render
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        await proc.wait()
            await asyncio.to_thread(shutil.rmtree, tmp, True)


def for_settings(settings: "Settings") -> Renderer | None:
    """The daemon's renderer: ChromeRenderer when a browser is found."""
    browser = find_browser(settings.mockups.browser)
    if browser is None:
        if settings.mockups.browser is not None:
            log.warning(
                "mockups.browser %s is not an executable file: Telegram gets"
                " links to the dashboard instead of SVG and HTML mockups",
                settings.mockups.browser,
            )
        return None
    return ChromeRenderer(browser, cache_dir=settings.mockups_dir)


# end mockups Task 5
