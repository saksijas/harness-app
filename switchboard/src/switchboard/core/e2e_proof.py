"""072: the E2E proof stage (spec 2026-11-11-072-e2e-proof-design).

The E2E button on a reviewed PR's watch starts a Core-made code task (D3) at
the watched head, on a fresh copy of the repo's app DB (058). Its agent runs
the app, walks only the change in a browser and writes numbered, PII-masked
screenshots and a verdict file under `.switchboard/e2e/`. When its turn ends
Core checks that file (untrusted, D7), commits the screenshots to the repo's
orphan evidence branch (D8) and acts on the verdict (D9): a PR comment, a
baseline run on the last release, the fix-up to a builder, or the reason on
the card. Then the E2E task closes (its DB, worktree and ports go).

State is the E2E task's row and its events (no table): `e2e.run` (what it
walks), `e2e.verdict` (once, compare-and-set), and on the watch
`e2e.outcome` (once per proof run). `status` derives the card from them.

SQLite stays on the event loop; git and GitHub run in worker threads.
"""

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
import weakref
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import Config, RepoConfig
from switchboard.core import app_db, worktrees
from switchboard.core.github import GitHubAuth, Runner, github_auth
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.core.workspace_env import slug_for
from switchboard.prwatch import store as watch_store
from switchboard.workflow import gitops
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

RUN_EVENT = "e2e.run"  # on the E2E task
VERDICT_EVENT = "e2e.verdict"  # on the E2E task, once
OUTCOME_EVENT = "e2e.outcome"  # on the watch, once per proof run
STARTED_EVENT = "e2e.started"  # on the watch
REF_PREFIX = "refs/switchboard/e2e/"
CLOSED = ("done", "cancelled")
E2E_DIR = ".switchboard/e2e"
VERDICT_FILE = "verdict.json"
VERDICT_MAX = 64 * 1024
SHOTS_MAX = 20
SHOT_MAX = 5 * 1024 * 1024
SHOTS_TOTAL_MAX = 40 * 1024 * 1024
CAPTION_MAX, TEXT_MAX = 200, 2000
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SHOT_NAME = re.compile(r"^(\d{2})-[a-z0-9][a-z0-9-]{0,59}\.png$")
VERDICTS = {
    "proof": ("confirmed", "not_confirmed", "blocked"),
    "baseline": ("reproduced", "not_reproduced", "blocked"),
}
DEFECT_LABEL, EVIDENCE_LABEL = "proof_defect", "proof_evidence"
MARKER = "<!-- switchboard:e2e task={task} -->"
STATES = (
    "none", "running", "checking_baseline", "confirmed", "not_confirmed",
    "pre_existing", "blocked",
)  # fmt: skip
RUNTIME = "claude"


class E2eRefused(Exception):
    """Nothing was written; the text names what clears it. `status` is the
    HTTP code the API answers with."""

    def __init__(self, text: str, status: int = 409) -> None:
        super().__init__(text)
        self.status = status


@dataclass(frozen=True)
class E2eRun:
    task_id: str
    watch_id: str
    slug: str
    number: int
    role: str  # proof | baseline
    head_sha: str
    base_sha: str
    of: str | None  # baseline: the proof task it checks
    label: str | None  # baseline: the pinned template


@dataclass(frozen=True)
class Verdict:
    verdict: str
    summary: str
    reason: str
    shots: tuple[tuple[str, str], ...]  # (file name, caption), in order
    defect: str  # "" when none
    problem: str | None  # Core's reason when the file was refused


@dataclass
class _Binding:
    manager: Any
    engine: Any
    config: Config
    runner: Runner


_BINDINGS: weakref.WeakKeyDictionary[Core, _Binding] = weakref.WeakKeyDictionary()


def bind(core: Core, manager: Any, engine: Any, config: Config, runner: Runner) -> None:
    _BINDINGS[core] = _Binding(manager, engine, config, runner)


def _bound(core: Core) -> _Binding:
    b = _BINDINGS.get(core)
    if b is None:
        raise E2eRefused("the E2E stage is not running in this daemon")
    return b


# --- reads ------------------------------------------------------------------------


def _events(core: Core, kind: str, key: str, value: str) -> list[dict[str, Any]]:
    rows = core.conn.execute(
        "SELECT subject_id, data_json, at FROM events WHERE kind = ?"
        " AND json_extract(data_json, ?) = ? ORDER BY id",
        (kind, f"$.{key}", value),
    ).fetchall()
    out = []
    for r in rows:
        data = json.loads(r["data_json"])
        out.append({**data, "subject_id": r["subject_id"], "at": r["at"]})
    return out


def _run_from(data: dict[str, Any]) -> E2eRun:
    return E2eRun(
        task_id=str(data["subject_id"]), watch_id=data["watch_id"],
        slug=data["slug"], number=int(data["number"]), role=data["role"],
        head_sha=data["head_sha"], base_sha=data["base_sha"],
        of=data.get("of"), label=data.get("label"),
    )  # fmt: skip


