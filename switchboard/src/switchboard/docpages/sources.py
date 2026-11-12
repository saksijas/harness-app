"""Which docs get pages, and what each page is made from (087 T7; spec §1,
R2-R6, R10).

A **doc** is one source at one version: a composed task's kept plan copy
(`task.plan_saved`, read after the kv cursor `doc_pages.cursor`), or a jam
output version that reached `published` or `sent` and has no rows yet.

- :func:`new_docs` finds them. It never writes; the job enqueues.
- :func:`read_doc` gives a doc's text at its commit: the plan copy and the
  first spec it names under the repo's `specs_dir` (R4), or the jam output.
- :func:`named_files` gives the files a doc names, read at the doc's commit:
  at most 20 files and 200 KB in all, text only, regular blobs only (R10).

Blocking git runs in a thread. A doc whose task, jam or repo is gone is
skipped with a log line, and the cursor still moves past it, so one bad row
never stalls the rest.
"""

import asyncio
import hashlib
import json
import logging
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.compose import plan_scope
from switchboard.config import Config, RepoConfig, repo_doc_pages
from switchboard.core import plan_keep
from switchboard.core.service import Core
from switchboard.workflow import gitops, plan_paths

log = logging.getLogger(__name__)

CURSOR_KEY = "doc_pages.cursor"
SINCE_KEY = (
    "doc_pages.since"  # jam outputs made before the job first ran wait for Make pages
)
EVENT_KIND = "task.plan_saved"
JAM_SEEN_KEY = "doc_pages.jam_seen."  # versions looked at that got no rows
EVENTS_MAX = 200  # events read per tick
JAMS_MAX = 50  # jam output versions looked at per tick
SPEC_MAX = 1024 * 1024  # R4
FILES_MAX = 20  # R10
FILES_BYTES = 200 * 1024  # R10
DOC_KINDS = ("spec", "plan", "note", "roadmap")


@dataclass(frozen=True)
class Doc:
    """One source at one version (R2). `doc_path` is the doc's repo path
    (the plan's, or the jam output's); `spec_path` is the spec a plan names
    (R4), None otherwise; `copy` is the kept plan copy; `markdown` the jam
    output's text."""

    source_kind: str  # plan | jam
    source_id: str  # task_id | output_id
    version: str  # plan stamp | jam version
    repo: str
    base_sha: str
    doc_kind: str  # spec | plan | note | roadmap
    title: str
    doc_sha256: str
    doc_path: str
    spec_path: str | None = None
    copy: str | None = None
    markdown: str | None = None
    jam_id: str | None = None
    task_id: str | None = None
    made_at: str = ""  # the version's date (YYYY-MM-DD)

    @property
    def doc_id(self) -> str:
        return f"{self.source_kind}:{self.source_id}:{self.version}"


@dataclass(frozen=True)
class DocText:
    """The doc's text parts as (repo path, text), the spec before the plan."""

    parts: tuple[tuple[str, str], ...]
    named: tuple[str, ...] = field(default=())


# --- reading the repo (blocking) -------------------------------------------------


def _regular_blob(repo: RepoConfig, sha: str, path: str) -> bool:
    """`path` at `sha` is a regular file (mode 100644 or 100755), not a
    symlink, a submodule or a tree."""
    code, out, _ = gitops._git_raw(
        repo, ["ls-tree", "-z", gitops._sha(sha), "--", path]
    )
    if code != 0 or not out:
        return False
    entry = out.split("\0", 1)[0]
    meta, _, name = entry.partition("\t")
    parts = meta.split()
    return (
        name == path and len(parts) == 3 and parts[1] == "blob"
        and parts[0] in ("100644", "100755")
    )  # fmt: skip


def _blob_text(repo: RepoConfig, sha: str, path: str, cap: int) -> str | None:
    """The text of a regular blob at `sha` (None: missing, not regular,
    over `cap` bytes, binary or not UTF-8). Never raises."""
    try:
        if cap <= 0 or not _regular_blob(repo, sha, path):
            return None
        return gitops.show_at(repo, sha, path, cap)
    except Exception as exc:  # WorktreeError, OSError, ValueError, ...
        log.info(
            "doc pages: %s at %s not read (%s)", path, sha[:12], type(exc).__name__
        )
        return None


