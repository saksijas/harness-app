"""081: the CI watcher (spec 2026-11-12-081-ci-watcher-design).

A step of 017's PR watcher pass, off unless `pr_watch.ci.enabled`. After a
successful pass (`poller._poll`, under the watcher's lock) `after_pass`:

1. reads every check of the head with its link (`gh_reads.pr_check_details`);
   a failed read skips the step (017's pass already counted GitHub's health);
2. writes the rows (`ci_checks`, one per watch, head and check): bucket,
   kind, ignored, hold, approved; a fail<->pass change at one head adds a
   flip; a name the read no longer has is `gone`; and the CI state
   (`ci_watches`): `ci_green`, `ci_fixing` (a fix task started on red at
   this head, `mark_fixing`), else `ci_watching`;
3. fetches the failing step's log of each red check once per (head, check,
   run start): CircleCI job -> v1.1 build -> the failed action's output; a
   GitHub Action -> `gh run view --log-failed`; a rollup -> its first failed
   job. The text is cut to its tail (`log_cap_bytes`), redacted
   (`activity.redact`, and the CircleCI token itself) and saved as
   `ci/<sha7>-<check>-<hash6>.log` under the task's state dir;
4. approves the repo's listed CircleCI approval holds (`ci.approve_holds`,
   opt-in), each guarded three ways: the hold is from this pass's read at
   the head, the workflow's pipeline revision is the head, and a fresh
   `pr view` still reads the head just before the POST. Approvals are
   keyed on (workflow id, hold name): two workflows' holds of one name are
   two holds.

CircleCI never touches the watch's error count or parking. Its failures are
a fixed phrase on the row (`circleci.PHRASES`); a log fetch is tried at most
LOG_TRIES times per run, an approve APPROVE_TRIES times per head.

The step runs under the watcher's lock, so it is bounded (`run_step`): after
CircleCI's first timeout or outage in a pass the rest of that pass makes no
CircleCI call (a skipped log or approve is not a try), and the whole step
ends after STEP_SECONDS (the CI state is left as it was, `ci_watches.note`
says so, the next pass tries again).
"""

import asyncio
import json
import logging
import os
import re
import weakref
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.activity import redact
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.store import iso, new_id
from switchboard.helpers.failure_class import failing_ids
from switchboard.prwatch import ci_checks, circleci, gh_reads, store
from switchboard.prwatch.ci_checks import Row
from switchboard.prwatch.gh_reads import ChecksRead, RateLimited, ReadError
from switchboard.prwatch.store import WatchRow

if TYPE_CHECKING:
    from switchboard.config import CiWatchSettings, Config, RepoCiConfig
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

LOG_TRIES = 3
APPROVE_TRIES = 3
TESTS_MAX = 10
STEP_SECONDS = 60.0
STEP_TIMEOUT = "The CI step took longer than a minute; the next pass tries again"
FINAL_APPROVALS = (
    "approved", "no_workflow_link", "not_on_hold", "head_moved", "failed",
    "likely_approved",
)  # fmt: skip
# an approve's error kinds (ci_approvals.error): CircleCI's, "github" (a read
# of the PR failed), "reply_lost" (the POST timed out or CircleCI was down:
# the approve may have landed)
_APPROVE_FINAL_ERRORS = ("auth", "no_token")
_RED_JOB = ("failed", "infrastructure_fail", "timedout")
_FINAL_LOG = ("auth", "not_found", "no_token", "big")
GH_LOG_BIG = "The log is too large to read here; open it on GitHub"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PASSISH = {"pass": "pass", "skipping": "pass", "fail": "fail", "cancel": "fail"}

_CONFIG: "weakref.WeakKeyDictionary[Core, Config]" = weakref.WeakKeyDictionary()


def bind(core: "Core", config: "Config") -> None:
    """The daemon's config for `core` (the settings and repos are read live)."""
    _CONFIG[core] = config


def settings(core: "Core") -> "CiWatchSettings | None":
    """The CI settings when the watcher is on, else None."""
    config = _CONFIG.get(core)
    if config is None or not config.settings.pr_watch.ci.enabled:
        return None
    return config.settings.pr_watch.ci


def repo_ci(core: "Core", slug: str) -> "RepoCiConfig | None":
    config = _CONFIG.get(core)
    if config is None:
        return None
    for r in config.repos:
        if (r.github or "").removesuffix(".git").casefold() == slug.casefold():
            return r.ci
    return None