def run_of(core: Core, task_id: str) -> E2eRun | None:
    """The E2E run a task is, or None (one indexed read: RunManager asks)."""
    row = core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ? ORDER BY id LIMIT 1",
        (task_id, RUN_EVENT),
    ).fetchone()
    if row is None:
        return None
    return _run_from({**json.loads(row["data_json"]), "subject_id": row["subject_id"]})


def _runs(core: Core, watch_id: str) -> list[E2eRun]:
    return [_run_from(d) for d in _events(core, RUN_EVENT, "watch_id", watch_id)]


def _status_of(core: Core, task_id: str) -> str | None:
    row = core.conn.execute(
        "SELECT status FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return row["status"] if row is not None else None


def _open_run(core: Core, watch_id: str) -> str | None:
    for r in _runs(core, watch_id):
        if _status_of(core, r.task_id) not in (*CLOSED, None):
            return r.task_id
    return None


def _outcome(core: Core, proof_id: str) -> dict[str, Any] | None:
    got = _events(core, OUTCOME_EVENT, "task_id", proof_id)
    return got[-1] if got else None


def _verdict_event(core: Core, task_id: str) -> dict[str, Any] | None:
    for e in core.events_for("task", task_id):
        if e["kind"] == VERDICT_EVENT:
            return e
    return None


def _repo_cfg(config: Config, alias: str) -> RepoConfig | None:
    try:
        return config.repo(alias)
    except KeyError:
        return None


def _template(core: Core, alias: str, label: str | None = None) -> Any:
    """The ready template a proof (current) or baseline (label) run copies."""
    if label is None:
        sql, args = "current = 1", (alias,)
    else:
        sql, args = "label = ?", (alias, label)  # type: ignore[assignment]
    return core.conn.execute(
        f"SELECT * FROM app_db_templates WHERE repo = ? AND {sql} AND state = 'ready'",
        args,
    ).fetchone()


def refusal(core: Core, config: Config, watch: Any) -> tuple[str, int] | None:
    """Why E2E cannot start on `watch` now (text, HTTP status), or None. The
    one check the start and the card's `can_start` share (no network)."""
    from switchboard.compose import records
    from switchboard.prwatch import fixup

    if watch.task_id is None:
        return "this PR was not opened by a Switchboard task", 409
    try:
        task = core.get_task(watch.task_id)
        c = records.get(core, watch.task_id)
    except NotFound:
        return "this PR's task is not a composed task: it was not reviewed", 409
    if c.finished_outcome != "pr":
        return (
            f"task {watch.task_id} has not finished with this PR: its reviewers"
            " have not passed it yet",
            409,
        )
    repo = _repo_cfg(config, task.repo)
    if repo is None or repo.e2e is None:
        return (
            f"repo {task.repo} has no e2e in repos.yaml; add `e2e: {{}}` (and"
            " app_db) and restart the daemon",
            409,
        )
    if watch.state == "stopped" or watch.pr_state != "OPEN":
        return f"PR #{watch.number} is {(watch.pr_state or 'not known').lower()}", 409
    if watch.head_sha is None or not gitops.HEX40.fullmatch(watch.head_sha):
        return "the PR's head is not known yet; press Check now", 409
    if not watch.head_ref or not watch.base_ref:
        return "the PR's branches are not known yet; press Check now", 409
    tpl = _template(core, repo.alias)
    if tpl is None:
        return (
            f"repo {repo.alias} has no ready app DB template; run `switchboard"
            f" appdb refresh {repo.alias}`",
            409,
        )
    # 058's operator decision (2026-11-11): the walk and its screenshots only
    # ever see the repo's seed fixtures, never a restored dump.
    if tpl["source"] != "seed":
        return (
            f"the current app DB template of {repo.alias} was restored from a"
            f" dump, not seeded; run `switchboard appdb refresh {repo.alias}`",
            409,
        )
    if (fix := fixup._running(core, watch.id)) is not None:
        return f"fix task {fix} of this PR is running: its head will move", 409
    if (live := _open_run(core, watch.id)) is not None:
        return f"E2E task {live} of this PR is still open: wait for it, or stop it", 409
    return None


# --- the brief ----------------------------------------------------------------------


def _brief(run: E2eRun, repo: RepoConfig, *, defect: str = "") -> str:
    words = "/".join(VERDICTS[run.role])
    walk = (
        f"You are Switchboard's E2E proof agent for pull request #{run.number} of"
        f" {run.slug}, checked out here at its head {run.head_sha}. The change is"
        f" `git diff {run.base_sha}..{run.head_sha}`: read it first."
        if run.role == "proof"
        else f"You are Switchboard's E2E baseline agent for pull request"
        f" #{run.number} of {run.slug}. The current directory is the last release"
        f" ({run.head_sha}), not the PR. Another agent walked the PR and reported"
        " the defect below: try to reproduce exactly it here, on the release."
    )
    db_url = (
        app_db.PgClient(repo.app_db).url(slug_for(repo.alias, run.task_id))
        if repo.app_db is not None
        else "postgresql:///$SB_DB_NAME"
    )
    parts = [
        walk,
        "Your app database is `$SB_DB_NAME` on the operator's local Postgres, a"
        " fresh copy of the repo's seed fixtures made for this run (never a"
        f" shared one), at `{db_url}`. Point the app's DATABASE_URL, and every"
        " other database URL it reads, at exactly that URL; never use a database"
        " named in a .env file, in notes or anywhere else. Your ports are"
        " `$SB_PORT_BASE` and the nine after it. Run the app on this checkout"
        " with the repo's own tooling, then walk "
        + (
            "only what the diff changes"
            if run.role == "proof"
            else "the defect's steps"
        )
        + " in a headless browser (Playwright or the repo's own E2E setup).",
        f"Screenshots: write PNGs as `{E2E_DIR}/01-<what>.png`, `02-...`,"
        f" numbered from 01 with no gap, at most {SHOTS_MAX}, at most 5 MB each,"
        " names of [a-z0-9-]. Annotate each one: its step number visible on the"
        " image and the element it is about outlined.",
        "PII: before every screenshot mask names, emails, phone numbers,"
        " addresses, ID, account and card numbers and dates of birth (Playwright"
        " `mask`, or a CSS blur on those elements). Set `pii_masked` true only"
        " when every screenshot is masked: the images are published on GitHub.",
        f'Verdict: write `{E2E_DIR}/{VERDICT_FILE}` as JSON: {{"verdict":'
        f' "{words}", "summary": "what you walked and saw", "reason":'
        ' "why you were blocked (blocked only)", "shots": [{"file":'
        ' "01-<what>.png", "caption": "..."}], "defect": {"summary":'
        ' "...", "steps": "..."} or null, "pii_masked": true}. '
        + (
            "`confirmed`: the change works as the diff intends. `not_confirmed`:"
            " it does not; describe the defect. `blocked`: you could not walk it"
            " (the app does not start, the database is missing, no browser)."
            if run.role == "proof"
            else "`reproduced`: the same defect happens on the release too."
            " `not_reproduced`: the release behaves correctly. `blocked`: you"
            " could not try."
        ),
        "Never ask the operator, never push, never commit the screenshots or the"
        " verdict. Write the verdict file, then end your turn: Core reads it.",
    ]
    if defect:
        parts.append(fence(DEFECT_LABEL, defect))
    return "\n\n".join(parts)


# --- start ------------------------------------------------------------------------


def _fetch(auth: GitHubAuth, repo: RepoConfig, slug: str, branch: str) -> str:
    """The commit `branch` is at on GitHub, fetched into Core's own ref
    (blocking)."""
    return gitops.fetch_target(
        auth, repo, slug, branch, ref_prefix=REF_PREFIX
    ).target_sha


async def start(core: Core, watch_id: str, *, by: str = "operator") -> str:
    """Start the proof run of the watch; the E2E task's id. E2eRefused (see
    `refusal`, and: no GitHub login, the head moved), nothing written."""
    b = _bound(core)
    watch = watch_store.get_watch(core.conn, watch_id)
    if watch is None:
        raise E2eRefused(f"no PR watch {watch_id[:40]}", 404)
    if (why := refusal(core, b.config, watch)) is not None:
        raise E2eRefused(*why)
    task = core.get_task(str(watch.task_id))
    repo = b.config.repo(task.repo)
    auth = github_auth(b.config)
    if auth is None:
        raise E2eRefused("GitHub is off (no gh_config_dir): Core cannot fetch the PR")
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, b.config.settings.db_path.parent
    )
    try:
        head = await asyncio.to_thread(_fetch, remote, repo, watch.slug, watch.head_ref)
        base = await asyncio.to_thread(_fetch, remote, repo, watch.slug, watch.base_ref)
    except (worktrees.WorktreeError, ValueError) as exc:
        log.warning("E2E of %s: fetch failed: %s", watch_id, exc)
        raise E2eRefused("Core could not fetch the PR from GitHub; try again") from None
    if head != watch.head_sha:
        raise E2eRefused(
            f"{watch.head_ref} is at {head[:12]} on GitHub, not at the watched head"
            f" {watch.head_sha[:12]}; wait for the next poll, or press Check now"
        )
    run = E2eRun(
        task_id=new_id("t"), watch_id=watch.id, slug=watch.slug,
        number=watch.number, role="proof", head_sha=head, base_sha=base,
        of=None, label=None,
    )  # fmt: skip
    return await _launch(core, b, watch, run, repo, by=by)


