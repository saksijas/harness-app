"""Durable, sanitized provider session-start acknowledgements
(INFRA-215 Slice A, comment 357731fe; hardened per independent review
of d20d06d).

``ProviderSessionReceipts`` is the one durable store binding a real
provider launch's exact live session identity to the exact immutable
package origin (content hash, capabilities, ordered skills, digests,
policy/experiment/variant cohort) and the immutable software revision
that launched it -- over the EXISTING ``events`` journal, no dedicated
table.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from dataclasses import replace as _replace
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.launch_packages import LaunchPackage
from hermes_orchestrator.provider_sessions import (
    AGGREGATE_TYPE,
    EVENT_TYPE,
    ProviderSessionReceipts,
)

SECRET_GOAL = "TOP-SECRET-GOAL-TEXT-never-persisted"
SECRET_TOKEN = "sk-super-secret-token-never-persisted"

CMUX_SESSION_REF = "99999999-9999-4999-8999-999999999999"
CMUX_SESSION_REF_2 = "88888888-8888-4888-8888-888888888888"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def receipts(database: Database, events: EventStore) -> ProviderSessionReceipts:
    return ProviderSessionReceipts(database, events)


def _base_kwargs(**overrides: object) -> dict:
    kwargs: dict = {
        "role": "implementer",
        "seat_id": "cell-demo",
        "generation": 1,
        "runtime": "claude-code",
        "provider": None,
        "model": "fable",
        "software_revision": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        "experiment_id": "ordinary",
        "variant_id": "baseline",
        "session_ref": CMUX_SESSION_REF,
        "transport": "cmux_classic",
    }
    kwargs.update(overrides)
    return kwargs


_UNSET = object()


def _package(
    *,
    content_hash: str = "a" * 64,
    role: str = "implementer",
    runtime: str = "claude-code",
    model: str = "fable",
    capabilities: tuple[str, ...] = ("structured-control",),
    required_skills: tuple[str, ...] = ("superpowers:testing",),
    optional_skills: tuple[str, ...] = ("superpowers:refactor",),
    goal: str = SECRET_GOAL,
    provider: str | None = None,
    package_id: str | None = "project-implementer-v1",
    policy_hash: str | None = "1" * 64,
    goal_sha256: object = _UNSET,
    instructions_sha256: object = _UNSET,
) -> LaunchPackage:
    resolved_instructions_sha256 = (
        hashlib.sha256(f"instructions for {content_hash}".encode()).hexdigest()
        if instructions_sha256 is _UNSET
        else instructions_sha256
    )
    resolved_goal_sha256 = (
        hashlib.sha256(goal.encode()).hexdigest()
        if goal_sha256 is _UNSET
        else goal_sha256
    )
    return LaunchPackage(
        content_hash=content_hash,
        role=role,
        runtime=runtime,
        model=model,
        capabilities=capabilities,
        instructions_path=Path(f"/state/packages/{content_hash}/instructions.md"),
        required_skills=required_skills,
        optional_skills=optional_skills,
        goal=goal,
        provider=provider,
        agents_path=None,
        package_id=package_id,
        instructions_sha256=resolved_instructions_sha256,
        goal_sha256=resolved_goal_sha256,
        policy_hash=policy_hash,
    )


def _event_rows(database: Database) -> list[dict]:
    import json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ?",
        (EVENT_TYPE, AGGREGATE_TYPE),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


# ---------------------------------------------------------------------------
# record(): shape, idempotency, no-fabrication, full attribution
# ---------------------------------------------------------------------------


def test_record_appends_one_event_with_the_documented_shape(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    package = _package()

    receipt = receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
        )
    )

    assert receipt.role == "implementer"
    assert receipt.seat_id == "cell-demo"
    assert receipt.generation == 1
    assert receipt.aggregate_id == "cell-demo:1"
    assert receipt.content_hash == package.content_hash
    assert receipt.package_id == package.package_id
    assert receipt.runtime == "claude-code"
    assert receipt.model == "fable"
    assert receipt.capabilities == package.capabilities
    assert receipt.required_skills == package.required_skills
    assert receipt.optional_skills == package.optional_skills
    assert receipt.goal_sha256 == package.goal_sha256
    assert receipt.instructions_sha256 == package.instructions_sha256
    assert receipt.policy_hash == package.policy_hash
    assert receipt.experiment_id == "ordinary"
    assert receipt.variant_id == "baseline"
    assert receipt.software_revision == "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    assert receipt.session_ref == CMUX_SESSION_REF
    assert receipt.transport == "cmux_classic"
    assert receipt.acknowledged_at
    assert receipt.receipt_key

    rows = database.execute(
        "SELECT event_type, aggregate_type, aggregate_id, correlation_id "
        "FROM events WHERE event_type = ?",
        (EVENT_TYPE,),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["aggregate_type"] == "provider_session"
    assert rows[0]["aggregate_id"] == "cell-demo:1"
    assert rows[0]["correlation_id"] == CMUX_SESSION_REF


def test_required_and_optional_skills_preserve_bound_order(
    receipts: ProviderSessionReceipts,
) -> None:
    package = _package(
        required_skills=("superpowers:git", "superpowers:testing"),
        optional_skills=("superpowers:refactor", "superpowers:docs"),
    )

    receipt = receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
        )
    )

    assert receipt.required_skills == ("superpowers:git", "superpowers:testing")
    assert receipt.optional_skills == ("superpowers:refactor", "superpowers:docs")


def test_record_is_a_no_op_for_an_identical_repeat(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    package = _package()
    kwargs = _base_kwargs(
        package=package,
        runtime=package.runtime,
        provider=package.provider,
        model=package.model,
    )

    first = receipts.record(**kwargs)
    second = receipts.record(**kwargs)

    assert first.event_id == second.event_id
    assert first.receipt_key == second.receipt_key
    assert len(_event_rows(database)) == 1


def test_a_different_session_ref_records_a_distinguishable_receipt(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    """A reseat of the SAME bound generation under a DIFFERENT live
    session (a reconnect/rotation at the transport layer) is a genuinely
    new provider acknowledgement -- not a duplicate."""

    package = _package()
    base = _base_kwargs(
        package=package,
        runtime=package.runtime,
        provider=package.provider,
        model=package.model,
    )
    del base["session_ref"]

    first = receipts.record(session_ref=CMUX_SESSION_REF, **base)
    second = receipts.record(session_ref=CMUX_SESSION_REF_2, **base)

    assert first.event_id != second.event_id
    assert first.receipt_key != second.receipt_key
    assert len(_event_rows(database)) == 2


@pytest.mark.parametrize(
    "override",
    [
        {"role": "orchestrator"},
        {"software_revision": "cafebabe" * 5},
        {"provider": "a-different-provider"},
        {"model": "a-different-model"},
        {"transport": "hermes_chat", "session_ref": "orch-session"},
        {"experiment_id": "exp-1", "variant_id": "variant-a"},
    ],
)
def test_changed_launch_dimension_avoids_an_idempotency_collision(
    receipts: ProviderSessionReceipts, database: Database, override: dict
) -> None:
    """Any materially distinct launch dimension -- role, software
    revision, provider, model, transport, or cohort -- must never
    collapse into an existing receipt: it is a genuinely different
    launch identity."""

    package = _package()
    base = _base_kwargs(
        package=package,
        runtime=package.runtime,
        provider=package.provider,
        model=package.model,
    )

    first = receipts.record(**base)
    changed = dict(base)
    changed.update(override)
    second = receipts.record(**changed)

    assert first.receipt_key != second.receipt_key
    assert len(_event_rows(database)) == 2


@pytest.mark.parametrize(
    "field",
    [
        "package_id",
        "capabilities",
        "required_skills",
        "optional_skills",
        "goal_sha256",
        "instructions_sha256",
    ],
)
def test_changed_origin_field_avoids_an_idempotency_collision(
    receipts: ProviderSessionReceipts, database: Database, field: str
) -> None:
    """Every persisted origin field the public explicit-origin API can
    carry -- package_id, capabilities, ordered required/optional
    skills, and the goal/instructions digests -- must be part of the
    identity key: two receipts differing ONLY in this one field, with
    every other keyed dimension (including content_hash) held
    identical, must never collapse into a single row."""

    base_package = _package()
    overrides = {
        "package_id": "a-different-package-id",
        "capabilities": ("a-different-capability",),
        "required_skills": ("a-different-required-skill",),
        "optional_skills": ("a-different-optional-skill",),
        "goal_sha256": "f" * 64,
        "instructions_sha256": "e" * 64,
    }
    changed_package = _replace(base_package, **{field: overrides[field]})
    # content_hash (and every other field) stays IDENTICAL -- isolating
    # this one dimension.
    assert changed_package.content_hash == base_package.content_hash

    shared_kwargs = dict(
        role="implementer",
        seat_id="cell-demo",
        generation=1,
        runtime=base_package.runtime,
        provider=base_package.provider,
        model=base_package.model,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        experiment_id="ordinary",
        variant_id="baseline",
        session_ref=CMUX_SESSION_REF,
        transport="cmux_classic",
    )

    first = receipts.record(package=base_package, **shared_kwargs)
    second = receipts.record(package=changed_package, **shared_kwargs)

    assert first.receipt_key != second.receipt_key
    assert len(_event_rows(database)) == 2


def test_a_new_generation_records_a_distinct_receipt(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    first_package = _package(content_hash="a" * 64)
    second_package = _package(content_hash="b" * 64)

    first = receipts.record(
        **_base_kwargs(
            package=first_package,
            runtime=first_package.runtime,
            provider=first_package.provider,
            model=first_package.model,
            session_ref=CMUX_SESSION_REF,
        )
    )
    second = receipts.record(
        **_base_kwargs(
            generation=2,
            package=second_package,
            runtime=second_package.runtime,
            provider=second_package.provider,
            model=second_package.model,
            session_ref=CMUX_SESSION_REF_2,
        )
    )

    assert first.aggregate_id == "cell-demo:1"
    assert second.aggregate_id == "cell-demo:2"
    assert first.content_hash != second.content_hash


def test_no_package_and_no_origin_fields_records_a_truthful_receipt(
    receipts: ProviderSessionReceipts,
) -> None:
    """A launch with no bound package at all (legacy/unmanaged seat) --
    if a caller chooses to record one -- is still a truthful receipt of
    the provider's acknowledgement, never a fabricated package origin."""

    receipt = receipts.record(
        **_base_kwargs(seat_id="cell-legacy", session_ref=CMUX_SESSION_REF)
    )

    assert receipt.content_hash is None
    assert receipt.package_id is None
    assert receipt.capabilities == ()
    assert receipt.required_skills == ()
    assert receipt.optional_skills == ()
    assert receipt.goal_sha256 is None
    assert receipt.instructions_sha256 is None
    assert receipt.policy_hash is None
    assert receipt.package_bound is False


