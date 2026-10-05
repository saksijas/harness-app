"""M4R Task 8: the worktree hook guard (spec §10, R20, H4).

The agent CLIs load hook definitions from the run's working directory when a
session opens: Claude from `.claude/settings.json` (`setting_sources=
["project"]`; `.claude/settings.local.json` is compared too, defensively),
Codex from `.codex/hooks.json` and the `hooks` table of `.codex/config.toml`.
A builder can write those files, and its NEXT session in the same worktree
would run what it wrote: an agent registering a hook. Before every start or
resume of a run whose cwd is a task's live build workspace (`target`), Core
compares the hook definitions there with the same four paths at the
delivery's base commit (`workflows.start_sha`). Any difference refuses the
start, unless the operator allowed exactly this set for this task
(`hook_allows`, `allow_tx`).

What counts as a hook definition (`HookDef`):
- every entry of a file's `hooks` table: its event, its matcher and the
  whole hook object (a `timeout` or `type` change counts; never cut, unlike
  M3b's setup report, which keeps 300 characters);
- the settings keys whose value the CLI runs as a command (`COMMAND_KEYS`:
  Claude's credential and status helpers; Codex `notify`, and `profiles`,
  which can carry both).
A file that cannot be parsed is one entry bound to its bytes' sha256
(`UNPARSED`). One that cannot be read safely (a symlink at the file or at its
directory, never followed; not a regular file; a hard link; over MAX_FILE)
is an `UNREADABLE` entry: it never equals the base and cannot be allowed,
because there is no content to bind an allow to.

The base is read as raw objects (`git cat-file --batch` under M4's pin:
`_SAFE`, no global or system config, no replace refs, planted commondirs
refused) and every object on the path (commit, root tree, `.claude` /
`.codex` trees, blobs) is hashed against its name. A builder can write
`.git/objects`, and `git rev-list --verify-objects` lets a planted tree (and,
exit 0, a planted blob) through, so a plain read could return the builder's
own content as "the base". A mismatch refuses (fail closed).

Blocking IO (git, files) runs in a thread (`scan`); SQLite stays on the
loop (`check`). `check` never raises: a comparison that cannot be made is a
refusal with a `problem`.
"""

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.workflow import gitops, records

HOOK_FILES = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".codex/config.toml",
)
CLAUDE_COMMAND_KEYS = (
    "apiKeyHelper",
    "awsAuthRefresh",
    "awsCredentialExport",
    "fileSuggestion",
    "gcpAuthRefresh",
    "otelHeadersHelper",
    "proxyAuthHelper",
    "statusLine",
)
COMMAND_KEYS = {
    ".claude/settings.json": CLAUDE_COMMAND_KEYS,
    ".claude/settings.local.json": CLAUDE_COMMAND_KEYS,
    ".codex/hooks.json": (),
    ".codex/config.toml": ("notify", "profiles"),
}
MAX_FILE = 256 * 1024  # agent_setup.MAX_FILE: larger is UNREADABLE
MAX_TREE = 4 * 1024 * 1024  # a commit or tree object read at the base
MAX_SHOWN = 200  # characters of a command in a question body (spec §10)
MAX_LISTED = 50  # hooks listed per question body / allow record
GIT_TIMEOUT = worktrees.GIT_TIMEOUT_SECONDS
UNREADABLE = "(unreadable)"
UNPARSED = "(unparsed)"
MALFORMED = "(malformed)"
MOVED = ".switchboard-moved-"
_HEX40 = gitops.HEX40
_HEX64 = frozenset("0123456789abcdef")


class GuardProblem(Exception):
    """The base could not be read or verified (a refusal, never a pass)."""


@dataclass(frozen=True, order=True)
class HookDef:
    """One hook definition. `spec` (canonical JSON of the whole definition)
    is what is compared; `matcher` and `command` are for people."""

    source: str  # one of HOOK_FILES
    event: str  # the hook event, the settings key, or UNREADABLE/UNPARSED
    spec: str
    matcher: str | None
    command: str

    def shown(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "event": self.event[:MAX_SHOWN],
            "matcher": None if self.matcher is None else self.matcher[:MAX_SHOWN],
            "command": self.command[:MAX_SHOWN],
        }


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    fingerprint: str  # of the worktree's canonical hook set
    base_fingerprint: str | None
    hooks: tuple[HookDef, ...]  # the worktree's whole set
    added: tuple[HookDef, ...]  # in the worktree, not at the base
    removed: tuple[HookDef, ...]  # at the base, not in the worktree
    changed_files: tuple[str, ...]  # HOOK_FILES whose set differs
    allowable: bool  # False: an UNREADABLE entry (nothing to bind to)
    allowed: bool  # ok only because hook_allows has it for this task
    problem: str | None = None  # the comparison could not be made


