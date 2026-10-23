"""The Linear poller (M4L spec §1.3, §2, §4.1, §4.5, §5; plan Task 7).

`LinearIntake` turns labelled, assigned Linear issues into M4 deliveries:

- one poll: the viewer, then re-consideration of waiting rows (oldest first:
  slots go to the oldest-labelled issue), discovery since the cursor, the
  retry of starts that failed after creation, change detection on open
  deliveries, then the outbox pump;
- admission through M4's `admit_delivery` only, after routing, the slot
  check and the label provenance check (fail closed); a second admission of
  one issue is M4's `task_sources` IntegrityError and is adopted;
- the cursor (`kv['linear.cursor']`) is written only after a poll that read
  every discovery page and finished, and only to the newest `updatedAt` it
  saw (never a row's position: Linear's sort direction is not relied on);
- errors per spec §2.3: rate limits and outages back off, malformed answers
  wait one interval, a rejected key pauses everything until the key file
  changes; one oversized issue is refused on its own row, not the poll;
- every notice is a recorded `core_to_user` message posted by id through
  M4's `notify_operator` (controller ruling D1), so a restart re-sends it.

The poll status is `kv['linear.poll']` (JSON of `PollStatus`), also read by
the orchestrator snapshot (ruling D5: `on`, `max_open`, `last_poll_at`,
`backoff_until`, ...). It never holds the key.

Every entry point (poll, pump, Start, manual pick) holds `poll_lock`, so a
dashboard Start and a poll never interleave. SQLite and httpx stay on the
event loop.
"""

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path  # M4S Task 4
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from switchboard import attention_store  # Pair Task 4
from switchboard.attention import Event  # Pair Task 4
from switchboard.compose import admit  # 031 Task 13
from switchboard.config import Config, LinearSettings  # M4S Task 4: Config
from switchboard.core.store import iso
from switchboard.linear import auth, brief, records
from switchboard.linear.client import (
    MAX_TRACKED,
    LinearAuthError,
    LinearClient,
    LinearRateLimited,
    LinearRejected,
    LinearUnavailable,
)
from switchboard.linear.models import CLOSED_TYPES, IssueDetail, IssueSummary, Viewer
from switchboard.linear.outbox import LinearConflict
from switchboard.linear.records import LinearPickRefused
from switchboard.runtimes.env import LINEAR_ENVS  # M4S Task 4
from switchboard.workflow import intake
from switchboard.workflow import records as wrecords

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

__all__ = [
    "LinearConflict",
    "LinearIntake",
    "LinearPickRefused",
    "LinearSource",
    "PollStatus",
    "Pumpable",
    "open_count",
]

POLL_KEY = "linear.poll"
CURSOR_KEY = "linear.cursor"
PASS_KEY = "linear.discover_pass"
OVERLAP = timedelta(minutes=5)
MAX_PAGES = 4
RECONSIDER_LIMIT = 20
MAX_BACKOFF_SECONDS = 1800
LOW_BUDGET = 10
LOGIN = auth.LOGIN
AUTH_REJECTED = "Linear rejected the API key"
PICK_FIX = "paste an issue id like ENG-123 or its linear.app URL"
OPEN_STATUSES = ("draft", "active", "waiting_operator")


class Pumpable(Protocol):
    """Task 8's `LinearOutbox` as the poller uses it (`pump` runs under
    `poll_lock`; its auth, rate-limit and outage errors propagate here)."""

    async def pump(self, client: LinearClient) -> int: ...


class LinearSource:
    """M4's IntakeSource for Linear. Capture needs the client, so the poller
    does it; `capture` here is the pure part (linear.brief.capture)."""

    name = "linear"
    # M4S Task 4 (spec §7.4, S18): the Linear key, read by Core from the key
    # file in linear_config_dir; the names are scrubbed from every worker.
    secret_envs: tuple[str, ...] = LINEAR_ENVS

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        d = config.settings.linear_config_dir
        return () if d is None else (d,)

    # end M4S Task 4

    def __init__(self, kick: Callable[[], None]) -> None:
        self._kick = kick

    def capture(self, *args: Any, **kwargs: Any) -> intake.Brief:
        return brief.capture(*args, **kwargs)

    async def on_delivered(self, task: Any, receipt: dict) -> None:
        """The PR milestone: pump the outbox now instead of at the next poll."""
        self._kick()