def test_explicit_origin_fields_alone_record_full_metadata_with_no_package(
    receipts: ProviderSessionReceipts,
) -> None:
    """The Codex Merger has no full ``LaunchPackage`` -- only the bound
    snapshot's fields, resolved separately -- yet still records a
    truthful, COMPLETE receipt via explicit origin keywords."""

    receipt = receipts.record(
        role="merger",
        seat_id="thr_demo",
        generation=1,
        content_hash="c" * 64,
        package_id="project-merger-v1",
        capabilities=("structured-control", "merge"),
        required_skills=("skill-a",),
        optional_skills=(),
        goal_sha256="2" * 64,
        instructions_sha256="3" * 64,
        policy_hash="4" * 64,
        runtime="codex",
        provider="chatgpt",
        model="gpt-5.6-sol",
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        experiment_id="ordinary",
        variant_id="baseline",
        session_ref="thr_demo",
        transport="codex_app_server",
    )

    assert receipt.content_hash == "c" * 64
    assert receipt.package_id == "project-merger-v1"
    assert receipt.capabilities == ("structured-control", "merge")
    assert receipt.required_skills == ("skill-a",)
    assert receipt.goal_sha256 == "2" * 64
    assert receipt.instructions_sha256 == "3" * 64
    assert receipt.policy_hash == "4" * 64
    assert receipt.package_bound is True


