"""Verify persistent read-only project Codex Merger threads."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import types
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hermes_orchestrator.codex_desktop_ipc import OwnerThreadIdentity
from hermes_orchestrator.codex_merger import (
    MERGER_CONTRACT_VERSION,
    MERGER_GOAL,
    MERGER_MODEL,
    MERGER_PROVIDER,
    MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT,
    SOL_TASK_NAME_PREFIXES,
    AdmissionProof,
    ChannelRecoveryRefused,
    CodexMerger,
    ContractAwareDelivery,
    MergerAuthRequired,
    MergerBindingUnsupported,
    MergerModelMismatch,
    MergerPackageIntegrityLost,
    MergerThreadUncertain,
    StaleChannelError,
    StaleCiRepairClaim,
    WakeDispatch,
    canonical_sol_task_name,
    sol_task_project,
    wake_dispatch_key,
    wake_input_digest,
)
from hermes_orchestrator.codex_ponytail_guard import session_guard_config
from hermes_orchestrator.codex_rpc import (
    CodexRequestFailed,
    CodexTimeout,
    CodexUnavailable,
)
from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.role_bindings import (
    ProjectRoleBindings,
    RoleBindingOverride,
    RoleBindingsConfig,
)
from hermes_orchestrator.role_packages import (
    RolePackageSnapshot,
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.seat_packages import (
    REVIEW_CONTRACT_MARKER,
    REVIEW_CONTRACT_PROMPT_FILE,
    SeatPackageBinder,
)
from hermes_orchestrator.verdicts import CorrectionPacket
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "codex-merger.md"
# INFRA-304: the packaged operative review contract every resolved
# implementer/merger package embeds -- the real shipped asset, so these
# tests exercise the same bytes production resolves.
PACKAGED_REVIEW_CONTRACT = (
    Path(__file__).parent.parent / "prompts" / REVIEW_CONTRACT_PROMPT_FILE
).read_text(encoding="utf-8")


class FakeRpc:
    """Schema-faithful fake for the installed App Server surface.

    Field allowlists, required keys, and enums below are transcribed from the
    installed Codex App Server output of
    ``codex app-server generate-json-schema`` (v2 protocol). Unknown fields
    or enum values raise instead of passing silently.
    """

    _PARAM_KEYS: ClassVar[dict[str, set[str]]] = {
        "account/read": {"refreshToken"},
        "account/rateLimits/read": set(),
        "thread/start": {
            "approvalPolicy",
            "approvalsReviewer",
            "baseInstructions",
            "config",
            "cwd",
            "developerInstructions",
            "ephemeral",
            "model",
            "modelProvider",
            "personality",
            "sandbox",
            "serviceName",
            "serviceTier",
            "sessionStartSource",
            "threadSource",
        },
        "thread/read": {"threadId", "includeTurns"},
        "thread/resume": {
            "threadId",
            "approvalPolicy",
            "approvalsReviewer",
            "baseInstructions",
            "config",
            "cwd",
            "developerInstructions",
            "model",
            "modelProvider",
            "personality",
            "sandbox",
            "serviceTier",
        },
        "thread/name/set": {"threadId", "name"},
        "thread/goal/set": {"threadId", "objective", "status", "tokenBudget"},
        "thread/metadata/update": {"threadId", "gitInfo"},
        "thread/unarchive": {"threadId"},
        "threadSection/list": {"cursor", "limit"},
        "thread/section/move": {"beforeThreadId", "sectionId", "threadId"},
        "turn/interrupt": {"threadId", "turnId"},
        # INFRA-200: used only to deliver the versioned Sol contract text
        # into a thread as a plain message turn (deliver_contract).
        "turn/start": {"threadId", "message"},
        # INFRA-303: transcribed from ThreadListParams/ThreadArchiveParams
        # (codex app-server generate-json-schema, v2 protocol) -- see
        # discover_existing_sol_tasks/archive_task. Only "archived",
        # "cursor", and "limit" are ever actually sent by this module,
        # but the full param allowlist is transcribed for strictness.
        "thread/list": {
            "archived",
            "cursor",
            "cwd",
            "limit",
            "modelProviders",
            "searchTerm",
            "sectionId",
            "sortDirection",
            "sortKey",
            "sourceKinds",
            "useStateDbOnly",
        },
        "thread/archive": {"threadId"},
    }
    _REQUIRED_KEYS: ClassVar[dict[str, set[str]]] = {
        "thread/read": {"threadId"},
        "thread/resume": {"threadId"},
        "thread/name/set": {"threadId", "name"},
        "thread/goal/set": {"threadId"},
        "thread/metadata/update": {"threadId"},
        "thread/unarchive": {"threadId"},
        "thread/section/move": {"sectionId", "threadId"},
        "turn/interrupt": {"threadId", "turnId"},
        "turn/start": {"threadId", "message"},
        "thread/archive": {"threadId"},
    }
    _SANDBOX_MODES = frozenset(
        {"read-only", "workspace-write", "danger-full-access"}
    )
    _APPROVAL_POLICIES = frozenset({"untrusted", "on-request", "never"})
    _GOAL_STATUSES = frozenset(
        {
            "active",
            "paused",
            "blocked",
            "usageLimited",
            "budgetLimited",
            "complete",
        }
    )

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any] | None]] = []
        self._results: dict[str, dict[str, Any]] = {}
        self._sequences: dict[str, list[dict[str, Any]]] = {}
        self._failures: dict[str, BaseException] = {}
        self.on_request: Any = None
        # INFRA-303: seeded pages for thread/list, keyed by the
        # "archived" filter -- index-addressed by cursor (never
        # consumed), so a full discover_existing_sol_tasks sweep can be
        # replayed identically across repeated calls in the same test.
        self._thread_list_pages: dict[bool, list[dict[str, Any]]] = {}
        self.archived_thread_ids: list[str] = []

    def respond(self, method: str, result: dict[str, Any]) -> None:
        self._results[method] = result

    def set_thread_list(
        self, *, archived: bool, pages: list[dict[str, Any]]
    ) -> None:
        """Seed the pages ``thread/list`` returns for this archived
        filter. Each page is the raw ``{"data": [...], "nextCursor":
        ...}`` shape returned verbatim -- callers control exactly what a
        malformed page looks like for the uncertain-path tests.
        """

        self._thread_list_pages[archived] = list(pages)

    def respond_sequence(
        self, method: str, results: list[dict[str, Any]]
    ) -> None:
        self._sequences[method] = list(results)

    def fail(self, method: str, error: BaseException) -> None:
        self._failures[method] = error

    def clear_failures(self) -> None:
        self._failures.clear()

    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    def request_for(self, method: str) -> dict[str, Any]:
        params = next(
            params for name, params in self.requests if name == method
        )
        return {"method": method, "params": params}

    def _validate(self, method: str, params: dict[str, Any] | None) -> None:
        if method not in self._PARAM_KEYS:
            raise CodexRequestFailed(method, -32601)
        supplied = set(params or {})
        if not supplied <= self._PARAM_KEYS[method]:
            raise CodexRequestFailed(method, -32602)
        if not self._REQUIRED_KEYS.get(method, set()) <= supplied:
            raise CodexRequestFailed(method, -32602)
        values = params or {}
        if "sandbox" in values and values["sandbox"] not in self._SANDBOX_MODES:
            raise CodexRequestFailed(method, -32602)
        if (
            "approvalPolicy" in values
            and values["approvalPolicy"] not in self._APPROVAL_POLICIES
        ):
            raise CodexRequestFailed(method, -32602)
        if (
            method == "thread/goal/set"
            and values.get("status") is not None
            and values["status"] not in self._GOAL_STATUSES
        ):
            raise CodexRequestFailed(method, -32602)

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        assert timeout > 0
        self._validate(method, params)
        self.requests.append((method, params))
        if self.on_request is not None:
            await self.on_request(method)
        if method in self._failures:
            raise self._failures[method]
        if self._sequences.get(method):
            return self._sequences[method].pop(0)
        if method in self._results:
            return self._results[method]
        if method == "account/read":
            return {
                "account": {"type": "chatgpt"},
                "requiresOpenaiAuth": False,
            }
        if method == "thread/start":
            return {"thread": {"id": "thr_demo"}}
        if method == "thread/resume":
            return {"thread": {"id": "thr_stored"}}
        if method == "thread/unarchive":
            params = params or {}
            return {"thread": {"id": params.get("threadId")}}
        if method == "threadSection/list":
            return {"data": [{"id": "sec_pinned", "name": "Pinned"}]}
        if method == "thread/archive":
            self.archived_thread_ids.append((params or {}).get("threadId"))
            return {}
        if method == "thread/list":
            archived = bool((params or {}).get("archived", False))
            pages = self._thread_list_pages.get(archived) or [{"data": []}]
            cursor = (params or {}).get("cursor")
            index = int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 0
            if index >= len(pages):
                return {"data": []}
            return pages[index]
        if method == "thread/read":
            # INFRA-303 Sol correction 32d4c11f (C11): a realistic
            # default -- a well-behaved persisted thread reports its OWN
            # model/modelProvider (v2 Thread schema) matching whatever
            # identity was requested of it. Tests exercising a genuine
            # mismatch or an unavailable identity call ``respond``/
            # ``respond_sequence``/``fail`` to override this explicitly.
            # No runtime ``status`` is invented here: an unconfigured read
            # must keep reporting "status unknown" exactly as the bare
            # ``{}`` default did, because ``tests.test_merger_turns``'s
            # production-shaped flow shares this fake and its retry
            # proofs depend on an unknown status never reading as idle.
            thread_id = (params or {}).get("threadId")
            return {
                "thread": {
                    "id": thread_id,
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            }
        return {}


def rate_limit_fixture() -> dict[str, Any]:
    return {
        "rateLimits": {
            "primary": {"usedPercent": 25, "resetsAt": 1767225600},
            "secondary": {"usedPercent": 10},
        }
    }


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def rpc() -> FakeRpc:
    return FakeRpc()


@pytest.fixture
def provider_sessions(database: Database) -> ProviderSessionReceipts:
    return ProviderSessionReceipts(database, EventStore(database))


@pytest.fixture
def merger(database: Database, rpc: FakeRpc) -> CodexMerger:
    return CodexMerger(
        rpc=rpc,
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
    )


def _demo_project(repo_path: str = "/repo/demo") -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path(repo_path),
        integration_branch="main",
        github_repo="j-paterson/demo",
    )


def _prompt_resolver(name: str, *, repo_root: Path, state_dir: Path) -> Path:
    """A minimal stand-in for ``runtime.resolve_prompt_file`` -- no
    activated-runtime pointer, so this always falls back to the plain
    ``repo_root/prompts/<name>`` path, exactly like the real resolver
    does with no activated runtime recorded."""

    return repo_root / "prompts" / name


def _settings_with_merger_override(
    tmp_path: Path, project: ProjectConfig, override: RoleBindingOverride
) -> Settings:
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={"demo": project},
        policy=PolicyConfig(),
        roles=RoleBindingsConfig(
            projects={"demo": ProjectRoleBindings(merger=override)}
        ),
    )


def stored_thread(
    database: Database,
    state: str = "ready",
    thread_id: str = "thr_stored",
    generation: int = 1,
    model: str | None = None,
    provider: str | None = None,
    model_verified_at: str | None = None,
    replacement_reason: str | None = None,
    prior_thread_id: str | None = None,
    configured_at: str | None = None,
) -> None:
    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, model, provider, "
            "model_verified_at, replacement_reason, prior_thread_id, "
            "configured_at, created_at, updated_at"
            ") VALUES ('demo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                thread_id,
                generation,
                state,
                model,
                provider,
                model_verified_at,
                replacement_reason,
                prior_thread_id,
                configured_at,
                stamp,
                stamp,
            ),
        )


@pytest.mark.asyncio
async def test_new_merger_uses_the_writable_workspace_and_persists(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-194 operator scope: the bounded reviewer-fix path needs
    the narrow writable workspace mode — never read-only, and never
    the dangerous unrestricted mode."""

    thread = await merger.ensure_thread("demo")

    assert rpc.methods[0] == "account/read"
    request = rpc.request_for("thread/start")
    assert request["params"] == {
        "model": "gpt-5.6-sol",
        "cwd": "/repo/demo",
        "approvalPolicy": "never",
        "sandbox": "workspace-write",
        "serviceName": "hermes_orchestrator",
        "config": session_guard_config(),
    }
    assert request["params"]["sandbox"] != "danger-full-access"
    assert thread.thread_id == "thr_demo"
    assert thread.project_key == "demo"
    assert rpc.request_for("thread/name/set")["params"]["name"] == "Reviewer: demo"
    assert "thread/metadata/update" not in rpc.methods
    assert rpc.request_for("thread/section/move")["params"] == {
        "sectionId": "sec_pinned",
        "threadId": "thr_demo",
    }
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.integration_branch == "main"
    assert database.scalar(
        "SELECT thread_id FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "thr_demo"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_new_thread_receives_versioned_contract_at_launch(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-200: a brand-new thread receives the full versioned
    forward-implementation-first contract as its own turn at launch, and
    the delivery is durably recorded against the exact (thread_id,
    generation) the channel just went ready under."""

    await merger.ensure_thread("demo")

    turn = rpc.request_for("turn/start")["params"]
    assert turn["threadId"] == "thr_demo"
    assert turn["message"].startswith(
        f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}"
    )
    assert "Reviewer merge lead" in turn["message"]
    # The contract turn is sent AFTER the channel is durably ready, not
    # before -- a launch-time RPC hiccup here must never leave a brand
    # new thread stuck in "configuring".
    assert rpc.methods.index("turn/start") > rpc.methods.index("thread/goal/set")
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == MERGER_CONTRACT_VERSION
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.contract_version == MERGER_CONTRACT_VERSION
    assert channel.generation == 1


@pytest.mark.asyncio
async def test_idle_thread_not_woken_for_contract(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-200: resuming an already-ready thread sends only the durable
    goal, exactly as before -- an idle thread is never woken solely to
    restate the contract, and its (NULL, meaning never-delivered)
    ``contract_version`` is left untouched for a real intake to adopt
    later."""

    stored_thread(database)  # state="ready"; contract_version stays NULL

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_stored"
    assert rpc.methods == [
        "account/read",
        "thread/read",
        "thread/goal/set",
    ]
    assert "turn/start" not in rpc.methods
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) is None


@pytest.mark.asyncio
async def test_existing_thread_is_resumed_not_recreated(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)

    thread = await merger.ensure_thread("demo")

    assert rpc.methods == [
        "account/read",
        "thread/read",
        "thread/goal/set",
    ]
    assert rpc.request_for("thread/read")["params"] == {
        "threadId": "thr_stored"
    }
    assert "thread/resume" not in rpc.methods
    assert thread.thread_id == "thr_stored"


@pytest.mark.asyncio
async def test_not_loaded_thread_is_loaded_then_readable(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
            {
                "thread": {
                    "id": "thr_stored",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_stored"
    assert rpc.methods == [
        "account/read",
        "thread/read",
        "thread/resume",
        "thread/read",
        "thread/goal/set",
    ]
    # Recovery re-applies the bounded writable workspace mode and the
    # session-scoped Ponytail guard binding, so a task started under a
    # stale configuration is corrected on its next load — without a
    # duplicate thread or review intake.
    assert rpc.request_for("thread/resume")["params"] == {
        "threadId": "thr_stored",
        "sandbox": "workspace-write",
        "config": session_guard_config(),
    }
    assert "thread/start" not in rpc.methods


@pytest.mark.asyncio
async def test_rejected_resume_of_a_readable_thread_stays_ready(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Live: a fresh App Server rejects resume (no "is archived" message,
    so this is NOT the archived-session recovery path) but the thread
    reports itself loaded on the follow-up read -- stays ready, no
    thread/unarchive, no thread/start."""

    stored_thread(database)
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
            {
                "thread": {
                    "id": "thr_stored",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )
    rpc.fail("thread/resume", CodexRequestFailed("thread/resume", -32600))

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_stored"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"
    assert rpc.methods == [
        "account/read",
        "thread/read",
        "thread/resume",
        "thread/read",
        "thread/goal/set",
    ]
    assert "thread/unarchive" not in rpc.methods
    assert "thread/start" not in rpc.methods


@pytest.mark.asyncio
async def test_notloaded_after_rejected_resume_refuses_role_restore(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-187: the bug this fixes -- a plain (non-archived) resume
    rejection that leaves the thread genuinely ``notLoaded`` must never
    be reported ready with a stale goal. ``thread/goal/set`` is refused
    and the channel is marked uncertain instead, exactly like an
    unreadable thread."""

    stored_thread(database)
    rpc.respond(
        "thread/read",
        {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
    )
    rpc.fail("thread/resume", CodexRequestFailed("thread/resume", -32600))

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    assert "thread/goal/set" not in rpc.methods
    assert "thread/unarchive" not in rpc.methods
    assert "thread/start" not in rpc.methods


@pytest.mark.asyncio
async def test_archived_thread_is_unarchived_resumed_and_made_visible(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Live: codex-cli 0.153.3 rejects thread/resume on an archived Sol
    session with -32600 ("session ... is archived. Run `codex unarchive
    ...`"). Recovery unarchives and retries resume on the EXACT SAME
    thread -- it never creates a replacement via thread/start -- and
    reasserts the thread's name and Pinned-section placement so the
    recovered task stays visible and labeled."""

    stored_thread(database)
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
            {
                "thread": {
                    "id": "thr_stored",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )
    rpc.fail(
        "thread/resume",
        CodexRequestFailed(
            "thread/resume",
            -32600,
            "session thr_stored is archived. Run `codex unarchive "
            "thr_stored` to unarchive it first.",
        ),
    )
    resume_calls = {"n": 0}

    async def clear_resume_failure_on_retry(method: str) -> None:
        if method == "thread/resume":
            resume_calls["n"] += 1
            if resume_calls["n"] == 2:
                rpc.clear_failures()

    rpc.on_request = clear_resume_failure_on_retry

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_stored"
    assert rpc.methods == [
        "account/read",
        "thread/read",
        "thread/resume",
        "thread/unarchive",
        "thread/resume",
        "thread/read",
        "thread/name/set",
        "threadSection/list",
        "thread/section/move",
        "thread/goal/set",
    ]
    assert rpc.request_for("thread/unarchive")["params"] == {
        "threadId": "thr_stored"
    }
    assert rpc.request_for("thread/name/set")["params"]["name"] == (
        "Reviewer: demo"
    )
    assert rpc.request_for("thread/section/move")["params"] == {
        "sectionId": "sec_pinned",
        "threadId": "thr_stored",
    }
    assert "thread/start" not in rpc.methods
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_failed_unarchive_of_an_archived_thread_marks_uncertain(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """If the archived thread cannot be unarchived, the failure
    propagates and the channel is marked uncertain -- the readable
    persisted task is never replaced with a fresh thread/start."""

    stored_thread(database)
    rpc.respond(
        "thread/read",
        {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
    )
    rpc.fail(
        "thread/resume",
        CodexRequestFailed(
            "thread/resume",
            -32600,
            "session thr_stored is archived. Run `codex unarchive "
            "thr_stored` to unarchive it first.",
        ),
    )
    rpc.fail(
        "thread/unarchive",
        CodexRequestFailed("thread/unarchive", -32000, "internal error"),
    )

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    assert "thread/goal/set" not in rpc.methods
    assert "thread/start" not in rpc.methods


@pytest.mark.asyncio
async def test_goal_is_one_succinct_paragraph_of_role_and_boundaries(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    """INFRA-194 operator requirement: the durable goal states only the
    role, its boundaries, and the idle token in exactly one paragraph;
    detailed protocol mechanics live in durable artifacts and code."""

    await merger.ensure_thread("demo")

    params = rpc.request_for("thread/goal/set")["params"]
    assert set(params) == {"threadId", "objective", "status"}
    assert params["threadId"] == "thr_demo"
    assert params["status"] == "blocked"
    goal = params["objective"]
    assert "demo" in goal
    # Exactly one paragraph: no blank lines, no headings, no lists.
    assert "\n" not in goal
    lowered = goal.lower()
    for clause in (
        "independent reviewer",
        "one immutable candidate at a time",
        "accept_with_reviewer_fix",
        "durable repair policy",
        "judgment-bearing",
        "returns to the fable lead as structured corrections",
        "complete the exact approved pull-request merge yourself",
        "exclusively through the guarded harness settlement helper",
        "a direct integration with no guarded pull request is never a "
        "permitted alternative delivery path",
        "a recovery situation only the operator reconciles afterward",
        "through the durable integration-reconcile command",
        "circleci is checked optimistically at intake and merge",
        "review queue empty — waiting for the next assignment.",
    ):
        assert clause in lowered
    # Mechanics stay out of the goal; the durable artifact is named.
    assert "prompts/codex-merger.md" in goal
    assert "## " not in goal


@pytest.mark.asyncio
async def test_rate_limit_state_uses_chatgpt_surface(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    rpc.respond("account/rateLimits/read", rate_limit_fixture())

    limits = await merger.read_rate_limits()

    assert limits.primary_used_percent == 25
    assert limits.secondary_used_percent == 10
    assert limits.primary_resets_at == 1767225600
    assert limits.reached is False


@pytest.mark.asyncio
async def test_merge_gate_requires_chatgpt_auth(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    rpc.respond(
        "account/read",
        {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True},
    )

    health = await merger.verify_chatgpt_auth()

    assert health.eligible is False
    assert health.reason == "chatgpt_auth_required"


@pytest.mark.asyncio
async def test_chatgpt_auth_is_eligible_without_identity(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    rpc.respond(
        "account/read",
        {
            "account": {"type": "chatgpt", "email": "merger@example.com"},
            "requiresOpenaiAuth": False,
        },
    )

    health = await merger.verify_chatgpt_auth()

    assert health.eligible is True
    assert health.reason == "eligible"
    assert rpc.request_for("account/read")["params"] == {"refreshToken": False}
    assert "merger@example.com" not in repr(health)


@pytest.mark.asyncio
async def test_resume_failure_marks_thread_uncertain(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Only an unreadable thread is uncertain; a rejected resume alone is not."""

    stored_thread(database)
    rpc.respond_sequence(
        "thread/read",
        [{"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}}],
    )
    rpc.fail("thread/resume", CodexRequestFailed("thread/resume", -32600))

    async def unreadable_after_resume(method: str) -> None:
        if method == "thread/resume":
            rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))

    rpc.on_request = unreadable_after_resume

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    calls_before = list(rpc.methods)
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert rpc.methods == [*calls_before, "account/read"]


@pytest.mark.asyncio
async def test_fake_rpc_is_schema_faithful() -> None:
    rpc = FakeRpc()
    with pytest.raises(CodexRequestFailed):
        await rpc.request("thread/start", {"sandbox": "readOnly"}, 5)
    with pytest.raises(CodexRequestFailed):
        await rpc.request(
            "thread/metadata/update",
            {"threadId": "t", "isPinned": True},
            5,
        )
    with pytest.raises(CodexRequestFailed):
        await rpc.request("thread/goal/set", {"threadId": "t", "goal": "x"}, 5)
    with pytest.raises(CodexRequestFailed):
        await rpc.request(
            "thread/goal/set", {"threadId": "t", "status": "idle"}, 5
        )
    with pytest.raises(CodexRequestFailed):
        await rpc.request("threadSection/list", {"name": "Pinned"}, 5)
    with pytest.raises(CodexRequestFailed):
        await rpc.request("thread/section/move", {"threadId": "t"}, 5)
    assert rpc.requests == []


@pytest.mark.asyncio
async def test_pinned_section_is_resolved_across_pagination(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    rpc.respond_sequence(
        "threadSection/list",
        [
            {
                "data": [{"id": "sec_work", "name": "Work"}],
                "nextCursor": "cursor-1",
            },
            {"data": [{"id": "sec_pinned_2", "name": "Pinned"}]},
        ],
    )

    await merger.ensure_thread("demo")

    listed = [
        params
        for method, params in rpc.requests
        if method == "threadSection/list"
    ]
    assert listed == [{}, {"cursor": "cursor-1"}]
    assert rpc.request_for("thread/section/move")["params"] == {
        "sectionId": "sec_pinned_2",
        "threadId": "thr_demo",
    }


@pytest.mark.asyncio
async def test_missing_pinned_section_fails_closed_then_recovers(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.respond("threadSection/list", {"data": [{"id": "s", "name": "Work"}]})

    with pytest.raises(ValueError, match="Pinned"):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "configuring"
    assert "thread/section/move" not in rpc.methods

    rpc.respond(
        "threadSection/list",
        {"data": [{"id": "sec_pinned", "name": "Pinned"}]},
    )
    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    assert rpc.methods.count("thread/start") == 1
    assert rpc.request_for("thread/section/move")["params"]["threadId"] == (
        "thr_demo"
    )
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_ambiguous_pinned_sections_fail_closed(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.respond(
        "threadSection/list",
        {
            "data": [
                {"id": "sec_a", "name": "Pinned"},
                {"id": "sec_b", "name": "Pinned"},
            ]
        },
    )

    with pytest.raises(ValueError, match="Pinned"):
        await merger.ensure_thread("demo")

    assert "thread/section/move" not in rpc.methods
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "configuring"


@pytest.mark.asyncio
async def test_timeout_during_thread_start_blocks_duplicate_creation(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.fail(
        "thread/start", CodexTimeout("thread/start timed out after 60 seconds")
    )

    with pytest.raises(CodexTimeout):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    assert database.scalar(
        "SELECT thread_id FROM reviewer_channels WHERE project_key = 'demo'"
    ) == ""

    rpc.clear_failures()
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert rpc.methods.count("thread/start") == 1


@pytest.mark.asyncio
async def test_disconnect_during_thread_start_blocks_duplicate_creation(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.fail(
        "thread/start",
        CodexUnavailable("codex app-server exited with exit code 1"),
    )

    with pytest.raises(CodexUnavailable):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"

    rpc.clear_failures()
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert rpc.methods.count("thread/start") == 1


@pytest.mark.asyncio
async def test_cancellation_during_thread_start_blocks_duplicate_creation(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.fail("thread/start", asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"

    rpc.clear_failures()
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert rpc.methods.count("thread/start") == 1


@pytest.mark.asyncio
async def test_thread_start_failure_removes_the_empty_reservation(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.fail("thread/start", CodexRequestFailed("thread/start", -32000))

    with pytest.raises(CodexRequestFailed):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT count(*) FROM reviewer_channels WHERE project_key = 'demo'"
    ) == 0

    rpc.clear_failures()
    thread = await merger.ensure_thread("demo")
    assert thread.thread_id == "thr_demo"


@pytest.mark.asyncio
async def test_setup_failure_leaves_a_recoverable_configuring_channel(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.fail("thread/name/set", CodexRequestFailed("thread/name/set", -32000))

    with pytest.raises(CodexRequestFailed):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "configuring"
    assert database.scalar(
        "SELECT thread_id FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "thr_demo"

    rpc.clear_failures()
    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    assert rpc.methods.count("thread/start") == 1
    assert rpc.methods.count("thread/name/set") == 2
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"
    assert database.scalar(
        "SELECT generation FROM reviewer_channels WHERE project_key = 'demo'"
    ) == 1


@pytest.mark.asyncio
async def test_restart_recovers_a_configuring_channel_without_duplicates(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES ('demo', 'thr_demo', 0, 'configuring', ?, ?)",
            (stamp, stamp),
        )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    assert "thread/start" not in rpc.methods
    assert rpc.request_for("thread/name/set")["params"]["threadId"] == "thr_demo"
    assert rpc.request_for("thread/goal/set")["params"]["threadId"] == "thr_demo"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"
    assert database.scalar(
        "SELECT generation FROM reviewer_channels WHERE project_key = 'demo'"
    ) == 1


@pytest.mark.asyncio
async def test_thread_start_without_id_fails_closed_as_uncertain(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.respond("thread/start", {"thread": {}})

    with pytest.raises(ValueError, match="thread id"):
        await merger.ensure_thread("demo")

    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert rpc.methods.count("thread/start") == 1


@pytest.mark.asyncio
async def test_replacement_during_resume_never_finalizes_the_old_thread(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05): ``complete_replacement``
    now leaves the new thread ``configuring``, never ``ready`` -- so
    when a replacement lands mid-resume of the OLD thread,
    ``_resume_current``'s own "channel changed under me" retry lands on
    a non-ready channel on its second pass and fails closed with
    :class:`MergerThreadUncertain`, rather than ever transparently
    finalizing the replacement itself (this test previously only
    asserted the OLD thread was never finalized; the corrected
    behavior is stronger -- the replacement is not finalized either,
    until :meth:`CodexMerger.configure_adopted_thread` proves it)."""

    stored_thread(database)
    fired = False

    async def replace_on_first_resume(method: str) -> None:
        nonlocal fired
        if method != "thread/read" or fired:
            return
        fired = True
        merger.begin_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            reason="thread lost",
        )
        merger.complete_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            new_thread_id="thr_new",
        )

    rpc.on_request = replace_on_first_resume

    with pytest.raises(MergerThreadUncertain):
        await merger.ensure_thread("demo")

    read = [
        params["threadId"]
        for method, params in rpc.requests
        if method == "thread/read" and params is not None
    ]
    assert read == ["thr_stored"]
    assert "thread/goal/set" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_new"
    assert channel.generation == 2
    assert channel.state == "configuring"


@pytest.mark.asyncio
async def test_persistent_replacement_during_resume_fails_closed(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05): ``complete_replacement``
    now leaves the replacement ``configuring``, not ``ready``, so
    ``_resume_current``'s second (and, here, final) pass reads a
    non-ready channel and fails closed immediately with
    :class:`MergerThreadUncertain` -- a *repeated* race no longer needs
    to exhaust the retry loop into :class:`StaleChannelError`; a single
    replacement already stops it."""

    stored_thread(database)
    counter = 0

    async def always_replace(method: str) -> None:
        nonlocal counter
        if method != "thread/read":
            return
        counter += 1
        channel = merger.read_channel("demo")
        assert channel is not None
        merger.begin_replacement(
            "demo",
            expected_thread_id=channel.thread_id,
            expected_generation=channel.generation,
            reason="race",
        )
        merger.complete_replacement(
            "demo",
            expected_thread_id=channel.thread_id,
            expected_generation=channel.generation,
            new_thread_id=f"thr_race_{counter}",
        )

    rpc.on_request = always_replace

    with pytest.raises(MergerThreadUncertain):
        await merger.ensure_thread("demo")

    assert counter == 1
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_race_1"
    assert channel.state == "configuring"

    assert "thread/goal/set" not in rpc.methods


@pytest.mark.asyncio
async def test_read_status_reports_missing_ready_and_uncertain(
    merger: CodexMerger, database: Database
) -> None:
    missing = merger.read_status("demo")
    assert missing.state == "missing"
    assert missing.thread_id is None

    stored_thread(database, state="ready")
    ready = merger.read_status("demo")
    assert ready.state == "ready"
    assert ready.thread_id == "thr_stored"


@pytest.mark.asyncio
async def test_interrupt_targets_the_project_thread(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)

    await merger.interrupt("demo", "turn_7")

    assert rpc.request_for("turn/interrupt")["params"] == {
        "threadId": "thr_stored",
        "turnId": "turn_7",
    }


@pytest.mark.asyncio
async def test_interrupt_without_thread_fails_closed(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    with pytest.raises(ValueError, match="thread"):
        await merger.interrupt("demo", "turn_7")
    assert rpc.methods == []


@pytest.mark.asyncio
async def test_unknown_project_fails_closed(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    with pytest.raises(ValueError, match="project"):
        await merger.ensure_thread("nope")
    with pytest.raises(ValueError, match="project"):
        merger.read_status("nope")
    assert rpc.methods == []


@pytest.mark.asyncio
async def test_channel_replacement_is_compare_and_swap_safe(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)

    replacing = merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )
    assert replacing.state == "replacing"
    assert replacing.replacement_reason == "thread lost"
    assert replacing.thread_id == "thr_stored"

    completed = merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    assert completed.thread_id == "thr_new"
    assert completed.generation == 2
    # INFRA-303 Sol correction 0bbc3600 (C05): complete_replacement
    # installs the new thread NON-ready -- configuring, never ready --
    # so a caller must prove the real identity (configure_adopted_thread)
    # before the channel is ever usable.
    assert completed.state == "configuring"
    assert completed.prior_thread_id == "thr_stored"
    assert completed.replacement_reason == "thread lost"


@pytest.mark.asyncio
async def test_replacement_resets_contract_version(
    merger: CodexMerger, database: Database
) -> None:
    """INFRA-200: a replacement thread is a new durable identity, so it
    must re-adopt the contract at its own next real intake rather than
    silently inheriting the prior thread's delivery receipt."""

    stored_thread(database)
    assert merger.record_contract_delivered(
        "demo", thread_id="thr_stored", generation=1
    ) is True
    delivered = merger.read_channel("demo")
    assert delivered is not None
    assert delivered.contract_version == MERGER_CONTRACT_VERSION

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )
    completed = merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_new",
    )

    assert completed.thread_id == "thr_new"
    assert completed.generation == 2
    assert completed.contract_version is None


@pytest.mark.asyncio
async def test_stale_replacement_expectations_fail_closed(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)

    with pytest.raises(StaleChannelError):
        merger.begin_replacement(
            "demo",
            expected_thread_id="thr_other",
            expected_generation=1,
            reason="stale thread",
        )
    with pytest.raises(StaleChannelError):
        merger.begin_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=7,
            reason="stale generation",
        )
    with pytest.raises(StaleChannelError):
        merger.complete_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            new_thread_id="thr_new",
        )

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_stored"
    assert channel.generation == 1
    assert channel.state == "ready"


@pytest.mark.asyncio
async def test_replacing_channel_is_not_silently_recreated(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, state="replacing")

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    assert rpc.methods == ["account/read"]
    status = merger.read_status("demo")
    assert status.state == "replacing"


@pytest.mark.asyncio
async def test_delivery_metadata_is_generation_bound(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)

    assert merger.record_delivery_failure(
        "demo", thread_id="thr_stored", generation=1
    ) is True
    failed = merger.read_channel("demo")
    assert failed is not None
    assert failed.last_delivery_failure_at is not None
    assert failed.heartbeat_enabled is True
    assert failed.last_delivered_event_id is None

    assert merger.record_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id="evt-1",
        candidate_sha="a" * 40,
    ) is True
    delivered = merger.read_channel("demo")
    assert delivered is not None
    assert delivered.last_delivered_event_id == "evt-1"
    assert delivered.last_delivered_candidate_sha == "a" * 40
    assert delivered.heartbeat_enabled is False


@pytest.mark.asyncio
async def test_stale_delivery_metadata_mutations_miss_without_writing(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)

    assert merger.record_delivery_success(
        "demo", thread_id="thr_other", generation=1, event_id="evt-9"
    ) is False
    assert merger.record_delivery_success(
        "demo", thread_id="thr_stored", generation=9, event_id="evt-9"
    ) is False
    assert merger.record_delivery_failure(
        "demo", thread_id="thr_stored", generation=9
    ) is False

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None
    assert channel.last_delivery_failure_at is None
    assert channel.heartbeat_enabled is False


@pytest.mark.asyncio
async def test_ensure_thread_requires_chatgpt_auth_first(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    rpc.respond(
        "account/read",
        {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True},
    )

    with pytest.raises(MergerAuthRequired, match="chatgpt"):
        await merger.ensure_thread("demo")

    assert rpc.methods == ["account/read"]
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0

    stored_thread(database)
    with pytest.raises(MergerAuthRequired, match="chatgpt"):
        await merger.ensure_thread("demo")
    assert "thread/read" not in rpc.methods
    assert "thread/resume" not in rpc.methods


@pytest.mark.asyncio
async def test_unreadable_thread_preflight_marks_uncertain(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)
    rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    assert "thread/resume" not in rpc.methods
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_uncertain_marking_cannot_clobber_a_replaced_channel(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)
    rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))

    async def replace_during_preflight(method: str) -> None:
        if method != "thread/read":
            return
        rpc.on_request = None
        merger.begin_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            reason="thread lost",
        )
        merger.complete_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            new_thread_id="thr_new",
        )

    rpc.on_request = replace_during_preflight

    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_new"
    assert channel.generation == 2
    # INFRA-303 Sol correction 0bbc3600 (C05): complete_replacement now
    # installs the replacement 'configuring', not 'ready' -- the CAS
    # miss this test proves (the preflight failure's _mark_uncertain
    # cannot touch a row that already moved on) is unaffected by that
    # rename; only the untouched row's own state label changes.
    assert channel.state == "configuring"


@pytest.mark.asyncio
async def test_concurrent_creation_reserves_the_channel_durably(
    merger: CodexMerger,
    rpc: FakeRpc,
    database: Database,
    tmp_path: Path,
) -> None:
    rpc_b = FakeRpc()
    database_b = Database.open(tmp_path / "state.db")
    try:
        merger_b = CodexMerger(
            rpc=rpc_b,
            database=database_b,
            projects={
                "demo": ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=Path("/repo/demo"),
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            prompt_file=PROMPT_PATH,
            now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        )

        async def race_second_caller(method: str) -> None:
            if method != "thread/start":
                return
            rpc.on_request = None
            with pytest.raises(MergerThreadUncertain, match="operator"):
                await merger_b.ensure_thread("demo")

        rpc.on_request = race_second_caller

        thread = await merger.ensure_thread("demo")

        assert thread.thread_id == "thr_demo"
        assert rpc.methods.count("thread/start") == 1
        assert "thread/start" not in rpc_b.methods
        assert "thread/name/set" not in rpc_b.methods
        assert database.scalar(
            "SELECT count(*) FROM reviewer_channels"
        ) == 1
        assert database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        ) == "ready"

        reused = await merger_b.ensure_thread("demo")
        assert reused.thread_id == "thr_demo"
        assert "thread/start" not in rpc_b.methods
        assert "thread/read" in rpc_b.methods
        assert "thread/resume" not in rpc_b.methods
    finally:
        database_b.close()


def wake_fixture(root: Path) -> Any:
    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        wake_event_for,
        write_manifest,
    )

    root.mkdir(exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-1",
        status="FABLE_READY",
        candidate_sha="1" * 40,
        base_sha="2" * 40,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-27T12:00:00+00:00",
    )
    path = root / "evt-1.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha="1" * 40)
    return wake_event_for(manifest, path)


@dataclass(frozen=True, slots=True)
class _FakeDeliveryResult:
    delivered: bool
    thread_id: str | None
    generation: int | None
    reason: str = "delivered"


class _FakeDelivery:
    """A ``WakeDeliverer`` double that never touches the network.

    Records exactly what ``ContractAwareDelivery`` hands it, so a test
    can assert both the message it received and that it was called
    exactly once -- proving no extra turn was ever sent for the
    contract alone.
    """

    def __init__(self, *, thread_id: str, generation: int) -> None:
        self.calls: list[tuple[str, Any]] = []
        self._thread_id = thread_id
        self._generation = generation

    async def deliver(self, project_key: str, event: Any) -> _FakeDeliveryResult:
        self.calls.append((project_key, event))
        return _FakeDeliveryResult(
            delivered=True,
            thread_id=self._thread_id,
            generation=self._generation,
        )


@pytest.mark.asyncio
async def test_contract_aware_delivery_forwards_ci_repair_unchanged() -> None:
    """Live defect (CiSettlementTick wired to ContractAwareDelivery,
    which lacked ``deliver_ci_repair``): a CI-repair wake carries no
    ``WakeEvent`` and ``codex_queue._render_ci_repair`` never reads the
    review contract, so this is not the candidate-intake seam ``deliver``
    implements -- there is no message to prefix and nothing to record on
    the merger. The wrapper must forward the call to the inner delivery
    exactly: same project_key, same wake object, same returned result,
    with zero reads of the merger's channel state."""

    class _RecordingInner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        async def deliver_ci_repair(
            self, project_key: str, wake: Any
        ) -> _FakeDeliveryResult:
            self.calls.append((project_key, wake))
            return _FakeDeliveryResult(
                delivered=True, thread_id="thr_ci", generation=3
            )

    class _ExplodingMerger:
        def read_channel(self, project_key: str) -> Any:
            raise AssertionError(
                "deliver_ci_repair must never read the channel"
            )

    inner = _RecordingInner()
    wrapper = ContractAwareDelivery(merger=_ExplodingMerger(), inner=inner)  # type: ignore[arg-type]
    wake = types.SimpleNamespace(merge_sha="abc123")

    result = await wrapper.deliver_ci_repair("demo", wake)

    assert inner.calls == [("demo", wake)]
    assert result.delivered is True
    assert result.thread_id == "thr_ci"
    assert result.generation == 3


@pytest.mark.asyncio
async def test_existing_thread_adopts_contract_at_next_real_intake(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-200: an existing thread whose ``contract_version`` is still
    NULL (it predates this feature, or its launch-time delivery failed)
    adopts the contract prepended to its next real candidate intake
    message -- one delivery call, one message, no separate turn for the
    contract alone -- and the column is only updated once that delivery
    is confirmed."""

    stored_thread(database)  # state="ready"; contract_version is NULL
    event = wake_fixture(tmp_path / "wake-manifests")
    inner = _FakeDelivery(thread_id="thr_stored", generation=1)
    wrapped = ContractAwareDelivery(merger=merger, inner=inner)

    result = await wrapped.deliver("demo", event)

    assert result.delivered is True
    assert len(inner.calls) == 1
    delivered_project_key, delivered_event = inner.calls[0]
    assert delivered_project_key == "demo"
    rendered = delivered_event.render(1)
    assert rendered.startswith(f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}")
    assert "Reviewer merge lead" in rendered
    # The wrapped event still carries the exact original wake fields.
    assert delivered_event.event_id == event.event_id
    assert delivered_event.status == event.status
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == MERGER_CONTRACT_VERSION

    # A second real intake, now that the channel has adopted the
    # contract, is delivered completely unprefixed -- a transparent
    # pass-through of the caller's own event.
    inner.calls.clear()
    await wrapped.deliver("demo", event)
    assert len(inner.calls) == 1
    _, second_event = inner.calls[0]
    assert second_event is event
    assert second_event.render(1) == event.render(1)


@pytest.mark.asyncio
async def test_channel_activation_recomputes_heartbeat_for_early_wakes(
    merger: CodexMerger, rpc: FakeRpc, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.codex_queue import CodexQueueDelivery

    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    spawned: list[tuple[str, ...]] = []

    async def forbidden_factory(*command: str, **kwargs: Any) -> Any:
        spawned.append(command)
        raise AssertionError("no process may spawn before fallback")

    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=root,
        process_factory=forbidden_factory,
    )

    early = await delivery.deliver("demo", event)
    assert early.delivered is False
    assert early.reason == "channel_unavailable"
    assert spawned == []
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    assert merger.pending_heartbeat_wakes("demo", manifest_root=root) == []

    await merger.ensure_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.heartbeat_enabled is True
    assert merger.pending_heartbeat_wakes("demo", manifest_root=root) == [
        event
    ]
    assert spawned == []

    restarted_db = Database.open(tmp_path / "state.db")
    try:
        restarted = CodexMerger(
            rpc=FakeRpc(),
            database=restarted_db,
            projects={
                "demo": ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=Path("/repo/demo"),
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            prompt_file=PROMPT_PATH,
            now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        )
        rechannel = restarted.read_channel("demo")
        assert rechannel is not None
        assert rechannel.heartbeat_enabled is True
        assert restarted.pending_heartbeat_wakes(
            "demo", manifest_root=root
        ) == [event]
    finally:
        restarted_db.close()


@pytest.mark.asyncio
async def test_replacement_preserves_heartbeat_for_outstanding_wakes(
    merger: CodexMerger, rpc: FakeRpc, database: Database, tmp_path: Path
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05): ``complete_replacement``
    leaves the channel ``configuring`` (non-ready), and
    ``pending_heartbeat_wakes`` correctly reports nothing for a
    non-ready channel -- the heartbeat fallback must never wake a
    channel that has not yet proven its own identity. Only once
    :meth:`CodexMerger.configure_adopted_thread` proves the replacement
    and the channel reaches ``ready`` does the preserved
    ``heartbeat_enabled`` flag make the outstanding wake visible again,
    exactly matching the real ``sol_task_reconcile`` sequence
    (``complete_replacement`` immediately followed by
    ``configure_adopted_thread``)."""

    from hermes_orchestrator.manifests import read_manifest_snapshot

    stored_thread(database)
    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path),
        root=root,
        expected_digest=event.manifest_digest,
    )
    registration = merger.register_wake("demo", event, manifest=snapshot)
    assert registration.claim_token is not None
    merger.record_wake_attempt_failed(
        "demo", event.event_id, claim_token=registration.claim_token
    )

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_new",
    )

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is True
    assert channel.state == "configuring"
    assert merger.pending_heartbeat_wakes("demo", manifest_root=root) == []

    await merger.configure_adopted_thread("demo")

    assert merger.pending_heartbeat_wakes("demo", manifest_root=root) == [
        event
    ]


