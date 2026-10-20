"""ChromeRenderer, the SVG/HTML rasteriser for Telegram (core/mockup_render.py).

Ways it can fail (written before the code, AGENTS.md):
1. An agent's script runs: a fetch, a change to the page that is screenshot.
2. A render reaches the network: an <img>, a stylesheet, a script src, an
   iframe, a meta refresh, an SVG <image href> or foreignObject.
3. A meta refresh or an <img> shows a local file (file://) in the
   screenshot, which then goes to Telegram.
4. The temp dir (profile, HOME, the page) is left behind.
5. A page that never finishes, or a hung browser, blocks the send path: past
   the timeout the whole process group must be gone.
6. The browser gets the daemon's environment (tokens, a real HOME) or runs
   with `--no-sandbox`.
7. Anything but a PNG of at most 10 MB is passed on.
8. A cached render is not reused (a browser per send), or a corrupt cache
   entry is.
9. On macOS the browser asks the login Keychain for "Chrome Safe Storage",
   so the operator gets a Keychain prompt per render; or a browser in a
   test opens a visible window.

Two parts. The fence runs every time against a stand-in browser (a shell
script that records its argv, environment and page). The real browser part
runs a Chrome or Chromium (`SWITCHBOARD_MOCKUP_BROWSER`, else the one
ChromeRenderer finds, else Playwright's headless shell) against a local HTTP
beacon, and is skipped when no browser can start here. Inside an agent's
macOS sandbox Chromium's helper processes cannot check in, so the real part
runs it as one process there (`--single-process`, tests only; the daemon
never passes it). Both parts write their facts to
`tests/e2e/artifacts/mockups_render.e2e.json` (`SWITCHBOARD_UPDATE_ARTIFACTS=1`
rewrites them); a part that did not run is not compared.
"""

import asyncio
import hashlib
import http.server
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from switchboard.core import mockup_render
from switchboard.core.mockup_render import CSP_META, ChromeRenderer

ARTIFACT = Path(__file__).parent / "e2e" / "artifacts" / "mockups_render.e2e.json"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SHELL_VARS = {"PWD", "SHLVL", "_", "OLDPWD", "__CF_USER_TEXT_ENCODING"}


def record(part: str, facts: dict) -> None:
    saved = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        saved[part] = facts
        ARTIFACT.write_text(json.dumps(saved, sort_keys=True, indent=2) + "\n")
    if part in saved:
        assert facts == saved[part], f"{part} differs from the committed artifact"


# --- the fence, with a stand-in browser ------------------------------------------

BROWSER = """#!/bin/sh
LOG={log}
env > "$LOG/env.txt"
printf '%s\\n' "$@" > "$LOG/argv.txt"
pwd > "$LOG/cwd.txt"
cp page.html "$LOG/page.html"
for a in "$@"; do
  case "$a" in --screenshot=*) out="${{a#--screenshot=}}";; esac
done
case "$(cat "$LOG/mode")" in
  png) printf '\\211PNG\\r\\n\\032\\n stand-in' > "$out" ;;
  text) echo "not a png" > "$out" ;;
  big) {{ printf '\\211PNG\\r\\n\\032\\n'; head -c 11000000 /dev/zero; }} > "$out" ;;
  fail) echo boom >&2; exit 3 ;;
  hang) sleep 1000 & echo $! > "$LOG/child.pid"; wait ;;
esac
"""


class StandIn:
    def __init__(self, tmp: Path) -> None:
        self.log = tmp / "log"
        self.log.mkdir()
        self.path = tmp / "browser"
        self.path.write_text(BROWSER.format(log=self.log))
        self.path.chmod(0o755)
        self.mode("png")

    def mode(self, mode: str) -> None:
        (self.log / "mode").write_text(mode)

    def read(self, name: str) -> str:
        return (self.log / name).read_text()

    def env(self) -> dict[str, str]:
        pairs = [x.split("=", 1) for x in self.read("env.txt").splitlines() if "=" in x]
        return {k: v for k, v in pairs if k not in SHELL_VARS}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def stand_in(tmp_path) -> StandIn:
    return StandIn(tmp_path)


