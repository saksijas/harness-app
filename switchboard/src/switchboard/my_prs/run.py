"""090 Task 3: Run on a changes-requested PR, and the re-request of review.

Run opens a composed task through the PR path (`pr_form.open_pr_task`) and
writes a `my_pr_runs` row: the logins whose latest review asked for changes
and the head the PR had. The agent may not request a review (the host hook
refuses it), so Core does it: when the daemon's settle job (every 5 min,
whether the page is read or not) finds the task finished, `settle` reads the
PR on GitHub, and asks the same reviewers again only if the head moved, the PR
is still open and the agent was not stopped (a stopped one is `skipped`).
`rerequested_at` is set by a success; `error` holds `no_push`, `skipped` or
the reason a call failed (the card's Re-request button retries it).
"""

import json
import logging
import os
import re
from datetime import datetime  # 090 final fix
from typing import Any

from switchboard.compose import publish
from switchboard.compose import records as compose_records
from switchboard.config import Config
from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, Runner
from switchboard.core.service import Core
from switchboard.my_prs.models import PrRow, RerequestOut, RerequestState

log = logging.getLogger(__name__)

REQUEST_TEXT = (
    "Address the review that requested changes: fix exactly what the reviewers"
    " asked, answer each thread you fixed, push to the PR."
)
NO_PUSH = "no_push"
SKIPPED = "skipped"
TIMEOUT_SECONDS = 30.0
EVENT = "my_prs.rerequested"

_starting: set[tuple[str, int]] = set()  # Runs in flight (one at a time per PR)


class Refused(Exception):
    def __init__(self, msg: str, task_id: str | None = None) -> None:
        super().__init__(msg)
        self.msg = msg
        self.task_id = task_id


def _finished(core: Core, task_id: str) -> bool:
    if core.get_task(task_id).status in publish.CLOSED:
        return True
    try:
        return compose_records.get(core, task_id).finished_outcome is not None
    except Exception:  # not a composed task: only its status counts
        return False


# 090 final fix
def _cancelled(core: Core, task_id: str) -> bool:
    """The task was stopped (cancelled, or a cap Stop): its work is not a
    reply to the review, so the reviewers are not asked by themselves."""
    if core.get_task(task_id).status == "cancelled":
        return True
    try:
        return compose_records.get(core, task_id).finished_outcome == "cancelled"
    except Exception:  # not a composed task: only its status counts
        return False


def _at(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def rerequested_since_changes(core: Core, repo: str, row: PrRow) -> str | None:
    """When the newest Run's re-request is newer than the newest review that
    asked for changes (GitHub keeps the PR in Changes requested until a
    reviewer answers): that re-request's time, else None."""
    last = core.conn.execute(
        "SELECT rerequested_at FROM my_pr_runs WHERE repo = ? AND number = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (repo, row.number),
    ).fetchone()
    at = _at(last["rerequested_at"]) if last is not None else None
    if at is None:
        return None
    changes = _at(row.changes_at)
    if changes is not None and changes >= at:
        return None
    return str(last["rerequested_at"])


# end 090 final fix


def open_run(core: Core, repo: str, number: int) -> str | None:
    """The task id of a Run on this PR whose task is still open."""
    rows = core.conn.execute(
        "SELECT task_id FROM my_pr_runs WHERE repo = ? AND number = ?"
        " ORDER BY created_at DESC, rowid DESC",
        (repo, number),
    ).fetchall()
    for r in rows:
        if not _finished(core, r["task_id"]):
            return str(r["task_id"])
    return None


async def start(engine: Any, core: Core, config: Config, row: PrRow) -> str:
    """The new task's id. `Refused` when the PR is not in Changes requested or
    a task of a Run is still open on it (then with that task's id)."""
    from switchboard.compose import pr_form
    from switchboard.workflow import intake

    alias = config.settings.my_prs.repo
    if alias is None:
        raise Refused("My PRs is off: set my_prs.repo")
    if row.bucket != "changes_requested":
        raise Refused(f"PR #{row.number} is not waiting on changes")
    key = (alias, row.number)
    if key in _starting:
        raise Refused(f"a Run on PR #{row.number} is starting")
    if (open_task := open_run(core, alias, row.number)) is not None:
        raise Refused(f"PR #{row.number} already has task {open_task}", open_task)
    # 090 final fix: the reviewers were asked again and have not answered
    if (asked := rerequested_since_changes(core, alias, row)) is not None:
        when = _at(asked)
        shown = when.strftime("%Y-%m-%d %H:%M UTC") if when else asked
        raise Refused(f"Review was re-requested at {shown}; waiting for the reviewers")
    # end 090 final fix
    _starting.add(key)
    try:
        try:
            task_id = await pr_form.open_pr_task(
                engine,
                core,
                repo=alias,
                pr=str(row.number),
                title=f"PR #{row.number}: {row.title}",
                text=REQUEST_TEXT,
            )
        except intake.AdmissionRefused as exc:
            raise Refused(str(exc)) from exc
        with core.tx() as conn:
            conn.execute(
                "INSERT INTO my_pr_runs(task_id, repo, number, head_sha_at_start,"
                " rerequest_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    alias,
                    row.number,
                    row.head_sha,
                    json.dumps(row.changes_by),
                    core.now(),
                ),
            )
        return task_id
    finally:
        _starting.discard(key)


# --- GitHub ---------------------------------------------------------------------


class _GhFailed(Exception):
    pass