def test_replacement_without_outstanding_wakes_clears_heartbeat(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)
    merger.record_delivery_failure("demo", thread_id="thr_stored", generation=1)

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_new",
    )

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is False


def test_goal_and_contract_authorize_only_bounded_fix_and_exact_merge() -> None:
    """INFRA-194 operator scope: Sol's authority is exactly the bounded
    labeled reviewer fix plus completing the exact approved merge, and
    neither document claims an OS-enforced read-only sandbox. The
    one-paragraph prompt contract itself (operator correction 719cd2ad)
    is pinned in tests/test_merger_prompt.py."""

    goal = MERGER_GOAL.lower()
    assert "only bounded mechanical" in goal
    assert "accept_with_reviewer_fix" in goal
    assert "complete the exact approved pull-request merge yourself" in goal
    assert "read-only" not in goal
    assert "\n" not in MERGER_GOAL  # still exactly one paragraph

    contract = " ".join(PROMPT_PATH.read_text(encoding="utf-8").lower().split())
    assert "read-only sandbox" not in contract


def test_ponytail_guard_binding_shape_is_the_minimal_session_hook() -> None:
    """Operator correction c3f4aad5: the guard binding is one
    session-scoped ``hooks.PreToolUse`` config override — a single
    synchronous command hook running the guard script — and nothing
    else: no global git hook, no shared Codex config write, no receipt
    or manifest machinery."""

    config = session_guard_config(python="/opt/venv/bin/python")
    assert set(config) == {"hooks.PreToolUse"}
    (group,) = config["hooks.PreToolUse"]
    assert set(group) == {"hooks"}  # no matcher: the guard filters itself
    (handler,) = group["hooks"]
    assert handler["type"] == "command"
    assert handler["async"] is False
    assert handler["command"] == (
        "/opt/venv/bin/python -m hermes_orchestrator.codex_ponytail_guard hook"
    )


@pytest.mark.asyncio
async def test_managed_sol_thread_carries_the_ponytail_guard_binding(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    """Operator correction c3f4aad5: the managed Sol thread — created or
    resumed — always carries the session-scoped Ponytail guard in its
    thread configuration, alongside the bounded writable workspace."""

    await merger.ensure_thread("demo")

    params = rpc.request_for("thread/start")["params"]
    assert params["config"] == session_guard_config()
    assert params["sandbox"] == "workspace-write"


@pytest.mark.asyncio
async def test_resumed_sol_thread_reapplies_the_ponytail_guard_binding(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database)
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
            {
                "thread": {
                    "id": "thr_stored",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )

    await merger.ensure_thread("demo")

    params = rpc.request_for("thread/resume")["params"]
    assert params["config"] == session_guard_config()


def test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary() -> None:
    """Only managed-Sol launch boundaries -- and, since INFRA-398, the
    Claude seat's installer, launch env and launcher subcommand --
    reference the guard, so no other Codex session, launch surface, or
    agent lead is subject to it. Allow-listed at module granularity."""

    import hermes_orchestrator

    package_root = Path(hermes_orchestrator.__file__).parent
    binders = {
        "codex_merger.py",
        "codex_ponytail_guard.py",
        "codex_queue.py",
        # INFRA-398: the Claude seat's installer, its launch env, and
        # the launcher subcommand the installed hook actually runs.
        "hook_install.py",
        "cmux_surfaces.py",
        "cli.py",
    }
    for module in sorted(package_root.rglob("*.py")):
        if module.name in binders:
            continue
        # CODE lines only: a comment naming the guard (``cmux.py``
        # explains where its one optional resume token comes from)
        # cannot make any seat subject to it, and this test is about
        # what binds the guard, not what mentions it.
        code = [
            line
            for line in module.read_text(encoding="utf-8").splitlines()
            if "codex_ponytail_guard" in line
            and not line.lstrip().startswith(("#", "#:"))
        ]
        assert code == [], module.name


# --- INFRA-187: Sol model identity persisted and validated -----------------


@pytest.mark.asyncio
async def test_creation_persists_sol_model_and_provider(
    merger: CodexMerger, database: Database
) -> None:
    """A freshly created channel is proven Sol as soon as it is ready."""

    await merger.ensure_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.model == MERGER_MODEL
    assert channel.provider == MERGER_PROVIDER
    assert channel.model_verified_at is not None
    assert merger.model_proven("demo") is True


@pytest.mark.asyncio
async def test_recovery_refuses_mismatched_model(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A channel proven under a different model fails closed on recovery,
    before any RPC beyond the auth check, and its row stays untouched."""

    stored_thread(
        database,
        model="gpt-5.6-other",
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )

    with pytest.raises(MergerModelMismatch):
        await merger.ensure_thread("demo")

    assert rpc.methods == ["account/read"]
    assert "thread/read" not in rpc.methods
    assert "thread/resume" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.model == "gpt-5.6-other"
    assert channel.state == "ready"
    assert merger.model_proven("demo") is False


@pytest.mark.asyncio
async def test_recovery_refuses_when_native_task_identity_drifted(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A matching durable row cannot hide drift in the App Server task."""

    stored_thread(
        database,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_stored",
                "status": {"type": "idle"},
                "model": MERGER_MODEL,
                "modelProvider": "other-provider",
            }
        },
    )

    with pytest.raises(MergerModelMismatch, match="other-provider"):
        await merger.ensure_thread("demo")

    assert rpc.methods == ["account/read", "thread/read"]
    assert "thread/goal/set" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.provider == MERGER_PROVIDER


@pytest.mark.asyncio
async def test_recovery_reconciles_unproven_legacy_channel(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A NULL-model pre-migration channel is reconciled: once the
    authenticated resume succeeds under our Sol configuration, the
    reconciliation proof is durably written."""

    stored_thread(database)  # model/provider/model_verified_at all NULL
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
            {
                "thread": {
                    "id": "thr_stored",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )

    before = merger.read_channel("demo")
    assert before is not None
    assert before.model is None
    assert merger.model_proven("demo") is False

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_stored"
    assert "thread/resume" in rpc.methods
    after = merger.read_channel("demo")
    assert after is not None
    assert after.model == MERGER_MODEL
    assert after.provider == MERGER_PROVIDER
    assert after.model_verified_at is not None
    assert merger.model_proven("demo") is True


@pytest.mark.asyncio
async def test_replacement_with_non_sol_model_fails_closed(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(
        database,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )

    with pytest.raises(MergerModelMismatch):
        merger.complete_replacement(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=1,
            new_thread_id="thr_new",
            model="gpt-5.6-other",
        )

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "replacing"
    assert channel.generation == 1
    assert channel.thread_id == "thr_stored"
    assert channel.model == MERGER_MODEL


# --- INFRA-215: configured merger role bindings ----------------------------


def test_default_binding_is_the_legacy_sol_identity(
    database: Database, rpc: FakeRpc
) -> None:
    """No ``merger_binding`` configured: byte-for-byte today's identity."""

    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": _demo_project()},
        prompt_file=PROMPT_PATH,
    )

    assert merger._configured_identity("demo") == (MERGER_MODEL, MERGER_PROVIDER)


def test_construction_refuses_unsupported_runtime_with_no_channel_row(
    database: Database, rpc: FakeRpc
) -> None:
    stub = types.SimpleNamespace(runtime="claude-code", model=MERGER_MODEL)
    with pytest.raises(
        MergerBindingUnsupported, match="unsupported_runtime:claude-code"
    ):
        CodexMerger(
            rpc=rpc,
            database=database,
            projects={"demo": _demo_project()},
            prompt_file=PROMPT_PATH,
            merger_binding=lambda project_key: stub,
        )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == 0
    )


def test_construction_refuses_unsupported_provider_with_no_channel_row(
    database: Database, rpc: FakeRpc
) -> None:
    stub = types.SimpleNamespace(
        runtime="codex", model=MERGER_MODEL, provider="openai-direct"
    )
    with pytest.raises(
        MergerBindingUnsupported, match="unsupported_provider:openai-direct"
    ):
        CodexMerger(
            rpc=rpc,
            database=database,
            projects={"demo": _demo_project()},
            prompt_file=PROMPT_PATH,
            merger_binding=lambda project_key: stub,
        )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == 0
    )


@pytest.mark.parametrize(
    "bad_model", ["", "-leading-dash", "has a space", "semi;colon", "x" * 65]
)
def test_construction_refuses_invalid_model_with_no_channel_row(
    database: Database, rpc: FakeRpc, bad_model: str
) -> None:
    stub = types.SimpleNamespace(runtime="codex", model=bad_model)
    with pytest.raises(MergerBindingUnsupported, match="model_invalid"):
        CodexMerger(
            rpc=rpc,
            database=database,
            projects={"demo": _demo_project()},
            prompt_file=PROMPT_PATH,
            merger_binding=lambda project_key: stub,
        )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_ensure_thread_refuses_a_binding_that_became_unsupported(
    database: Database, rpc: FakeRpc
) -> None:
    """The binding is re-validated per project at every first use, not
    merely trusted from construction time -- before any RPC or write."""

    state = {"runtime": "codex"}
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": _demo_project()},
        prompt_file=PROMPT_PATH,
        merger_binding=lambda project_key: types.SimpleNamespace(
            runtime=state["runtime"], model=MERGER_MODEL
        ),
    )
    state["runtime"] = "claude-code"

    with pytest.raises(
        MergerBindingUnsupported, match="unsupported_runtime:claude-code"
    ):
        await merger.ensure_thread("demo")

    assert rpc.methods == []
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,prompt_name,prompt_text,goal_text,required_skills,optional_skills",
    [
        (
            "gpt-5.7-alpha",
            "codex-merger.md",
            "# alpha contract\n",
            "Alpha reviewer goal text.",
            ("alpha-required-1", "alpha-required-2"),
            ("alpha-optional-1",),
        ),
        (
            "gpt-5.8-beta",
            "codex-merger-beta.md",
            "# beta contract\n",
            "Beta reviewer goal text.",
            ("beta-required-1",),
            (),
        ),
    ],
)
async def test_configured_merger_variant_reaches_thread_start_and_binds_seat(
    database: Database,
    tmp_path: Path,
    model: str,
    prompt_name: str,
    prompt_text: str,
    goal_text: str,
    required_skills: tuple[str, ...],
    optional_skills: tuple[str, ...],
) -> None:
    """A configured merger variant (its own model, prompt file, ordered
    skills, and goal) reaches ``thread/start`` with its exact configured
    model and gets its thread id acknowledged; the channel row stores
    that model; the merger seat (thread_id, generation) is bound to a
    snapshot whose canonical_json carries that variant's instructions
    and goal; ``_set_goal`` sends the bound goal in its actual rpc
    params; and the contract turn message actually sent carries the
    bound instructions plus the ordered required/optional skills."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / prompt_name).write_text(prompt_text, encoding="utf-8")
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(
            model=model,
            prompt_file=prompt_name,
            goal=goal_text,
            required_skills=required_skills,
            optional_skills=optional_skills,
        ),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    start_params = rpc.request_for("thread/start")["params"]
    assert start_params["model"] == model

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.model == model
    assert channel.provider == MERGER_PROVIDER

    binding = store.bound(thread.thread_id, 1)
    assert binding is not None
    snapshot = store.snapshot(binding.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    assert payload["instructions"] == prompt_text
    assert payload["goal"] == goal_text
    assert payload["binding"]["model"] == model

    # The exact goal reaches the ACTUAL rpc params.
    goal_params = rpc.request_for("thread/goal/set")["params"]
    assert goal_text in goal_params["objective"]

    # The bound instructions plus the ORDERED required/optional skills
    # reach the ACTUAL contract turn message -- never the source-file
    # fallback contract, and never a different variant's skills.
    turn_params = rpc.request_for("turn/start")["params"]
    message = turn_params["message"]
    assert prompt_text.strip() in message
    if required_skills:
        assert " -> ".join(required_skills) in message
    if optional_skills:
        assert " -> ".join(optional_skills) in message
    default_contract = PROMPT_PATH.read_text(encoding="utf-8")
    assert default_contract not in message


@pytest.mark.asyncio
async def test_config_change_after_binding_does_not_alter_an_active_channel(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-215 immutability: once a seat generation is bound, a later
    config change (model, prompt, goal) must never alter that ACTIVE
    channel's verified identity or the goal it is sent -- only a fresh
    generation (a replacement) adopts a new configuration."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger-v1.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    (tmp_path / "prompts" / "codex-merger-v2.md").write_text(
        "# v2 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(
            model="gpt-5.7-v1", prompt_file="codex-merger-v1.md", goal="v1 goal text."
        ),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    await merger.ensure_thread("demo")
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.model == "gpt-5.7-v1"

    # The config changes underneath the already-bound seat generation.
    override = settings.roles.projects["demo"].merger
    assert override is not None
    override.model = "gpt-5.9-v2"
    override.prompt_file = "codex-merger-v2.md"
    override.goal = "v2 goal text."
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_demo",
                "model": "gpt-5.7-v1",
                "modelProvider": MERGER_PROVIDER,
            }
        },
    )

    # ensure_thread/_resume_current still verifies against the BOUND
    # package model, not the newly configured one, so this succeeds.
    resumed = await merger.ensure_thread("demo")
    assert resumed.thread_id == channel.thread_id
    unchanged = merger.read_channel("demo")
    assert unchanged is not None
    assert unchanged.model == "gpt-5.7-v1"

    # ... and the goal sent on that resume is still the bound (v1) goal.
    last_goal_params = [
        params for method, params in rpc.requests if method == "thread/goal/set"
    ][-1]
    assert "v1 goal text." in last_goal_params["objective"]
    assert "v2 goal text." not in last_goal_params["objective"]

    # ... and the contract text resolved for this exact generation (the
    # one a real candidate delivery would send via
    # ``ContractAwareDelivery``) is likewise still the bound (v1) body,
    # never the edited (v2) prompt file.
    contract_message = merger._contract_message_for(
        channel.thread_id, channel.generation
    )
    assert "# v1 contract" in contract_message
    assert "# v2 contract" not in contract_message

    # A stored model that genuinely diverges from the bound package still
    # fails closed exactly as before.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET model = 'gpt-5.0-tampered' "
            "WHERE project_key = 'demo'"
        )
    with pytest.raises(MergerModelMismatch):
        await merger.ensure_thread("demo")


@pytest.mark.asyncio
async def test_two_projects_each_receive_their_own_exact_contract(
    database: Database, tmp_path: Path
) -> None:
    """Two projects, each with a distinct configured prompt/package,
    each receive their OWN exact contract turn message and goal --
    never the other project's, and never the hard-coded default."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger-alpha.md").write_text(
        "# alpha contract body\n", encoding="utf-8"
    )
    (tmp_path / "prompts" / "codex-merger-beta.md").write_text(
        "# beta contract body\n", encoding="utf-8"
    )
    alpha_project = _demo_project("/repo/alpha")
    beta_project = _demo_project("/repo/beta")
    settings = Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={"alpha": alpha_project, "beta": beta_project},
        policy=PolicyConfig(),
        roles=RoleBindingsConfig(
            projects={
                "alpha": ProjectRoleBindings(
                    merger=RoleBindingOverride(
                        model="gpt-5.7-alpha",
                        prompt_file="codex-merger-alpha.md",
                        goal="Alpha reviewer goal.",
                        required_skills=("alpha-required-1", "alpha-required-2"),
                        optional_skills=("alpha-optional-1",),
                    )
                ),
                "beta": ProjectRoleBindings(
                    merger=RoleBindingOverride(
                        model="gpt-5.8-beta",
                        prompt_file="codex-merger-beta.md",
                        goal="Beta reviewer goal.",
                        required_skills=("beta-required-1",),
                    )
                ),
            }
        ),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    rpc.respond_sequence(
        "thread/start",
        [{"thread": {"id": "thr_alpha"}}, {"thread": {"id": "thr_beta"}}],
    )
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"alpha": alpha_project, "beta": beta_project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    await merger.ensure_thread("alpha")
    await merger.ensure_thread("beta")

    turn_messages = [
        params["message"] for method, params in rpc.requests if method == "turn/start"
    ]
    assert len(turn_messages) == 2
    alpha_message, beta_message = turn_messages

    assert "# alpha contract body" in alpha_message
    assert "beta contract body" not in alpha_message
    assert "alpha-required-1 -> alpha-required-2" in alpha_message
    assert "alpha-optional-1" in alpha_message
    assert "beta-required-1" not in alpha_message

    assert "# beta contract body" in beta_message
    assert "alpha contract body" not in beta_message
    assert "beta-required-1" in beta_message
    assert "alpha-required-1" not in beta_message

    default_contract = PROMPT_PATH.read_text(encoding="utf-8")
    assert default_contract not in alpha_message
    assert default_contract not in beta_message

    goal_messages = [
        params["objective"]
        for method, params in rpc.requests
        if method == "thread/goal/set"
    ]
    assert len(goal_messages) == 2
    assert "Alpha reviewer goal." in goal_messages[0]
    assert "Beta reviewer goal." not in goal_messages[0]
    assert "Beta reviewer goal." in goal_messages[1]
    assert "Alpha reviewer goal." not in goal_messages[1]


