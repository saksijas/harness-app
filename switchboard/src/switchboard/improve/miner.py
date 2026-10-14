"""The transcript Miner (P5a Task 3): code only, it never calls a model.

It reads Claude Code (`<claude config>/projects`) and Codex
(`<codex config>/sessions`) `.jsonl` transcripts, never a credentials file,
and finds waste worth turning into a script or a rule (Decision I6):

- `repeated_sequence`: the same 3 normalized Bash commands in a row in 3 or
  more sessions (3 identical commands are a retry, not a sequence);
- `first_read`: the same file read in the first 10 tool calls of 3 or more
  sessions;
- `retry_loop`: the same tool call failing 3 or more times in one session;
- `error_class`: failed tool calls of one tool and error class (CC3), 3 or
  more over 2 or more sessions; an operator's rejection is not waste;
- `readonly_run`: 15 or more read-only tool calls in a row (any other call,
  an edit above all, ends the run): deterministic work done by a model.

Each pattern carries counts, 8-character session id prefixes, the input-side
tokens and list-price USD of the turns that made it (`cache_ttl` pricing),
and a `shape`. A shape is built from redacted text only: tokens
(`gh[pousr]_…`, `github_pat_…`, `sk-…`, `AKIA…`, `xox?-…`, and any unquoted
argument of 32+ letters and digits) become `<secret>` and `$HOME`
becomes `~` before anything else, then commands are normalized (paths
`<path>`, numbers `<n>`, quoted strings and assignment values `<str>`; the
command name and flags stay), then `pr_watcher_audit.redact` runs again, and
the result is cut to 300 characters. Raw transcript text never leaves this
module.
"""

import hashlib
import json
import re
import shlex
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.improve import store
from switchboard.tools.cache_ttl import DEFAULT_MODEL, input_cost, price, stamp
from switchboard.tools.pr_watcher_audit import commands_of, redact

Prices = Callable[[str, int], tuple[float, float]]

PATTERN_TYPES = (
    "repeated_sequence",
    "first_read",
    "retry_loop",
    "error_class",
    "readonly_run",
)
SEQ_LEN = 3
MIN_SESSIONS = 3
START_CALLS = 10
RETRIES = 3
ERROR_MIN, ERROR_MIN_SESSIONS = 3, 2
READONLY_RUN = 15
MAX_PER_TYPE = 10  # the costliest ones; the rest wait for the next run
SHAPE_MAX, SUMMARY_MAX = 300, 200

_SECRET = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
)
# An unquoted argument this long, of letters and digits, is taken as a key.
_LONG = re.compile(r"(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_+=-]{32,}")
# Placeholders are private-use characters while normalizing, so `<`/`>` in
# them never look like shell redirects.
_P_STR, _P_PATH, _P_N, _P_SECRET = "", "", "", ""
_PLACEHOLDERS = {_P_STR: "<str>", _P_PATH: "<path>", _P_N: "<n>",
                 _P_SECRET: "<secret>"}  # fmt: skip
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?\n\2(?=\s|$)", re.S)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_OPS = re.compile(r"(\|\||&&|[|;])")
_WRAPPER = re.compile(r"^(?:/bin/|/usr/bin/)?(?:ba|z)?sh\s+-l?c\s+")
_ASSIGN = re.compile(r"^([A-Za-z_][\w.-]*)=(.+)$")
_REDIRECT = re.compile(r"^(\d*[<>]+&?)(.+)$")
_NUMBER = re.compile(r"(?<![A-Za-z])\d+(?![A-Za-z])")
_HEX = re.compile(r"^(?=.*\d)[0-9a-f]{7,40}$")
_FILE = re.compile(r"^[\w.-]*\.[A-Za-z][A-Za-z0-9]{0,4}$")
_WORKTREE = re.compile(r"/\.claude/worktrees/[^/]+/")
_EXIT = re.compile(r"\bexit code:?\s*(\d+)", re.I)

READ_TOOLS = {"Read", "Grep", "Glob", "LS"}
READ_COMMANDS = {
    "cat", "head", "tail", "less", "ls", "pwd", "grep", "rg", "find", "fd",
    "wc", "tree", "stat", "file", "which", "nl", "echo", "cd", "du", "sort",
    "uniq", "diff", "jq",
}  # fmt: skip
READ_GIT = {"status", "log", "diff", "show", "branch", "rev-parse", "ls-files",
            "blame", "remote", "describe", "shortlog"}  # fmt: skip