# ---------------------------------------------------------------------------
# Package-bound completeness (hardened per re-review of 858a92b)
# ---------------------------------------------------------------------------


def test_a_full_package_bound_receipt_is_labeled_package_bound(
    receipts: ProviderSessionReceipts,
) -> None:
    package = _package()

    receipt = receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
        )
    )

    assert receipt.package_bound is True


@pytest.mark.parametrize(
    "missing_field",
    [
        "package_id",
        "policy_hash",
        "software_revision",
        "goal_sha256",
        "instructions_sha256",
    ],
)
def test_package_bound_receipt_missing_a_required_dimension_refuses(
    receipts: ProviderSessionReceipts, database: Database, missing_field: str
) -> None:
    """A receipt claiming a package origin (``content_hash`` present)
    must carry EVERY other immutable origin dimension -- package_id,
    policy_hash, software_revision, goal_sha256, AND
    instructions_sha256 -- or it is refused outright (never recorded
    partially). This is fail-open for the CALLER (the exception is
    caught by every composer's own broad-except wrapper), but this
    store itself never persists an incomplete package-bound receipt."""

    package_overrides = {
        "package_id": {"package_id": None},
        "policy_hash": {"policy_hash": None},
        "goal_sha256": {"goal_sha256": None},
        "instructions_sha256": {"instructions_sha256": None},
    }
    package = _package(**package_overrides.get(missing_field, {}))
    kwargs = _base_kwargs(
        package=package,
        runtime=package.runtime,
        provider=package.provider,
        model=package.model,
    )
    if missing_field == "software_revision":
        kwargs["software_revision"] = None

    with pytest.raises(ValueError, match=missing_field):
        receipts.record(**kwargs)

    assert _event_rows(database) == []