@pytest.mark.asyncio
async def test_genuinely_unbound_channel_keeps_the_source_file_contract(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    """No ``package_store`` wired at all: the explicit legacy path. The
    contract turn message is exactly the source-file contract this
    instance was constructed with, and the goal is MERGER_GOAL."""

    await merger.ensure_thread("demo")

    turn_params = rpc.request_for("turn/start")["params"]
    assert turn_params["message"] == (
        f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}\n\n"
        f"{PROMPT_PATH.read_text(encoding='utf-8')}"
    )
    goal_params = rpc.request_for("thread/goal/set")["params"]
    assert MERGER_GOAL in goal_params["objective"]


# ---------------------------------------------------------------------------
# INFRA-215 Slice A (Task 4; hardened per independent review of d20d06d):
# ONE complete, package-bound provider-session receipt per thread.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unbound_thread_records_exactly_one_truthful_receipt(
    database: Database, rpc: FakeRpc, provider_sessions: ProviderSessionReceipts
) -> None:
    """No ``package_store``/``package_binder`` wired at all: exactly
    ONE receipt is recorded, at generation 1 (after
    ``_finish_configuration`` completes and the channel's
    ready-transition has committed -- the thread is proven), with no
    package origin -- a truthful ack, never a fabricated one, and
    never a duplicate/incomplete pair."""

    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": _demo_project()},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        provider_sessions=provider_sessions,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    assert provider_sessions.for_seat("thr_demo", 0) == []
    [receipt] = provider_sessions.for_seat("thr_demo", 1)
    assert receipt.role == "merger"
    assert receipt.seat_id == "thr_demo"
    assert receipt.session_ref == "thr_demo"
    assert receipt.model == MERGER_MODEL
    assert receipt.provider == MERGER_PROVIDER
    assert receipt.runtime == "codex"
    assert receipt.transport == "codex_app_server"
    assert receipt.software_revision == "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    assert receipt.experiment_id == "ordinary"
    assert receipt.variant_id == "baseline"
    assert receipt.content_hash is None
    assert receipt.package_id is None


@pytest.mark.asyncio
async def test_bound_seat_receipt_carries_the_complete_package_origin(
    database: Database, tmp_path: Path, provider_sessions: ProviderSessionReceipts
) -> None:
    """Once ``_finish_configuration`` binds the merger seat, the ONE
    generation-1 receipt carries the COMPLETE immutable package origin
    -- content hash, package id, capabilities, ordered skills, and
    goal/instructions/policy digests -- not merely a bare content
    hash."""

    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(
            model="gpt-5.7-v1",
            prompt_file="codex-merger.md",
            goal="bound goal text.",
            required_skills=("skill-a", "skill-b"),
            optional_skills=("skill-c",),
        ),
    )
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# bound contract\n", encoding="utf-8"
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
        provider_sessions=provider_sessions,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    thread = await merger.ensure_thread("demo")

    binding = store.bound(thread.thread_id, 1)
    assert binding is not None
    assert provider_sessions.for_seat(thread.thread_id, 0) == []
    [receipt] = provider_sessions.for_seat(thread.thread_id, 1)
    assert receipt.content_hash == binding.content_hash
    assert receipt.package_id is not None
    assert receipt.capabilities != ()
    assert receipt.required_skills == ("skill-a", "skill-b")
    assert receipt.optional_skills == ("skill-c",)
    assert receipt.goal_sha256 is not None
    assert receipt.instructions_sha256 is not None
    assert receipt.policy_hash is not None
    assert receipt.model == "gpt-5.7-v1"
    assert receipt.session_ref == thread.thread_id


@pytest.mark.asyncio
async def test_two_configured_merger_variants_receive_distinct_receipts(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    variants = (
        ("gpt-5.7-alpha", "codex-merger-alpha.md", "thr_alpha"),
        ("gpt-5.8-beta", "codex-merger-beta.md", "thr_beta"),
    )
    receipts_by_variant = []
    for model, prompt_name, thread_id in variants:
        tmp_path = tmp_path_factory.mktemp("merger-variant")
        database = Database.open(tmp_path / "state.db")
        try:
            (tmp_path / "prompts").mkdir()
            (tmp_path / "prompts" / prompt_name).write_text(
                f"# {prompt_name}\n", encoding="utf-8"
            )
            project = _demo_project()
            settings = _settings_with_merger_override(
                tmp_path,
                project,
                RoleBindingOverride(model=model, prompt_file=prompt_name),
            )
            store = RolePackageStore(database)
            binder = SeatPackageBinder(
                store, settings=settings, prompt_resolver=_prompt_resolver
            )
            provider_sessions = ProviderSessionReceipts(
                database, EventStore(database)
            )
            rpc = FakeRpc()
            rpc.respond("thread/start", {"thread": {"id": thread_id}})
            merger = CodexMerger(
                rpc=rpc,
                database=database,
                projects={"demo": project},
                prompt_file=PROMPT_PATH,
                now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
                merger_binding=lambda project_key, s=settings: s.roles.resolve(
                    project_key, "merger"
                ),
                package_binder=binder,
                package_store=store,
                provider_sessions=provider_sessions,
                software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            )

            thread = await merger.ensure_thread("demo")
            assert thread.thread_id == thread_id
            [receipt] = provider_sessions.for_seat(thread_id, 1)
            receipts_by_variant.append((model, receipt))
        finally:
            database.close()

    (alpha_model, alpha_receipt), (beta_model, beta_receipt) = receipts_by_variant
    assert alpha_receipt.model == alpha_model == "gpt-5.7-alpha"
    assert beta_receipt.model == beta_model == "gpt-5.8-beta"
    assert alpha_receipt.content_hash != beta_receipt.content_hash
    assert alpha_receipt.seat_id != beta_receipt.seat_id


@pytest.mark.asyncio
async def test_configured_cohort_resolver_is_used_over_the_ordinary_default(
    database: Database, tmp_path: Path
) -> None:
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(model="gpt-5.7-v1", prompt_file="codex-merger.md"),
    )
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# bound contract\n", encoding="utf-8"
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    provider_sessions = ProviderSessionReceipts(database, EventStore(database))
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
        provider_sessions=provider_sessions,
        cohort=lambda project_key: ("exp-42", "variant-b"),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    thread = await merger.ensure_thread("demo")

    [receipt] = provider_sessions.for_seat(thread.thread_id, 1)
    assert receipt.experiment_id == "exp-42"
    assert receipt.variant_id == "variant-b"


@pytest.mark.asyncio
async def test_cohort_is_frozen_before_thread_start_not_re_resolved_at_readiness(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-215 Slice A (hardened per independent review of d5d44af):
    the cohort must be resolved and frozen BEFORE ``thread/start`` --
    a live cohort change that happens after launch but before the
    receipt is recorded must never be stamped onto the receipt."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path, project, RoleBindingOverride(model="gpt-5.7-v1")
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    provider_sessions = ProviderSessionReceipts(database, EventStore(database))
    rpc = FakeRpc()

    live_cohort = ["exp-before-launch", "variant-before-launch"]

    class _OnRequestMutatesCohort:
        """Mutates the live cohort source the instant ``thread/start``
        actually fires -- simulating a concurrent attribution change
        that happens strictly AFTER the provider launch but BEFORE the
        seat is bound/readiness commits."""

        async def __call__(self, method: str) -> None:
            if method == "thread/start":
                live_cohort[0] = "exp-after-launch"
                live_cohort[1] = "variant-after-launch"

    rpc.on_request = _OnRequestMutatesCohort()

    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
        provider_sessions=provider_sessions,
        cohort=lambda project_key: (live_cohort[0], live_cohort[1]),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    thread = await merger.ensure_thread("demo")

    [receipt] = provider_sessions.for_seat(thread.thread_id, 1)
    assert receipt.experiment_id == "exp-before-launch"
    assert receipt.variant_id == "variant-before-launch"


@pytest.mark.asyncio
async def test_crash_recovery_uses_the_durably_frozen_launch_never_the_live_cohort(
    database: Database,
) -> None:
    """INFRA-215 Slice A (hardened per re-review of 858a92b):
    ``_create`` durably freezes the pre-launch cohort/software-revision
    (keyed by thread_id) in the SAME transaction as the
    'creating' -> 'configuring' state transition. A crash strictly
    AFTER that transaction commits but BEFORE ``_finish_configuration``
    completes must not let a LATER recovery call -- in a genuinely
    different process, with its own different live cohort resolver and
    software revision -- substitute those live values: the receipt
    must carry EITHER the original frozen values, or none at all,
    never the post-launch/recovering-process values."""

    project = _demo_project()
    rpc = FakeRpc()
    provider_sessions = ProviderSessionReceipts(database, EventStore(database))

    crashed_merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        provider_sessions=provider_sessions,
        cohort=lambda project_key: ("exp-original", "variant-original"),
        software_revision="1111222233334444555566667777888899990000",
    )

    async def crash(project_key: str, thread_id: str) -> None:
        raise RuntimeError("simulated crash before finish_configuration")

    # Simulate a crash strictly AFTER ``thread/start`` succeeded and the
    # 'creating' -> 'configuring' transaction (which durably freezes the
    # cohort/revision) committed, but BEFORE this exact call's own
    # ``_finish_configuration`` ever runs.
    crashed_merger._finish_configuration = crash  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashed_merger.ensure_thread("demo")

    channel = crashed_merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "configuring"
    assert channel.thread_id == "thr_demo"

    # A restarted process: a genuinely NEW CodexMerger instance, with a
    # DIFFERENT live cohort resolver and a DIFFERENT software revision,
    # completing configuration for the channel the crashed process left
    # stuck.
    recovering_merger = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        provider_sessions=provider_sessions,
        cohort=lambda project_key: ("exp-mutated", "variant-mutated"),
        software_revision="aaaabbbbccccddddeeeeffff0000111122223333",
    )

    thread = await recovering_merger.ensure_thread("demo")
    assert thread.thread_id == "thr_demo"

    recovered = crashed_merger.read_channel("demo")
    assert recovered is not None
    assert recovered.state == "ready"

    # The durable freeze record survives the crash (it was committed in
    # the SAME transaction as the 'configuring' state transition,
    # before the simulated crash), so the recovery path here always
    # finds and trusts it -- the receipt is recorded with the ORIGINAL
    # frozen values, never the recovering process's own live cohort/
    # software revision. A genuinely lost/corrupted freeze record (not
    # exercised by this crash scenario) would instead omit the receipt
    # entirely -- see ``test_finish_configuration_omits_receipt_when_no_
    # frozen_launch_record_exists`` -- but never substitutes a live
    # value either way.
    [receipt] = provider_sessions.for_seat("thr_demo", 1)
    assert receipt.experiment_id == "exp-original"
    assert receipt.variant_id == "variant-original"
    assert receipt.software_revision == "1111222233334444555566667777888899990000"


@pytest.mark.asyncio
async def test_finish_configuration_omits_receipt_when_no_frozen_launch_record_exists(
    database: Database,
) -> None:
    """A channel found stuck ``configuring`` with NO durable
    ``provider_session.launch_frozen`` record at all (a channel from
    before this feature existed, or a genuinely lost/corrupted freeze)
    must never substitute a live-resolved cohort/revision -- the
    receipt is omitted entirely (fail-open), while the thread still
    becomes ready normally."""

    project = _demo_project()
    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, "
            "integration_branch, created_at, updated_at"
            ") VALUES ('demo', 'thr_demo', 0, 'configuring', ?, ?, ?)",
            (project.integration_branch, stamp, stamp),
        )

    provider_sessions = ProviderSessionReceipts(database, EventStore(database))
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        provider_sessions=provider_sessions,
        cohort=lambda project_key: ("exp-live", "variant-live"),
        software_revision="4444555566667777888899990000111122223333",
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert provider_sessions.for_seat("thr_demo", 1) == []


class _SnapshotSwappedForOneRead:
    """Returns the REAL bound snapshot on every ``snapshot()`` read
    EXCEPT the second -- ``_finish_configuration``'s own ordering reads
    it once in ``_set_goal`` (must stay real: the launch itself must be
    unaffected), once in this class's new pre-receipt origin
    resolution (swapped: this is the read under test), and once more in
    ``deliver_contract`` (must ALSO stay real: fail-open means the rest
    of the launch proceeds normally even though the receipt is
    omitted). Simulates the bound content changing out from under the
    receipt boundary for exactly the read that matters, proving the
    ALL-OR-NOTHING check catches it independently rather than trusting
    an earlier or later read.
    """

    def __init__(self, inner: RolePackageStore) -> None:
        self._inner = inner
        self._reads = 0

    def bound(self, seat_id: str, generation: int) -> Any:
        return self._inner.bound(seat_id, generation)

    def operative(self, seat_id: str, generation: int) -> Any:
        return self._inner.operative(seat_id, generation)

    def adopt_continuation_in(
        self, connection: Any, seat_id: str, generation: int, snapshot: Any
    ) -> Any:
        # INFRA-304 (Sol correction ce7bed08): the adoption's own
        # bounded package transition. Delegated unchanged -- this double
        # only ever tampers with a ``snapshot()`` READ.
        return self._inner.adopt_continuation_in(
            connection, seat_id, generation, snapshot
        )

    def store_in(self, connection: Any, snapshot: Any) -> Any:
        # INFRA-304: ``record_contract_delivered`` persists the exact
        # package it delivered through the caller's own transaction.
        # Delegated unchanged -- this double only ever tampers with a
        # ``snapshot()`` READ.
        return self._inner.store_in(connection, snapshot)

    def snapshot(self, content_hash: str) -> Any:
        self._reads += 1
        real = self._inner.snapshot(content_hash)
        if real is None or self._reads != 2:
            return real
        return RolePackageSnapshot(
            package_id=real.package_id,
            role=real.role,
            content_hash=real.content_hash,
            canonical_json='{"schema":1,"instructions":"tampered"}',
        )


@pytest.mark.asyncio
async def test_origin_hash_mismatch_at_the_receipt_boundary_omits_the_receipt(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-215 Slice A (hardened per independent review of d5d44af):
    origin resolution is ALL-OR-NOTHING. A content change detected only
    at the receipt boundary (not caught by the earlier, independent
    ``_resolve_bound_contract`` check) must omit the receipt entirely --
    fail-open for the launch (the thread still becomes ready), never a
    partial/untrustworthy receipt."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path, project, RoleBindingOverride(model="gpt-5.7-v1")
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    provider_sessions = ProviderSessionReceipts(database, EventStore(database))
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=_SnapshotSwappedForOneRead(store),
        provider_sessions=provider_sessions,
    )

    thread = await merger.ensure_thread("demo")

    # Fail-open for the launch: the thread is ready regardless.
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    # But no receipt at all -- never a partial/untrustworthy one.
    assert provider_sessions.for_seat(thread.thread_id, 1) == []


@pytest.mark.asyncio
async def test_a_failing_provider_sessions_collaborator_never_breaks_ensure_thread(
    database: Database, rpc: FakeRpc
) -> None:
    class ExplodingProviderSessions:
        def record(self, **kwargs: object) -> None:
            raise RuntimeError("boom")

    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": _demo_project()},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        provider_sessions=ExplodingProviderSessions(),
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"


class _MissingSnapshotStore:
    """Wraps a real ``RolePackageStore`` but reports every snapshot
    missing while leaving ``bound`` untouched.

    Stands in for ``role_package_snapshots`` losing a row whose
    ``seat_package_bindings`` row still exists -- the schema's own
    foreign key (migration 0066) makes that combination unreachable via
    ordinary SQL from a single connection, so this simulates whatever
    out-of-band corruption could still produce it (a partial restore,
    cross-database drift, manual surgery).
    """

    def __init__(self, inner: RolePackageStore) -> None:
        self._inner = inner

    def bound(self, seat_id: str, generation: int) -> Any:
        return self._inner.bound(seat_id, generation)

    def operative(self, seat_id: str, generation: int) -> Any:
        return self._inner.operative(seat_id, generation)

    def snapshot(self, content_hash: str) -> Any:
        return None


@pytest.mark.asyncio
async def test_existing_binding_with_missing_snapshot_refuses(
    database: Database, tmp_path: Path
) -> None:
    """A ``seat_package_bindings`` row exists (a durable promise) but its
    snapshot cannot be read back: fail closed, never fall back to the
    source file or the live configured binding."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(model="gpt-5.7-v1", goal="v1 goal text."),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    await merger.ensure_thread("demo")
    channel = merger.read_channel("demo")
    assert channel is not None

    lossy_merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_store=_MissingSnapshotStore(store),
    )

    with pytest.raises(MergerPackageIntegrityLost, match="snapshot_missing"):
        await lossy_merger.ensure_thread("demo")

    # No side effects: the channel row is exactly as it was.
    unchanged = merger.read_channel("demo")
    assert unchanged == channel


@pytest.mark.asyncio
async def test_corrupt_canonical_json_refuses(
    database: Database, tmp_path: Path
) -> None:
    """The bound snapshot's ``canonical_json`` no longer parses to the
    expected shape: fail closed."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(model="gpt-5.7-v1", goal="v1 goal text."),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    await merger.ensure_thread("demo")
    channel = merger.read_channel("demo")
    assert channel is not None

    # Corrupt the stored JSON in place, but keep the row's own
    # ``content_hash`` column pointing at it (as it always does after a
    # direct row edit) -- the payload just no longer parses.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = 'not json'"
        )

    with pytest.raises(MergerPackageIntegrityLost, match="snapshot_unparseable"):
        await merger.ensure_thread("demo")

    unchanged = merger.read_channel("demo")
    assert unchanged == channel


@pytest.mark.asyncio
async def test_hash_mismatch_refuses(database: Database, tmp_path: Path) -> None:
    """The bound snapshot's content no longer hashes to its own bound
    ``content_hash`` (bit-rot / tampering): fail closed."""

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "codex-merger.md").write_text(
        "# v1 contract\n", encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(model="gpt-5.7-v1", goal="v1 goal text."),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )
    rpc = FakeRpc()
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )

    await merger.ensure_thread("demo")
    channel = merger.read_channel("demo")
    assert channel is not None

    # Tamper with the stored JSON's CONTENT while it still parses --
    # its sha256 no longer equals the row's own content_hash column.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = "
            "'{\"schema\":1,\"instructions\":\"tampered\"}'"
        )

    with pytest.raises(MergerPackageIntegrityLost, match="hash_mismatch"):
        await merger.ensure_thread("demo")

    unchanged = merger.read_channel("demo")
    assert unchanged == channel


def test_contract_aware_delivery_exposes_the_owner_path_of_its_inner_delivery() -> None:
    # INFRA-223: the turn service reads the desktop owner adapter through
    # this wrapper, so the facts must pass through unchanged.
    import types

    from hermes_orchestrator.codex_merger import ContractAwareDelivery

    inner = types.SimpleNamespace(owner_endpoint_available=False, _owner_start=None)
    wrapper = ContractAwareDelivery(merger=types.SimpleNamespace(), inner=inner)  # type: ignore[arg-type]
    assert wrapper.owner_endpoint_available is False
    assert wrapper._owner_start is None
    owner = object()
    inner = types.SimpleNamespace(owner_endpoint_available=True, _owner_start=owner)
    wrapper = ContractAwareDelivery(merger=types.SimpleNamespace(), inner=inner)  # type: ignore[arg-type]
    assert wrapper.owner_endpoint_available is True
    assert wrapper._owner_start is owner


# --- INFRA-187: explicit uncertain -> ready recovery ------------------


@dataclass(frozen=True, slots=True)
class _FakeThreadActivity:
    """Stand-in for ``codex_desktop_ipc.ThreadActivity``."""

    owner_client_id: str | None
    active: bool | None


class _FakeOwnerProbe:
    """Fake ``OwnerActivityProbe`` -- optionally runs a hook before
    returning, so a test can simulate a concurrent mutation landing
    between the recovery's pre-write verification and its CAS write."""

    def __init__(
        self,
        activity: _FakeThreadActivity,
        *,
        before_return: Any = None,
    ) -> None:
        self._activity = activity
        self._before_return = before_return
        self.calls: list[str] = []

    async def thread_activity(self, thread_id: str) -> _FakeThreadActivity:
        self.calls.append(thread_id)
        if self._before_return is not None:
            self._before_return()
        return self._activity

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        self.calls.append(thread_id)
        if self._before_return is not None:
            self._before_return()
        return OwnerThreadIdentity(
            self._activity.owner_client_id,
            self._activity.active,
            thread_id if self._activity.owner_client_id is not None else None,
            MERGER_MODEL if self._activity.owner_client_id is not None else None,
            MERGER_PROVIDER if self._activity.owner_client_id is not None else None,
        )