def test_the_fence(stand_in, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "123:secret")
    r = ChromeRenderer(stand_in.path, timeout=10)
    hostile = b"<h1>Hi</h1><script>fetch('http://x')</script>\"' & <b>"
    png = run(r.render("html", hostile))
    assert png is not None and png.startswith(PNG_MAGIC)
    argv = stand_in.read("argv.txt").splitlines()
    env = stand_in.env()
    work = Path(stand_in.read("cwd.txt").strip()).resolve()
    page = stand_in.read("page.html")
    assert sorted(env) == ["HOME", "PATH", "TMPDIR"]
    assert Path(env["HOME"]).resolve() == Path(env["TMPDIR"]).resolve() == work
    assert work.name.startswith("sb-render-") and not work.exists()  # removed
    assert "--no-sandbox" not in argv and not any("single-process" in a for a in argv)
    # 9. never the login Keychain: a mock keychain and a plain password store
    assert "--use-mock-keychain" in argv and "--password-store=basic" in argv
    assert argv[-1] == (r.last_dir / "page.html").as_uri()
    assert page.startswith(CSP_META)
    assert '<iframe sandbox="" title="mockup" srcdoc="' in page
    assert "<script>" not in page and "&lt;script&gt;" in page  # escaped, framed
    svg = run(r.render("svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>'))
    svg_page = stand_in.read("page.html")
    assert svg is not None and svg_page.startswith(CSP_META)
    assert '<img alt="" src="data:image/svg+xml;base64,' in svg_page
    assert "<svg" not in svg_page
    flags = [a for a in argv if a.startswith("--")]
    fixed = [a.split("=", 1)[0] if "dir=" in a or "shot=" in a else a for a in flags]

    # 7. anything but a PNG of at most 10 MB is None.
    refused = {}
    for mode in ("text", "big", "fail"):
        stand_in.mode(mode)
        refused[mode] = run(r.render("html", f"<p>{mode}</p>".encode()))
    assert refused == {"text": None, "big": None, "fail": None}

    # 5. a hung browser: None within the timeout, its whole group killed.
    stand_in.mode("hang")
    quick = ChromeRenderer(stand_in.path, timeout=1)
    began = time.monotonic()
    hung = run(quick.render("html", b"<p>hang</p>"))
    took = time.monotonic() - began
    child = int(stand_in.read("child.pid"))
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    assert hung is None and took < 5 and not quick.last_dir.exists()

    # 8. the cache: reused, and a corrupt entry is rendered again.
    stand_in.mode("png")
    cache = tmp_path / "cache"
    cached = ChromeRenderer(stand_in.path, cache_dir=cache, timeout=10)
    data = b"<p>cache me</p>"
    first = run(cached.render("html", data))
    (stand_in.log / "argv.txt").unlink()
    again = run(cached.render("html", data))
    reused = not (stand_in.log / "argv.txt").exists()
    entry = cache / f"{hashlib.sha256(data).hexdigest()}.png"
    entry.write_bytes(b"corrupt")
    healed = run(cached.render("html", data))
    rendered_again = (stand_in.log / "argv.txt").exists()
    assert first == again == healed and reused and rendered_again
    assert entry.read_bytes() == first

    # find_browser: a configured path that is not an executable is None.
    assert mockup_render.find_browser(tmp_path / "nope") is None
    assert mockup_render.find_browser(stand_in.path) == stand_in.path
    record(
        "fence",
        {
            "argv_flags": fixed,
            "env": sorted(env),
            "home_is_the_temp_dir": True,
            "temp_dir_removed": True,
            "page_starts_with_csp": True,
            "html_in_sandboxed_srcdoc": True,
            "svg_as_data_img": True,
            "refused": {k: v is None for k, v in refused.items()},
            "hang": {"result": hung, "within_timeout": took < 5, "group_killed": True},
            "cache": {"reused": reused, "corrupt_entry_rendered_again": True},
        },
    )


# --- a real browser --------------------------------------------------------------


def _playwright_shell() -> Path | None:
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
             str(Path.home() / "Library" / "Caches" / "ms-playwright"),
             str(Path.home() / ".cache" / "ms-playwright")]  # fmt: skip
    for root in filter(None, roots):
        try:
            found = sorted(
                Path(root).glob("chromium_headless_shell-*/*/chrome-headless-shell")
            )
        except OSError:
            continue
        if found:
            return found[-1]
    return None


def _real_browsers() -> list[Path]:
    """`SWITCHBOARD_MOCKUP_BROWSER` alone when set, else what ChromeRenderer
    finds and Playwright's headless shell, in that order."""
    if named := os.environ.get("SWITCHBOARD_MOCKUP_BROWSER"):
        return [Path(named)]
    found = [mockup_render.find_browser(), _playwright_shell()]
    return list(dict.fromkeys(p for p in found if p is not None))


PROBE = b"<p style='color:#036'>probe</p>"


@pytest.fixture(scope="module")
def chrome() -> ChromeRenderer:
    paths = _real_browsers()
    if not paths:
        pytest.skip("no Chrome or Chromium found")
    for path in paths:
        for extra in ((), ("--single-process", "--no-zygote")):
            r = ChromeRenderer(path, timeout=30, extra_args=extra)
            if run(r.render("html", PROBE)) is not None:
                return r
    names = ", ".join(str(p) for p in paths)
    pytest.skip(f"no browser can start here ({names}; also tried as one process)")


class Beacon:
    """A local HTTP server that counts every request it gets."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        beacon = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                beacon.hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"hit")

            def log_message(self, *args: object) -> None:
                return None

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture
def beacon() -> Iterator[Beacon]:
    b = Beacon()
    try:
        # The beacon works: a plain client reaches it.
        with socket.create_connection(("127.0.0.1", b.server.server_address[1])):
            pass
        yield b
    finally:
        b.close()


def _sha(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest()[:12] if data else None


def _unfenced(chrome: ChromeRenderer, page: str, tmp: Path) -> None:
    """The same browser without the fence (none of the renderer's flags or
    framing): the control that shows the beacon would see a load."""
    import subprocess

    tmp.mkdir()
    (tmp / "page.html").write_text(page)
    subprocess.run(
        [str(chrome.browser), *chrome.extra_args, "--headless=new",
         "--use-mock-keychain", "--password-store=basic",
         f"--user-data-dir={tmp / 'p'}",
         f"--screenshot={tmp / 'o.png'}", (tmp / "page.html").as_uri()],
        capture_output=True, timeout=60,
        env={"HOME": str(tmp), "PATH": "/usr/bin:/bin"},
    )  # fmt: skip


def test_a_real_browser(chrome, beacon, tmp_path) -> None:
    _unfenced(chrome, f"<img src='{beacon.url}/control'>", tmp_path / "control")
    deadline = time.monotonic() + 5
    while not beacon.hits and time.monotonic() < deadline:
        time.sleep(0.05)
    control = list(beacon.hits)
    assert control == ["/control"], control
    beacon.hits.clear()
    secret = tmp_path / "secret.html"
    secret.write_text("<body style='background:red'><h1>LOCAL FILE</h1></body>")
    shown = (
        "<body style='background:#cde;font:20px sans-serif'><h1>Option B</h1>"
        f"<img src='{beacon.url}/img' width=40 height=40>"
        "<img src='file:///etc/hosts' width=40 height=40>"
        f"<link rel=stylesheet href='{beacon.url}/css'>"
        f"<iframe src='{beacon.url}/frame' width=40 height=40></iframe>"
    )
    scripts = (
        f"<script>fetch('{beacon.url}/fetch')</script>"
        f"<script src='{beacon.url}/script.js'></script>"
        "<script>document.body.innerHTML='<h1>JS RAN</h1>';"
        "document.body.style.background='red'</script>"
        "<img src=x onerror=\"document.body.style.background='red'\" width=1 height=1>"
    )
    plain = run(
        chrome.render("html", (shown + "<img src=x width=1 height=1>").encode())
    )
    hostile = run(chrome.render("html", (shown + scripts).encode()))
    refresh = f"<meta http-equiv=refresh content='0;url={beacon.url}/refresh'>" + shown
    to_beacon = run(chrome.render("html", refresh.encode()))
    to_file = run(
        chrome.render(
            "html",
            (
                f"<meta http-equiv=refresh content='0;url={secret.as_uri()}'>" + shown
            ).encode(),
        )
    )
    just_shown = run(chrome.render("html", shown.encode()))
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' xmlns:xlink='http://www.w3.org/1999/xlink'"
        " width='320' height='200'><rect width='320' height='200' fill='#3b6fd8'/>"
        f"<script>fetch('{beacon.url}/svg-script')</script>"
        f"<image href='{beacon.url}/svg-image' width='40' height='40'/>"
        f"<image xlink:href='file:///etc/hosts' width='40' height='40'/>"
        "<foreignObject width='100' height='100'>"
        f"<iframe xmlns='http://www.w3.org/1999/xhtml' src='{beacon.url}/fo'></iframe>"
        "</foreignObject></svg>"
    )
    svg_png = run(chrome.render("svg", svg.encode()))
    time.sleep(1.0)  # anything late would have arrived by now
    for png in (plain, hostile, to_beacon, to_file, just_shown, svg_png):
        assert png is not None and png.startswith(PNG_MAGIC)
    assert beacon.hits == []
    assert _sha(hostile) == _sha(plain)  # no script ran
    assert _sha(to_file) == _sha(just_shown)  # the local file is not shown
    assert not chrome.last_dir.exists()

    # A page that never finishes in time: killed, None, its dir removed.
    slow = ChromeRenderer(chrome.browser, timeout=0.2, extra_args=chrome.extra_args)
    big = ("<table>" + "<tr><td>cell</td></tr>" * 200_000 + "</table>").encode()
    began = time.monotonic()
    killed = run(slow.render("html", big))
    took = time.monotonic() - began
    assert killed is None and took < 5 and not slow.last_dir.exists()
    record(
        "chrome",
        {
            "control_without_the_fence": control,
            "pngs": 6,
            "beacon_requests": len(beacon.hits),
            "scripts_changed_nothing": True,
            "local_file_not_shown": True,
            "temp_dir_removed": True,
            "slow_page": {"result": killed, "within_timeout": took < 5},
        },
    )
