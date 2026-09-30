"""Project list, registration and lifecycle pages (INFRA-353).

A thin HTML layer over :class:`~hermes_orchestrator.project_registry.
ProjectRegistry`, mounted under ``/console/projects`` beside the INFRA-176
console. Plain forms, no script: every mutation form is rendered with a
fresh idempotency key and the CSRF token, and every accepted POST redirects
to the operation's own page, so a reload re-reads that operation and a
re-submitted form replays it instead of creating a second one.

Worker startup is the only external effect. The request commits
``accepted`` first; the effect (``start-lane`` through
:class:`CliLaneStarter`) then runs as a task on this process's event loop
-- the same thread that owns the sqlite connection -- and records the
observed result. An ``accepted`` operation this process is not driving
(the console restarted mid-effect) renders as interrupted with a resume
button that re-drives the same operation; ``start-lane`` adopts a live
cell, so a re-drive never seats a second one.

Mutations require a locally-proven request (INFRA-356): registration probes
host paths and starts host processes, so a relayed session may read these
pages but is refused ``forbidden_intent`` on every POST. Refusals render
only the typed reason code and a static explanation, never caller input or
exception text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import signal
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from hermes_orchestrator.project_registry import (
    ADOPT_INSTRUCTION,
    ProjectOperation,
    ProjectRegistry,
    ProjectRegistryRefused,
    RegistrationRequest,
    StartOutcome,
    pid_alive,
)
from hermes_orchestrator.remote.auth import (
    SESSION_COOKIE_NAME,
    CsrfService,
    RemoteAuthError,
    SessionClaims,
    SessionService,
)
from hermes_orchestrator.remote.console import (
    _TASK_API_CSRF_PATH,
    _error,
    _fingerprint,
    _local_session_claims,
    _PageError,
    _render,
    new_local_session_id,
    request_is_local,
)
from hermes_orchestrator.remote.policy import RemoteIntent, RemotePolicy

_logger = logging.getLogger(__name__)

#: ``start-lane`` statuses that mean a live worker is actually there.
START_SUCCESS_STATUSES = frozenset({"already_running", "seated", "working"})

#: Static, operator-facing text per refusal code. The refusal's own
#: ``detail`` (which can echo caller input) never renders.
REFUSAL_TEXT: dict[str, str] = {
    "invalid_project_key": "Use 1-63 lowercase letters, digits or '-'.",
    "reserved_project_key": "That key is reserved by the console.",
    "invalid_repository": (
        "The repository path must be an absolute path to the root of an "
        "existing git work tree on this host."
    ),
    "invalid_branch": (
        "The integration branch does not exist locally or on origin in that repository."
    ),
    "invalid_linear_project": "The Linear project must be an id or slug.",
    "unknown_profile": "That development profile is not configured.",
    "invalid_issue": "The issue must look like ABC-123.",
    "invalid_idempotency_key": "The form expired; reload the page and retry.",
    "duplicate_project": (
        "A project with this key is already registered. An archived one is "
        "restored from its own page, not added again."
    ),
    "config_mismatch": (
        "This key is declared in projects.yaml with a different repository "
        "or integration branch; connect it with the configured values."
    ),
    "unknown_project": "No such project.",
    "archived": "The project is archived; restore it first.",
    "not_archived": "The project is not archived.",
    "active_work": (
        "The project still has open Harness pull requests or running work "
        "(the archive preview lists each one). Settle or cancel each "
        "admitted issue and let its claims, children and pull requests "
        "finish, then archive it. An idle seat does not block archive."
    ),
    "stale_revision": (
        "The project changed since this page was rendered; reload and review it again."
    ),
    "preview_stale": (
        "The project's active work changed since the preview; review the "
        "updated wind-down effect below."
    ),
    "not_paused": "The project is not paused.",
    "already_paused": "The project is already paused.",
    "not_in_desired_configuration": (
        "The project is registered but not declared in projects.yaml and "
        "roles.yaml, so no worker can start for it. Registration alone "
        "never makes workers startable."
    ),
    "start_in_flight": "A worker start for this project is already running.",
    "idempotency_key_conflict": (
        "This form was already used for a different request; reload the page and retry."
    ),
    "unknown_operation": "No such operation.",
    "forbidden_intent": (
        "Project changes are only accepted from a browser on this host."
    ),
}

_RESERVED_KEYS = frozenset({"new", "operations"})

_KIND_LABELS = {
    "register": "Register project",
    "start_workers": "Start workers",
    "pause": "Pause project",
    "resume": "Resume project",
    "archive": "Archive project",
    "restore": "Restore project",
}

# -- INFRA-560 slice B: JSON twins of the mutation routes above ------------
#
# Same session, same CSRF domain as the dashboard's task-edit JSON API
# (INFRA-352): a token this session already holds from ``GET
# /dashboard/api/csrf`` verifies here too, so the page needs only the one
# CSRF fetch for every ``/dashboard/api/...`` POST. Mutations still require
# a locally-proven request (INFRA-356), exactly like the HTML forms above.
_PROJECT_API_CSRF_PATH = _TASK_API_CSRF_PATH

#: Static, operator-facing text for the JSON refusals that never reach a
#: ``ProjectRegistryRefused`` (auth, CSRF, request-shape) plus the
#: registry's own codes above.
_JSON_REFUSAL_TEXT: dict[str, str] = {
    **REFUSAL_TEXT,
    "unauthorized": "Sign in to make project changes.",
    "csrf_rejected": (
        "This request's CSRF token is missing or invalid; reload and retry."
    ),
    "invalid_request": "The request body is invalid.",
}

#: Explicit status for the codes that are not a plain input problem. Any
#: code not named here is a 400 (malformed or invalid request); a code
#: never asserted by this module falls back the same way.
_JSON_REFUSAL_STATUS: dict[str, int] = {
    "unauthorized": 401,
    "csrf_rejected": 403,
    "forbidden_intent": 403,
    "unknown_project": 404,
    "unknown_operation": 404,
    "duplicate_project": 409,
    "config_mismatch": 409,
    "archived": 409,
    "not_archived": 409,
    "active_work": 409,
    "stale_revision": 409,
    "preview_stale": 409,
    "not_paused": 409,
    "already_paused": 409,
    "not_in_desired_configuration": 409,
    "start_in_flight": 409,
    "idempotency_key_conflict": 409,
}

_REGISTER_REQUIRED = frozenset(
    {"project_key", "repo_path", "integration_branch", "idempotency_key"}
)
_REGISTER_OPTIONAL = frozenset({"linear_project", "profile_alias"})
_REGISTER_KEYS = _REGISTER_REQUIRED | _REGISTER_OPTIONAL
_START_KEYS = frozenset({"issue_id", "idempotency_key"})
_ARCHIVE_KEYS = frozenset({"expected_revision", "preview_digest", "idempotency_key"})
_RESTORE_KEYS = frozenset({"expected_revision", "idempotency_key"})


def _json_refused(code: str, *, operation_id: str | None = None) -> JSONResponse:
    """The typed refusal shape every JSON write route answers with on a
    non-2xx response: zero writes happened (a ``ProjectRegistryRefused``
    guarantees it; an auth/CSRF/shape refusal never reached the registry
    at all). ``code`` is the same key every other ``/dashboard/api`` and
    ``/api`` refusal names its reason with (``console._json_error``), so
    a client reads one field."""

    detail: dict[str, Any] = {}
    if operation_id is not None:
        detail["operation_id"] = operation_id
    return JSONResponse(
        status_code=_JSON_REFUSAL_STATUS.get(code, 400),
        content={
            "code": code,
            "message": _JSON_REFUSAL_TEXT.get(code, "Refused."),
            "detail": detail,
        },
        headers={"Cache-Control": "no-store"},
    )


async def _json_body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _json_str(body: dict[str, Any], name: str, *, required: bool) -> str | None:
    """``None`` means invalid: missing when required, or present but not a
    string. An absent optional field is ``""`` (matching the HTML form's
    same treatment of a blank field)."""

    raw = body.get(name)
    if raw is None:
        return None if required else ""
    return raw if isinstance(raw, str) else None


def _json_revision(body: dict[str, Any]) -> int | None:
    """``expected_revision`` must be a JSON integer (``bool`` is a ``int``
    subclass in Python but never a valid revision here)."""

    value = body.get("expected_revision")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class LaneStarter(Protocol):
    """Runs the existing worker-start path and reports what it saw.

    ``on_spawn`` receives the child's pid as soon as it exists, so the
    operation records who is driving it. ``None`` means the outcome is
    unknown (timeout, crash): the operation stays ``accepted`` and can be
    resumed, never recorded as a guess."""

    async def start(
        self,
        project_key: str,
        issue_id: str | None,
        *,
        on_spawn: Callable[[int], None],
    ) -> StartOutcome | None: ...


def _kill_group(pid: int) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)


class CliLaneStarter:
    """``harness start-lane --project K [--issue I] --json`` in a
    subprocess: the operator's own entry point with the CLI's own
    collaborators, so the console never composes a partial launcher.

    Each child leads its own process group (``start_new_session``), so a
    timeout or the console's shutdown (:meth:`shutdown`, wired to the
    app's shutdown event) terminates the whole start, not just its
    first process."""

    def __init__(
        self,
        argv_prefix: Sequence[str],
        *,
        timeout_seconds: float = 900.0,
    ) -> None:
        self._prefix = tuple(argv_prefix)
        self._timeout = timeout_seconds
        self._children: set[int] = set()

    async def start(
        self,
        project_key: str,
        issue_id: str | None,
        *,
        on_spawn: Callable[[int], None],
    ) -> StartOutcome | None:
        argv = [*self._prefix, "start-lane", "--project", project_key, "--json"]
        if issue_id:
            argv += ["--issue", issue_id]
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            return StartOutcome(observed=False, code="start_unavailable")
        self._children.add(process.pid)
        try:
            on_spawn(process.pid)
            try:
                stdout, _ = await asyncio.wait_for(
                    process.communicate(), timeout=self._timeout
                )
            except TimeoutError:
                _kill_group(process.pid)
                await process.wait()
                return None
        finally:
            self._children.discard(process.pid)
        return parse_start_lane_output(process.returncode or 0, stdout.decode())

    def shutdown(self) -> None:
        """Terminate every still-running start's process group."""

        for pid in list(self._children):
            _kill_group(pid)