_TWO_WORD = {"git", "gh", "uv", "npm", "pnpm", "cargo", "docker", "go", "make",
             "npx", "yarn", "poetry", "kubectl", "brew", "pip"}  # fmt: skip

ERROR_CLASSES = (  # first match wins; the text is lowercased
    ("rejected", ("doesn't want to proceed", "user rejected", "was rejected",
                  "permission to use", "user denied")),
    ("edit_no_match", ("string to replace not found",)),
    ("edit_before_read", ("has not been read yet",)),
    ("file_changed", ("modified since", "has been modified")),
    ("missing_file", ("no such file or directory", "does not exist",
                      "file not found")),
    ("command_not_found", ("command not found",)),
    ("permission_denied", ("permission denied", "operation not permitted")),
    ("timeout", ("timed out", "timeout")),
)  # fmt: skip
NOT_WASTE = {"rejected"}


# --- redaction and shapes ------------------------------------------------------


def _home_re() -> re.Pattern[str] | None:
    home = str(Path.home()).rstrip("/")
    if len(home) <= 1:
        return None
    return re.compile(re.escape(home) + r"(?=/|$|[\s'\"`;:)|&])")


def scrub(text: str) -> str:
    """Tokens out, `$HOME` to `~`: the first step of every shape."""
    text = _SECRET.sub(_P_SECRET, text)
    home = _home_re()
    return home.sub("~", text) if home else text


def _finish(text: str) -> str:
    for p, name in _PLACEHOLDERS.items():
        text = text.replace(p, name)
    text = redact(_SECRET.sub("<secret>", text))
    return text if len(text) <= SHAPE_MAX else text[: SHAPE_MAX - 1] + "…"


def path_shape(path: str) -> str:
    """A file path as shown: tokens out, `~` for $HOME, one worktree name."""
    return _finish(_WORKTREE.sub("/.claude/worktrees/<worktree>/", scrub(path)))


def _arg(token: str) -> str:
    if token in ("&", "&&", "||", "|", ";"):
        return token
    if token.startswith("-"):
        name, eq, value = token.partition("=")
        if eq:
            return f"{_NUMBER.sub(_P_N, name)}={_arg(value) if value else ''}"
        return _NUMBER.sub(_P_N, token)
    m = _REDIRECT.match(token)
    if m and not token.startswith(tuple(_PLACEHOLDERS)):
        return m[1] + _arg(m[2])
    m = _ASSIGN.match(token)
    if m:
        return f"{m[1]}={_P_STR}"
    if "/" in token or token.startswith("~") or token in (".", ".."):
        return _P_PATH
    if _HEX.match(token):
        return _P_N
    if _LONG.fullmatch(token):
        return _P_SECRET
    if _FILE.match(token) and not token.replace(".", "").isdigit():
        return _P_PATH
    return _NUMBER.sub(_P_N, token)


def _tokens(cmd: str) -> list[list[str]]:
    """The normalized segments of one shell command (operators kept as their
    own one-token segments)."""
    text = _WRAPPER.sub("", scrub(cmd).strip())
    text = _HEREDOC.sub(f"<<{_P_STR}", text)
    text = _QUOTED.sub(_P_STR, text)
    text = _OPS.sub(r" \1 ", text)
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in text.split():
        if tok in ("&&", "||", "|", ";"):
            segments += [current, [tok]] if current else [[tok]]
            current = []
            continue
        if not current or all(_ASSIGN.match(t) for t in current):
            m = _ASSIGN.match(tok)
            if m:
                current.append(f"{m[1]}={_P_STR}")
                continue
            if "/" in tok and not tok.startswith(tuple(_PLACEHOLDERS)):
                tok = tok.rstrip("/").rsplit("/", 1)[-1] or tok
            current.append(tok)
            continue
        current.append(_arg(tok))
    if current:
        segments.append(current)
    return segments


def command_shape(cmd: str) -> str:
    return _finish(" ".join(t for seg in _tokens(cmd) for t in seg))


