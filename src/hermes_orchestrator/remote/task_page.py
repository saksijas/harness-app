"""The console's task evidence page and its JSON twin (INFRA-354).

Presentation over :func:`hermes_orchestrator.task_evidence.read_task_evidence`
plus the contextual actions the console can already perform.

Entry points: ``GET /dashboard/tasks/{project_key}/{issue_id}`` (HTML, via
:func:`register_task_page_routes`, mounted by
``console.build_console_router``)
and ``GET /api/tasks/{project_key}/{issue_id}/evidence`` (JSON, in
``api.py``). Both are pure reads.

Actions: this module adds NO mutation path. Every offered action is one of
the console's existing ``CONSOLE_ACTIONS`` whose intent the wired executor
serves (``ConfirmationService.available``); its form posts the element's
own target to the existing ``/console/actions/{slug}/prepare`` route, so
the prepare -> typed-phrase confirm -> idempotent execute path, its CSRF,
replay and refusal behavior are unchanged. An operation with no console
executor (worker replacement, system resume) is shown with an explanation
and the exact supported command, never as a button that could only fail
or pretend.

Action outcomes are read back from the confirmation service's own durable
rows (``remote_pending_commands`` + ``remote_command_results``) and, where
the owner records the effect, from that owner (``project_pauses``,
``admitted_issues``, ``checkpoint_requests``), so an interrupted or
repeated action keeps its operation and reads pending, accepted, refused,
expired or observed truthfully.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import resources
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse
from jinja2 import Environment, PackageLoader

from hermes_orchestrator.db import Database
from hermes_orchestrator.remote.policy import RemoteIntent
from hermes_orchestrator.remote.views import _scan_and_redact
from hermes_orchestrator.task_evidence import (
    AttemptEvidence,
    AttentionItem,
    EvidenceItem,
    TaskEvidence,
    read_task_evidence,
)

#: The identifier grammar a task route accepts: the status views' curated
#: alias/slug grammar for the project, and Linear/roadmap-shaped ids for
#: the issue. Anything else is a static 404, never echoed.
PROJECT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ISSUE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

ACTION_HISTORY_LIMIT = 10

#: Result codes the command service returns for an applied mutation.
_ACCEPTED_CODES = frozenset({"accepted", "reprioritized", "ok", "queued"})


@dataclass(frozen=True, slots=True)
class CheckpointOffer:
    """The ``request_checkpoint`` handler's own precondition for one
    project, evaluated by its owner (``serve._checkpoint_offer``): the
    ``(cell_id, session_id)`` it would checkpoint, or the reason it would
    refuse. Exactly one of the two is set."""

    cell: tuple[str, str] | None
    refusal: str | None


@dataclass(frozen=True, slots=True)
class ContextAction:
    """One action on one element: offered (``slug`` + ``target``) or
    explained (``explanation``), never both silently."""

    element: str
    title: str
    slug: str | None
    target: str | None
    explanation: str | None
    command: str | None = None

    @property
    def available(self) -> bool:
        return self.slug is not None and self.target is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "element": self.element,
            "title": self.title,
            "slug": self.slug,
            "target": self.target,
            "available": self.available,
            "explanation": self.explanation,
            "command": self.command,
        }


@dataclass(frozen=True, slots=True)
class ActionRecord:
    """One console action on this task or its project, as the
    confirmation service durably recorded it."""

    confirmation_id: str
    intent: str
    target: str
    prepared_at: str
    state: str
    code: str | None
    status: str
    detail: str
    observed: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.confirmation_id,
            "intent": self.intent,
            "target": self.target,
            "prepared_at": self.prepared_at,
            "state": self.state,
            "code": self.code,
            "status": self.status,
            "detail": self.detail,
            "observed": self.observed,
        }


@dataclass(frozen=True, slots=True)
class TaskPage:
    evidence: TaskEvidence
    records: tuple[ActionRecord, ...]
    checkpoint: CheckpointOffer | None
    #: Whether the retry handler would requeue this task's admission
    #: state (``serve._RETRYABLE_STATES``, injected); ``None`` = unknown.
    retry_applicable: bool | None

    def as_dict(
        self, actions: Mapping[str, tuple[ContextAction, ...]]
    ) -> dict[str, Any]:
        return {
            **self.evidence.as_dict(),
            "actions": {
                element: [action.as_dict() for action in items]
                for element, items in actions.items()
            },
            "action_records": [record.as_dict() for record in self.records],
        }


def _parse(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class DatabaseTaskEvidenceProvider:
    """The production task-page read: the evidence read model plus the
    confirmation service's own action records, both on ``database``.

    ``github_repos`` is the SAME configured ``project -> owner/repo`` map
    the status views prove PR links against; a project outside it is
    unknown here too. ``checkpoint_offer`` and ``retryable`` are the
    existing ``request_checkpoint`` and ``retry`` handlers' own
    preconditions, injected from their owner (``serve``) so this page
    offers an action exactly when its handler would accept it.
    ``self_host`` is the project's configured ``self_host`` flag (``None``
    when configuration is unavailable), which decides whether a merge is
    ever followed by an activation.
    """

    def __init__(
        self,
        database: Database,
        *,
        github_repos: Mapping[str, str],
        checkpoint_offer: Callable[[str], CheckpointOffer] | None = None,
        retryable: Callable[[str], bool] | None = None,
        self_host: Callable[[str], bool | None] | None = None,
        linear_base_url: Callable[[Database, str], str | None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._github_repos = dict(github_repos)
        self._checkpoint_offer = checkpoint_offer
        self._retryable = retryable
        self._self_host = self_host
        self._linear_base_url = linear_base_url
        self._now = now or (lambda: datetime.now(UTC))

    def read(self, project_key: str, issue_id: str) -> TaskPage | None:
        if not PROJECT_KEY_PATTERN.fullmatch(project_key):
            return None
        if not ISSUE_ID_PATTERN.fullmatch(issue_id):
            return None
        if project_key not in self._github_repos:
            return None
        now = self._now()
        evidence = read_task_evidence(
            self._database,
            project_key=project_key,
            issue_id=issue_id,
            github_repo=self._github_repos.get(project_key),
            linear_base_url=self._linear_base_url,
            now=now,
            self_host=(
                None if self._self_host is None else self._self_host(project_key)
            ),
        )
        records = self._records(project_key, issue_id, now)
        offer: CheckpointOffer | None = None
        if self._checkpoint_offer is not None:
            try:
                offer = self._checkpoint_offer(project_key)
            except Exception:
                offer = None
        admitted = evidence.control.admitted_state
        retry_applicable: bool | None = None
        if self._retryable is not None and admitted is not None:
            retry_applicable = bool(self._retryable(admitted))
        return TaskPage(
            evidence=evidence,
            records=records,
            checkpoint=offer,
            retry_applicable=retry_applicable,
        )

    def _records(
        self, project_key: str, issue_id: str, now: datetime
    ) -> tuple[ActionRecord, ...]:
        try:
            rows = self._database.execute(
                "SELECT p.confirmation_id, p.intent, p.target, p.prepared_at, "
                "p.expires_at, p.state, r.code, r.state_json "
                "FROM remote_pending_commands p "
                "LEFT JOIN remote_command_results r "
                "ON r.confirmation_id = p.confirmation_id "
                "WHERE p.target IN (?, ?) "
                "ORDER BY p.prepared_at DESC, p.confirmation_id LIMIT ?",
                (f"project:{project_key}", f"issue:{issue_id}", ACTION_HISTORY_LIMIT),
            ).fetchall()
        except Exception:
            return ()
        return tuple(self._record(row, project_key, issue_id, now) for row in rows)

    def _record(
        self, row: Any, project_key: str, issue_id: str, now: datetime
    ) -> ActionRecord:
        state = str(row["state"])
        code = None if row["code"] is None else str(row["code"])
        try:
            result = json.loads(str(row["state_json"])) if row["state_json"] else {}
        except ValueError:
            result = {}
        result = result if isinstance(result, dict) else {}
        observed: str | None = None
        if code is not None:
            if code in _ACCEPTED_CODES:
                status, detail = "accepted", f"accepted ({code})"
                observed = self._observe(
                    str(row["intent"]), project_key, issue_id, result
                )
                if observed is not None and observed.startswith("observed"):
                    status = "observed"
            else:
                status, detail = "failed", f"refused ({code})"
                reason = result.get("reason")
                if isinstance(reason, str) and reason:
                    detail += f": {reason}"
        elif state == "claimed":
            status = "pending"
            detail = (
                "accepted for execution; outcome unresolved -- the console "
                "will not run it again without proof"
            )
        elif state == "expired" or (
            state == "pending"
            and (expires := _parse(row["expires_at"])) is not None
            and expires <= now
        ):
            status, detail = "expired", "confirmation lapsed; not executed"
        elif state == "pending":
            status = "pending"
            detail = f"awaiting confirmation until {row['expires_at']}"
        else:
            status, detail = "pending", f"recorded as {state}; no result stored"
        return ActionRecord(
            confirmation_id=str(row["confirmation_id"]),
            intent=str(row["intent"]),
            target=str(row["target"]),
            prepared_at=str(row["prepared_at"]),
            state=state,
            code=code,
            status=status,
            detail=detail,
            observed=observed,
        )

    def _observe(
        self,
        intent: str,
        project_key: str,
        issue_id: str,
        result: dict[str, Any],
    ) -> str | None:
        """What the effect's own owner shows NOW, or ``None`` when no owner
        records it. Never inferred from the result code alone."""

        try:
            if intent in ("pause", "resume"):
                paused = (
                    self._database.execute(
                        "SELECT 1 FROM project_pauses WHERE project_key = ?",
                        (project_key,),
                    ).fetchone()
                    is not None
                )
                matches = paused if intent == "pause" else not paused
                word = "paused" if paused else "not paused"
                prefix = "observed" if matches else "not observed now"
                return f"{prefix}: project is {word}"
            if intent == "retry":
                row = self._database.execute(
                    "SELECT state FROM admitted_issues WHERE issue_id = ?",
                    (issue_id,),
                ).fetchone()
                if row is None:
                    return None
                return f"observed: issue queue state is {row['state']}"
            if intent == "request_checkpoint":
                request_id = result.get("request_id")
                if not isinstance(request_id, str):
                    return None
                row = self._database.execute(
                    "SELECT state FROM checkpoint_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if row is None:
                    return "not observed now: checkpoint request not found"
                return f"observed: checkpoint request {row['state']}"
        except Exception:
            return None
        return None


# ---------------------------------------------------------------------------
# Contextual actions
# ---------------------------------------------------------------------------


def contextual_actions(
    page: TaskPage, available: Callable[[RemoteIntent], bool]
) -> dict[str, tuple[ContextAction, ...]]:
    """The actions each element supports right now, keyed by element.

    ``available`` is ``ConfirmationService.available``: an intent the
    wired executor cannot serve is explained, never offered.
    """

    evidence = page.evidence
    control = evidence.control
    project = evidence.project_key
    result: dict[str, tuple[ContextAction, ...]] = {}

    def offer(
        element: str, title: str, slug: str, intent: RemoteIntent, target: str
    ) -> ContextAction:
        if not available(intent):
            return ContextAction(
                element,
                title,
                None,
                None,
                "This console has no executor wired for this action.",
            )
        return ContextAction(element, title, slug, target, None)

    # Project element: pause or resume, whichever applies.
    if control.project_paused:
        project_actions = [
            offer("project", "Resume project", "resume", RemoteIntent.RESUME, project)
        ]
    else:
        project_actions = [
            offer("project", "Pause project", "pause", RemoteIntent.PAUSE, project)
        ]
    if not control.execution_allowed:
        project_actions.append(
            ContextAction(
                "project",
                "Turn the system back on",
                None,
                None,
                "The system is off; the console deliberately has no button "
                "for resuming it. An operator runs this on the host.",
                command="hermes-orchestrator system-resume --reason <why>",
            )
        )
    result["project"] = tuple(project_actions)

    # Task element: retry, only where the existing handler would requeue.
    admitted = control.admitted_state
    if not control.execution_allowed:
        retry = ContextAction(
            "task",
            "Retry task",
            None,
            None,
            "The system is off; retry is held until it is turned back on.",
        )
    elif control.project_paused:
        retry = ContextAction(
            "task",
            "Retry task",
            None,
            None,
            "The project is paused; resume the project before retrying.",
        )
    elif admitted is None:
        retry = ContextAction(
            "task",
            "Retry task",
            None,
            None,
            "This task is not admitted to the queue, so there is nothing to retry.",
        )
    elif page.retry_applicable is None:
        retry = ContextAction(
            "task",
            "Retry task",
            None,
            None,
            "Whether retry applies is unknown here: the retry handler's "
            "precondition is not wired to this page.",
        )
    elif not page.retry_applicable:
        retry = ContextAction(
            "task",
            "Retry task",
            None,
            None,
            f"The retry handler does not requeue a task in queue state {admitted}.",
        )
    else:
        retry = offer(
            "task",
            "Retry task",
            "retry",
            RemoteIntent.RETRY,
            evidence.issue_id,
        )
    result["task"] = (retry,)

    # Worker elements: checkpoint where the handler's own precondition
    # holds for THIS worker's exact cell and session; replacement is
    # always explained (no console operation exists -- INFRA-281).
    for attempt in evidence.attempts:
        if not attempt.live:
            continue
        result[f"worker:{attempt.assignment_id}"] = _worker_actions(
            page, attempt, offer
        )
    return result


def _worker_actions(
    page: TaskPage,
    attempt: AttemptEvidence,
    offer: Callable[[str, str, str, RemoteIntent, str], ContextAction],
) -> tuple[ContextAction, ...]:
    element = f"worker:{attempt.assignment_id}"
    control = page.evidence.control
    worker = attempt.worker
    identity = (worker.cell_id, worker.session_id)
    if not control.execution_allowed:
        checkpoint = ContextAction(
            element,
            "Request checkpoint",
            None,
            None,
            "The system is off; no worker should be running to checkpoint.",
        )
    elif control.project_paused:
        checkpoint = ContextAction(
            element,
            "Request checkpoint",
            None,
            None,
            "The project is paused; resume the project before requesting a checkpoint.",
        )
    elif page.checkpoint is None:
        checkpoint = ContextAction(
            element,
            "Request checkpoint",
            None,
            None,
            "Checkpoint eligibility is unavailable here.",
        )
    elif page.checkpoint.cell is None:
        checkpoint = ContextAction(
            element,
            "Request checkpoint",
            None,
            None,
            f"No checkpoint is possible now: {page.checkpoint.refusal}.",
        )
    elif page.checkpoint.cell != identity:
        checkpoint = ContextAction(
            element,
            "Request checkpoint",
            None,
            None,
            "The checkpoint-eligible worker is a different session from "
            "this attempt's worker.",
        )
    else:
        checkpoint = offer(
            element,
            "Request checkpoint",
            "checkpoint",
            RemoteIntent.REQUEST_CHECKPOINT,
            page.evidence.project_key,
        )
    cell = worker.cell_id or "<cell>"
    session = worker.session_id or "<session>"
    replacement = ContextAction(
        element,
        "Replace worker",
        None,
        None,
        "Replacement has no console operation yet (INFRA-281 owns it). The "
        "supported path is the host command below, already filled in for "
        "this worker.",
        command=(
            f"hermes-orchestrator request-rotation --cell {cell} "
            f"--kind session --session {session} && "
            f"hermes-orchestrator rotate-lead --cell {cell}"
        ),
    )
    return (checkpoint, replacement)


# ---------------------------------------------------------------------------
# Screening
# ---------------------------------------------------------------------------


def _noop(_details: dict[str, str]) -> None:
    return None


def _screen(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    return _scan_and_redact(_noop, "task_evidence", field_name, value)


def _screen_item(item: EvidenceItem | None) -> EvidenceItem | None:
    if item is None:
        return None
    return replace(item, detail=_screen(item.detail, "detail"))


def screen_page(page: TaskPage) -> TaskPage:
    """Apply the console's shared last-line vocabulary screen to every
    owner-authored free-text field (titles, reasons, pause reasons);
    identifiers, closed-vocabulary labels and constructed links render as
    they are. Pure: nothing is journaled for a read."""

    evidence = page.evidence
    control = replace(
        evidence.control,
        pause_reason=_screen(evidence.control.pause_reason, "pause_reason"),
        pause_actor=_screen(evidence.control.pause_actor, "pause_actor"),
    )
    attempts = tuple(
        replace(
            attempt,
            claim=_screen_item(attempt.claim),
            branch=_screen_item(attempt.branch),
        )
        for attempt in evidence.attempts
    )
    candidates = tuple(
        replace(
            candidate,
            items=tuple(_screen_item(item) for item in candidate.items),  # type: ignore[misc]
        )
        for candidate in evidence.candidates
    )
    recovery = replace(
        evidence.recovery,
        final_outcome=_screen_item(evidence.recovery.final_outcome),
    )
    attention = tuple(
        AttentionItem(
            kind=item.kind,
            ref=item.ref,
            reason=_screen(item.reason, "attention_reason") or "",
            since=item.since,
            fingerprint=item.fingerprint,
        )
        for item in evidence.attention
    )
    screened = replace(
        evidence,
        title=_screen(evidence.title, "title"),
        admission=_screen_item(evidence.admission),
        attempts=attempts,
        candidates=candidates,
        recovery=recovery,
        attention=attention,
        control=control,
    )
    records = tuple(
        replace(record, detail=_screen(record.detail, "action_detail") or "")
        for record in page.records
    )
    return replace(page, evidence=screened, records=records)


def age_text(seconds: int | None) -> str:
    """A compact human age ("3d 4h", "12m", "40s"); ``None`` reads as
    "none recorded"."""

    if seconds is None:
        return "none recorded"
    if seconds < 60:
        return f"{seconds}s"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


# ---------------------------------------------------------------------------
# HTML route
# ---------------------------------------------------------------------------

_TASK_STYLESHEET = (
    resources.files("hermes_orchestrator.remote")
    .joinpath("static/task-evidence.css")
    .read_bytes()
)
_TASK_SCRIPT = (
    resources.files("hermes_orchestrator.remote")
    .joinpath("static/task-evidence.js")
    .read_bytes()
)

_env = Environment(
    loader=PackageLoader("hermes_orchestrator.remote", "templates"),
    autoescape=True,
)
_env.globals["age_text"] = age_text


def register_task_page_routes(
    router: APIRouter,
    *,
    provider: DatabaseTaskEvidenceProvider,
    authenticate: Callable[[Request], Any],
    status_allowed: Callable[[], bool],
    csrf_for: Callable[[Any], str],
    available: Callable[[RemoteIntent], bool],
    page_error: type[Exception],
    render_error: Callable[[int, str], HTMLResponse],
) -> None:
    """Mount the task page and its two static assets on the console
    router, reusing the console's own authentication (local-or-cookie),
    STATUS authorization, CSRF issuance and error pages."""

    @router.get("/static/task-evidence.css")
    async def task_evidence_stylesheet() -> Response:
        return Response(_TASK_STYLESHEET, media_type="text/css")

    @router.get("/static/task-evidence.js")
    async def task_evidence_script() -> Response:
        return Response(_TASK_SCRIPT, media_type="text/javascript")

    @router.get(
        "/dashboard/tasks/{project_key}/{issue_id}", response_class=HTMLResponse
    )
    async def task_evidence_page(
        request: Request, project_key: str, issue_id: str
    ) -> HTMLResponse:
        try:
            claims = authenticate(request)
            if not status_allowed():
                return render_error(403, "forbidden_intent")
        except page_error as error:
            return render_error(
                int(getattr(error, "status_code", 401)),
                str(getattr(error, "code", "unauthorized")),
            )
        page = provider.read(project_key, issue_id)
        if page is None:
            # Static code only: the requested key never renders.
            return render_error(404, "unknown_task")
        page = screen_page(page)
        actions = contextual_actions(page, available)
        body = _env.get_template("task_evidence.html").render(
            page=page,
            evidence=page.evidence,
            actions=actions,
            csrf=csrf_for(claims),
        )
        return HTMLResponse(body)