async def _make_uncertain_channel(
    merger: CodexMerger,
    rpc: FakeRpc,
    database: Database,
    *,
    thread_id: str = "thr_stored",
    generation: int = 2,
) -> None:
    """Reproduce the live shape: a proven-Sol ``ready`` channel CAS'd to
    ``uncertain`` by the existing failed-read path (``_resume_current``),
    exactly like the live 2026-09-07 05:24:40Z incident."""

    stored_thread(
        database,
        thread_id=thread_id,
        generation=generation,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))
    with pytest.raises(MergerThreadUncertain, match="operator"):
        await merger.ensure_thread("demo")
    assert (
        database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )
    rpc.clear_failures()
    rpc.requests.clear()


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_recovers_via_the_owner_probe(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """The success path (live 2026-09-07 incident, generation-140
    split-transport correction): an owner-routed activity snapshot
    reporting the exact task loaded and idle is the SOLE proof needed --
    a stdio ``thread/read`` reporting the desktop-owned task
    ``notLoaded`` is not authoritative here and is never even
    consulted."""

    await _make_uncertain_channel(merger, rpc, database)
    # A split-transport App Server would report this desktop-owned task
    # notLoaded; ``resolve_uncertain_channel`` must never ask at all.
    rpc.respond(
        "thread/read",
        {"thread": {"id": "thr_stored", "status": {"type": "notLoaded"}}},
    )
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))

    channel = await merger.resolve_uncertain_channel(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=2,
        owner_probe=probe,
    )

    assert channel.state == "ready"
    assert channel.thread_id == "thr_stored"
    assert channel.generation == 2
    assert probe.calls == ["thr_stored"]
    assert "thread/read" not in rpc.methods
    assert "thread/resume" not in rpc.methods
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_when_not_uncertain(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        state="ready",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert excinfo.value.reason == "not_uncertain"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_on_identity_drift(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)

    with pytest.raises(ChannelRecoveryRefused) as wrong_thread:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_other",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert wrong_thread.value.reason == "identity_drift"

    with pytest.raises(ChannelRecoveryRefused) as wrong_generation:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=99,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert wrong_generation.value.reason == "identity_drift"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_on_model_mismatch(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        state="uncertain",
        generation=2,
        model="gpt-other",
        provider=MERGER_PROVIDER,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert excinfo.value.reason == "model_mismatch"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_a_null_legacy_model(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # A legacy pre-migration channel (NULL model/provider) is unproven,
    # never reconciled by this recovery path.
    stored_thread(database, state="uncertain", generation=2)

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert excinfo.value.reason == "model_mismatch"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_without_chatgpt_auth(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)
    rpc.respond("account/read", {"account": {"type": "apikey"}})

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert excinfo.value.reason == "auth_required"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_auth_that_lapses_during_the_probe(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # Delayed-review correction: auth was checked (and eligible) BEFORE
    # the owner-probe await -- that stale pre-probe result must never
    # authorize readiness on its own. Here auth flips ineligible from
    # inside the owner probe's own await, so the SECOND, post-probe
    # check (the final external proof, immediately before the CAS
    # transaction opens) must catch it and refuse -- zero row change.
    await _make_uncertain_channel(merger, rpc, database)

    def _auth_lapses() -> None:
        rpc.respond("account/read", {"account": {"type": "apikey"}})

    probe = _FakeOwnerProbe(
        _FakeThreadActivity("win-1", False), before_return=_auth_lapses
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=probe,
        )
    assert excinfo.value.reason == "auth_required"
    assert rpc.methods.count("account/read") == 2
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_without_an_owner_probe(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=None,
        )
    assert excinfo.value.reason == "no_owner_probe"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_with_no_owner(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity(None, None)),
        )
    assert excinfo.value.reason == "no_owner"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_with_no_activity_snapshot(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # An owner exists but has no live snapshot (``active is None``) --
    # fails closed exactly like no owner at all.
    await _make_uncertain_channel(merger, rpc, database)

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", None)),
        )
    assert excinfo.value.reason == "no_owner"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_while_the_turn_is_active(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", True)),
        )
    assert excinfo.value.reason == "no_owner"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_when_reviewer_is_held(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    await _make_uncertain_channel(merger, rpc, database)
    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', 'evt-held-1', 'FABLE_READY', 'ENG-1', "
            f"'{'a' * 40}', '{'b' * 40}', 'ENG-1-branch', "
            "'/manifests/held.json', "
            f"'{'c' * 64}', 0, 0, 0, 0, 0, 'delivered', 'thr_stored', 2, "
            "NULL, NULL, 0, ?, ?)",
            (stamp, stamp),
        )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        )
    assert excinfo.value.reason == "reviewer_held"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


def _insert_held_wake(
    database: Database,
    *,
    event_id: str,
    issue_id: str,
    state: str,
    thread_id: str | None,
    generation: int | None,
) -> str:
    """Insert one raw ``wake_deliveries`` row and return its candidate sha."""

    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    candidate_sha = hashlib.sha256(event_id.encode()).hexdigest()[:40]
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', ?, 'FABLE_READY', ?, ?, "
            f"'{'b' * 40}', 'branch', '/manifests/x.json', "
            f"'{'c' * 64}', 0, 0, 0, 0, 0, ?, ?, ?, NULL, NULL, 0, ?, ?)",
            (
                event_id,
                issue_id,
                candidate_sha,
                state,
                thread_id,
                generation,
                stamp,
                stamp,
            ),
        )
    return candidate_sha


def _seed_lease(
    database: Database,
    *,
    issue_id: str,
    writer_role: str,
    writer_ref: str | None,
    submitted_candidate_sha: str | None,
    state: str = "active",
) -> None:
    """Insert one raw LIVE ``worktree_leases`` row for the held-event
    ownership-invariant tests -- deliberately bypassing
    :class:`WorktreeLeases` so the writer fields can be set directly."""

    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, writer_role, "
            "writer_ref, writer_generation, submitted_candidate_sha, "
            "acquired_at, updated_at) VALUES "
            "(?, 'demo', ?, '/repo', ?, 'feature', 'origin', ?, ?, ?, 1, "
            "?, ?, ?)",
            (
                f"lease-{issue_id.lower()}",
                issue_id,
                f"/repo/wt-{issue_id.lower()}",
                state,
                writer_role,
                writer_ref,
                submitted_candidate_sha,
                stamp,
                stamp,
            ),
        )


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_permits_the_exact_bound_held_event(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # generation-140 correction: a wake genuinely delivered/admitted and
    # bound to this exact thread/generation is the in-progress candidate
    # itself, not a conflicting holder -- recovery must not refuse over
    # it when the caller identifies it as ``expected_held_event_id`` AND
    # its issue's live worktree lease proves the SAME existing ownership
    # invariant a held candidate must already satisfy: writer is exactly
    # this channel, and the lease's candidate still matches the event's.
    await _make_uncertain_channel(merger, rpc, database)
    sha = _insert_held_wake(
        database,
        event_id="evt-held-1",
        issue_id="ENG-1",
        state="delivered",
        thread_id="thr_stored",
        generation=2,
    )
    _seed_lease(
        database,
        issue_id="ENG-1",
        writer_role="sol",
        writer_ref="thr_stored:2",
        submitted_candidate_sha=sha,
    )

    channel = await merger.resolve_uncertain_channel(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=2,
        owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
        expected_held_event_id="evt-held-1",
    )

    assert channel.state == "ready"
    # The held wake and its lease are untouched -- recovery only ever
    # writes the reviewer_channels row.
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-held-1'"
    ) == "delivered"
    assert database.scalar(
        "SELECT writer_role FROM worktree_leases WHERE issue_id = 'ENG-1'"
    ) == "sol"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_still_refuses_a_different_held_event(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # The exemption is scoped to the EXACT bound event -- any other held
    # event (wrong id, wrong binding) still refuses.
    await _make_uncertain_channel(merger, rpc, database)
    sha1 = _insert_held_wake(
        database,
        event_id="evt-held-1",
        issue_id="ENG-1",
        state="delivered",
        thread_id="thr_stored",
        generation=2,
    )
    _seed_lease(
        database,
        issue_id="ENG-1",
        writer_role="sol",
        writer_ref="thr_stored:2",
        submitted_candidate_sha=sha1,
    )
    sha2 = _insert_held_wake(
        database,
        event_id="evt-other-2",
        issue_id="ENG-2",
        state="admitted",
        thread_id="thr_stored",
        generation=2,
    )
    _seed_lease(
        database,
        issue_id="ENG-2",
        writer_role="sol",
        writer_ref="thr_stored:2",
        submitted_candidate_sha=sha2,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
            # Naming ENG-2's event -- but ENG-1's is the one actually
            # blocking, and it does not match, so the block stands.
            expected_held_event_id="evt-held-1",
        )
    assert excinfo.value.reason == "reviewer_held"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_a_held_event_with_the_wrong_generation(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # A caller-supplied id that does NOT match the exact binding -- here,
    # a wrong generation -- is never exempted. Isolated fixture with
    # EXACTLY ONE held event (of the wrong generation) so no earlier
    # held row could predetermine this refusal: the "held" lookup
    # itself must fail to match on generation, leaving this row
    # unexempted and thus the sole cause of ``reviewer_held``.
    await _make_uncertain_channel(merger, rpc, database)
    sha = _insert_held_wake(
        database,
        event_id="evt-wrong-gen",
        issue_id="ENG-3",
        state="delivered",
        thread_id="thr_stored",
        generation=1,
    )
    _seed_lease(
        database,
        issue_id="ENG-3",
        writer_role="sol",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=sha,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
            expected_held_event_id="evt-wrong-gen",
        )
    assert excinfo.value.reason == "reviewer_held"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_a_held_event_with_a_stale_writer_ref(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # Ownership-invariant regression (a): the held event is genuinely
    # delivered/admitted and bound to the exact expected thread/
    # generation, but its issue's LIVE lease writer_ref names a
    # different task/generation (stale -- e.g. a prior channel
    # generation) -- the exemption must not apply.
    await _make_uncertain_channel(merger, rpc, database)
    sha = _insert_held_wake(
        database,
        event_id="evt-held-1",
        issue_id="ENG-1",
        state="delivered",
        thread_id="thr_stored",
        generation=2,
    )
    _seed_lease(
        database,
        issue_id="ENG-1",
        writer_role="sol",
        writer_ref="thr_stored:1",  # stale: an earlier generation
        submitted_candidate_sha=sha,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
            expected_held_event_id="evt-held-1",
        )
    assert excinfo.value.reason == "reviewer_held"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_a_held_event_returned_to_fable(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # Ownership-invariant regression (b): the lease's writer has already
    # been returned to fable (a settlement raced ahead of this
    # recovery) -- the exemption must not apply even though the wake row
    # itself still reads delivered/admitted and correctly bound.
    await _make_uncertain_channel(merger, rpc, database)
    sha = _insert_held_wake(
        database,
        event_id="evt-held-1",
        issue_id="ENG-1",
        state="delivered",
        thread_id="thr_stored",
        generation=2,
    )
    _seed_lease(
        database,
        issue_id="ENG-1",
        writer_role="fable",
        writer_ref=None,
        submitted_candidate_sha=None,
    )

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=_FakeOwnerProbe(_FakeThreadActivity("win-1", False)),
            expected_held_event_id="evt-held-1",
        )
    assert excinfo.value.reason == "reviewer_held"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "uncertain"
    assert (
        sha
        != database.scalar(
            "SELECT submitted_candidate_sha FROM worktree_leases "
            "WHERE issue_id = 'ENG-1'"
        )
    )


@pytest.mark.asyncio
async def test_resolve_uncertain_channel_refuses_on_cas_drift(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    # A concurrent replacement lands between the pre-write verification
    # (including the owner probe's own await) and the final CAS: the
    # hook runs from inside the owner probe, the last await before the
    # write transaction opens.
    await _make_uncertain_channel(merger, rpc, database)

    def _replace_concurrently() -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET state = 'replacing', "
                "generation = 3, updated_at = ? "
                "WHERE project_key = 'demo'",
                (datetime(2026, 9, 7, tzinfo=UTC).isoformat(),),
            )

    probe = _FakeOwnerProbe(
        _FakeThreadActivity("win-1", False), before_return=_replace_concurrently
    )

    with pytest.raises(StaleChannelError) as excinfo:
        await merger.resolve_uncertain_channel(
            "demo",
            expected_thread_id="thr_stored",
            expected_generation=2,
            owner_probe=probe,
        )
    assert getattr(excinfo.value, "reason", None) == "cas_drift"
    row = database.execute(
        "SELECT state, generation FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ).fetchone()
    assert (row["state"], row["generation"]) == ("replacing", 3)


# --- INFRA-187: shared owner-aware ensure_thread wrapper ---------------


class _RaisingOwnerProbe:
    """Owner probe whose ``thread_activity`` always raises."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls: list[str] = []

    async def thread_activity(self, thread_id: str) -> Any:
        self.calls.append(thread_id)
        raise self._error

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        self.calls.append(thread_id)
        raise self._error


class _IdentityOwnerProbe(_FakeOwnerProbe):
    def __init__(
        self,
        identity: OwnerThreadIdentity,
        *,
        before_identity_return: Any = None,
    ) -> None:
        super().__init__(_FakeThreadActivity(identity.owner_client_id, identity.active))
        self._identity = identity
        self._before_identity_return = before_identity_return
        self.identity_calls: list[str] = []

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        self.identity_calls.append(thread_id)
        if self._before_identity_return is not None:
            self._before_identity_return()
        return self._identity


class _RaisingIdentityOwnerProbe(_FakeOwnerProbe):
    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        raise RuntimeError(f"identity unavailable for {thread_id}")


def _channel_row(database: Database) -> tuple[str, int]:
    row = database.execute(
        "SELECT state, generation FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ).fetchone()
    return (str(row["state"]), int(row["generation"]))


@pytest.mark.asyncio
async def test_owner_aware_leaves_ready_channel_untouched_on_conclusive_idle(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Mirrors ``cli.py``'s ``_start_merge_flow``: a resolved owner
    reporting ``active is False`` is the sole authority -- the
    standalone ``thread/read`` is never even consulted, even though it
    would report this desktop-owned thread ``notLoaded``."""

    stored_thread(
        database,
        thread_id="thr_stored",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    before = _channel_row(database)

    result = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == ["thr_stored"]
    assert rpc.requests == []
    assert _channel_row(database) == before == ("ready", 2)
    assert getattr(result, "thread_id", None) == "thr_stored"
    assert getattr(result, "state", None) == "ready"


@pytest.mark.asyncio
async def test_owner_aware_proves_a_migration_null_identity_from_owner_snapshot(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, thread_id="thr_stored", generation=2)
    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr_stored", MERGER_MODEL, MERGER_PROVIDER
        )
    )

    result = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.identity_calls == ["thr_stored"]
    assert probe.calls == []
    assert rpc.requests == []
    assert getattr(result, "state", None) == "ready"
    assert merger.model_proven("demo") is True
    channel = merger.read_channel("demo")
    assert channel is not None
    assert (channel.model, channel.provider) == (MERGER_MODEL, MERGER_PROVIDER)


@pytest.mark.asyncio
async def test_owner_aware_rejects_migration_null_identity_on_owner_drift(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, thread_id="thr_stored", generation=2)
    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr_stored", "gpt-6-astra", MERGER_PROVIDER
        )
    )

    with pytest.raises(MergerModelMismatch, match="gpt-6-astra"):
        await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert rpc.requests == []
    assert _channel_row(database) == ("uncertain", 2)
    assert merger.model_proven("demo") is False


@pytest.mark.asyncio
async def test_owner_aware_leaves_unproven_channel_unchanged_when_probe_raises(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, thread_id="thr_stored", generation=2)
    probe = _RaisingIdentityOwnerProbe(_FakeThreadActivity("win-1", False))

    with pytest.raises(MergerThreadUncertain, match="unavailable"):
        await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert rpc.requests == []
    # INFRA-401: missing evidence fails closed WITHOUT flipping the row.
    assert _channel_row(database) == ("ready", 2)


@pytest.mark.asyncio
async def test_owner_aware_identity_proof_refuses_a_concurrent_channel_change(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, thread_id="thr_stored", generation=2)

    def replace_channel() -> None:
        database.execute(
            "UPDATE reviewer_channels SET state = 'replacing', generation = 3 "
            "WHERE project_key = 'demo'"
        )

    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr_stored", MERGER_MODEL, MERGER_PROVIDER
        ),
        before_identity_return=replace_channel,
    )

    with pytest.raises(StaleChannelError, match="changed while"):
        await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert rpc.requests == []
    assert _channel_row(database) == ("replacing", 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_proven", [False, True])
async def test_owner_aware_reproves_a_concurrent_ready_replacement(
    merger: CodexMerger,
    rpc: FakeRpc,
    database: Database,
    initially_proven: bool,
) -> None:
    stored_thread(
        database,
        thread_id="thr_old",
        generation=2,
        model=MERGER_MODEL if initially_proven else None,
        provider=MERGER_PROVIDER if initially_proven else None,
        model_verified_at=(
            datetime(2026, 8, 1, tzinfo=UTC).isoformat()
            if initially_proven
            else None
        ),
    )

    class ReplacingProbe:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
            self.calls.append(thread_id)
            if len(self.calls) == 1:
                stamp = datetime(2026, 8, 2, tzinfo=UTC).isoformat()
                database.execute(
                    "UPDATE reviewer_channels SET thread_id = 'thr_new', "
                    "generation = 3, state = 'ready', model = ?, provider = ?, "
                    "model_verified_at = ?, updated_at = ? "
                    "WHERE project_key = 'demo'",
                    (MERGER_MODEL, MERGER_PROVIDER, stamp, stamp),
                )
            return OwnerThreadIdentity(
                "win-1", False, thread_id, MERGER_MODEL, MERGER_PROVIDER
            )

    probe = ReplacingProbe()

    result = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == ["thr_old", "thr_new"]
    assert rpc.requests == []
    assert getattr(result, "thread_id", None) == "thr_new"
    assert getattr(result, "generation", None) == 3


@pytest.mark.asyncio
async def test_owner_aware_leaves_ready_channel_unchanged_when_probe_raises(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        thread_id="thr_stored",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    probe = _RaisingOwnerProbe(RuntimeError("owner ipc unavailable"))

    with pytest.raises(MergerThreadUncertain, match="unavailable"):
        await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == ["thr_stored"]
    assert rpc.requests == []
    # INFRA-401: missing evidence fails closed WITHOUT flipping the row.
    assert _channel_row(database) == ("ready", 2)


@pytest.mark.asyncio
async def test_owner_aware_leaves_ready_channel_unchanged_when_no_owner(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        thread_id="thr_stored",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    probe = _FakeOwnerProbe(_FakeThreadActivity(None, None))

    with pytest.raises(MergerThreadUncertain, match="inconclusive"):
        await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == ["thr_stored"]
    assert rpc.requests == []
    # INFRA-401: missing evidence fails closed WITHOUT flipping the row.
    assert _channel_row(database) == ("ready", 2)


@pytest.mark.asyncio
async def test_owner_aware_keeps_matching_ready_channel_while_turn_active(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        thread_id="thr_stored",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    before = _channel_row(database)
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", True))

    result = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == ["thr_stored"]
    assert rpc.requests == []
    assert _channel_row(database) == before == ("ready", 2)
    assert getattr(result, "thread_id", None) == "thr_stored"


@pytest.mark.asyncio
async def test_owner_aware_delegates_when_adapter_has_no_owner_probe(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """No owner-routed adapter at all: the standalone ``ensure_thread``
    path runs exactly as it always has."""

    stored_thread(database)

    thread = await merger.ensure_thread_owner_aware("demo", owner_probe=None)

    assert thread.thread_id == "thr_stored"
    assert rpc.methods == ["account/read", "thread/read", "thread/goal/set"]


@pytest.mark.asyncio
async def test_owner_aware_delegates_when_channel_missing(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A brand-new project has no channel yet: even with a callable
    owner probe on the adapter, there is nothing 'ready' to protect from
    re-probing, so this creates the thread exactly like ``ensure_thread``."""

    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))

    thread = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == []
    assert thread.thread_id == "thr_demo"
    assert "thread/start" in rpc.methods


@pytest.mark.asyncio
async def test_owner_aware_delegates_when_channel_configuring(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(database, state="configuring", thread_id="thr_stored")
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))

    thread = await merger.ensure_thread_owner_aware("demo", owner_probe=probe)

    assert probe.calls == []
    assert thread.thread_id == "thr_stored"
    assert database.scalar(
        "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
    ) == "ready"


@pytest.mark.asyncio
async def test_owner_aware_rejects_drift_after_a_previous_identity_proof(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    stored_thread(
        database,
        thread_id="thr_stored",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
    )
    rpc.fail("thread/read", CodexRequestFailed("thread/read", -32600))
    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr_stored", "gpt-6-astra", MERGER_PROVIDER
        )
    )

    with pytest.raises(MergerModelMismatch, match="gpt-6-astra"):
        await merger.ensure_thread_owner_aware(
            "demo", owner_probe=probe
        )

    assert probe.identity_calls == ["thr_stored"]
    assert rpc.requests == []
    assert _channel_row(database) == ("uncertain", 2)


# -- CI-repair wakes (INFRA-249 Part A, deliverable A3) --------------------


def _ci_packet(
    *,
    required_correction: str = "fix the failing job",
    evidence: str = "merge deadbeef: circleci failed",
) -> CorrectionPacket:
    return CorrectionPacket(
        severity="Critical",
        repository="j-paterson/demo",
        branch="feature/eng-9",
        pr_number=42,
        reviewed_sha="1" * 40,
        evidence=evidence,
        acceptance_criterion="CircleCI workflows succeed on the integration branch",
        required_correction=required_correction,
        required_tests=("CircleCI: re-run the failed workflow to success",),
    )


def _ready_ci_channel(
    database: Database, *, thread_id: str = "thr_stored", generation: int = 1
) -> None:
    """Seed the project's ready reviewer channel the delivered CAS binds to."""

    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM reviewer_channels WHERE project_key = 'demo'"
        )
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES ('demo', ?, ?, 'ready', ?, ?)",
            (thread_id, generation, stamp, stamp),
        )


def _claimed(
    merger: CodexMerger,
    merge_sha: str,
    *,
    thread_id: str = "thr_stored",
    generation: int = 1,
) -> str:
    """Take the exclusive delivery claim AND record the dispatch receipt a
    completion requires (operator review: completion is only ever the
    completion of the exact receipted dispatch)."""

    token = merger.claim_ci_repair_delivery("demo", merge_sha)
    assert token is not None
    assert merger.record_ci_repair_dispatch(
        "demo",
        merge_sha,
        token=token,
        dispatch_key=f"ci-repair:{merge_sha}",
        thread_id=thread_id,
        generation=generation,
    )
    return token


def _key(merge_sha: str) -> str:
    return f"ci-repair:{merge_sha}"


def _ci_repair_events(database: Database) -> list[Any]:
    return [
        record
        for record in EventStore(database).list_after(0)
        if record.aggregate_type == "ci_repair"
    ]


def _seed_failed_merge(
    database: Database,
    *,
    merge_sha: str,
    repository: str,
    pr_number: int,
    candidate_branch: str,
    candidate_sha: str,
    project_key: str = "demo",
    integration_branch: str = "main",
) -> None:
    """Seed a matching ``ci_merge_ledger`` row in state ``'failed'``.

    INFRA-375 (Sol correction 558fe7f6, PACKET 5): ``register_ci_repair``
    now re-proves the exact live failed-item identity against
    ``ci_merge_ledger`` before it ever inserts a fresh wake (see
    ``CodexMerger.register_ci_repair``), so every unit test below that
    registers a wake for the FIRST time against a given identity must
    first seed the exact matching ledger row this helper writes --
    mirroring what a real ``CiWindow`` failure durably records
    (``test_retire_ci_repair_refuses_failure_discovered_after_snapshot``
    drives that real ``CiWindow`` path directly instead, for the one
    test that is specifically about the ledger snapshot race itself)."""

    stamp = "2026-08-27T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger("
            "project_key, merge_sha, repository, pr_number, "
            "integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 'failed', 'seeded for test', "
            "NULL, ?, ?)",
            (
                project_key,
                merge_sha,
                repository,
                pr_number,
                integration_branch,
                candidate_sha,
                candidate_branch,
                stamp,
                stamp,
            ),
        )


def test_register_ci_repair_is_idempotent_with_exactly_one_event(
    merger: CodexMerger, database: Database
) -> None:
    merge_sha = "a" * 40
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha=merge_sha,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )

    first = merger.register_ci_repair(
        "demo",
        merge_sha=merge_sha,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    replay = merger.register_ci_repair(
        "demo",
        merge_sha=merge_sha,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )

    assert first == replay
    assert first.state == "pending"
    assert first.packet == packet
    events = _ci_repair_events(database)
    assert len(events) == 1
    assert events[0].event_type == "ci_repair.registered"
    assert events[0].aggregate_id == merge_sha
    assert events[0].payload == {
        "project_key": "demo",
        "pr_number": 42,
        "candidate_sha": "1" * 40,
        "candidate_branch": "feature/eng-9",
    }


def test_ci_repair_accessors_scope_by_state_and_creation_order(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    _seed_failed_merge(
        database,
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
    )
    first = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    second = merger.register_ci_repair(
        "demo",
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
        packet=packet,
    )
    _ready_ci_channel(database)
    merger.mark_ci_repair_delivered(
        "demo",
        second.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=_claimed(merger, second.merge_sha),
        dispatch_key=_key(second.merge_sha),
    )

    assert merger.pending_ci_repairs("demo") == (first,)
    delivered = merger.delivered_ci_repairs("demo")
    assert len(delivered) == 1
    assert delivered[0].merge_sha == second.merge_sha
    assert delivered[0].state == "delivered"
    assert merger.ci_repair_wake("demo", "c" * 40) is None


def test_mark_ci_repair_delivered_cas_records_thread_and_generation(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )

    _ready_ci_channel(database, thread_id="thr_stored", generation=3)
    token = _claimed(merger, registered.merge_sha, generation=3)
    ok = merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=3,
        token=token,
        dispatch_key=_key(registered.merge_sha),
    )

    assert ok is True
    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row.state == "delivered"
    assert row.thread_id == "thr_stored"
    assert row.generation == 3
    assert row.attempts == 1
    assert row.claim_token is None and row.claim_expires_at is None
    events = _ci_repair_events(database)
    assert [record.event_type for record in events] == [
        "ci_repair.registered",
        "ci_repair.delivery_claimed",
        "ci_repair.dispatch_attempted",
        "ci_repair.delivered",
    ]


def test_mark_ci_repair_delivered_refuses_when_not_pending(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    _ready_ci_channel(database)
    assert merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=_claimed(merger, registered.merge_sha),
        dispatch_key=_key(registered.merge_sha),
    )
    delivered = merger.ci_repair_wake("demo", registered.merge_sha)
    events_before = _ci_repair_events(database)

    assert merger.claim_ci_repair_delivery("demo", registered.merge_sha) is None
    refused = merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_other",
        generation=9,
        token="stale-token",
        dispatch_key=_key(registered.merge_sha),
    )

    assert refused is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == delivered
    assert _ci_repair_events(database) == events_before


def test_record_ci_repair_attempt_failed_only_applies_to_pending_row(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )

    token = _claimed(merger, registered.merge_sha)
    merger.record_ci_repair_attempt_failed(
        "demo", registered.merge_sha, reason="spawn_failed", token=token
    )

    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row.state == "pending"
    assert row.attempts == 1
    assert row.reason == "spawn_failed"
    # The failed attempt released its claim: the next claimant proceeds.
    assert row.claim_token is None
    events = _ci_repair_events(database)
    assert [record.event_type for record in events] == [
        "ci_repair.registered",
        "ci_repair.delivery_claimed",
        "ci_repair.dispatch_attempted",
        "ci_repair.attempt_failed",
    ]

    # Once delivered, a stray attempt-failed report changes nothing.
    _ready_ci_channel(database)
    merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=_claimed(merger, registered.merge_sha),
        dispatch_key=_key(registered.merge_sha),
    )
    delivered = merger.ci_repair_wake("demo", registered.merge_sha)
    events_before = _ci_repair_events(database)

    merger.record_ci_repair_attempt_failed(
        "demo", registered.merge_sha, reason="ignored", token="stale-token"
    )

    assert merger.ci_repair_wake("demo", registered.merge_sha) == delivered
    assert _ci_repair_events(database) == events_before


def test_mark_ci_repair_repaired_in_cas_from_pending_or_delivered(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    _seed_failed_merge(
        database,
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
    )
    pending = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    delivered_target = merger.register_ci_repair(
        "demo",
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
        packet=packet,
    )
    _ready_ci_channel(database)
    merger.mark_ci_repair_delivered(
        "demo",
        delivered_target.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=_claimed(merger, delivered_target.merge_sha),
        dispatch_key=_key(delivered_target.merge_sha),
    )

    with database.transaction() as connection:
        ok_pending = merger.mark_ci_repair_repaired_in(
            connection,
            "demo",
            pending.merge_sha,
            corrective_merge_sha="c" * 40,
        )
    with database.transaction() as connection:
        ok_delivered = merger.mark_ci_repair_repaired_in(
            connection,
            "demo",
            delivered_target.merge_sha,
            corrective_merge_sha="d" * 40,
        )

    assert (ok_pending, ok_delivered) == (True, True)
    row_a = merger.ci_repair_wake("demo", pending.merge_sha)
    row_b = merger.ci_repair_wake("demo", delivered_target.merge_sha)
    assert (row_a.state, row_a.corrective_merge_sha) == ("repaired", "c" * 40)
    assert (row_b.state, row_b.corrective_merge_sha) == ("repaired", "d" * 40)
    events = _ci_repair_events(database)
    repaired_events = [e for e in events if e.event_type == "ci_repair.repaired"]
    assert len(repaired_events) == 2


def test_mark_ci_repair_repaired_in_refuses_a_terminal_row(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    with database.transaction() as connection:
        assert merger.mark_ci_repair_repaired_in(
            connection, "demo", registered.merge_sha, corrective_merge_sha="c" * 40
        )
    repaired = merger.ci_repair_wake("demo", registered.merge_sha)
    events_before = _ci_repair_events(database)

    with database.transaction() as connection:
        refused = merger.mark_ci_repair_repaired_in(
            connection, "demo", registered.merge_sha, corrective_merge_sha="e" * 40
        )

    assert refused is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == repaired
    assert _ci_repair_events(database) == events_before


def test_mark_ci_repair_escalated_in_cas_and_refusal(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )

    with database.transaction() as connection:
        ok = merger.mark_ci_repair_escalated_in(
            connection, "demo", registered.merge_sha, reason="architectural change"
        )
    assert ok is True
    escalated = merger.ci_repair_wake("demo", registered.merge_sha)
    assert escalated.state == "escalated"
    assert escalated.reason == "architectural change"
    events = _ci_repair_events(database)
    assert [record.event_type for record in events] == [
        "ci_repair.registered",
        "ci_repair.escalated",
    ]
    events_before = _ci_repair_events(database)

    with database.transaction() as connection:
        refused = merger.mark_ci_repair_escalated_in(
            connection, "demo", registered.merge_sha, reason="again"
        )

    assert refused is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == escalated
    assert _ci_repair_events(database) == events_before


def test_mark_ci_repair_repaired_in_refuses_an_escalated_wake(
    merger: CodexMerger, database: Database
) -> None:
    # INFRA-375 (Sol correction 0ceb8633): the ordinary ci-repair-merged
    # failed_wake path must NOT be able to close an escalated wake --
    # escalation already returned the founding review to the Fable lead;
    # only the escalated-origin custody recovery
    # (``mark_ci_repair_escalated_wake_recovered_in`` below) may repair
    # it, alongside restoring that review.
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    with database.transaction() as connection:
        assert merger.mark_ci_repair_escalated_in(
            connection, "demo", registered.merge_sha, reason="architectural change"
        )
    escalated = merger.ci_repair_wake("demo", registered.merge_sha)
    assert escalated.state == "escalated"

    rows_before = _wake_rows(database)
    events_before = _ci_repair_events(database)
    with database.transaction() as connection:
        ok = merger.mark_ci_repair_repaired_in(
            connection,
            "demo",
            registered.merge_sha,
            corrective_merge_sha="c" * 40,
        )
    assert ok is False
    assert _wake_rows(database) == rows_before
    assert _ci_repair_events(database) == events_before
    assert merger.ci_repair_wake("demo", registered.merge_sha) == escalated


def test_mark_ci_repair_escalated_wake_recovered_in_cas_and_refusals(
    merger: CodexMerger, database: Database
) -> None:
    # INFRA-375: the sole entry point for closing an escalated wake --
    # reached only from the escalated-origin custody recovery
    # ``MergeFlow.record_ci_repair_merged`` composes.
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    with database.transaction() as connection:
        assert merger.mark_ci_repair_escalated_in(
            connection, "demo", registered.merge_sha, reason="architectural change"
        )
    escalated = merger.ci_repair_wake("demo", registered.merge_sha)
    assert escalated.state == "escalated"

    with database.transaction() as connection:
        ok = merger.mark_ci_repair_escalated_wake_recovered_in(
            connection,
            "demo",
            registered.merge_sha,
            corrective_merge_sha="c" * 40,
        )
    assert ok is True

    repaired = merger.ci_repair_wake("demo", registered.merge_sha)
    assert repaired.state == "repaired"
    assert repaired.corrective_merge_sha == "c" * 40
    # The escalation reason is preserved -- the repaired UPDATE never
    # touches the ``reason`` column.
    assert repaired.reason == "architectural change"
    # Every other field of the row is exactly what it was as 'escalated',
    # apart from the state/corrective_merge_sha/updated_at this CAS owns.
    assert replace(
        repaired, state="escalated", corrective_merge_sha=None, updated_at="x"
    ) == replace(escalated, updated_at="x")

    events = _ci_repair_events(database)
    assert [record.event_type for record in events] == [
        "ci_repair.registered",
        "ci_repair.escalated",
        "ci_repair.repaired",
    ]
    assert events[-1].payload == {
        "project_key": "demo",
        "corrective_merge_sha": "c" * 40,
    }

    # This CAS is not itself replay-tolerant (the caller's own
    # top-of-transaction idempotence check is what makes a replay of the
    # WHOLE composed operation a no-op) -- the row is no longer
    # 'escalated', so a second call refuses, zero writes.
    rows_before = _wake_rows(database)
    events_before = _ci_repair_events(database)
    with database.transaction() as connection:
        replayed = merger.mark_ci_repair_escalated_wake_recovered_in(
            connection,
            "demo",
            registered.merge_sha,
            corrective_merge_sha="c" * 40,
        )
    assert replayed is False
    assert _wake_rows(database) == rows_before
    assert _ci_repair_events(database) == events_before

    # A merge sha/project that names no row at all refuses too.
    with database.transaction() as connection:
        missing = merger.mark_ci_repair_escalated_wake_recovered_in(
            connection,
            "demo",
            "f" * 40,
            corrective_merge_sha="c" * 40,
        )
    assert missing is False
    assert _wake_rows(database) == rows_before
    assert _ci_repair_events(database) == events_before

    # retire_ci_repair's refusal of a terminal row is unaffected by any
    # of this -- it refuses 'repaired' rows exactly as before.
    assert (
        merger.retire_ci_repair("demo", registered.merge_sha, reason="x") is False
    )
    assert _wake_rows(database) == rows_before
    assert _ci_repair_events(database) == events_before


def test_register_ci_repair_refuses_a_different_candidate_identity_under_the_same_merge(
    merger: CodexMerger, database: Database
) -> None:
    # Operator review (INFRA-249 Part A): an existing (project, merge_sha)
    # row is proof only for the exact same repository / PR / branch /
    # candidate sha; anything else refuses with zero writes.
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    rows_before = database.execute(
        "SELECT * FROM ci_repair_wakes ORDER BY rowid"
    ).fetchall()
    rows_before = [tuple(row) for row in rows_before]
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    for drift in (
        {"repository": "j-paterson/other"},
        {"pr_number": 43},
        {"candidate_branch": "feature/eng-10"},
        {"candidate_sha": "2" * 40},
    ):
        identity = {
            "repository": "j-paterson/demo",
            "pr_number": 42,
            "candidate_branch": "feature/eng-9",
            "candidate_sha": "1" * 40,
            **drift,
        }
        with pytest.raises(ValueError, match="different candidate identity"):
            merger.register_ci_repair(
                "demo", merge_sha="a" * 40, packet=packet, **identity
            )
        rows_after = [
            tuple(row)
            for row in database.execute(
                "SELECT * FROM ci_repair_wakes ORDER BY rowid"
            ).fetchall()
        ]
        assert rows_after == rows_before
        assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_mark_ci_repair_delivered_refuses_when_the_ready_channel_moved(
    merger: CodexMerger, database: Database
) -> None:
    # Operator review (INFRA-249 Part A): a delivery is durably claimed
    # only while the invoked thread/generation is STILL the ready
    # reviewer channel; a replaced or re-generated channel leaves the
    # wake pending for redelivery with zero writes.
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    token = _claimed(merger, registered.merge_sha)
    rows_before = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    for thread_id, generation in (
        ("thr_stored", 2),  # re-generated
        ("thr_other", 1),  # replaced thread
    ):
        _ready_ci_channel(database, thread_id=thread_id, generation=generation)
        refused = merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=token,
            dispatch_key=_key(registered.merge_sha),
        )
        assert refused is False
        rows_after = [
            tuple(row)
            for row in database.execute(
                "SELECT * FROM ci_repair_wakes ORDER BY rowid"
            ).fetchall()
        ]
        assert rows_after == rows_before
        assert int(database.scalar("SELECT count(*) FROM events")) == events_before
    # A not-ready channel at the exact binding refuses too.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_stored', "
            "generation = 1, state = 'uncertain' WHERE project_key = 'demo'"
        )
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=token,
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )
    assert merger.ci_repair_wake("demo", registered.merge_sha).state == "pending"


def _wake_rows(database: Database) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]


