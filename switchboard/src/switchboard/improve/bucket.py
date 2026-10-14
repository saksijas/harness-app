"""The operator's markdown bucket list (P5a Task 2, decisions I1 and I2).

The file lives at `<state_dir>/bucket-list.md`. One `- [ ] text` line per
item, with optional `repo:<alias>` and `persona:<name>` tags. `- [x]` lines are
done. Every other line (blank, nested bullet, prose) is ignored and is never
rewritten. `sync` makes each open line one spare-quota backlog item (kv
`improve.bucket.<fingerprint>` -> item id); `tick_finished` ticks the line of
an item whose task has finished, rewriting only that line.
"""

import fcntl
import hashlib
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.core.service import Core
from switchboard.jobs import backlog

FILE_NAME = "bucket-list.md"
KEY = "improve.bucket."
DONE = KEY + "done."  # kv: spent fingerprints, so a re-opened line is not re-run
MAX_ADDED = 200  # items one sync adds
TEMP_PREFIX = ".bucket-"
RETRIES = 3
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
    """The file as written (newline="": a CRLF file keeps its CRLF)."""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def etag(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Serialise the file's read-modify-write between Core's writers (the tick,
    the dashboard save, the CLI edit save) on `<file>.lock`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _replace(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=TEMP_PREFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write(path: Path, text: str) -> None:
    """Atomic: the operator's editor or a concurrent tick never sees half.
    Callers hold `locked(path)`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace(path, text)


def modify(path: Path, change: Callable[[str], str | None]) -> bool:
    """Under the lock, rewrite the file with `change(text)` (None: leave it).
    An editor that ignores the lock may save meanwhile, so the file is
    re-stat'ed before the replace and the change redone (up to 3 times)."""
    with locked(path):
        for _ in range(RETRIES):
            seen = _signature(path)
            new = change(read(path))
            if new is None:
                return False
            if _signature(path) == seen:
                write(path, new)
                return True
        raise OSError("the bucket list kept changing; try again")


def cleanup_temp(path: Path) -> None:
    """Remove temp files a crash left next to the bucket list."""
    for stale in path.parent.glob(TEMP_PREFIX + "*"):
        stale.unlink(missing_ok=True)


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


def _note(line: BucketLine, why: str) -> str:
    shown = line.text if len(line.text) <= 40 else line.text[:39] + "…"
    return f"line {line.number} ({shown}): {why}"


def _mappings(core: Core) -> dict[str, str]:
    """fingerprint -> item id of every live mapping (not the spent marks)."""
    rows = core.conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE ? AND key NOT LIKE ?",
        (KEY + "%", DONE + "%"),
    ).fetchall()
    return {r["key"][len(KEY) :]: r["value"] for r in rows}


def _map_tx(core: Core, fingerprint: str, item_id: str) -> None:
    """The kv mapping, inside the caller's transaction."""
    core.conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
        " updated_at = excluded.updated_at",
        (KEY + fingerprint, item_id, core.now()),
    )


def sync(core: Core, config: Any, path: Path) -> SyncResult:
    res = SyncResult()
    # A finished item's line is ticked first, or it would be added again.
    tick_finished(core, config, path)
    max_line = config.settings.improve.bucket_max_line
    lines = parse(read(path), max_line)
    snapshot = {i.id: i for i in backlog.items(core)}  # one read per sync
    maps = _mappings(core)
    file_fps = {ln.fingerprint for ln in lines}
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
        item = snapshot.get(maps.get(line.fingerprint, ""))
        if item is not None and item.state != "finished":
            res.unchanged += 1
            continue
        if core.get_kv(DONE + line.fingerprint) is not None:
            res.unchanged += 1  # already run: a re-opened line is not re-run
            continue
        if len(res.added) >= MAX_ADDED:
            res.refused.append(
                _note(line, f"not added: {MAX_ADDED} items per sync; sync again")
            )
            open_fps.discard(line.fingerprint)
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
        with core.tx():  # the item and its mapping, or neither
            item_id = backlog.add_in_tx(core, repo, persona, line.text)
            _map_tx(core, line.fingerprint, item_id)
        res.added.append(item_id)
    # Mappings whose open line is gone (deleted or ticked by the operator).
    for fp, item_id in maps.items():
        if fp in open_fps:
            continue
        item = snapshot.get(item_id)
        if item is None or item.state == "finished":
            # tick_finished already spends finished items; kept as a guard
            core.set_kv(KEY + fp, None)
        elif item.state == "waiting":
            backlog.remove(core, item.id)
            core.set_kv(KEY + fp, None)
            res.removed.append(item.id)
        # started: the running task is left alone; the mapping stays so the
        # line can still be ticked if it returns, and is dropped once finished
    # A spent mark lasts while its line (open or done) is in the file; once
    # the operator deletes the line, the same text may be added afresh.
    for row in core.conn.execute(
        "SELECT key FROM kv WHERE key LIKE ?", (DONE + "%",)
    ).fetchall():
        if row["key"][len(DONE) :] not in file_fps:
            core.set_kv(row["key"], None)
    return res


def tick_finished(core: Core, config: Any, path: Path | None = None) -> list[str]:
    """Tick the open line of every finished item (only that line is
    rewritten, from the file as it is now: edits made while the task ran
    are kept). Returns the ticked item ids."""
    path = path or bucket_path(config)
    snapshot = {i.id: i for i in backlog.items(core)}
    finished = {
        fp: item_id
        for fp, item_id in _mappings(core).items()
        if item_id in snapshot and snapshot[item_id].state == "finished"
    }
    if not finished:
        return []
    ticked: list[str] = []
    max_line = config.settings.improve.bucket_max_line

    def tick(text: str) -> str | None:
        ticked.clear()
        raw_lines = text.splitlines(keepends=True)
        for line in parse(text, max_line):
            if line.done or line.fingerprint not in finished:
                continue
            raw = raw_lines[line.number - 1]
            raw_lines[line.number - 1] = raw.replace("- [ ]", "- [x]", 1)
            if finished[line.fingerprint] not in ticked:
                ticked.append(finished[line.fingerprint])
        return "".join(raw_lines) if ticked else None

    modify(path, tick)
    # The line is ticked or gone: the mapping is spent, and the fingerprint is
    # remembered so a stale save that re-opens the line does not re-run it.
    with core.tx():
        for fp, item_id in finished.items():
            core.conn.execute("DELETE FROM kv WHERE key = ?", (KEY + fp,))
            core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (DONE + fp, item_id, core.now()),
            )
    return ticked