def test_reproduces_the_exact_reported_gap_absent_digests_are_never_accepted(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    """Exact regression for the reported violation against d9374c0: a
    valid ``LaunchPackage`` with content_hash, package_id, policy_hash,
    software_revision, and cohort all present, but ``goal_sha256=None``
    and ``instructions_sha256=None``, must be REFUSED -- not accepted
    and persisted as a package-bound receipt with both digests absent.
    Zero events may ever be written for this call."""

    package = _package(goal_sha256=None, instructions_sha256=None)
    assert package.content_hash is not None
    assert package.package_id is not None
    assert package.policy_hash is not None

    with pytest.raises(ValueError):
        receipts.record(
            **_base_kwargs(
                package=package,
                runtime=package.runtime,
                provider=package.provider,
                model=package.model,
                software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                experiment_id="ordinary",
                variant_id="baseline",
            )
        )

    assert _event_rows(database) == []
    assert database.scalar("SELECT count(*) FROM events") == 0


# ---------------------------------------------------------------------------
# Digest/hash grammar: 64-lowercase-hex (40-hex for software_revision),
# never truthiness alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["content_hash", "policy_hash", "goal_sha256", "instructions_sha256"],
)
@pytest.mark.parametrize(
    "bad_value",
    [
        "not-a-real-digest",
        "a" * 63,  # one short
        "a" * 65,  # one long
        "A" * 64,  # uppercase is refused -- lowercase only
        "g" * 64,  # 'g' is not a hex digit
        "",
    ],
)
def test_invalid_digest_grammar_refuses_regardless_of_truthiness(
    receipts: ProviderSessionReceipts,
    database: Database,
    field: str,
    bad_value: str,
) -> None:
    """Every digest field is checked by GRAMMAR (64 lowercase hex
    characters), never by truthiness alone -- a non-empty (or, for
    ``content_hash``, even an empty-but-not-``None``) malformed value
    is refused exactly the same way."""

    package = _package(**{field: bad_value})

    with pytest.raises(ValueError, match=field):
        receipts.record(
            **_base_kwargs(
                package=package,
                runtime=package.runtime,
                provider=package.provider,
                model=package.model,
            )
        )

    assert _event_rows(database) == []


@pytest.mark.parametrize(
    "bad_value",
    [
        "deadbeef",  # too short (not 40 hex)
        "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefaa",  # too long
        "DEADBEEFDEADBEEFDEADBEEFDEADBEEFDEADBEEF",  # uppercase
        "g" * 40,  # not hex
        "not-a-git-sha-at-all-just-a-placeholder",
    ],
)
def test_invalid_software_revision_grammar_refuses(
    receipts: ProviderSessionReceipts, database: Database, bad_value: str
) -> None:
    with pytest.raises(ValueError, match="software_revision"):
        receipts.record(**_base_kwargs(software_revision=bad_value))
    assert _event_rows(database) == []


