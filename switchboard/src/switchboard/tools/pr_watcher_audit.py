"""One-off audit of local agent history for hand-written PR polling loops
(P2 Task 10, follow-up 017 item 5).

Reads Claude Code (`~/.claude/projects`) and Codex (`~/.codex/sessions`)
`.jsonl` transcripts only, never a credentials file, and needs neither the
daemon nor the state dir. A session is a **watcher** when its shell calls run
a `gh` PR read (`pr checks`, `pr view`, `run watch`, `run view`,
`api .../pulls/...`) inside a loop (`while`, `until`, `for`, `watch `,
`sleep`) or at least 3 times within 30 minutes. Each watcher is checked
against the 017 flaw table (`FLAWS`). Cost is the input-side list price of the
assistant turns from the first to the last watcher call, using
`cache_ttl`'s price table (a share of a usage limit, not a bill).

The report holds counts, 8-character session id prefixes and flaw labels.
Command text never enters it, and `redact` drops tokens and `$HOME`.
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.tools.cache_ttl import (
    DEFAULT_MODEL,
    WRITE_1H,
    WRITE_5M,
    _call_cost,
    _stamp,
)

DEFAULT_DAYS = 84
BURST_CALLS = 3
BURST_WINDOW = timedelta(minutes=30)

FLAWS: dict[str, str] = {
    "hides_errors": "hides errors (`2>/dev/null`, `|| true`, `|| echo`)",
    "first_page_only": "reads a comments endpoint without `--paginate`",
    "checks_only": "reads checks but never comments",
    "comments_only": "reads comments but never checks",
    "since_window": "uses a `since=` / `--since` window",
    "no_stop_on_merge": "never looks at state, MERGED or CLOSED",
    "stops_early": "exits on the first all-green read and never re-reads",
    "misses_inline_comments": "reads issue comments but not pull review comments",
}

_GH_READ = re.compile(
    r"\bgh\s+(?:pr\s+(?:checks|view)\b|run\s+(?:watch|view)\b|api\b[^\n]*/pulls/)"
)
_GH_POLL = re.compile(r"\bgh\s+api\b[^\n]*(?:/comments\b|/reviews\b|check-runs)")
_LOOP = re.compile(r"\b(?:while|until|for)\b|\bwatch\s|\bsleep\b")
_HIDES = re.compile(r"2>\s*/dev/null|\|\|\s*true\b|\|\|\s*echo\b")
_COMMENTS = re.compile(r"/comments\b|/reviews\b|--comments\b")
_CHECKS = re.compile(
    r"\bpr\s+checks\b|\brun\s+(?:watch|view)\b|check-runs|statusCheckRollup"
)
_SINCE = re.compile(r"\bsince=|--since\b")
_STATE = re.compile(r"state|MERGED|CLOSED", re.I)
_GREEN = re.compile(r"\b(?:success|pass(?:ed)?|green|completed)\b", re.I)
_STOP = re.compile(r"\b(?:break|exit)\b|\buntil\b")
_ISSUE_COMMENTS = re.compile(r"issues/\S*/comments")
_PULL_COMMENTS = re.compile(r"pulls/\S*/comments")
_TOKEN = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")

Prices = Callable[[str, int], tuple[float, float]]


@dataclass
class Watcher:
    session: str  # 8-character id prefix
    calls: int
    flaws: list[str]
    usd: float


@dataclass
class AuditReport:
    sessions: int = 0
    watchers: list[Watcher] = field(default_factory=list)
    flaw_counts: dict[str, int] = field(default_factory=dict)
    usd: float = 0.0


@dataclass
class _Session:
    sid: str
    commands: list[tuple[datetime, str]] = field(default_factory=list)
    turns: list[tuple[datetime, str, dict[str, Any]]] = field(default_factory=list)


def redact(text: str) -> str:
    text = _TOKEN.sub("[redacted]", text)
    home = str(Path.home())
    return text.replace(home, "[redacted]") if len(home) > 1 else text


# P5a Task 3: public for the Miner; `_commands_of` stays as an alias.
def commands_of(rec: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """(call id, command) of each shell call in one record."""
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if rec.get("type") == "assistant" and isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                cmd = (block.get("input") or {}).get("command")
                if block.get("name") == "Bash" and isinstance(cmd, str):
                    yield str(block.get("id")), cmd
        return
    payload = rec.get("payload")  # Codex: response_item / function_call
    if isinstance(payload, dict) and payload.get("type") == "function_call":
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except ValueError:
            return
        cmd = args.get("command") if isinstance(args, dict) else None
        if isinstance(cmd, list):
            cmd = " ".join(str(c) for c in cmd)
        if isinstance(cmd, str):
            yield str(payload.get("call_id")), cmd


_commands_of = commands_of
# end P5a Task 3


def _read_session(path: Path, since: datetime) -> _Session:
    sid = path.stem[-36:] if len(path.stem) > 36 else path.stem
    out = _Session(sid)
    seen_msgs: set[str] = set()
    seen_calls: set[str] = set()
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            payload = rec.get("payload")
            if rec.get("type") == "session_meta" and isinstance(payload, dict):
                out.sid = str(payload.get("id") or out.sid)
            at = _stamp(rec.get("timestamp"))
            if at is None or at < since:
                continue
            for call_id, cmd in _commands_of(rec):
                if call_id not in seen_calls:
                    seen_calls.add(call_id)
                    out.commands.append((at, cmd))
            msg = rec.get("message")
            if rec.get("type") != "assistant" or not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            mid = msg.get("id")
            if not isinstance(usage, dict) or (
                isinstance(mid, str) and mid in seen_msgs
            ):
                continue
            if isinstance(mid, str):
                seen_msgs.add(mid)
            out.turns.append((at, str(msg.get("model") or DEFAULT_MODEL), usage))
    return out


def _poll_calls(session: _Session) -> list[tuple[datetime, str]]:
    """Every PR read of the session; only `_GH_READ` ones can make it a watcher."""
    return [
        (at, c)
        for at, c in session.commands
        if _GH_READ.search(c) or _GH_POLL.search(c)
    ]


def is_watcher(calls: list[tuple[datetime, str]]) -> bool:
    if any(_LOOP.search(c) for _, c in calls):  # calls: the `_GH_READ` ones
        return True
    times = sorted(at for at, _ in calls)
    return any(
        times[i + BURST_CALLS - 1] - times[i] <= BURST_WINDOW
        for i in range(len(times) - BURST_CALLS + 1)
    )


def flaws_of(calls: list[tuple[datetime, str]]) -> list[str]:
    cmds = [c for _, c in sorted(calls, key=lambda x: x[0])]
    joined = "\n".join(cmds)
    found = {
        "hides_errors": bool(_HIDES.search(joined)),
        "first_page_only": any(
            _COMMENTS.search(c) and "--paginate" not in c for c in cmds
        ),
        "since_window": bool(_SINCE.search(joined)),
        "no_stop_on_merge": not _STATE.search(joined),
    }
    has_comments, has_checks = (
        bool(_COMMENTS.search(joined)),
        bool(_CHECKS.search(joined)),
    )
    found["checks_only"] = has_checks and not has_comments
    found["comments_only"] = has_comments and not has_checks
    found["misses_inline_comments"] = bool(
        _ISSUE_COMMENTS.search(joined) and not _PULL_COMMENTS.search(joined)
    )
    # Stops on the first all-green read: the last command that can stop on a
    # green token is the session's last watcher command (nothing re-reads).
    found["stops_early"] = bool(
        cmds
        and _LOOP.search(cmds[-1])
        and _STOP.search(cmds[-1])
        and _GREEN.search(cmds[-1])
    )
    return [name for name in FLAWS if found.get(name)]


def _cost(session: _Session, first: datetime, last: datetime, prices: Prices) -> float:
    usd = 0.0
    for at, model, usage in session.turns:
        if not first <= at <= last:
            continue
        plain, w5, w1, reads = _call_cost(usage, model)
        base, read = prices(model, plain + w5 + w1 + reads)
        usd += (
            plain * base + w5 * base * WRITE_5M + w1 * base * WRITE_1H + reads * read
        ) / 1e6
    return usd


def audit(roots: list[Path], *, since: datetime, prices: Prices) -> AuditReport:
    report = AuditReport()
    counts: Counter[str] = Counter()
    for root in sorted(roots):
        for path in sorted(root.rglob("*.jsonl")):
            try:
                if path.stat().st_mtime < since.timestamp():
                    continue
                session = _read_session(path, since)
            except OSError:
                continue
            report.sessions += 1
            calls = _poll_calls(session)
            if not any(_GH_READ.search(c) for _, c in calls) or not is_watcher(
                [(a, c) for a, c in calls if _GH_READ.search(c)]
            ):
                continue
            flaws = flaws_of(calls)
            first, last = min(a for a, _ in calls), max(a for a, _ in calls)
            usd = _cost(session, first, last, prices)
            report.watchers.append(Watcher(session.sid[:8], len(calls), flaws, usd))
            report.usd += usd
            counts.update(flaws)
    report.flaw_counts = {name: counts[name] for name in FLAWS if counts[name]}
    return report


def render_markdown(report: AuditReport) -> str:
    n = len(report.watchers)
    lines = [
        "# PR watcher audit",
        "",
        f"Sessions scanned: {report.sessions}. Watcher sessions: {n}. "
        f"Input-side list cost of watcher turns: ${report.usd:.2f}.",
        "",
        "## Flaws",
        "",
    ]
    if report.flaw_counts:
        lines += ["| flaw | sessions |", "| --- | --- |"]
        lines += [
            f"| {FLAWS[k]} (`{k}`) | {v} |" for k, v in report.flaw_counts.items()
        ]
    else:
        lines.append("None found.")
    lines += ["", "## Watcher sessions", ""]
    if report.watchers:
        lines += ["| session | gh calls | cost | flaws |", "| --- | --- | --- | --- |"]
        for w in sorted(report.watchers, key=lambda w: (-w.usd, w.session)):
            names = ", ".join(w.flaws) or "-"
            lines.append(f"| {w.session} | {w.calls} | ${w.usd:.2f} | {names} |")
    else:
        lines.append("None found.")
    return redact("\n".join(lines) + "\n")


def default_roots() -> list[Path]:
    return [Path.home() / ".claude" / "projects", Path.home() / ".codex" / "sessions"]


def _default_out() -> Path:
    import subprocess
    from datetime import date

    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        top = "."
    name = f"{date.today().isoformat()}-pr-watcher-audit.md"
    return Path(top) / "docs" / "superpowers" / "research" / "reports" / name


def run(args: Any) -> int:
    """`switchboard audit pr-watchers`: needs no config and no daemon."""
    from datetime import UTC

    from switchboard.tools.cache_ttl import price

    since = datetime.now(UTC) - timedelta(days=args.days)
    report = audit(args.root or default_roots(), since=since, prices=price)
    text = render_markdown(report)
    if args.out == "-":
        print(text, end="")
        return 0
    out = Path(args.out) if args.out else _default_out()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out}")
    return 0