# --- 017's verdict without the ignored checks ---------------------------------


def without_ignored(
    read: ChecksRead, ignore: "list[str] | tuple[str, ...]"
) -> tuple[ChecksRead, bool]:
    """`read` without the checks `ignore` lists, and whether every check read
    was ignored (then 017 calls it passed, with a note, not "No CI").

    Every required check ignored: `required` is empty, so 017 judges the
    remaining non-ignored checks (`all` minus the ignored), never the ignored
    ones. Every check ignored: an empty read and True."""
    if not ignore:
        return read, False
    keep = [c for c in read.all if not ci_checks.listed(c.name, ignore)]
    req = [c for c in read.required if not ci_checks.listed(c.name, ignore)]
    if len(keep) == len(read.all) and len(req) == len(read.required):
        return read, False
    only_ignored = bool(read.all) and not keep and not req
    kind = read.kind
    if kind == "pending" and not any(c.bucket == "pending" for c in (*keep, *req)):
        kind = "read"  # only an ignored check was still running
    if not keep and not req:
        kind = "none"
    return ChecksRead(kind, tuple(req), tuple(keep)), only_ignored


def drop_ignored(core: "Core", slug: str, read: ChecksRead) -> tuple[ChecksRead, bool]:
    """`without_ignored` with the repo's `ci.ignore_checks` (CI on; else
    `read` unchanged and False)."""
    if settings(core) is None:
        return read, False
    rc = repo_ci(core, slug)
    if rc is None:
        return read, False
    return without_ignored(read, rc.ignore_checks)


# --- the step -----------------------------------------------------------------


def ci_dir(core: "Core", w: WatchRow) -> Path | None:
    config = _CONFIG.get(core)
    if config is None:
        return None
    root = config.settings.db_path.parent
    if w.task_id is not None:
        return root / "tasks" / w.task_id / "ci"
    return root / "pr-watches" / w.id / "ci"


def _event(core: "Core", w: WatchRow, kind: str, **data: Any) -> None:
    store._event(core.conn, core.clock(), w.id, kind, **data)


async def run_step(
    core: "Core",
    watch_id: str,
    *,
    auth: GitHubAuth,
    runner: Runner = run_cmd,
    now: datetime,
) -> None:
    """`after_pass` within STEP_SECONDS (it runs under the watcher's lock).
    Past it the step stops where it is: the rows and state stay as written,
    the note says so, the next pass tries again."""
    try:
        async with asyncio.timeout(STEP_SECONDS):
            await after_pass(core, watch_id, auth=auth, runner=runner, now=now)
    except TimeoutError:
        log.info("the CI step of watch %s took over %ss", watch_id, STEP_SECONDS)
        with core.tx():
            core.conn.execute(
                "UPDATE ci_watches SET note = ? WHERE watch_id = ?",
                (STEP_TIMEOUT, watch_id),
            )
            store._event(
                core.conn, core.clock(), watch_id, "pr_watch.ci_step_timeout",
                note=STEP_TIMEOUT,
            )  # fmt: skip


async def after_pass(
    core: "Core",
    watch_id: str,
    *,
    auth: GitHubAuth,
    runner: Runner = run_cmd,
    now: datetime,
) -> None:
    s = settings(core)
    if s is None:
        return
    w = store.get_watch(core.conn, watch_id)
    if w is None or w.state != "watching" or not w.head_sha:
        return
    head = w.head_sha
    try:
        details = await gh_reads.pr_check_details(auth, w.slug, w.number, runner=runner)
    except (ReadError, RateLimited) as exc:
        log.info("CI read of watch %s skipped: %s", w.id, exc)
        return
    rc = repo_ci(core, w.slug)
    rows = ci_checks.rows_of(
        details,
        ignore=rc.ignore_checks if rc else (),
        holds=rc.approve_holds if rc else (),
    )
    if not _write_rows(core, w, head, rows, now):
        return
    client: list[circleci.CircleClient | None] = []
    try:
        await _logs(core, w, head, rows, s, auth, runner, now, client)
        if rc is not None and rc.approve_holds:
            await _holds(core, w, head, rows, s, auth, runner, now, client)
    finally:
        if client and client[0] is not None:
            await client[0].aclose()
    with core.tx():  # the step finished: a timeout's note is old news
        core.conn.execute(
            "UPDATE ci_watches SET note = NULL WHERE watch_id = ? AND note IS NOT NULL",
            (w.id,),
        )


