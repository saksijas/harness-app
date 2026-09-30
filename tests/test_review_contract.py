"""INFRA-304: the repository review contract exists, both the child-brief
path (the lead prompt) and the Merger's review context reference it, and
-- Sol correction f522683d -- its operative content is carried by the
resolved role packages themselves rather than by a relative link into
whatever checkout a worker happens to sit in."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import (
    MERGER_CONTRACT_VERSION,
    CodexMerger,
)
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import (
    REVIEW_CONTRACT_MARKER,
    REVIEW_CONTRACT_PROMPT_FILE,
    SeatPackageBinder,
)

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "docs" / "review-contract.md"
LEAD_PROMPT = ROOT / "prompts" / "claude-lead.md"
MERGER_PROMPT = ROOT / "prompts" / "codex-merger.md"

REQUIRED_SECTIONS = (
    "## 1. For each changed operation, state",
    "## 2. Applicable cases, chosen per operation",
    "## 3. Examples from the 2026-09-15 corrections",
    "## 4. Pre-submission critique",
    "## 5. What the Merger does with it",
    "## 6. Baselines and command chains",
)

REQUIRED_CASES = (
    "Normal success",
    "Duplicate or replay",
    "Stale input",
    "Interrupted external action",
    "Competing mutation",
    "Follow-on lifecycle transition",
)


def test_contract_has_the_operation_fields_and_applicable_cases() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    for section in REQUIRED_SECTIONS:
        assert section in text
    for case in REQUIRED_CASES:
        assert case in text
    fields = (
        "Entry point",
        "State change",
        "Identity and revision",
        "Retry and recovery",
        "Refusal behavior",
    )
    for field in fields:
        assert field in text
    # An expected durable diagnostic or intent is explicitly not a forbidden write.
    assert "not a forbidden write" in text


def test_contract_examples_are_the_actual_corrections_not_hypotheticals() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    for example in (
        "retired a continuation assignment",
        "deleted the parent edge on the same endpoint pair",
        "stacked members that neither redesignate nor release could recover",
        "wired without the CLI's activation collaborators",
    ):
        assert example in text
    assert "universal matrix" in text


def test_child_brief_guidance_names_the_contract_and_the_bounded_critique() -> None:
    text = LEAD_PROMPT.read_text(encoding="utf-8")
    assert "docs/review-contract.md" in text
    assert "one\nbounded pre-submission critique child" in text or (
        "bounded pre-submission critique child" in text
    )
    assert "never a second reviewer for trivial changes" in text


def test_merger_review_context_names_the_contract() -> None:
    text = MERGER_PROMPT.read_text(encoding="utf-8")
    assert "docs/review-contract.md" in text
    assert "changed surface" in text


def test_contract_states_the_complete_baseline_evidence_rule() -> None:
    """Sol correction 823bac78: the baseline rule keeps every INFRA-304
    field and invalidation trigger, and never becomes a skip list."""

    text = CONTRACT.read_text(encoding="utf-8")
    section = text[text.index("## 6. Baselines and command chains") :]
    for phrase in (
        "exact base sha",
        "exact command and test selection",
        "environment and dependency fingerprint",
        "failure's signature",
        "raw result and counts",
        "candidate's own counts alongside them for comparison",
        "touches the behavior a baseline failure exercises",
        "signature or\nthe environment fingerprint changes",
        "new failure appears",
        "stays unknown",
        "never a skip or xfail list",
        "stops at its first failed patch, test or merge",
        "never silently\nrenamed",
    ):
        assert phrase in section, phrase


# ---------------------------------------------------------------------------
# INFRA-304 Sol correction f522683d: the contract travels in the ROLE
# PACKAGE, not as a relative link into the worker's checkout.
# ---------------------------------------------------------------------------

PACKAGED_CONTRACT = ROOT / "prompts" / "review-contract.md"


def _docs_section(heading: str) -> str:
    """One ``## `` section body of the canonical docs contract."""

    text = CONTRACT.read_text(encoding="utf-8")
    start = text.index(heading) + len(heading)
    remainder = text[start:]
    end = remainder.find("\n## ")
    return (remainder if end == -1 else remainder[:end]).strip()


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _table_rows(section: str) -> list[tuple[str, str]]:
    """``(case, question)`` for every real row of a docs markdown table --
    never the header row and never the ``| --- |`` separator."""

    rows: list[tuple[str, str]] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != 2:
            continue
        if cells[0] in {"Case", ""} or set(cells[0]) <= {"-"}:
            continue
        rows.append((cells[0], cells[1]))
    return rows


def test_packaged_contract_asset_stays_in_sync_with_the_docs_sections() -> None:
    """INFRA-304 packet 1: ``prompts/review-contract.md`` is the resolvable
    copy that actually ships inside both role packages, and
    ``docs/review-contract.md`` stays the human-readable canonical source.
    The two carry the SAME condensed operative content -- sections 1 and 5
    verbatim, and section 2's table condensed to one bullet per case with
    its exact question -- so an edit to one that is not mirrored in the
    other fails here instead of silently shipping a stale contract to a
    worker."""

    packaged = _normalized(PACKAGED_CONTRACT.read_text(encoding="utf-8"))

    # Section 1: every bullet, verbatim.
    section_one = _docs_section("## 1. For each changed operation, state")
    assert _normalized(section_one) in packaged

    # Section 2: the framing paragraphs verbatim, and every table row
    # present as its condensed bullet with the exact same question.
    section_two = _docs_section("## 2. Applicable cases, chosen per operation")
    prose = [
        block
        for block in section_two.split("\n\n")
        if not block.lstrip().startswith("|")
    ]
    assert len(prose) == 2, "section 2 should be intro + table + trailing note"
    for block in prose:
        assert _normalized(block) in packaged, block
    rows = _table_rows(section_two)
    assert [case for case, _ in rows] == list(REQUIRED_CASES)
    for case, question in rows:
        assert _normalized(f"- **{case}.** {question}") in packaged, case

    # Section 5: verbatim.
    section_five = _docs_section("## 5. What the Merger does with it")
    assert _normalized(section_five) in packaged

    # The example table (section 3), the pre-submission critique (4) and
    # the baseline rule (6) stay in the docs only -- the packaged asset is
    # deliberately the condensed operative half.
    assert "## 3." not in PACKAGED_CONTRACT.read_text(encoding="utf-8")
    assert "Examples from the 2026-09-15 corrections" not in packaged


