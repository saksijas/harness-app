"""INFRA-381 correction af0d84c04ff048cab4582bb2c7da91e9 packet 5.

Replay-through-the-boundary tests for the two typed create-pull-request
outcomes ``github.py`` distinguishes:

* :class:`~hermes_orchestrator.github.PullRequestPublicationMismatch` --
  a STRUCTURALLY COMPLETE 201 response whose parsed identity definitively
  differs from the request (wrong head SHA, head ref, base ref, head
  repository, or base repository). Confirmed wrong; durably refused.
* :class:`~hermes_orchestrator.github.GitHubMalformedPublicationResponse`
  -- a 201 response that cannot even be parsed into a complete identity.
  Outcome unknown, never confirmed-wrong; the publication journal's
  ``'attempted'`` fence is retained (never released), so a lost response
  is reconciled by discovery on the next delivery, never a second blind
  POST.

Packet 4 conflated the two: ``_parse_common_identity`` raised the same
generic ``GitHubError`` for BOTH a foreign (but otherwise complete and
well-formed) base repository and a genuinely malformed payload, and
``create_pull_request`` wrapped every such ``GitHubError`` as
``GitHubMalformedPublicationResponse`` before its own explicit identity
comparison ever ran -- so a complete, proven-wrong-repository response
was durably indistinguishable from an incomplete one. This file proves
the corrected classification survives all the way through the
production ``PullRequestPublisher``/``CodexQueueDelivery`` boundary,
including the durable journal state and the exact-wake terminal
transition ``codex_queue.py`` derives from it.

Every case here drives the REAL ``GitHubClient`` (``github.py``, this
correction's own scope) over a scripted HTTP transport -- never a
hand-rolled ``GitHubPort`` double that bypasses parsing entirely -- so
the actual parser fix is what is under test, not a mock's own
assumptions about it. The publisher/journal/delivery composition below
mirrors ``tests/test_codex_queue.py``'s own ``_publisher_delivery``
production-wiring fixture (that file is a sibling child's, so the
minimum of it is copied here rather than imported or edited) and
``tests/test_pull_request_publication.py``'s ``make_pull_request``/
``FakeGitHubPort`` doubles are deliberately NOT reused for the mismatch/
malformed cases: that file's fake port also bypasses ``github.py``
parsing, which is exactly the code this correction changed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_queue import CodexQueueDelivery, WakeEvent
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    GitHubClient,
    GitHubResponse,
    MergeEffectJournal,
    PullPublicationJournal,
)
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import custody_target_for_pull
from hermes_orchestrator.pull_request_publication import PullRequestPublisher
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

REPOSITORY = "j-paterson/demo"
BRANCH = "feature/eng-9"
BASE_REF = "main"
CANDIDATE_SHA = "1" * 40
BASE_SHA = "2" * 40
PLACEHOLDER_SHA = "9" * 40
PROJECT = "demo"

REQUEST_TITLE = "INFRA-381 candidate"
REQUEST_BODY = "Automated candidate publication."


# --- Minimal scripted GitHub transport (real GitHubClient parsing) --------


class _ScriptedTransport:
    """A minimal scripted GitHub HTTP transport driving the REAL
    ``GitHubClient``/``_parse_common_identity``. Only ``GET``/``POST
    /repos/{repo}/pulls`` are implemented -- the only calls
    ``PullRequestPublisher`` ever makes."""

    def __init__(self, *, repository: str = REPOSITORY) -> None:
        self.repository = repository
        self.pulls: list[dict[str, Any]] = []
        self.create_calls: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.next_pull_number = 9001
        #: A raw 201 payload override for the NEXT create call.
        self.create_response_override: dict[str, Any] | None = None

    def _matching(self, parameters: dict[str, str]) -> list[dict[str, Any]]:
        state = parameters.get("state")
        base = parameters.get("base")
        head = parameters.get("head")
        head_branch = head.split(":", 1)[-1] if head is not None else None
        matched = []
        for candidate in self.pulls:
            if state == "open" and candidate["state"] != "open":
                continue
            if base is not None and candidate["base"]["ref"] != base:
                continue
            if head_branch is not None and candidate["head"]["ref"] != head_branch:
                continue
            matched.append(candidate)
        return matched

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> GitHubResponse:
        parameters = dict(query or {})
        self.requests.append((method, path, parameters))
        repo = self.repository
        if method == "GET" and path == f"/repos/{repo}/pulls":
            return GitHubResponse(200, self._matching(parameters))
        if method == "POST" and path == f"/repos/{repo}/pulls":
            request_body = dict(body or {})
            self.create_calls.append(request_body)
            number = self.next_pull_number
            self.next_pull_number += 1
            if self.create_response_override is not None:
                # A raw, possibly incomplete/wrong-identity payload that
                # models exactly what THIS response carried on the wire
                # -- deliberately NEVER also recorded into ``self.pulls``
                # (unlike the well-formed default below), since it may
                # not even be a parseable pull-request identity, and a
                # LATER list/discover call in the same test must be free
                # to prove GitHub's own listing independently (e.g. a
                # replay reconciling a lost/malformed response via a
                # manually seeded ``add_pull``/``pulls.append`` entry).
                created = self.create_response_override
                self.create_response_override = None
                return GitHubResponse(201, created)
            created = {
                "number": number,
                "state": "open",
                "draft": False,
                "merged": False,
                "mergeable": None,
                "merge_commit_sha": None,
                "head": {
                    "ref": request_body.get("head", ""),
                    "sha": CANDIDATE_SHA,
                    "repo": {"full_name": repo},
                },
                "base": {
                    "ref": request_body.get("base", ""),
                    "repo": {"full_name": repo},
                },
            }
            self.pulls.append(created)
            return GitHubResponse(201, created)
        return GitHubResponse(404, {"message": "not found"})


def deny_custody(_project_key: str, **_: Any) -> None:
    return None


class Clock:
    """A deterministic clock, so a replay test can advance past an
    ``'attempted'`` row's own claim lease (INFRA-381 F2(a): reconciliation
    is only offered once that lease has genuinely expired)."""

    def __init__(self) -> None:
        self._moment = datetime(2026, 8, 28, tzinfo=UTC)

    def now(self) -> datetime:
        return self._moment

    def advance(self, seconds: float) -> None:
        self._moment = self._moment + timedelta(seconds=seconds)


def make_publisher(
    database: Database,
    transport: _ScriptedTransport,
    *,
    now: Callable[[], datetime] | None = None,
) -> PullRequestPublisher:
    github = GitHubClient(transport=transport, journal=MergeEffectJournal(database))
    return PullRequestPublisher(
        github=github,
        journal=PullPublicationJournal(database, now=now),
        custody_resolver=deny_custody,
        harness_opened=every_pull_request_harness_opened,
    )


def ensure(publisher: PullRequestPublisher, *, event: str = "evt-1") -> Any:
    return publisher.ensure(
        PROJECT,
        repository=REPOSITORY,
        head_ref=BRANCH,
        head_sha=CANDIDATE_SHA,
        base_ref=BASE_REF,
        first_event_id=event,
        title=REQUEST_TITLE,
        body=REQUEST_BODY,
    )


@pytest.fixture
def database(tmp_path: Path) -> Database:
    return Database.open(tmp_path / "state.db")


# --- Required test (1): every complete wrong identity field is a ----------
# --- definitive PullRequestPublicationMismatch with a durable refusal -----


def _complete_response(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": 42,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": None,
        "merge_commit_sha": None,
        "head": {
            "sha": CANDIDATE_SHA,
            "ref": BRANCH,
            "repo": {"full_name": REPOSITORY},
        },
        "base": {"ref": BASE_REF, "repo": {"full_name": REPOSITORY}},
    }
    for key, value in overrides.items():
        side, field = key.split(".", 1)
        payload[side] = {**payload[side], field: value}
    return payload


def _open_pull_payload(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": None,
        "merge_commit_sha": None,
        "head": {
            "sha": CANDIDATE_SHA,
            "ref": BRANCH,
            "repo": {"full_name": REPOSITORY},
        },
        "base": {"ref": BASE_REF, "repo": {"full_name": REPOSITORY}},
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"head.sha": "3" * 40},
        {"head.ref": "feature/other"},
        {"base.ref": "develop"},
        {"head.repo": {"full_name": "fork/demo"}},
        {"base.repo": {"full_name": "fork/demo"}},
    ],
    ids=["head_sha", "head_ref", "base_ref", "head_repository", "base_repository"],
)
def test_every_wrong_identity_field_is_a_definitive_mismatch_with_durable_refusal(
    database: Database, overrides: dict[str, Any]
) -> None:
    """Required test (1): table-drive every complete wrong identity
    field, including base repository and head repository, and assert
    ``PullRequestPublicationMismatch`` plus one durable terminal
    refusal.

    Prior packet 4: a foreign ``base.repo`` never reached this
    comparison at all -- ``_parse_common_identity`` raised its own
    generic ``GitHubError`` first, which ``create_pull_request`` wrapped
    as ``GitHubMalformedPublicationResponse`` -- so the journal row
    stayed ``'attempted'`` (retryable-looking) forever instead of
    reaching ``PullPublicationJournal.refuse()``."""

    transport = _ScriptedTransport()
    transport.create_response_override = _complete_response(**overrides)
    publisher = make_publisher(database, transport)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_publication_mismatch"
    assert outcome.pr_number is None
    assert len(transport.create_calls) == 1

    row = PullPublicationJournal(database).get_by_identity(
        PROJECT, REPOSITORY, BRANCH, CANDIDATE_SHA, BASE_REF
    )
    assert row is not None
    assert row.state == "refused"
    assert row.claim_token is None


# --- Required test (2): every structural defect is malformed, with -------
# --- the 'attempted' fence retained ---------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"number": None},
        {"state": "draft"},
        {"draft": None},
        {"head": {"sha": CANDIDATE_SHA, "repo": {"full_name": REPOSITORY}}},
        {"base": {"repo": {"full_name": REPOSITORY}}},
        {
            "head": {
                "sha": "not-a-sha",
                "ref": BRANCH,
                "repo": {"full_name": REPOSITORY},
            }
        },
        {"merged": "yes"},
    ],
    ids=[
        "missing_number",
        "invalid_state",
        "invalid_draft",
        "head_missing_ref",
        "base_missing_repo",
        "invalid_head_sha",
        "invalid_merged_flag",
    ],
)
def test_every_structural_defect_is_malformed_with_the_attempted_fence_retained(
    database: Database, overrides: dict[str, Any]
) -> None:
    """Required test (2): table-drive missing/invalid number, state,
    refs, repositories, SHA, merged flag, and other structural fields
    and assert ``GitHubMalformedPublicationResponse`` with the
    ``'attempted'`` fence retained -- never released back to
    ``'pending'``, exactly like a transport failure, so a second blind
    POST can never happen; only the next delivery's discovery step
    resolves it."""

    payload = _complete_response()
    payload.update(overrides)
    transport = _ScriptedTransport()
    transport.create_response_override = payload
    clock = Clock()
    publisher = make_publisher(database, transport, now=clock.now)

    outcome = ensure(publisher)

    assert outcome.state == "pending"
    assert outcome.reason is not None
    assert len(transport.create_calls) == 1

    row = PullPublicationJournal(database).get_by_identity(
        PROJECT, REPOSITORY, BRANCH, CANDIDATE_SHA, BASE_REF
    )
    assert row is not None
    assert row.state == "attempted"
    assert row.claim_token is not None

    # Reconciled by discovery on the next delivery, never a second POST.
    transport.pulls.append(_open_pull_payload(555))
    clock.advance(301.0)
    replay = ensure(publisher, event="evt-2")
    assert replay.state == "reused"
    assert replay.pr_number == 555
    assert len(transport.create_calls) == 1


# --- Required test (3): replay through the production publisher/queue ----
# --- boundary; terminal wake behavior ONLY for the definitive mismatch ---


class NullRpc:
    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        raise AssertionError("queue delivery must not use the RPC surface")


class FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


class FakeQueueRpc:
    def __init__(self) -> None:
        self.listing: dict[str, Any] = {"items": []}
        self.turns: dict[str, Any] = {"data": []}
        self.items: dict[str, Any] = {"data": []}
        self.started = False
        self.closed = 0
        self.requests: list[tuple[str, dict[str, Any] | None]] = []

    async def start(self) -> None:
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return self.listing
        if method == "thread/turns/list":
            return self.turns
        if method == "thread/items/list":
            return self.items
        return {}

    async def close(self) -> None:
        self.closed += 1


class FakeQueueProcessFactory:
    QUEUED_ITEM_CREATED_AT = "2026-08-28T00:00:05+00:00"

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.rpc: Any = None

    async def __call__(self, *command: str, **kwargs: Any) -> FakeProcess:
        self.calls.append((command, kwargs))
        if self.rpc is not None:
            message = command[command.index("--message") + 1]
            items = self.rpc.listing.setdefault("items", [])
            items.append(
                {
                    "id": f"queued-{len(items)}",
                    "text": message,
                    "createdAt": self.QUEUED_ITEM_CREATED_AT,
                }
            )
        return FakeProcess(0)


def make_merger(database: Database) -> CodexMerger:
    prompt = Path(__file__).parent.parent / "prompts" / "codex-merger.md"
    return CodexMerger(
        rpc=NullRpc(),
        database=database,
        projects={
            PROJECT: ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path(f"/repo/{PROJECT}"),
                integration_branch="main",
                github_repo=REPOSITORY,
            )
        },
        prompt_file=prompt,
        now=lambda: datetime(2026, 8, 28, tzinfo=UTC),
        wake_claim_lease_seconds=300.0,
    )


def stored_channel(database: Database) -> None:
    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (PROJECT, "thr_stored", 1, "ready", stamp, stamp),
        )


def candidate_manifest(event_id: str) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=CANDIDATE_SHA,
        base_sha=BASE_SHA,
        branch=BRANCH,
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


def wake_event(root: Path, event_id: str = "evt-1") -> WakeEvent:
    manifest = candidate_manifest(event_id)
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=CANDIDATE_SHA)
    return wake_event_for(manifest, path)


def make_delivery(
    database: Database,
    manifest_root: Path,
    factory: FakeQueueProcessFactory,
    transport: _ScriptedTransport,
    merger: CodexMerger,
    *,
    now: Callable[[], datetime] | None = None,
) -> CodexQueueDelivery:
    """The REAL publisher/queue-delivery composition
    (``merge_flow.build_merge_flow``'s own wiring), over the scripted
    transport above -- mirrors ``tests/test_codex_queue.py``'s own
    ``_publisher_delivery`` fixture (copied minimally here since that
    file is a sibling child's and is not imported or edited)."""

    github = GitHubClient(transport=transport, journal=MergeEffectJournal(database))
    publisher = PullRequestPublisher(
        github=github,
        journal=PullPublicationJournal(database, now=now),
        custody_resolver=(
            lambda project_key, *, repository, pr_number: custody_target_for_pull(
                database, project_key, repository=repository, pr_number=pr_number
            )
        ),
        harness_opened=every_pull_request_harness_opened,
    )
    factory.rpc = FakeQueueRpc()
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
        publisher=publisher,
        publication_target=lambda project_key: (REPOSITORY, BASE_REF),
    )


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


@pytest.fixture
def factory() -> FakeQueueProcessFactory:
    return FakeQueueProcessFactory()


@pytest.mark.asyncio
async def test_replay_definitive_mismatch_terminalizes_the_wake(
    database: Database, manifest_root: Path, factory: FakeQueueProcessFactory
) -> None:
    """Required test (3), mismatch half: a COMPLETE 201 response naming a
    foreign base repository -- structurally valid, definitively wrong --
    is a ``PullRequestPublicationMismatch`` that durably refuses through
    the real journal AND terminalizes the wake (exact-wake
    ``'publication_refused'``, with exactly one
    ``wake_admission.publication_refused`` event and the claim
    released), exactly like any other permanent, discovery-proven
    refusal. This is the corrected behavior packet 4 could not reach:
    the foreign repository used to be misclassified as
    ``GitHubMalformedPublicationResponse`` (outcome unknown), which
    ``codex_queue.py`` never terminalizes."""

    merger = make_merger(database)
    stored_channel(database)
    transport = _ScriptedTransport()
    transport.create_response_override = _complete_response(
        **{"base.repo": {"full_name": "fork/demo"}}
    )
    delivery = make_delivery(database, manifest_root, factory, transport, merger)
    event = wake_event(manifest_root)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "publication_refused:pull_request_publication_mismatch"
    assert factory.calls == []

    row = database.execute(
        "SELECT state, claim_token, claim_expires_at FROM wake_deliveries "
        "WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row["state"] == "publication_refused"
    assert row["claim_token"] is None
    assert row["claim_expires_at"] is None

    events = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_admission.publication_refused'"
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(str(events[0]["payload_json"]))
    assert payload["event_id"] == "evt-1"
    assert payload["reason"] == "pull_request_publication_mismatch"

    journal_row = PullPublicationJournal(database).get_by_identity(
        PROJECT, REPOSITORY, BRANCH, CANDIDATE_SHA, BASE_REF
    )
    assert journal_row is not None
    assert journal_row.state == "refused"


@pytest.mark.asyncio
async def test_replay_malformed_response_never_terminalizes_the_wake(
    database: Database, manifest_root: Path, factory: FakeQueueProcessFactory
) -> None:
    """Required test (3), malformed half: an INCOMPLETE 201 response
    (invalid head SHA) is a ``GitHubMalformedPublicationResponse`` --
    outcome unknown, never confirmed-wrong -- so the wake must stay
    ordinary, retryable ``'pending'`` (its claim released via
    ``record_wake_attempt_failed``), NEVER the exact-wake terminal
    ``'publication_refused'`` a definitive mismatch reaches, even though
    both exceptions share the same ``GitHubError`` ancestry. The
    publication journal row itself stays ``'attempted'`` (the fence is
    retained), proving this is the SAME distinction required test (2)
    already established, now observed at the queue-delivery boundary."""

    merger = make_merger(database)
    stored_channel(database)
    transport = _ScriptedTransport()
    transport.create_response_override = _complete_response(
        **{"head.sha": "not-a-sha"}
    )
    delivery = make_delivery(database, manifest_root, factory, transport, merger)
    event = wake_event(manifest_root)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason is not None
    assert result.reason.startswith("publication_pending:")
    assert factory.calls == []

    row = database.execute(
        "SELECT state, claim_token, claim_expires_at FROM wake_deliveries "
        "WHERE event_id = 'evt-1'"
    ).fetchone()
    # Retryable, NEVER the exact-wake terminal state: the claim was
    # released back to plain 'pending', not left as a live but
    # unusable claim and not terminalized.
    assert row["state"] == "pending"
    assert row["claim_token"] is None

    events = database.execute(
        "SELECT count(*) AS n FROM events "
        "WHERE event_type = 'wake_admission.publication_refused'"
    ).fetchone()
    assert events["n"] == 0

    journal_row = PullPublicationJournal(database).get_by_identity(
        PROJECT, REPOSITORY, BRANCH, CANDIDATE_SHA, BASE_REF
    )
    assert journal_row is not None
    assert journal_row.state == "attempted"
    assert journal_row.claim_token is not None