def _write_rows(
    core: "Core", w: WatchRow, head: str, rows: list[Row], now: datetime
) -> bool:
    stamp = iso(now)
    approved = {
        (r["workflow_id"], r["name"])
        for r in core.conn.execute(
            "SELECT workflow_id, name FROM ci_approvals WHERE watch_id = ?"
            " AND head_sha = ? AND ok = 1",
            (w.id, head),
        )
    }
    with core.tx():
        live = store.get_watch(core.conn, w.id)
        if live is None or live.state != "watching" or live.head_sha != head:
            return False
        for r in rows:
            prev = core.conn.execute(
                "SELECT bucket, flips FROM ci_checks WHERE watch_id = ?"
                " AND head_sha = ? AND name = ?",
                (w.id, head, r.name),
            ).fetchone()
            flips = 0
            if prev is not None:
                was, now_b = _PASSISH.get(prev["bucket"]), _PASSISH.get(r.bucket)
                flips = prev["flips"] + (1 if was and now_b and was != now_b else 0)
            core.conn.execute(
                "INSERT INTO ci_checks (watch_id, head_sha, name, base, bucket, state,"
                " kind, link, ignored, hold, approved, started_at, completed_at,"
                " flips, gone, first_seen_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)"
                " ON CONFLICT(watch_id, head_sha, name) DO UPDATE SET"
                " base = excluded.base, bucket = excluded.bucket,"
                " state = excluded.state, kind = excluded.kind, link = excluded.link,"
                " ignored = excluded.ignored, hold = excluded.hold,"
                " approved = excluded.approved, started_at = excluded.started_at,"
                " completed_at = excluded.completed_at, flips = excluded.flips,"
                " gone = 0, updated_at = excluded.updated_at",
                (
                    w.id, head, r.name, r.base, r.bucket, r.state, r.kind, r.link,
                    int(r.ignored), int(r.hold),
                    int(r.approved or (
                        r.hold
                        and (ci_checks.workflow_id_of(r.link), r.base) in approved
                    )),
                    r.started_at, r.completed_at, flips, stamp, stamp,
                ),
            )  # fmt: skip
        names = [r.name for r in rows]
        marks = ",".join("?" * len(names))
        core.conn.execute(
            "UPDATE ci_checks SET gone = 1, updated_at = ? WHERE watch_id = ?"
            " AND head_sha = ? AND gone = 0"
            + (f" AND name NOT IN ({marks})" if names else ""),
            (stamp, w.id, head, *names),
        )
        verdict = ci_checks.verdict(rows)
        prev_state = core.conn.execute(
            "SELECT head_sha, state FROM ci_watches WHERE watch_id = ?", (w.id,)
        ).fetchone()
        if verdict == "green":
            state = "ci_green"
        elif (
            prev_state is not None
            and prev_state["head_sha"] == head
            and prev_state["state"] == "ci_fixing"
        ):
            state = "ci_fixing"  # until the fix's push (a new head)
        else:
            state = "ci_watching"
        core.conn.execute(
            "INSERT INTO ci_watches (watch_id, head_sha, state, polled_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(watch_id) DO UPDATE SET"
            " head_sha = excluded.head_sha, state = excluded.state,"
            " polled_at = excluded.polled_at,"
            " updated_at = CASE WHEN ci_watches.state = excluded.state"
            " AND ci_watches.head_sha = excluded.head_sha"
            " THEN ci_watches.updated_at ELSE excluded.updated_at END",
            (w.id, head, state, stamp, stamp),
        )
        if prev_state is None or (prev_state["state"], prev_state["head_sha"]) != (
            state, head,
        ):  # fmt: skip
            _event(core, w, "pr_watch.ci_state", state=state, head_sha=head)
    return True


async def _client(
    s: "CiWatchSettings", box: list[circleci.CircleClient | None]
) -> circleci.CircleClient:
    """One CircleCI client per pass (the token is resolved once)."""
    if not box:
        try:
            box.append(
                circleci.CircleClient(
                    circleci.token_of(s.circleci_token), max_bytes=s.log_max_bytes
                )
            )
        except circleci.CircleError:
            box.append(None)
            raise
    c = box[0]
    if c is None:
        raise circleci.CircleError("no_token")
    return c