def parse_start_lane_output(returncode: int, stdout: str) -> StartOutcome:
    """The LAST JSON object start-lane printed decides the outcome (a
    dead-worker retirement prints one line before the seating result)."""

    payload: dict[str, Any] = {}
    for line in reversed(stdout.strip().splitlines()):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            payload = parsed
            break
    status = str(payload.get("status") or "")
    detail = {
        key: payload[key]
        for key in ("status", "lane", "cell_id", "session_id", "error")
        if key in payload and isinstance(payload[key], str | int)
    }
    if returncode == 0 and status in START_SUCCESS_STATUSES:
        return StartOutcome(observed=True, code=status, detail=detail)
    code = str(payload.get("error") or status or f"exit_{returncode}")
    return StartOutcome(observed=False, code=code[:120], detail=detail)


@dataclass(frozen=True, slots=True)
class _Refusal:
    code: str
    text: str
    operation_id: str | None = None


def _refusal(error: ProjectRegistryRefused) -> _Refusal:
    return _Refusal(
        code=error.reason_code,
        text=REFUSAL_TEXT.get(error.reason_code, "Refused."),
        operation_id=error.operation_id,
    )


def _operation_labels(
    op: ProjectOperation, *, in_flight: bool, detached: bool = False
) -> dict[str, str]:
    kind = _KIND_LABELS.get(op.kind, op.kind)
    if op.state == "observed":
        state = "Effect observed"
        explanation = "The change is durable and recorded with its event."
    elif op.state == "failed":
        state = "Effect failed"
        explanation = (
            "The request was accepted and start-lane ran, but it did not "
            "report a live worker. Its reported code is below."
        )
    elif detached:
        state = "Request accepted — effect not yet observed"
        explanation = (
            f"start-lane (pid {op.driver_pid}) from an earlier console is still "
            "running. It is not re-driven while it is alive; once it exits "
            "this operation can be resumed."
        )
    elif in_flight:
        state = "Request accepted — effect not yet observed"
        explanation = (
            "The start is running now. This page refreshes until its result "
            "is recorded."
        )
    else:
        state = "Request accepted — interrupted"
        explanation = (
            "The request was recorded but its result was never observed "
            "(the console restarted or the start timed out). Resuming "
            "re-drives this same operation; a live worker is adopted, not "
            "duplicated."
        )
    return {"kind": kind, "state": state, "explanation": explanation}


