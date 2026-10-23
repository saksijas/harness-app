"""The GitHub issues poller and its intake states (P2b Task 6; modelled on
`linear/intake.py`).

`GitHubIssuesIntake.poll_once` turns labelled GitHub issues, assigned to the
operator, in repos with `github_issues: true`, into M4 deliveries:

- one poll: the gh login, then re-consideration of waiting rows (oldest
  first: a freed slot goes to the oldest), discovery per enabled repo since
  its cursor, the retry of starts that failed after creation, change
  detection on open deliveries, and the re-check of issues waiting for the
  operator;
- admission through M4's `admit_delivery` only, after the slot check and
  the label provenance check (fail closed: a label someone else added, or
  label events past 3 pages, need the operator's Start); a second admission
  of one issue is M4's `task_sources` IntegrityError and is adopted;
- the cursor `kv['github_issues.cursor.<alias>']` is read as `since =
  cursor - 5 min` and written only after that repo's whole pass succeeded,
  to the newest `updated_at` seen (never later than the poll's start);
- errors: `RateLimited` holds every cursor until `retry_at`; any other
  `ReadError` backs off x2 from 60 s to 30 min; `ReadError("auth")` pauses
  polling and write-back until the stat fingerprint of the gh `hosts.yml`
  changes (its contents are never read), with one notice per pause;
- change detection never acts: an edit is recorded as part names
  (`changes`), a closed, unassigned, unlabelled or transferred issue as
  `detached`; the delivery goes on;
- notices are recorded `core_to_user` rows of kind `notice` (sent through
  the daemon's notice poster), once per (issue, reason) via
  `notified_json`; their text names `owner/repo#N` only (M4L ruling D2).

Polling runs as one Phase 1 job (Task 8); `kick()` makes it due on the next
tick. Every entry point (poll, Start, manual pick) holds `poll_lock`, so a
Start and a poll never interleave.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.compose import admit  # 031 Task 13
from switchboard.config import Config, GitHubIssuesSettings, RepoConfig
from switchboard.core.github import TOKEN_ENVS
from switchboard.core.store import iso
from switchboard.github_issues import brief, records
from switchboard.github_issues.api import IssuesApi
from switchboard.github_issues.models import GhIssue, GhLabelEvent
from switchboard.github_issues.records import (
    GhIssueConflict,
    GhIssueRow,
    GhPickRefused,
)
from switchboard.prwatch import notices
from switchboard.prwatch.gh_reads import RateLimited, ReadError
from switchboard.workflow import intake
from switchboard.workflow import records as wrecords

if TYPE_CHECKING:
    from switchboard.core.service import Core
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

__all__ = [
    "GhIssueConflict",
    "GhPickRefused",
    "GitHubIssueSource",
    "GitHubIssuesIntake",
    "PollStatus",
    "open_count",
]

POLL_KEY = "github_issues.poll"
CURSOR_KEY = "github_issues.cursor.{alias}"
JOB_KEY = "jobs.github_issues.last_run"
EXACT_KEY = "github_issues.cursor_exact.{alias}"
AUTH_NOTICE_KEY = "github_issues.auth_notice"
TIE_NOTE = 1000
OVERLAP = timedelta(minutes=5)
BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 1800
RECONSIDER_LIMIT = 20
REFRESH_LIMIT = 50
VIA_LABEL = "github-label"
AUTH_REJECTED = "GitHub rejected the gh login"
LOGIN_FIX = "run `switchboard github login`"
ENABLE_FIX = "set `github_issues: true` on the repo"
PICK_FIX = "paste an issue like owner/repo#12 or its github.com issue URL"
CLOSED = "closed on GitHub"
UNASSIGNED = "unassigned on GitHub"
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(\[bot\])?$")

ApiFactory = Callable[[], IssuesApi | None]


class GitHubIssueSource:
    """M4's IntakeSource for GitHub issues. Capture needs the API, so the
    poller does it; `capture` here is the pure part (github_issues.brief)."""

    name = "github_issue"
    # The gh token stays in gh's config dir; the names that would override it
    # are scrubbed from every worker, and the dir is denied to them (M4S).
    secret_envs: tuple[str, ...] = TOKEN_ENVS

    def __init__(self, kick: Callable[[], None]) -> None:
        self._kick = kick

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        d = config.settings.gh_config_dir
        return () if d is None else (d,)

    def capture(self, *args: Any, **kwargs: Any) -> intake.Brief:
        return brief.capture(*args, **kwargs)

    async def on_delivered(self, task: Any, receipt: dict) -> None:
        """The PR milestone: run the job (and its outbox pump) soon."""
        self._kick()


@dataclass(frozen=True)
class PollStatus:
    on: bool = False
    max_open: int = 0
    repos: list[str] | None = None
    gh_login: str | None = None
    operator_login: str | None = None
    last_poll_at: str | None = None
    last_ok_at: str | None = None
    last_error: str | None = None
    failures: int = 0
    backoff_until: str | None = None
    # The stat fingerprint of gh's hosts.yml when GitHub rejected the login:
    # paused while it is unchanged.
    auth_failed_fingerprint: str | None = None
    problem: str | None = None
    fix: str | None = None
    # alias -> the error of a repo whose pass failed while others went on
    repo_errors: dict[str, str] | None = None

    def paused_for(self, fingerprint: str) -> bool:
        return (
            self.auth_failed_fingerprint is not None
            and self.auth_failed_fingerprint == fingerprint
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | None) -> "PollStatus":
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def open_count(core: "Core") -> int:
    """Open GitHub issue deliveries: `github_issue` briefs whose workflow is
    a draft, active or waiting for the operator (Linear's are not counted)."""
    marks = ",".join("?" * len(records.OPEN_STATUSES))
    row = core.conn.execute(
        "SELECT COUNT(*) FROM task_sources ts"
        " JOIN workflows w ON w.task_id = ts.task_id"
        f" WHERE ts.source = 'github_issue' AND w.status IN ({marks})",
        records.OPEN_STATUSES,
    ).fetchone()
    return int(row[0])


def _parse(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _gh_time(dt: datetime) -> str:
    """GitHub's timestamp form (`2026-10-14T12:00:00Z`); compares as text."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def _gone(exc: ReadError, slug: str) -> str | None:
    """Why an issue read means the issue left (ruling R15), else None."""
    if exc.kind == "not_found":
        return "deleted on GitHub (or no longer visible to the gh login)"
    if exc.kind == "transferred":
        return f"transferred out of {slug}"
    return None


def _plain(exc: Exception) -> bool:
    """A GitHub error that is neither a rate limit nor a rejected login."""
    return isinstance(exc, ReadError) and exc.kind != "auth"


def _slots(n: int) -> str:
    return f"{n} GitHub issue {'delivery is' if n == 1 else 'deliveries are'} open"


@dataclass(frozen=True)
class _Ctx:
    """One pass's GitHub side: the API, the gh login (whose comments are
    Switchboard's) and the operator's login (who may label)."""

    api: IssuesApi
    gh_login: str
    operator: str


class GitHubIssuesIntake:
    def __init__(
        self,
        core: "Core",
        config: Config,
        engine: "DeliveryEngine",
        api_factory: ApiFactory,
    ) -> None:
        self.core = core
        self.config = config
        self.engine = engine
        self.api_factory = api_factory
        self.poll_lock = asyncio.Lock()
        self._seen: set[str] = set()
        self._refused_wait: dict[str, tuple[datetime, int]] = {}  # P2b Final
        # alias -> a note of this poll that did not fail it (one issue's read
        # error, a tie group too large)
        self._notes: dict[str, str] = {}

    @property
    def s(self) -> GitHubIssuesSettings:
        return self.config.settings.github_issues

    def _repos(self) -> list[RepoConfig]:
        return [r for r in self.config.repos if r.github_issues and r.github]

    def _repo_for(self, slug: str) -> RepoConfig | None:
        for r in self.config.repos:
            if r.github and r.github.casefold() == slug.casefold():
                return r
        return None

    # --- status -----------------------------------------------------------

    def status(self) -> PollStatus:
        return PollStatus.from_json(self.core.get_kv(POLL_KEY))

    # P2b Task 8
    def refresh_status(self) -> PollStatus:
        """Store the status with the settings as they are now (`on`,
        `max_open`, the repos), before any poll: the snapshot reads them."""
        return self._save(self.status())

    # end P2b Task 8

    def _save(self, st: PollStatus, *, recovered: bool = False) -> PollStatus:
        """Store the status. `recovered` (a poll that succeeded): the
        auth-notice mark goes in the same transaction as the cleared pause,
        so the next pause, whatever its fingerprint, is notified again."""
        st = replace(
            st,
            on=self.s.enabled,
            max_open=self.s.max_open,
            repos=[r.alias for r in self._repos()],
        )
        with self.core.tx():
            self.core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (POLL_KEY, st.to_json(), self.core.now()),
            )
            if recovered:
                self.core.conn.execute(
                    "DELETE FROM kv WHERE key = ?", (AUTH_NOTICE_KEY,)
                )
        return st

    def _fingerprint(self) -> str:
        """The stat fingerprint of gh's hosts.yml (never its contents): a
        login, a logout or a token refresh changes it."""
        d = self.config.settings.gh_config_dir
        if d is None:
            return "off"
        try:
            st = os.stat(Path(d) / "hosts.yml")
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unreadable"
        return f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"

    def paused(self) -> bool:
        """Paused for a rejected gh login (the outbox does not post either)."""
        return self.status().paused_for(self._fingerprint())

    def kick(self) -> None:
        """Make the `github_issues` job due on the next tick (a delivery
        reached a milestone: its comment goes out soon)."""
        with contextlib.suppress(Exception):  # a stopped daemon's kick
            self.core.set_kv(JOB_KEY, None)

    # --- one poll -----------------------------------------------------------

    async def poll_once(self, *, force: bool = False) -> PollStatus:
        """One intake pass. `force` ("Poll now") ignores a backoff and a
        pause, never the 'off' switch."""
        async with self.poll_lock:
            st, now = self.status(), self.core.clock()
            api = self.api_factory() if self.s.enabled else None
            if api is None:
                return self._save(
                    replace(
                        st,
                        problem="GitHub issues are off",
                        fix="set github_issues.enabled and gh_config_dir",
                    )
                )
            fp = self._fingerprint()
            if not force and st.paused_for(fp):
                return self._save(st)
            if not force and st.backoff_until and now < _parse(st.backoff_until):
                return self._save(st)
            st = replace(st, last_poll_at=iso(now))
            self._seen = set()
            self._notes = {}
            try:
                gh_login = await api.viewer_login()
            except (RateLimited, ReadError) as exc:
                st = await self._failed(api, st, now, fp, [exc])
                return self._save(st)
            ctx = _Ctx(api, gh_login, self.s.operator_login or gh_login)
            errors: list[RateLimited | ReadError] = []
            repo_errors: dict[str, str] = {}
            shared_failed = False

            async def phase(fn: Callable[[], Awaitable[None]]) -> bool:
                """Run one step; its GitHub error is kept, and only an auth
                failure or a rate limit stops the rest of the poll."""
                try:
                    await fn()
                except (RateLimited, ReadError) as exc:
                    errors.append(exc)
                    return isinstance(exc, ReadError) and exc.kind != "auth"
                return True

            self._adopt_orphans()
            go = await phase(lambda: self._reconsider(ctx))
            shared_failed = shared_failed or bool(errors)
            repos = self._repos()
            for repo in repos:
                if not go:
                    break
                before = len(errors)
                go = await phase(lambda r=repo: self._discover(ctx, r, now))  # type: ignore[misc]
                if len(errors) > before:
                    repo_errors[repo.alias] = str(errors[-1])[:300]
            for step in (self._retry_drafts, self._refresh_tracked_in(ctx),
                         self._refresh_waiting_in(ctx)):  # fmt: skip
                if not go:
                    break
                before = len(errors)
                go = await phase(step)
                shared_failed = shared_failed or len(errors) > before
            healthy = not shared_failed and len(repo_errors) < len(repos)
            notes = {**self._notes, **repo_errors}
            if errors and not (healthy and all(_plain(e) for e in errors)):
                st = await self._failed(api, st, now, fp, errors)
                return self._save(replace(st, repo_errors=notes or None))
            st = replace(
                st,
                gh_login=ctx.gh_login,
                operator_login=ctx.operator,
                last_ok_at=iso(now),
                last_error=(
                    None
                    if not notes
                    else "; ".join(f"{a}: {e}" for a, e in notes.items())
                ),
                failures=0,
                backoff_until=None,
                auth_failed_fingerprint=None,
                problem=None,
                fix=None,
                repo_errors=notes or None,
            )
            return self._save(st, recovered=True)

    def _refresh_tracked_in(self, ctx: "_Ctx") -> Callable[[], Awaitable[None]]:
        return lambda: self._refresh_tracked(ctx)

    def _refresh_waiting_in(self, ctx: "_Ctx") -> Callable[[], Awaitable[None]]:
        return lambda: self._refresh_waiting(ctx)

    async def _failed(
        self,
        api: IssuesApi,
        st: PollStatus,
        now: datetime,
        fp: str,
        errors: Sequence[RateLimited | ReadError],
    ) -> PollStatus:
        """The status after a poll GitHub failed: a rate limit waits until
        `retry_at`; a rejected login, confirmed by one more `api user`,
        pauses; anything else backs off x2 from 60 s to 30 min."""
        limits = [e for e in errors if isinstance(e, RateLimited)]
        if limits:
            until = max(max(e.retry_at for e in limits), now + timedelta(seconds=1))
            return replace(
                st, last_error="rate limited by GitHub", backoff_until=iso(until)
            )
        if any(isinstance(e, ReadError) and e.kind == "auth" for e in errors):
            if await self._login_rejected(api):
                return self._paused(st, fp)
            return replace(
                st,
                last_error=f"{AUTH_REJECTED} once; the login still works, so "
                "Switchboard goes on next poll",
                backoff_until=iso(now + timedelta(seconds=self.s.poll_seconds)),
            )
        n = st.failures + 1
        delay = min(BACKOFF_SECONDS * 2 ** (n - 1), MAX_BACKOFF_SECONDS)
        return replace(
            st,
            failures=n,
            last_error=str(errors[-1])[:300],
            backoff_until=iso(now + timedelta(seconds=delay)),
        )

    @staticmethod
    async def _login_rejected(api: IssuesApi) -> bool:
        """True only when `api user` is rejected as unauthenticated too."""
        try:
            await api.viewer_login()
        except ReadError as exc:
            return exc.kind == "auth"
        except RateLimited:
            return False
        return False

    def _paused(self, st: PollStatus, fp: str) -> PollStatus:
        """Paused for this hosts.yml. One notice per pause: the mark (kv
        `github_issues.auth_notice`, the fingerprint) and the notice row
        share a transaction."""
        st = replace(
            st,
            auth_failed_fingerprint=fp,
            last_error=AUTH_REJECTED,
            problem=AUTH_REJECTED,
            fix=LOGIN_FIX,
        )
        msg: str | None = None
        with self.core.tx():
            r = self.core.conn.execute(
                "SELECT value FROM kv WHERE key = ?", (AUTH_NOTICE_KEY,)
            ).fetchone()
            if r is None or r["value"] != fp:
                self.core.conn.execute(
                    "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                    " updated_at = excluded.updated_at",
                    (AUTH_NOTICE_KEY, fp, self.core.now()),
                )
                msg = notices.record_notice_tx(
                    self.core,
                    f"{AUTH_REJECTED}; Switchboard stopped reading GitHub issues "
                    f"and posting their comments. Fix: {LOGIN_FIX}.",
                )
        notices.post(self.core, msg)
        return st

    # --- discovery ----------------------------------------------------------

    def _matches(self, issue: GhIssue, operator: str) -> tuple[bool, bool]:
        """(assigned to the operator, carries the label), case-insensitive."""
        assigned = operator.casefold() in {a.casefold() for a in issue.assignees}
        labelled = self.s.label.casefold() in {x.casefold() for x in issue.labels}
        return assigned, labelled

    def _upsert(self, issue: GhIssue, repo: str, operator: str) -> GhIssueRow:
        assigned, labelled = self._matches(issue, operator)
        with self.core.tx():
            return records.upsert_issue_tx(
                self.core,
                issue,
                repo=repo,
                assigned_to_operator=assigned,
                labelled=labelled,
                now=self.core.now(),
            )

    async def _discover(self, ctx: _Ctx, repo: RepoConfig, now: datetime) -> None:
        """One repo's pass: open issues with the label, assigned to the
        operator, updated since the cursor minus the overlap (PRs are
        dropped by the API). The cursor moves only after the whole pass. A
        window cut at 4 pages (ruling R14) moves it to the last row's
        `updated_at`, and the next pass starts exactly there (no overlap)."""
        assert repo.github is not None
        key = CURSOR_KEY.format(alias=repo.alias)
        exact_key = EXACT_KEY.format(alias=repo.alias)
        cursor = self.core.get_kv(key)
        exact = self.core.get_kv(exact_key) == "1"
        since = None
        if cursor:
            since = cursor if exact else _gh_time(_parse(cursor) - OVERLAP)
        got = await ctx.api.list_updated(
            repo.github, label=self.s.label, assignee=ctx.operator, since=since
        )
        for issue in got.issues:
            await self._consider(ctx, repo, issue)
        if got.truncated and got.end is not None:
            # The cut keeps every row of its last `updated_at` (PRs too), so
            # the next pass may start exactly there; when that is no later
            # than this pass's start (one time fills the window), one second
            # after it: that whole run was considered.
            new = got.end
            if since is not None and new <= since:
                new = _gh_time(_parse(new) + timedelta(seconds=1))
            if got.tie > TIE_NOTE:
                self._notes[repo.alias] = (
                    f"{got.tie} issues share the updated time {got.end}"
                )
            self.core.set_kv(key, new)  # may go back: `since` still moves on
            if not exact:
                self.core.set_kv(exact_key, "1")
            return
        if not got.issues:
            return
        new = min(max(i.updated_at for i in got.issues), _gh_time(now))
        if cursor is None or new > cursor:
            self.core.set_kv(key, new)
        if exact:
            self.core.set_kv(exact_key, "0")

    async def _consider(self, ctx: _Ctx, repo: RepoConfig, issue: GhIssue) -> None:
        """An issue from the list. Its new `updated_at` is written together
        with sending the row back to `new`, so a decision that fails half
        way (a read error) is taken again next poll by `_reconsider`."""
        old = records.get_issue(self.core, issue.node_id)
        if old is not None and old.task_id is not None:
            return  # delivered: change detection reads it
        if issue.node_id in self._seen:
            return
        self._seen.add(issue.node_id)
        if (
            old is not None
            and old.intake != "new"
            and old.gh_updated_at == issue.updated_at
        ):
            return  # nothing new (the overlap); waiting rows are re-considered
        assigned, labelled = self._matches(issue, ctx.operator)
        with self.core.tx():
            row = records.upsert_issue_tx(
                self.core,
                issue,
                repo=repo.alias,
                assigned_to_operator=assigned,
                labelled=labelled,
                now=self.core.now(),
            )
            if row.intake != "new":
                row = records.set_intake_tx(self.core, row.node_id, "new")
        await self._try_admit(ctx, repo, row, auto=True)

    async def _reconsider(self, ctx: _Ctx) -> None:
        """Rows waiting for something that may have changed (a slot, M4's
        admission, a crash or a failed read before the decision), oldest
        first; each row on its own (`_per_row`)."""
        for row in records.reconsider_rows(self.core, limit=RECONSIDER_LIMIT):
            if row.node_id in self._seen:
                continue
            self._seen.add(row.node_id)
            repo = self._repo_for(row.slug)
            if repo is None or not repo.github_issues:
                continue  # the repo was switched off; nothing is polled there
            # P2b Final: a refused row waits out its own backoff (60 s, then
            # doubling to 30 min) instead of being read every poll.
            now = self.core.clock()
            wait = self._refused_wait.get(row.node_id)
            if row.intake == "refused" and wait and now < wait[0]:
                continue
            await self._per_row(
                row,
                lambda rp=repo, r=row: self._try_admit(ctx, rp, r, auto=True),  # type: ignore[misc]
            )
            after = records.get_issue(self.core, row.node_id)
            if after is not None and after.intake == "refused":
                delay = min(
                    (wait[1] * 2) if wait else BACKOFF_SECONDS, MAX_BACKOFF_SECONDS
                )
                until = now + timedelta(seconds=delay)
                self._refused_wait[row.node_id] = (until, delay)
            else:
                self._refused_wait.pop(row.node_id, None)
            # end P2b Final

    async def _per_row(self, row: GhIssueRow, fn: Callable[[], Awaitable[Any]]) -> None:
        """One issue's step: its read error (not a rejected login, not a rate
        limit) is noted under its repo instead of failing the poll."""
        try:
            await fn()
        except ReadError as exc:
            if exc.kind == "auth":
                raise
            self._notes[row.repo] = f"{row.label}: {exc}"[:300]

    # --- admission ----------------------------------------------------------

    def _adopt_orphans(self) -> None:
        """Rows M4 admitted but never linked (a crash between M4's
        transaction and the link, a pick's row included): linked now."""
        for node_id in records.orphans(self.core):
            self._adopt(node_id)

    def _adopt(self, node_id: str) -> str | None:
        """Link the task an earlier admission of this issue created (a crash
        between M4's transaction and `link_task_tx`); its task id or None."""
        task_id = records.task_for_issue(self.core, node_id)
        if task_id is None:
            return None
        row = records.get_issue(self.core, node_id)
        if row is None or row.task_id is not None:
            return task_id
        wf = wrecords.workflow_for_task(self.core, task_id)
        via = self._brief_via(wf.id) if wf is not None else None
        # A draft the poller admitted was meant to start: the poller retries
        # it. A manual draft stays a draft.
        reason = (
            "the start did not finish before a restart; Switchboard retries it"
            if wf is not None and wf.status == "draft" and via == VIA_LABEL
            else None
        )
        with self.core.tx():
            records.link_task_tx(
                self.core,
                node_id,
                task_id,
                captured=None,
                via=via or VIA_LABEL,
                evidence={"adopted": True},
                reason=reason,
            )
        return task_id

    def _brief_via(self, wf_id: str) -> str | None:
        r = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.via') FROM events"
            " WHERE subject_type = 'workflow' AND subject_id = ?"
            " AND kind = 'intake.brief' ORDER BY id LIMIT 1",
            (wf_id,),
        ).fetchone()
        return r[0] if r and isinstance(r[0], str) else None

    async def _try_admit(
        self,
        ctx: _Ctx,
        repo: RepoConfig,
        row: GhIssueRow | None,
        *,
        auto: bool,
        issue: GhIssue | None = None,
        by: str = "operator",
        via: str = VIA_LABEL,
        start: bool = True,
        message_id: str | None = None,
    ) -> intake.Admitted | None:
        """Check the slot, read the issue, check who labelled it, admit.
        `auto`: the poller (refusals are recorded and notified, never
        raised); otherwise the operator's own act (Start, manual pick):
        refusals raise and store nothing: a picked issue's row is written
        just before M4's admission (so a crash after it is adopted) and
        removed again when that admission refuses, if this call made it."""
        assert row is not None or not auto  # the poller always has the row
        if row is not None:
            node_id, label = row.node_id, row.label
        else:
            assert issue is not None  # a pick without a row brings the issue
            node_id, label = issue.node_id, f"{issue.slug}#{issue.number}"
        if (task_id := self._adopt(node_id)) is not None:
            if not auto:
                raise GhIssueConflict(
                    f"{label} was already delivered as task {task_id}"
                )
            return None
        if (n := open_count(self.core)) >= self.s.max_open:
            why = _slots(n)
            if not auto:
                raise GhIssueConflict(why)
            assert row is not None
            self._intake(row, "waiting_slot", reason=why)
            return None
        if issue is None:
            assert row is not None
            issue = await self._read(ctx, row)
            if issue is None:
                return None
        made = False
        mine: bool | None = None
        event: GhLabelEvent | None = None
        if auto:
            assert row is not None
            row = self._upsert(issue, repo.alias, ctx.operator)
            if issue.state != "open":
                self._intake(row, "closed", reason=CLOSED)
                return None
            if not (row.assigned_to_operator and row.labelled):
                why = (
                    UNASSIGNED
                    if not row.assigned_to_operator
                    else f"the `{self.s.label}` label was removed"
                )
                self._intake(row, "closed", reason=why)
                return None
            events = await ctx.api.label_events(issue.slug, issue.number)
            event = brief.newest_label_event(events, self.s.label)
            actor = None if event is None else event.actor
            mine = None if actor is None else _same(actor, ctx.operator)
            with self.core.tx():
                records.set_provenance_tx(
                    self.core,
                    row.node_id,
                    added_by_operator=mine,
                    event_id=None if event is None else str(event.id),
                    actor=actor,
                )
            consent = mine is True or not self.s.require_own_label
            if not (self.s.auto_start and consent):
                self._needs_confirmation(row, mine, actor)
                return None
        comments = await ctx.api.comments(issue.slug, issue.number)
        if not auto:
            # The pick's row exists before M4's transaction, so a crash
            # between that and the link is adopted (`_adopt_orphans`).
            made = records.get_issue(self.core, issue.node_id) is None
            self._upsert(issue, repo.alias, ctx.operator)
        captured = brief.capture(
            issue,
            comments,
            repo=repo.alias,
            operator_login=ctx.operator,
            gh_login=ctx.gh_login,
            settings=self.s,
            now=self.core.clock(),
        )
        try:
            # 031 Task 13: with compose.intake, a start admits a composed task
            # (a draft pick stays Deliver's draft, R1). The operator's act or
            # their own label is "operator"; another's label is "core" (B-R3)
            if start and admit.intake_workflow(self.config) == "composed":
                adm = await admit.admit_intake(
                    self.engine,
                    captured,
                    started_by="operator" if not auto or mine is True else "core",
                    origin="github_issue",
                    via=via,
                    message_id=message_id,
                )
            else:
                adm = await intake.admit_delivery(
                    self.engine,
                    captured,
                    personas=intake.DeliveryPersonas(),
                    admitted_by="operator" if by == "operator" else "orchestrator",
                    via=via,
                    start=start,
                    message_id=message_id,
                )
            # end 031 Task 13
        except intake.AdmissionRefused as exc:
            if not auto:
                if made:
                    with self.core.tx():
                        records.forget_unlinked_tx(self.core, issue.node_id)
                raise
            assert row is not None
            self._intake(row, "refused", reason=exc.reason, fix=exc.fix)
            self._notify_once(
                row,
                f"refused:{exc.reason}",
                f"GitHub issue {row.label} was not started: {exc.reason}. "
                f"Fix: {exc.fix}.",
            )
            return None
        except sqlite3.IntegrityError:  # task_sources: admitted already
            task_id = self._adopt(issue.node_id)
            if not auto:
                raise GhIssueConflict(
                    f"{label} was already delivered as task {task_id}"
                ) from None
            return None
        kept, _ = brief.included_comments(
            comments,
            operator_login=ctx.operator,
            gh_login=ctx.gh_login,
            comments_from=self.s.comments_from,
            max_comments=self.s.max_comments,
        )
        parts = brief.content_parts(issue, kept)
        baseline = {**parts, "sha256": brief.content_sha256(issue, kept)}
        evidence = {
            "label_added_by_operator": mine,
            "label_event": None if event is None else str(event.id),
        }
        with self.core.tx():
            records.link_task_tx(
                self.core,
                issue.node_id,
                adm.task.id,
                captured=baseline,
                via=via,
                evidence=evidence,
                reason=adm.error,
            )
        return adm

    async def _read(self, ctx: _Ctx, row: GhIssueRow) -> GhIssue | None:
        """The issue as GitHub has it now, for an automatic admission. One
        that is gone (404, 410) or transferred leaves the queue as `closed`;
        anything else (junk included) is an outage and propagates."""
        try:
            return await ctx.api.issue(row.slug, row.number)
        except ReadError as exc:
            if (why := _gone(exc, row.slug)) is None:
                raise
        self._intake(row, "closed", reason=why)
        return None

    def _needs_confirmation(
        self, row: GhIssueRow, mine: bool | None, actor: str | None
    ) -> None:
        if not self.s.auto_start:
            why, says = "auto_start is off", "is labelled and"
        elif mine is False:
            who = actor if actor and _LOGIN_RE.fullmatch(actor) else "someone else"
            why, says = f"labelled by {who}", "was labelled by someone else and"
        else:
            why = "Switchboard could not tell who added the label"
            says = "was labelled, but Switchboard could not tell by whom; it"
        self._intake(row, "needs_confirmation", reason=why)
        self._notify_once(
            row,
            "needs_confirmation",
            f"GitHub issue {row.label} {says} is waiting for your Start: "
            f"{self.config.settings.base_url}/app/",
        )

    async def _retry_drafts(self) -> None:
        """Starts that failed after the task existed: retried each poll. A
        draft made on purpose has no reason and is left alone."""
        for row in records.drafts_to_retry(self.core):
            assert row.task_id is not None
            via = records.admitted_via(self.core, row.node_id) or VIA_LABEL
            try:
                await intake.start_delivery(
                    self.engine, row.task_id, by="operator", via=via
                )
            except intake.AdmissionRefused as exc:
                self._intake(row, "admitted", reason=str(exc))
                continue
            self._intake(row, "admitted", reason=None)

    # --- change detection ---------------------------------------------------

    async def _refresh_tracked(self, ctx: _Ctx) -> None:
        """Open deliveries: the issue re-read each poll, its comments only
        when `updated_at` moved. Banner facts only; never acts. One issue's
        read error is noted under its repo and the others go on."""
        for row in records.tracked_issues(self.core, limit=REFRESH_LIMIT):
            await self._per_row(row, lambda r=row: self._refresh_one(ctx, r))  # type: ignore[misc]

    async def _refresh_one(self, ctx: _Ctx, row: GhIssueRow) -> None:
        try:
            issue = await ctx.api.issue(row.slug, row.number)
        except ReadError as exc:
            if (why := _gone(exc, row.slug)) is None:
                raise
            with self.core.tx():
                records.mark_detached_tx(self.core, row.node_id, why)
            return
        assigned, labelled = self._matches(issue, ctx.operator)
        unlabelled = f"the `{self.s.label}` label was removed"
        # A manual pick never had the label or the assignee: it is
        # detached only after it gained one and lost it again.
        if issue.state != "open":
            detached: str | None = CLOSED
        elif not assigned and (row.assigned_to_operator or row.detached == UNASSIGNED):
            detached = UNASSIGNED
        elif not labelled and (row.labelled or row.detached == unlabelled):
            detached = unlabelled
        else:
            detached = None
        baseline: dict | None = None
        if issue.updated_at != row.gh_updated_at or row.captured is None:
            comments = await ctx.api.comments(issue.slug, issue.number)
            kept, _ = brief.included_comments(
                comments,
                operator_login=ctx.operator,
                gh_login=ctx.gh_login,
                comments_from=self.s.comments_from,
                max_comments=self.s.max_comments,
            )
            baseline = {
                **brief.content_parts(issue, kept),
                "sha256": brief.content_sha256(issue, kept),
            }
        with self.core.tx():
            records.upsert_issue_tx(
                self.core,
                issue,
                repo=row.repo,
                assigned_to_operator=assigned,
                labelled=labelled,
                now=self.core.now(),
            )
            if baseline is not None:
                if row.captured is None:
                    records.set_captured_tx(self.core, row.node_id, baseline)
                elif (
                    baseline["sha256"] != row.captured.get("sha256")
                    and baseline["sha256"] != row.content_sha256
                ):
                    records.mark_changed_tx(
                        self.core,
                        row.node_id,
                        content_sha256=baseline["sha256"],
                        changes=brief.diff_parts(row.captured, baseline),
                    )
            records.mark_detached_tx(self.core, row.node_id, detached)

    async def _refresh_waiting(self, ctx: _Ctx) -> None:
        """Issues waiting for the operator's Start: one closed, unlabelled,
        unassigned or gone on GitHub leaves the queue as `closed` (rows are
        never deleted; discovery brings it back if it returns). A row whose
        issue still matches is left untouched, so discovery still sees its
        next update as new."""
        for row in records.waiting_operator_rows(self.core, limit=REFRESH_LIMIT):
            try:
                issue = await ctx.api.issue(row.slug, row.number)
            except ReadError as exc:
                if (why := _gone(exc, row.slug)) is None:
                    raise
                self._intake(row, "closed", reason=why)
                continue
            assigned, labelled = self._matches(issue, ctx.operator)
            if issue.state != "open":
                why = CLOSED
            elif not labelled:
                why = f"the `{self.s.label}` label was removed"
            elif not assigned:
                why = UNASSIGNED
            else:
                with self.core.tx():  # still waiting: to the back of the queue
                    records.mark_checked_tx(self.core, row.node_id)
                continue
            row = self._upsert(issue, row.repo, ctx.operator)
            self._intake(row, "closed", reason=why)

    # --- the operator's acts --------------------------------------------------

    async def start_issue(
        self, node_id: str, *, by: str = "operator", via: str = "api"
    ) -> str:
        """Start on a `needs_confirmation` row; the new task's id."""
        async with self.poll_lock:
            row = records.get_issue(self.core, node_id)
            # A waiting row an update sent back to `new` (its decision then
            # failed to read GitHub) still takes the Start it was waiting for.
            waiting = row is not None and (
                row.intake == "needs_confirmation"
                or (
                    row.intake == "new"
                    and row.task_id is None
                    and "needs_confirmation" in row.notified
                )
            )
            if row is None or not waiting:
                state = "unknown" if row is None else row.intake
                name = row.label if row is not None else "that GitHub issue"
                raise GhIssueConflict(
                    f"{name} is not waiting for confirmation ({state})"
                )
            return await self._pick(row.slug, row.number, start=True, by=by, via=via)

    async def deliver(
        self,
        ref: str,
        *,
        start: bool,
        by: str = "operator",
        via: str = "api",
        message_id: str | None = None,
    ) -> str:
        """The manual pick: `owner/repo#12`, `alias#12` or the issue URL, of
        a repo with `github_issues: true`. Label and assignee are not
        required; the slot and M4's admission are. The new task's id."""
        try:
            slug, number = brief.parse_issue_ref(ref, self.config.repos)
        except ValueError as exc:
            raise GhPickRefused(str(exc), PICK_FIX, code="bad_ref") from None
        async with self.poll_lock:
            return await self._pick(
                slug, number, start=start, by=by, via=via, message_id=message_id
            )

    async def _pick(
        self,
        slug: str,
        number: int,
        *,
        start: bool,
        by: str,
        via: str,
        message_id: str | None = None,
    ) -> str:
        """Under `poll_lock`: route, read, admit (refusals raise)."""
        repo = self._repo_for(slug)
        if repo is None or not repo.github_issues:
            raise GhPickRefused(
                f"{slug} is not a repo Switchboard takes GitHub issues from",
                ENABLE_FIX,
                code="unroutable",
            )
        api = self.api_factory() if self.s.enabled else None
        if api is None:
            raise GhPickRefused(
                "GitHub issues are off",
                "set github_issues.enabled and gh_config_dir",
                code="off",
            )
        fp = self._fingerprint()
        if self.status().paused_for(fp):
            raise GhPickRefused(AUTH_REJECTED, LOGIN_FIX, code="paused")
        try:
            gh_login = await api.viewer_login()
            ctx = _Ctx(api, gh_login, self.s.operator_login or gh_login)
            try:
                issue = await api.issue(slug, number)
            except ReadError as exc:
                if exc.kind not in ("not_found", "transferred"):
                    raise
                raise GhPickRefused(
                    f"GitHub has no issue {slug}#{number} the gh login can read"
                    if exc.kind == "not_found"
                    else f"{slug}#{number} was transferred to another repository",
                    PICK_FIX,
                    code="github",
                ) from None
            row = records.get_issue(self.core, issue.node_id)
            if row is not None and row.task_id is not None:
                raise GhIssueConflict(
                    f"{row.label} was already delivered as task {row.task_id}"
                )
            adm = await self._try_admit(
                ctx,
                repo,
                row,
                auto=False,
                issue=issue,
                by=by,
                via=via,
                start=start,
                message_id=message_id,
            )
        except RateLimited:
            raise GhPickRefused(
                "GitHub is rate limiting Switchboard",
                "try again in a few minutes",
                code="github",
            ) from None
        except ReadError as exc:
            if exc.kind == "auth":
                self._save(self._paused(self.status(), fp))
                raise GhPickRefused(AUTH_REJECTED, LOGIN_FIX, code="paused") from None
            raise GhPickRefused(
                f"GitHub did not answer ({exc.kind})", "try again later", code="github"
            ) from None
        assert adm is not None  # not auto: every refusal raised
        return adm.task.id

    # --- writes and notices ---------------------------------------------------

    def _intake(
        self,
        row: GhIssueRow,
        state: str,
        *,
        reason: str | None = None,
        fix: str | None = None,
    ) -> None:
        with self.core.tx():
            records.set_intake_tx(self.core, row.node_id, state, reason=reason, fix=fix)

    def _notify_once(self, row: GhIssueRow, key: str, text: str) -> None:
        """One notice per issue and reason: the mark and the message row
        share a transaction; the row is posted after the commit."""
        msg: str | None = None
        with self.core.tx():
            if records.add_notified_tx(self.core, row.node_id, key):
                msg = notices.record_notice_tx(self.core, text)
        notices.post(self.core, msg)