# --- logs ---------------------------------------------------------------------


async def _logs(
    core: "Core",
    w: WatchRow,
    head: str,
    rows: list[Row],
    s: "CiWatchSettings",
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
    box: list[circleci.CircleClient | None],
) -> None:
    for r in ci_checks.failing(rows):
        row = core.conn.execute(
            "SELECT log_key, log_tries, log_path FROM ci_checks WHERE watch_id = ?"
            " AND head_sha = ? AND name = ?",
            (w.id, head, r.name),
        ).fetchone()
        key = r.started_at or ""
        if row is None:
            continue
        tries = row["log_tries"] if row["log_key"] == key else 0
        if row["log_key"] == key and (row["log_path"] or tries >= LOG_TRIES):
            continue  # this run's log is saved, or it was given up on
        step: str | None = None
        code: int | None = None
        text = ""
        note: str | None = None
        final = False
        try:
            step, code, text, note = await _fetch(w, r, auth, runner, s, box)
        except circleci.CircleError as exc:
            if exc.skipped:
                continue  # CircleCI did not answer earlier in this pass: not a try
            note, final = exc.phrase(), exc.kind in _FINAL_LOG
        except gh_reads.LogTooBig:
            note, final = GH_LOG_BIG, True
        except RateLimited:
            note = "GitHub asked to slow down; the log is read later"
        except ReadError as exc:
            note = f"GitHub did not give the log ({exc.kind})"
            final = exc.kind in ("not_found", "auth")
        path: str | None = None
        size: int | None = None
        tests: str | None = None
        if text:
            token = box[0].token if box and box[0] is not None else None
            saved, size = _save(core, w, head, r, step, code, text, s, token)
            path = str(saved) if saved else None
            if saved is None:
                note = "The log could not be saved"
            else:
                ids = failing_ids(saved.read_text(errors="replace"))
                tests = json.dumps(list(ids[:TESTS_MAX])) if ids else None
        elif note is None:
            note = "The failing step printed nothing"
        tries = LOG_TRIES if (final or path) else tries + 1
        with core.tx():
            core.conn.execute(
                "UPDATE ci_checks SET log_path = COALESCE(?, log_path),"
                " log_bytes = COALESCE(?, log_bytes), log_step = ?, log_note = ?,"
                " log_tests = ?, log_key = ?, log_tries = ?, updated_at = ?"
                " WHERE watch_id = ? AND head_sha = ? AND name = ?",
                (
                    path, size, step, note, tests, key, tries, iso(now),
                    w.id, head, r.name,
                ),
            )  # fmt: skip
            _event(
                core, w, "pr_watch.ci_log", name=r.name, head_sha=head,
                saved=path is not None, bytes=size, note=note,
            )  # fmt: skip


async def _fetch(
    w: WatchRow,
    r: Row,
    auth: GitHubAuth,
    runner: Runner,
    s: "CiWatchSettings",
    box: list[circleci.CircleClient | None],
) -> tuple[str | None, int | None, str, str | None]:
    """(step, exit code, raw text, note) of a red check's failing step."""
    run = ci_checks.gh_run_of(r.link)
    if run is not None:
        text = await gh_reads.run_failed_log(
            auth, w.slug, run, max_bytes=s.log_max_bytes, runner=runner
        )
        return f"GitHub Actions run {run}", None, text, None
    project = f"gh/{w.slug}"
    job = ci_checks.job_of(r.link)
    if job is not None:
        if job[0].casefold() != project.casefold():
            return None, None, "", "The check's CircleCI project is not this repo"
        got = await (await _client(s, box)).job_failed_log(project, job[1])
        return got.step, got.exit_code, got.text, got.note
    wid = ci_checks.workflow_id_of(r.link)
    if wid is not None and r.kind == "rollup":
        c = await _client(s, box)
        for j in await c.workflow_jobs(wid):
            if j.status in _RED_JOB and j.job_number:
                got = await c.job_failed_log(project, j.job_number)
                step = f"{j.name}: {got.step or 'unknown step'}"
                return step, got.exit_code, got.text, got.note
        return None, None, "", "No failed job in the workflow"
    return None, None, "", "The check has no CircleCI or Actions link"