def test_docs_contract_says_how_it_is_delivered() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    assert "prompts/review-contract.md" in text
    assert "docs/infra-304-contract-delivery.md" in text
    assert (ROOT / "docs" / "infra-304-contract-delivery.md").exists()


# ---------------------------------------------------------------------------
# Production composition: fresh launch, and replacement/resume, on a worker
# checkout that does not contain docs/review-contract.md at all.
# ---------------------------------------------------------------------------

#: The operative fields a worker must actually receive, whatever it can or
#: cannot read from its own checkout.
OPERATIVE_CLAUSES = (
    "**Entry point.**",
    "**State change and side effects.**",
    "**Identity and revision checks.**",
    "**Retry and recovery.**",
    "**Refusal behavior.**",
    "**Normal success.**",
    "**Duplicate or replay.**",
    "**Stale input.**",
    "**Interrupted external action.**",
    "**Competing mutation.**",
    "**Follow-on lifecycle transition.**",
    "apply only the cases that exist for the operation",
)

#: The per-operation fields the lead prompt's OWN brief guidance binds a
#: child brief to (INFRA-304 required test 3). Asserted against the
#: resolved implementer package, not merely against the prompt file, so
#: this proves what the next applicable child brief is actually written
#: from.
CHILD_BRIEF_FIELDS = (
    "entry point",
    "state change",
    "identity checks",
    "recovery",
    "refusal behavior",
    "only the applicable cases",
)


class _StubRpc:
    """A ``RpcRequester`` that must never be called.

    Every assertion below is about what the production composition
    RESOLVES, never about a provider round trip -- so any request here is
    a test bug, not a passing path.
    """

    async def request(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        raise AssertionError(f"no RPC expected, got {method!r}")


def _orchestrator_config_root(tmp_path: Path) -> tuple[Path, Path]:
    """A config root carrying the REAL shipped prompt assets.

    This is the orchestrator's own repo_root/state_dir pair -- the thing
    ``runtime.resolve_prompt_file`` resolves a durable prompt asset from.
    The real ``prompts/`` directory is copied verbatim so the assertions
    below run against the assets that actually ship, not against a
    fixture's stand-in text.
    """

    repo_root = tmp_path / "orchestrator"
    (repo_root / "config").mkdir(parents=True)
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    shutil.copytree(ROOT / "prompts", repo_root / "prompts")
    return repo_root, tmp_path / "state"


def _worker_checkout(tmp_path: Path) -> Path:
    """A worker checkout that predates the contract: it has the source it
    is working on and no ``docs/review-contract.md`` anywhere."""

    checkout = tmp_path / "worker-checkout"
    (checkout / "src").mkdir(parents=True)
    (checkout / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert not (checkout / "docs" / "review-contract.md").exists()
    return checkout


@pytest.fixture
def production(tmp_path: Path) -> Iterator[tuple[Settings, Database, Path]]:
    repo_root, state_dir = _orchestrator_config_root(tmp_path)
    _worker_checkout(tmp_path)
    settings = load_settings(repo_root, state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        yield settings, database, state_dir
    finally:
        database.close()


def _binder(settings: Settings, store: RolePackageStore) -> SeatPackageBinder:
    """Exactly what ``runtime.open_runtime`` and
    ``merge_flow.build_merge_flow`` compose -- the real resolver, no
    stand-in."""

    return SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )


def _seed_channel(
    database: Database,
    *,
    thread_id: str,
    generation: int,
    contract_version: str | None,
) -> None:
    stamp = "2026-09-15T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "contract_version, created_at, updated_at"
            ") VALUES ('demo', ?, ?, 'ready', 'main', ?, ?, ?)",
            (thread_id, generation, contract_version, stamp, stamp),
        )


def test_fresh_launches_and_resume_carry_the_contract_without_the_docs_file(
    production: tuple[Settings, Database, Path],
) -> None:
    """INFRA-304 required test 1: the production composition for a fresh
    Implementer launch, a fresh Merger launch, and a replacement/resume of
    each delivers instructions that carry the canonical operative
    contract -- with the worker's own checkout containing no
    ``docs/review-contract.md`` at all -- and the package identity
    recorded for each seat generation is the identity of exactly the
    content that was delivered."""

    settings, database, state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)

    # The asset the packages resolve through is the ORCHESTRATOR's durable
    # prompt asset, never anything under the worker checkout.
    resolved_asset = resolve_prompt_file(
        REVIEW_CONTRACT_PROMPT_FILE,
        repo_root=settings.repo_root,
        state_dir=settings.state_dir,
    )
    assert resolved_asset.is_file()
    assert settings.projects["demo"].repo_path != settings.repo_root
    assert not (
        settings.projects["demo"].repo_path / "docs" / "review-contract.md"
    ).exists()

    # --- Fresh Implementer launch -------------------------------------
    implementer = binder.bind_seat("cell-demo", 1, "demo", "implementer")
    assert implementer is not None
    materializer = LaunchPackageMaterializer(store, root=state_dir / "packages")
    package = materializer.for_seat("cell-demo", 1)
    # The exact document the classic seat's --append-system-prompt-file
    # reads -- the real launch consumption path, not the raw snapshot.
    launched = package.instructions_path.read_text(encoding="utf-8")
    assert REVIEW_CONTRACT_MARKER in launched
    for clause in OPERATIVE_CLAUSES:
        assert clause in _normalized(launched), clause
    # The recorded package identity IS the identity of that content.
    assert package.content_hash == implementer.content_hash
    snapshot = store.snapshot(implementer.content_hash)
    assert snapshot is not None
    assert (
        hashlib.sha256(snapshot.canonical_json.encode("utf-8")).hexdigest()
        == implementer.content_hash
    )
    assert json.loads(snapshot.canonical_json)["instructions"] in launched

    # The lead prompt's own child-brief guidance rides along, so the next
    # applicable child brief is written from the packaged contract.
    lowered = _normalized(launched).lower()
    for field in CHILD_BRIEF_FIELDS:
        assert field in lowered, field

    # --- Fresh Merger launch ------------------------------------------
    merger_binding = binder.bind_seat("thr-demo", 1, "demo", "merger")
    assert merger_binding is not None
    _seed_channel(
        database,
        thread_id="thr-demo",
        generation=1,
        # A brand-new thread records the delivery at launch.
        contract_version=MERGER_CONTRACT_VERSION,
    )
    merger = CodexMerger(
        rpc=_StubRpc(),
        database=database,
        projects={"demo": settings.projects["demo"]},
        prompt_file=settings.repo_root / "prompts" / "codex-merger.md",
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=binder,
        package_store=store,
    )
    message, delivered = merger._contract_delivery_for("thr-demo", 1)
    assert message.startswith(f"Hermes Sol Merger contract {MERGER_CONTRACT_VERSION}")
    assert REVIEW_CONTRACT_MARKER in message
    for clause in OPERATIVE_CLAUSES:
        assert clause in _normalized(message), clause
    # An already-adopted channel is served its OWN bound package, and that
    # bound package is the one whose instructions the message carries.
    assert delivered is None
    bound_snapshot = store.snapshot(merger_binding.content_hash)
    assert bound_snapshot is not None
    assert json.loads(bound_snapshot.canonical_json)["instructions"] in message

    # --- Replacement / resume -----------------------------------------
    # A replacement binds a NEW generation from the same live resolution;
    # the incumbent generation's immutable binding is untouched.
    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None
    replacement = binder.bind_seat("cell-demo", 2, "demo", "implementer")
    assert replacement is not None
    assert replacement.content_hash == desired.content_hash
    resumed = materializer.for_seat("cell-demo", 2)
    resumed_document = resumed.instructions_path.read_text(encoding="utf-8")
    assert REVIEW_CONTRACT_MARKER in resumed_document
    for clause in OPERATIVE_CLAUSES:
        assert clause in _normalized(resumed_document), clause
    assert store.bound("cell-demo", 1) is not None
    assert store.bound("cell-demo", 1).content_hash == implementer.content_hash

    merger_replacement = binder.bind_seat("thr-demo-2", 2, "demo", "merger")
    assert merger_replacement is not None
    replacement_snapshot = store.snapshot(merger_replacement.content_hash)
    assert replacement_snapshot is not None
    assert (
        REVIEW_CONTRACT_MARKER
        in json.loads(replacement_snapshot.canonical_json)["instructions"]
    )