def test_ci_repair_delivery_claim_is_exclusive_and_token_bound(
    rpc: FakeRpc, database: Database
) -> None:
    # Operator review (INFRA-249 Part A): exactly one deliverer holds the
    # claim; a second claim is refused with zero writes; only the live
    # token can complete or release; a stale token writes nothing.
    clock = _Clock(datetime(2026, 8, 27, tzinfo=UTC))
    merger = _merger_with_clock(rpc, database, clock, lease_seconds=60.0)
    _ready_ci_channel(database)
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=_ci_packet(),
    )

    first = merger.claim_ci_repair_delivery("demo", registered.merge_sha)
    assert first is not None
    assert merger.record_ci_repair_dispatch(
        "demo",
        registered.merge_sha,
        token=first,
        dispatch_key=_key(registered.merge_sha),
        thread_id="thr_stored",
        generation=1,
    )
    claimed_rows = _wake_rows(database)
    events_after_claim = int(database.scalar("SELECT count(*) FROM events"))
    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row.claim_token == first
    assert row.claim_expires_at == (
        clock.moment + timedelta(seconds=60)
    ).isoformat()

    # Held elsewhere: the second claimant gets nothing and writes nothing.
    assert merger.claim_ci_repair_delivery("demo", registered.merge_sha) is None
    assert _wake_rows(database) == claimed_rows
    assert int(database.scalar("SELECT count(*) FROM events")) == events_after_claim

    # A stale token can neither complete nor release the live claim.
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token="not-the-claim",
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )
    merger.record_ci_repair_attempt_failed(
        "demo", registered.merge_sha, reason="stale", token="not-the-claim"
    )
    assert _wake_rows(database) == claimed_rows
    assert int(database.scalar("SELECT count(*) FROM events")) == events_after_claim

    # The live token completes exactly once and clears the claim.
    assert merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=first,
        dispatch_key=_key(registered.merge_sha),
    )
    delivered = merger.ci_repair_wake("demo", registered.merge_sha)
    assert delivered.state == "delivered"
    assert delivered.claim_token is None and delivered.claim_expires_at is None
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=first,
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )


def test_ci_repair_expired_claim_is_requeued_and_its_token_can_never_complete(
    rpc: FakeRpc, database: Database
) -> None:
    # Operator review (INFRA-249 Part A): a deliverer that crashed after
    # its invoke holds the claim only for the bounded lease. Before
    # expiry nobody else may deliver; once it lapses the next claimant
    # durably requeues it, takes a fresh claim, and the abandoned token
    # is permanently unusable -- even after the row is pending again.
    clock = _Clock(datetime(2026, 8, 27, tzinfo=UTC))
    merger = _merger_with_clock(rpc, database, clock, lease_seconds=60.0)
    _ready_ci_channel(database)
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=_ci_packet(),
    )
    abandoned = merger.claim_ci_repair_delivery("demo", registered.merge_sha)
    assert abandoned is not None
    assert merger.record_ci_repair_dispatch(
        "demo",
        registered.merge_sha,
        token=abandoned,
        dispatch_key=_key(registered.merge_sha),
        thread_id="thr_stored",
        generation=1,
    )

    clock.advance(59)
    assert merger.claim_ci_repair_delivery("demo", registered.merge_sha) is None

    clock.advance(1)  # the lease lapses exactly now
    # The abandoned token expired: it cannot complete even before requeue.
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=abandoned,
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )
    fresh = merger.claim_ci_repair_delivery("demo", registered.merge_sha)
    assert fresh is not None and fresh != abandoned
    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row.state == "pending" and row.claim_token == fresh
    rows_after_fresh = _wake_rows(database)
    events_after_fresh = int(database.scalar("SELECT count(*) FROM events"))

    # The abandoned token is dead for good.
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=abandoned,
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )
    merger.record_ci_repair_attempt_failed(
        "demo", registered.merge_sha, reason="late", token=abandoned
    )
    assert _wake_rows(database) == rows_after_fresh
    assert int(database.scalar("SELECT count(*) FROM events")) == events_after_fresh

    # The fresh claimant delivers exactly once.
    assert merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=fresh,
        dispatch_key=_key(registered.merge_sha),
    )
    assert merger.ci_repair_wake("demo", registered.merge_sha).state == "delivered"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'ci_repair.delivered'"
        )
        == 1
    )


def test_claim_ci_repair_delivery_refuses_a_stale_ledger_with_a_typed_result_and_zero_writes(  # noqa: E501
    rpc: FakeRpc, database: Database
) -> None:
    # INFRA-375 correction 183f12dd (Sol packet 2): a wake claimed once,
    # then abandoned so its lease lapses, whose exact ci_merge_ledger row
    # a concurrent successful successor or reviewer repair then corrects,
    # must return a typed, zero-write ``StaleCiRepairClaim`` -- distinct
    # from the bare ``None`` an ordinary busy or non-pending claim
    # returns -- and must never run the expired-claim sweep (never touch
    # claim_token/updated_at) as a side effect of that refusal.
    clock = _Clock(datetime(2026, 8, 27, tzinfo=UTC))
    merger = _merger_with_clock(rpc, database, clock, lease_seconds=60.0)
    _ready_ci_channel(database)
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=_ci_packet(),
    )

    abandoned = merger.claim_ci_repair_delivery("demo", registered.merge_sha)
    assert isinstance(abandoned, str)
    clock.advance(61)  # the lease has now lapsed

    # A concurrent successful successor corrects the exact ledger row
    # this wake names -- committed here directly (mirrors
    # ``CiWindow._supersede_failed_item``'s own write) since this test
    # targets the delivery-claim boundary in isolation.
    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', "
            "updated_at = ? WHERE project_key = 'demo' "
            "AND merge_sha = ? AND state = 'failed'",
            (clock.moment.isoformat(), registered.merge_sha),
        )
    assert cursor.rowcount == 1

    rows_before = _wake_rows(database)
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    result = merger.claim_ci_repair_delivery("demo", registered.merge_sha)

    assert isinstance(result, StaleCiRepairClaim)
    assert result.stale is True
    assert result.project_key == "demo"
    assert result.merge_sha == registered.merge_sha
    assert result.reason

    # Zero-write, including the abandoned claim itself: this refusal
    # never reaps it, that recovery belongs solely to the tick's own
    # retire pass.
    assert _wake_rows(database) == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before
    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row is not None
    assert row.state == "pending"
    assert row.claim_token == abandoned
    assert row.claim_expires_at is not None


def test_requeue_expired_ci_repair_claims_never_touches_a_wake_whose_ledger_is_no_longer_failed(  # noqa: E501
    rpc: FakeRpc, database: Database
) -> None:
    # INFRA-375 correction 183f12dd (Sol packet 2): the expired-claim
    # sweep is project-scoped, not merge-sha-scoped, so claiming one
    # ACTIONABLE wake (B) must never touch another wake in the same
    # project (A) whose own expired claim is no longer actionable
    # because a concurrent correction resolved its exact ledger row --
    # that recovery belongs solely to the tick's own retire pass.
    clock = _Clock(datetime(2026, 8, 27, tzinfo=UTC))
    merger = _merger_with_clock(rpc, database, clock, lease_seconds=60.0)
    _ready_ci_channel(database)
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    _seed_failed_merge(
        database,
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
    )
    wake_a = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=_ci_packet(),
    )
    wake_b = merger.register_ci_repair(
        "demo",
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
        packet=_ci_packet(),
    )

    claim_a = merger.claim_ci_repair_delivery("demo", wake_a.merge_sha)
    assert isinstance(claim_a, str)
    clock.advance(61)  # A's lease lapses

    # A's exact ledger row is corrected concurrently; B's is untouched
    # and still genuinely 'failed'.
    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', "
            "updated_at = ? WHERE project_key = 'demo' "
            "AND merge_sha = ? AND state = 'failed'",
            (clock.moment.isoformat(), wake_a.merge_sha),
        )
    assert cursor.rowcount == 1

    row_a_before = merger.ci_repair_wake("demo", wake_a.merge_sha)
    assert row_a_before is not None
    assert row_a_before.claim_token == claim_a  # still the abandoned, expired claim

    claim_b = merger.claim_ci_repair_delivery("demo", wake_b.merge_sha)

    # B is genuinely actionable: it claims normally.
    assert isinstance(claim_b, str)
    row_b = merger.ci_repair_wake("demo", wake_b.merge_sha)
    assert row_b is not None
    assert row_b.claim_token == claim_b

    # A is untouched byte-for-byte: claiming B's expired-claim sweep
    # never reaped A's abandoned, now-non-actionable claim.
    row_a_after = merger.ci_repair_wake("demo", wake_a.merge_sha)
    assert row_a_after is not None
    assert row_a_after.claim_token == claim_a
    assert row_a_after.claim_expires_at == row_a_before.claim_expires_at
    assert row_a_after.updated_at == row_a_before.updated_at


class _Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment = self.moment + timedelta(seconds=seconds)


def _merger_with_clock(
    rpc: FakeRpc, database: Database, clock: _Clock, *, lease_seconds: float
) -> CodexMerger:
    return CodexMerger(
        rpc=rpc,
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=clock,
        wake_claim_lease_seconds=lease_seconds,
    )


def test_mark_ci_repair_delivered_requires_the_exact_dispatch_receipt(
    merger: CodexMerger, database: Database
) -> None:
    # Operator review: a claimed row WITHOUT a dispatch receipt, or with a
    # receipt whose key, thread, or generation differ from the completion,
    # can never be marked delivered -- zero writes each time.
    _ready_ci_channel(database)
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=_ci_packet(),
    )
    token = merger.claim_ci_repair_delivery("demo", registered.merge_sha)
    assert token is not None
    rows_before = _wake_rows(database)
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    # No receipt at all.
    assert (
        merger.mark_ci_repair_delivered(
            "demo",
            registered.merge_sha,
            thread_id="thr_stored",
            generation=1,
            token=token,
            dispatch_key=_key(registered.merge_sha),
        )
        is False
    )
    assert _wake_rows(database) == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before

    # A receipt naming a different thread/generation, then a different key.
    assert merger.record_ci_repair_dispatch(
        "demo",
        registered.merge_sha,
        token=token,
        dispatch_key=_key(registered.merge_sha),
        thread_id="thr_stored",
        generation=1,
    )
    rows_receipted = _wake_rows(database)
    events_receipted = int(database.scalar("SELECT count(*) FROM events"))
    for thread_id, generation, key in (
        ("thr_other", 1, _key(registered.merge_sha)),
        ("thr_stored", 2, _key(registered.merge_sha)),
        ("thr_stored", 1, "ci-repair:" + "b" * 40),
    ):
        assert (
            merger.mark_ci_repair_delivered(
                "demo",
                registered.merge_sha,
                thread_id=thread_id,
                generation=generation,
                token=token,
                dispatch_key=key,
            )
            is False
        )
        assert _wake_rows(database) == rows_receipted
        assert int(database.scalar("SELECT count(*) FROM events")) == events_receipted

    # The exact receipted dispatch completes once.
    assert merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=token,
        dispatch_key=_key(registered.merge_sha),
    )
    assert merger.ci_repair_wake("demo", registered.merge_sha).state == "delivered"


# -- ready_binding / reopen_ci_repair_for_live_binding / retire_ci_repair --
# (INFRA-249 correction: durable wake state machine, Reviewer packet 1) ----


def test_ready_binding_reflects_the_live_reviewer_channel(
    merger: CodexMerger, database: Database
) -> None:
    assert merger.ready_binding("demo") is None  # no channel at all

    stored_thread(database, state="uncertain", thread_id="thr_x", generation=3)
    assert merger.ready_binding("demo") is None  # not ready

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'ready' WHERE project_key = 'demo'"
        )
    assert merger.ready_binding("demo") == ("thr_x", 3)


def test_reopen_ci_repair_for_live_binding_transfers_a_retired_thread_and_refuses_otherwise(  # noqa: E501
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    registered = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    _ready_ci_channel(database, thread_id="thr_old", generation=1)
    merger.mark_ci_repair_delivered(
        "demo",
        registered.merge_sha,
        thread_id="thr_old",
        generation=1,
        token=_claimed(
            merger, registered.merge_sha, thread_id="thr_old", generation=1
        ),
        dispatch_key=_key(registered.merge_sha),
    )
    delivered = merger.ci_repair_wake("demo", registered.merge_sha)
    assert delivered.state == "delivered"
    events_before = _ci_repair_events(database)

    # No live ready binding at all (channel not ready): refused, zero
    # writes.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' "
            "WHERE project_key = 'demo'"
        )
    refused_not_ready = merger.reopen_ci_repair_for_live_binding(
        "demo", registered.merge_sha, thread_id="thr_new", generation=2
    )
    assert refused_not_ready is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == delivered
    assert _ci_repair_events(database) == events_before

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'ready' WHERE project_key = 'demo'"
        )

    # The supplied binding equals the row's OWN recorded binding: refused
    # -- nothing is retired underneath it, nothing to transfer.
    refused_same_binding = merger.reopen_ci_repair_for_live_binding(
        "demo", registered.merge_sha, thread_id="thr_old", generation=1
    )
    assert refused_same_binding is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == delivered
    assert _ci_repair_events(database) == events_before

    # The supplied binding differs from the row AND from the ready
    # channel (thr_old/1 is still the only ready row): the EXISTS
    # predicate inside the CAS fails -- refused, zero writes.
    refused_unready_target = merger.reopen_ci_repair_for_live_binding(
        "demo", registered.merge_sha, thread_id="thr_not_ready", generation=9
    )
    assert refused_unready_target is False
    assert merger.ci_repair_wake("demo", registered.merge_sha) == delivered
    assert _ci_repair_events(database) == events_before

    # The live ready channel moves to a genuinely new binding: transfers.
    _ready_ci_channel(database, thread_id="thr_new", generation=2)
    ok = merger.reopen_ci_repair_for_live_binding(
        "demo", registered.merge_sha, thread_id="thr_new", generation=2
    )
    assert ok is True
    row = merger.ci_repair_wake("demo", registered.merge_sha)
    assert row.state == "pending"
    # The last DELIVERED binding is left as history until a fresh
    # delivery overwrites it; only the claim and dispatch receipt --
    # both scoped to the retired binding -- are cleared.
    assert (row.thread_id, row.generation) == ("thr_old", 1)
    assert row.claim_token is None and row.claim_expires_at is None
    assert row.dispatch_key is None
    assert row.dispatch_thread_id is None
    assert row.dispatch_generation is None
    assert row.dispatch_attempted_at is None
    events = _ci_repair_events(database)
    assert events[-1].event_type == "ci_repair.binding_retired"
    assert events[-1].payload == {
        "project_key": "demo",
        "old_thread_id": "thr_old",
        "old_generation": 1,
        "new_thread_id": "thr_new",
        "new_generation": 2,
    }

    # The row is no longer 'delivered' (now 'pending'): a repeat call
    # refuses too, zero writes.
    rows_before_pending_refusal = _wake_rows(database)
    events_before_pending_refusal = _ci_repair_events(database)
    refused_pending = merger.reopen_ci_repair_for_live_binding(
        "demo", registered.merge_sha, thread_id="thr_new", generation=2
    )
    assert refused_pending is False
    assert _wake_rows(database) == rows_before_pending_refusal
    assert _ci_repair_events(database) == events_before_pending_refusal


def test_retire_ci_repair_cas_from_pending_or_delivered(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    _seed_failed_merge(
        database,
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
    )
    pending = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    delivered_target = merger.register_ci_repair(
        "demo",
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
        packet=packet,
    )
    _ready_ci_channel(database)
    merger.mark_ci_repair_delivered(
        "demo",
        delivered_target.merge_sha,
        thread_id="thr_stored",
        generation=1,
        token=_claimed(merger, delivered_target.merge_sha),
        dispatch_key=_key(delivered_target.merge_sha),
    )
    # Both failures have since stopped being actionable in the ledger
    # (a successful successor, a reviewer repair) -- retire_ci_repair's
    # own ``NOT EXISTS (... state = 'failed')`` guard requires this
    # before either wake may be retired.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected' "
            "WHERE project_key = 'demo' AND merge_sha IN (?, ?)",
            (pending.merge_sha, delivered_target.merge_sha),
        )

    ok_pending = merger.retire_ci_repair(
        "demo", pending.merge_sha, reason="superseded by a successful successor"
    )
    ok_delivered = merger.retire_ci_repair(
        "demo", delivered_target.merge_sha, reason="ledger row resolved"
    )

    assert (ok_pending, ok_delivered) == (True, True)
    row_a = merger.ci_repair_wake("demo", pending.merge_sha)
    row_b = merger.ci_repair_wake("demo", delivered_target.merge_sha)
    assert (row_a.state, row_a.reason) == (
        "retired",
        "superseded by a successful successor",
    )
    assert (row_b.state, row_b.reason) == ("retired", "ledger row resolved")
    events = _ci_repair_events(database)
    retired_events = [e for e in events if e.event_type == "ci_repair.retired"]
    assert len(retired_events) == 2
    assert retired_events[0].payload == {
        "project_key": "demo",
        "reason": "superseded by a successful successor",
    }
    assert retired_events[1].payload == {
        "project_key": "demo",
        "reason": "ledger row resolved",
    }

    # A terminal row (already retired) refuses -- zero writes.
    rows_before = _wake_rows(database)
    events_before = int(database.scalar("SELECT count(*) FROM events"))
    refused_terminal = merger.retire_ci_repair(
        "demo", pending.merge_sha, reason="again"
    )
    assert refused_terminal is False
    assert _wake_rows(database) == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before

    # An unregistered merge sha refuses too.
    refused_missing = merger.retire_ci_repair("demo", "c" * 40, reason="missing")
    assert refused_missing is False
    assert _wake_rows(database) == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_retire_ci_repair_refuses_repaired_and_escalated_rows(
    merger: CodexMerger, database: Database
) -> None:
    packet = _ci_packet()
    _seed_failed_merge(
        database,
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
    )
    _seed_failed_merge(
        database,
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
    )
    repaired = merger.register_ci_repair(
        "demo",
        merge_sha="a" * 40,
        repository="j-paterson/demo",
        pr_number=42,
        candidate_branch="feature/eng-9",
        candidate_sha="1" * 40,
        packet=packet,
    )
    escalated = merger.register_ci_repair(
        "demo",
        merge_sha="b" * 40,
        repository="j-paterson/demo",
        pr_number=43,
        candidate_branch="feature/eng-10",
        candidate_sha="2" * 40,
        packet=packet,
    )
    with database.transaction() as connection:
        assert merger.mark_ci_repair_repaired_in(
            connection, "demo", repaired.merge_sha, corrective_merge_sha="c" * 40
        )
        assert merger.mark_ci_repair_escalated_in(
            connection, "demo", escalated.merge_sha, reason="architectural change"
        )
    rows_before = _wake_rows(database)
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    assert merger.retire_ci_repair("demo", repaired.merge_sha, reason="x") is False
    assert merger.retire_ci_repair("demo", escalated.merge_sha, reason="x") is False
    assert _wake_rows(database) == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_retire_ci_repair_refuses_failure_discovered_after_snapshot(
    merger: CodexMerger, database: Database
) -> None:
    from hermes_orchestrator.ci_window import CiWindow
    from tests.test_ci_window import FakeStatusPort, failed, proven

    port = FakeStatusPort()
    window = CiWindow(database=database, status=port)
    merge = proven(pr_number=42)
    window.record_merge(merge)
    assert window.failed_items("demo") == ()
    # Another reconciler discovers and registers the failure after the tick's read.
    port.results[merge.merge_sha] = failed()
    window.reconcile_at_intake("demo")
    packet = window.failure_packet("demo", merge.merge_sha)
    assert packet is not None
    merger.register_ci_repair(
        "demo", merge_sha=merge.merge_sha, repository=merge.repository,
        pr_number=merge.pr_number, candidate_branch=merge.candidate_branch,
        candidate_sha=merge.candidate_sha, packet=packet,
    )
    before = _wake_rows(database)
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    assert not merger.retire_ci_repair("demo", merge.merge_sha, reason="stale read")
    assert merger.ci_repair_wake("demo", merge.merge_sha).state == "pending"
    assert _wake_rows(database) == before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


# -- INFRA-303 (operator correction "duplicate role replacement") ------
#
# Reviewer and Merger name ONE Sol role with ONE canonical visible name.
# A startup recovery that finds no ``reviewer_channels`` row must adopt
# an already-existing, still-readable Sol task rather than mint a
# replacement thread.


def _project_config(project_key: str) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path(f"/repo/{project_key}"),
        integration_branch="main",
        github_repo=f"j-paterson/{project_key}",
    )


def _merger_for(
    database: Database, rpc: FakeRpc, project_key: str
) -> CodexMerger:
    return CodexMerger(
        rpc=rpc,
        database=database,
        projects={project_key: _project_config(project_key)},
        prompt_file=PROMPT_PATH,
    )


def _adopted_events(database: Database) -> list[Any]:
    return [
        record
        for record in EventStore(database).list_after(0)
        if record.event_type == "reviewer_channel.adopted"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["agent-orchestration", "pr2"])
async def test_ensure_thread_adopts_the_one_readable_existing_reviewer_task(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    """INFRA-303: a clean-reset state database must never mint a fresh
    ``Merger: <project>`` thread while the authoritative, still-readable
    ``Reviewer: <project>`` task stays live in Codex -- it is adopted in
    place instead, with the exact same finish-configuration a created
    thread gets."""

    merger = _merger_for(database, rpc, project_key)
    rpc.set_thread_list(
        archived=False,
        pages=[
            {"data": [{"id": "thr_existing", "name": f"Reviewer: {project_key}"}]}
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    thread = await merger.ensure_thread(project_key)

    assert thread.thread_id == "thr_existing"
    assert thread.project_key == project_key
    assert "thread/start" not in rpc.methods

    channel = merger.read_channel(project_key)
    assert channel is not None
    assert channel.project_key == project_key
    assert channel.thread_id == "thr_existing"
    assert channel.generation == 1
    assert channel.state == "ready"
    assert channel.integration_branch == "main"
    assert channel.prior_thread_id is None
    assert channel.replacement_reason == "adopted_existing_task"
    assert channel.contract_version == MERGER_CONTRACT_VERSION

    assert rpc.request_for("thread/name/set")["params"] == {
        "threadId": "thr_existing",
        "name": f"Reviewer: {project_key}",
    }
    assert rpc.request_for("thread/section/move")["params"] == {
        "sectionId": "sec_pinned",
        "threadId": "thr_existing",
    }
    turn = rpc.request_for("turn/start")["params"]
    assert turn["threadId"] == "thr_existing"
    assert turn["message"].startswith(
        f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}"
    )
    assert rpc.methods.count("turn/start") == 1

    events = _adopted_events(database)
    assert len(events) == 1
    payload = events[0].payload
    assert payload == {
        "project_key": project_key,
        "thread_id": "thr_existing",
        "name": f"Reviewer: {project_key}",
        "candidates_considered": [
            {
                "thread_id": "thr_existing",
                "name": f"Reviewer: {project_key}",
                "archived": False,
            }
        ],
    }


@pytest.mark.asyncio
async def test_ensure_thread_prefers_the_reviewer_named_candidate(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A bootstrap ``Merger:`` duplicate alongside the authoritative
    ``Reviewer:`` task narrows to exactly one candidate -- the
    ``Reviewer:``-named one, the authoritative name -- and that one is
    adopted, never the bootstrap duplicate."""

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": "thr_bootstrap", "name": "Merger: demo"},
                    {"id": "thr_authoritative", "name": "Reviewer: demo"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_authoritative"
    assert "thread/start" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_authoritative"
    assert channel.replacement_reason == "adopted_existing_task"


@pytest.mark.asyncio
async def test_ensure_thread_fails_closed_on_irreducible_candidates(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Two candidates both carrying the authoritative ``Reviewer:``
    prefix cannot be narrowed to one -- this fails closed rather than
    ever minting a THIRD task, and leaves no row behind at all (the
    exact, trivially-recoverable state: no reservation was ever
    attempted for an ambiguous candidate set)."""

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": "thr_one", "name": "Reviewer: demo"},
                    {"id": "thr_two", "name": "Reviewer: demo"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    with pytest.raises(MergerThreadUncertain, match="demo"):
        await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    assert merger.read_channel("demo") is None
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0
    assert _adopted_events(database) == []


@pytest.mark.asyncio
async def test_ensure_thread_creates_when_discovery_finds_nothing(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Zero discovered candidates is exactly today's behavior: a fresh
    thread is created, discovery having run first (never skipped)."""

    rpc.set_thread_list(archived=False, pages=[{"data": []}])
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_demo"
    assert "thread/list" in rpc.methods
    assert rpc.request_for("thread/name/set")["params"]["name"] == "Reviewer: demo"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.replacement_reason is None
    assert _adopted_events(database) == []


@pytest.mark.asyncio
async def test_ensure_thread_unarchives_and_adopts_an_archived_only_candidate(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A single candidate discovered only under the archived filter is
    adopted after being unarchived, exactly like an archived persisted
    thread recovers today -- never treated as absent, never replaced."""

    rpc.set_thread_list(archived=False, pages=[{"data": []}])
    rpc.set_thread_list(
        archived=True,
        pages=[{"data": [{"id": "thr_archived", "name": "Reviewer: demo"}]}],
    )
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_archived", "status": {"type": "notLoaded"}}},
            {"thread": {"id": "thr_archived", "status": {"type": "idle"}}},
        ],
    )
    rpc.fail(
        "thread/resume",
        CodexRequestFailed(
            "thread/resume",
            -32600,
            "session thr_archived is archived. Run `codex unarchive "
            "thr_archived` to unarchive it first.",
        ),
    )
    resume_calls = {"n": 0}

    async def clear_resume_failure_on_retry(method: str) -> None:
        if method == "thread/resume":
            resume_calls["n"] += 1
            if resume_calls["n"] == 2:
                rpc.clear_failures()

    rpc.on_request = clear_resume_failure_on_retry

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_archived"
    assert "thread/start" not in rpc.methods
    assert rpc.request_for("thread/unarchive")["params"] == {
        "threadId": "thr_archived"
    }
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_archived"
    assert channel.state == "ready"
    assert channel.replacement_reason == "adopted_existing_task"
    events = _adopted_events(database)
    assert len(events) == 1
    assert events[0].payload["thread_id"] == "thr_archived"


@pytest.mark.asyncio
async def test_ensure_thread_fails_closed_on_a_candidate_read_failure(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C12): a discovered candidate
    whose ``thread/read`` fails is NEVER silently excluded -- ``thread/
    list`` just confirmed this exact thread id exists, so a read failure
    is at best inconclusive, never proof the task is absent. This fails
    closed with :class:`MergerThreadUncertain` rather than quietly
    adopting a different candidate (or, when this is the only discovered
    task, minting a duplicate)."""

    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": "thr_flaky", "name": "Reviewer: demo"},
                    {"id": "thr_good", "name": "Merger: demo"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    async def fail_flaky_read(method: str) -> None:
        if method != "thread/read":
            return
        _, params = rpc.requests[-1]
        if (params or {}).get("threadId") == "thr_flaky":
            raise CodexRequestFailed("thread/read", -32603, "transport error")

    rpc.on_request = fail_flaky_read

    with pytest.raises(MergerThreadUncertain, match="thr_flaky"):
        await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    assert merger.read_channel("demo") is None
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0


@pytest.mark.asyncio
async def test_ensure_thread_fails_closed_when_the_only_candidate_read_fails(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C12), the exact regression: a
    transient ``thread/read`` failure on the ONLY discovered candidate
    must never be treated as "no candidates exist" -- that is exactly
    what let :meth:`_adopt_or_create` mint a duplicate ``thread/start``
    over a merely flaky read. No replacement channel is created and
    ``thread/start`` is never issued."""

    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": "thr_only", "name": "Reviewer: demo"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])
    rpc.fail(
        "thread/read",
        CodexRequestFailed("thread/read", -32603, "transport error"),
    )

    with pytest.raises(MergerThreadUncertain, match="thr_only"):
        await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    assert merger.read_channel("demo") is None
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0


def _seed_sol_task_retirement(
    database: Database, *, project_key: str, thread_id: str
) -> None:
    """Seed one ``sol_task_retirements`` row exactly matching migration
    0086's schema at HEAD (no ``state`` column) -- every row at HEAD
    denotes a completed retirement, since the table is an append-only
    successful-retirement audit trail."""

    stamp = datetime(2026, 9, 1, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sol_task_retirements("
            "retirement_id, project_key, thread_id, task_name, reason, "
            "current_thread_id, current_generation, references_json, "
            "archived_at, recorded_at"
            ") VALUES (?, ?, ?, ?, 'bootstrap_duplicate_unreferenced', "
            "NULL, NULL, '{}', ?, ?)",
            (
                f"ret-{thread_id}",
                project_key,
                thread_id,
                f"Reviewer: {project_key}",
                stamp,
                stamp,
            ),
        )


@pytest.mark.asyncio
async def test_ensure_thread_excludes_an_explicitly_retired_candidate(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C10): a thread id recorded in
    ``sol_task_retirements`` is never a startup-adoption candidate again,
    even though ``thread/list`` still discovers it (retirement only
    archives the task in Codex, it does not delete it). Without this
    exclusion, ``thr_a`` and the retired ``thr_b`` both carry the
    authoritative ``Reviewer:`` name and are irreducibly ambiguous; with
    it, exactly one live candidate remains and is adopted cleanly."""

    _seed_sol_task_retirement(database, project_key="demo", thread_id="thr_b")
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": "thr_a", "name": "Reviewer: demo"}]}],
    )
    rpc.set_thread_list(
        archived=True,
        pages=[{"data": [{"id": "thr_b", "name": "Reviewer: demo"}]}],
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_a"
    assert "thr_b" not in [
        params.get("threadId")
        for method, params in rpc.requests
        if method == "thread/unarchive"
    ]
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_a"
    assert channel.replacement_reason == "adopted_existing_task"


@pytest.mark.asyncio
async def test_ensure_thread_refuses_adopting_a_wrong_model_candidate(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C11): a readable existing
    Reviewer task actually running under a DIFFERENT model must never be
    adopted and represented as a verified Sol task -- proven readable
    status is not identity proof. Refused before any replacement channel
    is left behind."""

    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": "thr_wrong", "name": "Reviewer: demo"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_wrong",
                "status": {"type": "idle"},
                "model": "gpt-5.6-other",
                "modelProvider": MERGER_PROVIDER,
            }
        },
    )

    with pytest.raises(MergerModelMismatch):
        await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    assert merger.read_channel("demo") is None
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0


@pytest.mark.asyncio
async def test_configure_adopted_thread_proves_real_identity_before_ready(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C11): ``complete_replacement``
    can only record the REQUESTED identity -- it never talks to the
    provider -- so it leaves ``model_verified_at`` NULL.
    ``configure_adopted_thread`` is what proves the thread's ACTUAL
    persisted model/provider and stamps ``model_verified_at`` for the
    first time, only once that real proof succeeds.

    INFRA-303 Sol correction 0bbc3600 (C05): ``complete_replacement``
    also installs the new thread ``configuring`` (non-ready) -- the
    channel becomes ``ready`` only here, AFTER real identity proof
    succeeds, not the instant it is installed."""

    stored_thread(database)  # thr_stored, ready, model/provider NULL
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    completed = merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    assert completed.model == MERGER_MODEL
    assert completed.provider == MERGER_PROVIDER
    assert completed.model_verified_at is None
    assert completed.state == "configuring"

    thread = await merger.configure_adopted_thread("demo")

    assert thread.thread_id == "thr_adopted"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.model == MERGER_MODEL
    assert channel.provider == MERGER_PROVIDER
    assert channel.model_verified_at is not None
    assert merger.model_proven("demo") is True


@pytest.mark.asyncio
async def test_configure_adopted_thread_refuses_a_wrong_model_and_never_stamps_verified(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C11): a proven mismatch never
    stamps a false ``model_verified_at``. INFRA-303 Sol correction
    0bbc3600 (C05): a detected mismatch must also never leave the
    channel ready-but-unverified (the ORIGINAL C05 finding) -- it is now
    marked ``uncertain`` instead of staying exactly as
    ``complete_replacement`` (``configuring``) left it, so the non-ready
    state is durable and explicit rather than merely "not yet ready"."""

    stored_thread(database)
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    completed = merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    assert completed.model_verified_at is None
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_adopted",
                "status": {"type": "idle"},
                "model": "gpt-5.6-other",
                "modelProvider": MERGER_PROVIDER,
            }
        },
    )

    with pytest.raises(MergerModelMismatch):
        await merger.configure_adopted_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "uncertain"
    assert channel.model_verified_at is None
    assert merger.model_proven("demo") is False