def _save(
    core: "Core",
    w: WatchRow,
    head: str,
    r: Row,
    step: str | None,
    code: int | None,
    text: str,
    s: "CiWatchSettings",
    token: str | None,
) -> tuple[Path | None, int]:
    """The redacted, capped log on disk (0600 in a 0700 dir); its size."""
    d = ci_dir(core, w)
    if d is None:
        return None, 0
    clean = _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    kept, dropped = ci_checks.tail_bytes(clean, s.log_cap_bytes)
    if token:
        kept = kept.replace(token, "***")
    kept = redact(kept)
    header = (
        f"# {r.name} at {head[:12]}"
        + (f" · step {step}" if step else "")
        + (f" · exit {code}" if code is not None else "")
        + (f" · {r.link}" if r.link else "")
    )
    header = redact(header.replace("\n", " "))[:600]
    if dropped:
        header += f"\n# the first {dropped} bytes were dropped (kept the end)"
    body = f"{header}\n{kept.rstrip()}\n"
    path = d / f"{head[:7]}-{ci_checks.log_slug(r.name)}.log"
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except OSError:
        log.exception("saving the CI log of watch %s failed", w.id)
        return None, 0
    return path, len(body.encode("utf-8"))


# --- holds --------------------------------------------------------------------


def _approval(
    core: "Core",
    w: WatchRow,
    head: str,
    r: Row,
    wid: str | None,
    ok: bool,
    status: str,
    error: str | None = None,
    *,
    row_id: str | None = None,
) -> str:
    """Record (or, with `row_id`, settle) one approve decision for the hold
    `r` of workflow `wid`; its row id. "sending" is written just before the
    POST: a pass cut off mid-POST leaves it, and the next pass reads it as a
    reply that was lost."""
    stamp = iso(core.clock())
    with core.tx():
        if row_id is None:
            row_id = new_id("ca")
            core.conn.execute(
                "INSERT OR IGNORE INTO ci_approvals (id, watch_id, head_sha, name,"
                " workflow_id, ok, status, error, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row_id, w.id, head, r.base, wid, int(ok), status, error, stamp),
            )
        else:
            core.conn.execute(
                "UPDATE ci_approvals SET ok = ?, status = ?, error = ?, at = ?"
                " WHERE id = ?",
                (int(ok), status, error, stamp, row_id),
            )
        if ok:
            core.conn.execute(
                "UPDATE ci_checks SET approved = 1 WHERE watch_id = ? AND"
                " head_sha = ? AND name = ? AND hold = 1",
                (w.id, head, r.name),
            )
        if status != "sending":
            _event(
                core, w,
                "pr_watch.ci_approved" if ok else "pr_watch.ci_approve_refused",
                name=r.base, workflow_id=wid, head_sha=head, status=status,
                error=error,
            )  # fmt: skip
    return row_id


def _error_kind(exc: Exception) -> str:
    return exc.kind if isinstance(exc, circleci.CircleError) else "github"