def _facts(op: ProjectOperation) -> list[tuple[str, str]]:
    facts: list[tuple[str, str]] = []
    for name, value in sorted(op.result.items()):
        if isinstance(value, dict):
            for inner, inner_value in sorted(value.items()):
                facts.append((f"{name}.{inner}", _text(inner_value)))
        else:
            facts.append((name, _text(value)))
    return facts


def _text(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return (
            str(len(value))
            if value and isinstance(value[0], dict)
            else (", ".join(str(item) for item in value) or "none")
        )
    return str(value)


def build_project_router(
    *,
    sessions: SessionService,
    csrf: CsrfService,
    policy: RemotePolicy,
    registry: ProjectRegistry,
    starter: LaneStarter,
    bind_host: str,
    known_profiles: Callable[[], Collection[str]] = lambda: (),
    local_session_id: str | None = None,
) -> APIRouter:
    router = APIRouter()
    if local_session_id is None:
        local_session_id = new_local_session_id()
    in_flight: set[str] = set()
    tasks: set[asyncio.Task[None]] = set()

    def _read_claims(request: Request) -> SessionClaims:
        if request_is_local(request, bind_host=bind_host):
            return _local_session_claims(local_session_id)
        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie:
            raise _PageError(401, "unauthorized")
        try:
            claims = sessions.verify(cookie, _fingerprint(request))
        except RemoteAuthError:
            raise _PageError(401, "unauthorized") from None
        if not policy.authorize(RemoteIntent.STATUS).allowed:
            raise _PageError(403, "forbidden_intent")
        return claims

    async def _write_claims(request: Request) -> tuple[SessionClaims, FormData]:
        claims = _read_claims(request)
        form = await request.form()
        presented = str(form.get("csrf") or "")
        if not presented or not csrf.verify(claims.session_id, presented):
            raise _PageError(403, "csrf_rejected")
        if not request_is_local(request, bind_host=bind_host):
            raise _PageError(403, "forbidden_intent")
        return claims, form

    def _write_claims_json(request: Request) -> SessionClaims:
        """The JSON twin of :func:`_write_claims`: the CSRF token travels
        as ``x-csrf-token`` (issued by the dashboard's ``GET
        /dashboard/api/csrf``, which shares this router's local session
        id) instead of a form field; mutations are still refused ``forbidden_intent``
        off this host."""

        claims = _read_claims(request)
        presented = request.headers.get("x-csrf-token", "")
        if not presented or not csrf.verify(
            claims.session_id, presented, path=_PROJECT_API_CSRF_PATH
        ):
            raise _PageError(403, "csrf_rejected")
        if not request_is_local(request, bind_host=bind_host):
            raise _PageError(403, "forbidden_intent")
        return claims

    def _actor(claims: SessionClaims) -> str:
        return (
            "dashboard-local"
            if claims.session_id == local_session_id
            else ("dashboard-remote")
        )

    def _key() -> str:
        return secrets.token_urlsafe(24)

    def _to_operation(op: ProjectOperation) -> RedirectResponse:
        return RedirectResponse(
            f"/console/projects/operations/{op.operation_id}", status_code=303
        )

    async def _register_call(
        values: dict[str, str], *, idempotency_key: str, actor: str
    ) -> ProjectOperation:
        """The registration entry point itself, shared by the HTML form
        and the JSON API: the reserved-key check, then the replay read,
        then (only for a genuinely new request) the off-connection
        validation and the write. Raises ``ProjectRegistryRefused``."""

        if values["project_key"].strip() in _RESERVED_KEYS:
            raise ProjectRegistryRefused("reserved_project_key", "reserved")
        request_value = RegistrationRequest(**values)
        op = registry.register_replay(request_value, idempotency_key=idempotency_key)
        if op is None:
            # The git probes block for up to seconds each: off the event
            # loop, which also owns the sqlite connection (the probe
            # itself never touches the database).
            root = await run_in_threadpool(
                registry.validate_registration, request_value
            )
            op = registry.register(
                request_value,
                idempotency_key=idempotency_key,
                actor=actor,
                validated_root=root,
            )
        return op

    def _start_call(
        project_key: str, *, issue_id: str | None, idempotency_key: str, actor: str
    ) -> ProjectOperation:
        """The start entry point, shared by the HTML form and the JSON
        API: request the start, then drive it immediately if accepted. A
        refusal from ``_drive`` (a detached start from an earlier console
        is still alive) is swallowed here -- the caller still gets back
        the accepted operation; its own page/response shows it as not yet
        observed, exactly as a fresh accept does."""

        op = registry.request_start(
            project_key,
            issue_id=issue_id,
            idempotency_key=idempotency_key,
            actor=actor,
        )
        if op.state == "accepted":
            with suppress(ProjectRegistryRefused):
                _drive(op)
        return op

    def _op_response(
        op: ProjectOperation, project_key: str, *, status_code: int = 200
    ) -> JSONResponse:
        """The write API's one response shape.

        ``operation_id`` and ``observed`` belong to the operation itself
        (a replay of the same idempotency key answers the SAME operation).
        ``revision`` and ``project`` are the project's CURRENT registration
        at response time, not the values the operation produced: archive
        and restore results do not record a resulting revision, so a
        replay after a later write reports the later revision. A client
        that needs the operation's own outcome reads ``observed`` (and the
        project list's operation rows), never ``revision``.
        """

        registration = registry.registration(project_key)
        return JSONResponse(
            status_code=status_code,
            content={
                "operation_id": op.operation_id,
                "revision": 0 if registration is None else registration.revision,
                "observed": op.state == "observed",
                "project": None if registration is None else registration.as_dict(),
            },
            headers={"Cache-Control": "no-store"},
        )

    def _listing(project_key: str):
        return next(
            (
                item
                for item in registry.list_projects()
                if item.project_key == project_key
            ),
            None,
        )

    def _detail(
        claims: SessionClaims,
        project_key: str,
        *,
        refusal: _Refusal | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        item = _listing(project_key)
        if item is None:
            return _error(404, "unknown_project")
        return _render(
            "project_detail.html",
            status_code=status_code,
            item=item,
            operations=registry.operations_for(project_key),
            refusal=refusal,
            csrf=csrf.issue(claims.session_id),
            keys={name: _key() for name in ("start", "pause", "resume", "restore")},
            adopt_instruction=ADOPT_INSTRUCTION,
        )

    def _drive(op: ProjectOperation) -> None:
        """Run the start effect for an ``accepted`` operation, once per
        process; refuses ``start_in_flight`` while a start-lane child this
        operation recorded is still alive (e.g. one a killed console left
        behind)."""

        if op.operation_id in in_flight:
            return
        registry.require_drivable(op)
        in_flight.add(op.operation_id)
        issue = op.result.get("issue")

        async def run() -> None:
            try:
                outcome = await starter.start(
                    op.project_key,
                    str(issue) if issue else None,
                    on_spawn=lambda pid: registry.record_start_driver(
                        op.operation_id, pid
                    ),
                )
                if outcome is not None:
                    registry.record_start_result(op.operation_id, outcome)
            except Exception:  # outcome unknown: stay accepted
                _logger.exception("project start effect did not report")
            finally:
                in_flight.discard(op.operation_id)

        task = asyncio.get_running_loop().create_task(run())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @router.get("/console/projects", response_class=HTMLResponse)
    async def projects_index(request: Request) -> HTMLResponse:
        try:
            _read_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        query = request.query_params.get("q", "")[:200]
        show_archived = request.query_params.get("archived") == "1"
        items = registry.list_projects(query)
        return _render(
            "projects.html",
            query=query,
            show_archived=show_archived,
            active=[item for item in items if not item.archived],
            archived=[item for item in items if item.archived],
        )

    @router.get("/console/projects/new", response_class=HTMLResponse)
    async def register_form(request: Request) -> HTMLResponse:
        try:
            claims = _read_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        values = {
            "project_key": "",
            "repo_path": "",
            "integration_branch": "",
            "linear_project": "",
            "profile_alias": "",
        }
        connect = request.query_params.get("connect", "")
        if connect:
            item = _listing(connect)
            if item is not None and item.configured and item.registration is None:
                values.update(
                    project_key=item.project_key,
                    repo_path=item.repo_path or "",
                    integration_branch=item.integration_branch or "",
                )
        return _render(
            "project_register.html",
            values=values,
            profiles=sorted(known_profiles()),
            refusal=None,
            csrf=csrf.issue(claims.session_id),
            idempotency_key=_key(),
        )

    @router.post("/console/projects/new", response_class=HTMLResponse)
    async def register_submit(request: Request) -> Response:
        try:
            claims, form = await _write_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        values = {
            name: str(form.get(name) or "")
            for name in (
                "project_key",
                "repo_path",
                "integration_branch",
                "linear_project",
                "profile_alias",
            )
        }
        key = str(form.get("idempotency_key") or "")
        try:
            op = await _register_call(values, idempotency_key=key, actor=_actor(claims))
        except ProjectRegistryRefused as error:
            return _render(
                "project_register.html",
                status_code=409,
                values=values,
                profiles=sorted(known_profiles()),
                refusal=_refusal(error),
                csrf=csrf.issue(claims.session_id),
                # Nothing was written, so the key is still unbound: the
                # corrected resubmission of this same form may reuse it.
                idempotency_key=key or _key(),
            )
        return _to_operation(op)

    def _operation_page(
        claims: SessionClaims,
        op: ProjectOperation,
        *,
        refusal: _Refusal | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        running = op.operation_id in in_flight
        detached = (
            op.state == "accepted"
            and not running
            and op.driver_pid is not None
            and pid_alive(op.driver_pid)
        )
        return _render(
            "project_operation.html",
            status_code=status_code,
            op=op,
            labels=_operation_labels(op, in_flight=running, detached=detached),
            facts=_facts(op),
            refusal=refusal,
            refresh=op.state == "accepted" and (running or detached),
            resumable=op.state == "accepted" and not running and not detached,
            retryable=op.kind == "start_workers" and op.state == "failed",
            retry_key=_key(),
            csrf=csrf.issue(claims.session_id),
        )

    @router.get(
        "/console/projects/operations/{operation_id}", response_class=HTMLResponse
    )
    async def operation_page(request: Request, operation_id: str) -> HTMLResponse:
        try:
            claims = _read_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        op = registry.operation(operation_id)
        if op is None:
            return _error(404, "unknown_operation")
        return _operation_page(claims, op)

    @router.post("/console/projects/operations/{operation_id}/resume")
    async def operation_resume(request: Request, operation_id: str) -> Response:
        try:
            claims, _form = await _write_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        op = registry.operation(operation_id)
        if op is None:
            return _error(404, "unknown_operation")
        if op.kind == "start_workers" and op.state == "accepted":
            try:
                _drive(op)
            except ProjectRegistryRefused as error:
                return _operation_page(
                    claims, op, refusal=_refusal(error), status_code=409
                )
        return _to_operation(op)

    @router.get("/console/projects/{project_key}", response_class=HTMLResponse)
    async def project_detail(request: Request, project_key: str) -> HTMLResponse:
        try:
            claims = _read_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        return _detail(claims, project_key)

    @router.post("/console/projects/{project_key}/start")
    async def project_start(request: Request, project_key: str) -> Response:
        try:
            claims, form = await _write_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        try:
            op = _start_call(
                project_key,
                issue_id=str(form.get("issue_id") or "") or None,
                idempotency_key=str(form.get("idempotency_key") or ""),
                actor=_actor(claims),
            )
        except ProjectRegistryRefused as error:
            return _detail(
                claims, project_key, refusal=_refusal(error), status_code=409
            )
        return _to_operation(op)

    def _simple(action: str):
        async def handler(request: Request, project_key: str) -> Response:
            try:
                claims, form = await _write_claims(request)
            except _PageError as error:
                return _error(error.status_code, error.code)
            key = str(form.get("idempotency_key") or "")
            try:
                if action == "pause":
                    op = registry.pause(
                        project_key, idempotency_key=key, actor=_actor(claims)
                    )
                elif action == "resume":
                    op = registry.resume(
                        project_key, idempotency_key=key, actor=_actor(claims)
                    )
                else:
                    op = registry.restore(
                        project_key,
                        expected_revision=_int(form.get("expected_revision")),
                        idempotency_key=key,
                        actor=_actor(claims),
                    )
            except ProjectRegistryRefused as error:
                return _detail(
                    claims, project_key, refusal=_refusal(error), status_code=409
                )
            return _to_operation(op)

        return handler

    for action in ("pause", "resume", "restore"):
        router.add_api_route(
            f"/console/projects/{{project_key}}/{action}",
            _simple(action),
            methods=["POST"],
        )

    @router.get("/console/projects/{project_key}/archive", response_class=HTMLResponse)
    async def archive_preview(request: Request, project_key: str) -> HTMLResponse:
        try:
            claims = _read_claims(request)
            preview = registry.archive_preview(project_key)
        except _PageError as error:
            return _error(error.status_code, error.code)
        except ProjectRegistryRefused:
            return _error(404, "unknown_project")
        return _render(
            "project_archive.html",
            preview=preview,
            refusal=None,
            csrf=csrf.issue(claims.session_id),
            idempotency_key=_key(),
        )

    @router.post("/console/projects/{project_key}/archive")
    async def archive_submit(request: Request, project_key: str) -> Response:
        try:
            claims, form = await _write_claims(request)
        except _PageError as error:
            return _error(error.status_code, error.code)
        try:
            op = registry.archive(
                project_key,
                expected_revision=_int(form.get("expected_revision")),
                preview_digest=str(form.get("preview_digest") or ""),
                idempotency_key=str(form.get("idempotency_key") or ""),
                actor=_actor(claims),
            )
        except ProjectRegistryRefused as error:
            try:
                preview = registry.archive_preview(project_key)
            except ProjectRegistryRefused:
                return _error(404, "unknown_project")
            if error.reason_code == "archived":
                return _detail(
                    claims, project_key, refusal=_refusal(error), status_code=409
                )
            return _render(
                "project_archive.html",
                status_code=409,
                preview=preview,
                refusal=_refusal(error),
                csrf=csrf.issue(claims.session_id),
                idempotency_key=_key(),
            )
        return _to_operation(op)

    # -- INFRA-560 slice B: JSON twins ---------------------------------
    #
    # Same ``ProjectRegistry`` methods as the HTML forms above (register
    # and start share their entry point outright, through
    # ``_register_call``/``_start_call``); CSRF travels as
    # ``x-csrf-token`` instead of a form field (``_write_claims_json``),
    # and every refusal -- auth, CSRF, malformed body, or a typed
    # ``ProjectRegistryRefused`` -- answers ``{code, message, detail}``
    # with a non-2xx status and zero writes, never a rendered page.
    #
    # CSRF token source: the dashboard's ``GET /dashboard/api/csrf``
    # (INFRA-352). ``create_operations_app`` passes both console routers
    # one ``local_session_id``, so a local request's token verifies here;
    # the domain separator reuses the task API's path string.

    @router.post("/dashboard/api/projects")
    async def api_register(request: Request) -> JSONResponse:
        try:
            claims = _write_claims_json(request)
        except _PageError as error:
            return _json_refused(error.code)
        body = await _json_body(request)
        if (
            body is None
            or set(body) - _REGISTER_KEYS
            or not set(body) >= _REGISTER_REQUIRED
        ):
            return _json_refused("invalid_request")
        values: dict[str, str] = {}
        for name in (
            "project_key",
            "repo_path",
            "integration_branch",
            "linear_project",
            "profile_alias",
        ):
            field = _json_str(body, name, required=name in _REGISTER_REQUIRED)
            if field is None:
                return _json_refused("invalid_request")
            values[name] = field
        key = _json_str(body, "idempotency_key", required=True)
        if key is None:
            return _json_refused("invalid_request")
        try:
            op = await _register_call(values, idempotency_key=key, actor=_actor(claims))
        except ProjectRegistryRefused as error:
            return _json_refused(error.reason_code, operation_id=error.operation_id)
        return _op_response(op, op.project_key)

    @router.post("/dashboard/api/projects/{project_key}/start")
    async def api_start(request: Request, project_key: str) -> JSONResponse:
        try:
            claims = _write_claims_json(request)
        except _PageError as error:
            return _json_refused(error.code)
        body = await _json_body(request)
        if body is None or set(body) - _START_KEYS:
            return _json_refused("invalid_request")
        issue_field = _json_str(body, "issue_id", required=False)
        key = _json_str(body, "idempotency_key", required=True)
        if issue_field is None or key is None:
            return _json_refused("invalid_request")
        try:
            op = _start_call(
                project_key,
                issue_id=issue_field or None,
                idempotency_key=key,
                actor=_actor(claims),
            )
        except ProjectRegistryRefused as error:
            return _json_refused(error.reason_code, operation_id=error.operation_id)
        return _op_response(op, project_key)

    @router.post("/dashboard/api/projects/{project_key}/archive")
    async def api_archive(request: Request, project_key: str) -> JSONResponse:
        try:
            claims = _write_claims_json(request)
        except _PageError as error:
            return _json_refused(error.code)
        body = await _json_body(request)
        if body is None or set(body) - _ARCHIVE_KEYS or not set(body) >= _ARCHIVE_KEYS:
            return _json_refused("invalid_request")
        revision = _json_revision(body)
        digest = _json_str(body, "preview_digest", required=True)
        key = _json_str(body, "idempotency_key", required=True)
        if revision is None or digest is None or key is None:
            return _json_refused("invalid_request")
        try:
            op = registry.archive(
                project_key,
                expected_revision=revision,
                preview_digest=digest,
                idempotency_key=key,
                actor=_actor(claims),
            )
        except ProjectRegistryRefused as error:
            return _json_refused(error.reason_code, operation_id=error.operation_id)
        return _op_response(op, project_key)

    @router.post("/dashboard/api/projects/{project_key}/restore")
    async def api_restore(request: Request, project_key: str) -> JSONResponse:
        try:
            claims = _write_claims_json(request)
        except _PageError as error:
            return _json_refused(error.code)
        body = await _json_body(request)
        if body is None or set(body) - _RESTORE_KEYS or not set(body) >= _RESTORE_KEYS:
            return _json_refused("invalid_request")
        revision = _json_revision(body)
        key = _json_str(body, "idempotency_key", required=True)
        if revision is None or key is None:
            return _json_refused("invalid_request")
        try:
            op = registry.restore(
                project_key,
                expected_revision=revision,
                idempotency_key=key,
                actor=_actor(claims),
            )
        except ProjectRegistryRefused as error:
            return _json_refused(error.reason_code, operation_id=error.operation_id)
        return _op_response(op, project_key)

    @router.post("/dashboard/api/projects/operations/{operation_id}/resume")
    async def api_operation_resume(request: Request, operation_id: str) -> JSONResponse:
        try:
            _write_claims_json(request)
        except _PageError as error:
            return _json_refused(error.code)
        op = registry.operation(operation_id)
        if op is None:
            return _json_refused("unknown_operation")
        if op.kind == "start_workers" and op.state == "accepted":
            try:
                _drive(op)
            except ProjectRegistryRefused as error:
                return _json_refused(error.reason_code, operation_id=error.operation_id)
        return _op_response(op, op.project_key)

    shutdown = getattr(starter, "shutdown", None)
    if callable(shutdown):
        router.add_event_handler("shutdown", shutdown)

    # Exposed for tests that must wait for a scheduled start effect.
    router.pending_start_tasks = tasks  # type: ignore[attr-defined]
    return router


def _int(value: object) -> int:
    try:
        return int(str(value))
    except ValueError:
        return -1


def default_starter(
    binary: Path, *, repo_root: Path, state_dir: Path
) -> CliLaneStarter:
    """The production starter: this runtime's own launcher binary."""

    return CliLaneStarter(
        [
            str(binary),
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
        ]
    )
