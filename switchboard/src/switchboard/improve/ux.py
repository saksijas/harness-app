"""The UX reviewer (P5a Task 6, decision I8): would a person who is not an
engineer understand the dashboard?

Code does the looking: it seeds a demo world, starts a throwaway daemon on it,
screenshots the configured pages at phone and desktop size and runs axe. Each
serious or critical axe violation is its own `ui` finding, made without a
model. A model then makes one tool-less call with the screenshots, the axe
summary and `prompts/ux-v1.md`; its answer becomes findings of kind `ui` or
`copy`. The model step runs only in the spare-quota window and under the
weekly cap (it is skipped, and says so, otherwise); the code-made findings
never wait for it.

The browser is driven by `web-ui/scripts/ux-capture.mjs` (Node Playwright,
already the project's browser tool, plus `@axe-core/playwright`); Python
Playwright is not a dependency. No browser, Node or dashboard build: the whole
run is `skipped: no browser` and makes no model call.

Finding text from the model is plain text (control characters stripped, cut);
`detail_md` of a `ux` finding is therefore plain text, and the Improve page
(Task 8) must render it as text, never as Markdown or HTML.

The result of the last run is kept in kv `improve.ux.last` (`LAST_KEY`).
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import socket
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from switchboard.config import ImproveSettings
from switchboard.core import account_state
from switchboard.core.service import Core
from switchboard.improve import store
from switchboard.jobs.spare_quota import delivery_waiting, window_open
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

LAST_KEY = "improve.ux.last"
SIZES = ("phone", "desktop")  # 390x844 and 1280x800, named in ux-capture.mjs
SEVERE = ("serious", "critical")
PROMPT = Path(__file__).parent / "prompts" / "ux-v1.md"
WEB_UI = Path(__file__).resolve().parents[3] / "web-ui"
MAX_FINDINGS = 10
TITLE_MAX, SUMMARY_MAX, DETAIL_MAX = 80, 200, 1000
PAGE_RE = re.compile(r"^/[A-Za-z0-9_\-/{}.]{0,100}$")


class Unavailable(Exception):
    """The browser side cannot run (`str(exc)` is the reason shown)."""


@dataclass
class Shot:
    route: str
    size: str
    path: Path


@dataclass
class Violation:
    route: str
    size: str
    rule: str
    impact: str
    help: str
    nodes: int


@dataclass
class Capture:
    shots: list[Shot] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)


@dataclass
class UxAnswer:
    text: str
    usd: float = 0.0


class UxJudge(Protocol):
    """The tool-less model call with images. The real client is wired by
    Task 4 / 9 on `sb/core/model_call.py`; this module builds no SDK call."""

    def account(self) -> str | None: ...

    async def judge(
        self, prompt: str, *, images: Sequence[Path], model: str
    ) -> UxAnswer: ...


class Capturer(Protocol):
    async def capture(
        self, routes: list[str], sizes: list[str], out_dir: Path
    ) -> Capture: ...


# --- the real browser side ----------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _run(*argv: str, timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=str(WEB_UI),
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timed out"
    return proc.returncode or 0, out.decode(errors="replace")


class NodeCapturer:
    """A throwaway daemon on the demo world (`improve.demo`, 127.0.0.1 on a
    free port, a temp state dir) and the Node capture script against it."""

    def __init__(self, *, timeout_s: float = 300) -> None:
        self.timeout_s = timeout_s

    async def capture(
        self, routes: list[str], sizes: list[str], out_dir: Path
    ) -> Capture:
        node = shutil.which("node")
        script = WEB_UI / "scripts" / "ux-capture.mjs"
        if node is None or not (WEB_UI / "node_modules" / "@playwright").is_dir():
            raise Unavailable("no browser")
        if not (WEB_UI / "dist" / "index.html").is_file():
            raise Unavailable("no browser: the dashboard is not built")
        state = Path(tempfile.mkdtemp(prefix="sb-ux-"))
        port = _free_port()
        daemon = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "switchboard.improve.demo",
            "--state", str(state), "--port", str(port),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        try:
            await _wait_listening(port, daemon)
            seeded = json.loads((state / "demo.json").read_text())
            real = [r.replace("{task}", seeded["task"]) for r in routes]
            code, out = await _run(
                node, str(script), "--base", f"http://127.0.0.1:{port}/app",
                "--out", str(out_dir), "--routes", json.dumps(real),
                timeout=self.timeout_s,
            )  # fmt: skip
        finally:
            with contextlib.suppress(ProcessLookupError):
                daemon.terminate()
            try:
                await asyncio.wait_for(daemon.wait(), 10)
            except TimeoutError:
                daemon.kill()
                await daemon.wait()
            shutil.rmtree(state, ignore_errors=True)
        if code == 3:
            raise Unavailable("no browser")
        if code != 0:
            log.warning("ux capture failed (exit %s): %s", code, out.strip()[-500:])
            raise Unavailable("capture failed")
        return read_result(out_dir, real, routes)


def read_result(out_dir: Path, real: list[str], routes: list[str]) -> Capture:
    """The capture script's `result.json` as a Capture; anything malformed, a
    route the script was not given or a missing screenshot is
    `Unavailable("capture failed: bad result")`."""
    try:
        data = json.loads((out_dir / "result.json").read_text())
        back = dict(zip(real, routes, strict=True))
        shots = [
            Shot(back[s["route"]], str(s["size"]), out_dir / s["file"])
            for s in data["shots"]
        ]
        violations = [
            Violation(back[v["route"]], str(v["size"]), str(v["id"]),
                      str(v["impact"]), str(v["help"]), int(v["nodes"]))
            for v in data["axe"]
        ]  # fmt: skip
        if not all(s.path.is_file() for s in shots):
            raise ValueError("a screenshot is missing")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        log.warning("ux capture result unusable: %r", exc)
        raise Unavailable("capture failed: bad result") from exc
    return Capture(shots=shots, violations=violations)


async def _wait_listening(port: int, daemon: Any) -> None:
    for _ in range(150):
        if daemon.returncode is not None:
            raise Unavailable("the demo daemon did not start")
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.2)
            continue
        writer.close()
        return
    raise Unavailable("the demo daemon did not start in time")


# --- the run --------------------------------------------------------------------


def _cut(text: Any, limit: int) -> str:
    """Plain text: control characters become spaces, then cut."""
    flat = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(text))).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _axe_findings(core: Core, capture: Capture, now: datetime) -> int:
    grouped: dict[tuple[str, str], list[Violation]] = {}
    for v in capture.violations:
        if v.impact in SEVERE:
            grouped.setdefault((v.route, v.rule), []).append(v)
    made = 0
    for (route, rule), vs in grouped.items():
        sizes = list(dict.fromkeys(v.size for v in vs))
        first = vs[0]
        title = _cut(f"{first.help} ({route})", TITLE_MAX)
        summary = _cut(
            f"{first.impact.capitalize()} accessibility problem on {route} at "
            f"{' and '.join(sizes)} size: {sum(v.nodes for v in vs)} places.",
            SUMMARY_MAX,
        )
        with core.tx():
            _, created = store.upsert_finding_tx(
                core.conn, source="ux", kind="ui",
                fingerprint=f"ux:axe:{route}:{rule}", title=title, summary=summary,
                detail_md=f"axe rule `{rule}` ({first.impact}) on `{route}`: "
                f"{_cut(first.help, 200)}.",
                evidence={"rule": rule, "route": route, "sizes": sizes,
                          "nodes": sum(v.nodes for v in vs), "impact": first.impact},
                now=now,
            )  # fmt: skip
        made += created
    return made


def _spare_reason(
    core: Core, settings: ImproveSettings, judge: UxJudge, now: datetime, est: float
) -> str | None:
    """Why the model step may not run now, or None when it may."""
    alias = judge.account()
    if alias is None:
        return "no account"
    weekly = next(
        (w for w in account_state.get_state(core, alias).usage if w.kind == "weekly"),
        None,
    )
    age = account_state.window_age(core, alias, "weekly", now)
    if weekly is None or not window_open(
        now, weekly.resets_at, weekly.used_percent, age
    ):
        return "no spare quota"
    if delivery_waiting(core):
        return "delivery waiting"
    spent = store.week_spend(core.conn, store.week_of(now))
    if spent + est > settings.max_usd_per_week:
        return "weekly cap"
    return None


def _estimate_usd(prompt: str, images: int) -> float:
    """A rough cost of one call, for the cap check and for a call that comes
    back without usage: ~4 characters a token at $3 per million in, about
    1,600 tokens an image, 2,000 tokens out at $15 per million."""
    return (len(prompt) / 4 + images * 1600) * 3e-6 + 2000 * 15e-6


def _prompt(capture: Capture) -> str:
    severe = [v for v in capture.violations if v.impact in SEVERE]
    axe = (
        "\n".join(f"{v.route} ({v.size}): {v.rule}: {v.help}" for v in severe) or "none"
    )
    shots = "\n".join(
        f"{i + 1}. {s.route} at {s.size} size" for i, s in enumerate(capture.shots)
    )
    return f"{PROMPT.read_text()}\n{fence('screenshots', shots)}\n{fence('axe', axe)}\n"


def _parse(text: str, routes: list[str]) -> list[dict[str, str]]:
    """Findings of kind `ui` or `copy` out of the model's answer; anything else
    (another kind, a non-object, bad JSON) is dropped."""
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start : end + 1])
        items = data["findings"]
    except (ValueError, KeyError, TypeError):
        return []
    out: list[dict[str, str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in ("ui", "copy"):
            continue
        title = _cut(item.get("title", ""), TITLE_MAX)
        if not title:
            continue
        page = str(item.get("page", ""))
        out.append({
            "kind": item["kind"], "title": title,
            "page": page if PAGE_RE.fullmatch(page) else "",
            "summary": _cut(item.get("summary", ""), SUMMARY_MAX),
            "detail": _cut(item.get("detail", ""), DETAIL_MAX),
        })  # fmt: skip
        if len(out) == MAX_FINDINGS:
            break
    return out


async def run_ux(
    core: Core,
    settings: ImproveSettings,
    *,
    now: datetime,
    judge: UxJudge,
    capturer: Capturer | None = None,
) -> int:
    """One review; returns how many new findings it filed."""
    capturer = capturer or NodeCapturer()
    routes = list(settings.ux_routes)
    with tempfile.TemporaryDirectory(prefix="sb-ux-shots-") as tmp:
        try:
            capture = await capturer.capture(routes, list(SIZES), Path(tmp))
        except Unavailable as exc:
            reason = f"skipped: {exc}"
            core.set_kv(LAST_KEY, reason)
            log.info("ux review %s", reason)
            return 0
        made = _axe_findings(core, capture, now)
        prompt = _prompt(capture)
        est = _estimate_usd(prompt, len(capture.shots))
        skip = _spare_reason(core, settings, judge, now, est)
        if skip is None and not capture.shots:
            skip = "no screenshots"
        if skip is not None:
            core.set_kv(LAST_KEY, f"ok: {made} findings; model skipped: {skip}")
            return made
        try:
            answer = await judge.judge(
                prompt, images=[s.path for s in capture.shots],
                model=settings.ux_model,
            )  # fmt: skip
        except Exception as exc:  # the code-made findings stand
            log.warning("ux judge failed: %s", type(exc).__name__)
            with core.tx():  # the call may have been billed
                store.record_spend_tx(
                    core.conn, source="ux", model=settings.ux_model, usd=est, now=now
                )
            core.set_kv(
                LAST_KEY, f"ok: {made} findings; model failed: {type(exc).__name__}"
            )
            return made
    with core.tx():
        store.record_spend_tx(
            core.conn,
            source="ux",
            model=settings.ux_model,
            usd=answer.usd if answer.usd > 0 else est,
            now=now,
        )
    for item in _parse(answer.text, routes):
        fp = hashlib.sha256(
            f"ux:{item['kind']}:{item['page']}:{item['title'].lower()}".encode()
        ).hexdigest()[:16]
        with core.tx():
            _, created = store.upsert_finding_tx(
                core.conn, source="ux", kind=item["kind"], fingerprint=f"ux:{fp}",
                title=item["title"], summary=item["summary"],
                detail_md=(f"Page: {item['page']}\n\n" if item["page"] else "")
                + item["detail"],
                evidence={"page": item["page"], "by": "model"}, now=now,
            )  # fmt: skip
        made += created
    core.set_kv(LAST_KEY, f"ok: {made} findings")
    return made
