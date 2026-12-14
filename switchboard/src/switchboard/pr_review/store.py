"""Durable state for PR review: requests, runs and the outbox.

Every state change is one immediate transaction. A request moves
``received -> reviewing -> <terminal>``; the worker holds a lease while
reviewing, and a lease that expired (the worker died) puts the request
back to ``received`` until ``max_attempts`` is spent, then ``failed``.
Effects are written in the same transaction as the run that produced them,
so a crash can never leave a posted review without its record or a record
without its pending post.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from switchboard.core.service import Core

TERMINAL_STATES: Final = frozenset(
    {"posted", "dry_run", "duplicate", "blocked", "failed", "refused"}
)

Clock = Callable[[], datetime]

#: ``detail`` of a request folded into a newer one for the same PR.
SUPERSEDED_PREFIX: Final = "superseded by "
#: ``detail`` prefix of a failed request whose PR a newer request is
#: reviewing: its Slack message mirrors the newer request's marks.
RETAKEN_PREFIX: Final = "retaken by "
#: How far back a failed request is still retaken.
RETAKE_WINDOW: Final = timedelta(hours=24)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _stamp(clock: Clock) -> str:
    return clock().astimezone(UTC).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class ReviewRequest:
    request_id: str
    source: str
    slack_channel: str | None
    slack_ts: str | None
    thread_ts: str | None
    requester: str
    requester_name: str | None
    repo: str
    pr_number: int
    profile_id: str | None
    context_paths: tuple[str, ...]
    force: bool
    state: str
    attempts: int
    detail: str | None
    #: ``thread``, ``emoji`` or ``silent``: how the request answers in Slack.
    notify: str = "thread"
    #: ``auto`` (incremental when the PR has an earlier posted review) or
    #: ``full`` (always the whole PR).
    scope: str = "auto"
    #: A ``--dry-run`` request: whoever claims it, it never posts to GitHub.
    dry_run: bool = False

    @classmethod
    def from_row(cls, row: Any) -> ReviewRequest:
        return cls(
            request_id=row["request_id"],
            source=row["source"],
            slack_channel=row["slack_channel"],
            slack_ts=row["slack_ts"],
            thread_ts=row["thread_ts"],
            requester=row["requester"],
            requester_name=row["requester_name"],
            repo=row["repo"],
            pr_number=int(row["pr_number"]),
            profile_id=row["profile_id"],
            context_paths=tuple(json.loads(row["context_json"] or "[]")),
            force=bool(row["force"]),
            state=row["state"],
            attempts=int(row["attempts"]),
            detail=row["detail"],
            notify=row["notify"],
            scope=row["scope"],
            dry_run=bool(row["dry_run"]),
        )

    @property
    def reply_thread(self) -> str | None:
        return self.thread_ts or self.slack_ts


@dataclass(frozen=True)
class Effect:
    effect_id: str
    request_id: str
    run_id: str | None
    operation: str
    attempts: int
    payload: dict[str, Any]
    #: When the effect was last tried (or queued): the backoff of a
    #: retried GitHub post is measured from it.
    updated_at: str | None = None


class LeaseLost(Exception):
    """077 F7: the caller no longer holds the request's lease (it expired
    and another worker took it, or the row is finished): nothing written."""


def _hold_lease(connection: Any, request_id: str, owner: str | None) -> None:
    if owner is None:
        return
    row = connection.execute(
        "SELECT state, lease_owner FROM pr_review_requests WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None or row[0] != "reviewing" or row[1] != owner:
        raise LeaseLost(f"{request_id} is not held by {owner}")


class PrReviewStore:
    def __init__(self, core: Core, *, clock: Clock = utc_now) -> None:
        self.core = core
        self.clock = clock

    # -- requests ----------------------------------------------------------

    def insert_request(
        self,
        *,
        source: str,
        requester: str,
        repo: str,
        pr_number: int,
        requester_name: str | None = None,
        slack_channel: str | None = None,
        slack_ts: str | None = None,
        thread_ts: str | None = None,
        profile_id: str | None = None,
        context_paths: Sequence[str] = (),
        force: bool = False,
        notify: str = "thread",
        scope: str = "auto",
        state: str = "received",
        detail: str | None = None,
        dry_run: bool = False,
        claim: tuple[str, timedelta] | None = None,
    ) -> tuple[str, bool]:
        """``(request_id, inserted)``. A Slack message already recorded for
        this PR returns the existing id and ``False``."""

        now = _stamp(self.clock)
        request_id = new_id("prr")
        attempts, owner, expires = 0, None, None
        if claim is not None:
            state, attempts, owner = "reviewing", 1, claim[0]
            expires = _stamp(lambda: self.clock() + claim[1])
        with self.core.tx() as connection:
            if source == "slack":
                existing = connection.execute(
                    "SELECT request_id FROM pr_review_requests WHERE source = 'slack' "
                    "AND slack_channel = ? AND slack_ts = ? AND repo = ? AND "
                    "pr_number = ?",
                    (slack_channel, slack_ts, repo, pr_number),
                ).fetchone()
                if existing is not None:
                    return str(existing[0]), False
            connection.execute(
                "INSERT INTO pr_review_requests(request_id, source, slack_channel, "
                "slack_ts, thread_ts, requester, requester_name, repo, pr_number, "
                "profile_id, context_json, force, notify, scope, state, attempts, "
                "detail, created_at, updated_at, dry_run, lease_owner, "
                "lease_expires_at) "
                "VALUES (" + ", ".join("?" * 22) + ")",
                (
                    request_id,
                    source,
                    slack_channel,
                    slack_ts,
                    thread_ts,
                    requester,
                    requester_name,
                    repo,
                    pr_number,
                    profile_id,
                    json.dumps(list(context_paths)),
                    1 if force else 0,
                    notify,
                    scope,
                    state,
                    attempts,
                    detail,
                    now,
                    now,
                    1 if dry_run else 0,
                    owner,
                    expires,
                ),
            )
        return request_id, True

    def insert_claimed(
        self, owner: str, lease: timedelta, **fields: Any
    ) -> ReviewRequest:
        """One transaction: a request inserted already ``reviewing``, held by
        ``owner`` for ``lease`` (the CLI's own review: no daemon worker may
        take it)."""

        request_id, _ = self.insert_request(claim=(owner, lease), **fields)
        request = self.request(request_id)
        assert request is not None
        return request

    def abandon_claim(self, request_id: str, owner: str, detail: str) -> bool:
        """End a request ``owner`` still holds (or that went back to
        ``received``) as ``failed``. False when another worker has it."""

        with self.core.tx() as connection:
            cursor = connection.execute(
                "UPDATE pr_review_requests SET state = 'failed', lease_owner = NULL, "
                "lease_expires_at = NULL, detail = ?, updated_at = ? WHERE "
                "request_id = ? AND (state = 'received' OR "
                "(state = 'reviewing' AND lease_owner = ?))",
                (detail, _stamp(self.clock), request_id, owner),
            )
        return cursor.rowcount == 1

    def request(self, request_id: str) -> ReviewRequest | None:
        row = self.core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        return None if row is None else ReviewRequest.from_row(row)

    def slack_message_seen(self, channel: str, ts: str) -> bool:
        return (
            self.core.conn.execute(
                "SELECT 1 FROM pr_review_requests WHERE source = 'slack' "
                "AND slack_channel = ? AND slack_ts = ? LIMIT 1",
                (channel, ts),
            ).fetchone()
            is not None
        )

    def latest_in_thread(self, channel: str, thread_ts: str) -> ReviewRequest | None:
        row = self.core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE source = 'slack' AND "
            "slack_channel = ? "
            "AND (thread_ts = ? OR slack_ts = ?) ORDER BY created_at DESC, rowid DESC "
            "LIMIT 1",
            (channel, thread_ts, thread_ts),
        ).fetchone()
        return None if row is None else ReviewRequest.from_row(row)

    def requeue_expired(self, *, max_attempts: int) -> list[str]:
        """Expired ``reviewing`` leases go back to ``received`` (or to
        ``failed`` once attempts are spent). Returns the failed ids."""

        now = _stamp(self.clock)
        failed: list[str] = []
        with self.core.tx() as connection:
            rows = connection.execute(
                "SELECT request_id, attempts FROM pr_review_requests "
                "WHERE state = 'reviewing' AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < ?",
                (now,),
            ).fetchall()
            for request_id, attempts in rows:
                if int(attempts) >= max_attempts:
                    failed.append(str(request_id))
                    connection.execute(
                        "UPDATE pr_review_requests SET state = 'failed', lease_owner "
                        "= NULL, "
                        "lease_expires_at = NULL, detail = ?, updated_at = ? "
                        "WHERE request_id = ?",
                        ("the review worker stopped responding", now, request_id),
                    )
                else:
                    connection.execute(
                        "UPDATE pr_review_requests SET state = 'received', "
                        "lease_owner = NULL, "
                        "lease_expires_at = NULL, updated_at = ? WHERE request_id = ?",
                        (now, request_id),
                    )
        return failed

    def claim_next(
        self, owner: str, *, lease: timedelta, request_id: str | None = None
    ) -> ReviewRequest | None:
        """Claim a ``received`` request (or exactly ``request_id``).
        A PR with a request already ``reviewing`` is skipped, so concurrent
        workers never review (or post on) the same PR at once.

        PRs are served oldest first, but for the chosen PR the NEWEST
        waiting request is claimed: one review of the PR's current head
        answers every request queued for it. The older ones are folded
        into it (:meth:`superseded_by` lists them for the worker to answer)
        and the claimed request inherits their ``re-review`` and ``full``
        asks and their context paths, so folding never narrows a review. Folding is only
        among requests of the same ``dry_run`` value: a dry run never
        swallows a real request, nor the other way round."""

        now = self.clock()
        stamp = _stamp(lambda: now)
        expires = _stamp(lambda: now + lease)
        with self.core.tx() as connection:
            if request_id is None:
                oldest = connection.execute(
                    "SELECT repo, pr_number, dry_run FROM pr_review_requests AS r "
                    "WHERE "
                    "state = 'received' AND NOT EXISTS (SELECT 1 FROM "
                    "pr_review_requests AS o WHERE o.state = 'reviewing' AND "
                    "o.repo = r.repo AND o.pr_number = r.pr_number) "
                    "ORDER BY created_at, rowid LIMIT 1"
                ).fetchone()
                if oldest is None:
                    return None
                waiting = connection.execute(
                    "SELECT request_id, force, scope, context_json FROM "
                    "pr_review_requests WHERE state = 'received' AND repo = ? AND "
                    "pr_number = ? AND dry_run = ? ORDER BY created_at, rowid",
                    (oldest[0], oldest[1], oldest[2]),
                ).fetchall()
                newest = waiting[-1]
                older = waiting[:-1]
                row = (newest[0],)
                if older:
                    force = any(int(item[1]) for item in waiting)
                    scope = (
                        "full" if any(item[2] == "full" for item in waiting) else "auto"
                    )
                    context: list[str] = []
                    for item in waiting:
                        for path in json.loads(item[3] or "[]"):
                            if path not in context:
                                context.append(path)
                    connection.execute(
                        "UPDATE pr_review_requests SET force = ?, scope = ?, "
                        "context_json = ? WHERE request_id = ?",
                        (1 if force else 0, scope, json.dumps(context[:20]), newest[0]),
                    )
                    for item in older:
                        connection.execute(
                            "UPDATE pr_review_requests SET state = 'duplicate', "
                            "detail = ?, updated_at = ? WHERE request_id = ?",
                            (f"{SUPERSEDED_PREFIX}{newest[0]}", stamp, item[0]),
                        )
            else:
                row = connection.execute(
                    "SELECT request_id FROM pr_review_requests WHERE state = "
                    "'received' "
                    "AND request_id = ?",
                    (request_id,),
                ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE pr_review_requests SET state = 'reviewing', attempts = "
                "attempts + 1, "
                "lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE "
                "request_id = ?",
                (owner, expires, stamp, row[0]),
            )
        return self.request(str(row[0]))

    def renew_lease(self, request_id: str, owner: str, *, lease: timedelta) -> bool:
        """Push a held claim's expiry out by ``lease``. False when ``owner``
        no longer holds ``request_id`` (it was requeued or finished)."""

        now = self.clock()
        with self.core.tx() as connection:
            cursor = connection.execute(
                "UPDATE pr_review_requests SET lease_expires_at = ?, updated_at = ? "
                "WHERE request_id = ? AND state = 'reviewing' AND lease_owner = ?",
                (
                    _stamp(lambda: now + lease),
                    _stamp(lambda: now),
                    request_id,
                    owner,
                ),
            )
        return cursor.rowcount == 1

    def superseded_by(self, request_id: str) -> list[ReviewRequest]:
        """The requests :meth:`claim_next` folded into ``request_id``."""

        rows = self.core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE state = 'duplicate' AND "
            "detail = ? ORDER BY created_at, rowid",
            (f"{SUPERSEDED_PREFIX}{request_id}",),
        ).fetchall()
        return [ReviewRequest.from_row(row) for row in rows]

    def retake_failed(self, request: ReviewRequest) -> list[ReviewRequest]:
        """Point the PR's Slack requests that failed in the last
        :data:`RETAKE_WINDOW` before ``request`` at it (``detail`` becomes
        ``retaken by <id> · <reason>``; the state stays ``failed``), and
        return every request now retaken by it. A request retaken earlier by
        another request moves to this one."""

        now = self.clock()
        since = _stamp(lambda: now - RETAKE_WINDOW)
        mark = f"{RETAKEN_PREFIX}{request.request_id} · "
        with self.core.tx() as connection:
            rows = connection.execute(
                "SELECT f.request_id, f.detail FROM pr_review_requests AS f "
                "JOIN pr_review_requests AS r ON r.request_id = ? "
                "WHERE f.state = 'failed' AND f.source = 'slack' "
                "AND f.slack_ts IS NOT NULL AND f.repo = r.repo "
                "AND f.pr_number = r.pr_number AND f.request_id != r.request_id "
                "AND f.created_at >= ? AND f.created_at <= r.created_at",
                (request.request_id, since),
            ).fetchall()
            for request_id, detail in rows:
                reason = str(detail or "")
                if reason.startswith(RETAKEN_PREFIX):
                    reason = reason.split(" · ", 1)[1] if " · " in reason else ""
                connection.execute(
                    "UPDATE pr_review_requests SET detail = ? WHERE request_id = ?",
                    (mark + reason, request_id),
                )
        return self.retaken_by(request.request_id)

    def retaken_by(self, request_id: str) -> list[ReviewRequest]:
        """The failed requests :meth:`retake_failed` pointed at
        ``request_id``."""

        rows = self.core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE state = 'failed' AND "
            "detail LIKE ? ESCAPE '\\' ORDER BY created_at, rowid",
            (f"{RETAKEN_PREFIX}{request_id} · %".replace("_", "\\_"),),
        ).fetchall()
        return [ReviewRequest.from_row(row) for row in rows]

    def previous_review(
        self, repo: str, pr_number: int, head_sha: str
    ) -> dict[str, Any] | None:
        """The PR's latest posted review of a head other than ``head_sha``
        (the base an incremental re-review starts from), or ``None``."""

        row = self.core.conn.execute(
            "SELECT run_id, head_sha, merge_base, prompts_hash, release_id, "
            "final_status, findings_json, coverage_json, github_review_url, "
            "started_at FROM pr_review_runs WHERE repo = ? AND pr_number = ? "
            "AND outcome = 'posted' AND head_sha != ? "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (repo, pr_number, head_sha),
        ).fetchone()
        return None if row is None else dict(row)

    def latest_posted(
        self, repo: str, pr_number: int, head_sha: str
    ) -> dict[str, Any] | None:
        """The PR's latest posted review of ``head_sha`` by any release, or
        ``None``: what a gate re-check starts from."""

        row = self.core.conn.execute(
            "SELECT run_id, head_sha, merge_base, release_id, final_status, "
            "findings_json, coverage_json, github_review_url, started_at "
            "FROM pr_review_runs WHERE repo = ? AND pr_number = ? "
            "AND outcome = 'posted' AND head_sha = ? "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (repo, pr_number, head_sha),
        ).fetchone()
        return None if row is None else dict(row)

    def release(
        self,
        request_id: str,
        *,
        state: str,
        detail: str | None,
        owner: str | None = None,
        refund_attempt: bool = False,
    ) -> None:
        """Back to ``received`` (a retryable failure) or a terminal state.
        With ``owner``, only while it holds the lease (else LeaseLost).
        ``refund_attempt`` (077 F8): the claim's attempt is given back (a
        review a restart cut off was not the PR's failure)."""

        assert state == "received" or state in TERMINAL_STATES
        refund = ", attempts = MAX(attempts - 1, 0)" if refund_attempt else ""
        with self.core.tx() as connection:
            _hold_lease(connection, request_id, owner)
            connection.execute(
                "UPDATE pr_review_requests SET state = ?, lease_owner = NULL, "
                f"lease_expires_at = NULL, detail = ?, updated_at = ?{refund} "
                "WHERE request_id = ?",
                (state, detail, _stamp(self.clock), request_id),
            )

    def list_requests(
        self, *, state: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM pr_review_requests"
        parameters: tuple[Any, ...] = ()
        if state:
            sql += " WHERE state = ?"
            parameters = (state,)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        return [
            dict(row)
            for row in self.core.conn.execute(sql, (*parameters, limit)).fetchall()
        ]

    def runs_for(self, request_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.core.conn.execute(
                "SELECT * FROM pr_review_runs WHERE request_id = ? ORDER BY "
                "started_at, rowid",
                (request_id,),
            ).fetchall()
        ]

    def posted_run(
        self, repo: str, pr_number: int, head_sha: str, release: str | None
    ) -> Any:
        """The posted run of this head by ``release``, or by any release when
        ``release`` is ``None``."""

        sql = (
            "SELECT run_id, github_review_url FROM pr_review_runs WHERE repo = ? AND "
            "pr_number = ? AND head_sha = ? AND outcome = 'posted'"
        )
        parameters: tuple[Any, ...] = (repo, pr_number, head_sha)
        if release is not None:
            sql += " AND release_id = ?"
            parameters = (*parameters, release)
        return self.core.conn.execute(
            sql + " ORDER BY started_at DESC LIMIT 1", parameters
        ).fetchone()

    # -- runs and effects --------------------------------------------------

    def finish(
        self,
        request_id: str,
        *,
        request_state: str,
        detail: str | None,
        run: dict[str, Any] | None,
        effects: Sequence[tuple[str, dict[str, Any]]],
        owner: str | None = None,
    ) -> str | None:
        """One transaction: the run row (if any), the request's terminal
        state, and every effect it produced. Returns the run id. With
        ``owner`` (a worker's), only while it holds the lease: else
        LeaseLost and nothing is written."""

        now = _stamp(self.clock)
        run_id = run.get("run_id") if run else None
        with self.core.tx() as connection:
            _hold_lease(connection, request_id, owner)
            if run is not None:
                columns = sorted(run)
                connection.execute(
                    f"INSERT INTO pr_review_runs({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _ in columns)})",
                    tuple(run[column] for column in columns),
                )
            connection.execute(
                "UPDATE pr_review_requests SET state = ?, lease_owner = NULL, "
                "lease_expires_at = NULL, detail = ?, updated_at = ? WHERE request_id "
                "= ?",
                (request_state, detail, now, request_id),
            )
            for index, (operation, payload) in enumerate(effects):
                key = run_id or request_id
                connection.execute(
                    "INSERT OR IGNORE INTO pr_review_effects(effect_id, request_id, "
                    "run_id, "
                    "operation, state, attempts, request_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
                    (
                        f"{key}:{index:02d}:{operation}",
                        request_id,
                        run_id,
                        operation,
                        json.dumps(payload, sort_keys=True),
                        now,
                        now,
                    ),
                )
        return run_id

    def enqueue(
        self, request_id: str, key: str, operation: str, payload: dict[str, Any]
    ) -> None:
        now = _stamp(self.clock)
        with self.core.tx() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO pr_review_effects(effect_id, request_id, "
                "run_id, "
                "operation, state, attempts, request_json, created_at, updated_at) "
                "VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, ?)",
                (
                    f"{request_id}:{key}:{operation}",
                    request_id,
                    operation,
                    json.dumps(payload, sort_keys=True),
                    now,
                    now,
                ),
            )

    def pending_effects(
        self, limit: int = 50, *, request_id: str | None = None
    ) -> list[Effect]:
        """Pending effects, oldest first; only ``request_id``'s when given."""

        only = " AND request_id = ?" if request_id is not None else ""
        args = (request_id,) if request_id is not None else ()
        rows = self.core.conn.execute(
            "SELECT effect_id, request_id, run_id, operation, attempts, request_json, "
            f"updated_at FROM pr_review_effects WHERE state = 'pending'{only} "
            "ORDER BY created_at, rowid LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [
            Effect(
                effect_id=row[0],
                request_id=row[1],
                run_id=row[2],
                operation=row[3],
                attempts=int(row[4]),
                payload=json.loads(row[5]),
                updated_at=row[6],
            )
            for row in rows
        ]

    def complete_effect(self, effect_id: str, response: dict[str, Any]) -> None:
        with self.core.tx() as connection:
            connection.execute(
                "UPDATE pr_review_effects SET state = 'completed', attempts = "
                "attempts + 1, "
                "response_json = ?, error = NULL, updated_at = ? WHERE effect_id = ?",
                (json.dumps(response, sort_keys=True), _stamp(self.clock), effect_id),
            )

    def fail_effect(self, effect_id: str, error: str, *, permanent: bool) -> None:
        with self.core.tx() as connection:
            connection.execute(
                "UPDATE pr_review_effects SET state = ?, attempts = attempts + 1, "
                "error = ?, updated_at = ? WHERE effect_id = ?",
                (
                    "failed" if permanent else "pending",
                    error[:500],
                    _stamp(self.clock),
                    effect_id,
                ),
            )

    def record_github_review(self, run_id: str, review_id: int, url: str) -> None:
        with self.core.tx() as connection:
            connection.execute(
                "UPDATE pr_review_runs SET github_review_id = ?, github_review_url = ? "
                "WHERE run_id = ?",
                (review_id, url, run_id),
            )

    def unposted_review(
        self, repo: str, pr_number: int, head_sha: str, release: str
    ) -> str | None:
        """The GitHub post effect of a finished review of this head by this
        release whose post permanently failed, newest first: posting it again
        answers a new request without reviewing again."""

        row = self.core.conn.execute(
            "SELECT e.effect_id FROM pr_review_effects AS e JOIN pr_review_runs AS r "
            "ON r.run_id = e.run_id WHERE e.operation = 'github_review' AND "
            "e.state = 'failed' AND r.outcome = 'failed' AND r.github_review_id IS "
            "NULL AND r.repo = ? AND r.pr_number = ? AND r.head_sha = ? AND "
            "r.release_id = ? AND r.error LIKE 'posting failed:%' "
            "ORDER BY r.started_at DESC, e.rowid DESC LIMIT 1",
            (repo, pr_number, head_sha, release),
        ).fetchone()
        return None if row is None else str(row[0])

    def repost(
        self,
        effect_id: str,
        request: ReviewRequest,
        *,
        detail: str,
        owner: str | None = None,
    ) -> None:
        """Hand a failed GitHub post to ``request``: the effect is pending
        again, owned by ``request`` and answering in its Slack thread, and
        ``request`` is ``posted`` (it fails again if the post does)."""

        now = _stamp(self.clock)
        with self.core.tx() as connection:
            _hold_lease(connection, request.request_id, owner)
            row = connection.execute(
                "SELECT request_json FROM pr_review_effects WHERE effect_id = ?",
                (effect_id,),
            ).fetchone()
            if row is None:
                return
            payload = json.loads(row[0])
            payload["slack"] = (
                {
                    "channel": request.slack_channel,
                    "thread_ts": request.reply_thread,
                    "ts": request.slack_ts,
                }
                if request.source == "slack"
                else None
            )
            connection.execute(
                "UPDATE pr_review_effects SET state = 'pending', attempts = 0, "
                "error = NULL, request_id = ?, request_json = ?, updated_at = ? "
                "WHERE effect_id = ?",
                (
                    request.request_id,
                    json.dumps(payload, sort_keys=True),
                    now,
                    effect_id,
                ),
            )
            connection.execute(
                "UPDATE pr_review_requests SET state = 'posted', lease_owner = NULL, "
                "lease_expires_at = NULL, detail = ?, updated_at = ? "
                "WHERE request_id = ?",
                (detail, now, request.request_id),
            )

    def mark_run_posted(self, run_id: str) -> None:
        """A run whose post failed and was posted later is ``posted`` again."""

        with self.core.tx() as connection:
            connection.execute(
                "UPDATE pr_review_runs SET outcome = 'posted', error = NULL "
                "WHERE run_id = ? AND outcome = 'failed'",
                (run_id,),
            )

    def mark_run_failed(self, run_id: str, error: str) -> None:
        """A run whose post permanently failed is no longer "posted", so it
        never counts as an existing review of that head."""

        with self.core.tx() as connection:
            connection.execute(
                "UPDATE pr_review_runs SET outcome = 'failed', error = ? WHERE run_id "
                "= ?",
                (error[:500], run_id),
            )