async def _holds(
    core: "Core",
    w: WatchRow,
    head: str,
    rows: list[Row],
    s: "CiWatchSettings",
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
    box: list[circleci.CircleClient | None],
) -> None:
    for r in rows:
        if not r.hold or r.approved or r.bucket != "pending":
            continue
        wid = ci_checks.workflow_id_of(r.link)
        done = core.conn.execute(
            "SELECT status, error FROM ci_approvals WHERE watch_id = ?"
            " AND head_sha = ? AND name = ? AND workflow_id IS ?",
            (w.id, head, r.base, wid),
        ).fetchall()
        statuses = [d["status"] for d in done]
        if any(st in FINAL_APPROVALS for st in statuses):
            continue
        errors = sum(st in ("error", "sending") for st in statuses)
        lost = any(d["status"] == "sending" or d["error"] == "reply_lost" for d in done)
        if wid is None:
            _approval(core, w, head, r, None, False, "no_workflow_link")
            continue
        sending: str | None = None
        try:
            c = await _client(s, box)
            job = next(
                (j for j in await c.workflow_jobs(wid)
                 if j.type == "approval" and j.name == r.base),
                None,
            )  # fmt: skip
            if job is not None and job.status == "blocked":
                continue  # its upstream jobs run: ask again next pass
            if job is None or job.status != "on_hold" or not job.approval_request_id:
                # after an approve whose reply was lost, "not on hold" most
                # likely means that approve landed
                status = "likely_approved" if lost else "not_on_hold"
                _approval(core, w, head, r, wid, False, status)
                continue
            # the head guards: CircleCI's pipeline and GitHub's PR, both now
            if await c.workflow_revision(wid) != head:
                _approval(core, w, head, r, wid, False, "head_moved")
                continue
            fresh = await gh_reads.pr_state(auth, w.slug, w.number, runner=runner)
            live = store.get_watch(core.conn, w.id)
            if (
                fresh.state != "OPEN"
                or fresh.head_sha != head
                or live is None
                or live.state != "watching"
                or live.head_sha != head
            ):
                _approval(core, w, head, r, wid, False, "head_moved")
                continue
            sending = _approval(core, w, head, r, wid, False, "sending", "reply_lost")
            await c.approve(wid, job.approval_request_id)
        except (circleci.CircleError, ReadError, RateLimited) as exc:
            if isinstance(exc, circleci.CircleError) and exc.skipped:
                continue  # CircleCI did not answer earlier in this pass: not a try
            kind = _error_kind(exc)
            if sending is not None and kind in ("timeout", "down"):
                kind = "reply_lost"  # the POST may have landed
            log.info("approving hold %s of watch %s: %s", r.base, w.id, kind)
            final = kind in _APPROVE_FINAL_ERRORS or errors + 1 >= APPROVE_TRIES
            _approval(
                core, w, head, r, wid, False, "failed" if final else "error", kind,
                row_id=sending,
            )  # fmt: skip
            continue
        _approval(core, w, head, r, wid, True, "approved", row_id=sending)


# --- operator actions and reads -----------------------------------------------


def mark_fixing(core: "Core", watch_id: str) -> None:
    """A fix task started on red checks: the head's CI state is ci_fixing
    until a new head (the fix's push) is read."""
    w = store.get_watch(core.conn, watch_id)
    if w is None or not w.head_sha:
        return
    with core.tx():
        cur = core.conn.execute(
            "UPDATE ci_watches SET state = 'ci_fixing', updated_at = ?"
            " WHERE watch_id = ? AND head_sha = ? AND state = 'ci_watching'",
            (iso(core.clock()), watch_id, w.head_sha),
        )
        if cur.rowcount:
            _event(core, w, "pr_watch.ci_state", state="ci_fixing", head_sha=w.head_sha)


def reset(core: "Core", watch_id: str) -> bool:
    """Re-watch: the head's logs and holds are tried again from scratch, the
    CI state is ci_watching, and a parked watch is watched again. False when
    the watch is stopped or unknown."""
    w = store.get_watch(core.conn, watch_id)
    if w is None or w.state == "stopped":
        return False
    now = core.clock()
    with core.tx():
        if w.head_sha:
            core.conn.execute(
                "UPDATE ci_checks SET log_key = NULL, log_tries = 0, log_note = NULL,"
                " updated_at = ? WHERE watch_id = ? AND head_sha = ?",
                (iso(now), watch_id, w.head_sha),
            )
            # a lost reply is kept: it tells a later "not on hold" apart
            core.conn.execute(
                "DELETE FROM ci_approvals WHERE watch_id = ? AND head_sha = ?"
                " AND ok = 0 AND status != 'sending'"
                " AND (error IS NULL OR error != 'reply_lost')",
                (watch_id, w.head_sha),
            )
            core.conn.execute(
                "UPDATE ci_watches SET state = 'ci_watching', updated_at = ?"
                " WHERE watch_id = ? AND state != 'ci_green'",
                (iso(now), watch_id),
            )
            core.conn.execute(
                "UPDATE ci_watches SET note = NULL WHERE watch_id = ?", (watch_id,)
            )
        if w.state == "parked":
            store.rewatch_tx(core.conn, watch_id, now)
        _event(core, w, "pr_watch.ci_rewatched", head_sha=w.head_sha)
    return True


def _tail(path: Path, lines: int) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    body = text.splitlines()[1:]  # the header line
    if body and body[0].startswith("# the first "):
        body = body[1:]
    return body[-lines:]


def _safe(core: "Core", w: WatchRow, stored: str | None) -> Path | None:
    """The stored log path when it is a file inside the watch's CI dir."""
    d = ci_dir(core, w)
    if not stored or d is None:
        return None
    p = Path(stored)
    try:
        if p.resolve().parent != d.resolve() or not p.is_file():
            return None
    except OSError:
        return None
    return p


