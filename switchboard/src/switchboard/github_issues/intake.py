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
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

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


def _newest_label_event(
    events: Sequence[GhLabelEvent] | None, label: str
) -> GhLabelEvent | None:
    """The event `brief.label_added_by` names the actor of."""
    if events is None:
        return None
    want = label.casefold()
    best: GhLabelEvent | None = None
    for e in events:
        if e.event != "labeled" or e.label.casefold() != want:
            continue
        if best is None or (e.created_at, str(e.id)) >= (best.created_at, str(best.id)):
            best = e
    return best


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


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

    def _save(self, st: PollStatus) -> PollStatus:
        st = replace(
            st,
            on=self.s.enabled,
            max_open=self.s.max_open,
            repos=[r.alias for r in self._repos()],
        )
        self.core.set_kv(POLL_KEY, st.to_json())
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
            try:
                gh_login = await api.viewer_login()
                ctx = _Ctx(api, gh_login, self.s.operator_login or gh_login)
                await self._reconsider(ctx)
                for repo in self._repos():
                    await self._discover(ctx, repo, now)
                await self._retry_drafts()
                await self._refresh_tracked(ctx)
                await self._refresh_waiting(ctx)
            except RateLimited as exc:
                until = max(exc.retry_at, now + timedelta(seconds=1))
                st = replace(
                    st, last_error="rate limited by GitHub", backoff_until=iso(until)
                )
            except ReadError as exc:
                if exc.kind == "auth":
                    st = self._paused(st, fp)
                else:
                    n = st.failures + 1
                    delay = min(BACKOFF_SECONDS * 2 ** (n - 1), MAX_BACKOFF_SECONDS)
                    st = replace(
                        st,
                        failures=n,
                        last_error=str(exc)[:300],
                        backoff_until=iso(now + timedelta(seconds=delay)),
                    )
            else:
                st = replace(
                    st,
                    gh_login=ctx.gh_login,
                    operator_login=ctx.operator,
                    last_ok_at=iso(now),
                    last_error=None,
                    failures=0,
                    backoff_until=None,
                    auth_failed_fingerprint=None,
                    problem=None,
                    fix=None,
                )
            return self._save(st)

    def _paused(self, st: PollStatus, fp: str) -> PollStatus:
        """Paused for this hosts.yml; one notice per pause (a "Poll now" on a
        login already paused posts no second one)."""
        again = st.paused_for(fp)
        st = replace(
            st,
            auth_failed_fingerprint=fp,
            last_error=AUTH_REJECTED,
            problem=AUTH_REJECTED,
            fix=LOGIN_FIX,
        )
        if not again:
            self._post(
                f"{AUTH_REJECTED}; Switchboard stopped reading GitHub issues and "
                f"posting their comments. Fix: {LOGIN_FIX}."
            )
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
        dropped by the API). The cursor moves only after the whole pass."""
        assert repo.github is not None
        key = CURSOR_KEY.format(alias=repo.alias)
        cursor = self.core.get_kv(key)
        since = _gh_time(_parse(cursor) - OVERLAP) if cursor else None
        found = await ctx.api.list_updated(
            repo.github, label=self.s.label, assignee=ctx.operator, since=since
        )
        newest: str | None = None
        for issue in found:
            await self._consider(ctx, repo, issue)
            if newest is None or issue.updated_at > newest:
                newest = issue.updated_at
        if newest is None:
            return
        new = min(newest, _gh_time(now))
        if cursor is None or new > cursor:
            self.core.set_kv(key, new)

    async def _consider(self, ctx: _Ctx, repo: RepoConfig, issue: GhIssue) -> None:
        old = records.get_issue(self.core, issue.node_id)
        if old is not None and old.task_id is not None:
            return  # delivered: change detection reads it
        if issue.node_id in self._seen:
            return
        self._seen.add(issue.node_id)
        row = self._upsert(issue, repo.alias, ctx.operator)
        if (
            old is not None
            and old.intake != "new"
            and old.gh_updated_at == issue.updated_at
        ):
            return  # nothing new (the overlap); waiting rows are re-considered
        await self._try_admit(ctx, repo, row, auto=True)

    async def _reconsider(self, ctx: _Ctx) -> None:
        """Rows waiting for something that may have changed (a slot, M4's
        admission, a crash before the decision), oldest first."""
        for row in records.reconsider_rows(self.core, limit=RECONSIDER_LIMIT):
            if row.node_id in self._seen:
                continue
            self._seen.add(row.node_id)
            repo = self._repo_for(row.slug)
            if repo is None or not repo.github_issues:
                continue  # the repo was switched off; nothing is polled there
            await self._try_admit(ctx, repo, row, auto=True)

    # --- admission ----------------------------------------------------------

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
        refusals raise and store nothing, and a picked issue gets its row
        only once it is admitted."""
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
            event = _newest_label_event(events, self.s.label)
            actor = brief.label_added_by(events, self.s.label)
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
            adm = await intake.admit_delivery(
                self.engine,
                captured,
                personas=intake.DeliveryPersonas(),
                admitted_by="operator" if by == "operator" else "orchestrator",
                via=via,
                start=start,
                message_id=message_id,
            )
        except intake.AdmissionRefused as exc:
            if not auto:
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
            if not auto:
                self._upsert(issue, repo.alias, ctx.operator)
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
        if not auto:
            self._upsert(issue, repo.alias, ctx.operator)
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
        GitHub no longer serves under its repo (deleted, transferred) leaves
        the queue as `closed`; outages still back off the poll."""
        try:
            return await ctx.api.issue(row.slug, row.number)
        except ReadError as exc:
            if exc.kind not in ("not_found", "junk"):
                raise
        self._intake(row, "closed", reason=f"no longer readable in {row.slug}")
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
        for row in records.issues(self.core, intake=("admitted",)):
            if row.task_id is None or row.reason is None:
                continue
            wf = wrecords.workflow_for_task(self.core, row.task_id)
            if wf is None or wf.status != "draft":
                continue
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
        when `updated_at` moved. Banner facts only; never acts."""
        for row in records.tracked_issues(self.core, limit=REFRESH_LIMIT):
            try:
                issue = await ctx.api.issue(row.slug, row.number)
            except ReadError as exc:
                if exc.kind not in ("not_found", "junk"):
                    raise
                with self.core.tx():
                    records.mark_detached_tx(
                        self.core,
                        row.node_id,
                        f"no longer in {row.slug} (transferred or deleted)",
                    )
                continue
            assigned, labelled = self._matches(issue, ctx.operator)
            unlabelled = f"the `{self.s.label}` label was removed"
            # A manual pick never had the label or the assignee: it is
            # detached only after it gained one and lost it again.
            if issue.state != "open":
                detached: str | None = CLOSED
            elif not assigned and (
                row.assigned_to_operator or row.detached == UNASSIGNED
            ):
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
                if exc.kind not in ("not_found", "junk"):
                    raise
                self._intake(row, "closed", reason=f"no longer readable in {row.slug}")
                continue
            assigned, labelled = self._matches(issue, ctx.operator)
            if issue.state != "open":
                why = CLOSED
            elif not labelled:
                why = f"the `{self.s.label}` label was removed"
            elif not assigned:
                why = UNASSIGNED
            else:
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
            if row is None or row.intake != "needs_confirmation":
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
                if exc.kind not in ("not_found", "junk"):
                    raise
                raise GhPickRefused(
                    f"GitHub has no issue {slug}#{number} the gh login can read",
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

    def _channel(self) -> str:
        # The PR watcher's poster (bound by the daemon when Telegram is on)
        # sends notice rows; without one they stay in the web messages.
        return "telegram" if self.core in notices._POSTERS else "web"

    def _notify_once(self, row: GhIssueRow, key: str, text: str) -> None:
        """One notice per issue and reason: the mark and the message row
        share a transaction; the row is posted after the commit."""
        msg: str | None = None
        with self.core.tx():
            if records.add_notified_tx(self.core, row.node_id, key):
                msg = self.core._record_message_tx(
                    "core_to_user", self._channel(), text, kind="notice"
                )
        notices.post(self.core, msg)

    def _post(self, text: str) -> None:
        """A notice with no issue row (the auth pause): one per pause."""
        with self.core.tx():
            msg = self.core._record_message_tx(
                "core_to_user", self._channel(), text, kind="notice"
            )
        notices.post(self.core, msg)
