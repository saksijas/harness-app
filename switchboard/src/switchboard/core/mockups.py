# mockups Task 2
"""Design mockups an agent names in a question or a plan.

The convention (no tool schema changes): an agent writes a self-contained
SVG, PNG or HTML file to `.switchboard/mockups/<name>` in its worktree and
names that worktree-relative path in text it already sends:

- a decision (`body["questions"]`): a path in option k of question i (its
  `preview` or `description`) is that option's mockup, slot (i, k); a path in
  the question's `question` or `header` is the question's, slot (i, None);
- a routine question: a path in `question` or `context` is slot
  (None, None), one in `options[k]` is (None, k);
- a plan: paths in plan.md, in order of first appearance, slot (None, None).

`<name>` is a plain file name (`REF_RE`): no sub-folder, no `..`, no
absolute path. A mention that names anything else in the folder (`../x.svg`,
`sub/x.svg`, `/abs/.switchboard/mockups/x.svg`, `x.gif`) is a mockup with a
`problem`, never read. A mention of the folder alone is nothing.

Core copies each named file once, when the question is raised or the plan
accepted (`snapshot`), so what the operator sees is what the agent asked
about, whatever the worktree holds later. The worker owns every inode under
`.switchboard/`, so the file is read with outputs.read_under (O_NOFOLLOW at
every level, a regular file with one link, O_NONBLOCK, at most MAX_BYTES + 1
read). Its type comes from its bytes and must agree with its extension.
Limits per question or plan: MAX_FILES distinct files read, MAX_BYTES each,
MAX_TOTAL in all; anything past them is a `problem`, never an exception.

The bytes are kept content-addressed in `Settings.mockups_dir` (0700, the
daemon's state dir; never readable by workers) as `<sha256>`, written to a
`.part` file O_EXCL and renamed; served only through `read_verified`. The
agent's question body is never changed: the rows live in table `mockups`
(migration 23) and the read models join them.
"""

import contextlib
import hashlib
import logging
import os
import re
import shutil  # 031 Task 3 correction 2
import stat
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.core.models import Mockup, Question
from switchboard.core.worktrees import SWITCHBOARD_DIR

if TYPE_CHECKING:
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