async def _launch(
    core: Core, b: _Binding, watch: Any, run: E2eRun, repo: RepoConfig,
    *, by: str, defect: str = "",
) -> str:  # fmt: skip
    title = (
        f"E2E: PR #{run.number}" if run.role == "proof"
        else f"E2E baseline: PR #{run.number}"
    )  # fmt: skip
    with core.tx():
        if run.role == "proof":  # again, under the write lock: one at a time
            fresh = watch_store.get_watch(core.conn, watch.id)
            why = refusal(core, b.config, fresh) if fresh is not None else ("gone", 404)
            if why is not None:
                raise E2eRefused(*why)
        core._insert_task(
            run.task_id, title, repo.alias, body=_brief(run, repo, defect=defect),
            linear_id=None, runtime=RUNTIME, queued=False, mode="code",
            persona_id=None, workflow="manual",
        )  # fmt: skip
        core._event(
            "task", run.task_id, RUN_EVENT, watch_id=run.watch_id, slug=run.slug,
            number=run.number, role=run.role, head_sha=run.head_sha,
            base_sha=run.base_sha, of=run.of, label=run.label,
        )  # fmt: skip
        core._event(
            "pr_watch", watch.id, STARTED_EVENT, task_id=run.task_id,
            role=run.role, head_sha=run.head_sha, by=by,
        )  # fmt: skip
    try:
        await b.manager.start_task(run.task_id, runtime=RUNTIME)
    except Exception as exc:
        log.warning("E2E task %s could not start: %s", run.task_id, exc)
        await _close(b, run.task_id, "cancelled")
        if run.role == "proof":  # a baseline's caller sends it to the builder
            _record_outcome(
                core, watch.id, run.task_id, "blocked", "the E2E run could not start"
            )
        raise E2eRefused(f"the E2E run could not start: {str(exc)[:200]}") from None
    return run.task_id