def test_explicit_origin_content_hash_grammar_is_enforced_too(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    """The explicit-origin API (no ``LaunchPackage``, e.g. the Codex
    Merger) is held to the identical digest-grammar bar."""

    with pytest.raises(ValueError, match="content_hash"):
        receipts.record(
            role="merger",
            seat_id="thr_demo",
            generation=1,
            content_hash="not-a-real-hash",
            package_id="project-merger-v1",
            policy_hash="1" * 64,
            goal_sha256="2" * 64,
            instructions_sha256="3" * 64,
            runtime="codex",
            provider="chatgpt",
            model="gpt-5.6-sol",
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            experiment_id="ordinary",
            variant_id="baseline",
            session_ref="thr_demo",
            transport="codex_app_server",
        )

    assert _event_rows(database) == []


def test_package_bound_via_explicit_fields_missing_a_dimension_refuses(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    """The explicit-origin API (no ``LaunchPackage`` object, e.g. the
    Codex Merger) is held to the identical completeness bar."""

    with pytest.raises(ValueError, match="policy_hash"):
        receipts.record(
            role="merger",
            seat_id="thr_demo",
            generation=1,
            content_hash="c" * 64,
            package_id="project-merger-v1",
            policy_hash=None,
            runtime="codex",
            provider="chatgpt",
            model="gpt-5.6-sol",
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            experiment_id="ordinary",
            variant_id="baseline",
            session_ref="thr_demo",
            transport="codex_app_server",
        )

    assert _event_rows(database) == []


@pytest.mark.parametrize(
    ("experiment_id", "variant_id"),
    [("", "baseline"), ("ordinary", "")],
)
def test_blank_cohort_always_refuses_regardless_of_package_binding(
    receipts: ProviderSessionReceipts,
    database: Database,
    experiment_id: str,
    variant_id: str,
) -> None:
    with pytest.raises(ValueError):
        receipts.record(
            **_base_kwargs(experiment_id=experiment_id, variant_id=variant_id)
        )
    assert _event_rows(database) == []


@pytest.mark.parametrize("transport", ["", "some-other-transport", "CMUX_CLASSIC"])
def test_record_refuses_an_unsupported_transport(
    receipts: ProviderSessionReceipts, database: Database, transport: str
) -> None:
    with pytest.raises(ValueError):
        receipts.record(**_base_kwargs(transport=transport))
    assert _event_rows(database) == []


def test_record_refuses_an_empty_session_ref(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    with pytest.raises(ValueError):
        receipts.record(**_base_kwargs(session_ref=""))
    assert _event_rows(database) == []


# ---------------------------------------------------------------------------
# Persistence-boundary sanitization: refuse without writing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "session_ref",
    [
        "not a uuid at all",
        "99999999-9999-4999-8999-999999999999; rm -rf /",
        "thr_demo",  # a codex-shaped token is not a cmux UUID
        "a" * 300,
    ],
)
def test_cmux_transport_refuses_a_session_ref_that_is_not_a_uuid(
    receipts: ProviderSessionReceipts, database: Database, session_ref: str
) -> None:
    with pytest.raises(ValueError):
        receipts.record(
            **_base_kwargs(transport="cmux_classic", session_ref=session_ref)
        )
    assert _event_rows(database) == []


@pytest.mark.parametrize(
    "session_ref",
    [
        "has a space",
        "has\nnewline",
        "sk-abcdef0123456789",
        "Bearer-abc123",
        "a-cookie-value-here",
        "an-api-KEY-value",
        "x=y",
        "a" * 300,
    ],
)
def test_bounded_token_transports_refuse_secret_shaped_session_refs(
    receipts: ProviderSessionReceipts, database: Database, session_ref: str
) -> None:
    """Provider-returned thread/session values are untrusted input and
    receive the IDENTICAL validation as any other caller-supplied
    value."""

    for transport in ("hermes_chat", "codex_app_server"):
        with pytest.raises(ValueError):
            receipts.record(
                **_base_kwargs(transport=transport, session_ref=session_ref)
            )
    assert _event_rows(database) == []


def test_realistic_codex_and_hermes_session_refs_are_accepted(
    receipts: ProviderSessionReceipts,
) -> None:
    """Real Codex App Server thread ids and hermes session names use
    underscores/hyphens -- the bounded-token grammar must accept them,
    not just reject unsafe ones."""

    merger_receipt = receipts.record(
        **_base_kwargs(
            role="merger",
            seat_id="thr_demo",
            runtime="codex",
            provider="chatgpt",
            transport="codex_app_server",
            session_ref="thr_demo",
        )
    )
    assert merger_receipt.session_ref == "thr_demo"

    hermes_receipt = receipts.record(
        **_base_kwargs(
            role="orchestrator",
            seat_id="orch",
            runtime="hermes",
            transport="hermes_chat",
            session_ref="orch",
        )
    )
    assert hermes_receipt.session_ref == "orch"


def test_extra_key_not_allowlisted_is_refused(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    with pytest.raises(ValueError):
        receipts.record(**_base_kwargs(extra={"secret_env": "value"}))
    assert _event_rows(database) == []


@pytest.mark.parametrize(
    "value",
    [
        "has a space",
        "sk-abcdef0123456789",
        "Bearer-token-value",
        "a-cookie-value",
        "a" * 300,
    ],
)
def test_extra_value_that_looks_like_a_secret_is_refused(
    receipts: ProviderSessionReceipts, database: Database, value: str
) -> None:
    with pytest.raises(ValueError):
        receipts.record(**_base_kwargs(extra={"note": value}))
    assert _event_rows(database) == []


def test_allowlisted_extra_with_a_bounded_value_is_recorded(
    receipts: ProviderSessionReceipts,
) -> None:
    receipt = receipts.record(
        **_base_kwargs(extra={"note": "sanitized-metadata-only"})
    )

    assert receipt.extra == {"note": "sanitized-metadata-only"}


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


def test_for_seat_returns_every_receipt_for_that_exact_generation(
    receipts: ProviderSessionReceipts,
) -> None:
    package = _package()
    receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=CMUX_SESSION_REF,
        )
    )
    # A different generation is not returned by ``for_seat(..., 1)``.
    receipts.record(
        **_base_kwargs(
            generation=2,
            package=_package(content_hash="b" * 64),
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=CMUX_SESSION_REF_2,
        )
    )
    # A reseat of generation 1 under a new session records a SECOND
    # receipt for the same seat/generation.
    third_session = "77777777-7777-4777-8777-aaaaaaaaaaaa"
    receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=third_session,
        )
    )

    for_gen_1 = receipts.for_seat("cell-demo", 1)

    assert len(for_gen_1) == 2
    assert {receipt.session_ref for receipt in for_gen_1} == {
        CMUX_SESSION_REF,
        third_session,
    }
    assert for_gen_1[0].sequence < for_gen_1[1].sequence