@pytest.mark.asyncio
async def test_configure_adopted_thread_configures_an_unavailable_identity(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """The persisted ``model`` field is nullable ("Null when unavailable",
    v2 ``Thread`` schema). When a read cannot determine the identity at
    all, this proves it by configuring the thread explicitly through
    ``thread/resume`` with the expected model/provider, then re-reading
    to confirm the persisted identity now matches."""

    stored_thread(database)
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_adopted", "status": {"type": "idle"}}},
            {
                "thread": {
                    "id": "thr_adopted",
                    "status": {"type": "idle"},
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            },
        ],
    )

    thread = await merger.configure_adopted_thread("demo")

    assert thread.thread_id == "thr_adopted"
    assert "thread/resume" in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.model == MERGER_MODEL
    assert channel.model_verified_at is not None


@pytest.mark.asyncio
async def test_configure_adopted_thread_refuses_when_identity_stays_unprovable(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """If the identity is STILL unprovable after being explicitly
    configured through ``thread/resume``, this refuses rather than ever
    assuming the requested identity took -- ``model_verified_at`` stays
    NULL. INFRA-303 Sol correction 0bbc3600 (C05): the channel is also
    marked ``uncertain`` rather than left ``ready``/``configuring``, so
    an unprovable identity is never mistaken for a merely-not-yet-proven
    one."""

    stored_thread(database)
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    rpc.respond_sequence(
        "thread/read",
        [
            {"thread": {"id": "thr_adopted", "status": {"type": "idle"}}},
            {"thread": {"id": "thr_adopted", "status": {"type": "idle"}}},
        ],
    )

    with pytest.raises(MergerModelMismatch):
        await merger.configure_adopted_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "uncertain"
    assert channel.model_verified_at is None
    assert merger.model_proven("demo") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["ensure", "create_conflict"])
async def test_ensure_thread_resumes_crashed_adoption_and_refuses_a_wrong_model(
    merger: CodexMerger, rpc: FakeRpc, database: Database, entry: str
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05), test (1): a crash between
    ``adopt_existing_task``'s reservation INSERT and its own identity
    proof leaves exactly this durable shape -- a first-time startup
    adoption ('adopted_existing_task', no prior channel) still
    'configuring', generation still 0. On restart, ``ensure_thread``
    must resume it through the SAME real proof a non-crashed attempt
    runs, never straight to ``_finish_configuration`` (which would
    stamp whatever identity it is TOLD). A wrong-model candidate is
    refused, and the row is left exactly as the crash left it -- no
    fabricated verified identity, no ready state."""

    stored_thread(
        database,
        state="configuring",
        thread_id="thr_crash",
        generation=0,
        replacement_reason="adopted_existing_task",
    )
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_crash",
                "status": {"type": "idle"},
                "model": "gpt-5.6-other",
                "modelProvider": MERGER_PROVIDER,
            }
        },
    )

    with pytest.raises(MergerModelMismatch):
        if entry == "create_conflict":
            await merger._create("demo", _project_config("demo"))
        else:
            await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_crash"
    assert channel.generation == 0
    assert channel.state == "configuring"
    assert channel.model_verified_at is None


@pytest.mark.asyncio
async def test_ensure_thread_resumes_crashed_adoption_after_successful_replay(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05), test (3): the same
    crash-left 'configuring' adoption row, replayed with a candidate
    that actually proves the correct identity -- ``ensure_thread``
    proves it (never issuing ``thread/start``) and only THEN publishes
    ``ready`` at generation 1 with ``model_verified_at`` stamped,
    exactly like a non-crashed ``adopt_existing_task`` attempt would
    have."""

    stored_thread(
        database,
        state="configuring",
        thread_id="thr_crash",
        generation=0,
        replacement_reason="adopted_existing_task",
    )

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_crash"
    assert "thread/start" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.generation == 1
    assert channel.model == MERGER_MODEL
    assert channel.provider == MERGER_PROVIDER
    assert channel.model_verified_at is not None


@pytest.mark.asyncio
async def test_configure_adopted_thread_recovers_uncertain_at_the_expected_thread(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05), test (5): a channel a
    prior ``configure_adopted_thread`` attempt left ``uncertain``
    converges to ``ready`` on a retry that passes
    ``recover_uncertain=True`` for the SAME expected thread, once real
    proof succeeds."""

    stored_thread(
        database,
        state="uncertain",
        thread_id="thr_adopted",
        generation=2,
        replacement_reason="adopt prior task",
        prior_thread_id="thr_stored",
    )

    thread = await merger.configure_adopted_thread(
        "demo", expected_thread_id="thr_adopted", recover_uncertain=True
    )

    assert thread.thread_id == "thr_adopted"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.model == MERGER_MODEL
    assert channel.provider == MERGER_PROVIDER
    assert channel.model_verified_at is not None


@pytest.mark.asyncio
async def test_configure_adopted_thread_refuses_uncertain_without_recover_flag(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """Without ``recover_uncertain=True``, an ``uncertain`` channel is
    never silently reconciled -- only ``configuring`` is accepted."""

    stored_thread(
        database,
        state="uncertain",
        thread_id="thr_adopted",
        generation=2,
        replacement_reason="adopt prior task",
        prior_thread_id="thr_stored",
    )

    with pytest.raises(MergerThreadUncertain):
        await merger.configure_adopted_thread("demo", expected_thread_id="thr_adopted")

    assert rpc.methods == []
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "uncertain"


@pytest.mark.asyncio
async def test_configure_adopted_thread_refuses_a_wrong_expected_thread(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """INFRA-303 Sol correction 0bbc3600 (C05), test (5): a caller
    resuming a specific durably-recorded operation
    (``sol_task_reconcile``) must never silently configure whatever
    channel happens to be sitting there -- a mismatched
    ``expected_thread_id`` refuses before any RPC or write."""

    stored_thread(
        database,
        state="configuring",
        thread_id="thr_actual",
        generation=2,
        replacement_reason="adopt prior task",
        prior_thread_id="thr_stored",
    )

    with pytest.raises(StaleChannelError):
        await merger.configure_adopted_thread(
            "demo", expected_thread_id="thr_other"
        )

    assert rpc.methods == []
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == "thr_actual"
    assert channel.state == "configuring"


# -- INFRA-303 Sol correction 13d6e8dd: C03 / C04 -------------------------


@pytest.mark.asyncio
async def test_configure_adopted_thread_naming_runs_before_pinning_and_goal(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """C03: naming is the FIRST configuration effect, run BEFORE the CAS
    that publishes ``ready`` -- a failure there means pinning and goal
    never even ran, and the channel is left exactly ``configuring``,
    ``configured_at`` untouched (still NULL)."""

    stored_thread(database)
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    rpc.fail(
        "thread/name/set",
        CodexRequestFailed("thread/name/set", -32603, "transport error"),
    )

    with pytest.raises(CodexRequestFailed):
        await merger.configure_adopted_thread("demo")

    assert "thread/section/move" not in rpc.methods
    assert "thread/goal/set" not in rpc.methods
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "configuring"
    assert channel.configured_at is None


@pytest.mark.asyncio
async def test_configure_adopted_thread_leaves_channel_configuring_when_goal_set_fails(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """C03: a failure in the LAST of the three reordered effects
    (goal-set, after naming and pinning already succeeded) still leaves
    the channel exactly ``configuring`` -- never ``ready``-but-
    unconfigured -- and a retry, once the transient failure clears,
    completes it and stamps ``configured_at`` for the first time."""

    stored_thread(database)
    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="adopt prior task",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_adopted",
    )
    rpc.fail(
        "thread/goal/set",
        CodexRequestFailed("thread/goal/set", -32603, "transport error"),
    )

    with pytest.raises(CodexRequestFailed):
        await merger.configure_adopted_thread("demo")

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "configuring"
    assert channel.configured_at is None
    # Naming and pinning already ran (idempotent) before the failure.
    assert "thread/name/set" in rpc.methods
    assert "thread/section/move" in rpc.methods

    rpc.clear_failures()
    thread = await merger.configure_adopted_thread("demo")

    assert thread.thread_id == "thr_adopted"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.configured_at is not None
    assert channel.generation == 2


@pytest.mark.asyncio
async def test_configure_adopted_thread_recovers_a_ready_row_missing_configured_at(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """C03: a ``ready`` row with a NULL ``configured_at`` -- a legacy
    row migrated forward, or one an earlier version of this bug left
    published before naming/pinning/goal ever ran -- is accepted here
    too, unconditionally: every remaining idempotent effect is re-run
    and ``configured_at`` is finally stamped, without ever needing
    ``recover_uncertain``."""

    stored_thread(
        database,
        state="ready",
        thread_id="thr_adopted",
        generation=3,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at="2026-08-01T00:00:00+00:00",
    )

    thread = await merger.configure_adopted_thread("demo")

    assert thread.thread_id == "thr_adopted"
    assert rpc.request_for("thread/name/set")["params"]["threadId"] == "thr_adopted"
    assert rpc.request_for("thread/goal/set")["params"]["threadId"] == "thr_adopted"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "ready"
    assert channel.configured_at is not None
    assert channel.generation == 3


@pytest.mark.asyncio
async def test_configure_adopted_thread_refuses_an_already_configured_ready_row(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A ``ready`` row that ALREADY carries ``configured_at`` is
    genuinely done -- calling this again is a caller error, not a
    recovery, and still refuses exactly like before, with zero RPCs."""

    stored_thread(
        database,
        state="ready",
        thread_id="thr_adopted",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at="2026-08-01T00:00:00+00:00",
        configured_at="2026-08-01T00:00:00+00:00",
    )

    with pytest.raises(MergerThreadUncertain):
        await merger.configure_adopted_thread("demo")

    assert rpc.methods == []


@pytest.mark.asyncio
async def test_adopt_existing_task_refuses_a_thread_reserved_for_retirement(
    database: Database, rpc: FakeRpc
) -> None:
    """C04: ``adopt_existing_task`` is also the transition an owner-
    scoped reconcile CLI uses DIRECTLY, bypassing
    ``discover_readable_sol_candidates``'s own retired-thread exclusion
    (C10) -- so the reservation-insert transaction itself must exclude
    a thread an unfinalized ``sol_task_retirements`` row already
    reserves, atomically, never leaving a stuck ``configuring`` row
    behind."""

    merger = _merger_for(database, rpc, "demo")
    thread_id = "thr_reserved"
    stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sol_task_retirements("
            "retirement_id, project_key, thread_id, task_name, reason, "
            "current_thread_id, current_generation, references_json, "
            "archived_at, recorded_at, state, intended_at"
            ") VALUES ('ret-1', 'demo', ?, 'Reviewer: demo', "
            "'bootstrap_duplicate_unreferenced', NULL, NULL, '{}', NULL, "
            "?, 'intended', ?)",
            (thread_id, stamp, stamp),
        )

    with pytest.raises(MergerThreadUncertain):
        await merger.adopt_existing_task("demo", thread_id)

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == 0
    )
    assert "thread/read" not in rpc.methods
    assert merger.read_channel("demo") is None


@pytest.mark.asyncio
async def test_adopt_existing_task_refuses_retirement_reserved_during_readability(
    database: Database, rpc: FakeRpc
) -> None:
    """C04: a retirement can reserve the exact candidate being adopted
    WHILE ``adopt_existing_task``'s own readability/identity-proof
    await is in flight -- after the reservation row was inserted but
    before the channel is ever published ``ready``. The re-check
    immediately before the final CAS (inside ``_finish_configuration``)
    must catch this and refuse -- the channel is left ``configuring``
    (retryable), never published ready, and no
    ``reviewer_channel.adopted`` event is ever journaled for it."""

    merger = _merger_for(database, rpc, "demo")
    thread_id = "thr_race"
    fired = {"n": 0}

    async def reserve_during_identity_proof(method: str) -> None:
        if method != "thread/read" or fired["n"] != 0:
            return
        fired["n"] += 1
        stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO sol_task_retirements("
                "retirement_id, project_key, thread_id, task_name, "
                "reason, current_thread_id, current_generation, "
                "references_json, archived_at, recorded_at, state, "
                "intended_at"
                ") VALUES ('ret-race', 'demo', ?, 'Reviewer: demo', "
                "'bootstrap_duplicate_unreferenced', NULL, NULL, '{}', "
                "NULL, ?, 'intended', ?)",
                (thread_id, stamp, stamp),
            )

    rpc.on_request = reserve_during_identity_proof

    with pytest.raises(MergerThreadUncertain):
        await merger.adopt_existing_task("demo", thread_id)

    rpc.on_request = None

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.thread_id == thread_id
    assert channel.state == "configuring"
    assert channel.configured_at is None
    assert channel.generation == 0
    assert "thread/archive" not in rpc.methods
    assert _adopted_events(database) == []


@pytest.mark.asyncio
async def test_ensure_thread_fails_closed_on_a_malformed_list_page(
    merger: CodexMerger, rpc: FakeRpc, database: Database
) -> None:
    """A ``thread/list`` page that does not parse (no ``data`` list)
    fails discovery closed -- never silently treated as empty, and
    never proceeding to create a thread over an unknown existing set."""

    rpc.set_thread_list(archived=False, pages=[{"nope": "not a data list"}])
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    with pytest.raises(MergerThreadUncertain, match="demo"):
        await merger.ensure_thread("demo")

    assert "thread/start" not in rpc.methods
    assert merger.read_channel("demo") is None
    assert database.scalar("SELECT count(*) FROM reviewer_channels") == 0


def test_canonical_sol_task_name_is_the_reviewer_prefix() -> None:
    assert canonical_sol_task_name("demo") == "Reviewer: demo"
    assert canonical_sol_task_name("agent-orchestration") == (
        "Reviewer: agent-orchestration"
    )


@pytest.mark.parametrize("prefix", SOL_TASK_NAME_PREFIXES)
def test_sol_task_project_round_trips_both_prefixes(prefix: str) -> None:
    assert sol_task_project(f"{prefix}demo") == "demo"
    assert sol_task_project(f"{prefix}agent-orchestration") == (
        "agent-orchestration"
    )


def test_sol_task_project_rejects_unrelated_or_empty_names() -> None:
    assert sol_task_project("Random Thread") is None
    assert sol_task_project("Reviewer:demo") is None
    assert sol_task_project("Reviewer: ") is None
    assert sol_task_project("Merger: ") is None


@pytest.mark.asyncio
async def test_archive_task_issues_exactly_one_archive_call(
    merger: CodexMerger, rpc: FakeRpc
) -> None:
    await merger.archive_task("thr_old")

    assert rpc.methods == ["thread/archive"]
    assert rpc.request_for("thread/archive")["params"] == {"threadId": "thr_old"}
    assert rpc.archived_thread_ids == ["thr_old"]


def _seed_role_package_snapshot(database: Database, content_hash: str) -> None:
    stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at"
            ") VALUES (?, 'pkg-1', 'merger', '{}', ?)",
            (content_hash, stamp),
        )


def _seed_thread_reference_rows(
    database: Database, *, thread_id: str, generation: int
) -> None:
    """Seed exactly one durable row per binding kind
    :meth:`CodexMerger.thread_references` counts, all bound to the
    exact same (project_key='demo', thread_id, generation)."""

    stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
    _seed_role_package_snapshot(database, "hash-ref")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, attempts, created_at, updated_at"
            ") VALUES ('demo', 'ev-wake', 'admitted', 'issue-1', "
            f"'{'a' * 40}', '{'b' * 40}', 'feature/x', "
            "'/repo/demo/manifest.json', 'digest-1', 1, 1, 1, 1, 0, "
            "'delivered', ?, ?, 0, ?, ?)",
            (thread_id, generation, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO ci_repair_wakes("
            "project_key, merge_sha, repository, pr_number, "
            "candidate_branch, candidate_sha, packet_json, state, "
            "thread_id, generation, attempts, created_at, updated_at"
            f") VALUES ('demo', '{'c' * 40}', 'j-paterson/demo', 1, "
            "'branch-x', "
            f"'{'d' * 40}', '{{}}', 'pending', ?, ?, 0, ?, ?)",
            (thread_id, generation, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "merger_thread_id, merger_generation, capture_state, "
            "captured_at"
            f") VALUES ('demo', 'issue-1', '{'e' * 40}', 'ev-prov', "
            "?, ?, 'partial', ?)",
            (thread_id, generation, stamp),
        )
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, "
            "state, created_at, updated_at"
            f") VALUES ('ev-verdict', 'demo', 'issue-1', '{'f' * 40}', "
            "?, ?, '{}', 'submitted', ?, ?)",
            (thread_id, generation, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO merge_settlements("
            "settlement_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, base_sha, candidate_sha, "
            "thread_id, thread_generation, manifest_version, path, "
            "state, created_at, updated_at"
            f") VALUES ('settle-1', 'demo', 'issue-1', 'ev-settle', "
            f"'j-paterson/demo', 'feature/x', 1, '{'g' * 40}', "
            f"'{'h' * 40}', ?, ?, 1, 'guarded', 'recorded', ?, ?)",
            (thread_id, generation, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO wake_reattestations("
            "reattestation_id, project_key, event_id, candidate_sha, "
            "manifest_path, manifest_digest, prior_device, new_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, "
            "manifest_mode, manifest_captured_at, boot_time, thread_id, "
            "generation, reason, recorded_at"
            f") VALUES ('reatt-1', 'demo', 'ev-reatt', '{'i' * 40}', "
            "'/repo/demo/manifest.json', 'digest-2', 1, 2, 1, 1, 1, 0, "
            "?, ?, ?, ?, 'reboot', ?)",
            (stamp, stamp, thread_id, generation, stamp),
        )
        connection.execute(
            "INSERT INTO project_teams("
            "project_key, generation, state, repo_path, "
            "integration_branch, sol_thread_id, sol_generation, "
            "created_at, updated_at"
            ") VALUES ('demo', 1, 'ready', '/repo/demo', 'main', ?, ?, "
            "?, ?)",
            (thread_id, generation, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at"
            ") VALUES (?, ?, 'hash-ref', ?)",
            (thread_id, generation, stamp),
        )
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, created_at, "
            "updated_at"
            f") VALUES ('rev-1', 'demo', 'issue-1', 'ev-wake', "
            f"'j-paterson/demo', 'feature/x', 1, '{'a' * 40}', "
            "'approved', ?, ?)",
            (stamp, stamp),
        )


def test_thread_references_counts_every_durable_binding_kind(
    merger: CodexMerger, database: Database
) -> None:
    _seed_thread_reference_rows(database, thread_id="thr_ref", generation=3)

    refs = merger.thread_references("demo", "thr_ref", 3)

    assert refs.wake_deliveries == 1
    assert refs.ci_repair_wakes == 1
    assert refs.candidate_provenance == 1
    assert refs.submitted_verdicts == 1
    assert refs.merge_settlements == 1
    assert refs.wake_reattestations == 1
    assert refs.project_teams == 1
    assert refs.seat_package_bindings == 1
    assert refs.reviews == 1
    assert refs.total == 9
    assert refs.referenced is True


def test_thread_references_reports_unreferenced_when_nothing_binds(
    merger: CodexMerger, database: Database
) -> None:
    _seed_thread_reference_rows(database, thread_id="thr_other", generation=1)

    refs = merger.thread_references("demo", "thr_unbound")

    assert refs.total == 0
    assert refs.referenced is False


def test_thread_references_protects_a_task_with_only_a_rejected_wake(
    merger: CodexMerger, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C14): a ``wake_deliveries`` row
    in a TERMINAL state (``rejected``, no accompanying ``reviews`` row)
    still protects its thread's identity -- retained delivery HISTORY,
    not merely outstanding/active state, proves this thread was
    genuinely the authoritative task. Before this correction such a row
    was excluded and the thread could be misclassified unreferenced."""

    stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, attempts, created_at, updated_at"
            ") VALUES ('demo', 'ev-rejected', 'admitted', 'issue-1', "
            f"'{'a' * 40}', '{'b' * 40}', 'feature/x', "
            "'/repo/demo/manifest.json', 'digest-1', 1, 1, 1, 1, 0, "
            "'rejected', 'thr_rejected', 1, 0, ?, ?)",
            (stamp, stamp),
        )

    refs = merger.thread_references("demo", "thr_rejected", 1)

    assert refs.wake_deliveries == 1
    assert refs.historical_total == 1
    assert refs.historical_referenced is True
    assert refs.total == 1
    assert refs.referenced is True


def test_thread_references_protects_both_identities_for_a_terminal_ci_repair(
    merger: CodexMerger, database: Database
) -> None:
    """INFRA-303 Sol correction 32d4c11f (C14): a ``ci_repair_wakes`` row
    that has reached its TERMINAL ``retired`` state still protects BOTH
    the reviewer-thread identity it recorded (``thread_id``/
    ``generation``) and the dispatch-thread identity it dispatched to
    (``dispatch_thread_id``/``dispatch_generation``) -- retained CI-repair
    history, terminal or not, proves both were genuinely involved."""

    stamp = datetime(2026, 9, 10, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_wakes("
            "project_key, merge_sha, repository, pr_number, "
            "candidate_branch, candidate_sha, packet_json, state, "
            "thread_id, generation, dispatch_thread_id, "
            "dispatch_generation, attempts, created_at, updated_at"
            ") VALUES ('demo', "
            f"'{'c' * 40}', 'j-paterson/demo', 1, 'branch-x', "
            f"'{'d' * 40}', '{{}}', 'retired', 'thr_ci', 1, "
            "'thr_dispatch', 2, 0, ?, ?)",
            (stamp, stamp),
        )

    thread_refs = merger.thread_references("demo", "thr_ci", 1)
    dispatch_refs = merger.thread_references("demo", "thr_dispatch", 2)

    assert thread_refs.ci_repair_wakes == 1
    assert thread_refs.historical_referenced is True
    assert dispatch_refs.ci_repair_wakes == 1
    assert dispatch_refs.historical_referenced is True


# ---------------------------------------------------------------------------
# INFRA-301: durable admission-proof layer for a candidate wake's delivery
# to the Reviewer -- proof that the DISPATCHED INPUT actually reached the
# preserved task, never merely that the transport call carrying it
# returned success.
# ---------------------------------------------------------------------------

ADMISSION_PROJECTS = ("agent-orchestration", "pr2")
ADMISSION_NOW = datetime(2026, 8, 27, tzinfo=UTC)


def _admission_project(project_key: str) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path(f"/repo/{project_key}"),
        integration_branch="main",
        github_repo=f"j-paterson/{project_key}",
    )


def _merger_at(
    database: Database, rpc: FakeRpc, project_key: str, now: datetime
) -> CodexMerger:
    return CodexMerger(
        rpc=rpc,
        database=database,
        projects={project_key: _admission_project(project_key)},
        prompt_file=PROMPT_PATH,
        now=lambda: now,
    )


def _admission_merger(
    database: Database, rpc: FakeRpc, project_key: str
) -> CodexMerger:
    return _merger_at(database, rpc, project_key, ADMISSION_NOW)


def _seed_admission_channel(
    database: Database,
    project_key: str,
    *,
    thread_id: str = "thr_admission",
    generation: int = 1,
    state: str = "ready",
) -> None:
    stamp = ADMISSION_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (project_key, thread_id, generation, state, stamp, stamp),
        )


def _seed_admission_wake(
    database: Database,
    project_key: str,
    *,
    event_id: str = "evt-admission-1",
    issue_id: str = "INFRA-301",
    candidate_sha: str = "a" * 40,
    state: str = "claimed",
    thread_id: str | None = None,
    generation: int | None = None,
    claim_token: str | None = "claim-token-1",
    claim_expires_at: str | None = None,
    created_at: str | None = None,
) -> None:
    """Seed one ``wake_deliveries`` row directly -- the admission-proof
    methods only ever look at ``state``/``claim_token`` (and, for the
    round-trip register_wake test, the fields ``WakeEvent`` validates),
    so a hand-seeded row is simpler and just as faithful as going through
    the full ``register_wake``/delivery dance for these unit tests."""

    stamp = created_at or ADMISSION_NOW.isoformat()
    if claim_token is not None and claim_expires_at is None:
        claim_expires_at = (ADMISSION_NOW + timedelta(minutes=5)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, "
            "0, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                candidate_sha,
                "b" * 40,
                "feature/infra-301",
                "/manifests/evt-admission-1.json",
                "d" * 64,
                state,
                thread_id,
                generation,
                claim_token,
                claim_expires_at,
                stamp,
                stamp,
            ),
        )


def _admission_wake_row(
    database: Database, project_key: str, event_id: str
) -> Any:
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    assert row is not None
    return row


def _receipt_columns(row: Any) -> tuple[Any, ...]:
    return (
        row["dispatch_key"],
        row["dispatch_thread_id"],
        row["dispatch_generation"],
        row["dispatched_at"],
        row["input_digest"],
    )


def _admission_columns(row: Any) -> tuple[Any, ...]:
    return (row["admission_kind"], row["admission_proof_json"], row["admitted_at"])


def _admission_events(database: Database, event_type: str) -> list[Any]:
    return [
        record
        for record in EventStore(database).list_after(0)
        if record.event_type == event_type
    ]


def _after(stamp: str, seconds: float = 5.0) -> str:
    """A parseable, aware ISO-8601 moment strictly after ``stamp`` --
    the admission moment a real downstream item would carry post
    dispatch (Sol C02)."""

    return (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat()


def _sample_proof(
    project_key: str,
    *,
    event_id: str = "evt-admission-1",
    issue_id: str = "INFRA-301",
    candidate_sha: str = "a" * 40,
    thread_id: str = "thr_x",
    generation: int = 1,
    dispatch_key: str,
    dispatched_at: str,
    input_digest: str = "digest-abc",
    admitted_at: str,
) -> AdmissionProof:
    """A proof binding to exactly the row identity given (Sol C01/C02,
    correction 1ac287d8): ``issue_id``/``candidate_sha`` default to
    :func:`_seed_admission_wake`'s own defaults, and ``admitted_at`` is
    required -- there is no universally-valid default post-dispatch
    moment since ``dispatched_at`` varies by call, and a commit refuses
    a proof with no parseable, aware ``admitted_at`` at or after it."""

    return AdmissionProof(
        kind="turn_item",
        project_key=project_key,
        event_id=event_id,
        issue_id=issue_id,
        candidate_sha=candidate_sha,
        thread_id=thread_id,
        generation=generation,
        input_digest=input_digest,
        dispatch_key=dispatch_key,
        dispatched_at=dispatched_at,
        observed_at="2026-08-27T00:10:00+00:00",
        turn_id="turn-1",
        item_id="item-1",
        admitted_at=admitted_at,
    )


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_wake_dispatch_key_and_input_digest_are_deterministic(
    project_key: str,
) -> None:
    key_a = wake_dispatch_key(project_key, "evt-1", "thr_1", 3, "digest-abc")
    key_b = wake_dispatch_key(project_key, "evt-1", "thr_1", 3, "digest-abc")
    assert key_a == key_b
    assert key_a != wake_dispatch_key(project_key, "evt-1", "thr_1", 4, "digest-abc")
    assert key_a != wake_dispatch_key(project_key, "evt-2", "thr_1", 3, "digest-abc")

    digest_a = wake_input_digest("rendered envelope text")
    digest_b = wake_input_digest("rendered envelope text")
    assert digest_a == digest_b
    assert digest_a != wake_input_digest("a different envelope")


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_dispatch_under_exact_claim_token_writes_full_receipt(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")

    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=3,
        input_digest="digest-x",
    )

    expected_key = wake_dispatch_key(
        project_key, "evt-admission-1", "thr_x", 3, "digest-x"
    )
    assert dispatch == WakeDispatch(
        event_id="evt-admission-1",
        dispatch_key=expected_key,
        thread_id="thr_x",
        generation=3,
        dispatched_at=dispatch.dispatched_at if dispatch else "",
        input_digest="digest-x",
    )
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert _receipt_columns(row) == (
        expected_key,
        "thr_x",
        3,
        dispatch.dispatched_at,
        "digest-x",
    )
    # The rest of the row is untouched by a dispatch write.
    assert row["state"] == "claimed"
    assert row["claim_token"] == "tok-1"

    dispatched_events = _admission_events(database, "wake_admission.dispatched")
    assert len(dispatched_events) == 1
    assert dispatched_events[0].payload == {
        "project_key": project_key,
        "event_id": "evt-admission-1",
        "thread_id": "thr_x",
        "generation": 3,
        "dispatch_key": expected_key,
        "input_digest": "digest-x",
    }


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_dispatch_refuses_stale_or_wrong_token(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    _seed_admission_wake(
        database,
        project_key,
        event_id="evt-pending",
        candidate_sha="c" * 40,
        state="pending",
        claim_token=None,
        claim_expires_at=None,
    )
    before_claimed = _admission_wake_row(database, project_key, "evt-admission-1")
    before_pending = _admission_wake_row(database, project_key, "evt-pending")

    assert (
        merger.record_wake_dispatch(
            project_key,
            "evt-admission-1",
            claim_token="wrong-token",
            thread_id="thr_x",
            generation=1,
            input_digest="d",
        )
        is None
    )
    assert (
        merger.record_wake_dispatch(
            project_key,
            "missing-event",
            claim_token="tok-1",
            thread_id="thr_x",
            generation=1,
            input_digest="d",
        )
        is None
    )
    # A 'pending' (unclaimed) row can never accept a dispatch receipt,
    # even under a token that happens to match nothing meaningfully --
    # the row simply is not 'claimed'.
    assert (
        merger.record_wake_dispatch(
            project_key,
            "evt-pending",
            claim_token="tok-1",
            thread_id="thr_x",
            generation=1,
            input_digest="d",
        )
        is None
    )

    after_claimed = _admission_wake_row(database, project_key, "evt-admission-1")
    after_pending = _admission_wake_row(database, project_key, "evt-pending")
    assert tuple(after_claimed) == tuple(before_claimed)
    assert tuple(after_pending) == tuple(before_pending)
    assert _admission_events(database, "wake_admission.dispatched") == []


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_dispatch_identical_replay_is_idempotent(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    first_merger = _merger_at(database, rpc, project_key, ADMISSION_NOW)
    first = first_merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=3,
        input_digest="digest-x",
    )
    assert first is not None

    later_merger = _merger_at(
        database, rpc, project_key, ADMISSION_NOW + timedelta(minutes=1)
    )
    second = later_merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=3,
        input_digest="digest-x",
    )

    assert second == first
    assert second is not None
    assert second.dispatched_at == first.dispatched_at
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["dispatched_at"] == first.dispatched_at
    # The identical replay writes nothing -- exactly one dispatch event.
    assert len(_admission_events(database, "wake_admission.dispatched")) == 1


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_dispatch_different_digest_rewrites_receipt(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    first_merger = _merger_at(database, rpc, project_key, ADMISSION_NOW)
    first = first_merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=3,
        input_digest="digest-x",
    )
    assert first is not None

    later_merger = _merger_at(
        database, rpc, project_key, ADMISSION_NOW + timedelta(minutes=1)
    )
    second = later_merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=3,
        input_digest="digest-y",
    )

    assert second is not None
    assert second.dispatch_key != first.dispatch_key
    assert second.dispatched_at != first.dispatched_at
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["dispatch_key"] == second.dispatch_key
    assert row["input_digest"] == "digest-y"
    assert row["dispatched_at"] == second.dispatched_at
    # A genuinely new attempt journals a second dispatch event.
    assert len(_admission_events(database, "wake_admission.dispatched")) == 2


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_wake_dispatch_read_back(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    assert merger.wake_dispatch(project_key, "evt-admission-1") is None

    _seed_admission_wake(database, project_key, claim_token="tok-1")
    assert merger.wake_dispatch(project_key, "evt-admission-1") is None

    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=2,
        input_digest="d",
    )
    assert merger.wake_dispatch(project_key, "evt-admission-1") == dispatch


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_clear_wake_dispatch(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="d",
    )

    assert (
        merger.clear_wake_dispatch(project_key, "evt-admission-1", claim_token="tok-1")
        is True
    )
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert _receipt_columns(row) == (None, None, None, None, None)
    assert len(_admission_events(database, "wake_admission.receipt_cleared")) == 1

    # Nothing left to clear -> False, no write, no new event.
    assert (
        merger.clear_wake_dispatch(project_key, "evt-admission-1", claim_token="tok-1")
        is False
    )
    assert len(_admission_events(database, "wake_admission.receipt_cleared")) == 1

    # A fresh receipt under the wrong token refuses too, and survives.
    merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="d",
    )
    before = _admission_wake_row(database, project_key, "evt-admission-1")
    assert (
        merger.clear_wake_dispatch(
            project_key, "evt-admission-1", claim_token="wrong-token"
        )
        is False
    )
    after = _admission_wake_row(database, project_key, "evt-admission-1")
    assert tuple(after) == tuple(before)
    assert len(_admission_events(database, "wake_admission.receipt_cleared")) == 1


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_requeue_expired_claims_preserves_the_dispatch_receipt(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="thr_x", generation=1)
    expired = (ADMISSION_NOW - timedelta(seconds=1)).isoformat()
    _seed_admission_wake(
        database,
        project_key,
        claim_token="tok-1",
        claim_expires_at=expired,
    )
    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="digest-x",
    )
    assert dispatch is not None

    released = merger.next_releasable_candidate(project_key)

    assert released is not None
    assert released.event_id == "evt-admission-1"
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["claim_expires_at"] is None
    assert _receipt_columns(row) == (
        dispatch.dispatch_key,
        "thr_x",
        1,
        dispatch.dispatched_at,
        "digest-x",
    )


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_attempt_failed_preserves_the_dispatch_receipt(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="digest-x",
    )
    assert dispatch is not None

    merger.record_wake_attempt_failed(
        project_key, "evt-admission-1", claim_token="tok-1"
    )

    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert _receipt_columns(row) == (
        dispatch.dispatch_key,
        "thr_x",
        1,
        dispatch.dispatched_at,
        "digest-x",
    )


def _publication_refused_events(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_admission.publication_refused' "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [json.loads(str(r["payload_json"])) for r in rows]


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_publication_refused_transitions_the_exact_claim(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    """INFRA-381 correction e60dcbc8 packet 1: the exact-wake TERMINAL
    transition for a durably refused candidate pull request -- distinct
    from ``record_wake_attempt_failed``'s plain ``'pending'`` -- with
    exactly one ``wake_admission.publication_refused`` event carrying
    the journal's own reason."""

    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")

    merger.record_wake_publication_refused(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        reason="pull_request_base_mismatch",
    )

    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "publication_refused"
    assert row["claim_token"] is None
    assert row["claim_expires_at"] is None
    events = _publication_refused_events(database)
    assert len(events) == 1
    assert events[0]["project_key"] == project_key
    assert events[0]["event_id"] == "evt-admission-1"
    assert events[0]["reason"] == "pull_request_base_mismatch"


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_publication_refused_is_a_noop_for_a_stale_claim_token(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    """A mismatched (or already-released) claim token writes nothing --
    zero rows, zero events -- exactly like ``record_wake_attempt_failed``'s
    own compare-and-set."""

    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")

    merger.record_wake_publication_refused(
        project_key,
        "evt-admission-1",
        claim_token="wrong-token",
        reason="pull_request_closed",
    )

    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "claimed"
    assert row["claim_token"] == "tok-1"
    assert _publication_refused_events(database) == []


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_publication_refused_replay_never_double_journals(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    """Replaying the identical terminal transition (the same claim token,
    called a second time -- e.g. a crash between the durable write and
    the caller observing success) is idempotent: the row already left
    ``'claimed'``, so the compare-and-set is a no-op and no second event
    is ever journaled for the same claim."""

    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_wake(database, project_key, claim_token="tok-1")

    merger.record_wake_publication_refused(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        reason="pull_request_closed",
    )
    merger.record_wake_publication_refused(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        reason="pull_request_closed",
    )

    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "publication_refused"
    assert len(_publication_refused_events(database)) == 1


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_delivery_success_with_matching_admission_persists_atomically(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="thr_x", generation=1)
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="digest-abc",
    )
    assert dispatch is not None
    proof = _sample_proof(
        project_key,
        dispatch_key=dispatch.dispatch_key,
        dispatched_at=dispatch.dispatched_at,
        admitted_at=_after(dispatch.dispatched_at),
    )

    ok = merger.record_wake_delivery_success(
        project_key,
        thread_id="thr_x",
        generation=1,
        event_id="evt-admission-1",
        claim_token="tok-1",
        admission=proof,
    )

    assert ok is True
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "delivered"
    assert row["claim_token"] is None
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == proof.admitted_at
    assert AdmissionProof.from_json(row["admission_proof_json"]) == proof

    committed_events = _admission_events(database, "wake_admission.committed")
    assert len(committed_events) == 1
    assert committed_events[0].payload == {
        "project_key": project_key,
        "event_id": "evt-admission-1",
        "thread_id": "thr_x",
        "generation": 1,
        "admission_kind": "turn_item",
        "dispatch_key": dispatch.dispatch_key,
        "input_digest": proof.input_digest,
        "admitted_at": proof.admitted_at,
    }


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_delivery_success_without_admission_is_unchanged(
    database: Database, rpc: FakeRpc, project_key: str
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="thr_x", generation=1)
    _seed_admission_wake(database, project_key, claim_token="tok-1")

    ok = merger.record_wake_delivery_success(
        project_key,
        thread_id="thr_x",
        generation=1,
        event_id="evt-admission-1",
        claim_token="tok-1",
    )

    assert ok is True
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "delivered"
    assert _admission_columns(row) == (None, None, None)
    assert _admission_events(database, "wake_admission.committed") == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda proof: replace(proof, thread_id="thr_other"),
        lambda proof: replace(proof, generation=99),
        lambda proof: replace(proof, event_id="evt-other"),
        lambda proof: replace(proof, dispatch_key="wrong-dispatch-key"),
        # Sol C01 (correction 1ac287d8): "rather than trusting a
        # matching dispatch key alone" -- the dispatch key is DERIVED
        # from the digest, so this builds a proof with the row's real
        # (matching) dispatch_key but a digest that does not match the
        # row's own ``input_digest``.
        lambda proof: replace(proof, input_digest="wrong-digest-value"),
        lambda proof: replace(proof, admitted_at=None),
    ],
    ids=[
        "thread",
        "generation",
        "event",
        "dispatch_key",
        "input_digest_mismatch_with_matching_dispatch_key",
        "missing_admitted_at",
    ],
)
@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_record_wake_delivery_success_refuses_mismatched_admission(
    database: Database,
    rpc: FakeRpc,
    project_key: str,
    mutate: Any,
) -> None:
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="thr_x", generation=1)
    _seed_admission_wake(database, project_key, claim_token="tok-1")
    dispatch = merger.record_wake_dispatch(
        project_key,
        "evt-admission-1",
        claim_token="tok-1",
        thread_id="thr_x",
        generation=1,
        input_digest="digest-abc",
    )
    assert dispatch is not None
    proof = _sample_proof(
        project_key,
        dispatch_key=dispatch.dispatch_key,
        dispatched_at=dispatch.dispatched_at,
        admitted_at=_after(dispatch.dispatched_at),
    )
    bad_proof = mutate(proof)

    ok = merger.record_wake_delivery_success(
        project_key,
        thread_id="thr_x",
        generation=1,
        event_id="evt-admission-1",
        claim_token="tok-1",
        admission=bad_proof,
    )

    assert ok is False
    row = _admission_wake_row(database, project_key, "evt-admission-1")
    assert row["state"] == "claimed"
    assert row["claim_token"] == "tok-1"
    assert _admission_columns(row) == (None, None, None)
    assert _admission_events(database, "wake_admission.committed") == []


@pytest.mark.parametrize("project_key", ADMISSION_PROJECTS)
def test_register_wake_reopen_for_new_thread_clears_receipt_and_admission(
    database: Database, rpc: FakeRpc, tmp_path: Path, project_key: str
) -> None:
    from hermes_orchestrator.manifests import read_manifest_snapshot

    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="thr_old", generation=1)
    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path),
        root=root,
        expected_digest=event.manifest_digest,
    )

    registration = merger.register_wake(project_key, event, manifest=snapshot)
    assert registration.claim_token is not None
    dispatch = merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id="thr_old",
        generation=1,
        input_digest="digest-old",
    )
    assert dispatch is not None
    proof = _sample_proof(
        project_key,
        event_id=event.event_id,
        issue_id=event.issue_id,
        candidate_sha=event.candidate_sha,
        thread_id="thr_old",
        generation=1,
        dispatch_key=dispatch.dispatch_key,
        dispatched_at=dispatch.dispatched_at,
        input_digest="digest-old",
        admitted_at=_after(dispatch.dispatched_at),
    )
    assert merger.record_wake_delivery_success(
        project_key,
        thread_id="thr_old",
        generation=1,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        admission=proof,
    )
    delivered_row = _admission_wake_row(database, project_key, event.event_id)
    assert delivered_row["state"] == "delivered"
    assert _receipt_columns(delivered_row) != (None, None, None, None, None)
    assert _admission_columns(delivered_row) != (None, None, None)

    # The channel moves to a genuinely new thread/generation underneath
    # the delivered wake (a replacement) -- the next registration for
    # the SAME candidate must reopen it, and the stale receipt/admission
    # bound to the OLD task must not survive onto the reopened row.
    stamp = ADMISSION_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, generation = ?, "
            "updated_at = ? WHERE project_key = ?",
            ("thr_new", 2, stamp, project_key),
        )

    registration2 = merger.register_wake(project_key, event, manifest=snapshot)

    assert registration2.claim_token is not None
    reopened_row = _admission_wake_row(database, project_key, event.event_id)
    assert reopened_row["state"] == "claimed"
    assert _receipt_columns(reopened_row) == (None, None, None, None, None)
    assert _admission_columns(reopened_row) == (None, None, None)