# --- the workspace (RunManager._start) ---------------------------------------------


async def workspace(
    manager: Any, task: Any, repo: RepoConfig, git_config: Any
) -> tuple[Path, str]:
    """The E2E task's worktree at its commit and its port block, then its
    fresh seeded app DB (D5). Never the repo's copy-list: those are the
    operator's local env files, and the database they name (a prod copy, say)
    must not reach a walk whose screenshots leave the machine. A failed DB is
    058's `app_db.failed` event; the verdict then says blocked (`on_turn`)."""
    from switchboard.core.runs import lease_or_wait

    run = run_of(manager.core, task.id)
    assert run is not None
    root = manager.config.settings.worktree_root
    lease_or_wait(manager.core, task.id, manager.config.settings)
    path, branch = await asyncio.to_thread(
        worktrees.ensure_worktree_at, repo, root, task.id, run.head_sha,
        git_config=git_config,
    )  # fmt: skip
    manager.core.set_task_worktree(task.id, str(path), branch)
    if not app_db.has_db(manager.core, task.id):
        try:
            await app_db.create(
                manager.core, manager.config, task.id, baseline=run.label,
                seeded_only=True,
            )  # fmt: skip
        except (app_db.AppDbRefused, app_db.AppDbError) as exc:
            log.info("E2E task %s: no app DB (%s)", task.id, exc)
    return path, branch


# --- the verdict (D7) ---------------------------------------------------------------

# Review I1: the chunks a screenshot may carry. Text and metadata chunks
# (tEXt, zTXt, iTXt, eXIf, ...) could smuggle agent text or data into the
# published image; nothing may follow IEND.
PNG_CHUNKS = frozenset(
    {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"sRGB", b"cHRM", b"pHYs"}
)


def png_problem(data: bytes) -> str | None:
    """Why `data` is not a plain PNG, or None: the signature, then IHDR
    first, every chunk's length and CRC, only PNG_CHUNKS, at least one IDAT,
    and IEND as the last bytes."""
    if not data.startswith(PNG_MAGIC):
        return "signature"
    at, first, idat = len(PNG_MAGIC), True, False
    while True:
        if at + 12 > len(data):
            return "truncated"
        size = int.from_bytes(data[at : at + 4], "big")
        kind = data[at + 4 : at + 8]
        end = at + 12 + size
        if size > 0x7FFFFFFF or end > len(data):
            return "truncated"
        body = data[at + 8 : at + 8 + size]
        crc = int.from_bytes(data[at + 8 + size : end], "big")
        if zlib.crc32(kind + body) & 0xFFFFFFFF != crc:
            return "crc"
        if kind not in PNG_CHUNKS:
            return "chunk"
        if first != (kind == b"IHDR"):
            return "IHDR"
        first = False
        idat = idat or kind == b"IDAT"
        at = end
        if kind == b"IEND":
            if size != 0:
                return "IEND"
            if at != len(data):
                return "after IEND"
            return None if idat else "no IDAT"