MAX_FILES = 8
MAX_BYTES = 2 * 1024 * 1024
MAX_TOTAL = 8 * 1024 * 1024
# Rows per question or plan, problems included (an agent naming a thousand
# bad paths gets the first ones shown).
MAX_ROWS = 24
KINDS = ("svg", "png", "html")
DIR = "mockups"
REL = f"{SWITCHBOARD_DIR}/{DIR}/"
REF_RE = re.compile(
    r"\.switchboard/mockups/([A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(svg|png|html))"
)
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(svg|png|html)")
_OTHER_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[A-Za-z0-9]{1,10}")
# A mention: whatever path sits before `.switchboard/mockups/` and whatever
# follows it, up to a space or a quote, bracket or Markdown delimiter.
_MENTION = re.compile(
    r"(?P<pre>[^\s\"'`<>()\[\]{}|*]*)\.switchboard/mockups/"
    r"(?P<rest>[^\s\"'`<>()\[\]{}|*,;]*)"
)
_TRAILING = ".:!?"
NAME_SHOWN = 100
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ID_RE = re.compile(r"^mk_[0-9a-f]{12}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

NOT_PLAIN = f"not a plain file name in {REL}"
ONLY_KINDS = "only .svg, .png and .html files are shown"
TOO_MANY = f"more than {MAX_FILES} mockups in one question"
TOO_LARGE = f"larger than {MAX_BYTES // (1024 * 1024)} MB"
OVER_TOTAL = f"over the {MAX_TOTAL // (1024 * 1024)} MB total for one question"
MISSING = "the file does not exist"

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Unverified(Exception):
    """The stored copy is missing, not a plain file, or not the bytes its row
    records (the message is the reason)."""


@dataclass(frozen=True)
class Ref:
    """One mention: a file `name` for slot (slot_q, slot_o), or a `problem`
    (then `name` is what the agent wrote, cut, and nothing is read)."""

    name: str
    slot_q: int | None
    slot_o: int | None
    problem: str | None = None


@dataclass(frozen=True)
class Snap:
    """A Ref after the snapshot: kind, size and sha256 of the copy Core
    kept, or a `problem`."""

    name: str
    slot_q: int | None
    slot_o: int | None
    kind: str | None
    size: int
    sha256: str | None
    problem: str | None


# --- references --------------------------------------------------------------


def _shown(text: str) -> str:
    """Agent text as a row's name: no control or format characters, cut."""
    clean = "".join(c for c in text if not unicodedata.category(c).startswith("C"))
    return clean[:NAME_SHOWN] or "?"


def _mentions(text: Any, slot_q: int | None, slot_o: int | None) -> list[Ref]:
    if not isinstance(text, str) or ".switchboard/mockups/" not in text:
        return []
    out: list[Ref] = []
    for m in _MENTION.finditer(text):
        pre, rest = m["pre"], m["rest"].rstrip(_TRAILING)
        if pre and not pre.endswith("/") and re.search(r"[\w.-]$", pre):
            continue  # part of another name (`my.switchboard/mockups/...`)
        if not rest:
            continue  # the folder itself
        if not NAME_RE.fullmatch(rest):
            problem = ONLY_KINDS if _OTHER_TYPE.fullmatch(rest) else NOT_PLAIN
            out.append(Ref(_shown(rest), slot_q, slot_o, problem))
        elif pre.endswith("/"):
            problem = f"name it as {REL}{rest}, relative to the worktree"
            out.append(Ref(rest, slot_q, slot_o, problem))
        else:
            out.append(Ref(rest, slot_q, slot_o))
    return out


def extract_refs(kind: str, body: dict[str, Any] | str | None) -> list[Ref]:
    """The mentions in a question body (`decision`, `routine`) or plan.md
    text (`plan`), in order, each (name, slot) once."""
    found: list[Ref] = []
    if kind == "plan":
        found = _mentions(body, None, None)
    elif kind == "decision" and isinstance(body, dict):
        items = body.get("questions")
        for i, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            found += _mentions(item.get("question"), i, None)
            found += _mentions(item.get("header"), i, None)
            options = item.get("options")
            for k, option in enumerate(options if isinstance(options, list) else []):
                if isinstance(option, dict):
                    found += _mentions(option.get("preview"), i, k)
                    found += _mentions(option.get("description"), i, k)
    elif kind == "routine" and isinstance(body, dict):
        found = _mentions(body.get("question"), None, None)
        found += _mentions(body.get("context"), None, None)
        options = body.get("options")
        for k, option in enumerate(options if isinstance(options, list) else []):
            found += _mentions(option, None, k)
    return list(dict.fromkeys(found))[:MAX_ROWS]


# --- the bytes -----------------------------------------------------------------


def _text(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


_PROLOGUE = re.compile(
    r"\s*(?:<\?xml[^>]*\?>|<!--.*?-->|<!DOCTYPE\s+svg[^\[>]*>)", re.S | re.I
)


def is_svg(text: str) -> bool:
    """The first element after an optional XML declaration, comments or a
    doctype (without an internal subset: no entities) is `<svg`."""
    text = text.removeprefix("﻿")
    at = 0
    while m := _PROLOGUE.match(text, at):
        at = m.end()
    rest = text[at:].lstrip()
    return rest.startswith("<svg") and rest[4:5] in (" ", "\t", "\n", "\r", ">", "/")


def sniff(data: bytes) -> str | None:
    """The kind the bytes are: png magic; UTF-8 without NUL whose first
    element is <svg; any other UTF-8 without NUL is html."""
    if data.startswith(PNG_MAGIC):
        return "png"
    text = _text(data)
    if text is None:
        return None
    return "svg" if is_svg(text) else "html"


def _kind_problem(ext: str, data: bytes) -> str | None:
    """None when the bytes are a valid `ext` file (an .html may hold an SVG
    document: it is HTML that browsers render)."""
    got = sniff(data)
    if got == ext or (ext == "html" and got == "svg"):
        return None
    return f"not a valid {ext} file"


# --- the store -----------------------------------------------------------------


def _open_store(store: Path) -> int:
    """A no-follow fd on the store, created 0700 if missing."""
    if not os.path.lexists(store):
        store.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(store, 0o700)
    try:
        fd = os.open(store, _DIR_FLAGS)
    except OSError as exc:
        raise OSError(f"{store} is not a plain directory; refusing to use it") from exc
    if os.fstat(fd).st_mode & 0o077:
        os.fchmod(fd, 0o700)
    return fd


def _holds(dfd: int, name: str, sha256: str, size: int) -> bool:
    try:
        fd = os.open(name, _READ_FILE, dir_fd=dfd)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != size:
            return False
        return hashlib.sha256(f.read(size + 1)).hexdigest() == sha256


def keep(store: Path, data: bytes, sha256: str, suffix: str = "") -> None:
    """Write `data` as `<store>/<sha256><suffix>` unless a good copy is
    there (a missing or changed one is replaced). Blocking."""
    name = sha256 + suffix
    dfd = _open_store(store)
    try:
        if _holds(dfd, name, sha256 if not suffix else _sha(data), len(data)):
            return
        part = f".{sha256[:16]}.{uuid.uuid4().hex[:8]}.part"
        fd = os.open(part, _NEW_FILE, 0o600, dir_fd=dfd)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(part, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_stored(store: Path, name: str, size_cap: int) -> bytes | None:
    """`<store>/<name>` when it is a plain file of at most `size_cap` bytes
    (the render cache), else None. Blocking."""
    try:
        dfd = os.open(store, _DIR_FLAGS)
    except OSError:
        return None
    try:
        fd = os.open(name, _READ_FILE, dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > size_cap:
            return None
        return f.read(size_cap + 1)


def read_verified(store: Path, row: Mockup) -> bytes:
    """The stored bytes of `row`, opened without following a symlink; a
    regular file with one link and the size and sha256 the row records.
    Unverified otherwise (blocking)."""
    if row.sha256 is None or not SHA_RE.fullmatch(row.sha256):
        raise Unverified("this mockup has no stored copy")
    try:
        dfd = os.open(store, _DIR_FLAGS)
    except FileNotFoundError as exc:
        raise Unverified("the stored copy is missing") from exc
    except OSError as exc:
        raise Unverified("the store is not a plain directory") from exc
    try:
        try:
            fd = os.open(row.sha256, _READ_FILE, dir_fd=dfd)
        except FileNotFoundError as exc:
            raise Unverified("the stored copy is missing") from exc
        except OSError as exc:
            raise Unverified("the stored copy is not a plain file") from exc
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise Unverified("the stored copy is not a plain file")
        if st.st_size != row.size:
            raise Unverified("the stored copy changed (size)")
        data = f.read(row.size + 1)
    if len(data) != row.size or _sha(data) != row.sha256:
        raise Unverified("the stored copy changed (sha256)")
    return data


# --- the snapshot --------------------------------------------------------------


def _read_one(worktree: Path, name: str) -> tuple[bytes | None, str | None]:
    """(bytes, None), or (None, the problem)."""
    from switchboard.workflow import outputs

    try:
        data, _ = outputs.read_under(worktree, (SWITCHBOARD_DIR, DIR), name, MAX_BYTES)
    except outputs.OutputTooLarge:
        return None, TOO_LARGE
    except outputs.OutputMissing:
        return None, MISSING
    except outputs.OutputRejected as exc:
        return None, str(exc)
    except (OSError, ValueError) as exc:
        log.warning("mockup %s in %s could not be read: %r", name, worktree, exc)
        return None, "the file could not be read"
    ext = name.rsplit(".", 1)[1]
    if problem := _kind_problem(ext, data):
        return None, problem
    return data, None


def snapshot(
    worktree: Path,
    refs: list[Ref],
    store: Path | None,
    *,
    staged: dict[str, bytes] | None = None,  # 031 Task 3 correction
) -> list[Snap]:
    """Read and keep each referenced file once (blocking; never raises for
    anything the worker controls: a bad file is a Snap with a problem).
    031 Task 3 correction: with `staged`, nothing is written; each file's
    bytes go there by sha256 for `publish` (`store` is then unused)."""
    files: dict[str, tuple[str | None, int, str | None, str | None]] = {}
    total = 0
    out: list[Snap] = []
    for ref in refs[:MAX_ROWS]:
        if ref.problem is not None:
            out.append(
                Snap(ref.name, ref.slot_q, ref.slot_o, None, 0, None, ref.problem)
            )
            continue
        if ref.name not in files:
            if sum(1 for f in files.values() if f[3] != TOO_MANY) >= MAX_FILES:
                files[ref.name] = (None, 0, None, TOO_MANY)
            else:
                data, problem = _read_one(worktree, ref.name)
                if data is not None and total + len(data) > MAX_TOTAL:
                    data, problem = None, OVER_TOTAL
                if data is None:
                    files[ref.name] = (None, 0, None, problem)
                else:
                    total += len(data)
                    sha = _sha(data)
                    # 031 Task 3 correction: staged, or kept at once
                    if staged is not None:
                        staged[sha] = data
                    else:
                        assert store is not None
                        keep(store, data, sha)
                    # end 031 Task 3 correction
                    kind = ref.name.rsplit(".", 1)[1]
                    files[ref.name] = (kind, len(data), sha, None)
        kind, size, sha, problem = files[ref.name]
        out.append(Snap(ref.name, ref.slot_q, ref.slot_o, kind, size, sha, problem))
    return out


def names_any(kind: str, body: Any) -> bool:
    """Whether `body` names any mockup (pure: no file is touched; never
    raises)."""
    try:
        return bool(extract_refs(kind, body))
    except Exception:
        log.exception("could not read the mockup references of a %s", kind)
        return False


def take(worktree: str | Path | None, kind: str, body: Any, store: Path) -> list[Snap]:
    """The snapshot of what `body` (a question body, or plan.md's text)
    names in `worktree`: [] with no worktree or no reference. Blocking;
    never raises (a failure is logged: the question or plan goes on)."""
    if not worktree:
        return []
    try:
        refs = extract_refs(kind, body)
        if not refs:
            return []
        return snapshot(Path(worktree), refs, store)
    except Exception:
        log.exception("the mockups of a %s in %s could not be copied", kind, worktree)
        return []


# 031 Task 3 correction (vd_1090b5964470/p1): a snapshot staged in memory and
# published only once the row that names it is committed, so a request that
# is refused (or loses a race) writes nothing to the store.
@dataclass(frozen=True)
class Staged:
    snaps: list[Snap]
    files: dict[str, bytes]  # sha256 -> bytes, not kept yet


def stage(worktree: str | Path | None, kind: str, body: Any) -> Staged:
    """`take` without writing: the Snaps and the checked bytes. Blocking;
    never raises (a failure is logged and stages nothing)."""
    if not worktree:
        return Staged([], {})
    try:
        refs = extract_refs(kind, body)
        if not refs:
            return Staged([], {})
        files: dict[str, bytes] = {}
        return Staged(snapshot(Path(worktree), refs, None, staged=files), files)
    except Exception:
        log.exception("the mockups of a %s in %s could not be read", kind, worktree)
        return Staged([], {})


def publish(store: Path, staged: Staged) -> None:
    """Keep each staged file (content-addressed: a copy another row holds is
    left as it is; nothing is ever removed). Blocking."""
    for sha, data in staged.files.items():
        keep(store, data, sha)


# 031 Task 3 correction 2 (vd_8f8cf6b8d60c/p1): the staged bytes are held on
# disk beside the store before the question commits, so a crash or a failed
# write before `publish` loses nothing: startup replays what a row names.
HELD = "mockups-held"


def hold(store: Path, staged: Staged) -> Path | None:
    """A durable copy of each staged file, in its own dir under
    `<store>/../mockups-held`; None when nothing is staged. Blocking."""
    if not staged.files:
        return None
    held = store.parent / HELD / uuid.uuid4().hex
    os.close(_open_store(held.parent))
    try:
        for sha, data in staged.files.items():
            keep(held, data, sha)
    except BaseException:
        release(held)
        raise
    return held


def release(held: Path | None) -> None:
    if held is not None:
        shutil.rmtree(held, ignore_errors=True)


def publish_held(store: Path, staged: Staged, held: Path | None) -> None:
    """`publish`, then drop the held copy. A failed write keeps it for
    `replay_held`. Blocking."""
    publish(store, staged)
    release(held)


def held_shas(store: Path) -> set[str]:
    """Every sha256 a held dir holds. Blocking."""
    root = store.parent / HELD
    if not root.is_dir():
        return set()
    return {
        p.name for d in root.iterdir() if d.is_dir() for p in d.iterdir()
        if SHA_RE.fullmatch(p.name)
    }  # fmt: skip


def replay_held(store: Path, wanted: set[str]) -> None:
    """Startup: keep each held file a committed row names (`wanted`) whose
    bytes still hash to its name, then drop its dir; a dir no row names is
    a rolled-back request's and goes. A failed write keeps the dir for the
    next start. Blocking; never raises."""
    root = store.parent / HELD
    if not root.is_dir():
        return
    for held in [d for d in root.iterdir() if d.is_dir()]:
        done = True
        for name in sorted(n.name for n in held.iterdir()):
            if name not in wanted or not SHA_RE.fullmatch(name):
                continue
            data = read_stored(held, name, MAX_BYTES)
            if data is None or _sha(data) != name:
                log.warning("held mockup %s in %s changed; not kept", name, held)
                continue
            try:
                keep(store, data, name)
            except Exception:
                log.exception("held mockup %s could not be kept", name)
                done = False
        if done:
            release(held)


# end 031 Task 3 correction

# --- the read side -------------------------------------------------------------


def for_plan(core: "Core", output_id: str) -> list[Mockup]:
    """A plan version's mockups: an agent version's own; an operator's edit
    shows the newest agent version's at or before it."""
    row = core.conn.execute(
        "SELECT o.id, o.author, o.version, s.workflow_id FROM step_outputs o"
        " JOIN workflow_steps s ON s.id = o.step_id WHERE o.id = ? AND o.kind = 'plan'",
        (output_id,),
    ).fetchone()
    if row is None:
        return []
    if row["author"] != "agent":
        agent = core.conn.execute(
            "SELECT o.id FROM step_outputs o JOIN workflow_steps s"
            " ON s.id = o.step_id WHERE s.workflow_id = ? AND o.kind = 'plan'"
            " AND o.author = 'agent' AND o.status = 'accepted'"
            " AND o.version <= ? ORDER BY o.version DESC, o.rowid DESC LIMIT 1",
            (row["workflow_id"], row["version"] or 0),
        ).fetchone()
        if agent is None:
            return []
        output_id = agent["id"]
    return core.mockups_for("plan_output", output_id)


def for_question(core: "Core", q: Question) -> list[Mockup]:
    """A run question's own mockups; a plan gate's are its plan's."""
    if q.run_id is not None:
        return core.mockups_for("question", q.id)
    # 031 Task 3 (B-R34): a composed task's plan approval keeps its own.
    if q.kind == "approval" and q.body.get("compose") == "plan":
        return core.mockups_for("question", q.id)
    # end 031 Task 3
    plan_id = q.body.get("plan_output_id")
    if (
        q.kind == "approval"
        and q.body.get("gate") == "plan"
        and isinstance(plan_id, str)
    ):
        return for_plan(core, plan_id)
    return []


def caption(q: Question | None, m: Mockup) -> str:
    """What a mockup is called on Telegram: its option's label, else the
    decision question's header, else its file name."""
    body = q.body if q is not None else {}
    try:
        if q is not None and q.kind == "decision" and m.slot_q is not None:
            item = body["questions"][m.slot_q]
            if m.slot_o is not None:
                return str(item["options"][m.slot_o]["label"])
            if isinstance(item.get("header"), str) and item["header"].strip():
                return item["header"]
        if q is not None and q.kind == "routine" and m.slot_o is not None:
            return str(body["options"][m.slot_o])
    except (KeyError, IndexError, TypeError):
        pass
    return m.name


# end mockups Task 2