def test_for_seat_is_empty_when_nothing_was_recorded(
    receipts: ProviderSessionReceipts,
) -> None:
    assert receipts.for_seat("cell-unknown", 1) == []


# ---------------------------------------------------------------------------
# INFRA-302 packet 5: staged-takeover attribution -- a STAGED visible-
# takeover's receipt must never be filed under the still-active incumbent's
# current generation, and must be carried onto the replacement's own
# committed generation once the transfer commits.
# ---------------------------------------------------------------------------


def test_staged_takeover_seat_id_never_collides_with_a_real_seat_generation(
) -> None:
    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        staged_takeover_seat_id,
    )

    assert STAGED_TAKEOVER_GENERATION == 0
    assert staged_takeover_seat_id("cell-demo", CMUX_SESSION_REF) != "cell-demo"
    # Two different sessions staged for the same cell get their own,
    # distinct aggregate.
    assert staged_takeover_seat_id(
        "cell-demo", CMUX_SESSION_REF
    ) != staged_takeover_seat_id("cell-demo", CMUX_SESSION_REF_2)


def test_reattribute_staged_carries_the_receipt_onto_the_committed_generation(
    receipts: ProviderSessionReceipts,
) -> None:
    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        staged_takeover_seat_id,
    )

    package = _package()
    receipts.record(
        **_base_kwargs(
            seat_id=staged_takeover_seat_id("cell-demo", CMUX_SESSION_REF),
            generation=STAGED_TAKEOVER_GENERATION,
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=CMUX_SESSION_REF,
        )
    )

    # Nothing was ever filed under the incumbent's own generation (1).
    assert receipts.for_seat("cell-demo", 1) == []

    reattributed = receipts.reattribute_staged(
        cell_id="cell-demo", session_id=CMUX_SESSION_REF, generation=2
    )

    assert reattributed is not None
    assert reattributed.seat_id == "cell-demo"
    assert reattributed.generation == 2
    assert reattributed.content_hash == package.content_hash
    assert reattributed.model == package.model
    assert reattributed.session_ref == CMUX_SESSION_REF

    [receipt] = receipts.for_seat("cell-demo", 2)
    assert receipt.content_hash == package.content_hash
    # Still nothing under the incumbent's generation, and the staged
    # aggregate is left as historical provenance, distinct from any
    # real seat generation.
    assert receipts.for_seat("cell-demo", 1) == []