def _cut(value: Any, n: int) -> str:
    return " ".join(str(value).split())[:n] if isinstance(value, str) else ""


def _open_regular(path: Path, cap: int) -> bytes | None:
    """The file's bytes when it is a regular file (never through a symlink)
    of at most `cap` bytes, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            data = f.read(cap + 1)
        return data if len(data) <= cap else None
    finally:
        if fd != -1:
            os.close(fd)


def _dir_ok(worktree: Path) -> Path | None:
    """`<worktree>/.switchboard/e2e` when neither part is a symlink."""
    d = worktree
    for part in E2E_DIR.split("/"):
        d = d / part
        try:
            if not stat.S_ISDIR(os.lstat(d).st_mode):
                return None
        except OSError:
            return None
    return d


def _blocked(problem: str) -> Verdict:
    return Verdict("blocked", "", "", (), "", problem)


def read_verdict(worktree: Path, role: str) -> tuple[Verdict, dict[str, bytes]]:
    """The checked verdict and its screenshots' bytes (blocking). A file
    Core refuses is `blocked` with Core's reason, never the file's text."""
    d = _dir_ok(worktree)
    if d is None:
        return _blocked("no verdict file"), {}
    raw = _open_regular(d / VERDICT_FILE, VERDICT_MAX)
    if raw is None:
        return _blocked("no verdict file"), {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _blocked("bad verdict: not JSON"), {}
    if not isinstance(data, dict):
        return _blocked("bad verdict: not an object"), {}
    verdict = data.get("verdict")
    if verdict not in VERDICTS[role]:
        return _blocked("bad verdict: verdict"), {}
    shots_in = data.get("shots") or []
    if not isinstance(shots_in, list) or len(shots_in) > SHOTS_MAX:
        return _blocked("bad verdict: shots"), {}
    shots: list[tuple[str, str]] = []
    images: dict[str, bytes] = {}
    total = 0
    for n, s in enumerate(shots_in, start=1):
        name = s.get("file") if isinstance(s, dict) else None
        m = SHOT_NAME.fullmatch(name) if isinstance(name, str) else None
        if m is None or int(m[1]) != n:
            return _blocked(
                "bad verdict: shots must be 01-<name>.png, 02-... with no gap"
            ), {}
        png = _open_regular(d / name, SHOT_MAX)
        if png is None or png_problem(png) is not None:
            return _blocked(f"bad verdict: shot {n} is not a PNG of at most 5 MB"), {}
        total += len(png)
        if total > SHOTS_TOTAL_MAX:
            return _blocked("bad verdict: the shots are over 40 MB"), {}
        shots.append((name, _cut(s.get("caption"), CAPTION_MAX)))
        images[name] = png
    defect_in = data.get("defect")
    defect = ""
    if isinstance(defect_in, dict):
        summary = _cut(defect_in.get("summary"), TEXT_MAX)
        steps = str(defect_in.get("steps") or "")[:TEXT_MAX]
        defect = f"{summary}\n\nSteps:\n{steps}".strip() if summary else ""
    v = Verdict(
        verdict=verdict,
        summary=_cut(data.get("summary"), TEXT_MAX),
        reason=_cut(data.get("reason"), TEXT_MAX),
        shots=tuple(shots),
        defect=defect,
        problem=None,
    )
    if verdict in ("confirmed", "not_confirmed", "reproduced"):
        if not shots:
            return _blocked(f"bad verdict: {verdict} needs screenshots"), {}
        if data.get("pii_masked") is not True:
            return _blocked("screenshots not marked PII-masked"), {}
    if verdict == "not_confirmed" and not defect:
        return _blocked("bad verdict: not_confirmed needs a defect"), {}
    if shots and data.get("pii_masked") is not True:
        return _blocked("screenshots not marked PII-masked"), {}
    return v, images


# --- evidence (D8) ------------------------------------------------------------------


def _readme(run: E2eRun, v: Verdict) -> bytes:
    lines = [f"# E2E {run.role} of PR #{run.number} at {run.head_sha}", "",
             f"Verdict: {v.verdict}", "", plain(v.summary), ""]  # fmt: skip
    lines += [f"{i}. {plain(cap)} ({name})" for i, (name, cap) in enumerate(v.shots, 1)]
    return ("\n".join(lines) + "\n").encode()


def _commit(
    repo: RepoConfig, parent: str | None, folder: str, files: dict[str, bytes],
    message: str,
) -> str:  # fmt: skip
    """A commit of `parent`'s tree (none: an orphan) plus `files` under
    `folder`, built in a private index (blocking)."""
    from switchboard.workflow.docs_pr import AUTHOR

    with tempfile.TemporaryDirectory() as tmp:
        env = {**worktrees.NO_GLOBAL_GIT_CONFIG, **AUTHOR,
               "GIT_INDEX_FILE": str(Path(tmp) / "index")}  # fmt: skip

        def git(*args: str) -> str:
            return worktrees._run_git(
                repo.path, list(args), extra_env=env, timeout=gitops.T
            )

        if parent is not None:
            git("read-tree", f"{gitops._sha(parent)}^{{tree}}")
        for name, data in sorted(files.items()):
            blob_file = Path(tmp) / "blob"
            blob_file.write_bytes(data)
            blob = git("hash-object", "-w", "--no-filters", str(blob_file))
            git("update-index", "--add", "--cacheinfo", "100644", blob,
                f"{folder}/{name}")  # fmt: skip
        tree = git("write-tree")
        msg = Path(tmp) / "message"
        msg.write_text(message, encoding="utf-8")
        args = ["commit-tree", tree, "-F", str(msg)]
        if parent is not None:
            args += ["-p", parent]
        return gitops._sha(git(*args))


def _publish(
    auth: GitHubAuth, repo: RepoConfig, branch: str, run: E2eRun, v: Verdict,
    images: dict[str, bytes],
) -> tuple[str, str]:  # fmt: skip
    """(commit, folder) on the evidence branch; fast-forward only, one retry
    after a lost race (blocking). WorktreeError when it did not land."""
    if branch in (repo.default_branch, "main", "master"):  # D8, before any git
        raise worktrees.WorktreeError(f"refusing evidence on {branch}")
    folder = f"pr-{run.number}/{run.task_id}"
    files = {**images, "README.md": _readme(run, v)}
    message = f"E2E {run.role} of PR #{run.number} at {run.head_sha[:12]}: {v.verdict}"
    for _attempt in (1, 2):
        tip = gitops.ls_remote(auth, repo, run.slug, branch)
        parent = None
        if tip is not None:
            parent = gitops.fetch_target(
                auth, repo, run.slug, branch, ref_prefix=REF_PREFIX
            ).target_sha
        sha = _commit(repo, parent, folder, files, message)
        pushed = gitops.push_sha(auth, repo, run.slug, sha, branch)
        if pushed.ok or gitops.ls_remote(auth, repo, run.slug, branch) == sha:
            return sha, folder
    raise worktrees.WorktreeError(f"the push of {branch} did not land")


def image_url(slug: str, commit: str, path: str) -> str:
    return f"https://github.com/{slug}/blob/{commit}/{path}?raw=true"


_MD = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>])")


def plain(text: str) -> str:
    """Agent text for a GitHub comment: one line, markdown escaped, no HTML,
    no mention, so it can add no link, image or ping."""
    one = " ".join(str(text).split())
    one = one.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MD.sub(r"\\\1", one).replace("@", "&#64;")


def comment_body(run: E2eRun, v: Verdict, commit: str, folder: str, branch: str) -> str:
    lines = [
        MARKER.format(task=run.task_id),
        f"**E2E proof: confirmed** at `{run.head_sha[:12]}`, walked by an agent"
        " on a fresh copy of the app database.",
        "",
        plain(v.summary),
        "",
    ]
    for i, (name, cap) in enumerate(v.shots, start=1):
        url = image_url(run.slug, commit, f"{folder}/{name}")
        lines += [f"{i}. {plain(cap)}", "", f"![screenshot {i}]({url})", ""]
    lines.append(
        f"_PII masked by the E2E agent. Evidence: `{commit[:12]}` on `{branch}`._"
    )
    return "\n".join(lines)


# --- the turn end (D7 to D9) ----------------------------------------------------------


async def _close(b: _Binding, task_id: str, status: str) -> None:
    try:
        if _status_of(b.manager.core, task_id) not in CLOSED:
            await b.manager.close_task(task_id, status, by="core")
    except Exception:
        log.exception("E2E task %s did not close", task_id)


def _record_outcome(
    core: Core, watch_id: str, proof_id: str, outcome: str, reason: str, **extra: Any
) -> bool:
    """The proof run's outcome, once (compare-and-set): False when it had one."""
    with core.tx():
        if _outcome(core, proof_id) is not None:
            return False
        core._event(
            "pr_watch", watch_id, OUTCOME_EVENT, task_id=proof_id, outcome=outcome,
            reason=reason[:TEXT_MAX], **extra,
        )  # fmt: skip
    return True