def _paths_in(text: str) -> list[str]:
    """The plain file paths `text` names in backticks, in order, by
    `plan_scope.extract`'s rules (folders and globs are not files)."""
    files = plan_scope.extract(text).files
    out: list[str] = []
    for m in plan_scope._TOKEN.finditer(text[: plan_scope.MAX_TEXT]):
        p = plan_scope._pattern(m.group(1))
        if p is not None and p in files and p not in out:
            out.append(p)
    return out


def specs_dir(repo: RepoConfig, sha: str) -> str:
    """The repo's specs folder at `sha` (its AGENTS.md or CLAUDE.md rule),
    else docs/superpowers/specs."""
    paths = plan_paths.resolve_plan_paths(repo, sha)
    return (paths.specs_dir or plan_paths.SUPERPOWERS_DIR).rstrip("/")


def named_spec(repo: RepoConfig, sha: str, plan_text: str) -> tuple[str, str] | None:
    """(path, text) of the first spec the plan names under the repo's
    `specs_dir`, read at the plan commit (R4: at most 1 MiB, a regular blob).
    Only the first such path is tried."""
    folder = specs_dir(repo, sha) + "/"
    for p in _paths_in(plan_text):
        if p.startswith(folder) and p.endswith(".md"):
            text = _blob_text(repo, sha, p, SPEC_MAX)
            return (p, text) if text is not None else None
    return None


def named_files(
    repo: RepoConfig, commit: str, texts: Iterable[str], skip: Iterable[str] = ()
) -> list[tuple[str, str]]:
    """(path, text) of the files the doc's texts name, read at `commit`: at
    most FILES_MAX files and FILES_BYTES in all, in the order they are named.
    A file that is missing, binary, not a regular blob or over the budget
    left is left out (R10). Blocking."""
    if not gitops.HEX40.fullmatch(commit or ""):
        return []
    done = set(skip)
    out: list[tuple[str, str]] = []
    left = FILES_BYTES
    for text in texts:
        for p in _paths_in(text):
            if p in done or len(out) >= FILES_MAX or left <= 0:
                continue
            done.add(p)
            body = _blob_text(repo, commit, p, left)
            if body is None:
                continue
            out.append((p, body))
            left -= len(body.encode("utf-8"))
    return out


# --- the kept plan copy ----------------------------------------------------------