# -- INFRA-342 (Sol correction 22cc6aa7): project_pauses at the claim
# boundary ---------------------------------------------------------------


def _pause_project(
    database: Database,
    *,
    project_key: str = "demo",
    reason: str = "operator hold",
    actor: str = "operator",
) -> None:
    from hermes_orchestrator.project_pauses import ProjectPauses

    ProjectPauses(database, events=EventStore(database)).pause(
        project_key, reason=reason, actor=actor
    )


def _resume_project(
    database: Database, *, project_key: str = "demo", actor: str = "operator"
) -> None:
    from hermes_orchestrator.project_pauses import ProjectPauses

    ProjectPauses(database, events=EventStore(database)).resume(
        project_key, actor=actor
    )


def _project_paused_journal(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def test_register_wake_refuses_claim_while_project_paused(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-342 (Sol correction 22cc6aa7): a durable ``project_pauses``
    row is enforced at the SAME transaction-local claim boundary as the
    durable system hold, immediately after it -- ``register_wake``'s
    durable ``pending`` row is still registered, but never claimed,
    while the project stays paused, and an explicit
    ``ProjectPauses.resume`` lets the ordinary release deliver it later,
    exactly like ``system_held``."""

    from hermes_orchestrator.manifests import read_manifest_snapshot

    stored_thread(database)  # channel ready
    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path), root=root, expected_digest=event.manifest_digest
    )
    _pause_project(database, reason="operator hold")

    registration = merger.register_wake("demo", event, manifest=snapshot)

    assert registration.state == "project_paused"
    assert registration.claim_token is None
    row = database.execute(
        "SELECT state, claim_token, thread_id FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["thread_id"] is None
    journal = _project_paused_journal(database)
    assert len(journal) == 1
    assert journal[0]["project_key"] == "demo"
    assert journal[0]["issue_id"] == event.issue_id
    assert journal[0]["project_pause"] == "operator hold"

    # A retried registration while still paused journals nothing further,
    # and the row is still exactly as it was.
    again = merger.register_wake("demo", event, manifest=snapshot)
    assert again.state == "project_paused"
    assert again.claim_token is None
    assert _project_paused_journal(database) == journal

    # Once resumed, the SAME pending wake is released exactly once.
    _resume_project(database)
    resumed = merger.register_wake("demo", event, manifest=snapshot)

    assert resumed.state == "pending"
    assert resumed.claim_token is not None
    after = database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert after["state"] == "claimed"
    assert after["claim_token"] == resumed.claim_token


def test_register_wake_project_paused_is_independent_of_other_projects(
    database: Database, tmp_path: Path
) -> None:
    """The pause is scoped to its own ``project_key`` -- an unpaused
    project's wake is unaffected."""

    merger = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "demo": _demo_project(),
            "other": _demo_project(repo_path="/repo/other"),
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES ('other', 'thr_other', 1, 'ready', ?, ?)",
            (
                datetime(2026, 8, 27, tzinfo=UTC).isoformat(),
                datetime(2026, 8, 27, tzinfo=UTC).isoformat(),
            ),
        )
    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path), root=root, expected_digest=event.manifest_digest
    )
    _pause_project(database, project_key="demo")

    other_registration = merger.register_wake("other", event, manifest=snapshot)

    assert other_registration.state == "pending"
    assert other_registration.claim_token is not None


# -- INFRA-340 Sol correction e64b01cc: github_administrative_reproof ----


def _reproof_candidate(**overrides: Any) -> Any:
    from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
    from tests.test_merge import CANDIDATE as _CANDIDATE

    arguments: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "event_id": "evt-reproof",
        "status": "FABLE_READY",
        "candidate_sha": _CANDIDATE,
        "base_sha": "4" * 40,
        "branch": "feature/eng-9",
        "linear_issues": ("ENG-9",),
        "changed_files": ("src/app.py",),
        "verification": (("uv run pytest -q", "142 passed"),),
        "blockers": (),
        "created_at": "2026-08-27T12:00:00+00:00",
    }
    arguments.update(overrides)
    return CandidateManifest(**arguments)


def test_github_administrative_reproof_confirms_the_exact_open_pull_request() -> None:
    from hermes_orchestrator.codex_merger import github_administrative_reproof
    from tests.test_merge import PROJECTS as _PROJECTS
    from tests.test_merge import FakeGitHub, open_pull, open_summary

    github = FakeGitHub()
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull()}
    reproof = github_administrative_reproof(
        projects=_PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )

    assert reproof("demo", _reproof_candidate()) is True


def test_github_administrative_reproof_refuses_with_no_open_pull_request() -> None:
    """Zero open pull requests is the ORDINARY intake shape
    ``GitHubIntakeGate.validate`` accepts vacuously -- but it is exactly
    the condition this repair must NOT accept, since it is proving a
    pull request NOW exists, not merely that none conflicts."""

    from hermes_orchestrator.codex_merger import github_administrative_reproof
    from tests.test_merge import PROJECTS as _PROJECTS
    from tests.test_merge import FakeGitHub

    github = FakeGitHub()
    github.open_pulls = ()
    reproof = github_administrative_reproof(
        projects=_PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )

    assert reproof("demo", _reproof_candidate()) is False


def test_github_administrative_reproof_refuses_with_multiple_open_pull_requests() -> (
    None
):
    from hermes_orchestrator.codex_merger import github_administrative_reproof
    from tests.test_merge import PROJECTS as _PROJECTS
    from tests.test_merge import FakeGitHub, open_pull, open_summary

    github = FakeGitHub()
    github.open_pulls = (open_summary(number=14), open_summary(number=15))
    github.full_pulls = {14: open_pull(number=14), 15: open_pull(number=15)}
    reproof = github_administrative_reproof(
        projects=_PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )

    assert reproof("demo", _reproof_candidate()) is False


@pytest.mark.parametrize(
    "override",
    [
        {"head_sha": "9" * 40},
        {"base_ref": "develop"},
        {"mergeable": False},
        {"state": "closed"},
        {"draft": True},
        {"head_repository": "someone-else/demo"},
    ],
)
def test_github_administrative_reproof_refuses_a_mismatched_pull_request(
    override: dict[str, Any],
) -> None:
    from hermes_orchestrator.codex_merger import github_administrative_reproof
    from tests.test_merge import PROJECTS as _PROJECTS
    from tests.test_merge import FakeGitHub, open_pull, open_summary

    github = FakeGitHub()
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(**override)}
    reproof = github_administrative_reproof(
        projects=_PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )

    assert reproof("demo", _reproof_candidate()) is False


def test_github_administrative_reproof_refuses_an_unknown_project() -> None:
    from hermes_orchestrator.codex_merger import github_administrative_reproof
    from tests.test_merge import PROJECTS as _PROJECTS
    from tests.test_merge import FakeGitHub, open_pull, open_summary

    github = FakeGitHub()
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull()}
    reproof = github_administrative_reproof(
        projects=_PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )

    assert reproof("nonexistent", _reproof_candidate()) is False


# -- INFRA-340 Sol correction e64b01cc: register_wake's fresh-attempt ----
# recovery for a completed same-candidate administrative return. The
# full end-to-end shape (real ReviewService, real GitHubIntakeGate-backed
# reproof, claim through settlement) lives in
# ``tests/test_same_sha_retry.py``; these exercise register_wake's own
# decision logic directly and cheaply, with the reviews row seeded by
# hand (this module owns codex_merger.py, not reviews.py's settlement
# path).


def _second_wake_fixture(root: Path, *, event_id: str = "evt-2") -> Any:
    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        wake_event_for,
        write_manifest,
    )

    root.mkdir(exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha="1" * 40,
        base_sha="2" * 40,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-27T12:05:00+00:00",
    )
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha="1" * 40)
    return wake_event_for(manifest, path)


def _seed_completed_review(
    database: Database, *, event_id: str, issue_id: str, reviewed_sha: str,
    reason: str | None,
) -> None:
    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, merge_sha, reason, "
            "projection_json, created_at, updated_at"
            ") VALUES (?, 'demo', ?, ?, 'j-paterson/demo', 'feature/eng-9', "
            "0, ?, 'corrections_required', NULL, ?, NULL, ?, ?)",
            (
                f"review:demo:{event_id}",
                issue_id,
                event_id,
                reviewed_sha,
                reason,
                stamp,
                stamp,
            ),
        )


def _complete_original_wake(
    merger: CodexMerger, database: Database, root: Path
) -> Any:
    from hermes_orchestrator.manifests import read_manifest_snapshot

    stored_thread(database)
    original = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(original.manifest_path),
        root=root,
        expected_digest=original.manifest_digest,
    )
    registration = merger.register_wake("demo", original, manifest=snapshot)
    assert registration.claim_token is not None
    assert merger.record_wake_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id=original.event_id,
        claim_token=registration.claim_token,
    )
    assert merger.admit_wake(
        "demo", original, thread_id="thr_stored", generation=1, manifest=snapshot
    )
    assert merger.complete_admitted_wake("demo", original.event_id)
    return original


def test_register_wake_adopts_a_fresh_attempt_after_a_completed_administrative_review(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.codex_merger import MERGER_FRESH_ATTEMPT_ADOPTED_EVENT
    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    original = _complete_original_wake(merger, database, root)
    _seed_completed_review(
        database,
        event_id=original.event_id,
        issue_id=original.issue_id,
        reviewed_sha=original.candidate_sha,
        reason="administrative_condition:missing_pull_request",
    )

    fresh = _second_wake_fixture(root)
    fresh_snapshot = read_manifest_snapshot(
        Path(fresh.manifest_path), root=root, expected_digest=fresh.manifest_digest
    )
    recovering = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        administrative_reproof=lambda project_key, candidate: True,
    )

    registration = recovering.register_wake("demo", fresh, manifest=fresh_snapshot)

    assert registration.state == "pending"
    assert registration.claim_token is not None
    row = database.execute(
        "SELECT event_id, state FROM wake_deliveries WHERE project_key = "
        "'demo' AND candidate_sha = ?",
        (original.candidate_sha,),
    ).fetchone()
    assert row["event_id"] == fresh.event_id
    assert row["state"] == "claimed"
    journal = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?",
        (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
    ).fetchall()
    assert len(journal) == 1
    payload = json.loads(journal[0]["payload_json"])
    assert payload["prior_review_id"] == f"review:demo:{original.event_id}"
    assert payload["administrative_condition"] == "missing_pull_request"
    assert payload["candidate_sha"] == original.candidate_sha

    # Idempotent: re-registering the identical fresh event a second time
    # (a retried registration, a replayed queue message) changes nothing
    # further and journals no duplicate.
    again = recovering.register_wake("demo", fresh, manifest=fresh_snapshot)
    assert again.state == "in_flight"
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = ?",
        (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
    ) == 1


def test_register_wake_stays_terminal_for_a_substantive_completed_review(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """No ``reason`` marker at all (an ordinary substantive
    corrections_required return) must never be treated as
    administrative -- the completed candidate stays exactly terminal,
    with zero writes and no reproof consulted."""

    from hermes_orchestrator.codex_merger import MERGER_FRESH_ATTEMPT_ADOPTED_EVENT
    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    original = _complete_original_wake(merger, database, root)
    _seed_completed_review(
        database,
        event_id=original.event_id,
        issue_id=original.issue_id,
        reviewed_sha=original.candidate_sha,
        reason=None,
    )

    fresh = _second_wake_fixture(root)
    fresh_snapshot = read_manifest_snapshot(
        Path(fresh.manifest_path), root=root, expected_digest=fresh.manifest_digest
    )
    calls: list[tuple[str, Any]] = []
    recovering = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        administrative_reproof=lambda project_key, candidate: calls.append(
            (project_key, candidate)
        )
        or True,
    )

    registration = recovering.register_wake("demo", fresh, manifest=fresh_snapshot)

    assert registration.state == "completed"
    assert registration.claim_token is None
    row = database.execute(
        "SELECT event_id, state FROM wake_deliveries WHERE project_key = "
        "'demo' AND candidate_sha = ?",
        (original.candidate_sha,),
    ).fetchone()
    assert row["event_id"] == original.event_id
    assert row["state"] == "completed"
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = ?",
        (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
    ) == 0
    assert calls == []


def test_register_wake_stays_terminal_when_reproof_is_unwired(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Every existing caller/test that never wires ``administrative_reproof``
    (the default ``None``) is byte-compatible: a completed administrative
    review is never eligible for recovery at all."""

    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    original = _complete_original_wake(merger, database, root)
    _seed_completed_review(
        database,
        event_id=original.event_id,
        issue_id=original.issue_id,
        reviewed_sha=original.candidate_sha,
        reason="administrative_condition:missing_pull_request",
    )

    fresh = _second_wake_fixture(root)
    fresh_snapshot = read_manifest_snapshot(
        Path(fresh.manifest_path), root=root, expected_digest=fresh.manifest_digest
    )

    registration = merger.register_wake("demo", fresh, manifest=fresh_snapshot)

    assert registration.state == "completed"
    assert registration.claim_token is None


def test_register_wake_stays_terminal_when_the_condition_fails_to_reprove(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    original = _complete_original_wake(merger, database, root)
    _seed_completed_review(
        database,
        event_id=original.event_id,
        issue_id=original.issue_id,
        reviewed_sha=original.candidate_sha,
        reason="administrative_condition:missing_pull_request",
    )

    fresh = _second_wake_fixture(root)
    fresh_snapshot = read_manifest_snapshot(
        Path(fresh.manifest_path), root=root, expected_digest=fresh.manifest_digest
    )
    recovering = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        administrative_reproof=lambda project_key, candidate: False,
    )

    registration = recovering.register_wake("demo", fresh, manifest=fresh_snapshot)

    assert registration.state == "completed"
    assert registration.claim_token is None
    row = database.execute(
        "SELECT event_id FROM wake_deliveries WHERE project_key = 'demo' "
        "AND candidate_sha = ?",
        (original.candidate_sha,),
    ).fetchone()
    assert row["event_id"] == original.event_id


def test_register_wake_stays_terminal_when_the_reproof_port_raises(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """An injected reproof port is untrusted: any exception it raises is
    "not proven", never a crash into the caller's transaction."""

    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = tmp_path / "wake-manifests"
    original = _complete_original_wake(merger, database, root)
    _seed_completed_review(
        database,
        event_id=original.event_id,
        issue_id=original.issue_id,
        reviewed_sha=original.candidate_sha,
        reason="administrative_condition:missing_pull_request",
    )

    fresh = _second_wake_fixture(root)
    fresh_snapshot = read_manifest_snapshot(
        Path(fresh.manifest_path), root=root, expected_digest=fresh.manifest_digest
    )

    def _raises(project_key: str, candidate: Any) -> bool:
        raise RuntimeError("github is unavailable")

    recovering = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 8, 27, tzinfo=UTC),
        administrative_reproof=_raises,
    )

    registration = recovering.register_wake("demo", fresh, manifest=fresh_snapshot)

    assert registration.state == "completed"
    assert registration.claim_token is None


# ---------------------------------------------------------------------------
# INFRA-304 (Sol correction f522683d, packet 1): an already-bound Merger
# adopts the NEWLY resolved package at its next real candidate intake.
# ---------------------------------------------------------------------------

_LEGACY_MERGER_PROMPT = "# legacy merger contract\n\nNo review contract here.\n"
_CURRENT_MERGER_PROMPT = "# current merger contract\n\nReview each operation.\n"


def _contract_adoption_events(database: Database) -> list[dict[str, Any]]:
    from hermes_orchestrator.codex_merger import MERGER_CONTRACT_ADOPTED_EVENT

    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "ORDER BY sequence",
            (MERGER_CONTRACT_ADOPTED_EVENT,),
        ).fetchall()
    ]


def _bound_merger_at_fif_1(
    database: Database, tmp_path: Path
) -> tuple[CodexMerger, SeatPackageBinder, RolePackageStore, str, Settings]:
    """The live 2026-09-10 shape: a ready channel recorded at ``fif-1``,
    bound to a frozen package whose instructions predate the review
    contract asset entirely, while the CURRENT configuration resolves a
    package that carries it."""

    prompts = tmp_path / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "codex-merger-current.md").write_text(
        _CURRENT_MERGER_PROMPT, encoding="utf-8"
    )
    (prompts / REVIEW_CONTRACT_PROMPT_FILE).write_text(
        PACKAGED_REVIEW_CONTRACT, encoding="utf-8"
    )
    project = _demo_project()
    settings = _settings_with_merger_override(
        tmp_path,
        project,
        RoleBindingOverride(prompt_file="codex-merger-current.md"),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=_prompt_resolver
    )

    binding = settings.roles.resolve("demo", "merger")
    frozen = resolve_snapshot(
        RolePackageSource(
            package_id=binding.role_package,
            role="merger",
            instructions=_LEGACY_MERGER_PROMPT,
            required_skills=(),
            optional_skills=(),
            goal=MERGER_GOAL,
            policy=settings.policy.throughput.model_dump(),
            binding={
                "runtime": binding.runtime,
                "model": binding.model,
                "capabilities": list(binding.capabilities),
                "max_slices": binding.max_slices,
            },
        )
    )
    store.bind("thr_legacy_fif1", 1, frozen)

    stamp = datetime(2026, 8, 27, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "contract_version, created_at, updated_at"
            ") VALUES ('demo', 'thr_legacy_fif1', 1, 'ready', 'main', "
            "'fif-1', ?, ?)",
            (stamp, stamp),
        )

    merger = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={"demo": project},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 9, 15, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )
    return merger, binder, store, frozen.content_hash, settings