async def on_turn(manager: Any, run_id: str) -> None:
    """The E2E run's turn ended: its verdict, once. Never raises."""
    core = manager.core
    try:
        task_id = core.get_run(run_id).task_id
        run = run_of(core, task_id)
        if run is None or _verdict_event(core, task_id) is not None:
            return
        b = _bound(core)
        await _settle(core, b, run)
    except Exception:
        log.exception("the E2E turn of run %s was not settled", run_id)


async def _settle(core: Core, b: _Binding, run: E2eRun) -> None:
    task = core.get_task(run.task_id)
    repo = b.config.repo(task.repo)
    assert repo.e2e is not None
    v, images = await asyncio.to_thread(
        read_verdict, Path(task.worktree or ""), run.role
    )
    db = app_db.info(core, b.config, run.task_id)
    if v.problem is None and (db is None or db.state != "ready"):
        v, images = _blocked("no app DB: see the task's app_db.failed event"), {}
    commit = folder = None
    publish_error = None
    if images:
        auth = github_auth(b.config)
        try:
            if auth is None:
                raise worktrees.WorktreeError("GitHub is off")
            remote = gitops.remote_auth(auth, b.config.settings.db_path.parent)
            commit, folder = await asyncio.to_thread(
                _publish, remote, repo, repo.e2e.evidence_branch, run, v, images
            )
        except (worktrees.WorktreeError, ValueError) as exc:
            log.warning("E2E %s: evidence not published: %s", run.task_id, exc)
            publish_error = "evidence not published (the push failed)"
    with core.tx():
        if _verdict_event(core, run.task_id) is not None:
            return  # another settle won
        core._event(
            "task", run.task_id, VERDICT_EVENT, verdict=v.verdict,
            problem=v.problem, summary=v.summary, reason=v.reason,
            shots=[{"file": n, "caption": c} for n, c in v.shots],
            defect=v.defect, evidence_commit=commit, evidence_folder=folder,
            publish_error=publish_error,
        )  # fmt: skip
    await _close(b, run.task_id, "done")
    watch = watch_store.get_watch(core.conn, run.watch_id)
    proof = run.of or run.task_id
    links = (
        [image_url(run.slug, commit, f"{folder}/{n}") for n, _ in v.shots]
        if commit and folder else []
    )  # fmt: skip
    # a baseline's screenshots only add to the proof's: its failed upload blocks nothing
    if v.verdict == "blocked" or (publish_error and run.role == "proof"):
        why = (
            v.problem
            or publish_error
            or (f"the agent says: {v.reason}" if v.reason else "the agent was blocked")
        )
        if run.role == "baseline":  # the proof's evidence, then the baseline's why
            evidence = _evidence_from(_verdict_event(core, proof) or {}, run)
            note = _baseline_note(f"blocked: {why}")
            await _to_builder(core, b, watch, proof, f"{evidence}\n\n{note}")
            return
        _record_outcome(core, run.watch_id, proof, "blocked", why)
        return
    if run.role == "proof" and v.verdict == "confirmed":
        assert commit and folder and watch is not None
        body = comment_body(run, v, commit, folder, repo.e2e.evidence_branch)
        comment_id, said = None, ""
        try:
            from switchboard.review_gh import gh as rgh

            auth = github_auth(b.config)
            if auth is None:
                raise ValueError("GitHub is off")
            comment_id = await rgh.issue_comment(
                auth, run.slug, run.number, body, runner=b.runner
            )
        except Exception as exc:
            log.warning("E2E %s: the PR comment failed: %s", run.task_id, exc)
            said = "the PR comment was not posted"
        _record_outcome(
            core, run.watch_id, proof, "confirmed", said or "confirmed on the PR",
            evidence_commit=commit, comment_id=comment_id,
        )  # fmt: skip
        return
    if run.role == "proof":  # not_confirmed
        evidence = _evidence(v, links)
        if repo.e2e.baseline_branch and repo.e2e.baseline_label and watch is not None:
            if await _baseline(core, b, watch, run, repo, v.defect, evidence):
                return
            note = "the baseline run could not start"
        else:
            note = "no baseline slot is configured (e2e.baseline_branch)"
        await _to_builder(core, b, watch, proof, f"{evidence}\n\nBaseline: {note}.")
        return
    proof_v = _verdict_event(core, proof) or {}
    evidence = _evidence_from(proof_v, run)
    if v.verdict == "reproduced":
        _record_outcome(
            core, run.watch_id, proof, "pre_existing",
            f"the defect is on {repo.e2e.baseline_branch} too: this PR did not cause"
            " it", evidence_commit=commit,
        )  # fmt: skip
        return
    note = _baseline_note(
        f"not reproduced on {repo.e2e.baseline_branch}: this PR causes it"
    )
    await _to_builder(core, b, watch, proof, f"{evidence}\n\n{note}")


