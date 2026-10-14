"""The operator's markdown bucket list (P5a Task 2, decisions I1 and I2).

The file lives at `<state_dir>/bucket-list.md`. One `- [ ] text` line per
item, with optional `repo:<alias>` and `persona:<name>` tags. `- [x]` lines are
done. Every other line (blank, nested bullet, prose) is ignored and is never
rewritten. `sync` makes each open line one spare-quota backlog item (kv
`improve.bucket.<fingerprint>` -> item id); `tick_finished` ticks the line of
an item whose task has finished, rewriting only that line.
"""

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.core.service import Core
from switchboard.jobs import backlog

FILE_NAME = "bucket-list.md"
KEY = "improve.bucket."
DEFAULT_PERSONA = "builder"
_LINE = re.compile(r"^- \[([ xX])\][ \t]+(\S.*)$")
_TAG = re.compile(r"(?:^|(?<=\s))(repo|persona):(\S+)")


@dataclass(frozen=True)
class BucketLine:
    fingerprint: str
    text: str
    done: bool
    repo: str | None
    persona: str | None
    too_long: bool
    number: int = 0  # 1-based line in the file


@dataclass
class SyncResult:
    added: list[str] = field(default_factory=list)  # backlog item ids
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)  # one plain note each


def bucket_path(config: Any) -> Path:
    return config.settings.db_path.parent / FILE_NAME


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def write(path: Path, text: str) -> None:
    """Atomic: the operator's editor or a concurrent tick never sees half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bucket-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _fingerprint(text: str, repo: str | None, persona: str | None) -> str:
    norm = " ".join(f"{text} repo:{repo or ''} persona:{persona or ''}".lower().split())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def parse(text: str, max_line: int = 500) -> list[BucketLine]:
    out: list[BucketLine] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        m = _LINE.match(raw.rstrip())
        if m is None:
            continue
        body = m.group(2)
        tags: dict[str, str] = {}
        for kind, value in _TAG.findall(body):
            tags.setdefault(kind, value)
        stripped = " ".join(_TAG.sub("", body).split())
        if not stripped:
            continue
        repo, persona = tags.get("repo"), tags.get("persona")
        out.append(
            BucketLine(
                _fingerprint(stripped, repo, persona),
                stripped,
                m.group(1) in "xX",
                repo,
                persona,
                len(raw) > max_line,
                number,
            )
        )
    return out


def _item(core: Core, fingerprint: str) -> backlog.Item | None:
    item_id = core.get_kv(KEY + fingerprint)
    if item_id is None:
        return None
    return next((i for i in backlog.items(core) if i.id == item_id), None)


def _note(line: BucketLine, why: str) -> str:
    shown = line.text if len(line.text) <= 40 else line.text[:39] + "…"
    return f"line {line.number} ({shown}): {why}"


def sync(core: Core, config: Any, path: Path) -> SyncResult:
    res = SyncResult()
    # A finished item's line is ticked first, or it would be added again.
    tick_finished(core, config, path)
    max_line = config.settings.improve.bucket_max_line
    lines = parse(read(path), max_line)
    open_fps: set[str] = set()
    seen: set[str] = set()
    for line in lines:
        if line.done:
            continue
        if line.too_long:
            res.refused.append(
                _note(line, f"longer than {max_line} characters; shorten it")
            )
            continue
        open_fps.add(line.fingerprint)
        if line.fingerprint in seen:
            continue  # a duplicate line is the same item
        seen.add(line.fingerprint)
        item = _item(core, line.fingerprint)
        if item is not None and item.state != "finished":
            res.unchanged += 1
            continue
        repo = line.repo or (config.repos[0].alias if config.repos else None)
        try:
            if repo is None:
                raise backlog.BacklogError("no repo is configured")
            config.repo(repo)
        except (KeyError, backlog.BacklogError):
            res.refused.append(_note(line, f"unknown repo {repo}"))
            open_fps.discard(line.fingerprint)
            continue
        try:
            persona = backlog.find_persona(core, line.persona or DEFAULT_PERSONA)
        except backlog.BacklogError:
            if line.persona:
                res.refused.append(_note(line, f"unknown persona {line.persona}"))
                open_fps.discard(line.fingerprint)
                continue
            persona = backlog.DEFAULT_PERSONA  # no `builder` persona here
        added = backlog.add(core, repo, persona, line.text)
        core.set_kv(KEY + line.fingerprint, added.id)
        res.added.append(added.id)
    # Mappings whose open line is gone (deleted or ticked by the operator).
    rows = core.conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE ?", (KEY + "%",)
    ).fetchall()
    for row in rows:
        fp = row["key"][len(KEY) :]
        if fp in open_fps:
            continue
        item = next((i for i in backlog.items(core) if i.id == row["value"]), None)
        if item is None or item.state == "finished":
            core.set_kv(row["key"], None)
        elif item.state == "waiting":
            backlog.remove(core, item.id)
            core.set_kv(row["key"], None)
            res.removed.append(item.id)
        # started: the running task is left alone; the mapping stays so the
        # line can still be ticked if it returns, and is dropped once finished
    return res


def tick_finished(core: Core, config: Any, path: Path | None = None) -> list[str]:
    """Tick the open line of every finished item (only that line is
    rewritten, from the file as it is now: edits made while the task ran
    are kept). Returns the ticked item ids."""
    path = path or bucket_path(config)
    ticked: list[str] = []
    finished: dict[str, str] = {}
    for row in core.conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE ?", (KEY + "%",)
    ).fetchall():
        item = next((i for i in backlog.items(core) if i.id == row["value"]), None)
        if item is not None and item.state == "finished":
            finished[row["key"][len(KEY) :]] = item.id
    if not finished:
        return ticked
    text = read(path)
    raw_lines = text.splitlines(keepends=True)
    fps = {ln.number: ln for ln in parse(text, config.settings.improve.bucket_max_line)}
    changed = False
    for number, line in fps.items():
        if line.done or line.fingerprint not in finished:
            continue
        raw = raw_lines[number - 1]
        raw_lines[number - 1] = raw.replace("- [ ]", "- [x]", 1)
        changed = True
        if finished[line.fingerprint] not in ticked:
            ticked.append(finished[line.fingerprint])
    if changed:
        write(path, "".join(raw_lines))
    for fp in finished:  # the line is ticked or gone: the mapping is spent
        core.set_kv(KEY + fp, None)
    return ticked