def _command_name(seg: list[str]) -> tuple[str, str]:
    """(command name, its first plain word) of one segment."""
    words = [t for t in seg if not (_ASSIGN.match(t) and t.endswith(_P_STR))]
    if not words:
        return "", ""
    rest = [t for t in words[1:] if not t.startswith("-")]
    first = rest[0] if rest and not set(rest[0]) & set(_PLACEHOLDERS) else ""
    return words[0], first


def _command_head(cmd: str) -> str:
    """`git push`, `uv run`, `pytest`: what an error class is grouped by."""
    segs = [s for s in _tokens(cmd) if s and s[0] not in ("&&", "||", "|", ";")]
    for seg in segs:
        name, first = _command_name(seg)
        if name and name != "cd":
            return _finish(f"{name} {first}" if name in _TWO_WORD and first else name)
    return ""


def _read_only_command(cmd: str) -> bool:
    segs = [s for s in _tokens(cmd) if s and s[0] not in ("&&", "||", "|", ";")]
    if not segs:
        return False
    for seg in segs:
        name, first = _command_name(seg)
        if name == "git":
            if first not in READ_GIT:
                return False
        elif name == "sed":
            if "-i" in seg or not any(t == "-n" for t in seg):
                return False
        elif name not in READ_COMMANDS:
            return False
    return True


def _read_path(name: str, inp: dict[str, Any], cmd: str | None) -> str | None:
    """The file a call reads: the Read tool, or `cat`/`head`/`sed -n FILE`."""
    if name == "Read":
        path = inp.get("file_path")
        return path if isinstance(path, str) and path else None
    if cmd is None:
        return None
    try:
        argv = shlex.split(_WRAPPER.sub("", cmd.strip()))
    except ValueError:
        return None
    if len(argv) < 2 or any(op in argv for op in ("|", "&&", ";", "||")):
        return None
    files = [a for a in argv[1:] if not a.startswith("-")]
    if argv[0] in ("cat", "head", "less", "nl") and len(files) == 1:
        return files[0]
    if argv[0] == "sed" and "-n" in argv and len(files) == 2:
        return files[1]
    return None


def _error_class(text: str) -> str:
    low = text[:2000].lower()
    for name, needles in ERROR_CLASSES:
        if any(n in low for n in needles):
            return name
    return "nonzero_exit" if _EXIT.search(low) else "other"


# --- reading one session -------------------------------------------------------


@dataclass
class _Call:
    name: str  # tool name; "Bash" for any shell call
    cmd: str | None  # the raw shell command (never leaves this module)
    key: str  # redacted shape of the call: tool and normalized input
    turn: str
    read: str | None = None  # the raw path it reads (never leaves this module)
    error: str | None = None  # error class when it failed


@dataclass
class _Session:
    sid: str
    calls: list[_Call] = field(default_factory=list)
    turns: dict[str, tuple[int, float]] = field(default_factory=dict)


def _call_key(name: str, inp: dict[str, Any], cmd: str | None) -> str:
    if cmd is not None:
        return f"Bash: {command_shape(cmd)}"
    for k in ("file_path", "notebook_path", "path", "pattern", "url"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            shown = command_shape(v) if k == "pattern" else "<path>"
            return _finish(f"{name}: {shown}")
    return name


def _new_call(name: str, inp: dict[str, Any], cmd: str | None, turn: str) -> _Call:
    if cmd is not None and cmd.strip().startswith("apply_patch"):
        return _Call("apply_patch", None, "apply_patch", turn)
    shown = "Bash" if cmd is not None else name
    return _Call(shown, cmd, _call_key(name, inp, cmd), turn,
                 read=_read_path(name, inp, cmd))  # fmt: skip


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


def _codex_error(output: Any) -> str | None:
    """The error class of a Codex call output, or None when it succeeded."""
    if not isinstance(output, str):
        return None
    try:
        data = json.loads(output)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("metadata"), dict):
        code = data["metadata"].get("exit_code")
        if not isinstance(code, int) or code == 0:
            return None
        text = str(data.get("output", ""))
    else:
        m = _EXIT.search(output[:200])
        if not m or m[1] == "0":
            return None
        text = output
    cls = _error_class(text)
    return "nonzero_exit" if cls == "other" else cls