# ---------------------------------------------------------------------------
# INFRA-304 Sol correction ce7bed08: an ALREADY-RUNNING Implementer adopts at
# a supported safe continuation -- the gate its own next child brief passes
# through -- and the brief is composed from the adopted package.
# ---------------------------------------------------------------------------

#: The exact session the seeded lead seat is bound to. The gate never
#: trusts a session id as authority on its own; it is the durable
#: ``project_cells``/``worker_bindings`` join that names the seat.
_LEAD_SESSION = "11111111-2222-3333-4444-555555555555"

_SEED_STAMP = "2026-09-15T00:00:00+00:00"


def _seed_running_lead(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    session_id: str = _LEAD_SESSION,
    generation: int = 1,
) -> None:
    """One ACTIVE development-lane cell and its ACTIVE worker binding --
    exactly the durable join ``adopt_session_at_continuation`` resolves a
    live lead seat through."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at"
            ") VALUES (?, 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (cell_id, session_id, _SEED_STAMP, _SEED_STAMP),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "cmux_surface_uuid, state, bound_at, retired_at, retired_reason"
            ") VALUES (?, ?, ?, ?, 'max-a', NULL, 'active', ?, NULL, NULL)",
            (
                f"binding-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                _SEED_STAMP,
            ),
        )


def _seat_rows(database: Database) -> list[tuple[Any, ...]]:
    """Every durable fact about the live seat a forced restart would have
    to change: its cell, its session, its generation, its binding state."""

    return [
        tuple(row)
        for row in database.execute(
            "SELECT project_cells.cell_id, project_cells.state, "
            "project_cells.session_id, project_cells.updated_at, "
            "worker_bindings.generation, worker_bindings.state, "
            "worker_bindings.session_id, worker_bindings.retired_at "
            "FROM project_cells JOIN worker_bindings "
            "ON worker_bindings.cell_id = project_cells.cell_id"
        ).fetchall()
    ]


def _adoption_events(database: Database) -> list[dict[str, Any]]:
    from hermes_orchestrator.seat_packages import SEAT_PACKAGE_ADOPTED_EVENT

    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "ORDER BY sequence",
            (SEAT_PACKAGE_ADOPTED_EVENT,),
        ).fetchall()
    ]


def _child_brief_payload(packet_id: str, *, session_id: str = _LEAD_SESSION) -> str:
    """The real Claude Code ``PreToolUse`` document for one managed child
    brief: the Agent invocation the lead dispatches, marked with its
    durable packet id, carrying the brief the child will actually run."""

    return json.dumps(
        {
            "session_id": session_id,
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "tool_use_id": "toolu_child_1",
            "tool_input": {
                "description": f"packet:{packet_id} implement the red test",
                "model": "sonnet",
                "effort": "high",
                "prompt": "Implement the packet exactly as briefed.",
            },
        }
    )


def test_a_running_implementer_adopts_at_its_next_child_brief_without_restart(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """INFRA-304 required test 2 (Sol correction ce7bed08): an Implementer
    that is ALREADY RUNNING under a package that predates the review
    contract adopts the newly resolved package at a supported safe
    continuation -- the ``subagent-gate`` PreToolUse boundary its own next
    child brief is dispatched through -- and the brief that boundary
    admits is therefore composed from the packaged contract.

    Entry point: ``cli.subagent_gate`` (the PreToolUse Agent hook every
    managed launch registers), wired with the production
    ``SeatPackageBinder.adopt_session_at_continuation``.

    State change: exactly one appended ``seat_package_bindings`` row in
    the generation's continuation lineage plus its journal entry -- the
    generation's own immutable launch binding, its cell, its session and
    its worker binding are all untouched, so the busy worker keeps its
    active work and is never restarted.
    """

    settings, database, state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    _seed_running_lead(database)

    # --- The seat as it was provisioned, before the asset shipped ------
    asset = settings.repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE
    stashed = tmp_path / "stashed-review-contract.md"
    asset.rename(stashed)
    launched = binder.bind_seat("cell-demo", 1, "demo", "implementer")
    assert launched is not None
    materializer = LaunchPackageMaterializer(store, root=state_dir / "packages")
    launch_document = materializer.for_seat("cell-demo", 1).instructions_path.read_text(
        encoding="utf-8"
    )
    assert REVIEW_CONTRACT_MARKER not in launch_document

    # The asset ships underneath the live seat; nothing restarts it.
    stashed.rename(asset)
    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None
    assert desired.content_hash != launched.content_hash

    before_state = binder.adoption_state("demo", "implementer", "cell-demo", 1)
    assert before_state.adopted is False
    assert before_state.delivered_content_hash == launched.content_hash
    assert before_state.launch_content_hash == launched.content_hash
    before_rows = _seat_rows(database)

    # --- The actual child-brief dispatch path --------------------------
    freeze_dir = tmp_path / "freezes"
    freeze_dir.mkdir()
    packet_id = "b" * 32
    observed: list[str | None] = []

    class _RecordingAdmission:
        """Stands in for the packet ledger only. It records what the seat
        was OPERATING under at the instant the brief was ruled on, which
        is what proves the adoption lands BEFORE the brief is dispatched
        rather than after it."""

        def admit(self, **kwargs: str) -> Any:
            from hermes_orchestrator.packet_admission import AdmissionDecision

            operative = store.operative("cell-demo", 1)
            observed.append(None if operative is None else operative.content_hash)
            return AdmissionDecision(
                allowed=True, reason="reserved", packet_id=kwargs["packet_id"]
            )

    from hermes_orchestrator.cli import subagent_gate

    code, message = subagent_gate(
        freeze_dir,
        _child_brief_payload(packet_id),
        admission=_RecordingAdmission(),
        adopt_package=lambda session_id: binder.adopt_session_at_continuation(
            database, session_id
        ),
    )
    assert (code, message) == (0, "")
    # The brief was dispatched with the adopted package already operative.
    assert observed == [desired.content_hash]

    # --- The busy worker was never restarted ---------------------------
    assert _seat_rows(database) == before_rows
    # History stays append-only: the launch binding is byte-identical.
    still_launched = store.bound("cell-demo", 1)
    assert still_launched is not None
    assert still_launched.content_hash == launched.content_hash
    assert still_launched.bound_at == launched.bound_at

    # --- Desired versus delivered, recorded truthfully -----------------
    after_state = binder.adoption_state("demo", "implementer", "cell-demo", 1)
    assert after_state.adopted is True
    assert after_state.desired_content_hash == desired.content_hash
    assert after_state.delivered_content_hash == desired.content_hash
    assert after_state.launch_content_hash == launched.content_hash
    assert _adoption_events(database) == [
        {
            "project_key": "demo",
            "cell_id": "cell-demo",
            "session_id": _LEAD_SESSION,
            "generation": 1,
            "role": "implementer",
            "launch_package_hash": launched.content_hash,
            "desired_package_hash": desired.content_hash,
            "delivered_package_hash": desired.content_hash,
        }
    ]

    # --- The brief the lead now writes from ----------------------------
    operative = store.operative("cell-demo", 1)
    assert operative is not None
    assert operative.content_hash == desired.content_hash
    # The very document a classic seat's --append-system-prompt-file
    # reads for this package -- the lead prompt the next child brief is
    # composed from.
    brief_source = materializer.for_hash(
        operative.content_hash
    ).instructions_path.read_text(encoding="utf-8")
    assert REVIEW_CONTRACT_MARKER in brief_source
    normalized = _normalized(brief_source)
    for clause in OPERATIVE_CLAUSES:
        assert clause in normalized, clause
    lowered = normalized.lower()
    for field in CHILD_BRIEF_FIELDS:
        assert field in lowered, field

    # --- The next brief: idempotent, no second transition --------------
    observed.clear()
    code, message = subagent_gate(
        freeze_dir,
        _child_brief_payload(packet_id),
        admission=_RecordingAdmission(),
        adopt_package=lambda session_id: binder.adopt_session_at_continuation(
            database, session_id
        ),
    )
    assert (code, message) == (0, "")
    assert observed == [desired.content_hash]
    assert [
        binding.content_hash
        for binding in store.continuation_history("cell-demo", 1)
    ] == [desired.content_hash]
    assert len(_adoption_events(database)) == 1
    assert _seat_rows(database) == before_rows


def test_an_unmarked_launch_never_adopts_and_never_touches_the_seat(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """The freeze-only path is unchanged: an Agent launch with no packet
    marker is not a managed child brief, so it never reaches the
    continuation adoption and writes nothing at all."""

    settings, database, _state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    _seed_running_lead(database)
    launched = binder.bind_seat("cell-demo", 1, "demo", "implementer")
    assert launched is not None

    from hermes_orchestrator.cli import subagent_gate

    freeze_dir = tmp_path / "freezes-unmarked"
    freeze_dir.mkdir()
    calls: list[str] = []
    payload = json.dumps(
        {
            "session_id": _LEAD_SESSION,
            "tool_name": "Agent",
            "tool_input": {"description": "no marker in this description"},
        }
    )

    assert subagent_gate(
        freeze_dir, payload, adopt_package=lambda session_id: calls.append(session_id)
    ) == (0, "")

    assert calls == []
    assert store.continuation_history("cell-demo", 1) == []
    assert _adoption_events(database) == []


def test_a_failing_continuation_adoption_never_refuses_a_child_brief(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refusal behavior: package adoption is attribution-shaped. A
    continuation that raises is reported on stderr and the brief is still
    ruled on by the ledger exactly as it would have been -- adoption is
    never the reason a child launch is refused."""

    from hermes_orchestrator.cli import subagent_gate
    from hermes_orchestrator.packet_admission import AdmissionDecision

    _settings, database, _state_dir = production
    _seed_running_lead(database)
    freeze_dir = tmp_path / "freezes-failing"
    freeze_dir.mkdir()

    class _Allowing:
        def admit(self, **kwargs: str) -> Any:
            return AdmissionDecision(
                allowed=True, reason="reserved", packet_id=kwargs["packet_id"]
            )

    def _explode(session_id: str) -> None:
        raise RuntimeError("state database is unavailable")

    code, message = subagent_gate(
        freeze_dir,
        _child_brief_payload("c" * 32),
        admission=_Allowing(),
        adopt_package=_explode,
    )

    assert (code, message) == (0, "")
    assert "state database is unavailable" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# INFRA-304 Sol correction 10ef7694: the PreToolUse boundary DELIVERS OR