def _baseline_note(what: str) -> str:
    return f"Baseline (the last release): {what}."


def _evidence(v: Verdict, links: list[str]) -> str:
    parts = [f"E2E proof: {v.verdict}.", f"Summary: {v.summary}", f"Defect: {v.defect}"]
    parts += [f"Screenshot {i}: {u}" for i, u in enumerate(links, 1)]
    return "\n".join(parts)


def _evidence_from(e: dict[str, Any], run: E2eRun) -> str:
    links = []
    if e.get("evidence_commit") and e.get("evidence_folder"):
        links = [
            image_url(
                run.slug, e["evidence_commit"], f"{e['evidence_folder']}/{s['file']}"
            )
            for s in e.get("shots") or []
        ]
    v = Verdict(str(e.get("verdict")), str(e.get("summary") or ""), "", (),
                str(e.get("defect") or ""), None)  # fmt: skip
    return _evidence(v, links)


async def _baseline(
    core: Core, b: _Binding, watch: Any, proof: E2eRun, repo: RepoConfig,
    defect: str, evidence: str,
) -> bool:  # fmt: skip
    """Start the baseline run of `proof`: True when it started."""
    assert repo.e2e is not None and repo.e2e.baseline_branch
    tpl = _template(core, repo.alias, repo.e2e.baseline_label)
    if tpl is None or tpl["source"] != "seed":  # seeded only (058 D12)
        return False
    auth = github_auth(b.config)
    if auth is None:
        return False
    try:
        remote = gitops.remote_auth(auth, b.config.settings.db_path.parent)
        head = await asyncio.to_thread(
            _fetch, remote, repo, proof.slug, repo.e2e.baseline_branch
        )
    except (worktrees.WorktreeError, ValueError):
        return False
    run = E2eRun(
        task_id=new_id("t"), watch_id=proof.watch_id, slug=proof.slug,
        number=proof.number, role="baseline", head_sha=head, base_sha=head,
        of=proof.task_id, label=repo.e2e.baseline_label,
    )  # fmt: skip
    try:
        await _launch(core, b, watch, run, repo, by="core", defect=defect)
    except E2eRefused:
        return False
    except Exception:
        log.exception("the E2E baseline run of %s did not start", proof.task_id)
        return False
    return True


