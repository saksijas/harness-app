"""INFRA-354: the console task evidence page, its JSON twin and its
contextual actions, driven in-process through the real operations app.

The provider reads the SAME migrated database the real
``ConfirmationService`` writes; every action is exercised by posting the
page's own rendered form (no typed id) through the existing prepare ->
typed phrase -> confirm routes.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import HermesCommandResult
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.publication_narrative import read_issue_base_url
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    TOKEN_ACCOUNT,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.policy import RemotePolicy
from hermes_orchestrator.remote.serve import _RETRYABLE_STATES, _checkpoint_offer
from hermes_orchestrator.remote.task_page import (
    CheckpointOffer,
    DatabaseTaskEvidenceProvider,
)
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from tests import task_evidence_fixtures as fx
from tests.remote.test_auth import FakeClock, FakeKeychain
from tests.remote.test_console import FakeStatus

CLIENT_ADDRESS = ("198.51.100.7", 4321)  # not loopback: cookie sessions
USER_AGENT = "task-page-tests"
FINGERPRINT = f"{CLIENT_ADDRESS[0]}|{USER_AGENT}"

pytestmark = pytest.mark.asyncio


class Targets:
    def exists(self, kind: str, name: str) -> bool:
        return kind in ("project", "issue")


class PausingExecutor:
    """Stands in for the wired HermesCommandService: ``pause``/``resume``
    run the REAL ``ProjectPauses`` owner, other intents answer with a
    configurable code, and ``crash_next`` dies at the mutation boundary."""

    def __init__(self, database: Database) -> None:
        self.pauses = ProjectPauses(database, events=EventStore(database))
        self.calls: list[dict] = []
        self.crash_next = False
        self.code = "accepted"

    def supports(self, intent: str) -> bool:
        return True

    def execute(self, raw: object) -> HermesCommandResult:
        command = dict(raw)  # type: ignore[arg-type]
        self.calls.append(command)
        if self.crash_next:
            self.crash_next = False
            raise RuntimeError("process died before persistence")
        if command["intent"] == "pause":
            self.pauses.pause(
                command["project_key"], reason=command["reason"], actor="remote"
            )
        elif command["intent"] == "resume":
            self.pauses.resume(command["project_key"], actor="remote")
        elif self.code != "accepted":
            return HermesCommandResult(
                f"corr-{len(self.calls)}", self.code, {"reason": "retry_not_applicable"}
            )
        return HermesCommandResult(f"corr-{len(self.calls)}", "accepted", {})


@dataclass
class Page:
    app: object
    database: Database
    executor: PausingExecutor
    clock: FakeClock
    sessions: SessionService
    checkpoint: dict
    cookie: str = ""

    def client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        # One operator session per test: the page's CSRF token is bound to
        # it, exactly as in a browser.
        if not self.cookie:
            self.cookie = self.sessions.create(FINGERPRINT).value
        client.cookies.set(SESSION_COOKIE_NAME, self.cookie)
        return client


@pytest.fixture
def page(tmp_path: Path):
    database = Database.open(tmp_path / "state.db")
    fx.package(database)
    fx.cell(database)
    clock = FakeClock()
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    executor = PausingExecutor(database)
    # Test knobs for the injected owner predicates.
    checkpoint: dict = {"cell": None, "refusal": "no active worker", "self_host": True}
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=Targets(),
        executor=executor,
        now=clock.now,
    )
    provider = DatabaseTaskEvidenceProvider(
        database,
        github_repos={fx.PROJECT: fx.REPO},
        checkpoint_offer=lambda key: CheckpointOffer(
            checkpoint["cell"], None if checkpoint["cell"] else checkpoint["refusal"]
        ),
        # The retry handler's own state set, never a copy.
        retryable=lambda state: state in {item.value for item in _RETRYABLE_STATES},
        self_host=lambda key: checkpoint["self_host"],
        linear_base_url=read_issue_base_url,
        now=clock.now,
    )
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain, now=clock.now),
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(now=clock.now),
        task_evidence=provider,
    )
    yield Page(
        app=create_operations_app(dependencies),
        database=database,
        executor=executor,
        clock=clock,
        sessions=dependencies.sessions,
        checkpoint=checkpoint,
    )
    database.close()


def _text(body: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body)))


def _forms(body: str) -> dict[str, dict[str, str]]:
    """slug -> hidden inputs of each rendered contextual action form."""

    forms: dict[str, dict[str, str]] = {}
    for match in re.finditer(
        r'<form method="post" action="/console/actions/([a-z-]+)/prepare">(.*?)</form>',
        body,
        re.S,
    ):
        forms[match.group(1)] = dict(
            re.findall(r'name="([a-z_]+)" value="([^"]*)"', match.group(2))
        )
    return forms


async def _get(page: Page, issue_id: str) -> httpx.Response:
    async with page.client() as client:
        return await client.get(f"/dashboard/tasks/{fx.PROJECT}/{issue_id}")


async def _run_action(
    page: Page, slug: str, form: dict[str, str], *, confirm: bool = True
) -> httpx.Response:
    async with page.client() as client:
        prepared = await client.post(f"/console/actions/{slug}/prepare", data=form)
        assert prepared.status_code == 200, prepared.text
        fields = dict(re.findall(r'name="([a-z_]+)" value="([^"]*)"', prepared.text))
        phrase = re.search(r"<strong>([^<]+)</strong>", prepared.text).group(1)
        if not confirm:
            return prepared
        return await client.post(
            f"/console/actions/{slug}/confirm",
            data={
                "csrf": fields["csrf"],
                "confirmation_id": fields["confirmation_id"],
                "idempotency_key": fields["idempotency_key"],
                "confirmation_phrase": phrase,
            },
        )


async def test_page_renders_the_real_trace_with_links(page: Page) -> None:
    trace = fx.full_trace(page.database, "INFRA-7101")

    response = await _get(page, trace.issue_id)

    assert response.status_code == 200
    body = response.text
    text = _text(body)
    assert f'href="https://linear.app/jo-demo/issue/{trace.issue_id}"' in body
    assert f'href="https://github.com/{fx.REPO}/pull/455"' in body
    assert "Merge activated in runtime generation 219" in text
    assert "implementer / claude-code / opus" in text
    assert "Nothing needs attention." in text
    assert 'src="/static/task-evidence.js"' in body
    assert response.headers["content-security-policy"].startswith("default-src 'self'")


async def test_merged_activation_pending_candidate_renders_pending(
    page: Page,
) -> None:
    trace = fx.full_trace(
        page.database, "INFRA-7102", activation="intended", receipt=False
    )

    text = _text((await _get(page, trace.issue_id)).text)

    assert "Merge settlement settled" in text
    assert "Activation pending (intended)" in text
    assert "Activation receipt not recorded" in text
    assert "Final outcome pending" in text
    assert "Stage and owner activation · post-merge activation" in text


async def test_unknown_project_and_malformed_ids_are_static_404s(page: Page) -> None:
    async with page.client() as client:
        unknown = await client.get("/dashboard/tasks/other-project/INFRA-1")
        malformed = await client.get(f"/dashboard/tasks/{fx.PROJECT}/bad%20id%3Cx")
        json_unknown = await client.get("/api/tasks/other-project/INFRA-1/evidence")
    assert unknown.status_code == 404 and "unknown_task" in unknown.text
    assert "other-project" not in unknown.text
    assert malformed.status_code == 404 and "<x" not in malformed.text
    assert json_unknown.status_code == 404
    assert json_unknown.json() == {"code": "unknown_task"}


async def test_page_requires_authentication(page: Page) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(page.app, client=CLIENT_ADDRESS),
        base_url="http://testserver",
    ) as client:
        response = await client.get(f"/dashboard/tasks/{fx.PROJECT}/INFRA-1")
        api = await client.get(f"/api/tasks/{fx.PROJECT}/INFRA-1/evidence")
    assert response.status_code == 401
    assert api.status_code == 401


async def test_retry_is_offered_on_the_task_only_when_the_handler_applies(
    page: Page,
) -> None:
    fx.admit(page.database, "INFRA-7103", state="in_development")
    fx.admit(page.database, "INFRA-7104", state="blocked")

    running = await _get(page, "INFRA-7103")
    blocked = await _get(page, "INFRA-7104")

    assert "retry" not in _forms(running.text)
    assert "does not requeue a task in queue state in_development" in _text(
        running.text
    )
    forms = _forms(blocked.text)
    assert forms["retry"]["target"] == "INFRA-7104"
    assert forms["pause"]["target"] == fx.PROJECT


async def test_pause_then_page_shows_accepted_and_observed_and_offers_resume(
    page: Page,
) -> None:
    fx.admit(page.database, "INFRA-7105", state="blocked")
    form = _forms((await _get(page, "INFRA-7105")).text)["pause"]

    result = await _run_action(page, "pause", form)

    assert result.status_code == 200 and "accepted" in result.text
    after = await _get(page, "INFRA-7105")
    text = _text(after.text)
    forms = _forms(after.text)
    assert "Project paused" in text
    assert "observed pause on project:ao-demo" in text
    assert "observed: project is paused" in text
    # Pause is respected: retry is withheld and explained, resume offered.
    assert "retry" not in forms and "pause" not in forms
    assert forms["resume"]["target"] == fx.PROJECT
    assert "resume the project before retrying" in text
    assert [call["intent"] for call in page.executor.calls] == ["pause"]


async def test_interrupted_action_keeps_its_operation_and_reads_unresolved(
    page: Page,
) -> None:
    fx.admit(page.database, "INFRA-7106", state="blocked")
    form = _forms((await _get(page, "INFRA-7106")).text)["retry"]
    page.executor.crash_next = True

    with pytest.raises(RuntimeError):
        await _run_action(page, "retry", form)

    text = _text((await _get(page, "INFRA-7106")).text)
    assert "pending retry on issue:INFRA-7106" in text
    assert "outcome unresolved" in text
    # Only one operation exists; the page never re-ran or duplicated it.
    rows = page.database.execute(
        "SELECT state FROM remote_pending_commands WHERE target = ?",
        ("issue:INFRA-7106",),
    ).fetchall()
    assert [row["state"] for row in rows] == ["claimed"]
    assert len(page.executor.calls) == 1


async def test_refused_and_expired_actions_read_truthfully(page: Page) -> None:
    fx.admit(page.database, "INFRA-7107", state="blocked")
    form = _forms((await _get(page, "INFRA-7107")).text)["retry"]
    page.executor.code = "rejected"
    await _run_action(page, "retry", form)
    await _run_action(page, "retry", form, confirm=False)
    page.clock.advance(minutes=5)

    text = _text((await _get(page, "INFRA-7107")).text)

    assert "failed retry on issue:INFRA-7107 · refused (rejected)" in text
    assert "expired retry on issue:INFRA-7107 · confirmation lapsed" in text


async def test_system_off_withholds_retry_and_checkpoint_with_explanations(
    page: Page,
) -> None:
    fx.admit(page.database, "INFRA-7108", state="blocked")
    fx.attempt(
        page.database,
        "INFRA-7108",
        assignment_id="asg-7108",
        claim_id="clm-7108",
        lease_id="lse-7108",
    )
    page.checkpoint["cell"] = (fx.CELL, fx.SESSION)
    with page.database.transaction() as connection:
        connection.execute(
            "INSERT INTO system_operating_state (state_id, intent, phase, force, "
            "requested_by, reason, remaining_json, receipt_json, requested_at, "
            "updated_at, version) VALUES (1, 'off', 'off', 0, 'operator', "
            "'night', '[]', '{}', ?, ?, 1)",
            (fx.at(4), fx.at(4)),
        )

    body = (await _get(page, "INFRA-7108")).text
    text = _text(body)
    forms = _forms(body)

    assert "System is off" in text
    assert "retry" not in forms and "checkpoint" not in forms
    assert "hermes-orchestrator system-resume" in text
    assert "retry is held until it is turned back on" in text


async def test_worker_actions_target_the_exact_worker(page: Page) -> None:
    fx.admit(page.database, "INFRA-7109")
    fx.attempt(
        page.database,
        "INFRA-7109",
        assignment_id="asg-7109",
        claim_id="clm-7109",
        lease_id="lse-7109",
    )

    page.checkpoint["cell"] = ("cell-other", "sess-other")
    other = await _get(page, "INFRA-7109")
    page.checkpoint["cell"] = (fx.CELL, fx.SESSION)
    exact = await _get(page, "INFRA-7109")

    assert "checkpoint" not in _forms(other.text)
    assert "different session" in _text(other.text)
    assert _forms(exact.text)["checkpoint"]["target"] == fx.PROJECT
    text = _text(exact.text)
    # Replacement is explained, never offered as a button.
    assert "Replace worker: unavailable" in text
    assert (
        f"request-rotation --cell {fx.CELL} --kind session --session {fx.SESSION}"
        in text
    )


async def test_json_twin_carries_the_same_facts_and_actions(page: Page) -> None:
    trace = fx.full_trace(page.database, "INFRA-7110", activation=None, receipt=False)
    async with page.client() as client:
        response = await client.get(
            f"/api/tasks/{fx.PROJECT}/{trace.issue_id}/evidence"
        )

    assert response.status_code == 200
    body = response.json()
    latest = body["candidates"][0]
    kinds = {item["kind"]: item for item in latest["items"]}
    assert kinds["activation"]["status"] == "pending"
    assert kinds["activation"]["state"] == "none"
    assert body["recovery"]["final_outcome"] is None
    assert body["actions"]["project"][0]["slug"] == "pause"
    assert body["actions"]["task"][0]["available"] is False


async def test_owner_free_text_is_screened(page: Page) -> None:
    trace = fx.full_trace(page.database, "INFRA-7111")
    with page.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET reason = 'leaked bearer abc' WHERE review_id = ?",
            (trace.second_review,),
        )

    body = (await _get(page, trace.issue_id)).text

    assert "leaked bearer" not in body
    assert "[redacted]" in body
    lowered = _text(body).lower()
    for term in FORBIDDEN_VALUE_TERMS:
        assert term not in lowered, term


async def test_paused_project_withholds_checkpoint(page: Page) -> None:
    fx.admit(page.database, "INFRA-7112")
    fx.attempt(
        page.database,
        "INFRA-7112",
        assignment_id="asg-7112",
        claim_id="clm-7112",
        lease_id="lse-7112",
    )
    page.checkpoint["cell"] = (fx.CELL, fx.SESSION)
    fx.insert(
        page.database,
        "project_pauses",
        project_key=fx.PROJECT,
        reason="maintenance",
        actor="operator",
        paused_at=fx.at(2),
    )

    body = (await _get(page, "INFRA-7112")).text

    assert "checkpoint" not in _forms(body)
    assert "resume the project before requesting a checkpoint" in _text(body)


async def test_checkpoint_refusal_reason_comes_from_the_owner(page: Page) -> None:
    fx.admit(page.database, "INFRA-7113")
    fx.attempt(
        page.database,
        "INFRA-7113",
        assignment_id="asg-7113",
        claim_id="clm-7113",
        lease_id="lse-7113",
    )
    page.checkpoint["refusal"] = "another checkpoint request is pending"

    body = (await _get(page, "INFRA-7113")).text

    assert "checkpoint" not in _forms(body)
    assert "another checkpoint request is pending" in _text(body)


def test_checkpoint_offer_mirrors_the_handler_preconditions(tmp_path: Path) -> None:
    """``serve._checkpoint_offer`` over the REAL checkpoint owners: it
    offers exactly the handler's cell, and refuses once another request is
    pending (the handler's ``checkpoint_already_pending``)."""

    from hermes_orchestrator.checkpoints import (
        CheckpointRequests,
        CheckpointSafetyStore,
    )

    database = Database.open(tmp_path / "state.db")
    try:
        fx.cell(database)
        events = EventStore(database)
        safety = CheckpointSafetyStore(database, events)
        requests = CheckpointRequests(database, events)

        assert _checkpoint_offer(database, safety, requests, fx.PROJECT) == (
            CheckpointOffer(None, "that worker has no recorded safe boundary")
        )
        evidence = safety.mark_safe(
            fx.CELL, fx.SESSION, boundary_kind="turn_completed", evidence_id="ev-safe-1"
        )
        assert _checkpoint_offer(
            database, safety, requests, fx.PROJECT
        ) == CheckpointOffer((fx.CELL, fx.SESSION), None)

        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO checkpoint_requests (request_id, cell_id, "
                "session_id, evidence_id, reason, state, requested_at) "
                "VALUES ('ckpt:other', 'cell-other', 'sess-other', 'ev-x', "
                "'r', 'pending', ?)",
                (fx.at(3),),
            )
        assert _checkpoint_offer(database, safety, requests, fx.PROJECT) == (
            CheckpointOffer(None, "another checkpoint request is pending")
        )
        assert requests.request(evidence, reason="r") is None
    finally:
        database.close()


async def test_non_self_host_merge_reads_activation_not_applicable(
    page: Page,
) -> None:
    page.checkpoint["self_host"] = False
    trace = fx.full_trace(page.database, "INFRA-7114", activation=None, receipt=False)

    text = _text((await _get(page, trace.issue_id)).text)

    assert "Activation not applicable (project does not self-host)" in text
    assert "Activation pending" not in text
    assert "Activation receipt not recorded" not in text
    assert "Final outcome Merge settlement settled" in text