# REFUSES -- it never lets an uncontracted brief through -- and the
# ordinary same-generation rematerialization path consumes the adopted
# package.
# ---------------------------------------------------------------------------


def _brief_contract_events(database: Database) -> list[dict[str, Any]]:
    from hermes_orchestrator.seat_packages import (
        SEAT_PACKAGE_BRIEF_CONTRACT_EVENT,
    )

    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "ORDER BY sequence",
            (SEAT_PACKAGE_BRIEF_CONTRACT_EVENT,),
        ).fetchall()
    ]


def _seed_admitted_issue(database: Database, issue_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at) "
            "VALUES (?, 'demo', 1, 'in_development', ?, ?)",
            (issue_id, _SEED_STAMP, _SEED_STAMP),
        )


def _seed_packet(database: Database, worktree: Path, index: int) -> str:
    """One REAL planned packet in the durable ledger -- what the marked
    Agent launch below is actually admitted against."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(database, events=EventStore(database))
    packet = packets.create(
        issue_id="INFRA-304",
        project_key="demo",
        cell_id="cell-demo",
        session_id=_LEAD_SESSION,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=(f"src/hermes_orchestrator/foo{index}.py",),
        worktree=str(worktree),
        red_test=f"tests/test_foo.py::test_red_{index}",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    return str(packet.packet_id)


def _marked_agent_payload(packet_id: str, prompt: str, tool_use_id: str) -> str:
    """The REAL Claude Code ``PreToolUse`` document for one managed child
    brief -- the exact JSON the ``subagent-gate`` hook reads on stdin."""

    return json.dumps(
        {
            "session_id": _LEAD_SESSION,
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "tool_use_id": tool_use_id,
            "tool_input": {
                "description": f"packet:{packet_id} implement the red test",
                "model": "sonnet",
                "effort": "medium",
                "prompt": prompt,
            },
        }
    )


def _run_subagent_gate_cli(
    settings: Settings, state_dir: Path, freeze_dir: Path, payload: str
) -> tuple[int, str]:
    """Drive the PRODUCTION hook process: ``cli.main``'s ``subagent-gate``
    branch, reading a real PreToolUse document from stdin exactly as
    Claude Code hands it to the installed hook."""

    import io
    import sys as _sys

    from hermes_orchestrator.cli import main

    stdin = _sys.stdin
    stdout = _sys.stdout
    captured = io.StringIO()
    _sys.stdin = io.StringIO(payload)
    _sys.stdout = captured
    try:
        code = main(
            [
                "--repo-root",
                str(settings.repo_root),
                "--state-dir",
                str(state_dir),
                "subagent-gate",
                "--freeze-dir",
                str(freeze_dir),
            ]
        )
    finally:
        _sys.stdin = stdin
        _sys.stdout = stdout
    return code, captured.getvalue()


def _launch_the_lead_before_the_contract_shipped(
    settings: Settings, binder: SeatPackageBinder, tmp_path: Path
) -> Any:
    """Bind ``cell-demo`` generation 1 to the package that PREDATES the
    packaged contract, then ship the asset underneath the running seat."""

    asset = settings.repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE
    stashed = tmp_path / "stashed-before-launch.md"
    asset.rename(stashed)
    try:
        launched = binder.bind_seat("cell-demo", 1, "demo", "implementer")
    finally:
        stashed.rename(asset)
    assert launched is not None
    return launched


def test_the_boundary_transforms_an_uncontracted_child_brief_before_it_is_dispatched(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """INFRA-304 required test 1 (Sol correction 10ef7694): an already
    running Implementer, launched under a package that predates the
    review contract, submits its first real marked Agent payload with a
    prompt that carries none of the contract fields. The PRODUCTION hook
    path -- ``cli.main``'s ``subagent-gate`` branch, reading the real
    PreToolUse JSON from stdin -- does not merely append a package to the
    database: it rewrites the submitted tool input, so the prompt the
    CHILD actually receives carries entry point, state change and side
    effects, identity and revision checks, retry and recovery, refusal
    behavior, the applicable cases, and the only-applicable-cases rule.

    Entry point: ``cli.main(["...", "subagent-gate", ...])``.

    State change: the generation's continuation adoption plus ONE
    ``seat_package.brief_contract_delivered`` journal entry naming the
    seat, generation, package hash and packet -- committed in the same
    transaction as the emitted transform, never without it.

    Refusal behavior: a brief that cannot be transformed (no structured
    response sink) is refused with a typed reason naming the missing
    section; only the corrected retry is admitted.

    Duplicate/replay: a second brief that ALREADY carries the section is
    dispatched byte for byte as submitted -- no transform, no second
    journal entry.
    """

    settings, database, state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    _seed_running_lead(database)
    _seed_admitted_issue(database, "INFRA-304")
    launched = _launch_the_lead_before_the_contract_shipped(settings, binder, tmp_path)

    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None
    assert desired.content_hash != launched.content_hash

    before_rows = _seat_rows(database)
    freeze_dir = state_dir / "freezes"
    freeze_dir.mkdir(parents=True)

    # --- The first real marked brief: uncontracted -------------------
    uncontracted = "Implement the packet exactly as briefed."
    first_worktree = tmp_path / "worktree-1"
    first_worktree.mkdir()
    packet_id = _seed_packet(database, first_worktree, 1)
    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, uncontracted, "toolu_child_1"),
    )
    assert code == 0

    # --- The hook's own emitted response ------------------------------
    emitted = json.loads(stdout.strip().splitlines()[-1])
    specific = emitted["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    # The gate rewrites the input only; it never settles the permission.
    assert "permissionDecision" not in specific
    delivered_prompt = specific["updatedInput"]["prompt"]

    # The brief the CHILD actually receives -- asserted on the emitted
    # prompt itself, never on a package file or a ledger row.
    assert delivered_prompt.startswith(uncontracted)
    assert REVIEW_CONTRACT_MARKER in delivered_prompt
    normalized = _normalized(delivered_prompt)
    for clause in OPERATIVE_CLAUSES:
        assert clause in normalized, clause
    # ... including the only-applicable-cases rule, which is the one
    # clause that keeps the contract from being read as a universal
    # matrix.
    assert "apply only the cases that exist for the operation" in normalized
    # Nothing else about the submitted launch was rewritten.
    assert specific["updatedInput"]["model"] == "sonnet"
    assert specific["updatedInput"]["effort"] == "medium"
    assert f"packet:{packet_id}" in specific["updatedInput"]["description"]

    # --- What was recorded, and only then -----------------------------
    operative = store.operative("cell-demo", 1)
    assert operative is not None
    assert operative.content_hash == desired.content_hash
    assert _brief_contract_events(database) == [
        {
            "project_key": "demo",
            "cell_id": "cell-demo",
            "session_id": _LEAD_SESSION,
            "generation": 1,
            "packet_id": packet_id,
            "package_hash": desired.content_hash,
            "launch_package_hash": launched.content_hash,
        }
    ]
    # The busy worker was never restarted and its launch binding stands.
    assert _seat_rows(database) == before_rows
    still_launched = store.bound("cell-demo", 1)
    assert still_launched is not None
    assert still_launched.content_hash == launched.content_hash

    # --- A second brief that already carries the section --------------
    # A distinct worktree: the ledger serializes packets per worktree,
    # and this second brief is about the boundary, not that gate.
    second_worktree = tmp_path / "worktree-2"
    second_worktree.mkdir()
    second_packet = _seed_packet(database, second_worktree, 2)
    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(second_packet, delivered_prompt, "toolu_child_2"),
    )
    assert code == 0
    # Admitted unchanged: no rewritten input, and no second delivery.
    assert "hookSpecificOutput" not in stdout
    assert len(_brief_contract_events(database)) == 1


def _packet_row(database: Database, packet_id: str) -> tuple[Any, ...]:
    """The packet's own durable ledger row: its state, the tool use it is
    bound to, and the file blobs a reservation measures and claims."""

    row = database.execute(
        "SELECT state, tool_use_id, reserved_blobs_json FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()
    assert row is not None
    return (row["state"], row["tool_use_id"], row["reserved_blobs_json"])


def _reserved_events(database: Database) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'subagent_packet.reserved' ORDER BY sequence"
        ).fetchall()
    ]


def _real_admission(settings: Settings, database: Database, freeze_dir: Path) -> Any:
    """The REAL ``PacketAdmission``, composed exactly as ``cli.main``'s
    ``subagent-gate`` branch composes it: the durable packet ledger, the
    shipped model tiers, and the cell's dispatch-window metrics, all on
    the one database connection the reservation transaction runs on.

    Sol correction 6fd70b63: the stub this replaces (``_Allowing``, which
    always returned success and never mutated the ledger) is precisely
    what hid a post-admission delivery failure stranding a real packet in
    ``reserved``. These tests only prove anything against the real one.
    """

    from hermes_orchestrator.dispatch_metrics import DispatchMetrics
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.model_tiers import load_model_tiers
    from hermes_orchestrator.packet_admission import PacketAdmission
    from hermes_orchestrator.subagent_packets import SubagentPackets

    return PacketAdmission(
        database,
        packets=SubagentPackets(database, events=EventStore(database)),
        tiers=load_model_tiers(ROOT / "config" / "model-tiers.yaml"),
        freeze_dir=freeze_dir,
        metrics=DispatchMetrics(database, events=EventStore(database)),
        attribution=lambda project_key: (f"rev-{project_key}", "exp/var"),
    )


def _open_dispatch_window(database: Database) -> Any:
    from hermes_orchestrator.dispatch_metrics import DispatchMetrics
    from hermes_orchestrator.events import EventStore

    return DispatchMetrics(database, events=EventStore(database)).open_window(
        project_key="demo",
        cell_id="cell-demo",
        session_id=_LEAD_SESSION,
        opened_by="child.completed",
        opened_ref="agent-0",
    )


def _open_window_for_cell(database: Database) -> Any:
    from hermes_orchestrator.dispatch_metrics import DispatchMetrics
    from hermes_orchestrator.events import EventStore

    return DispatchMetrics(
        database, events=EventStore(database)
    ).open_for_cell("cell-demo")


def _active_children(database: Database) -> int:
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.subagent_packets import SubagentPackets

    return SubagentPackets(database, events=EventStore(database)).active_children(
        "cell-demo"
    )


def _a_running_lead_with_one_planned_packet(
    production: tuple[Settings, Database, Path], tmp_path: Path, index: int = 1
) -> tuple[Any, str, Path]:
    """A real running Implementer on the pre-contract package, its issue
    admitted, the asset shipped underneath it, and ONE real ``planned``
    packet in the durable ledger for it -- the exact live shape the
    production ``subagent-gate`` hook is invoked against."""

    settings, database, state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    _seed_running_lead(database)
    _seed_admitted_issue(database, "INFRA-304")
    launched = _launch_the_lead_before_the_contract_shipped(settings, binder, tmp_path)
    worktree = tmp_path / f"worktree-{index}"
    worktree.mkdir()
    packet_id = _seed_packet(database, worktree, index)
    freeze_dir = state_dir / "freezes"
    freeze_dir.mkdir(parents=True, exist_ok=True)
    return launched, packet_id, freeze_dir


def _fail_the_delivery(
    monkeypatch: pytest.MonkeyPatch, observed: list[tuple[Any, ...]] | None = None
) -> None:
    """Inject a contract-delivery failure that fires INSIDE the
    reservation transaction -- the production ``prepare_brief`` hook the
    ledger runs on its own connection right after the CAS.

    ``observed`` records what the packet's own row looked like on that
    connection at the instant the delivery failed, which is what proves
    the failure really is the post-CAS one Sol's evidence describes
    rather than a pre-reservation refusal that never had anything to
    undo.
    """

    def _explode(*args: Any, **kwargs: Any) -> Any:
        connection = kwargs["connection"]
        if observed is not None:
            row = connection.execute(
                "SELECT state, tool_use_id FROM subagent_packets "
                "WHERE packet_id = ?",
                (kwargs["packet_id"],),
            ).fetchone()
            observed.append(
                (bool(connection.in_transaction), row["state"], row["tool_use_id"])
            )
        raise RuntimeError("state database is unavailable")

    monkeypatch.setattr(SeatPackageBinder, "deliver_brief_contract", _explode)


UNCONTRACTED_BRIEF = "Implement the packet exactly as briefed."


def test_a_failed_contract_delivery_reserves_nothing_and_leaves_the_packet_retryable(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-304 required test 1 (Sol correction 6fd70b63): a REAL
    planned packet, a real active Implementer on the old package, and a
    contract delivery that fails inside the reservation transaction.

    Entry point: ``cli.main(["...", "subagent-gate", ...])`` -- the
    production hook process, reading the real PreToolUse JSON from stdin
    and driving the real ``PacketAdmission`` against the durable ledger.

    State change and side effects: NONE. The delivery is prepared inside
    ``SubagentPackets.reserve``'s own ``BEGIN IMMEDIATE``, so its failure
    propagates out uncommitted and the whole transaction rolls back: the
    packet is still ``planned``, bound to no ``tool_use_id``, holding no
    measured blobs, with no ``subagent_packet.reserved`` event, no
    ``seat_package.brief_contract_delivered`` event, no child slot
    consumed and the cell's dispatch window still open.

    Refusal behavior: exit 2 with the typed reason naming the packet and
    the missing section -- and nothing is emitted to Claude Code, so no
    uncontracted brief is dispatched.
    """

    settings, database, state_dir = production
    _launched, packet_id, freeze_dir = _a_running_lead_with_one_planned_packet(
        production, tmp_path
    )
    window = _open_dispatch_window(database)
    assert _active_children(database) == 0
    before = _packet_row(database, packet_id)
    assert before[0] == "planned"

    inside: list[tuple[Any, ...]] = []
    _fail_the_delivery(monkeypatch, inside)

    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, UNCONTRACTED_BRIEF, "toolu_first"),
    )

    assert code == 2
    # The delivery failed INSIDE the reservation's own open transaction,
    # with the CAS already applied on that connection -- so everything
    # asserted below was genuinely rolled back, not merely never written.
    assert inside == [(True, "reserved", "toolu_first")]
    message = capsys.readouterr().err
    assert f"packet:{packet_id}" in message
    assert REVIEW_CONTRACT_MARKER in message
    assert "state database is unavailable" in message
    # Nothing was emitted: the child was never handed a brief at all.
    assert "hookSpecificOutput" not in stdout

    # --- The ledger is untouched --------------------------------------
    assert _packet_row(database, packet_id) == before
    assert _packet_row(database, packet_id)[1] is None
    assert _reserved_events(database) == []
    assert _brief_contract_events(database) == []
    assert _active_children(database) == 0
    still_open = _open_window_for_cell(database)
    assert still_open is not None
    assert still_open.window_id == window.window_id
    assert still_open.is_open