def _read_copy(path: Path) -> bytes:
    """The kept plan copy's bytes, opened without following a symlink, a
    regular file with one link (the plan_keep rules). Raises OSError."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError("the plan copy is not a plain file")
        limit = plan_keep.MAX_PLAN_BYTES + len(plan_keep.TRUNCATION_MARKER)
        return f.read(limit + 1)[:limit]


def _copy_path(config: Config, task_id: str, kept: str) -> Path | None:
    """The kept copy the event names, only when it is a plan copy of this
    task in the state dir (never a path an event could point elsewhere)."""
    name = Path(kept).name
    if not plan_keep.SAVED_NAME.fullmatch(name):
        return None
    try:
        folder = plan_keep.task_plans_dir(config.settings.db_path.parent, task_id)
    except ValueError:
        return None
    return folder / name


def version_of_copy(name: str) -> str:
    """`plan-20261112T101500Z-2.md` -> `20261112T101500Z-2` (R2's stamp)."""
    return name.removeprefix("plan-").removesuffix(".md")


def _stamp_date(version: str) -> str:
    v = version[:8]
    return f"{v[:4]}-{v[4:6]}-{v[6:8]}" if v.isdigit() else ""


def _sha_of(*texts: str) -> str:
    h = hashlib.sha256()
    for t in texts:
        data = t.encode("utf-8", errors="surrogatepass")
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


async def _plan_doc(
    core: Core, config: Config, task_id: str, data: dict[str, Any]
) -> Doc | None:
    """The doc of one `task.plan_saved` event, or None (not a composed plan,
    the task or repo gone, the copy unreadable). Its git reads run in a
    thread; the database is read on the loop."""
    commit = str(data.get("plan_commit") or "")
    plan_ref = str(data.get("plan_ref") or "")
    if not gitops.HEX40.fullmatch(commit) or ":" not in plan_ref:
        return None  # a plan-mode run's copy: no commit to read the spec at
    row = core.conn.execute(
        "SELECT title, repo FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        log.info("doc pages: task %s is gone; its plan is skipped", task_id)
        return None
    try:
        repo = config.repo(str(row["repo"]))
    except KeyError:
        log.info("doc pages: repo %s is gone; task %s skipped", row["repo"], task_id)
        return None
    path = _copy_path(config, task_id, str(data.get("path") or ""))
    if path is None:
        log.info("doc pages: task %s's plan copy is not a kept copy", task_id)
        return None
    try:
        plan_text = _read_copy(path).decode("utf-8", errors="replace")
    except OSError as exc:
        log.info("doc pages: task %s's plan copy not read (%s)", task_id, exc)
        return None
    if not repo.path.is_dir():
        log.info(
            "doc pages: repo %s has no clone; task %s skipped", repo.alias, task_id
        )
        return None
    spec = await asyncio.to_thread(named_spec, repo, commit, plan_text)
    version = version_of_copy(path.name)
    doc_path = plan_ref.partition(":")[2]
    return Doc(
        source_kind="plan", source_id=task_id, version=version, repo=repo.alias,
        base_sha=commit, doc_kind="spec" if spec else "plan",
        title=str(row["title"]),
        doc_sha256=_sha_of(plan_text, *(spec or ())),
        doc_path=doc_path, spec_path=spec[0] if spec else None, copy=str(path),
        task_id=task_id, made_at=_stamp_date(version),
    )  # fmt: skip


def _jam_doc(r: Any) -> Doc:
    return Doc(
        source_kind="jam", source_id=str(r["output_id"]), version=str(r["version"]),
        repo=str(r["repo"]), base_sha=str(r["base_sha"] or ""),
        doc_kind=str(r["kind"]), title=str(r["title"]),
        doc_sha256=_sha_of(str(r["markdown"])),
        doc_path=str(r["path"] or f"{r['slug']}.md"), markdown=str(r["markdown"]),
        jam_id=str(r["jam_id"]), task_id=str(r["task_id"]),
        made_at=str(r["created_at"])[:10],
    )  # fmt: skip


def wanted(config: Config, doc: Doc) -> bool:
    """R6 and `kinds`: the repo opted in and the doc's kind gets pages."""
    return repo_doc_pages(config, doc.repo) and (
        doc.doc_kind in config.settings.doc_pages.kinds
    )


def init_cursor(core: Core) -> None:
    """The first run starts at the newest event: plans saved before the
    flag was on get pages only through Make pages (R23). Jam outputs made
    before then wait the same way."""
    if core.get_kv(CURSOR_KEY) is None:
        with core.tx():
            core.set_kv_tx(CURSOR_KEY, str(core.last_event_id()))
            core.set_kv_tx(SINCE_KEY, core.now())


def _cursor(core: Core) -> int:
    try:
        return int(core.get_kv(CURSOR_KEY) or "0")
    except ValueError:
        return core.last_event_id()  # an unreadable cursor never replays history


def _jam_rows(core: Core, config: Config) -> list[Any]:
    """The published or sent jam output versions that may get pages: in an
    opted-in repo, of a wanted kind, with no rows and not already looked at
    (`mark_jam_seen`). The filters are in the query, so versions that never
    get rows cannot fill the window (review I2)."""
    since = core.get_kv(SINCE_KEY) or ""
    repos = [r.alias for r in config.repos if repo_doc_pages(config, r.alias)]
    kinds = [k for k in config.settings.doc_pages.kinds if k in DOC_KINDS]
    if not repos or not kinds:
        return []
    marks = lambda xs: ",".join("?" * len(xs))  # noqa: E731
    return core.conn.execute(
        "SELECT o.output_id, o.version, o.kind, o.title, o.slug, o.markdown,"
        " o.path, o.created_at, j.jam_id, j.repo, j.base_sha, j.task_id"
        " FROM jam_outputs o JOIN jams j ON j.jam_id = o.jam_id"
        " WHERE o.status IN ('published', 'sent') AND o.created_at >= ?"
        f" AND j.repo IN ({marks(repos)}) AND o.kind IN ({marks(kinds)})"
        " AND NOT EXISTS (SELECT 1 FROM doc_pages d WHERE d.source_kind = 'jam'"
        " AND d.source_id = o.output_id AND d.version = CAST(o.version AS TEXT))"
        " AND NOT EXISTS (SELECT 1 FROM kv WHERE kv.key = ? || o.output_id"
        " || ':' || o.version)"
        " ORDER BY o.created_at, o.rowid LIMIT ?",
        (since, *repos, *kinds, JAM_SEEN_KEY, JAMS_MAX),
    ).fetchall()


def mark_jam_seen(core: Core, doc: Doc) -> None:
    """A jam output version that got no rows (the bytes of an earlier
    version, R2, or a failed enqueue) is not looked at again; Make pages
    still reaches it."""
    core.set_kv(f"{JAM_SEEN_KEY}{doc.source_id}:{doc.version}", core.now())


async def new_docs(
    core: Core, config: Config, cursor: int | None = None
) -> tuple[list[Doc], int]:
    """(docs, cursor): the plan versions saved after `cursor` (default: the
    kv cursor) and the published or sent jam output versions with no rows,
    oldest first. Docs of repos not opted in, or kinds not in `kinds`, are
    left out (R6). The caller stores the cursor once it has enqueued."""
    after = _cursor(core) if cursor is None else cursor
    rows = core.conn.execute(
        "SELECT id, subject_id, data_json FROM events WHERE id > ? AND kind = ?"
        " ORDER BY id LIMIT ?",
        (after, EVENT_KIND, EVENTS_MAX),
    ).fetchall()
    # no await between the read and this: the cursor never skips an event
    new_cursor = (
        int(rows[-1]["id"])
        if len(rows) == EVENTS_MAX
        else max(after, core.last_event_id())
    )
    docs: list[Doc] = []
    for r in rows:
        try:
            data = json.loads(r["data_json"])
            doc = await _plan_doc(core, config, str(r["subject_id"]), data)
        except Exception:
            log.exception(
                "doc pages: event %s skipped: doc lost (use Make pages)", r["id"]
            )
            continue
        if doc is not None and wanted(config, doc):
            docs.append(doc)
    for r in _jam_rows(core, config):
        doc = _jam_doc(r)
        if wanted(config, doc):
            docs.append(doc)
    return docs, new_cursor


# --- a doc's text, at generation time --------------------------------------------


async def doc_of_row(core: Core, config: Config, row: Any) -> Doc | None:
    """The doc a `doc_pages` row belongs to, rebuilt from the row and its
    source. None when the source is gone."""
    if row.source_kind == "plan":
        events = core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'task' AND"
            " subject_id = ? AND kind = ? ORDER BY id",
            (row.source_id, EVENT_KIND),
        ).fetchall()
        for ev in events:
            data = json.loads(ev["data_json"])
            name = Path(str(data.get("path") or "")).name
            if (
                plan_keep.SAVED_NAME.fullmatch(name)
                and version_of_copy(name) == row.version
            ):
                return await _plan_doc(core, config, row.source_id, data)
        return None
    r = core.conn.execute(
        "SELECT o.output_id, o.version, o.kind, o.title, o.slug, o.markdown,"
        " o.path, o.created_at, j.jam_id, j.repo, j.base_sha, j.task_id"
        " FROM jam_outputs o JOIN jams j ON j.jam_id = o.jam_id"
        " WHERE o.output_id = ? AND CAST(o.version AS TEXT) = ?",
        (row.source_id, row.version),
    ).fetchone()
    return _jam_doc(r) if r is not None else None


def read_doc(repo: RepoConfig, doc: Doc) -> DocText:
    """The doc's text: the spec (read at the plan commit, R4) then the plan
    copy, or the jam output's Markdown. Raises OSError when the plan copy is
    gone (blocking)."""
    if doc.source_kind == "jam":
        return DocText(((doc.doc_path, doc.markdown or ""),))
    assert doc.copy is not None
    plan_text = _read_copy(Path(doc.copy)).decode("utf-8", errors="replace")
    parts: list[tuple[str, str]] = []
    if doc.spec_path is not None:
        spec = _blob_text(repo, doc.base_sha, doc.spec_path, SPEC_MAX)
        if spec is not None:
            parts.append((doc.spec_path, spec))
    parts.append((doc.doc_path, plan_text))
    return DocText(tuple(parts))


def doc_files(repo: RepoConfig, doc: Doc, text: DocText) -> list[tuple[str, str]]:
    """The files the doc names, at its commit (a jam's at its base sha)."""
    return named_files(
        repo,
        doc.base_sha,
        [t for _p, t in text.parts],
        skip=[p for p, _t in text.parts],
    )