@dataclass(frozen=True)
class Target:
    """A run's cwd that is its task's live build workspace."""

    workspace_id: str
    worktree: Path
    start_sha: str | None  # the delivery's base; None: refused (no base)


# --- canonical form ----------------------------------------------------------


def _canon(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return " ".join(value)
    if isinstance(value, dict) and isinstance(value.get("command"), str):
        return value["command"]
    return _canon(value)


def canonical(hooks: Iterable[HookDef]) -> list[dict[str, Any]]:
    """The sorted canonical form (source, event, matcher, command, spec)."""
    return [
        {
            "source": h.source,
            "event": h.event,
            "matcher": h.matcher,
            "command": h.command,
            "spec": h.spec,
        }
        for h in sorted(hooks)
    ]


def fingerprint(hooks: Iterable[HookDef]) -> str:
    """sha256 of the canonical JSON."""
    return hashlib.sha256(_canon(canonical(hooks)).encode()).hexdigest()


def _hook_table(source: str, table: Any) -> list[HookDef]:
    """Every entry of a `hooks` table (Claude's shape; Codex's hooks.json and
    config.toml `[hooks]` share it). A shape the walk does not expect is one
    MALFORMED-or-event entry holding it whole (fail closed)."""
    if not isinstance(table, dict):
        spec = _canon({"hooks": table})
        return [HookDef(source, MALFORMED, spec, None, _canon(table))]
    out: list[HookDef] = []
    for event, groups in table.items():
        name = str(event)
        if not isinstance(groups, list):
            out.append(
                HookDef(source, name, _canon({"groups": groups}), None, _text(groups))
            )
            continue
        for group in groups:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(inner, list):
                out.append(
                    HookDef(source, name, _canon({"group": group}), None, _text(group))
                )
                continue
            rest = {k: v for k, v in group.items() if k != "hooks"}
            raw = rest.get("matcher")
            matcher = raw if isinstance(raw, str) or raw is None else _canon(raw)
            for hook in inner:
                spec = _canon({"group": rest, "hook": hook})
                out.append(HookDef(source, name, spec, matcher, _text(hook)))
    return out


def _entries(source: str, doc: dict[str, Any]) -> list[HookDef]:
    out = _hook_table(source, doc["hooks"]) if "hooks" in doc else []
    for key in COMMAND_KEYS[source]:
        if key in doc:
            value = doc[key]
            spec = _canon({"key": key, "value": value})
            out.append(HookDef(source, key, spec, None, _text(value)))
    return out


def _unparsed(source: str, data: bytes) -> HookDef:
    digest = hashlib.sha256(data).hexdigest()
    return HookDef(
        source, UNPARSED, _canon({"unparsed": digest}), None, f"sha256 {digest[:16]}"
    )


def _unreadable(source: str, why: str) -> HookDef:
    return HookDef(source, UNREADABLE, _canon({"unreadable": why}), None, why)


def _parse(source: str, data: bytes) -> list[HookDef]:
    try:
        text = data.decode("utf-8")
        doc = tomllib.loads(text) if source.endswith(".toml") else json.loads(text)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return [_unparsed(source, data)]
    if not isinstance(doc, dict):
        return [_unparsed(source, data)]
    return _entries(source, doc)


# --- the worktree --------------------------------------------------------------


def _read_file(root: Path, rel: str) -> list[HookDef]:
    """One hook file of the worktree, never following a symlink and never
    blocking on a FIFO. Never raises."""
    top = rel.split("/")[0]
    try:
        st = os.lstat(root / top)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [_unreadable(rel, f"{top}: {exc.strerror or exc}")]
    if stat.S_ISLNK(st.st_mode):
        return [_unreadable(rel, f"{top} is a symlink (never followed)")]
    if not stat.S_ISDIR(st.st_mode):
        return []  # no directory: nothing can load from it
    path = root / rel
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [_unreadable(rel, f"{rel}: {exc.strerror or exc}")]
    if stat.S_ISLNK(st.st_mode):
        return [_unreadable(rel, f"{rel} is a symlink (never followed)")]
    if not stat.S_ISREG(st.st_mode):
        return [_unreadable(rel, f"{rel} is not a regular file")]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return [_unreadable(rel, f"{rel} is not a regular file")]
            if st.st_nlink > 1:
                return [_unreadable(rel, f"{rel} is a hard link")]
            if st.st_size > MAX_FILE:
                return [_unreadable(rel, f"{rel} is larger than {MAX_FILE} bytes")]
            data = fh.read(MAX_FILE + 1)
    except OSError as exc:
        return [_unreadable(rel, f"{rel}: {exc.strerror or exc}")]
    if len(data) > MAX_FILE:
        return [_unreadable(rel, f"{rel} is larger than {MAX_FILE} bytes")]
    return _parse(rel, data)


def read_worktree(worktree: Path) -> list[HookDef]:
    """The worktree's hook definitions (blocking file IO; never raises)."""
    out: list[HookDef] = []
    for rel in HOOK_FILES:
        out += _read_file(worktree, rel)
    return out


# --- the base --------------------------------------------------------------------


def _git_bytes(repo: RepoConfig, args: Sequence[str], stdin: bytes = b"") -> bytes:
    """git under M4's pin (the env and refusals of `gitops._git_raw`), raw
    bytes in and out, bounded by GIT_TIMEOUT (the process group is killed).
    GuardProblem on a non-zero exit. Blocking."""
    git_dir = repo.path.absolute() / ".git"
    try:
        worktrees.refuse_planted(git_dir, None)
    except worktrees.WorktreeError as exc:
        raise GuardProblem(str(exc)[:300]) from exc
    env = {
        **os.environ,
        **worktrees.NO_GLOBAL_GIT_CONFIG,
        **worktrees._pinned_env(git_dir, None, None),
    }
    argv = ["git", *worktrees._SAFE, "-C", str(repo.path), *args]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(stdin, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        worktrees._kill_group(proc)  # type: ignore[arg-type]
        raise GuardProblem(f"git {args[0]} timed out after {GIT_TIMEOUT:g}s") from exc
    except BaseException:
        worktrees._kill_group(proc)  # type: ignore[arg-type]
        raise
    if proc.returncode != 0:
        detail = " ".join(err.decode("utf-8", "replace").split())[:300]
        raise GuardProblem(f"git {args[0]} failed: {detail or proc.returncode}")
    return out


def _objects(
    repo: RepoConfig, oids: Sequence[str], cap: int
) -> dict[str, tuple[str, bytes | None]]:
    """{oid: (type, content)}: content None when the object is over `cap`
    (never read). Every object read is hashed against its name."""
    if not oids:
        return {}
    request = "".join(f"{o}\n" for o in oids).encode()
    sizes: dict[str, tuple[str, int]] = {}
    for line in _git_bytes(repo, ["cat-file", "--batch-check"], request).splitlines():
        parts = line.decode("ascii", "replace").split()
        if len(parts) == 2 and parts[1] == "missing":
            raise GuardProblem(f"object {parts[0][:12]} is missing")
        if len(parts) != 3:
            raise GuardProblem("git cat-file answered something unexpected")
        sizes[parts[0]] = (parts[1], int(parts[2]))
    out: dict[str, tuple[str, bytes | None]] = {}
    small = [o for o in dict.fromkeys(oids) if o in sizes and sizes[o][1] <= cap]
    for o in oids:
        if o not in sizes:
            raise GuardProblem(f"object {o[:12]} is missing")
        if sizes[o][1] > cap:
            out[o] = (sizes[o][0], None)
    if not small:
        return out
    data = _git_bytes(
        repo, ["cat-file", "--batch"], "".join(f"{o}\n" for o in small).encode()
    )
    pos = 0
    for oid in small:
        nl = data.find(b"\n", pos)
        header = data[pos:nl].decode("ascii", "replace").split() if nl >= 0 else []
        if len(header) != 3 or header[0] != oid:
            raise GuardProblem("git cat-file answered something unexpected")
        kind, size = header[1], int(header[2])
        body = data[nl + 1 : nl + 1 + size]
        pos = nl + 1 + size + 1
        actual = hashlib.sha1(
            b"%s %d\0" % (kind.encode(), len(body)) + body
        ).hexdigest()
        if len(body) != size or actual != oid:
            raise GuardProblem(
                f"object {oid[:12]} does not match its name (planted in .git/objects?)"
            )
        out[oid] = (kind, body)
    return out


def _tree(data: bytes) -> dict[str, tuple[str, str]]:
    """{name: (mode, oid)} of a raw tree object."""
    out: dict[str, tuple[str, str]] = {}
    i = 0
    try:
        while i < len(data):
            sp = data.index(b" ", i)
            nul = data.index(b"\0", sp)
            if nul + 21 > len(data):
                raise ValueError("short entry")
            name = data[sp + 1 : nul].decode("utf-8", "surrogateescape")
            out[name] = (data[i:sp].decode("ascii"), data[nul + 1 : nul + 21].hex())
            i = nul + 21
    except (ValueError, UnicodeDecodeError) as exc:
        raise GuardProblem("a base tree object is malformed") from exc
    return out


def _one(repo: RepoConfig, oid: str, kind: str) -> bytes:
    got_kind, body = _objects(repo, [oid], MAX_TREE)[oid]
    if got_kind != kind or body is None:
        raise GuardProblem(f"object {oid[:12]} is not a readable {kind}")
    return body


def read_base(repo: RepoConfig, start_sha: str) -> list[HookDef]:
    """The base's hook definitions, every object on the way verified.
    GuardProblem when the base cannot be read or verified. Blocking."""
    if not isinstance(start_sha, str) or not _HEX40.fullmatch(start_sha):
        raise GuardProblem(f"the base {str(start_sha)[:40]!r} is not a 40-hex SHA")
    commit = _one(repo, start_sha, "commit")
    first = commit.split(b"\n", 1)[0].decode("ascii", "replace").split()
    if len(first) != 2 or first[0] != "tree" or not _HEX40.fullmatch(first[1]):
        raise GuardProblem(f"commit {start_sha[:12]} has no tree line")
    root = _tree(_one(repo, first[1], "tree"))
    dirs = {
        d: root[d][1]
        for d in dict.fromkeys(rel.split("/")[0] for rel in HOOK_FILES)
        if d in root and root[d][0] == "40000"
    }
    got = _objects(repo, list(dict.fromkeys(dirs.values())), MAX_TREE)
    subtrees: dict[str, dict[str, tuple[str, str]]] = {}
    for d, oid in dirs.items():
        kind, body = got[oid]
        if kind != "tree" or body is None:
            raise GuardProblem(f"{d} at the base is not a readable tree")
        subtrees[d] = _tree(body)
    wanted: dict[str, str] = {}
    for rel in HOOK_FILES:
        top, name = rel.split("/")
        entry = subtrees.get(top, {}).get(name)
        if entry is not None and entry[0] in ("100644", "100755", "120000"):
            wanted[rel] = entry[1]
    blobs = _objects(repo, list(dict.fromkeys(wanted.values())), MAX_FILE)
    out: list[HookDef] = []
    for rel, oid in wanted.items():
        kind, body = blobs[oid]
        if kind != "blob":
            raise GuardProblem(f"{rel} at the base is not a blob")
        if body is None:  # over MAX_FILE: the worktree side is UNREADABLE too
            out.append(_unparsed(rel, oid.encode()))
            continue
        out += _parse(rel, body)
    return out


def scan(
    repo: RepoConfig, worktree: Path, start_sha: str | None
) -> tuple[list[HookDef], list[HookDef] | None, str | None]:
    """(worktree hooks, base hooks or None, problem). Blocking: run it in a
    thread. Never raises."""
    hooks = read_worktree(worktree)
    if start_sha is None:
        return hooks, None, "the delivery has no base commit to compare with"
    try:
        return hooks, read_base(repo, start_sha), None
    except GuardProblem as exc:
        return hooks, None, str(exc)
    except Exception as exc:  # fail closed, whatever went wrong
        return hooks, None, f"reading the base failed: {type(exc).__name__}"


# --- the verdict -------------------------------------------------------------------


def compare(
    hooks: Sequence[HookDef],
    base: Sequence[HookDef] | None,
    allowed: Iterable[str] = (),
    problem: str | None = None,
) -> GuardResult:
    """Pure. `base` None (with a `problem`): refused."""
    fp = fingerprint(hooks)
    allowable = all(h.event != UNREADABLE for h in hooks)
    if base is None:
        return GuardResult(
            ok=False,
            fingerprint=fp,
            base_fingerprint=None,
            hooks=tuple(sorted(hooks)),
            added=tuple(sorted(hooks)),
            removed=(),
            changed_files=tuple(
                f for f in HOOK_FILES if any(h.source == f for h in hooks)
            ),
            allowable=allowable,
            allowed=False,
            problem=problem or "the base could not be read",
        )
    mine, theirs = Counter(hooks), Counter(base)
    added = tuple(sorted((mine - theirs).elements()))
    removed = tuple(sorted((theirs - mine).elements()))
    changed = {h.source for h in added + removed}
    base_fp = fingerprint(base)
    equal = fp == base_fp and allowable
    allowed_now = not equal and allowable and fp in set(allowed)
    return GuardResult(
        ok=equal or allowed_now,
        fingerprint=fp,
        base_fingerprint=base_fp,
        hooks=tuple(sorted(hooks)),
        added=added,
        removed=removed,
        changed_files=tuple(f for f in HOOK_FILES if f in changed),
        allowable=allowable,
        allowed=allowed_now,
    )


def allowed_fingerprints(core: Core, task_id: str) -> set[str]:
    rows = core.conn.execute(
        "SELECT fingerprint FROM hook_allows WHERE task_id = ?", (task_id,)
    ).fetchall()
    return {r["fingerprint"] for r in rows}


async def check(
    core: Core,
    *,
    task_id: str,
    repo: RepoConfig,
    worktree: Path,
    start_sha: str | None,
) -> GuardResult:
    """The guard: files and git in a thread, the allows on the loop. Never
    raises (a failure is a refusal with a `problem`)."""
    try:
        hooks, base, problem = await asyncio.to_thread(scan, repo, worktree, start_sha)
    except Exception as exc:
        return compare([], None, problem=f"the guard failed: {type(exc).__name__}")
    return compare(hooks, base, allowed_fingerprints(core, task_id), problem)


def target(core: Core, task_id: str, cwd: Path | str) -> Target | None:
    """The task's live build workspace when `cwd` is it (resolved paths), with
    the delivery's base; None: not a build worktree (plan and review
    checkouts, a manual task's worktree), so no guard. SQLite: on the loop."""

    def real(p: Path | str) -> Path:
        try:
            return Path(p).resolve()
        except (OSError, RuntimeError):
            return Path(p).absolute()

    want = real(cwd)
    for ws in records.live_workspaces(core, task_id):
        if ws.kind == "build" and real(ws.path) == want:
            wf = records.workflow_for_task(core, task_id)
            return Target(ws.id, Path(ws.path), wf.start_sha if wf else None)
    return None


# --- what the operator sees ----------------------------------------------------------


def summary(result: GuardResult) -> str:
    """Counts and file names only (the files are HOOK_FILES constants): safe
    for Telegram. Never a command, matcher or event name."""
    if result.problem:
        return f"the hook files could not be compared with the base ({result.problem})"
    files = ", ".join(result.changed_files) or "the hook files"
    text = f"{len(result.added)} added, {len(result.removed)} removed in {files}"
    if not result.allowable:
        text += " (a file that cannot be read safely: restore it, it cannot be allowed)"
    return text


def body_facts(result: GuardResult) -> dict[str, Any]:
    """The question body's facts (the dashboard lists the hooks; Telegram
    shows counts only, T13)."""
    return {
        "hooks": [h.shown() for h in result.added[:MAX_LISTED]],
        "removed": [h.shown() for h in result.removed[:MAX_LISTED]],
        "counts": {"added": len(result.added), "removed": len(result.removed)},
        "files": list(result.changed_files),
        "fingerprint": result.fingerprint,
        "allowable": result.allowable,
        "problem": result.problem,
    }


def allow_entry(result: GuardResult) -> dict[str, Any]:
    """The `allow` plan entry's `hook_allow`: the fingerprint (what binds) and
    the set it stands for, listed for the record."""
    return {
        "fingerprint": result.fingerprint,
        "hooks": [h.shown() for h in result.hooks[:MAX_LISTED]],
        "count": len(result.hooks),
    }


def allow_tx(
    core: Core,
    *,
    task_id: str,
    workflow_id: str | None,
    allow: dict[str, Any],
    question_id: str | None,
    by: str,
) -> str:
    """The operator allows exactly the set `allow["fingerprint"]` names for
    `task_id`: a `hook_allows` row and its `hook_config.allowed` event, in
    the caller's transaction (the answer's). ValueError on a malformed entry."""
    if not core.conn.in_transaction:
        raise AssertionError("needs core.tx()")
    fp = allow.get("fingerprint") if isinstance(allow, dict) else None
    hooks = allow.get("hooks") if isinstance(allow, dict) else None
    if not isinstance(fp, str) or len(fp) != 64 or not set(fp) <= _HEX64:
        raise ValueError("the allow names no sha256 fingerprint")
    if not isinstance(hooks, list):
        raise ValueError("the allow lists no hooks")
    allow_id = new_id("ha")
    core.conn.execute(
        "INSERT INTO hook_allows (id, task_id, fingerprint, hooks_json,"
        " question_id, allowed_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (allow_id, task_id, fp, _canon(hooks), question_id, by, core.now()),
    )
    subject = ("workflow", workflow_id) if workflow_id else ("task", task_id)
    core._event(
        *subject,
        "hook_config.allowed",
        task_id=task_id,
        fingerprint=fp,
        question_id=question_id,
        by=by,
        hooks=int(allow.get("count", len(hooks))),
    )
    return allow_id


# --- restoring ---------------------------------------------------------------------


def _move_aside(path: Path, root: Path) -> str:
    """Rename `path` (a symlink is renamed, never followed) to the first free
    `<path>.switchboard-moved-<n>`; returns that name relative to `root`.
    Never deletes."""
    n = 1
    while os.path.lexists(f"{path}{MOVED}{n}"):
        n += 1
    moved = Path(f"{path}{MOVED}{n}")
    os.rename(path, moved)
    return str(moved.relative_to(root))


def restore(
    repo: RepoConfig, worktree: Path, start_sha: str, files: Sequence[str]
) -> list[str]:
    """Put the hook files back: `git checkout <start_sha> -- <file>` (pinned)
    where the file exists at the base, else move it aside
    (`<file>.switchboard-moved-<n>`); a directory on the way that is a
    symlink or not a directory is moved aside first. Nothing else is touched
    and nothing is deleted. One line per thing done. ValueError for a file
    that is not one of HOOK_FILES. Blocking."""
    bad = [f for f in files if f not in HOOK_FILES]
    if bad:
        raise ValueError(f"not a hook file: {bad[0][:200]!r}")
    sha = gitops._sha(start_sha)
    lines: list[str] = []
    for rel in dict.fromkeys(files):
        top = worktree / rel.split("/")[0]
        if os.path.lexists(top) and (top.is_symlink() or not top.is_dir()):
            moved = _move_aside(top, worktree)
            lines.append(f"moved aside {rel.split('/')[0]} to {moved}")
        path = worktree / rel
        if gitops.exists_at(repo, sha, rel):
            if os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
                lines.append(f"moved aside {rel} to {_move_aside(path, worktree)}")
            code, _out, err = gitops._git_raw(
                repo,
                ["checkout", sha, "--", rel],
                admin_dir=gitops.admin_dir(repo, worktree),
                work_tree=worktree,
            )
            if code != 0:
                raise worktrees.WorktreeError(
                    f"restoring {rel} failed: {' '.join(err.split())[:300]}"
                )
            lines.append(f"restored {rel} from the base {sha[:12]}")
        elif os.path.lexists(path):
            lines.append(f"moved aside {rel} to {_move_aside(path, worktree)}")
        else:
            lines.append(f"{rel} is already absent")
    return lines