async def _gh(auth: GitHubAuth, runner: Runner, args: list[str]) -> str:
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), TIMEOUT_SECONDS)
    if res.timed_out:
        raise _GhFailed("GitHub did not answer in time")
    if res.code != 0:
        # gh's text is not echoed (it can carry token fragments); its status is
        m = re.search(r"HTTP (\d{3})", res.err or "")
        raise _GhFailed(
            f"GitHub refused it (HTTP {m[1]})" if m else f"gh exited {res.code}"
        )
    return res.out


def _slug(config: Config, alias: str) -> str:
    slug = config.repo(alias).github
    if not slug:
        raise _GhFailed(f"repo {alias} has no github slug")
    return slug


# --- settle ---------------------------------------------------------------------


def _row(core: Core, task_id: str) -> Any:
    return core.conn.execute(
        "SELECT * FROM my_pr_runs WHERE task_id = ?", (task_id,)
    ).fetchone()


def _store(core: Core, task_id: str, *, at: str | None, error: str | None) -> None:
    with core.tx() as conn:
        conn.execute(
            "UPDATE my_pr_runs SET rerequested_at = ?, error = ? WHERE task_id = ?",
            (at, error, task_id),
        )


async def _decide(
    core: Core,
    config: Config,
    auth: GitHubAuth,
    gh: Runner,
    task_id: str,
    *,
    manual: bool = False,  # 090 final fix: the card's button
) -> None:
    """Check the PR and request the reviewers again, when it should be. The
    outcome is stored on the row."""
    row = _row(core, task_id)
    logins: list[str] = json.loads(row["rerequest_json"])
    # 090 final fix: a stopped agent's Run is not re-requested by itself
    # (nothing is read or posted); Re-request review on the card still can
    if not manual and _cancelled(core, task_id):
        _store(core, task_id, at=None, error=SKIPPED)
        return
    # end 090 final fix
    try:
        slug = _slug(config, row["repo"])
        path = f"repos/{slug}/pulls/{row['number']}"
        out = await _gh(
            auth, gh, ["api", path, "--jq", "{state: .state, head: .head.sha}"]
        )
        try:
            pr = json.loads(out)
            state, head = str(pr["state"]), str(pr["head"])
        except (ValueError, KeyError, TypeError) as exc:
            raise _GhFailed("GitHub's answer was not as expected") from exc
        if state != "open":
            _store(core, task_id, at=None, error=SKIPPED)
            return
        if head == row["head_sha_at_start"]:
            _store(core, task_id, at=None, error=NO_PUSH)
            return
        if not logins:
            _store(core, task_id, at=None, error=SKIPPED)
            return
        args = ["api", "-X", "POST", f"{path}/requested_reviewers"]
        for login in logins:
            args += ["-f", f"reviewers[]={login}"]
        await _gh(auth, gh, args)
    except _GhFailed as exc:
        _store(core, task_id, at=None, error=str(exc))
        return
    at = core.now()
    with core.tx() as conn:
        conn.execute(
            "UPDATE my_pr_runs SET rerequested_at = ?, error = NULL WHERE task_id = ?",
            (at, task_id),
        )
        core._event(
            "task",
            task_id,
            EVENT,
            number=row["number"],
            logins=logins,
            head=head,
        )


async def settle(core: Core, config: Config, auth: GitHubAuth, gh: Runner) -> list[str]:
    """Each finished Run not yet settled is decided once; the task ids that
    were. A failed call is stored and not retried here (Re-request retries)."""
    pending = core.conn.execute(
        "SELECT task_id FROM my_pr_runs"
        " WHERE rerequested_at IS NULL AND error IS NULL ORDER BY created_at, rowid"
    ).fetchall()
    done: list[str] = []
    for r in pending:
        tid = r["task_id"]
        if not _finished(core, tid):
            continue
        try:
            await _decide(core, config, auth, gh, tid)
            done.append(tid)
        except Exception:
            log.exception("my_prs: settling %s failed", tid)
    return done


async def rerequest(
    core: Core, config: Config, auth: GitHubAuth, gh: Runner, task_id: str
) -> None:
    """The card's Re-request review: decide again (the PR is read again, so a
    push since is seen). `Refused` while the task is open or when it is done."""
    row = _row(core, task_id)
    if row is None:
        raise Refused(f"task {task_id} has no Run")
    if row["rerequested_at"] is not None:
        raise Refused("the review was requested already")
    if not _finished(core, task_id):
        raise Refused(f"task {task_id} is still running", task_id)
    await _decide(core, config, auth, gh, task_id, manual=True)  # 090 final fix


def state_of(core: Core, task_id: str) -> RerequestOut | None:
    row = _row(core, task_id)
    return None if row is None else _out(core, row)


def _out(core: Core, row: Any) -> RerequestOut:
    err, at = row["error"], row["rerequested_at"]
    state: RerequestState
    if at is not None:
        state = "done"
    elif err == NO_PUSH:
        state = "no_push"
    elif err == SKIPPED:
        state = "skipped"
    elif err is not None:
        state = "failed"
    else:
        state = "running"
    return RerequestOut(
        task_id=row["task_id"],
        at=at,
        logins=json.loads(row["rerequest_json"]),
        error=err if state == "failed" else None,
        state=state,
    )


def latest_by_number(core: Core, repo: str) -> dict[int, tuple[str, str, RerequestOut]]:
    """number -> (task id, task status, re-request) of the newest Run on each
    PR of `repo`, for the page's join."""
    out: dict[int, tuple[str, str, RerequestOut]] = {}
    rows = core.conn.execute(
        "SELECT * FROM my_pr_runs WHERE repo = ? ORDER BY created_at, rowid", (repo,)
    ).fetchall()
    for r in rows:  # later rows replace earlier
        out[r["number"]] = (
            r["task_id"],
            core.get_task(r["task_id"]).status,
            _out(core, r),
        )
    return out