def test_reattribute_staged_is_none_when_nothing_was_ever_staged(
    receipts: ProviderSessionReceipts,
) -> None:
    assert (
        receipts.reattribute_staged(
            cell_id="cell-unknown", session_id=CMUX_SESSION_REF, generation=1
        )
        is None
    )


def test_reattribute_staged_is_idempotent_on_a_retried_transfer(
    receipts: ProviderSessionReceipts,
) -> None:
    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        staged_takeover_seat_id,
    )

    package = _package()
    receipts.record(
        **_base_kwargs(
            seat_id=staged_takeover_seat_id("cell-demo", CMUX_SESSION_REF),
            generation=STAGED_TAKEOVER_GENERATION,
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=CMUX_SESSION_REF,
        )
    )

    first = receipts.reattribute_staged(
        cell_id="cell-demo", session_id=CMUX_SESSION_REF, generation=2
    )
    second = receipts.reattribute_staged(
        cell_id="cell-demo", session_id=CMUX_SESSION_REF, generation=2
    )

    assert first is not None
    assert second is not None
    assert first.event_id == second.event_id
    assert len(receipts.for_seat("cell-demo", 2)) == 1


def test_reattribute_staged_uses_the_most_recent_staged_receipt(
    receipts: ProviderSessionReceipts,
) -> None:
    """A staged takeover attempt that itself re-ran ``stage()`` (a
    restart at the staging boundary) may have recorded more than one
    receipt under the staged aggregate over time -- the most recently
    recorded one is what carries onto the committed generation."""

    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        staged_takeover_seat_id,
    )

    staged_seat_id = staged_takeover_seat_id("cell-demo", CMUX_SESSION_REF)
    older = _package(content_hash="a" * 64)
    receipts.record(
        **_base_kwargs(
            seat_id=staged_seat_id,
            generation=STAGED_TAKEOVER_GENERATION,
            package=older,
            runtime=older.runtime,
            provider=older.provider,
            model=older.model,
            session_ref=CMUX_SESSION_REF,
        )
    )
    newer = _package(content_hash="b" * 64)
    receipts.record(
        **_base_kwargs(
            seat_id=staged_seat_id,
            generation=STAGED_TAKEOVER_GENERATION,
            package=newer,
            runtime=newer.runtime,
            provider=newer.provider,
            model=newer.model,
            session_ref=CMUX_SESSION_REF_2,
        )
    )

    reattributed = receipts.reattribute_staged(
        cell_id="cell-demo", session_id=CMUX_SESSION_REF, generation=3
    )

    assert reattributed is not None
    assert reattributed.content_hash == "b" * 64
    assert reattributed.session_ref == CMUX_SESSION_REF_2


def test_latest_for_session_ref_returns_the_most_recent_matching_receipt(
    receipts: ProviderSessionReceipts,
) -> None:
    package = _package()
    shared_session = "66666666-6666-4666-8666-666666666666"
    receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            session_ref=shared_session,
        )
    )
    second_package = _package(content_hash="b" * 64)
    latest = receipts.record(
        **_base_kwargs(
            generation=2,
            package=second_package,
            runtime=second_package.runtime,
            provider=second_package.provider,
            model=second_package.model,
            session_ref=shared_session,
        )
    )

    found = receipts.latest_for_session_ref(shared_session)

    assert found is not None
    assert found.event_id == latest.event_id
    assert found.generation == 2


def test_latest_for_session_ref_is_none_when_nothing_matches(
    receipts: ProviderSessionReceipts,
) -> None:
    assert receipts.latest_for_session_ref("session-unknown") is None


# ---------------------------------------------------------------------------
# Sanitization: never prompt text, goal text, tokens, or env values
# ---------------------------------------------------------------------------


def test_payload_never_carries_goal_text_tokens_or_env_values(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    package = _package(goal=SECRET_GOAL)

    receipts.record(
        **_base_kwargs(
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            extra={"note": "sanitized-metadata-only"},
        )
    )

    [row] = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?", (EVENT_TYPE,)
    ).fetchall()
    raw = row["payload_json"]

    assert SECRET_GOAL not in raw
    assert SECRET_TOKEN not in raw
    assert "HOME=" not in raw
    assert "/Users/" not in raw
    payload = __import__("json").loads(raw)
    # Every stored field is an identifier, a digest, or a sanitized
    # session reference -- never the raw goal text.
    assert payload["goal_sha256"] == package.goal_sha256
    assert "goal" not in payload
    assert "instructions" not in payload