@pytest.mark.asyncio
async def test_bound_merger_at_fif_1_adopts_the_new_package_once_on_real_intake(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-304 required test 2: a channel still recorded at ``fif-1``,
    bound to a frozen package that carries no review contract, adopts the
    NEWLY resolved package content at its next REAL candidate intake --
    exactly one delivery, recorded only after that delivery is confirmed,
    with desired versus actually delivered identity journaled -- and a
    replay of the very same intake passes straight through with no second
    nudge and no further package transition."""

    merger, binder, store, frozen_hash, _ = _bound_merger_at_fif_1(
        database, tmp_path
    )
    desired = binder.preview_snapshot("demo", "merger")
    assert desired is not None
    assert desired.content_hash != frozen_hash

    event = wake_fixture(tmp_path / "wake-manifests")
    inner = _FakeDelivery(thread_id="thr_legacy_fif1", generation=1)
    wrapped = ContractAwareDelivery(merger=merger, inner=inner)

    result = await wrapped.deliver("demo", event)

    # Exactly one delivery -- the contract rides the intake, never a
    # separate turn, and nothing was woken to receive it.
    assert result.delivered is True
    assert len(inner.calls) == 1
    rendered = inner.calls[0][1].render(1)
    assert rendered.startswith(f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}")
    # The body is the NEWLY resolved package, not the frozen one.
    assert _CURRENT_MERGER_PROMPT.strip() in rendered
    assert "# legacy merger contract" not in rendered
    assert REVIEW_CONTRACT_MARKER in rendered
    # The original wake fields are untouched.
    assert inner.calls[0][1].event_id == event.event_id

    # The receipt names the delivered contract version...
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == MERGER_CONTRACT_VERSION
    # ... and the delivered package is durably resolvable at the exact
    # identity that was recorded, carrying exactly what was delivered.
    stored = store.snapshot(desired.content_hash)
    assert stored is not None
    assert json.loads(stored.canonical_json)["instructions"] in rendered

    journaled = _contract_adoption_events(database)
    assert len(journaled) == 1
    assert journaled[0] == {
        "project_key": "demo",
        "thread_id": "thr_legacy_fif1",
        "generation": 1,
        "desired_contract_version": MERGER_CONTRACT_VERSION,
        "delivered_contract_version": MERGER_CONTRACT_VERSION,
        "desired_package_hash": desired.content_hash,
        "delivered_package_hash": desired.content_hash,
        "bound_package_hash": frozen_hash,
        # The durable OPERATIVE selection this adoption made.
        "operative_package_hash": desired.content_hash,
    }

    # The seat's own immutable binding is untouched: package history is
    # append-only, never rewritten by an adoption.
    still_bound = store.bound("thr_legacy_fif1", 1)
    assert still_bound is not None
    assert still_bound.content_hash == frozen_hash
    # ... and the delivered package is what the channel now OPERATES
    # under, as an appended successor binding.
    operative = store.operative("thr_legacy_fif1", 1)
    assert operative is not None
    assert operative.content_hash == desired.content_hash
    lineage = store.continuation_history("thr_legacy_fif1", 1)
    assert [binding.content_hash for binding in lineage] == [desired.content_hash]

    # --- Replay -------------------------------------------------------
    inner.calls.clear()
    replayed = await wrapped.deliver("demo", event)

    assert replayed.delivered is True
    assert len(inner.calls) == 1
    # Transparent pass-through: the caller's OWN event object, unprefixed.
    assert inner.calls[0][1] is event
    assert inner.calls[0][1].render(1) == event.render(1)
    assert len(_contract_adoption_events(database)) == 1
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == MERGER_CONTRACT_VERSION


@pytest.mark.asyncio
async def test_the_adopted_package_is_the_operative_body_after_restart_and_replay(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-304 required test 1 (Sol correction ce7bed08): the adopted
    package identity is an OPERATIVE durable selection, not only an event
    payload.

    An old ``fif-1`` Merger adopts on ONE real intake. The process is then
    reconstructed exactly as it comes back after a restart, a resume, or a
    post-compaction re-render -- a brand-new ``CodexMerger`` over the same
    durable state, whose live configuration has meanwhile moved on again
    -- and every contract rendering resolves the EXACT snapshot that was
    recorded as delivered: never the frozen pre-contract body the seat is
    still bound to, and never the newer configured body nobody has
    delivered. Replay through the very same seam is still a transparent
    pass-through with no second nudge.

    Entry point: the production ``ContractAwareDelivery.deliver`` seam and
    ``CodexMerger._contract_delivery_for`` -- the one place a contract
    body is rendered, shared by the launch delivery, the real-intake
    adoption, and the two receipt re-render paths.
    """

    merger, binder, _store, frozen_hash, settings = _bound_merger_at_fif_1(
        database, tmp_path
    )
    delivered_snapshot = binder.preview_snapshot("demo", "merger")
    assert delivered_snapshot is not None
    delivered_body = json.loads(delivered_snapshot.canonical_json)["instructions"]

    event = wake_fixture(tmp_path / "wake-manifests")
    inner = _FakeDelivery(thread_id="thr_legacy_fif1", generation=1)
    dispatched = await ContractAwareDelivery(merger=merger, inner=inner).deliver(
        "demo", event
    )
    assert dispatched.delivered is True
    dispatched_message = inner.calls[0][1].render(1)

    # --- The live configuration moves on AGAIN --------------------------
    # Nothing has delivered this third package, so it must never become
    # the operative body of a channel already recorded at fif-2.
    (tmp_path / "prompts" / "codex-merger-current.md").write_text(
        "# even newer merger contract\n\nA later edit nobody delivered.\n",
        encoding="utf-8",
    )

    # --- Restart / resume / post-compaction reconstruction --------------
    # A brand-new process over the same durable state: new store, new
    # binder, new merger. Nothing in memory survives.
    restarted_store = RolePackageStore(database)
    restarted_binder = SeatPackageBinder(
        restarted_store, settings=settings, prompt_resolver=_prompt_resolver
    )
    undelivered = restarted_binder.preview_snapshot("demo", "merger")
    assert undelivered is not None
    assert undelivered.content_hash != delivered_snapshot.content_hash

    restarted = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={"demo": _demo_project()},
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 9, 16, tzinfo=UTC),
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=restarted_binder,
        package_store=restarted_store,
    )

    message, package = restarted._contract_delivery_for("thr_legacy_fif1", 1)

    # The operative body IS the exact recorded delivered snapshot...
    assert delivered_body in message
    assert REVIEW_CONTRACT_MARKER in message
    # ... and the receipt re-render paths reproduce the dispatched
    # message byte for byte.
    assert message == dispatched_message.split("\n\n" + event.render(1))[0]
    # ... not the frozen fif-1 package the seat is still bound to ...
    assert "# legacy merger contract" not in message
    # ... and not the newer configured package nobody delivered.
    assert "even newer merger contract" not in message
    # An already-adopted channel renders from its own bound package, so
    # there is no fresh package identity to record a second time.
    assert package is None

    # The durable selection is a real binding, not a payload field.
    assert restarted_store.bound("thr_legacy_fif1", 1).content_hash == frozen_hash
    operative = restarted_store.operative("thr_legacy_fif1", 1)
    assert operative is not None
    assert operative.content_hash == delivered_snapshot.content_hash

    # --- Replay through the same seam -----------------------------------
    replay_inner = _FakeDelivery(thread_id="thr_legacy_fif1", generation=1)
    replayed = await ContractAwareDelivery(
        merger=restarted, inner=replay_inner
    ).deliver("demo", event)

    assert replayed.delivered is True
    assert len(replay_inner.calls) == 1
    # The caller's OWN event object, unprefixed: no second nudge.
    assert replay_inner.calls[0][1] is event
    assert len(_contract_adoption_events(database)) == 1
    # No second package transition either: the lineage stayed at one.
    assert [
        binding.content_hash
        for binding in restarted_store.continuation_history("thr_legacy_fif1", 1)
    ] == [delivered_snapshot.content_hash]


@pytest.mark.asyncio
async def test_a_failed_adoption_delivery_records_nothing_and_retries_next_intake(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-304: delivery is recorded only after it succeeds. A delivery
    the adapter reports as NOT delivered leaves the channel at ``fif-1``
    with nothing journaled, so the next real intake adopts again rather
    than the channel being silently marked adopted."""

    merger, _binder, _store, _frozen_hash, _ = _bound_merger_at_fif_1(
        database, tmp_path
    )
    event = wake_fixture(tmp_path / "wake-manifests")

    class _RefusingDelivery:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        async def deliver(self, project_key: str, wake: Any) -> Any:
            self.calls.append((project_key, wake))
            return _FakeDeliveryResult(
                delivered=False,
                thread_id="thr_legacy_fif1",
                generation=1,
                reason="blocked",
            )

    refusing = _RefusingDelivery()
    await ContractAwareDelivery(merger=merger, inner=refusing).deliver("demo", event)

    assert len(refusing.calls) == 1
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == "fif-1"
    assert _contract_adoption_events(database) == []

    inner = _FakeDelivery(thread_id="thr_legacy_fif1", generation=1)
    await ContractAwareDelivery(merger=merger, inner=inner).deliver("demo", event)
    assert REVIEW_CONTRACT_MARKER in inner.calls[0][1].render(1)
    assert len(_contract_adoption_events(database)) == 1


@pytest.mark.asyncio
async def test_a_stale_channel_is_never_woken_solely_to_adopt_the_contract(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-304 required test 3 (Merger half): a ready channel still at
    ``fif-1`` is left completely alone while no real candidate exists --
    no turn is started, no heartbeat, no transition -- and an ordinary
    resume of that idle thread still sends only its durable goal."""

    merger, _, _, _frozen_hash, _ = _bound_merger_at_fif_1(database, tmp_path)
    rpc = merger._rpc
    assert isinstance(rpc, FakeRpc)
    rpc.respond(
        "thread/read",
        {
            "thread": {
                "id": "thr_legacy_fif1",
                "model": MERGER_MODEL,
                "modelProvider": MERGER_PROVIDER,
            }
        },
    )

    # Merely existing adopts nothing.
    assert rpc.methods == []
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == "fif-1"

    thread = await merger.ensure_thread("demo")

    assert thread.thread_id == "thr_legacy_fif1"
    # No turn/start: an idle thread is never woken to restate the rule.
    assert "turn/start" not in rpc.methods
    assert database.scalar(
        "SELECT contract_version FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ) == "fif-1"
    assert _contract_adoption_events(database) == []


# ---------------------------------------------------------------------------
# INFRA-380 correction 04a86433: the admission-identity-ambiguity latch
# (``transport_state.admission_identity_ambiguity_latched``), consulted by
# ``_ambiguous_predecessor`` over the FULL ``wake_admission.*`` journal
# rather than only its single most recently written row.
# ---------------------------------------------------------------------------


def test_admission_identity_ambiguity_latch_survives_transient_retries() -> None:
    """The durable ``admission_identity_ambiguous`` marker latches and
    stays latched through any number of intervening transient
    ``retry_pending`` reasons -- ``owner_unreadable``, ``admission_
    uncertain``, or anything else -- clearing ONLY on a named positive
    resolution or terminal settlement event
    (:data:`hermes_orchestrator.transport_state.
    WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS`). This is the exact defect
    the correction fixes: the original ``_ambiguous_predecessor`` looked
    only at the single newest journaled row, so a transient reason
    observed AFTER the ambiguous marker silently cleared the fence."""

    from hermes_orchestrator.transport_state import (
        WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS,
        admission_identity_ambiguity_latched,
    )

    ambiguous = ("wake_admission.retry_pending", "admission_identity_ambiguous")

    # No events at all, or events that never mention the ambiguous
    # reason: never latched.
    assert admission_identity_ambiguity_latched([]) is False
    assert (
        admission_identity_ambiguity_latched(
            [
                ("wake_admission.queued", None),
                ("wake_admission.requested", None),
                ("wake_admission.retry_pending", "task_active"),
            ]
        )
        is False
    )

    # The ambiguous marker alone latches.
    assert admission_identity_ambiguity_latched([ambiguous]) is True

    # This is the correction's exact reproduction: ambiguous, then an
    # ordinary transient retry_pending observation -- STILL latched.
    for transient_reason in ("owner_unreadable", "admission_uncertain"):
        assert (
            admission_identity_ambiguity_latched(
                [ambiguous, ("wake_admission.retry_pending", transient_reason)]
            )
            is True
        )

    # Any number of intervening transient retries, in any mix, never
    # clears it.
    assert (
        admission_identity_ambiguity_latched(
            [
                ambiguous,
                ("wake_admission.retry_pending", "owner_unreadable"),
                ("wake_admission.retry_pending", "admission_uncertain"),
                ("wake_admission.retry_pending", "owner_unreadable"),
                ("wake_admission.retry_pending", "task_active"),
            ]
        )
        is True
    )

    # Every enumerated clearing event, following the ambiguous marker
    # (with transient noise in between), clears the latch.
    for clearing_event in WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS:
        assert (
            admission_identity_ambiguity_latched(
                [
                    ambiguous,
                    ("wake_admission.retry_pending", "owner_unreadable"),
                    (clearing_event, None),
                ]
            )
            is False
        )

    # A clearing event does not retroactively protect against a LATER
    # fresh ambiguous marker -- the latch re-engages exactly as before,
    # a second independent occurrence.
    assert (
        admission_identity_ambiguity_latched(
            [
                ambiguous,
                ("wake_admission.committed", None),
                ("wake_admission.requested", None),
                ambiguous,
            ]
        )
        is True
    )

    # Order matters: a clearing event BEFORE the ambiguous marker never
    # suppresses it.
    assert (
        admission_identity_ambiguity_latched(
            [("wake_admission.committed", None), ambiguous]
        )
        is True
    )


# ---------------------------------------------------------------------------
# INFRA-380 correction 61c21e31: ``wake_admission.reconciled``/``.admitted``
# are PRELIMINARY proof observations ``codex_queue._deliver_owner_only``
# journals through its own independent write BEFORE ever attempting the
# authoritative ``record_wake_delivery_success``/``record_pending_wake_
# admission`` compare-and-set (codex_queue.py ~1437-1464, ~3237-3258); a
# reconciled or freshly-admitted proof can be durably observed and the CAS
# can still miss right after (the claim lapsing, the channel moving, a
# competing writer), leaving the row pending/unclaimed with NO committed
# admission at all. Only ``wake_admission.committed`` -- appended in the
# SAME transaction as that CAS (codex_merger.py ~4797-4823, ~4986-5012) --
# may clear the latch.
# ---------------------------------------------------------------------------


def test_preliminary_proof_events_never_clear_the_ambiguity_latch() -> None:
    """Required test 2: table-drive both preliminary event types --
    ``wake_admission.reconciled`` (a positive exact-turn proof bound
    before the commit attempt) and ``wake_admission.admitted`` (a
    positive fresh-start proof, the identical pre-commit gap) -- proving
    NEITHER clears the durable ``admission_identity_ambiguous`` latch,
    alone or repeated, unless the coupled ``wake_admission.committed``
    transition is also present. ``wake_admission.pending_reconciled`` is
    checked separately: it is ``PendingWakeAdmissions.reconcile``'s own
    later, separately-transacted audit trim, appended only after
    ``record_pending_wake_admission``'s transaction (which already
    appended ``committed``) has returned, so it is never itself durably
    coupled to the row transition either."""

    from hermes_orchestrator.transport_state import (
        WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS,
        admission_identity_ambiguity_latched,
    )

    # The correction's whole point: the clearing set is exactly the one
    # transition durably coupled to the authoritative row CAS.
    assert frozenset(
        {"wake_admission.committed"}
    ) == WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS

    ambiguous = ("wake_admission.retry_pending", "admission_identity_ambiguous")

    for preliminary_event in ("wake_admission.reconciled", "wake_admission.admitted"):
        # A preliminary proof alone, right after the ambiguous marker --
        # exactly what a lost authoritative CAS leaves behind -- never
        # clears the latch.
        assert (
            admission_identity_ambiguity_latched([ambiguous, (preliminary_event, None)])
            is True
        )

        # Nor does repeating it: every retry re-observes the same proof
        # right before each lost CAS attempt.
        assert (
            admission_identity_ambiguity_latched(
                [
                    ambiguous,
                    (preliminary_event, None),
                    ("wake_admission.retry_pending", "owner_unreadable"),
                    (preliminary_event, None),
                ]
            )
            is True
        )

        # Only the COUPLED ``committed`` transition, following the
        # preliminary observation, actually clears it.
        assert (
            admission_identity_ambiguity_latched(
                [
                    ambiguous,
                    (preliminary_event, None),
                    ("wake_admission.committed", None),
                ]
            )
            is False
        )

    # ``pending_reconciled`` alone never clears the latch either.
    assert (
        admission_identity_ambiguity_latched(
            [ambiguous, ("wake_admission.pending_reconciled", None)]
        )
        is True
    )
    # Nor does it additionally suppress anything alongside a genuine
    # ``committed`` transition -- redundant with it, never required.
    assert (
        admission_identity_ambiguity_latched(
            [
                ambiguous,
                ("wake_admission.committed", None),
                ("wake_admission.pending_reconciled", None),
            ]
        )
        is False
    )


def test_read_channel_during_another_connection_write(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    database.execute("PRAGMA busy_timeout=0")
    writer = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "UPDATE reviewer_channels SET state='uncertain' WHERE project_key='demo'"
        )
        channel = merger.read_channel("demo")
        assert channel is not None
        assert channel.thread_id == "thr_stored"
        assert channel.state == "ready"
        assert writer.in_transaction
        writer.execute("COMMIT")
        assert merger.read_channel("demo").state == "uncertain"
    finally:
        writer.close()


def test_read_channel_inside_owning_transaction(
    merger: CodexMerger, database: Database
) -> None:
    stored_thread(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state='uncertain' WHERE project_key='demo'"
        )
        channel = merger.read_channel("demo")
        assert channel is not None and channel.state == "uncertain"
        assert connection.in_transaction
    assert merger.read_channel("demo").state == "uncertain"


# INFRA-442: release order is PRIORITY first, then age. The queue used
# to be strict first-in-first-out, so a priority-1 fix that unblocks the
# system waited behind a day of priority-2 feature lanes and the
# Reviewer had no way to reorder (release is daemon-owned, INFRA-221).
# These drive the production selection path,
# ``CodexMerger.next_releasable_candidate``, over a real migrated
# SQLite; ``admitted_issues.priority`` (already set by
# ``queue-add --priority``) is the only order key added.


def _seed_priority_wake(
    database: Database,
    project_key: str,
    issue_id: str,
    *,
    priority: int | None,
    minute: int,
) -> str:
    """One durably ``pending`` wake for ``issue_id``, created ``minute``
    minutes into the admission clock, with -- or, for ``priority=None``,
    deliberately WITHOUT -- an ``admitted_issues`` row."""

    event_id = f"evt-{issue_id}"
    created_at = (ADMISSION_NOW + timedelta(minutes=minute)).isoformat()
    _seed_admission_wake(
        database,
        project_key,
        event_id=event_id,
        issue_id=issue_id,
        candidate_sha=hashlib.sha1(issue_id.encode()).hexdigest(),
        state="pending",
        claim_token=None,
        created_at=created_at,
    )
    if priority is not None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
                (issue_id, project_key, priority, created_at, created_at),
            )
    return event_id


def test_release_returns_the_priority_one_wake_before_older_priority_twos(
    database: Database, rpc: FakeRpc
) -> None:
    # The September 21 evidence in miniature: INFRA-421 (priority 1)
    # arrived hours after two priority-2 lanes and sat behind them.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    _seed_priority_wake(database, project_key, "INFRA-416", priority=2, minute=1)
    _seed_priority_wake(database, project_key, "INFRA-417", priority=2, minute=2)
    urgent = _seed_priority_wake(
        database, project_key, "INFRA-421", priority=1, minute=3
    )

    released = merger.next_releasable_candidate(project_key)

    assert released is not None
    assert (released.event_id, released.issue_id) == (urgent, "INFRA-421")


def test_release_keeps_first_in_first_out_order_within_one_priority(
    database: Database, rpc: FakeRpc
) -> None:
    # Equal priorities keep today's order EXACTLY: oldest ``created_at``
    # first, ``rowid`` only as the tiebreak for an identical stamp. The
    # rows are seeded youngest-first so insertion order (rowid) is the
    # reverse of age -- age, not rowid, has to decide.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    _seed_priority_wake(database, project_key, "INFRA-425", priority=2, minute=9)
    oldest = _seed_priority_wake(
        database, project_key, "INFRA-423", priority=2, minute=4
    )
    _seed_priority_wake(database, project_key, "INFRA-424", priority=2, minute=7)

    released = merger.next_releasable_candidate(project_key)

    assert released is not None
    assert (released.event_id, released.issue_id) == (oldest, "INFRA-423")

    # Same priority AND the same stamp: ``wake.rowid`` is the tiebreak,
    # so the row registered first wins and the WHOLE tie is ordered by
    # registration -- asserted in both positions by walking past the
    # winner, not just on the single head. The tie is seeded AGAINST
    # event-id order on purpose. The plan for this query is ``SEARCH
    # wake USING INDEX sqlite_autoindex_wake_deliveries_1
    # (project_key=?)`` -- ``wake_deliveries``'s primary key is
    # ``(project_key, event_id)`` -- so the sorter is fed in EVENT_ID
    # order, not rowid order. Register ``INFRA-402`` first and the two
    # disagree: delete ``, wake.rowid ASC`` and ``evt-INFRA-401`` takes
    # the tie instead of the row that was registered first.
    first_of_the_tie = _seed_priority_wake(
        database, project_key, "INFRA-402", priority=2, minute=1
    )
    second_of_the_tie = _seed_priority_wake(
        database, project_key, "INFRA-401", priority=2, minute=1
    )

    tied = merger.next_releasable_candidate(project_key)
    behind = merger.next_releasable_candidate(
        project_key, skip_event_ids=(first_of_the_tie,)
    )

    assert tied is not None and behind is not None
    assert (tied.event_id, behind.event_id) == (first_of_the_tie, second_of_the_tie)


def test_release_returns_the_seat_dispatch_holder_before_any_priority(
    database: Database, rpc: FakeRpc
) -> None:
    # INFRA-393's fence is untouched: a seat wake already dispatched to
    # the current seat is returned ITSELF (its own redelivery is what
    # commits its admission) and nothing is offered around it -- not
    # even a higher-priority candidate.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    _seed_admission_channel(database, project_key, thread_id="seat-1", generation=4)
    holder = _seed_priority_wake(
        database, project_key, "INFRA-374", priority=3, minute=1
    )
    _seed_priority_wake(database, project_key, "INFRA-430", priority=1, minute=2)
    _seat_dispatch(database, merger, project_key, holder)

    released = merger.next_releasable_candidate(project_key)

    assert released is not None
    assert (released.event_id, released.issue_id) == (holder, "INFRA-374")


def _seat_dispatch(
    database: Database,
    merger: CodexMerger,
    project_key: str,
    event_id: str,
) -> None:
    """Give ``event_id`` a live seat dispatch: a receipt bound to the
    project's current reviewer channel plus the published
    ``seat_packets`` row ``_seat_dispatch_holder`` joins to."""

    stamp = ADMISSION_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'claimed', "
            "claim_token = 'seat-claim', claim_expires_at = ? "
            "WHERE project_key = ? AND event_id = ?",
            ((ADMISSION_NOW + timedelta(minutes=5)).isoformat(), project_key, event_id),
        )
    dispatch = merger.record_wake_dispatch(
        project_key,
        event_id,
        claim_token="seat-claim",
        thread_id="seat-1",
        generation=4,
        input_digest="seat-digest",
    )
    assert dispatch is not None
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_packets("
            "packet_id, packet_type, project_key, role, seat_id, "
            "seat_generation, session_id, subject_ref, dispatch_key, body, "
            "body_sha256, state, created_at) VALUES "
            "(?, 'candidate_wake', ?, 'reviewer', 'seat-1', 4, 'sess-1', ?, "
            "?, '{}', ?, 'published', ?)",
            (
                f"pkt-{event_id}",
                project_key,
                event_id,
                dispatch.dispatch_key,
                "e" * 64,
                stamp,
            ),
        )
        # Back to ``pending``: dispatched, not yet admitted -- the exact
        # state INFRA-393 fences.
        connection.execute(
            "UPDATE wake_deliveries SET state = 'pending', "
            "claim_token = NULL, claim_expires_at = NULL "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        )


def test_release_skip_event_ids_walks_on_in_the_new_priority_order(
    database: Database, rpc: FakeRpc
) -> None:
    # INFRA-404's walk is unchanged in kind: a wake this pass already
    # tried is stepped over. Priority only changes the order it walks,
    # so the step lands on the NEXT priority-1 wake, not on the older
    # priority-2 one.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    _seed_priority_wake(database, project_key, "INFRA-419", priority=2, minute=1)
    first_urgent = _seed_priority_wake(
        database, project_key, "INFRA-403", priority=1, minute=2
    )
    second_urgent = _seed_priority_wake(
        database, project_key, "INFRA-420", priority=1, minute=3
    )

    assert merger.next_releasable_candidate(project_key) is not None
    walked = merger.next_releasable_candidate(
        project_key, skip_event_ids=(first_urgent,)
    )

    assert walked is not None
    assert (walked.event_id, walked.issue_id) == (second_urgent, "INFRA-420")


def test_release_sorts_a_wake_with_no_admitted_row_last_and_still_offers_it(
    database: Database, rpc: FakeRpc
) -> None:
    # A wake whose issue has no ``admitted_issues`` row has no priority
    # at all. It must sort BELOW every admitted wake -- including the
    # lowest priority in use -- by an explicit ordering term, not by
    # SQLite's own NULL collation, and it must still be releasable once
    # it is the only candidate left.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    unadmitted = _seed_priority_wake(
        database, project_key, "INFRA-999", priority=None, minute=1
    )
    lowest = _seed_priority_wake(
        database, project_key, "INFRA-432", priority=4, minute=2
    )

    released = merger.next_releasable_candidate(project_key)

    assert released is not None
    assert (released.event_id, released.issue_id) == (lowest, "INFRA-432")

    alone = merger.next_releasable_candidate(project_key, skip_event_ids=(lowest,))

    assert alone is not None
    assert (alone.event_id, alone.issue_id) == (unadmitted, "INFRA-999")


def _latch_identity_ambiguous(
    database: Database, project_key: str, event_id: str
) -> None:
    """Durably latch ``admission_identity_ambiguous`` on one wake's
    ``wake_admission.*`` journal -- the exact aggregate
    :func:`_ambiguous_predecessor` reads."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events("
            "event_id, occurred_at, event_type, aggregate_type, aggregate_id, "
            "actor, payload_json) VALUES (?, ?, ?, 'wake_delivery', ?, "
            "'test', ?)",
            (
                f"journal-{event_id}",
                ADMISSION_NOW.isoformat(),
                "wake_admission.retry_pending",
                f"wake:{project_key}:{event_id}",
                json.dumps({"reason": "admission_identity_ambiguous"}),
            ),
        )


def _clear_identity_ambiguity(
    database: Database, project_key: str, event_id: str
) -> None:
    """Journal the one admission outcome that durably CLEARS the latch
    (``WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS``) -- the supported
    resolution the wake's own retry reaches."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events("
            "event_id, occurred_at, event_type, aggregate_type, aggregate_id, "
            "actor, payload_json) VALUES (?, ?, ?, 'wake_delivery', ?, "
            "'test', '{}')",
            (
                f"journal-cleared-{event_id}",
                (ADMISSION_NOW + timedelta(minutes=30)).isoformat(),
                "wake_admission.committed",
                f"wake:{project_key}:{event_id}",
            ),
        )


def test_a_latched_wake_is_released_first_and_fences_the_rest(
    database: Database, rpc: FakeRpc
) -> None:
    # INFRA-442 correction 2: the identity-ambiguity fence
    # (``_ambiguous_predecessor``, INFRA-380 correction 9f9842ef packet
    # 2) inspects the head of the release order, and a latched wake may
    # hold a LIVE reviewer input. Under priority-first ordering the head
    # is ``admitted_issues.priority`` -- MUTABLE -- so a latched wake
    # could stop being the head without being resolved and the fence
    # went silent for everyone. A latched wake is now the head no matter
    # what any priority says, which keeps BOTH properties: nothing is
    # claimed past it, and it is still selectable itself.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    latched = _seed_priority_wake(
        database, project_key, "INFRA-416", priority=2, minute=1
    )
    urgent = _seed_priority_wake(
        database, project_key, "INFRA-403", priority=1, minute=5
    )
    _latch_identity_ambiguous(database, project_key, latched)

    head = merger.next_releasable_candidate(project_key)

    # The latched wake is what release hands back -- its own retry, the
    # supported resolution, is the only thing that clears the latch, so
    # it must stay reachable (this is the deadlock half).
    assert head is not None and head.event_id == latched
    assert merger.releasable_exact_candidate(project_key, latched) is not None
    # And everyone behind it is fenced, priority 1 included (this is the
    # safety half).
    assert merger.releasable_exact_candidate(project_key, urgent) is None

    # Nothing is fenced FOREVER: the latch's own clearing outcome
    # resumes the queue in priority order.
    _clear_identity_ambiguity(database, project_key, latched)

    resumed = merger.next_releasable_candidate(project_key)

    assert resumed is not None and resumed.event_id == urgent
    assert merger.releasable_exact_candidate(project_key, urgent) is not None


def test_reprioritising_another_issue_cannot_silence_the_ambiguity_fence(
    database: Database, rpc: FakeRpc
) -> None:
    # The attack the head-only fence allowed, through its production
    # entry points: latch a wake while it IS the head, then pull the
    # operator lever the queue notes recommend -- ``QueueService.
    # reprioritize``, which writes the very column the release order
    # reads -- on a different issue. The latched wake must not be
    # displaced by that write.
    project_key = ADMISSION_PROJECTS[0]
    merger = _admission_merger(database, rpc, project_key)
    latched = _seed_priority_wake(
        database, project_key, "INFRA-416", priority=2, minute=1
    )
    other = _seed_priority_wake(
        database, project_key, "INFRA-403", priority=2, minute=5
    )
    _latch_identity_ambiguous(database, project_key, latched)

    head = merger.next_releasable_candidate(project_key)
    assert head is not None and head.event_id == latched
    assert merger.releasable_exact_candidate(project_key, other) is None

    queue = QueueService(database, EventStore(database), ADMISSION_PROJECTS)
    assert queue.reprioritize("INFRA-403", 1).linear_priority == 1

    after = merger.next_releasable_candidate(project_key)

    assert after is not None and after.event_id == latched
    assert merger.releasable_exact_candidate(project_key, other) is None
    assert merger.releasable_exact_candidate(project_key, latched) is not None