async def _to_builder(
    core: Core, b: _Binding, watch: Any, proof_id: str, evidence: str
) -> None:
    """The fix-up on the PR's own branch, with the evidence (D9)."""
    fix_task, fix_error = None, None
    if watch is None:
        fix_error = "the PR watch is gone"
    elif b.engine is None:
        fix_error = "delivery workflows are not running; press Send to builder"
    else:
        from switchboard.prwatch import fixup
        from switchboard.workflow.intake import AdmissionRefused

        try:
            fix_task = await fixup.start_fixup(
                b.engine, watch.id, keys=[], evidence=evidence, via="e2e"
            )
        except fixup.FixupRefused as exc:
            fix_error = f"not sent to a builder: {exc.detail}; press Send to builder"
        except AdmissionRefused as exc:
            fix_error = f"not sent to a builder: {exc.reason}"
    _record_outcome(
        core, watch.id if watch is not None else "", proof_id, "not_confirmed",
        "sent to a builder" if fix_task else str(fix_error),
        fix_task_id=fix_task, fix_error=fix_error,
    )  # fmt: skip


# --- the card (D10) -----------------------------------------------------------------


def status(core: Core, config: Config, watch: Any) -> dict[str, Any] | None:
    """The watch card's E2E block, or None when its repo has no `e2e`."""
    if watch.task_id is None:
        return None
    try:
        repo = _repo_cfg(config, core.get_task(watch.task_id).repo)
    except NotFound:
        return None
    if repo is None or repo.e2e is None:
        return None
    why = refusal(core, config, watch)
    out: dict[str, Any] = {
        "state": "none", "text": "", "task_id": None, "head_sha": None,
        "evidence_url": None, "fix_task_id": None,
        "can_start": why is None, "why_not": why[0] if why else None,
    }  # fmt: skip
    proofs = [r for r in _runs(core, watch.id) if r.role == "proof"]
    if not proofs:
        return out
    p = proofs[-1]
    out.update(task_id=p.task_id, head_sha=p.head_sha)
    ev = _verdict_event(core, p.task_id) or {}
    if ev.get("evidence_commit"):
        out["evidence_url"] = (
            f"https://github.com/{p.slug}/tree/{ev['evidence_commit']}/"
            f"{ev['evidence_folder']}"
        )
    done = _outcome(core, p.task_id)
    if done is not None:
        out.update(state=done["outcome"], text=done.get("reason") or "",
                   fix_task_id=done.get("fix_task_id"))  # fmt: skip
        return out
    base = [r for r in _runs(core, watch.id) if r.of == p.task_id]
    live = base[-1].task_id if base else p.task_id
    st = _status_of(core, live)
    if st in CLOSED:
        out.update(state="blocked", text="the E2E run ended without a verdict")
        return out
    latest = core.conn.execute(
        "SELECT status FROM runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
        (live,),
    ).fetchone()
    if latest is not None and latest["status"] in ("failed", "stopped"):
        out.update(state="blocked", text=f"the E2E run {latest['status']}: stop task"
                   f" {live} to run it again")  # fmt: skip
        return out
    out.update(
        state="checking_baseline" if base else "running",
        text="checking the defect on the last release" if base else "walking the PR",
    )
    return out