_ORDER = {"fail": 0, "cancel": 1, "pending": 2, "pass": 3, "skipping": 4}


def view(core: "Core", watch_id: str) -> dict[str, Any]:
    """What the CI table shows: the state, the head's rows (red first), each
    with its log's last lines, and the head's approvals."""
    s = settings(core)
    out: dict[str, Any] = {
        "enabled": s is not None, "watching": False, "state": None,
        "head_sha": None, "polled_at": None, "note": None, "rows": [],
        "approvals": [],
    }  # fmt: skip
    w = store.get_watch(core.conn, watch_id)
    if w is None:
        return out
    out["watching"] = w.state == "watching"
    cw = core.conn.execute(
        "SELECT * FROM ci_watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    if cw is None:
        return out
    head = cw["head_sha"]
    out.update(
        state=cw["state"], head_sha=head, polled_at=cw["polled_at"], note=cw["note"]
    )
    lines = s.log_tail_lines if s is not None else 40
    rows = core.conn.execute(
        "SELECT * FROM ci_checks WHERE watch_id = ? AND head_sha = ?",
        (watch_id, head),
    ).fetchall()
    for r in sorted(
        rows, key=lambda r: (r["gone"], r["ignored"], _ORDER.get(r["bucket"], 5),
                             r["name"]),
    ):  # fmt: skip
        path = _safe(core, w, r["log_path"])
        has_log = r["log_path"] is not None or r["log_note"] is not None
        out["rows"].append(
            {
                "name": r["name"], "base": r["base"], "bucket": r["bucket"],
                "kind": r["kind"], "link": r["link"], "ignored": bool(r["ignored"]),
                "hold": bool(r["hold"]), "approved": bool(r["approved"]),
                "flips": r["flips"], "gone": bool(r["gone"]),
                "log": {
                    "saved": path is not None, "step": r["log_step"],
                    "note": r["log_note"], "bytes": r["log_bytes"],
                    "tests": json.loads(r["log_tests"]) if r["log_tests"] else [],
                    "tail": _tail(path, lines) if path is not None else [],
                } if has_log else None,
            }
        )  # fmt: skip
    out["approvals"] = [
        {k: a[k] for k in ("name", "workflow_id", "status", "error", "at")}
        | {"ok": bool(a["ok"])}
        for a in core.conn.execute(
            "SELECT name, workflow_id, ok, status, error, at FROM ci_approvals"
            " WHERE watch_id = ?"
            " AND head_sha = ? ORDER BY at, rowid",
            (watch_id, head),
        )
    ]
    return out


def log_text(core: "Core", watch_id: str, name: str) -> str | None:
    """The saved log of check `name` at the watch's CI head (None: none)."""
    w = store.get_watch(core.conn, watch_id)
    cw = core.conn.execute(
        "SELECT head_sha FROM ci_watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    if w is None or cw is None:
        return None
    row = core.conn.execute(
        "SELECT log_path FROM ci_checks WHERE watch_id = ? AND head_sha = ?"
        " AND name = ?",
        (watch_id, cw["head_sha"], name),
    ).fetchone()
    path = _safe(core, w, row["log_path"] if row else None)
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def fix_logs(core: "Core", w: WatchRow, lines: int | None = None) -> list[str]:
    """For a fix brief: each red check's saved log tail at the watch's head,
    as text lines (untrusted: the caller fences them)."""
    s = settings(core)
    if s is None or not w.head_sha:
        return []
    n = lines or s.log_tail_lines
    out: list[str] = []
    for r in core.conn.execute(
        "SELECT name, log_path, log_step FROM ci_checks WHERE watch_id = ?"
        " AND head_sha = ? AND bucket IN ('fail', 'cancel') AND ignored = 0"
        " AND gone = 0 AND log_path IS NOT NULL ORDER BY name",
        (w.id, w.head_sha),
    ):
        path = _safe(core, w, r["log_path"])
        if path is None:
            continue
        step = f" (step {r['log_step']})" if r["log_step"] else ""
        out.append(f"Log of {r['name']}{step}, last lines:")
        out.extend(f"  {ln}" for ln in _tail(path, n))
    return out