def test_the_corrected_retry_reserves_exactly_once_and_carries_the_contract(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-304 required test 2 (Sol correction 6fd70b63): with the
    delivery failure removed, THE SAME packet is retried with a new
    tool-use id through the real ``PacketAdmission`` -- and this time it
    is admitted, exactly once, with the contracted prompt.

    Entry point: ``cli.main(["...", "subagent-gate", ...])``, twice: the
    failing attempt (``toolu_first``) and the corrected retry
    (``toolu_retry``).

    Identity and revision checks: the durable reservation names ONLY the
    successful invocation -- one ``subagent_packet.reserved`` event, one
    ``tool_use_id``, one ``seat_package.brief_contract_delivered`` entry
    -- and the failed invocation appears nowhere.

    Duplicate or replay: a third attempt on the now-reserved packet is
    refused by the ledger's own exactly-once CAS and journals nothing.
    """

    settings, database, state_dir = production
    _launched, packet_id, freeze_dir = _a_running_lead_with_one_planned_packet(
        production, tmp_path
    )
    window = _open_dispatch_window(database)
    store = RolePackageStore(database)
    desired = _binder(settings, store).preview_snapshot("demo", "implementer")
    assert desired is not None

    # --- The failed attempt the retry is recovering from --------------
    _fail_the_delivery(monkeypatch)
    failed_code, _stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, UNCONTRACTED_BRIEF, "toolu_first"),
    )
    assert failed_code == 2
    assert _packet_row(database, packet_id)[0] == "planned"

    # --- The corrected retry ------------------------------------------
    monkeypatch.undo()
    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, UNCONTRACTED_BRIEF, "toolu_retry"),
    )
    assert code == 0

    # The brief the CHILD actually receives.
    emitted = json.loads(stdout.strip().splitlines()[-1])
    delivered_prompt = emitted["hookSpecificOutput"]["updatedInput"]["prompt"]
    assert delivered_prompt.startswith(UNCONTRACTED_BRIEF)
    assert REVIEW_CONTRACT_MARKER in delivered_prompt
    normalized = _normalized(delivered_prompt)
    for clause in OPERATIVE_CLAUSES:
        assert clause in normalized, clause
    assert "apply only the cases that exist for the operation" in normalized

    # --- Reserved exactly once, by the successful invocation ----------
    state, tool_use_id, reserved_blobs_json = _packet_row(database, packet_id)
    assert state == "reserved"
    assert tool_use_id == "toolu_retry"
    assert reserved_blobs_json is not None
    assert [event["tool_use_id"] for event in _reserved_events(database)] == [
        "toolu_retry"
    ]
    assert _active_children(database) == 1
    assert _brief_contract_events(database) == [
        {
            "project_key": "demo",
            "cell_id": "cell-demo",
            "session_id": _LEAD_SESSION,
            "generation": 1,
            "packet_id": packet_id,
            "package_hash": desired.content_hash,
            "launch_package_hash": _launched.content_hash,
        }
    ]
    # The reservation closed the cell's dispatch window, naming the
    # packet that actually dispatched.
    closed = _open_window_for_cell(database)
    assert closed is None
    from hermes_orchestrator.dispatch_metrics import DispatchMetrics
    from hermes_orchestrator.events import EventStore

    record = DispatchMetrics(database, events=EventStore(database)).get(
        window.window_id
    )
    assert record.closed_by == "packet.reserved"
    assert record.closed_ref == packet_id

    # --- Replay: the ledger's exactly-once CAS refuses a third try ----
    replay_code, replay_stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, UNCONTRACTED_BRIEF, "toolu_third"),
    )
    assert replay_code == 2
    assert "hookSpecificOutput" not in replay_stdout
    assert _packet_row(database, packet_id)[1] == "toolu_retry"
    assert [event["tool_use_id"] for event in _reserved_events(database)] == [
        "toolu_retry"
    ]
    assert len(_brief_contract_events(database)) == 1


def test_an_untransformable_brief_is_refused_and_only_a_corrected_retry_admitted(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """INFRA-304 required test 1, refusal variant (Sol correction
    10ef7694, reworked under 6fd70b63 to run on the REAL ledger): when
    the hook protocol in use cannot rewrite the submitted input, the
    boundary does NOT fall back to an empty success response. The
    uncontracted brief is refused with a typed reason naming the missing
    section, and -- because that check now runs INSIDE the reservation
    transaction -- the refusal leaves the real packet ``planned``, so
    the corrected retry it instructs is actually executable.

    Entry point: ``cli.subagent_gate`` with ``respond=None`` (no
    structured-response sink), driving the REAL ``PacketAdmission``
    against the durable packet ledger. The former ``_Allowing`` stub is
    gone from this test on purpose: it always returned success and never
    mutated the ledger, which is exactly what hid the stranded
    reservation Sol found.
    """

    from hermes_orchestrator.cli import subagent_gate

    settings, database, _state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    launched, packet_id, freeze_dir = _a_running_lead_with_one_planned_packet(
        production, tmp_path
    )
    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None
    before_rows = _seat_rows(database)
    before_packet = _packet_row(database, packet_id)
    admission = _real_admission(settings, database, freeze_dir)

    def _deliver(
        *, session_id: str, packet_id: str, connection: Any, transform: Any
    ) -> Any:
        return binder.deliver_brief_contract(
            database,
            session_id,
            packet_id=packet_id,
            connection=connection,
            transform=transform,
        )

    uncontracted = _marked_agent_payload(
        packet_id, UNCONTRACTED_BRIEF, "toolu_refused"
    )

    # --- No structured response sink: refuse, never allow -------------
    code, message = subagent_gate(
        freeze_dir,
        uncontracted,
        admission=admission,
        adopt_package=lambda session_id: binder.adopt_session_at_continuation(
            database, session_id
        ),
        deliver_contract=_deliver,
        respond=None,
    )
    assert code == 2
    assert REVIEW_CONTRACT_MARKER in message
    assert f"packet:{packet_id}" in message
    # Refused with nothing behind it: no delivery claimed, and the packet
    # is still exactly as ``create`` left it -- planned, bound to no tool
    # use, holding no claim.
    assert _brief_contract_events(database) == []
    assert _reserved_events(database) == []
    assert _packet_row(database, packet_id) == before_packet
    assert _active_children(database) == 0
    # The seat still adopted, which is what makes the retry correctable
    # at all: the adoption runs before the admission decision.
    operative = store.operative("cell-demo", 1)
    assert operative is not None
    assert operative.content_hash == desired.content_hash

    # --- The corrected retry is admitted, against the same packet -----
    corrected_prompt = (
        f"{UNCONTRACTED_BRIEF}\n\n"
        + (settings.repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE).read_text(
            encoding="utf-8"
        )
    )
    responses: list[dict[str, Any]] = []
    code, message = subagent_gate(
        freeze_dir,
        _marked_agent_payload(packet_id, corrected_prompt, "toolu_retry"),
        admission=admission,
        deliver_contract=_deliver,
        respond=responses.append,
    )
    assert (code, message) == (0, "")
    # Admitted byte for byte: no transform of an already-contracted brief
    # and no second delivery journal -- but a REAL reservation, named by
    # the corrected retry alone.
    assert responses == []
    assert _brief_contract_events(database) == []
    state, tool_use_id, _blobs = _packet_row(database, packet_id)
    assert (state, tool_use_id) == ("reserved", "toolu_retry")
    assert [event["tool_use_id"] for event in _reserved_events(database)] == [
        "toolu_retry"
    ]
    assert _seat_rows(database) == before_rows
    still_launched = store.bound("cell-demo", 1)
    assert still_launched is not None
    assert still_launched.content_hash == launched.content_hash


def test_a_same_generation_rematerialization_consumes_the_adopted_package(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """INFRA-304 required test 2 (Sol correction 10ef7694): after the old
    generation adopts, the ORDINARY same-generation materialization
    consumer -- ``LaunchPackageMaterializer.for_seat``, what every
    restart recovery, resume and post-compaction re-render resolves a
    running seat's instructions through -- selects the operative
    continuation package, not the immutable launch binding.

    Entry point: ``LaunchPackageMaterializer.for_seat(cell_id,
    generation)``, reconstructed over the SAME database from a fresh
    connection, store and materializer -- a process that shares nothing
    with the adopting one but the state file.

    State change: none. The launch binding row, the cell, its session,
    its generation and its active worker binding are byte-identical
    before and after.
    """

    settings, database, state_dir = production
    store = RolePackageStore(database)
    binder = _binder(settings, store)
    _seed_running_lead(database)
    launched = _launch_the_lead_before_the_contract_shipped(settings, binder, tmp_path)

    materializer = LaunchPackageMaterializer(store, root=state_dir / "packages")
    launch_document = materializer.for_seat("cell-demo", 1)
    assert launch_document.content_hash == launched.content_hash
    assert (
        REVIEW_CONTRACT_MARKER
        not in launch_document.instructions_path.read_text(encoding="utf-8")
    )

    before_rows = _seat_rows(database)
    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None
    assert desired.content_hash != launched.content_hash

    report = binder.adopt_session_at_continuation(database, _LEAD_SESSION)
    assert report is not None
    assert report.delivered_content_hash == desired.content_hash

    # --- The production consumer, reconstructed from scratch ----------
    fresh = Database.open(state_dir / "state.db")
    try:
        rematerialized = LaunchPackageMaterializer(
            RolePackageStore(fresh), root=state_dir / "packages"
        ).for_seat("cell-demo", 1)
    finally:
        fresh.close()

    assert rematerialized.content_hash == desired.content_hash
    body = rematerialized.instructions_path.read_text(encoding="utf-8")
    assert REVIEW_CONTRACT_MARKER in body
    normalized = _normalized(body)
    for clause in OPERATIVE_CLAUSES:
        assert clause in normalized, clause
    # The launch identity a continuation must never change.
    assert rematerialized.role == launch_document.role
    assert rematerialized.runtime == launch_document.runtime
    assert rematerialized.model == launch_document.model

    # --- Nothing about the running seat moved -------------------------
    assert _seat_rows(database) == before_rows
    still_launched = store.bound("cell-demo", 1)
    assert still_launched is not None
    assert still_launched.content_hash == launched.content_hash
    assert still_launched.bound_at == launched.bound_at
    assert still_launched.as_dict() == launched.as_dict()