def _codex_usage(payload: dict[str, Any]) -> dict[str, int] | None:
    info = payload.get("info")
    last = info.get("last_token_usage") if isinstance(info, dict) else None
    if not isinstance(last, dict):
        return None
    total, cached = last.get("input_tokens"), last.get("cached_input_tokens")
    total = total if isinstance(total, int) and total > 0 else 0
    cached = cached if isinstance(cached, int) and cached > 0 else 0
    return {"input_tokens": max(total - cached, 0), "cache_read_input_tokens": cached}


def _records(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(rec, dict):
                yield rec


def _read_session(path: Path, since: datetime, prices: Prices) -> _Session:
    """One transcript file: its tool calls in order, with their errors and the
    cost of the turn that made each. Records before `since` are skipped."""
    out = _Session(path.stem[-36:] if len(path.stem) > 36 else path.stem)
    by_id: dict[str, _Call] = {}
    codex_model, codex_turn = DEFAULT_MODEL, 0

    def add(cid: str, call: _Call) -> None:
        if cid not in by_id:
            by_id[cid] = call
            out.calls.append(call)

    for rec in _records(path):
        kind, payload = rec.get("type"), rec.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if kind == "session_meta" and payload.get("id"):
            out.sid = str(payload["id"])
        if kind == "turn_context" and payload.get("model"):
            codex_model = str(payload["model"])
        at = stamp(rec.get("timestamp"))
        if at is None or at < since:
            continue
        msg = rec.get("message")
        msg = msg if isinstance(msg, dict) else {}
        content = msg.get("content")
        content = content if isinstance(content, list) else []
        if kind == "assistant":  # Claude Code: one turn per message id
            turn = f"m:{msg.get('id') or len(out.turns)}"
            usage = msg.get("usage")
            if isinstance(usage, dict) and turn not in out.turns:
                model = str(msg.get("model") or DEFAULT_MODEL)
                out.turns[turn] = input_cost(usage, model, prices)
            cmds = dict(commands_of(rec))
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    cid, inp = str(b.get("id")), b.get("input")
                    inp = inp if isinstance(inp, dict) else {}
                    add(cid, _new_call(str(b.get("name")), inp, cmds.get(cid), turn))
        elif kind == "user":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    call = by_id.get(str(b.get("tool_use_id")))
                    if call is not None and b.get("is_error"):
                        call.error = _error_class(_result_text(b.get("content")))
        elif kind == "response_item":  # Codex
            ptype, cid = payload.get("type"), str(payload.get("call_id"))
            turn = f"c:{codex_turn}"
            if ptype in ("function_call", "custom_tool_call"):
                cmds = dict(commands_of(rec))
                name = str(payload.get("name"))
                add(cid, _new_call(name, {}, cmds.get(cid), turn))
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                call = by_id.get(cid)
                if call is not None:
                    call.error = _codex_error(payload.get("output"))
        elif kind == "event_msg" and payload.get("type") == "token_count":
            usage = _codex_usage(payload)
            if usage is not None:
                out.turns[f"c:{codex_turn}"] = input_cost(usage, codex_model, prices)
                codex_turn += 1
    return out


# --- patterns ------------------------------------------------------------------


@dataclass
class Pattern:
    type: str
    shape: str  # redacted, at most 300 characters
    sessions: int = 0
    session_ids: list[str] = field(default_factory=list)  # 8-character prefixes
    occurrences: int = 0
    tokens: int = 0
    usd: float = 0.0

    @property
    def fingerprint(self) -> str:
        return hashlib.sha1((self.type + self.shape).encode()).hexdigest()


@dataclass
class MineReport:
    sessions: int = 0
    calls: int = 0
    patterns: list[Pattern] = field(default_factory=list)


class _Acc:
    """Per (type, shape): the sessions, occurrences and turns seen."""

    def __init__(self) -> None:
        self.by: dict[tuple[str, str], dict[str, Any]] = {}

    def add(
        self, s: _Session, ptype: str, shape: str, calls: list[_Call], n: int = 1
    ) -> None:
        e = self.by.setdefault((ptype, shape), {"sessions": {}, "n": 0})
        e["n"] += n
        turns = e["sessions"].setdefault(s.sid[:8], set())
        for c in calls:
            if c.turn in s.turns:
                turns.add((s.sid, c.turn, s.turns[c.turn]))

    def patterns(self, keep: Callable[[str, int, int], bool]) -> list[Pattern]:
        out = []
        for (ptype, shape), e in self.by.items():
            if not keep(ptype, len(e["sessions"]), e["n"]):
                continue
            turns = set().union(*e["sessions"].values())
            out.append(Pattern(
                ptype, shape, len(e["sessions"]), sorted(e["sessions"]), e["n"],
                sum(t[2][0] for t in turns), sum(t[2][1] for t in turns),
            ))  # fmt: skip
        return out


def _sequences(s: _Session, acc: _Acc) -> None:
    bash = [c for c in s.calls if c.cmd is not None]
    for i in range(len(bash) - SEQ_LEN + 1):
        window = bash[i : i + SEQ_LEN]
        keys = [c.key.removeprefix("Bash: ") for c in window]
        if len(set(keys)) > 1:  # three identical commands are a retry
            acc.add(s, "repeated_sequence", _finish(" → ".join(keys)), window)


def _first_reads(s: _Session, acc: _Acc) -> None:
    seen: set[str] = set()
    for c in s.calls[:START_CALLS]:
        if c.read:
            shape = path_shape(c.read)
            if shape not in seen:
                seen.add(shape)
                acc.add(s, "first_read", shape, [c])


def _failures(s: _Session, retries: _Acc, errors: _Acc) -> None:
    failed: dict[str, list[_Call]] = {}
    for c in s.calls:
        if c.error is None or c.error in NOT_WASTE:
            continue
        failed.setdefault(c.key, []).append(c)
        head = _command_head(c.cmd) if c.cmd is not None else ""
        tool = f"{c.name} {head}" if head else c.name
        errors.add(s, "error_class", _finish(f"{tool}: {c.error}"), [c])
    for key, calls in failed.items():
        if len(calls) >= RETRIES:  # one occurrence per failed call
            retries.add(s, "retry_loop", key, calls, n=len(calls))


def _label(c: _Call) -> str:
    if c.cmd is None:
        return c.name
    name, first = _command_name(next(iter(_tokens(c.cmd)), [""]))
    return f"{name} {first}" if name == "git" and first else name or "Bash"


def _readonly_runs(s: _Session, acc: _Acc) -> None:
    run: list[_Call] = []

    def close() -> None:
        if len(run) >= READONLY_RUN:
            top = Counter(_label(c) for c in run).most_common()
            names = sorted(n for n, _ in sorted(top, key=lambda x: (-x[1], x[0]))[:3])
            shape = _finish("read-only: " + ", ".join(names))
            acc.add(s, "readonly_run", shape, list(run), n=len(run))
        run.clear()

    for c in s.calls:
        ro = c.name in READ_TOOLS or (c.cmd is not None and _read_only_command(c.cmd))
        if ro:
            run.append(c)
        else:
            close()
    close()


def _keep(ptype: str, sessions: int, n: int) -> bool:
    if ptype in ("repeated_sequence", "first_read"):
        return sessions >= MIN_SESSIONS
    if ptype == "error_class":
        return n >= ERROR_MIN and sessions >= ERROR_MIN_SESSIONS
    return True  # retry loops and read-only runs are judged per session


def mine(roots: list[Path], *, since: datetime, prices: Prices) -> MineReport:
    """Every `.jsonl` under `roots` changed since `since`; patterns sorted by
    type (in `PATTERN_TYPES` order), then cost."""
    report = MineReport()
    acc = _Acc()
    for root in sorted(roots):
        for path in sorted(root.rglob("*.jsonl")):
            try:
                if path.stat().st_mtime < since.timestamp():
                    continue  # nothing in it can be newer than its mtime
                s = _read_session(path, since, prices)
            except OSError:
                continue
            if not s.calls and not s.turns:
                continue
            report.sessions += 1
            report.calls += len(s.calls)
            _sequences(s, acc)
            _first_reads(s, acc)
            _failures(s, acc, acc)
            _readonly_runs(s, acc)
    by_type: dict[str, list[Pattern]] = {t: [] for t in PATTERN_TYPES}
    for p in acc.patterns(_keep):
        by_type[p.type].append(p)
    for ptype in PATTERN_TYPES:
        ranked = sorted(by_type[ptype], key=lambda p: (-p.usd, -p.tokens, p.shape))
        report.patterns += ranked[:MAX_PER_TYPE]
    return report


# --- findings, report, run -----------------------------------------------------

TITLES = {
    "repeated_sequence": "The same {k} commands in a row in {s} sessions",
    "first_read": "The same file read at the start of {s} sessions",
    "retry_loop": "A failing step retried {o} times",
    "error_class": "{o} failed steps of one kind in {s} sessions",
    "readonly_run": "A long stretch of looking without changing anything ({o} steps)",
}


def title_of(p: Pattern) -> str:
    return TITLES[p.type].format(k=SEQ_LEN, s=p.sessions, o=p.occurrences)


def evidence_of(p: Pattern) -> dict[str, Any]:
    return {
        "pattern": p.type, "shape": p.shape, "sessions": p.sessions,
        "session_ids": p.session_ids, "occurrences": p.occurrences,
        "tokens": p.tokens, "usd": round(p.usd, 4),
    }  # fmt: skip


def _detail(p: Pattern) -> str:
    shape = p.shape.replace("```", "'''")
    return (
        f"Pattern: `{p.type}`\n\n"
        f"Sessions: {p.sessions} ({', '.join(p.session_ids)})\n"
        f"Occurrences: {p.occurrences}\n"
        f"Input tokens: {p.tokens}\n"
        f"Input-side list cost: ${p.usd:.4f}\n\n"
        f"```text\n{shape}\n```\n"
    )


def store_findings(core: Any, report: MineReport, *, now: datetime) -> int:
    """Each pattern as a `miner` finding of kind `idea` (labelled later).
    Returns how many are new; a known fingerprint is left as it is."""
    created = 0
    with core.tx():
        for p in report.patterns:
            _, new = store.upsert_finding_tx(
                core.conn, source="miner", kind="idea", fingerprint=p.fingerprint,
                title=title_of(p), summary=p.shape[:SUMMARY_MAX],
                detail_md=_detail(p), evidence=evidence_of(p),
                est_usd_saved=round(p.usd, 4), now=now,
            )  # fmt: skip
            created += new
    return created


def render_markdown(report: MineReport, *, now: datetime) -> str:
    lines = [
        f"# Miner report {now.date().isoformat()}",
        "",
        f"Sessions read: {report.sessions}. Tool calls: {report.calls}. "
        f"Patterns: {len(report.patterns)}.",
        "",
    ]
    if report.patterns:
        lines += [
            "| pattern | sessions | occurrences | tokens | cost | shape |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for p in report.patterns:
            shape = p.shape.replace("|", "\\|").replace("`", "'")
            lines.append(
                f"| {p.type} | {p.sessions} ({', '.join(p.session_ids)}) |"
                f" {p.occurrences} | {p.tokens} | ${p.usd:.4f} | `{shape}` |"
            )
    else:
        lines.append("Nothing found.")
    return redact("\n".join(lines) + "\n")


def write_report(state_dir: Path, report: MineReport, *, now: datetime) -> Path:
    path = state_dir / "improve" / f"miner-{now.date().isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report, now=now), encoding="utf-8")
    return path


@dataclass
class MinerRun:
    report: MineReport
    created: int
    path: Path


def run_miner(
    core: Any,
    settings: Any,
    roots: list[Path],
    *,
    now: datetime,
    prices: Prices = price,
) -> MinerRun:
    """One Miner pass (the weekly job): mine the last `transcript_days`, store
    findings, write `<state_dir>/improve/miner-<date>.md`, record an event."""
    since = now - timedelta(days=settings.improve.transcript_days)
    report = mine(roots, since=since, prices=prices)
    created = store_findings(core, report, now=now)
    path = write_report(Path(settings.db_path).parent, report, now=now)
    core.record_event(
        "improve", "miner", "improve.mined", sessions=report.sessions,
        patterns=len(report.patterns), created=created, report=path.name,
    )  # fmt: skip
    return MinerRun(report, created, path)


def default_roots(config: Any) -> list[Path]:
    """Each account's transcripts: Claude `projects`, Codex `sessions`."""
    sub = {"claude": "projects", "codex": "sessions"}
    return [a.config_dir / sub[a.provider] for a in config.accounts]