@dataclass(frozen=True)
class PollStatus:
    configured: bool = False
    signed_in: bool = False
    viewer_name: str | None = None
    workspace: str | None = None
    last_ok_at: str | None = None
    last_error: str | None = None
    failures: int = 0
    backoff_until: str | None = None
    auth_failed_fingerprint: str | None = None
    rate_remaining: int | None = None
    rate_reset_at: str | None = None
    truncated: bool = False
    problem: str | None = None
    fix: str | None = None
    # Ruling D5: what the orchestrator snapshot shows without the settings.
    on: bool = False
    max_open: int = 0
    last_poll_at: str | None = None
    # Issues the last poll could not check (one oversized answer), with why.
    skipped: list[str] | None = None
    # M4L final fixes (1): the key file the pause is about (auth.KeyRead's
    # file_id); a key file that changed in any way lifts the pause.
    auth_failed_file: str | None = None

    def paused_for(self, key: "auth.KeyRead") -> bool:
        """Paused for this very key file: the key was rejected (and the
        rejection confirmed) and the file has not changed since."""
        return (
            self.auth_failed_fingerprint is not None
            and self.auth_failed_fingerprint == key.fingerprint
            and self.auth_failed_file == key.file_id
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
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def open_count(core: Any) -> int:
    """Open Linear deliveries (spec §5.2): Linear briefs whose workflow is a
    draft, active or waiting for the operator."""
    marks = ",".join("?" * len(OPEN_STATUSES))
    row = core.conn.execute(
        "SELECT COUNT(*) FROM task_sources ts"
        " JOIN workflows w ON w.task_id = ts.task_id"
        f" WHERE ts.source = 'linear' AND w.status IN ({marks})",
        OPEN_STATUSES,
    ).fetchone()
    return int(row[0])


def _parse(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _wire(dt: datetime) -> str:
    """The client's fixed-width UTC form (timestamps compare as strings)."""
    return dt.astimezone(UTC).isoformat(timespec="milliseconds")


def _since(cursor: str) -> str:
    """The discovery filter's lower bound: the cursor minus the overlap."""
    return _wire(_parse(cursor) - OVERLAP)


@dataclass(frozen=True)
class _Pass:
    """A discovery pass: one filter (`since`) over every page."""

    EMPTY = "{}"

    since: str | None
    after: str | None  # the next page; None: the pass has not paged yet
    newest: str | None  # the newest updatedAt seen so far
    started: str  # Switchboard's clock when the pass began
    done: bool = False

    @classmethod
    def load(cls, raw: str | None) -> "_Pass":
        try:
            d = json.loads(raw or cls.EMPTY)
            return cls(d["since"], d["after"], d["newest"], d["started"])
        except (ValueError, KeyError, TypeError):
            return cls(None, None, None, "")

    def dump(self) -> str:
        return json.dumps(
            {
                "since": self.since,
                "after": self.after,
                "newest": self.newest,
                "started": self.started,
            },
            sort_keys=True,
        )


def _too_large(exc: LinearUnavailable) -> bool:
    # The client's constant text for an answer over MAX_RESPONSE_BYTES.
    return str(exc).endswith("answer was too large")


def _labeller(detail: IssueDetail, label: str) -> str | None:
    """The display name on the newest history entry that added the label."""
    label_id = detail.summary.label_id(label)
    if label_id is None:
        return None
    for entry in reversed(detail.history):
        if label_id in entry.added_label_ids:
            return brief._name(entry.actor_name) if entry.actor_name else None
    return None


def _label_entry(detail: IssueDetail, label: str) -> tuple[str | None, str | None]:
    """(history entry id, actor id) of the newest label add."""
    label_id = detail.summary.label_id(label)
    if label_id is not None:
        for entry in reversed(detail.history):
            if label_id in entry.added_label_ids:
                return entry.id, entry.actor_id
    return None, None


class LinearIntake:
    def __init__(
        self,
        engine: "DeliveryEngine",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        outbox: Pumpable | None = None,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        """`notify` posts a recorded message id (M4's `notify_operator`);
        default: the engine's. None there (no Telegram): notices are only
        marked in `notified_json` and shown on the dashboard."""
        self.engine = engine
        self.core = engine.core
        self.config = engine.config
        self.transport = transport
        self.outbox = outbox
        self._notify_override = notify
        self.poll_lock = asyncio.Lock()
        self._kicked = asyncio.Event()
        self._seen: set[str] = set()
        self._skipped: list[str] = []

    @property
    def s(self) -> LinearSettings:
        return self.config.settings.linear

    # 041: "pick up any task": with auto_start on and require_own_label off,
    # the poller also takes open issues assigned to the operator that have no
    # label (Linear only; GitHub issues still need theirs).
    @property
    def take_assigned(self) -> bool:
        return self.s.auto_start and not self.s.require_own_label

    # end 041

    @property
    def notify(self) -> Callable[[str], None] | None:
        if self._notify_override is not None:
            return self._notify_override
        return self.engine.notify_operator

    # --- status ---------------------------------------------------------

    def status(self) -> PollStatus:
        return PollStatus.from_json(self.core.get_kv(POLL_KEY))

    def _save(self, st: PollStatus) -> PollStatus:
        st = replace(
            st,
            on=self.config.settings.linear_config_dir is not None,
            max_open=self.s.max_open,
        )
        self.core.set_kv(POLL_KEY, st.to_json())
        return st

    def next_delay(self) -> float:
        """Seconds until the next poll: the interval, or the backoff."""
        st = self.status()
        if st.backoff_until:
            left = (_parse(st.backoff_until) - self.core.clock()).total_seconds()
            if left > 0:
                return max(left, 1.0)
        return float(self.s.poll_seconds)

    # --- the loop -------------------------------------------------------

    def kick(self) -> None:
        """Pump the outbox soon (a delivery reached a milestone)."""
        with contextlib.suppress(RuntimeError):  # the loop it waited on is gone
            self._kicked.set()

    async def forever(self) -> None:
        """The daemon's Linear loop: poll, then wait for the next poll; a
        kick in between runs only the pump. Nothing escapes but cancel."""
        loop = asyncio.get_running_loop()
        while True:
            await self._guarded(self.poll_once)
            deadline = loop.time() + self.next_delay()
            while (left := deadline - loop.time()) > 0:
                try:
                    await asyncio.wait_for(self._kicked.wait(), left)
                except TimeoutError:
                    break
                self._kicked.clear()
                await self._guarded(self.pump_now)

    @staticmethod
    async def _guarded(fn: Callable[[], Awaitable[Any]]) -> None:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("the Linear loop failed; it goes on")

    # --- one poll -------------------------------------------------------

    async def poll_once(self, *, force: bool = False) -> PollStatus:
        async with self.poll_lock:
            st, now = self.status(), self.core.clock()
            key = auth.read_key(self.config)
            if key.key is None:
                return self._save(
                    replace(
                        st,
                        configured=key.fingerprint != "off",
                        signed_in=False,
                        problem=key.problem,
                        fix=key.fix,
                    )
                )
            if st.paused_for(key) and not force:
                return self._save(st)  # paused until the key file changes
            if not force and st.backoff_until and now < _parse(st.backoff_until):
                return self._save(st)
            st = replace(st, last_poll_at=iso(now))
            self._seen, self._skipped = set(), []
            done: list[_Pass] = []

            async def body(client: LinearClient) -> PollStatus:
                viewer = await client.viewer()
                await self._reconsider(client, viewer)
                p = await self._discover(client, viewer)
                await self._retry_drafts()
                await self._refresh_tracked(client, viewer)
                await self._refresh_waiting(client, viewer)
                if self.outbox is not None:
                    await self.outbox.pump(client)
                done.append(p)
                return replace(
                    st,
                    configured=True,
                    signed_in=True,
                    viewer_name=viewer.name,
                    workspace=viewer.org_name,
                    last_ok_at=iso(now),
                    last_error=None,
                    failures=0,
                    backoff_until=None,
                    auth_failed_fingerprint=None,
                    auth_failed_file=None,
                    truncated=not p.done,
                    problem=None,
                    fix=None,
                    skipped=list(self._skipped),
                )

            st = await self._with_client(key, st, now, body)
            if done:  # only a whole, successful poll moves either (spec §2.2)
                self._advance(done[0])
            return self._save(st)

    def _advance(self, p: "_Pass") -> None:
        if not p.done:
            self.core.set_kv(PASS_KEY, p.dump())
            return
        if self.core.get_kv(PASS_KEY) not in (None, _Pass.EMPTY):
            self.core.set_kv(PASS_KEY, _Pass.EMPTY)  # never deleted (rule)
        if p.newest is None:
            return
        new = min(p.newest, p.started)
        old = self.core.get_kv(CURSOR_KEY)
        if old is None or new > old:
            self.core.set_kv(CURSOR_KEY, new)

    async def pump_now(self) -> None:
        """The outbox only, under the same auth and backoff rules."""
        async with self.poll_lock:
            if self.outbox is None:
                return
            st, now = self.status(), self.core.clock()
            key = auth.read_key(self.config)
            if key.key is None or st.paused_for(key):
                return
            if st.backoff_until and now < _parse(st.backoff_until):
                return
            outbox = self.outbox

            async def body(client: LinearClient) -> PollStatus:
                await outbox.pump(client)
                return st

            self._save(await self._with_client(key, st, now, body))

    async def _with_client(
        self,
        key: auth.KeyRead,
        st: PollStatus,
        now: datetime,
        body: Callable[[LinearClient], Awaitable[PollStatus]],
    ) -> PollStatus:
        """Run `body` with a client; classify Linear's failures (spec §2.3)
        into the status. Anything else propagates (a programming error)."""
        assert key.key is not None
        client: LinearClient | None = None
        try:
            client = LinearClient(key.key, transport=self.transport)
            st = await body(client)
        except LinearAuthError:
            # M4L final fixes (1): one rejected request is not yet a rejected
            # key. Linear is asked who the key is; only a second rejection
            # pauses everything (until the key file changes or "Poll now").
            if client is not None and not await self._key_rejected(client):
                st = replace(
                    st,
                    last_error=f"{AUTH_REJECTED} once; the key works, so "
                    "Switchboard goes on next poll",
                    backoff_until=iso(now + timedelta(seconds=self.s.poll_seconds)),
                )
            else:
                st = self._paused(st, key)
        except LinearRateLimited as exc:
            until = now + timedelta(seconds=self.s.poll_seconds)
            if exc.reset_at:
                until = max(until, _parse(exc.reset_at))
            st = replace(
                st, last_error="rate limited by Linear", backoff_until=iso(until)
            )
        except LinearRejected as exc:  # malformed or refused: not an outage
            st = replace(
                st,
                last_error=f"Linear refused a query ({exc.code})",
                backoff_until=iso(now + timedelta(seconds=self.s.poll_seconds)),
            )
        except LinearUnavailable as exc:
            n = st.failures + 1
            delay = min(self.s.poll_seconds * 2 ** (n - 1), MAX_BACKOFF_SECONDS)
            st = replace(
                st,
                failures=n,
                last_error=str(exc)[:300],
                backoff_until=iso(now + timedelta(seconds=delay)),
            )
        finally:
            if client is not None:
                b = client.budget
                st = replace(st, rate_remaining=b.remaining, rate_reset_at=b.reset_at)
                await client.aclose()
        if (
            st.rate_remaining is not None
            and st.rate_remaining < LOW_BUDGET
            and st.rate_reset_at
            and not st.backoff_until
        ):
            st = replace(st, backoff_until=st.rate_reset_at)
        return st

    def _paused(self, st: PollStatus, key: auth.KeyRead) -> PollStatus:
        """The status paused for this key file; one notice per pause (a
        "Poll now" on a key already paused posts no second one)."""
        again = st.paused_for(key)
        st = replace(
            st,
            signed_in=False,
            auth_failed_fingerprint=key.fingerprint,
            auth_failed_file=key.file_id,
            last_error=AUTH_REJECTED,
            problem=AUTH_REJECTED,
            fix=LOGIN,
        )
        if not again:
            self._post(
                f"{AUTH_REJECTED}; Switchboard stopped reading Linear. Fix: {LOGIN}"
            )
        return st

    @staticmethod
    async def _key_rejected(client: LinearClient) -> bool:
        """The confirmation (M4L final fixes (1)): True only when a viewer
        query is rejected as unauthenticated too. Any other answer (the key
        works, an outage) does not pause Linear."""
        try:
            await client.viewer()
        except LinearAuthError:
            return True
        except (LinearRateLimited, LinearRejected, LinearUnavailable):
            return False
        return False

    # --- discovery --------------------------------------------------------

    async def _discover(self, client: LinearClient, viewer: Viewer) -> "_Pass":
        """One discovery pass, or the next MAX_PAGES pages of an unfinished
        one (`kv['linear.discover_pass']`: the pass's filter, its page
        cursor, the newest `updatedAt` it saw and when it started).

        Linear's sort direction is not relied on: the pass keeps one filter
        until its last page, and only a finished pass yields a new cursor:
        the newest `updatedAt` seen, but never later than the pass's start,
        so an issue updated while the pass was paging (and perhaps paged
        past) is inside the next pass's 5-minute overlap. The caller writes
        both only after the whole poll succeeded."""
        saved = _Pass.load(self.core.get_kv(PASS_KEY))
        resumed = saved.after is not None
        if resumed:
            p = saved
        else:
            cursor = self.core.get_kv(CURSOR_KEY)
            p = _Pass(
                since=_since(cursor) if cursor else None,
                after=None,
                newest=None,
                started=_wire(self.core.clock()),
            )
        for n in range(MAX_PAGES):
            try:
                page = await client.discover(
                    label=self.s.label,
                    since=p.since,
                    after=p.after,
                    assigned_only=self.take_assigned,  # 041
                )
            except LinearRejected:
                if not (resumed and n == 0):
                    raise
                # A page cursor Linear no longer knows: start the pass over.
                return await self._discover_fresh(client, viewer)
            for node in sorted(page.nodes, key=lambda x: x.updated_at):
                await self._consider(client, viewer, node)
                if p.newest is None or node.updated_at > p.newest:
                    p = replace(p, newest=node.updated_at)
            if not page.has_next:
                return replace(p, after=None, done=True)
            if page.end_cursor is None:
                raise LinearRejected("MALFORMED")  # more pages, no way to them
            p = replace(p, after=page.end_cursor)
        return p  # unfinished: the next poll goes on from `after`

    async def _discover_fresh(self, client: LinearClient, viewer: Viewer) -> "_Pass":
        self.core.set_kv(PASS_KEY, _Pass.EMPTY)
        return await self._discover(client, viewer)

    async def _consider(
        self, client: LinearClient, viewer: Viewer, node: IssueSummary
    ) -> None:
        old = records.get_issue(self.core, node.id)
        with self.core.tx():
            # 041: the filter guarantees the assignee; the label only without
            # take_assigned
            row = records.upsert_issue_tx(
                self.core,
                node,
                assigned_to_me=True,
                labelled=node.has_label(self.s.label),
                now=self.core.now(),
            )
        if row.task_id is not None or node.id in self._seen:
            return  # delivered, or already handled in this poll
        self._seen.add(node.id)
        if (
            old is not None
            and old.intake != "new"
            and old.linear_updated_at == node.updated_at
        ):
            return  # nothing new (the overlap); waiting rows are re-considered
        if node.state_type in CLOSED_TYPES:  # the filter excludes them; be sure
            self._intake(
                row,
                "closed",
                reason=f"{node.identifier} is {node.state_name} in Linear",
            )
            return
        await self._try_admit(client, viewer, row, node, auto=True)

    async def _reconsider(self, client: LinearClient, viewer: Viewer) -> None:
        """Rows waiting for something that may have changed (config, a slot,
        a crash before the decision), oldest first (spec §2.2, §5.2)."""
        # M4L final fixes (2): waiting_slot rows first on their own limit;
        # only rows that can auto-admit (filtered in SQL: no task, assigned
        # and labelled; an unlabelled manual pick never auto-admits).
        for row in records.reconsider_rows(
            self.core,
            limit=RECONSIDER_LIMIT,
            need_label=not self.take_assigned,  # 041
        ):
            if row.issue_id in self._seen:
                continue
            self._seen.add(row.issue_id)
            await self._try_admit(
                client, viewer, row, records.row_summary(row), auto=True
            )

    # --- admission ----------------------------------------------------------

    def _adopt(self, issue_id: str) -> str | None:
        """Link the task an earlier admission of this issue created (a crash
        between M4's transaction and `link_task_tx`); its task id or None."""
        task_id = records.task_for_issue(self.core, issue_id)
        if task_id is None:
            return None
        row = records.get_issue(self.core, issue_id)
        if row is None or row.task_id is not None:
            return task_id
        wf = wrecords.workflow_for_task(self.core, task_id)
        via = self._brief_via(wf.id) if wf is not None else None
        # A draft the poller admitted was meant to start (its start failed or
        # never ran): the poller retries it. A manual draft stays a draft.
        reason = (
            "the start did not finish before a restart; Switchboard retries it"
            if wf is not None and wf.status == "draft" and via == "linear-label"
            else None
        )
        with self.core.tx():
            records.link_task_tx(
                self.core,
                issue_id,
                task_id,
                repo=self.core.get_task(task_id).repo,
                captured=None,
                label_added_by_me=row.label_added_by_me,
                via=via or "linear-label",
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
        client: LinearClient,
        viewer: Viewer,
        row: records.LinearIssueRow | None,
        node: IssueSummary,
        *,
        auto: bool,
        detail: IssueDetail | None = None,
        by: str = "operator",
        via: str = "linear-label",
        start: bool = True,
        message_id: str | None = None,
        repo: str | None = None,  # 041: the operator's wake names the repo
    ) -> intake.Admitted | None:
        """Route, check the slot, fetch, check who asked, admit. `auto`: the
        poller (refusals are recorded and notified, never raised); otherwise
        the operator's own act (Start, manual pick): refusals raise and
        store nothing (M4L final fixes (13), (14): the API returns the
        refusal; a row keeps its state, a picked issue gets a row only once
        it is admitted)."""
        ident = node.identifier
        assert row is not None or not auto  # the poller always has the row
        if (task_id := self._adopt(node.id)) is not None:
            if not auto:
                raise LinearConflict(f"{ident} was already delivered as task {task_id}")
            return None
        # 041: a named repo may have been added earlier in this turn
        # (add_repo writes repos.yaml; this is the same Config object)
        if repo is not None:
            self.config.reload_repos()
        routed = brief.route_named(node, self.config.repos, repo)
        # end 041
        if routed.repo is None:
            return self._unroutable(row, routed, auto)
        if open_count(self.core) >= self.s.max_open:
            why = f"{self.s.max_open} Linear deliveries are open"
            if not auto:
                raise LinearConflict(why)
            self._intake(row, "waiting_slot", repo=routed.repo, reason=why)
            return None
        if detail is None:
            detail = await self._fetch(client, row, ident, routed.repo)
            if detail is None:
                return None
        # The issue as Linear has it now (the stored row may be stale).
        s = detail.summary
        assigned = s.assignee_id == viewer.id
        labelled = s.has_label(self.s.label)

        def upsert() -> records.LinearIssueRow:
            with self.core.tx():
                return records.upsert_issue_tx(
                    self.core,
                    s,
                    assigned_to_me=assigned,
                    labelled=labelled,
                    now=self.core.now(),
                )

        if auto:
            row = upsert()
            if s.state_type in CLOSED_TYPES:
                self._intake(
                    row, "closed", reason=f"{ident} is {s.state_name} in Linear"
                )
                return None
            # 041: unlabelled too with take_assigned
            if not assigned or not (labelled or self.take_assigned):
                return None  # discovery will see it again if it comes back
        routed = brief.route_named(s, self.config.repos, repo)  # 041
        if routed.repo is None:
            return self._unroutable(row, routed, auto)
        mine = brief.label_added_by_me(detail, viewer_id=viewer.id, label=self.s.label)
        if auto and not (
            self.s.auto_start and (mine is True or not self.s.require_own_label)
        ):
            who = _labeller(detail, self.s.label) or "someone else"
            why = (
                "auto_start is off"
                if not self.s.auto_start
                else f"labelled by {who}"
                if mine is False
                else "Switchboard could not tell who added the label"
            )
            self._intake(row, "needs_confirmation", repo=routed.repo, reason=why)
            self._remember_provenance(row.issue_id, mine)
            self._notify_once(
                row,
                "needs_confirmation",
                f"Linear {ident} ({why}) is waiting for you: "
                f"{self.config.settings.base_url}/app/",
            )
            return None
        own = records.own_comment_ids(self.core, node.id)
        captured = brief.capture(
            detail,
            repo=routed.repo,
            viewer=viewer,
            own_ids=own,
            max_comments=self.s.max_comments,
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
                    origin="linear",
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
                raise
            self._intake(
                row, "refused", repo=routed.repo, reason=exc.reason, fix=exc.fix
            )
            self._notify_refused(row, exc.reason, exc.fix)
            return None
        except sqlite3.IntegrityError:  # task_sources: admitted already
            if not auto:
                upsert()
            task_id = self._adopt(node.id)
            if not auto:
                raise LinearConflict(
                    f"{ident} was already delivered as task {task_id}"
                ) from None
            return None
        entry, actor = _label_entry(detail, self.s.label)
        evidence = {
            "label_added_by_me": mine,
            "history_entry": entry,
            "actor": actor,
            "routed": "team" if repo is None else "named",  # 041
        }
        if not auto:
            upsert()
        with self.core.tx():
            records.link_task_tx(
                self.core,
                node.id,
                adm.task.id,
                repo=routed.repo,
                captured=brief.content_parts(
                    detail, own_ids=own, max_comments=self.s.max_comments
                ),
                label_added_by_me=mine,
                via=via,
                evidence=evidence,
                reason=adm.error,
            )
        return adm

    async def _fetch(
        self,
        client: LinearClient,
        row: records.LinearIssueRow,
        ident: str,
        repo: str,
    ) -> IssueDetail | None:
        """The issue's detail for an automatic admission. One issue Linear
        cannot hand over (an answer over the client's cap, a node the parser
        refuses) is refused on its own row; outages still back off the poll."""
        try:
            return await client.issue(row.issue_id)
        except LinearUnavailable as exc:
            if not _too_large(exc):
                raise
            reason = f"Linear's answer for {ident} was larger than Switchboard reads"
            fix = (
                "shorten the issue's description or comments in Linear; "
                "Switchboard tries again every poll"
            )
        except LinearRejected as exc:
            reason = f"Linear refused to send {ident} ({exc.code})"
            fix = "check the issue in Linear; Switchboard tries again every poll"
        self._intake(row, "refused", repo=repo, reason=reason, fix=fix)
        self._notify_refused(row, reason, fix)
        return None

    def _unroutable(
        self, row: records.LinearIssueRow | None, routed: brief.Routed, auto: bool
    ) -> None:
        assert routed.reason is not None and routed.fix is not None
        if not auto:
            raise LinearPickRefused(
                routed.reason, routed.fix, agent_reason=routed.agent_reason
            )
        assert row is not None
        self._intake(row, "unroutable", reason=routed.reason, fix=routed.fix)
        self._notify_once(
            row,
            f"unroutable:{routed.reason}",
            f"Linear {row.identifier} was not started: {routed.reason}. "
            f"Fix: {routed.fix}.",
        )
        return None

    def _notify_refused(
        self, row: records.LinearIssueRow, reason: str, fix: str
    ) -> None:
        self._notify_once(
            row,
            f"refused:{reason}",
            f"Linear {row.identifier} was not started: {reason}. Fix: {fix}.",
        )

    def _remember_provenance(self, issue_id: str, mine: bool | None) -> None:
        with self.core.tx():
            self.core.conn.execute(
                "UPDATE linear_issues SET label_added_by_me = ? WHERE issue_id = ?",
                (None if mine is None else int(mine), issue_id),
            )

    async def _retry_drafts(self) -> None:
        """Starts that failed after the task existed (spec §5.4): retried
        each poll. A draft made on purpose has no reason and is left alone."""
        for row in records.list_issues(self.core, intake=("admitted",)):
            if row.task_id is None or row.reason is None:
                continue
            wf = wrecords.workflow_for_task(self.core, row.task_id)
            if wf is None or wf.status != "draft":
                continue
            via = records.admitted_via(self.core, row.issue_id) or "linear-label"
            try:
                await intake.start_delivery(
                    self.engine, row.task_id, by="operator", via=via
                )
            except intake.AdmissionRefused as exc:
                self._intake(row, "admitted", repo=row.repo, reason=str(exc))
                continue
            self._intake(row, "admitted", repo=row.repo, reason=None)

    # --- change detection ---------------------------------------------------

    async def _refresh_tracked(self, client: LinearClient, viewer: Viewer) -> None:
        rows = records.tracked_issues(self.core)
        if not rows:
            return
        details = await self._tracked(client, [r.issue_id for r in rows])
        for row in rows:
            if row.issue_id in details:
                d = details[row.issue_id]
                if d is not None:
                    self._refreshed(row, d, viewer)
            else:
                with self.core.tx():
                    records.mark_detached_tx(
                        self.core, row.issue_id, "no longer visible to the API key"
                    )

    # M4L final fixes (15)
    async def _refresh_waiting(self, client: LinearClient, viewer: Viewer) -> None:
        """Rows waiting for the operator (`needs_confirmation`, `unroutable`)
        re-read with the tracked query (up to 50 a poll, least recently
        refreshed first). One closed, unlabelled, unassigned or no longer
        visible in Linear leaves Needs you: intake `closed` with the reason
        (rows are never deleted; discovery brings it back if it returns)."""
        rows = records.waiting_operator_rows(self.core, limit=MAX_TRACKED)
        if not rows:
            return
        details = await self._tracked(client, [r.issue_id for r in rows])
        for row in rows:
            if row.issue_id not in details:
                self._intake(row, "closed", reason="no longer visible to the API key")
                continue
            d = details[row.issue_id]
            if d is None:
                continue  # too large to check this time (named in `skipped`)
            s = d.summary
            assigned = s.assignee_id == viewer.id
            labelled = s.has_label(self.s.label)
            with self.core.tx():
                row = records.upsert_issue_tx(
                    self.core,
                    s,
                    assigned_to_me=assigned,
                    labelled=labelled,
                    now=self.core.now(),
                )
            if s.state_type in CLOSED_TYPES:
                why = f"{s.identifier} is {brief._short(s.state_name, 80)} in Linear"
            elif not labelled and not self.take_assigned:  # 041
                why = f"the `{self.s.label}` label was removed"
            elif not assigned:
                why = "unassigned in Linear"
            else:
                continue
            self._intake(row, "closed", reason=why)

    # end M4L final fixes (15)

    async def _tracked(
        self, client: LinearClient, ids: list[str]
    ) -> dict[str, IssueDetail | None]:
        """id -> detail; None for an issue whose own answer is too large
        (skipped, named in the status). A batch too large is split."""
        try:
            return {d.summary.id: d for d in await client.tracked(ids)}
        except LinearUnavailable as exc:
            if not _too_large(exc):
                raise
        except LinearRejected as exc:
            # M4L final fixes (1): one issue the key may not read must not
            # stop the others' change detection: split down to it.
            if exc.code != "FORBIDDEN":
                raise
        if len(ids) > 1:
            half = len(ids) // 2
            return {
                **await self._tracked(client, ids[:half]),
                **await self._tracked(client, ids[half:]),
            }
        try:
            d = await client.issue(ids[0])
            return {d.summary.id: d}
        except LinearUnavailable as exc:
            if not _too_large(exc):
                raise
        except LinearRejected:
            return {}  # not visible any more
        row = records.get_issue(self.core, ids[0])
        name = row.identifier if row else ids[0]
        self._skipped.append(f"{name}: Linear's answer was too large to check")
        return {ids[0]: None}

    def _refreshed(
        self, row: records.LinearIssueRow, d: IssueDetail, viewer: Viewer
    ) -> None:
        s = d.summary
        assigned = s.assignee_id == viewer.id
        labelled = s.has_label(self.s.label)
        parts = brief.content_parts(
            d,
            own_ids=records.own_comment_ids(self.core, row.issue_id),
            max_comments=self.s.max_comments,
        )
        # M4L Task 13 fix: "unassigned" / "label removed" mean the issue LOST
        # what it had (spec §4.5). A manual pick (U18) never needed either,
        # so it is detached only after it gained one and lost it again; a
        # reason already shown stays while it still holds.
        unassigned = "unassigned in Linear"
        unlabelled = f"the `{self.s.label}` label was removed"
        if s.state_type in CLOSED_TYPES:
            detached: str | None = (
                f"moved to {brief._short(s.state_name, 80)} in Linear"
            )
        elif not assigned and (row.assigned_to_me or row.detached == unassigned):
            detached = unassigned
        elif not labelled and (row.labelled or row.detached == unlabelled):
            detached = unlabelled
        else:
            detached = None
        # end M4L Task 13 fix
        with self.core.tx():
            records.upsert_issue_tx(
                self.core,
                s,
                assigned_to_me=assigned,
                labelled=labelled,
                now=self.core.now(),
            )
            if row.captured is None:
                records.set_captured_tx(self.core, row.issue_id, parts)
            elif (
                parts["sha256"] != row.captured.get("sha256")
                and parts["sha256"] != row.content_sha256
            ):
                records.mark_changed_tx(
                    self.core,
                    row.issue_id,
                    content_sha256=parts["sha256"],
                    changes=brief.diff_parts(row.captured, parts),
                )
            records.mark_detached_tx(self.core, row.issue_id, detached)

    # --- the operator's acts ------------------------------------------------

    async def start_issue(
        self, issue_id: str, *, by: str = "operator", via: str = "api"
    ) -> intake.Admitted:
        """Start on a `needs_confirmation` row (spec §5.1)."""
        row = records.get_issue(self.core, issue_id)
        if row is None or row.intake != "needs_confirmation":
            state = "unknown" if row is None else row.intake
            raise LinearConflict(
                f"Linear issue {row.identifier if row else issue_id} is not waiting "
                f"for confirmation ({state})"
            )
        return await self._pick(issue_id, start=True, by=by, via=via, parse=False)

    async def deliver(
        self,
        ref: str,
        *,
        start: bool,
        by: str,
        via: str,
        message_id: str | None = None,
        repo: str | None = None,  # 041
    ) -> intake.Admitted:
        """The manual pick (spec §5.3): an identifier, UUID or issue URL of
        the key's workspace. Label and assignee are not required; routing,
        the slot and M4's admission are. 041: `repo` (an alias the
        operator's wake names) replaces the team's routing."""
        return await self._pick(
            ref,
            start=start,
            by=by,
            via=via,
            message_id=message_id,
            parse=True,
            repo=repo,
        )

    async def _pick(
        self,
        ref: str,
        *,
        start: bool,
        by: str,
        via: str,
        parse: bool,
        message_id: str | None = None,
        repo: str | None = None,  # 041
    ) -> intake.Admitted:
        async with self.poll_lock:
            key = auth.read_key(self.config)
            if key.key is None:
                raise LinearPickRefused(
                    key.problem or "Linear is off", key.fix or LOGIN
                )
            if self.status().paused_for(key):
                raise LinearPickRefused(AUTH_REJECTED, LOGIN)
            try:
                client = LinearClient(key.key, transport=self.transport)
            except LinearAuthError:
                raise LinearPickRefused(AUTH_REJECTED, LOGIN) from None
            try:
                return await self._pick_with(
                    client, ref, start, by, via, parse, message_id, repo
                )
            except LinearAuthError:
                # M4L final fixes (19): confirmed like a poll's, and then
                # recorded as a poll records it (the pause, one notice).
                if not await self._key_rejected(client):
                    raise LinearPickRefused(
                        f"{AUTH_REJECTED} once; the key still works", "try again"
                    ) from None
                self._save(self._paused(self.status(), key))
                raise LinearPickRefused(AUTH_REJECTED, LOGIN) from None
            except LinearRateLimited:
                raise LinearPickRefused(
                    "Linear is rate limiting Switchboard", "try again in a minute"
                ) from None
            except LinearUnavailable as exc:
                raise LinearPickRefused(
                    f"Linear did not answer ({str(exc)[:200]})", "try again later"
                ) from None
            except LinearRejected as exc:
                raise LinearPickRefused(
                    f"Linear refused a query ({exc.code})", "try again later"
                ) from None
            finally:
                await client.aclose()

    async def _pick_with(
        self,
        client: LinearClient,
        ref: str,
        start: bool,
        by: str,
        via: str,
        parse: bool,
        message_id: str | None,
        repo: str | None = None,  # 041
    ) -> intake.Admitted:
        viewer = await client.viewer()
        ident = ref
        if parse:
            try:
                ident = brief.parse_issue_ref(ref, org_url_key=viewer.org_url_key)
            except ValueError as exc:
                raise LinearPickRefused(str(exc), PICK_FIX) from None
        try:
            detail = await client.issue(ident)
        except LinearRejected as exc:
            raise LinearPickRefused(
                f"Linear has no issue {ident} this key can read ({exc.code})", PICK_FIX
            ) from None
        s = detail.summary
        # M4L final fixes (13): an existing row is refreshed (Linear's side
        # only); a new issue gets its row once it is admitted.
        row = records.get_issue(self.core, s.id)
        if row is not None:
            with self.core.tx():
                row = records.upsert_issue_tx(
                    self.core,
                    s,
                    assigned_to_me=s.assignee_id == viewer.id,
                    labelled=s.has_label(self.s.label),
                    now=self.core.now(),
                )
        if row is not None and row.task_id is not None:
            raise LinearConflict(
                f"{s.identifier} was already delivered as task {row.task_id}"
            )
        adm = await self._try_admit(
            client,
            viewer,
            row,
            s,
            auto=False,
            detail=detail,
            by=by,
            via=via,
            start=start,
            message_id=message_id,
            repo=repo,  # 041
        )
        assert adm is not None  # not auto: every refusal raised
        return adm

    # --- writes and notices -------------------------------------------------

    def _intake(
        self,
        row: records.LinearIssueRow,
        state: str,
        *,
        repo: str | None = None,
        reason: str | None = None,
        fix: str | None = None,
    ) -> None:
        with self.core.tx():
            records.set_intake_tx(
                self.core, row.issue_id, state, repo=repo, reason=reason, fix=fix
            )

    def _notify_once(self, row: records.LinearIssueRow, key: str, text: str) -> None:
        """One notice per issue and reason (spec §10.5). The mark and the
        message row share a transaction (ruling D1); the id is posted after,
        and a restart re-sends an unposted row (resend_undelivered)."""
        notify = self.notify
        msg: str | None = None
        with self.core.tx():
            new = records.add_notified_tx(self.core, row.issue_id, key)
            if new and notify is not None:
                msg = self.core._record_message_tx("core_to_user", "telegram", text)
                # Pair Task 4: an intake notice comes before any task exists
                attention_store.record_tx(
                    self.core,
                    Event("core.notice", f"linear:{row.issue_id}:{key}", None,
                          self.core.clock()),
                    message_id=msg,
                )  # fmt: skip
                # end Pair Task 4
        if msg is not None and notify is not None:
            self._send(notify, msg)

    def _post(self, text: str) -> None:
        """A notice with no issue row (the key was rejected): one per
        episode, because the pause stops every later attempt."""
        notify = self.notify
        if notify is None:
            return
        with self.core.tx():
            msg = self.core._record_message_tx("core_to_user", "telegram", text)
            # Pair Task 4: the key was rejected: a Core notice, no task
            attention_store.record_tx(
                self.core,
                Event("core.notice", f"msg:{msg}", None, self.core.clock()),
                message_id=msg,
            )
            # end Pair Task 4
        self._send(notify, msg)

    @staticmethod
    def _send(notify: Callable[[str], None], message_id: str) -> None:
        try:
            notify(message_id)
        except Exception:
            log.exception("posting the Linear notice %s failed", message_id)