# ---------------------------------------------------------------------------
# software_revision: purely caller-supplied, never sampled internally
# ---------------------------------------------------------------------------


def test_software_revision_is_exactly_the_callers_value(
    receipts: ProviderSessionReceipts, database: Database
) -> None:
    """This module must never read ``runtime_activations`` (or any
    other live source) to fill in ``software_revision`` -- it is always
    exactly the caller's explicit, immutable, pre-launch value,
    including ``None`` when the caller genuinely has none."""

    with_revision = receipts.record(
        **_base_kwargs(software_revision="beefbeef" * 5)
    )
    assert with_revision.software_revision == "beefbeef" * 5

    without_revision = receipts.record(
        **_base_kwargs(
            seat_id="cell-other", software_revision=None, session_ref=CMUX_SESSION_REF
        )
    )
    assert without_revision.software_revision is None

    # A stray, unrelated ``runtime_activations`` row (as production
    # would carry) has zero effect: nothing here ever reads that table.
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?)",
            (
                "activation-1",
                1,
                1,
                "/bin/hermes-orchestrator",
                "/repo",
                "some-other-live-sha",
                database.schema_version(),
                stamp,
                stamp,
            ),
        )
    unaffected = receipts.record(
        **_base_kwargs(
            seat_id="cell-third", software_revision=None, session_ref=CMUX_SESSION_REF
        )
    )
    assert unaffected.software_revision is None


# ---------------------------------------------------------------------------
# Process-race dedup: two connections against the same database file
# ---------------------------------------------------------------------------


def test_two_connections_racing_to_record_the_same_identity_yield_one_row(
    tmp_path: Path,
) -> None:
    path = tmp_path / "shared-state.db"
    database_a = Database.open(path)
    database_b = Database.open(path)
    try:
        receipts_a = ProviderSessionReceipts(database_a, EventStore(database_a))
        receipts_b = ProviderSessionReceipts(database_b, EventStore(database_b))

        kwargs = _base_kwargs()

        # Simulate B's PRE-transaction check racing before A's commit
        # is visible to it: force B's outer ``_matching`` call to miss
        # once, so B proceeds toward its own write transaction exactly
        # as an unlucky real race would -- the IN-transaction re-check
        # (using B's own connection, after A has already committed)
        # must still catch A's row and refuse to insert a duplicate.
        original_matching = receipts_b._matching
        calls = {"n": 0}

        def racy_matching(*args: object, **kwargs2: object):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return original_matching(*args, **kwargs2)

        receipts_b._matching = racy_matching  # type: ignore[method-assign]

        first = receipts_a.record(**kwargs)
        second = receipts_b.record(**kwargs)

        assert first.event_id == second.event_id
        assert calls["n"] >= 2

        count = database_a.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (EVENT_TYPE,)
        )
        assert count == 1
    finally:
        database_a.close()
        database_b.close()


def test_simultaneous_two_thread_two_connection_race_yields_one_insert(
    tmp_path: Path,
) -> None:
    """A REAL simultaneous race: two OS threads, each with its OWN
    sqlite connection/``ProviderSessionReceipts`` to the SAME database
    file, released by a shared barrier so both start their ``record()``
    call at (as close as the runtime allows to) the same instant --
    proving the ``BEGIN IMMEDIATE`` in-transaction re-check (not merely
    a forced sequential pre-check miss) is what prevents a duplicate
    insert under genuine concurrency."""

    path = tmp_path / "race-state.db"
    # Run migrations once, up front, before any thread opens its own
    # connection -- avoids two threads racing the schema migration
    # itself, which is not what this test is about.
    Database.open(path).close()

    barrier = threading.Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        database = Database.open(path)
        try:
            receipts = ProviderSessionReceipts(database, EventStore(database))
            barrier.wait(timeout=5)
            receipt = receipts.record(**_base_kwargs())
            with lock:
                results.append(receipt)
        except BaseException as error:  # surfaced below via `errors`
            with lock:
                errors.append(error)
        finally:
            database.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(results) == 2
    assert results[0].event_id == results[1].event_id  # type: ignore[attr-defined]

    verify_database = Database.open(path)
    try:
        count = verify_database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (EVENT_TYPE,)
        )
        assert count == 1
    finally:
        verify_database.close()
