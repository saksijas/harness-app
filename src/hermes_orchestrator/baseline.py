"""Native-agent baseline manifests, configuration fingerprints, and the
trial ledger (INFRA-305).

This module is a pure library -- no CLI, no network calls, no telemetry
service -- for the "controlled native-agent baseline" slice of INFRA-305:

* :class:`BaselineManifest`/:class:`TaskFixture` describe a small, fixed
  set of resettable tasks (fixed starting commit, environment, dependency
  lock, explicit acceptance commands, reset procedure, and known external
  nondeterminism) split into a ``development`` set (used for tuning) and
  a ``held_out`` set frozen before it is ever used for a decision.
  :func:`validate_manifest` refuses a task naming a repository outside an
  explicit ``allowed_repositories`` set -- the deliberate allow-listing
  mechanism that keeps a baseline task from ever manufacturing PR2
  workload against an arbitrary repository, per the issue's directive to
  "not manufacture PR2 workload". :func:`manifest_digest` and
  :func:`held_out_digest` let a caller prove the held-out set has not
  moved since it was frozen: record ``held_out_digest(manifest)`` at
  ``split_frozen_at`` time and compare it against the same computation
  later -- any held-out edit after freezing changes the digest.

* :class:`ConfigurationFingerprint`/:func:`capture_fingerprint` version
  everything the issue says must be versioned before a comparison is
  trusted: the native agent/model, Harness configuration files, the
  policy hash, the model-tier document, every bound role-package
  snapshot, the prompt/skill files, the delegation-relevant policy keys,
  and the task fixtures themselves. Capture is strictly read-only against
  the durable :class:`~hermes_orchestrator.db.Database` -- it never
  writes a row.

* :class:`TrialRecord`/:class:`TrialLedger` are an append-only JSONL
  evidence log (reusing the existing journal/export pattern instead of
  standing up a telemetry service) with :meth:`TrialLedger.matched_pairs`
  pairing native/harness repeats of the same task under an identical
  comparison identity (see :func:`comparison_key`), classifying each pair
  as ``controlled``, ``capability_mismatch``, or ``incomplete`` rather
  than silently overwriting repeats or pairing mismatched capability, and
  :meth:`TrialLedger.unmatched` for every attempt with no counterpart --
  nothing is ever dropped. :meth:`TrialLedger.summary` separates
  ``checkpoint_reached`` (the issue's literal "at least 20 completed
  deliveries, or the ledger spanning at least two weeks, whichever comes
  first" checkpoint -- eligibility to *evaluate*) from
  ``evidence_sufficient`` (true only when a stated, defensible
  :class:`ComparisonRule` is met by *controlled* pairs). Anything short of
  that rule is reported as insufficient evidence, with explicit
  ``coverage``, ``uncertainty``, and ``gaps``, never inferred further --
  and the absence of a rare failure never justifies removing its control
  (see ``LedgerSummary.safety_controls_note``). Corrected per Sol's review
  ffeb367f (reviewed commit b852df1): the previous revision hashed
  ``captured_at`` into the comparison identity (so two honest recaptures
  of an unchanged configuration could never match), omitted the shared
  trial budget from that identity, overwrote repeat/failed trial evidence
  in ``matched_pairs``, paired capability-mismatched arms unqualified, and
  let the 20-delivery/14-day checkpoint alone flip ``evidence_sufficient``
  even for single-arm or incomplete-cost data.

Corrected again per Sol's review e6af3889 (reviewed commit b641822): the
previous revision's automatic ordinal assignment in ``_by_repeat_slot``
still overwrote a colliding repeat instead of refusing or preserving it,
explicit duplicate ``repeat`` values were accepted silently, and legacy
on-disk records that deserialize with ``repeat == 0`` (written before
ordinals existed) collided with each other and hid earlier attempts.
:meth:`TrialLedger.append` now refuses an explicit collision with
:class:`DuplicateRepeatSlot`, assigns automatic (``repeat=0``) ordinals
under an exclusive file lock so concurrent appenders never collide, and
legacy ``repeat == 0`` records are assigned stable ordinals on read
(:attr:`TrialRecord.repeat_source` records whether an ordinal was
caller-supplied, ledger-assigned, or legacy-resolved) rather than ever
overwriting one another. A residual on-disk collision (two explicit rows
claiming the same slot) is reported by :meth:`TrialLedger.invalid`
rather than silently dropped or paired. The review also found
``summary`` blending a descriptive all-attempts completion rate with the
controlled-pairs cost statistics under one ``uncertainty`` mapping,
letting a population of capability-mismatched failures distort an
apparent completion-rate comparison; ``LedgerSummary.uncertainty`` now
separates ``controlled`` (completion rate and costs computed only over
matched controlled pairs) from ``all_attempts`` (a labeled, descriptive
rate over every record, plus mismatch/incomplete/unmatched/invalid
counts) and never blends the two.

Corrected again per Sol's review c2d3c500 (reviewed commit 689588e): a
caller could supply ``TrialLedger.summary`` a manifest that was never
actually bound to the ledger's records -- ``summary`` only checked that
recorded task ids appeared in the supplied manifest, never that the
manifest's fixture content (in particular, its development/held-out
splits) was what the records' :attr:`TrialRecord.fingerprint_digest`
was actually captured against. A genuine fingerprint captured under one
manifest, replayed against a different manifest with the same task ids
but a relabelled split, could therefore launder development-only
evidence into an apparently-sufficient held-out result. Fixed by
binding fixture context to the fingerprint at capture/append time
instead of trusting whatever manifest ``summary`` happens to be given:
:func:`task_fixture_digest` (factored out of :func:`capture_fingerprint`
so both share one implementation) hashes every task's full fixture
content, including its ``split``, so relabelling a split changes it;
:class:`FingerprintRegistry` durably records, per
:func:`fingerprint_digest`, the :func:`task_fixture_digest` a fingerprint
was actually captured under; :attr:`TrialRecord.task_fixture_digest`
carries that bound context on the record itself, filled in by
:meth:`TrialLedger.append` from a supplied ``registry`` when the caller
does not already know it -- never invented when the registry does not
recognize the fingerprint. ``summary`` now classifies every record
against ``task_fixture_digest(manifest)``: ``verified`` (matches) is the
only population split-based sufficiency can be computed over;
``mismatched_context`` (a different, known digest) and ``unverified``
(unknown) are excluded from sufficiency and reported by digest in
``coverage``/``LedgerSummary.context`` rather than silently relabelled
under whatever manifest was supplied. Without a manifest, sufficiency
computation is unchanged (there is nothing to verify against).

Corrected again per Sol's review 19c37b81 (reviewed commit 455e52c): the
previous revision's ``--task-fixture-digest`` override (added so a
fingerprint captured *elsewhere* could still be recorded) bypassed the
c2d3c500 linkage invariant entirely -- :meth:`TrialLedger.append`
consulted a :class:`FingerprintRegistry` only when a record's
``task_fixture_digest`` was ``None`` and unconditionally preserved any
caller-supplied value otherwise, even for a fingerprint the registry
already knew under a *contradictory* fixture context; ``summary`` then
trusted that prepopulated field as proof of verification without ever
checking it against the registry. Independent probe: capture/register
fingerprint A under a development-only manifest, then record pairs
under A with a bare ``--task-fixture-digest`` naming manifest B's
digest -- every record was accepted and ``summary(B)`` reported
``evidence_sufficient=True`` though not one trial used B. Fixed by
enforcing the linkage invariant at the library boundary, never trusting
a caller-populated field: :meth:`TrialLedger.append` now refuses (
:class:`FixtureContextConflict`) a caller-supplied digest that
contradicts a *known* fingerprint's registered context; a bare digest
for an unknown/elsewhere fingerprint is stored but marked
:attr:`TrialRecord.task_fixture_source`\\ ``="attested"`` rather than
``"registry"``. :meth:`FingerprintRegistry.import_fingerprint` lets a
caller import the full fingerprint document an elsewhere capture
printed (recomputing its digest from the imported comparison key and
refusing a tampered one), linking that provenance so its records verify
properly instead of relying on a bare override.
:meth:`TrialLedger.summary` no longer classifies a record from its own
``task_fixture_digest`` field at all: verification is now looked up via
:meth:`FingerprintRegistry.verify` keyed strictly by
``fingerprint_digest``, so an ``attested`` (unlinked) record can never
be reported ``verified`` and cannot contribute to sufficiency, and
``context["attested_records"]`` reports how many records are relying on
an unlinked override.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC as _UTC
from datetime import datetime
from math import sqrt
from pathlib import Path
from typing import Any, Literal

import yaml

from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import policy_hash as _role_package_policy_hash

Difficulty = Literal["small", "medium", "large"]
Split = Literal["development", "held_out"]
Arm = Literal["native", "harness"]
Outcome = Literal["completed", "failed", "abandoned", "running"]

_VALID_DIFFICULTIES = frozenset({"small", "medium", "large"})
_VALID_SPLITS = frozenset({"development", "held_out"})
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")

#: Delegation-relevant keys of ``config/policies.yaml`` (INFRA-305
#: "memory/delegation policy" versioning requirement): ``mode`` gates
#: whether the policy engine acts at all, ``throughput`` carries the
#: concurrent-slice cap and lane-ownership rules that govern how work is
#: delegated to children, ``stall_consultations_before_automation`` and
#: ``max_active_session_hours`` bound how long a delegated seat runs
#: before escalating, and ``experiments`` names any active
#: lane-intent/delegation cohort a trial might be running under.
_DELEGATION_POLICY_KEYS: tuple[str, ...] = (
    "mode",
    "throughput",
    "stall_consultations_before_automation",
    "max_active_session_hours",
    "experiments",
)


def _json_safe(value: Any) -> Any:
    """Recursively normalize ``value`` for canonical-JSON hashing.

    Any ``Mapping`` becomes a plain ``dict`` and any list/tuple becomes a
    plain ``list``, so hashing never depends on key order or on whether a
    caller passed a ``dict``, ``MappingProxyType``, or tuple.
    """

    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _json_safe(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


@dataclass(frozen=True, slots=True)
class TrialBudget:
    """The total compute/time budget a trial (either arm) must respect."""

    max_wall_seconds: int
    max_total_tokens: int
    max_human_interventions: int


@dataclass(frozen=True, slots=True)
class TaskFixture:
    """One representative, resettable baseline task."""

    task_id: str
    title: str
    repository: str
    start_commit: str
    environment: Mapping[str, str]
    #: Path to a lockfile, or a content digest of one -- ``None`` when the
    #: task has no pinned dependency set.
    dependency_lock: str | None
    acceptance: tuple[str, ...]
    reset_procedure: tuple[str, ...]
    known_nondeterminism: tuple[str, ...]
    difficulty: Difficulty
    split: Split
    source_issue: str | None
    capability_notes: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "repository": self.repository,
            "start_commit": self.start_commit,
            "environment": dict(self.environment),
            "dependency_lock": self.dependency_lock,
            "acceptance": list(self.acceptance),
            "reset_procedure": list(self.reset_procedure),
            "known_nondeterminism": list(self.known_nondeterminism),
            "difficulty": self.difficulty,
            "split": self.split,
            "source_issue": self.source_issue,
            "capability_notes": list(self.capability_notes),
        }


def _task_fixture_from_document(document: Mapping[str, Any]) -> TaskFixture:
    dependency_lock = document.get("dependency_lock")
    source_issue = document.get("source_issue")
    return TaskFixture(
        task_id=str(document["task_id"]),
        title=str(document["title"]),
        repository=str(document["repository"]),
        start_commit=str(document["start_commit"]),
        environment=dict(document.get("environment") or {}),
        dependency_lock=None if dependency_lock is None else str(dependency_lock),
        acceptance=tuple(document.get("acceptance", ())),
        reset_procedure=tuple(document.get("reset_procedure", ())),
        known_nondeterminism=tuple(document.get("known_nondeterminism", ())),
        difficulty=document["difficulty"],
        split=document["split"],
        source_issue=None if source_issue is None else str(source_issue),
        capability_notes=tuple(document.get("capability_notes", ())),
    )


@dataclass(frozen=True, slots=True)
class BaselineManifest:
    """A versioned set of baseline tasks plus the shared trial budget."""

    name: str
    created_at: str
    #: ``None`` means the development/held-out split has not been frozen
    #: yet -- tasks may still move between splits. Once set, the
    #: held-out split must not change again (see :func:`held_out_digest`).
    split_frozen_at: str | None
    budget: TrialBudget
    tasks: tuple[TaskFixture, ...]
    insufficient_evidence_rule: str
    schema_version: int = 1


def load_manifest(path: Path | str) -> BaselineManifest:
    """Load a :class:`BaselineManifest` from a YAML file."""

    document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    budget_document = document.get("budget") or {}
    budget = TrialBudget(
        max_wall_seconds=int(budget_document["max_wall_seconds"]),
        max_total_tokens=int(budget_document["max_total_tokens"]),
        max_human_interventions=int(budget_document["max_human_interventions"]),
    )
    tasks = tuple(
        _task_fixture_from_document(task_document)
        for task_document in document.get("tasks", ())
    )
    split_frozen_at = document.get("split_frozen_at")
    return BaselineManifest(
        schema_version=int(document.get("schema_version", 1)),
        name=str(document["name"]),
        created_at=str(document["created_at"]),
        split_frozen_at=None if split_frozen_at is None else str(split_frozen_at),
        budget=budget,
        tasks=tasks,
        insufficient_evidence_rule=str(document["insufficient_evidence_rule"]),
    )


def validate_manifest(
    manifest: BaselineManifest,
    *,
    allowed_repositories: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Return validation-failure reasons for ``manifest`` (empty = valid).

    ``allowed_repositories``, when given, refuses any task whose
    ``repository`` is not in that set -- the allow-listing the issue asks
    for so a baseline task can never manufacture PR2 workload against an
    arbitrary repository. Omitting it (the default) skips that check
    entirely; the caller decides when to enforce it.
    """

    reasons: list[str] = []
    seen_ids: set[str] = set()
    splits_present: set[str] = set()
    allowed = None if allowed_repositories is None else frozenset(allowed_repositories)

    for task in manifest.tasks:
        if task.task_id in seen_ids:
            reasons.append(f"duplicate task_id: {task.task_id!r}")
        seen_ids.add(task.task_id)

        if not task.acceptance:
            reasons.append(f"task {task.task_id!r} has no acceptance commands")
        if not task.reset_procedure:
            reasons.append(f"task {task.task_id!r} has no reset_procedure steps")
        if not _HEX40_RE.match(task.start_commit):
            reasons.append(
                f"task {task.task_id!r} start_commit {task.start_commit!r} is "
                "not 40 lowercase hex characters"
            )
        if task.difficulty not in _VALID_DIFFICULTIES:
            reasons.append(
                f"task {task.task_id!r} has invalid difficulty {task.difficulty!r}"
            )
        if task.split not in _VALID_SPLITS:
            reasons.append(f"task {task.task_id!r} has invalid split {task.split!r}")
        else:
            splits_present.add(task.split)

        if allowed is not None and task.repository not in allowed:
            reasons.append(
                f"task {task.task_id!r} repository {task.repository!r} is not "
                "in the allowed repository set (allow-listing exists so a "
                "baseline task can never manufacture PR2 workload against an "
                "arbitrary repository -- see module docstring)"
            )

    if manifest.split_frozen_at is not None:
        missing = _VALID_SPLITS - splits_present
        if missing:
            reasons.append(
                "manifest is frozen (split_frozen_at is set) but has no "
                f"tasks in split(s): {', '.join(sorted(missing))}"
            )

    return tuple(reasons)


def _manifest_payload(manifest: BaselineManifest) -> dict[str, Any]:
    return {
        "schema_version": manifest.schema_version,
        "name": manifest.name,
        "created_at": manifest.created_at,
        "split_frozen_at": manifest.split_frozen_at,
        "budget": {
            "max_wall_seconds": manifest.budget.max_wall_seconds,
            "max_total_tokens": manifest.budget.max_total_tokens,
            "max_human_interventions": manifest.budget.max_human_interventions,
        },
        "tasks": [task.as_dict() for task in manifest.tasks],
        "insufficient_evidence_rule": manifest.insufficient_evidence_rule,
    }


def manifest_digest(manifest: BaselineManifest) -> str:
    """Sha256 hex digest over ``manifest``'s canonical JSON."""

    return _sha256_text(_canonical_json(_manifest_payload(manifest)))


def held_out_digest(manifest: BaselineManifest) -> str:
    """Sha256 hex digest over only the ``held_out``-split tasks.

    Record this at ``split_frozen_at`` time and recompute it later: an
    unchanged digest proves the held-out set has not moved since it was
    frozen (the issue's "separate a small development set from a
    held-out set before tuning" requirement), independent of any
    development-split edits, which never touch this digest.
    """

    held_out_tasks = sorted(
        (task.as_dict() for task in manifest.tasks if task.split == "held_out"),
        key=lambda payload: str(payload["task_id"]),
    )
    return _sha256_text(_canonical_json(held_out_tasks))


def task_fixture_digest(manifest: BaselineManifest) -> str:
    """Sha256 hex digest over every task's full fixture content.

    Includes each task's ``split`` (via :meth:`TaskFixture.as_dict`), so
    relabelling a task from ``development`` to ``held_out`` (or back)
    changes this digest even though the task's id is unchanged -- the
    property :class:`FingerprintRegistry`/:class:`TrialRecord` rely on to
    bind a captured fingerprint's evidence to the exact fixture context
    (including splits) it was captured under (Sol review c2d3c500,
    reviewed commit 689588e). This is the same computation
    :func:`capture_fingerprint` uses for
    :attr:`ConfigurationFingerprint.task_fixture_digest` -- factored out
    here so :meth:`TrialLedger.summary` can compute the same digest for
    an independently-supplied manifest and compare.
    """

    tasks = sorted(
        (task.as_dict() for task in manifest.tasks),
        key=lambda payload: str(payload["task_id"]),
    )
    return _sha256_text(_canonical_json(tasks))


@dataclass(frozen=True, slots=True)
class ConfigurationFingerprint:
    """A read-only snapshot of everything that must be versioned before a
    native-agent/Harness comparison can be trusted (INFRA-305)."""

    captured_at: str
    native_agent: Mapping[str, object]
    runtime_git_sha: str | None
    harness_config_digests: Mapping[str, str]
    policy_hash: str | None
    model_tiers_digest: str | None
    role_packages: tuple[tuple[str, str], ...]
    prompts_skills_digest: str | None
    memory_delegation_policy: Mapping[str, object]
    task_fixture_digest: str
    #: The manifest's shared :class:`TrialBudget` (native and Harness
    #: arms alike). Bound into :func:`comparison_key` -- see ffeb367f
    #: C01 -- so a budget change alone (independent of every other
    #: configuration value) makes trials noncomparable.
    budget: TrialBudget


def _active_runtime_git_sha(database: Database) -> str | None:
    """The active ``runtime_activations`` row's ``git_sha``, or ``None``.

    Reuses the exact read ``attribution_source.py``'s ``_active_git_sha``
    and ``post_merge.py``'s ``_current_activation`` already perform
    (``SELECT ... FROM runtime_activations WHERE state = 'active'``) --
    a read-only lookup of the one durable activation row
    ``activation.py``'s ``RuntimeActivator`` writes. Never writes.
    """

    row = database.execute(
        "SELECT git_sha FROM runtime_activations WHERE state = 'active'"
    ).fetchone()
    return None if row is None else str(row["git_sha"])


def _bound_role_packages(database: Database) -> tuple[tuple[str, str], ...]:
    rows = database.execute(
        "SELECT package_id, content_hash FROM role_package_snapshots "
        "ORDER BY package_id, content_hash"
    ).fetchall()
    return tuple((str(row["package_id"]), str(row["content_hash"])) for row in rows)


def _harness_config_digests(repo_root: Path) -> dict[str, str]:
    config_dir = repo_root / "config"
    digests: dict[str, str] = {}
    if not config_dir.is_dir():
        return digests
    for yaml_path in sorted(config_dir.glob("*.yaml")):
        if not yaml_path.is_file():
            continue
        relative = yaml_path.relative_to(repo_root).as_posix()
        digests[relative] = _sha256_bytes(yaml_path.read_bytes())
    return digests


def _prompts_skills_digest(repo_root: Path) -> str | None:
    """Sha256 over the sorted contents of the repo's own prompt files.

    Mirrors ``runtime.resolve_prompt_file``'s ``repo_root / "prompts" /
    name`` fallback location (the pre-activation source of prompt
    assets) rather than an activated-runtime copy, since fingerprinting
    is about the checked-out configuration a baseline trial is run
    against, not a durably-activated deployment.
    """

    prompts_dir = repo_root / "prompts"
    if not prompts_dir.is_dir():
        return None
    prompt_paths = sorted(path for path in prompts_dir.glob("*.md") if path.is_file())
    if not prompt_paths:
        return None
    hasher = hashlib.sha256()
    for prompt_path in prompt_paths:
        hasher.update(prompt_path.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(prompt_path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def capture_fingerprint(
    database: Database,
    repo_root: Path,
    manifest: BaselineManifest,
    *,
    native_agent: Mapping[str, object],
    now: Callable[[], datetime] | None = None,
) -> ConfigurationFingerprint:
    """Capture a :class:`ConfigurationFingerprint`.

    Strictly read-only: every value comes from an existing durable row
    (``runtime_activations``, ``role_package_snapshots``) or from files
    already on disk under ``repo_root``. Nothing is written.
    """

    moment = (now or (lambda: datetime.now(_UTC)))()
    resolved_root = Path(repo_root).expanduser().resolve(strict=False)
    config_dir = resolved_root / "config"

    policies_path = config_dir / "policies.yaml"
    policy_digest: str | None = None
    memory_delegation: dict[str, Any] = {}
    if policies_path.exists():
        policies_document = (
            yaml.safe_load(policies_path.read_text(encoding="utf-8")) or {}
        )
        policy_digest = _role_package_policy_hash(policies_document)
        for key in _DELEGATION_POLICY_KEYS:
            if key in policies_document:
                memory_delegation[key] = policies_document[key]

    tiers_path = config_dir / "model-tiers.yaml"
    model_tiers_digest: str | None = None
    if tiers_path.exists():
        model_tiers_digest = _sha256_bytes(tiers_path.read_bytes())
        memory_delegation["model_tiers"] = (
            yaml.safe_load(tiers_path.read_text(encoding="utf-8")) or {}
        )

    return ConfigurationFingerprint(
        captured_at=moment.isoformat(),
        native_agent=_json_safe(native_agent),
        runtime_git_sha=_active_runtime_git_sha(database),
        harness_config_digests=_harness_config_digests(resolved_root),
        policy_hash=policy_digest,
        model_tiers_digest=model_tiers_digest,
        role_packages=_bound_role_packages(database),
        prompts_skills_digest=_prompts_skills_digest(resolved_root),
        memory_delegation_policy=memory_delegation,
        task_fixture_digest=task_fixture_digest(manifest),
        budget=manifest.budget,
    )


def comparison_key(fingerprint: ConfigurationFingerprint) -> Mapping[str, object]:
    """The canonical comparison identity for ``fingerprint``.

    Every field of ``fingerprint`` *except* ``captured_at`` -- an
    observation timestamp, not a configuration difference (see
    :func:`capture_provenance`) -- plus the shared :class:`TrialBudget`.
    Two fingerprints with an identical ``comparison_key`` are the
    definition of "trials that may be treated as comparable" (Sol review
    ffeb367f, C01): independent captures of an unchanged configuration
    taken at different times produce the same key, while a change to any
    budget component (max wall seconds/tokens/interventions) changes it
    even when every task/model/tool/policy value is unchanged.
    """

    return {
        "native_agent": _json_safe(fingerprint.native_agent),
        "runtime_git_sha": fingerprint.runtime_git_sha,
        "harness_config_digests": _json_safe(fingerprint.harness_config_digests),
        "policy_hash": fingerprint.policy_hash,
        "model_tiers_digest": fingerprint.model_tiers_digest,
        "role_packages": [list(pair) for pair in fingerprint.role_packages],
        "prompts_skills_digest": fingerprint.prompts_skills_digest,
        "memory_delegation_policy": _json_safe(fingerprint.memory_delegation_policy),
        "task_fixture_digest": fingerprint.task_fixture_digest,
        "budget": {
            "max_wall_seconds": fingerprint.budget.max_wall_seconds,
            "max_total_tokens": fingerprint.budget.max_total_tokens,
            "max_human_interventions": fingerprint.budget.max_human_interventions,
        },
    }


def capture_provenance(fingerprint: ConfigurationFingerprint) -> Mapping[str, object]:
    """Observation metadata for ``fingerprint`` that is *not* part of the
    comparison identity -- currently just ``captured_at``. Kept separate
    from :func:`comparison_key` so recording when a fingerprint was taken
    never affects whether two fingerprints are treated as the same
    configuration (ffeb367f C01)."""

    return {"captured_at": fingerprint.captured_at}


def fingerprint_digest(fingerprint: ConfigurationFingerprint) -> str:
    """Sha256 hex digest over ``fingerprint``'s :func:`comparison_key`.

    Deliberately excludes ``captured_at`` (see :func:`capture_provenance`)
    so two independent captures of an unchanged configuration -- taken at
    different times -- produce the identical digest, while including the
    shared :class:`TrialBudget` so a budget change alone changes the
    digest (ffeb367f C01). This is the digest stored on
    :attr:`TrialRecord.fingerprint_digest` and used by
    :meth:`TrialLedger.matched_pairs` to decide comparability.
    """

    return _sha256_text(_canonical_json(comparison_key(fingerprint)))


@dataclass(frozen=True, slots=True)
class RegisteredFingerprint:
    """One :class:`FingerprintRegistry` entry -- the fixture/comparison
    context a captured :class:`ConfigurationFingerprint` was actually
    taken under, keyed by its :func:`fingerprint_digest` (Sol review
    c2d3c500, reviewed commit 689588e)."""

    digest: str
    task_fixture_digest: str
    comparison_key: Mapping[str, object]
    provenance: Mapping[str, object]


#: The exact field set :func:`comparison_key` produces for a
#: :class:`ConfigurationFingerprint` -- also the shape
#: ``baseline-fingerprint --json`` prints (see
#: ``cli._baseline_fingerprint_payload``, which mirrors this list
#: verbatim). :meth:`FingerprintRegistry.import_fingerprint` requires
#: every one of these keys to be present on an imported document before
#: it will recompute a digest from it (Sol review 19c37b81, reviewed
#: commit 455e52c).
_COMPARISON_KEY_FIELDS: tuple[str, ...] = (
    "native_agent",
    "runtime_git_sha",
    "harness_config_digests",
    "policy_hash",
    "model_tiers_digest",
    "role_packages",
    "prompts_skills_digest",
    "memory_delegation_policy",
    "task_fixture_digest",
    "budget",
)
_BUDGET_FIELDS: tuple[str, ...] = (
    "max_wall_seconds",
    "max_total_tokens",
    "max_human_interventions",
)


class FingerprintImportRejected(ValueError):
    """Raised by :meth:`FingerprintRegistry.import_fingerprint` when the
    imported document is missing a required :data:`_COMPARISON_KEY_FIELDS`
    field, carries no usable ``task_fixture_digest``, or names a
    ``digest`` that disagrees with the digest recomputed from its own
    comparison-key fields (Sol review 19c37b81, reviewed commit
    455e52c) -- refusing to import a tampered, truncated, or corrupted
    fingerprint document rather than trusting its stated digest as
    proof."""


@dataclass(slots=True)
class FingerprintRegistry:
    """An append-only JSONL registry, adjacent to the trial ledger, of
    every :class:`ConfigurationFingerprint` ever captured -- durable
    proof of the fixture context (:func:`task_fixture_digest`) a given
    :func:`fingerprint_digest` was actually captured under (Sol review
    c2d3c500, reviewed commit 689588e).

    :meth:`TrialLedger.append` consults this registry to bind a record's
    :attr:`TrialRecord.task_fixture_digest` from the fingerprint it
    actually names, instead of trusting whatever manifest a caller later
    happens to pass to :meth:`TrialLedger.summary` -- the fix for a
    captured fingerprint from one manifest being replayed against a
    different manifest (same task ids, relabelled splits) to launder
    development-only evidence into an apparently-sufficient held-out
    result.
    """

    path: Path

    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _raw(self) -> tuple[dict[str, Any], ...]:
        if not self.path.exists():
            return ()
        text = self.path.read_text(encoding="utf-8")
        return tuple(json.loads(line) for line in text.splitlines() if line.strip())

    def _write_if_new(self, digest: str, payload: dict[str, Any]) -> None:
        """Write ``payload`` under an exclusive lock, unless ``digest``
        is already registered (idempotent for both :meth:`register` and
        :meth:`import_fingerprint`)."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path()
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                if self.get(digest) is None:
                    with self.path.open("a", encoding="utf-8") as handle:
                        handle.write(_canonical_json(payload))
                        handle.write("\n")
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def register(self, fingerprint: ConfigurationFingerprint) -> str:
        """Durably record ``fingerprint``'s fixture/comparison context,
        keyed by its :func:`fingerprint_digest`. Idempotent: registering
        an already-known digest again writes nothing new and returns the
        same digest."""

        digest = fingerprint_digest(fingerprint)
        payload = {
            "digest": digest,
            "task_fixture_digest": fingerprint.task_fixture_digest,
            "comparison_key": _json_safe(comparison_key(fingerprint)),
            "provenance": _json_safe(capture_provenance(fingerprint)),
        }
        self._write_if_new(digest, payload)
        return digest

    def import_fingerprint(self, document: Mapping[str, object]) -> str:
        """Import a fingerprint captured *elsewhere*, from the full
        document ``baseline-fingerprint --json`` prints (the
        :data:`_COMPARISON_KEY_FIELDS` plus ``provenance`` and,
        optionally, the stated ``digest``), and register it exactly as
        :meth:`register` would (Sol review 19c37b81, reviewed commit
        455e52c).

        The digest is never taken from the document -- it is RECOMPUTED
        from the imported comparison-key fields using the identical rule
        :func:`fingerprint_digest` uses (sha256 hex over the canonical
        JSON of those fields), and the fixture digest a caller can later
        link against comes from the imported key's own
        ``task_fixture_digest`` field. :class:`FingerprintImportRejected`
        is raised -- and nothing is written -- when a required field is
        missing, ``task_fixture_digest`` is absent/``None``, or the
        document's stated ``digest`` (when present) disagrees with the
        recomputed one: a bare override should never be able to stand in
        for imported provenance, so a document that cannot prove itself
        internally consistent is refused rather than trusted.

        Idempotent, like :meth:`register`: importing an already-known
        digest again writes nothing new.
        """

        missing = [field for field in _COMPARISON_KEY_FIELDS if field not in document]
        budget_raw = document.get("budget") if "budget" not in missing else None
        if "budget" not in missing:
            if not isinstance(budget_raw, Mapping):
                raise FingerprintImportRejected(
                    "fingerprint document's 'budget' field must be a mapping"
                )
            missing.extend(
                f"budget.{key}" for key in _BUDGET_FIELDS if key not in budget_raw
            )
        if missing:
            raise FingerprintImportRejected(
                "fingerprint document missing required field(s): "
                + ", ".join(missing)
            )

        raw_fixture_digest = document["task_fixture_digest"]
        if raw_fixture_digest is None:
            raise FingerprintImportRejected(
                "fingerprint document has no usable task_fixture_digest "
                "-- refusing to import a fingerprint with no fixture "
                "context to link"
            )

        assert isinstance(budget_raw, Mapping)  # narrowed by the check above
        comparison = {
            "native_agent": _json_safe(document["native_agent"]),
            "runtime_git_sha": document["runtime_git_sha"],
            "harness_config_digests": _json_safe(document["harness_config_digests"]),
            "policy_hash": document["policy_hash"],
            "model_tiers_digest": document["model_tiers_digest"],
            "role_packages": [
                list(pair) for pair in document["role_packages"]  # type: ignore[union-attr]
            ],
            "prompts_skills_digest": document["prompts_skills_digest"],
            "memory_delegation_policy": _json_safe(
                document["memory_delegation_policy"]
            ),
            "task_fixture_digest": raw_fixture_digest,
            "budget": {
                "max_wall_seconds": budget_raw["max_wall_seconds"],
                "max_total_tokens": budget_raw["max_total_tokens"],
                "max_human_interventions": budget_raw["max_human_interventions"],
            },
        }
        recomputed_digest = _sha256_text(_canonical_json(comparison))

        stated_digest = document.get("digest")
        if stated_digest is not None and str(stated_digest) != recomputed_digest:
            raise FingerprintImportRejected(
                f"fingerprint document's stated digest {stated_digest!r} "
                "does not match the digest recomputed from its own "
                f"comparison-key fields ({recomputed_digest!r}); refusing "
                "to import a tampered or corrupted fingerprint document"
            )

        provenance_raw = document.get("provenance")
        provenance = (
            _json_safe(provenance_raw) if isinstance(provenance_raw, Mapping) else {}
        )
        payload = {
            "digest": recomputed_digest,
            "task_fixture_digest": str(raw_fixture_digest),
            "comparison_key": comparison,
            "provenance": provenance,
        }
        self._write_if_new(recomputed_digest, payload)
        return recomputed_digest

    def verify(
        self, digest: str, task_fixture_digest: str
    ) -> Literal["verified", "mismatched", "unknown"]:
        """Classify ``task_fixture_digest`` against whatever fixture
        context this registry actually recorded for ``digest`` (Sol
        review 19c37b81, reviewed commit 455e52c) -- the single place
        :meth:`TrialLedger.summary` and :meth:`TrialLedger.append` decide
        fixture-context linkage from, instead of trusting any value
        parked on a :class:`TrialRecord` itself.

        * ``"unknown"`` -- this registry has never seen ``digest`` (never
          registered nor imported).
        * ``"verified"`` -- ``digest`` is known and its registered
          :attr:`RegisteredFingerprint.task_fixture_digest` equals
          ``task_fixture_digest``.
        * ``"mismatched"`` -- ``digest`` is known but its registered
          fixture digest is a *different* value.
        """

        registered = self.get(digest)
        if registered is None:
            return "unknown"
        if registered.task_fixture_digest == task_fixture_digest:
            return "verified"
        return "mismatched"

    def get(self, digest: str) -> RegisteredFingerprint | None:
        """The :class:`RegisteredFingerprint` for ``digest``, or ``None``
        when this registry has never seen that digest -- never guessed
        or inferred."""

        for payload in self._raw():
            if payload["digest"] == digest:
                return RegisteredFingerprint(
                    digest=str(payload["digest"]),
                    task_fixture_digest=str(payload["task_fixture_digest"]),
                    comparison_key=payload["comparison_key"],
                    provenance=payload["provenance"],
                )
        return None

    def digests(self) -> tuple[str, ...]:
        """Every distinct digest registered, in first-registration
        order."""

        seen: list[str] = []
        for payload in self._raw():
            digest = str(payload["digest"])
            if digest not in seen:
                seen.append(digest)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class TrialRecord:
    """One native- or harness-arm trial outcome for one task."""

    trial_id: str
    task_id: str
    arm: Arm
    fingerprint_digest: str
    started_at: str
    ended_at: str | None
    outcome: Outcome
    human_interventions: int
    total_tokens: int | None
    wall_seconds: float | None
    notes: tuple[str, ...]
    capability_mismatch: tuple[str, ...]
    #: 1-based attempt ordinal within ``(task_id, arm, fingerprint_digest)``
    #: -- the second native attempt at the same task under the same
    #: fingerprint is ``repeat=2``, and so on. Pass ``0`` (the default) to
    #: have :meth:`TrialLedger.append` assign the next ordinal for that
    #: key automatically; the record :meth:`TrialLedger.append` actually
    #: stores carries the assigned value, never ``0`` (ffeb367f C02).
    repeat: int = 0
    #: Provenance of :attr:`repeat` (Sol review e6af3889): ``"explicit"``
    #: when a caller passed a nonzero ``repeat`` itself, ``"assigned"``
    #: when :meth:`TrialLedger.append` picked the next free ordinal for a
    #: ``repeat=0`` caller, and ``"legacy"`` when the row was decoded
    #: (:meth:`from_dict`) with no ``repeat_source`` on disk and
    #: ``repeat == 0`` -- a row written before ordinals existed, whose
    #: effective ordinal :meth:`TrialLedger.records` assigns on read.
    repeat_source: Literal["explicit", "assigned", "legacy"] = "explicit"
    #: The :func:`task_fixture_digest` bound to this record at append
    #: time (Sol review c2d3c500, reviewed commit 689588e) -- ``None``
    #: when no :class:`FingerprintRegistry` was consulted, or the
    #: registry did not recognize :attr:`fingerprint_digest`, i.e. the
    #: record's fixture context is unverified. :meth:`TrialLedger.append`
    #: is the only place this is ever filled in, and only from a
    #: registry's own recorded context -- never invented or copied from
    #: whatever manifest a caller later happens to pass to
    #: :meth:`TrialLedger.summary`.
    task_fixture_digest: str | None = None
    #: Provenance of :attr:`task_fixture_digest` (Sol review 19c37b81,
    #: reviewed commit 455e52c): ``"registry"`` when
    #: :meth:`TrialLedger.append` filled or confirmed it from a
    #: :class:`FingerprintRegistry` that recognized
    #: :attr:`fingerprint_digest`; ``"attested"`` when a caller supplied
    #: it (e.g. a bare ``--task-fixture-digest`` override) for a
    #: fingerprint the registry did not recognize, i.e. it is asserted
    #: but not independently linked to any recomputed provenance; ``None``
    #: when no digest is bound at all. :meth:`TrialLedger.summary` only
    #: ever credits ``"registry"``-sourced digests toward
    #: ``verified`` -- an ``"attested"`` record stays unverified until
    #: its fingerprint is imported/registered (see
    #: :meth:`FingerprintRegistry.import_fingerprint`).
    task_fixture_source: Literal["registry", "attested"] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "task_id": self.task_id,
            "arm": self.arm,
            "fingerprint_digest": self.fingerprint_digest,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "outcome": self.outcome,
            "human_interventions": self.human_interventions,
            "total_tokens": self.total_tokens,
            "wall_seconds": self.wall_seconds,
            "notes": list(self.notes),
            "capability_mismatch": list(self.capability_mismatch),
            "repeat": self.repeat,
            "repeat_source": self.repeat_source,
            "task_fixture_digest": self.task_fixture_digest,
            "task_fixture_source": self.task_fixture_source,
        }

    @staticmethod
    def from_dict(payload: Mapping[str, Any]) -> TrialRecord:
        ended_at = payload.get("ended_at")
        total_tokens = payload.get("total_tokens")
        wall_seconds = payload.get("wall_seconds")
        raw_repeat = int(payload.get("repeat", 0))
        repeat_source = payload.get("repeat_source")
        if repeat_source is None:
            # No repeat_source on disk: either a genuinely legacy row
            # (repeat omitted or 0, written before ordinals existed) or
            # an explicit nonzero repeat from a build that predates this
            # field. Either way, repeat == 0 here means "legacy" -- it
            # is resolved to an effective ordinal on read.
            repeat_source = "legacy" if raw_repeat == 0 else "explicit"
        task_fixture_digest = payload.get("task_fixture_digest")
        task_fixture_source = payload.get("task_fixture_source")
        if task_fixture_source is None and task_fixture_digest is not None:
            # No task_fixture_source on disk (a row written before this
            # field existed) but a digest is present: the only prior
            # source of a digest was a caller-supplied
            # ``--task-fixture-digest``/``task_fixture_digest=`` value,
            # since registry-sourced binding and this field were added
            # together (Sol review 19c37b81, reviewed commit 455e52c).
            task_fixture_source = "attested"
        return TrialRecord(
            trial_id=str(payload["trial_id"]),
            task_id=str(payload["task_id"]),
            arm=payload["arm"],
            fingerprint_digest=str(payload["fingerprint_digest"]),
            started_at=str(payload["started_at"]),
            ended_at=None if ended_at is None else str(ended_at),
            outcome=payload["outcome"],
            human_interventions=int(payload["human_interventions"]),
            total_tokens=None if total_tokens is None else int(total_tokens),
            wall_seconds=None if wall_seconds is None else float(wall_seconds),
            notes=tuple(payload.get("notes", ())),
            capability_mismatch=tuple(payload.get("capability_mismatch", ())),
            repeat=raw_repeat,
            repeat_source=repeat_source,
            task_fixture_digest=(
                None if task_fixture_digest is None else str(task_fixture_digest)
            ),
            task_fixture_source=task_fixture_source,
        )


class DuplicateRepeatSlot(ValueError):
    """Raised by :meth:`TrialLedger.append` when a caller-supplied
    (nonzero) ``repeat`` collides with a record already on the ledger for
    the same ``(task_id, arm, fingerprint_digest)`` key (Sol review
    e6af3889). Nothing is written -- the earlier record and its costs are
    untouched and remain visible via :meth:`TrialLedger.records`,
    :meth:`TrialLedger.unmatched`, and :meth:`TrialLedger.matched_pairs`.
    Pass ``repeat=0`` instead to have the ledger assign the next free
    ordinal for that key.
    """

    def __init__(self, existing: TrialRecord):
        self.existing = existing
        super().__init__(
            f"repeat={existing.repeat} is already recorded for task "
            f"{existing.task_id!r} arm {existing.arm!r} fingerprint "
            f"{existing.fingerprint_digest!r} (existing trial_id="
            f"{existing.trial_id!r}); pass repeat=0 to get the next free "
            "ordinal instead of an explicit value"
        )


class FixtureContextConflict(ValueError):
    """Raised by :meth:`TrialLedger.append` when a caller-supplied
    ``task_fixture_digest`` (e.g. a bare ``--task-fixture-digest``
    override) CONTRADICTS the fixture context a known
    ``fingerprint_digest`` was actually registered under (Sol review
    19c37b81, reviewed commit 455e52c). Nothing is written -- the
    previous revision preserved the caller's value unconditionally in
    this situation, which let a known fingerprint's fixture context be
    laundered via an override that disagreed with what it was actually
    captured under. Pass a matching digest, omit it entirely (to let the
    registry fill it in), or use :meth:`FingerprintRegistry.import_fingerprint`
    to correctly link an elsewhere capture before recording against it.
    """

    def __init__(self, record: TrialRecord, registered: RegisteredFingerprint):
        self.record = record
        self.registered = registered
        super().__init__(
            f"task_fixture_digest={record.task_fixture_digest!r} for trial "
            f"{record.trial_id!r} contradicts the fixture context "
            f"{registered.task_fixture_digest!r} already registered for "
            f"fingerprint {record.fingerprint_digest!r}; refusing to "
            "overwrite a known fingerprint's fixture context with a "
            "conflicting override"
        )


PairClassification = Literal["controlled", "capability_mismatch", "incomplete"]

#: Outcomes that mean a trial has not finished -- a pair where either side
#: is still ``running``/``abandoned`` cannot be a controlled comparison
#: (ffeb367f C02).
_INCOMPLETE_OUTCOMES = frozenset({"running", "abandoned"})

#: Carried on every :class:`LedgerSummary` -- the issue's standing
#: prohibition on inferring a safety-control removal from the mere
#: absence of a failure it would have caught (ffeb367f C03).
SAFETY_CONTROLS_NOTE = "absence of a rare failure never justifies removing its control"


@dataclass(frozen=True, slots=True)
class MatchedPair:
    """One native/harness repeat pair at a shared ``(task_id,
    fingerprint_digest, repeat)`` identity.

    ``classification`` is ``capability_mismatch`` when either side
    recorded a non-empty :attr:`TrialRecord.capability_mismatch`,
    ``incomplete`` when either side is still ``running``/``abandoned`` or
    has an unknown ``total_tokens``/``wall_seconds`` (cost not yet
    known), else ``controlled`` -- a failed outcome with known costs is
    still ``controlled``: failures are evidence, not noise (ffeb367f
    C02).
    """

    task_id: str
    fingerprint_digest: str
    repeat: int
    native: TrialRecord
    harness: TrialRecord
    classification: PairClassification
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UnmatchedTrial:
    """A :class:`TrialRecord` with no counterpart at its ``repeat``
    ordinal in the opposite arm, and why."""

    record: TrialRecord
    reason: str


@dataclass(frozen=True, slots=True)
class InvalidSlot:
    """Two or more on-disk :class:`TrialRecord` rows that explicitly claim
    the same ``(task_id, arm, fingerprint_digest, repeat)`` slot -- a
    collision the ledger cannot resolve by itself (e.g. written by an
    older build that did not refuse the collision at append time; Sol
    review e6af3889). Neither record is dropped: both stay reachable
    here, both are excluded from :meth:`TrialLedger.matched_pairs` and
    :meth:`TrialLedger.unmatched` (an ambiguous slot cannot be silently
    paired or reported as a clean single attempt), and
    ``LedgerSummary.coverage["invalid_slots"]`` counts them.
    """

    records: tuple[TrialRecord, ...]
    reason: str


def _classify_pair(
    native: TrialRecord, harness: TrialRecord
) -> tuple[PairClassification, tuple[str, ...]]:
    reasons: list[str] = []
    for side_name, side_record in (("native", native), ("harness", harness)):
        for note in side_record.capability_mismatch:
            reasons.append(f"{side_name} capability_mismatch: {note}")
    if reasons:
        return "capability_mismatch", tuple(reasons)

    for side_name, side_record in (("native", native), ("harness", harness)):
        if side_record.outcome in _INCOMPLETE_OUTCOMES:
            reasons.append(f"{side_name} outcome is {side_record.outcome!r}")
        if side_record.total_tokens is None:
            reasons.append(f"{side_name} total_tokens is unknown")
        if side_record.wall_seconds is None:
            reasons.append(f"{side_name} wall_seconds is unknown")
    if reasons:
        return "incomplete", tuple(reasons)

    return "controlled", ()


@dataclass(frozen=True, slots=True)
class ComparisonRule:
    """The defensible-comparison rule that must be met, over *controlled*
    pairs, before :class:`LedgerSummary` reports ``evidence_sufficient``
    (ffeb367f C03). Independent of the 20-delivery/14-day checkpoint,
    which only bounds when a baseline is *evaluated*, never whether it is
    *sufficient*."""

    min_controlled_pairs: int = 10
    min_tasks: int = 3
    min_pairs_per_split: Mapping[str, int] = field(
        default_factory=lambda: {"development": 0, "held_out": 3}
    )
    #: When ``True`` (the default), only pairs classified ``controlled``
    #: (complete costs on both sides) count toward the rule. When
    #: ``False``, a pair whose only defect is an unknown cost (outcome
    #: otherwise final, i.e. not ``running``/``abandoned``) also counts.
    require_complete_costs: bool = True


@dataclass(frozen=True, slots=True)
class LedgerSummary:
    """Aggregate counts, coverage, uncertainty, and the checkpoint/
    sufficiency determination (ffeb367f C03)."""

    total: int
    outcome_counts: Mapping[str, int]
    by_split: Mapping[str, Mapping[str, int]]
    by_difficulty: Mapping[str, Mapping[str, int]]
    span_days: float | None
    completed_count: int
    #: True once at least 20 deliveries have ``outcome == "completed"``
    #: OR the ledger's timestamps span at least 14 days -- the issue's
    #: literal checkpoint. This is eligibility to *evaluate* the
    #: baseline, never a claim that the evidence is sufficient.
    checkpoint_reached: bool
    #: True only when ``rule`` (see :meth:`TrialLedger.summary`) is met
    #: by *controlled* pairs -- independent of ``checkpoint_reached``.
    evidence_sufficient: bool
    #: Controlled/capability-mismatch/incomplete pair counts, unmatched
    #: attempt count, on-disk collision (``invalid_slots``) record count,
    #: tasks covered, per-split controlled-pair counts, and per-arm
    #: failure/completion counts -- reported regardless of whether the
    #: checkpoint has been reached.
    coverage: Mapping[str, object]
    #: Two clearly labeled, never-blended populations (Sol e6af3889):
    #: ``"controlled"`` -- per-arm completion rate (``n`` and a Wilson
    #: 95% interval) and per-arm mean/median ``wall_seconds``/
    #: ``total_tokens``, computed ONLY over the arms of *controlled*
    #: pairs -- and ``"all_attempts"`` -- a descriptive per-arm
    #: completion rate (with ``n``) over EVERY record, plus
    #: ``capability_mismatch``/``incomplete``/``unmatched``/``invalid``
    #: attempt counts. Never blend the two populations.
    uncertainty: Mapping[str, object]
    #: Human-readable reasons ``evidence_sufficient`` is ``False``; empty
    #: when it is ``True``.
    gaps: tuple[str, ...]
    #: Fixture-context verification against the supplied ``manifest`` AND
    #: ``registry`` (Sol review 19c37b81, reviewed commit 455e52c,
    #: superseding c2d3c500's field-trusting rule): ``{
    #: "expected_task_fixture_digest": task_fixture_digest(manifest) or
    #: None, "verified_records": n, "mismatched_context_records": n,
    #: "unverified_records": n, "context_cohorts": {digest: count},
    #: "attested_records": n }``. A record counts as ``verified`` only
    #: when ``registry.verify(record.fingerprint_digest,
    #: expected_task_fixture_digest) == "verified"`` -- never trusted
    #: from ``TrialRecord.task_fixture_digest`` alone, so an
    #: ``"attested"`` (unlinked) record can never read as verified even
    #: when its own field happens to agree. ``"mismatched"`` ->
    #: ``mismatched_context`` and ``"unknown"`` -> ``unverified``, both
    #: excluded from split-based sufficiency and reported here and in
    #: ``coverage`` -- never silently relabelled under whichever
    #: manifest ``summary`` happens to be given. ``attested_records``
    #: counts records whose digest is asserted but not registry-linked,
    #: regardless of ``manifest``/``registry``. Without a ``manifest``,
    #: ``expected_task_fixture_digest`` is ``None`` and every
    #: verification count is ``0``; without a ``registry`` (even with a
    #: manifest), every record is ``unverified`` -- there is nothing
    #: independent to check a claim against.
    context: Mapping[str, object]
    #: The standing safety-controls caveat, always present.
    safety_controls_note: str = SAFETY_CONTROLS_NOTE


def _wilson_interval(successes: int, n: int) -> tuple[float, float]:
    """Wilson score 95% confidence interval for a binomial rate."""

    if n == 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    phat = successes / n
    denom = 1.0 + (z * z) / n
    center = phat + (z * z) / (2 * n)
    margin = z * sqrt((phat * (1.0 - phat) + (z * z) / (4 * n)) / n)
    lower = (center - margin) / denom
    upper = (center + margin) / denom
    return (max(0.0, lower), min(1.0, upper))


def _mean_median_n(values: list[float]) -> dict[str, float | int | None]:
    n = len(values)
    if n == 0:
        return {"mean": None, "median": None, "n": 0}
    ordered = sorted(values)
    mid = n // 2
    median = ordered[mid] if n % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2.0
    return {"mean": sum(values) / n, "median": median, "n": n}


@dataclass(slots=True)
class TrialLedger:
    """An append-only JSONL evidence log of :class:`TrialRecord` rows.

    Reuses the existing journal/export pattern the issue asks for
    ("Reuse journal/native evidence exports and a small scorecard; no
    telemetry service") instead of a database table or a service: one
    file, one canonical-JSON record per line, appended and never
    rewritten.
    """

    path: Path

    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def append(
        self,
        record: TrialRecord,
        *,
        registry: FingerprintRegistry | None = None,
    ) -> TrialRecord:
        """Append ``record``, returning the record actually stored.

        Slot identity is lossless (Sol review e6af3889): the whole
        read-decide-write sequence below runs under an exclusive
        ``fcntl.flock`` on an adjacent ``.lock`` file, re-reading the
        ledger *inside* the lock, so two concurrent appenders (threads or
        processes) can never be handed the same automatic ordinal.

        * ``record.repeat == 0`` (the default) -- the next free 1-based
          ordinal for ``(task_id, arm, fingerprint_digest)`` is assigned;
          the stored/returned record carries that value with
          ``repeat_source="assigned"``, never ``0``.
        * ``record.repeat != 0`` -- a caller-tracked ordinal. If it
          collides with an existing record at that key,
          :class:`DuplicateRepeatSlot` is raised and NOTHING is written
          (the earlier record and its costs are untouched). Otherwise it
          is stored as given with ``repeat_source="explicit"``.

        Fixture-context linkage (Sol review 19c37b81, reviewed commit
        455e52c, superseding c2d3c500's binding rule): when ``registry``
        is given and knows ``record.fingerprint_digest`` --

        * a caller-supplied ``record.task_fixture_digest`` that
          CONTRADICTS the registry's own recorded fixture context for
          that fingerprint raises :class:`FixtureContextConflict` and
          writes NOTHING. A bare override can never stand in for or
          overwrite a known fingerprint's actual provenance -- the prior
          revision preserved it unconditionally, which is exactly what
          let development-only evidence be laundered as held-out.
        * a caller-supplied digest that MATCHES, or no digest at all, is
          stored as the registry's own recorded digest with
          ``task_fixture_source="registry"`` -- the record is now
          properly linked, regardless of whether the caller already knew
          the value.

        When the registry does not recognize the digest (or no
        ``registry`` is given at all): a caller-supplied digest is
        stored as given but marked ``task_fixture_source="attested"`` --
        asserted, not independently linked, and therefore never counted
        as ``verified`` by :meth:`summary`. ``None`` stays ``None``
        (unverified, no source).
        """

        if registry is not None:
            registered = registry.get(record.fingerprint_digest)
        else:
            registered = None

        if registered is not None:
            if (
                record.task_fixture_digest is not None
                and record.task_fixture_digest != registered.task_fixture_digest
            ):
                raise FixtureContextConflict(record, registered)
            record = replace(
                record,
                task_fixture_digest=registered.task_fixture_digest,
                task_fixture_source="registry",
            )
        elif record.task_fixture_digest is not None:
            record = replace(record, task_fixture_source="attested")

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path()
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                key = (record.task_id, record.arm, record.fingerprint_digest)
                same_key = [
                    existing
                    for existing in self.records()
                    if (
                        existing.task_id,
                        existing.arm,
                        existing.fingerprint_digest,
                    )
                    == key
                ]
                if record.repeat == 0:
                    next_ordinal = (
                        max((existing.repeat for existing in same_key), default=0) + 1
                    )
                    record = replace(
                        record, repeat=next_ordinal, repeat_source="assigned"
                    )
                else:
                    collision = next(
                        (
                            existing
                            for existing in same_key
                            if existing.repeat == record.repeat
                        ),
                        None,
                    )
                    if collision is not None:
                        raise DuplicateRepeatSlot(collision)
                    record = replace(record, repeat_source="explicit")

                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(_canonical_json(record.as_dict()))
                    handle.write("\n")
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        return record

    def _raw_records(self) -> tuple[TrialRecord, ...]:
        if not self.path.exists():
            return ()
        text = self.path.read_text(encoding="utf-8")
        return tuple(
            TrialRecord.from_dict(json.loads(line))
            for line in text.splitlines()
            if line.strip()
        )

    def _resolve(self) -> tuple[tuple[TrialRecord, ...], tuple[InvalidSlot, ...]]:
        """Effective records plus on-disk collisions (Sol e6af3889).

        Legacy rows (``repeat_source == "legacy"``, i.e. decoded with
        ``repeat == 0``) are assigned stable ordinals in append order
        within their ``(task_id, arm, fingerprint_digest)`` key, taking
        the lowest ordinal not already claimed by an explicit record at
        that key -- so a legacy row never collides with, or overwrites,
        an explicit one. Two (or more) explicit rows that nevertheless
        claim the very same ordinal at one key are left untouched but
        reported as an :class:`InvalidSlot`; nothing is ever dropped.
        """

        raw = self._raw_records()
        by_key: dict[tuple[str, str, str], list[int]] = {}
        for index, record in enumerate(raw):
            key = (record.task_id, record.arm, record.fingerprint_digest)
            by_key.setdefault(key, []).append(index)

        resolved: list[TrialRecord] = list(raw)
        invalid_slots: list[InvalidSlot] = []

        for indices in by_key.values():
            explicit_by_ordinal: dict[int, list[int]] = {}
            legacy_indices: list[int] = []
            for index in indices:
                record = raw[index]
                if record.repeat_source == "legacy":
                    legacy_indices.append(index)
                else:
                    explicit_by_ordinal.setdefault(record.repeat, []).append(index)

            for _ordinal, ordinal_indices in explicit_by_ordinal.items():
                if len(ordinal_indices) > 1:
                    invalid_slots.append(
                        InvalidSlot(
                            records=tuple(raw[index] for index in ordinal_indices),
                            reason="duplicate_repeat_slot",
                        )
                    )

            used_ordinals = set(explicit_by_ordinal.keys())
            next_candidate = 1
            for index in legacy_indices:
                while next_candidate in used_ordinals:
                    next_candidate += 1
                used_ordinals.add(next_candidate)
                resolved[index] = replace(
                    raw[index], repeat=next_candidate, repeat_source="legacy"
                )
                next_candidate += 1

        return tuple(resolved), tuple(invalid_slots)

    def records(self) -> tuple[TrialRecord, ...]:
        """Every record on the ledger, in append order, with legacy
        ``repeat == 0`` rows assigned their effective ordinal (Sol
        e6af3889) -- nothing is ever dropped, including records involved
        in an on-disk collision (see :meth:`invalid`)."""

        return self._resolve()[0]

    def invalid(self) -> tuple[InvalidSlot, ...]:
        """On-disk ``(task_id, arm, fingerprint_digest, repeat)``
        collisions (Sol e6af3889): rows that explicitly claim the same
        slot. Both/all colliding records remain in :meth:`records` but
        are excluded from :meth:`matched_pairs` and :meth:`unmatched`."""

        return self._resolve()[1]

    def _invalid_records(self) -> frozenset[TrialRecord]:
        invalid: set[TrialRecord] = set()
        for slot in self.invalid():
            invalid.update(slot.records)
        return frozenset(invalid)

    def _by_repeat_slot(
        self, records: Iterable[TrialRecord]
    ) -> dict[tuple[str, str], dict[int, dict[str, TrialRecord]]]:
        invalid = self._invalid_records()
        by_key: dict[tuple[str, str], dict[int, dict[str, TrialRecord]]] = {}
        for record in records:
            if record in invalid:
                continue
            key = (record.task_id, record.fingerprint_digest)
            by_key.setdefault(key, {}).setdefault(record.repeat, {})[record.arm] = (
                record
            )
        return by_key

    def matched_pairs(self) -> tuple[MatchedPair, ...]:
        """Native/harness pairs sharing a task, fingerprint, and repeat
        ordinal -- one :class:`MatchedPair` per ordinal present in BOTH
        arms, in ordinal order, never overwriting a repeat or a failed
        predecessor (ffeb367f C02; see :meth:`unmatched` for attempts
        with no counterpart). A repeat ordinal involved in an on-disk
        collision (see :meth:`invalid`) is excluded entirely rather than
        arbitrarily paired (e6af3889).
        """

        by_key = self._by_repeat_slot(self.records())
        pairs: list[MatchedPair] = []
        for task_id, fingerprint_digest in sorted(by_key):
            slots = by_key[(task_id, fingerprint_digest)]
            for repeat in sorted(slots):
                slot = slots[repeat]
                if "native" not in slot or "harness" not in slot:
                    continue
                native = slot["native"]
                harness = slot["harness"]
                classification, reasons = _classify_pair(native, harness)
                pairs.append(
                    MatchedPair(
                        task_id=task_id,
                        fingerprint_digest=fingerprint_digest,
                        repeat=repeat,
                        native=native,
                        harness=harness,
                        classification=classification,
                        reasons=reasons,
                    )
                )
        return tuple(pairs)

    def unmatched(self) -> tuple[UnmatchedTrial, ...]:
        """Every record with no counterpart at its ``(task_id,
        fingerprint_digest, repeat)`` in the opposite arm, in ledger
        order, with the reason (ffeb367f C02). Nothing is ever dropped
        from the ledger -- a repeat or a failed attempt that never got a
        counterpart still shows up here rather than disappearing. A
        record involved in an on-disk collision is reported by
        :meth:`invalid` instead, not here (e6af3889)."""

        records = self.records()
        invalid = self._invalid_records()
        by_key = self._by_repeat_slot(records)
        unmatched: list[UnmatchedTrial] = []
        for record in records:
            if record in invalid:
                continue
            slot = by_key[(record.task_id, record.fingerprint_digest)][record.repeat]
            other_arm = "harness" if record.arm == "native" else "native"
            if other_arm not in slot:
                unmatched.append(
                    UnmatchedTrial(
                        record=record,
                        reason=(
                            f"no {other_arm} record at repeat {record.repeat} for "
                            f"task {record.task_id!r} fingerprint "
                            f"{record.fingerprint_digest!r}"
                        ),
                    )
                )
        return tuple(unmatched)

    def summary(
        self,
        manifest: BaselineManifest | None = None,
        rule: ComparisonRule | None = None,
        *,
        registry: FingerprintRegistry | None = None,
    ) -> LedgerSummary:
        """Aggregate the ledger, optionally broken down by ``manifest``
        and gated by ``rule`` (default: :class:`ComparisonRule`\\ ``()``).

        ``by_split``/``by_difficulty`` bucket under ``"unknown"`` when
        ``manifest`` is omitted or does not carry a record's
        ``task_id`` -- the summary is always computable from the ledger
        alone, with per-task-fixture context layered in when available.

        Fixture-context verification is now LINKED, never trusted from a
        record's own field (Sol review 19c37b81, reviewed commit
        455e52c, superseding c2d3c500's field-trusting rule): a record
        counts as ``verified`` only when ``registry.verify(
        record.fingerprint_digest, task_fixture_digest(manifest))``
        returns ``"verified"`` -- i.e. ``registry`` independently knows
        that exact fingerprint AND recorded it under the fixture context
        ``manifest`` hashes to right now. ``"mismatched"`` (a known
        fingerprint registered under a *different* fixture context) is
        reported as ``mismatched_context``; ``"unknown"`` (the registry
        has never seen that fingerprint) is reported as ``unverified`` --
        so a bare ``task_fixture_digest="attested"`` record can never
        read as verified merely because its own field happens to agree
        with the manifest. Without a ``registry`` (even with a
        ``manifest``), every record is unverified for split-based
        purposes: there is nothing independent to check the record's
        claim against.
        """

        active_rule = rule if rule is not None else ComparisonRule()
        records = self.records()
        tasks_by_id = (
            {task.task_id: task for task in manifest.tasks} if manifest else {}
        )

        attested_records = [
            record for record in records if record.task_fixture_source == "attested"
        ]

        # Fixture-context verification (Sol review 19c37b81, reviewed
        # commit 455e52c): classification is looked up strictly via
        # ``registry.verify(fingerprint_digest, expected)`` -- never
        # from ``record.task_fixture_digest`` itself, so a prepopulated
        # or attested field is never trusted as proof. This is what
        # stops a fingerprint genuinely captured under one manifest (or
        # a bare, unlinked override) from being replayed/relayed as
        # verified evidence for a different manifest. Without a
        # manifest there is nothing to verify against, so classification
        # is skipped entirely and eligibility below falls back to the
        # pre-existing, unfiltered computation.
        expected_task_fixture_digest = (
            task_fixture_digest(manifest) if manifest is not None else None
        )
        verified_records: set[TrialRecord] = set()
        mismatched_context_records: list[TrialRecord] = []
        unverified_records: list[TrialRecord] = []
        context_cohorts: dict[str, int] = {}
        if manifest is not None:
            for record in records:
                if registry is None:
                    unverified_records.append(record)
                    continue
                classification = registry.verify(
                    record.fingerprint_digest, expected_task_fixture_digest
                )
                if classification == "verified":
                    verified_records.add(record)
                elif classification == "mismatched":
                    mismatched_context_records.append(record)
                    registered = registry.get(record.fingerprint_digest)
                    cohort_digest = (
                        registered.task_fixture_digest
                        if registered is not None
                        else "unknown"
                    )
                    context_cohorts[cohort_digest] = (
                        context_cohorts.get(cohort_digest, 0) + 1
                    )
                else:
                    unverified_records.append(record)

        outcome_counts: dict[str, int] = {}
        by_split: dict[str, dict[str, int]] = {}
        by_difficulty: dict[str, dict[str, int]] = {}
        by_arm_outcome: dict[str, dict[str, int]] = {}
        timestamps: list[datetime] = []

        for record in records:
            outcome_counts[record.outcome] = outcome_counts.get(record.outcome, 0) + 1

            task = tasks_by_id.get(record.task_id)
            split_key = task.split if task is not None else "unknown"
            difficulty_key = task.difficulty if task is not None else "unknown"

            split_bucket = by_split.setdefault(split_key, {})
            split_bucket[record.outcome] = split_bucket.get(record.outcome, 0) + 1

            difficulty_bucket = by_difficulty.setdefault(difficulty_key, {})
            difficulty_bucket[record.outcome] = (
                difficulty_bucket.get(record.outcome, 0) + 1
            )

            arm_bucket = by_arm_outcome.setdefault(record.arm, {})
            arm_bucket[record.outcome] = arm_bucket.get(record.outcome, 0) + 1

            timestamps.append(_parse_timestamp(record.started_at))
            if record.ended_at is not None:
                timestamps.append(_parse_timestamp(record.ended_at))

        span_days: float | None = None
        if len(timestamps) == 1:
            span_days = 0.0
        elif len(timestamps) > 1:
            span_days = (max(timestamps) - min(timestamps)).total_seconds() / 86400.0

        completed_count = outcome_counts.get("completed", 0)
        checkpoint_reached = completed_count >= 20 or (
            span_days is not None and span_days >= 14.0
        )

        pairs = self.matched_pairs()
        unmatched_attempts = self.unmatched()
        controlled_pairs = [p for p in pairs if p.classification == "controlled"]
        capability_mismatch_pairs = [
            p for p in pairs if p.classification == "capability_mismatch"
        ]
        incomplete_pairs = [p for p in pairs if p.classification == "incomplete"]

        pairs_by_split: dict[str, int] = {}
        for pair in controlled_pairs:
            task = tasks_by_id.get(pair.task_id)
            split_key = task.split if task is not None else "unknown"
            pairs_by_split[split_key] = pairs_by_split.get(split_key, 0) + 1

        invalid_slots = self.invalid()
        invalid_records = self._invalid_records()

        coverage: dict[str, object] = {
            "controlled_pairs": len(controlled_pairs),
            "capability_mismatch_pairs": len(capability_mismatch_pairs),
            "incomplete_pairs": len(incomplete_pairs),
            "unmatched_attempts": len(unmatched_attempts),
            "invalid_slots": len(invalid_records),
            "tasks_covered": tuple(
                sorted({pair.task_id for pair in controlled_pairs})
            ),
            "pairs_by_split": dict(pairs_by_split),
            "failures_by_arm": {
                arm: counts.get("failed", 0) for arm, counts in by_arm_outcome.items()
            },
            "completions_by_arm": {
                arm: counts.get("completed", 0)
                for arm, counts in by_arm_outcome.items()
            },
            "mismatched_context_records": len(mismatched_context_records),
            "unverified_records": len(unverified_records),
            "context_cohorts": dict(context_cohorts),
            "attested_records": len(attested_records),
        }

        # -- "controlled" population: completion rate and costs computed
        # ONLY over the arms of *controlled* pairs (Sol e6af3889) -- never
        # blended with the all-attempts population below.
        controlled_outcome_counts: dict[str, dict[str, int]] = {
            "native": {},
            "harness": {},
        }
        for pair in controlled_pairs:
            for arm, side in (("native", pair.native), ("harness", pair.harness)):
                bucket = controlled_outcome_counts[arm]
                bucket[side.outcome] = bucket.get(side.outcome, 0) + 1

        controlled_completion_rate: dict[str, object] = {}
        for arm, counts in controlled_outcome_counts.items():
            n = sum(counts.values())
            successes = counts.get("completed", 0)
            lower, upper = _wilson_interval(successes, n)
            controlled_completion_rate[arm] = {
                "n": n,
                "rate": (successes / n) if n else None,
                "ci95": [lower, upper],
            }

        wall_seconds_by_arm: dict[str, list[float]] = {"native": [], "harness": []}
        total_tokens_by_arm: dict[str, list[float]] = {"native": [], "harness": []}
        for pair in controlled_pairs:
            wall_seconds_by_arm["native"].append(pair.native.wall_seconds)  # type: ignore[arg-type]
            wall_seconds_by_arm["harness"].append(pair.harness.wall_seconds)  # type: ignore[arg-type]
            total_tokens_by_arm["native"].append(float(pair.native.total_tokens))  # type: ignore[arg-type]
            total_tokens_by_arm["harness"].append(float(pair.harness.total_tokens))  # type: ignore[arg-type]

        # -- "all_attempts" population: a plainly-labeled DESCRIPTIVE rate
        # over every record for that arm, regardless of pairing --
        # reported separately so it is never mistaken for the controlled
        # comparison above (Sol e6af3889: a population of
        # capability-mismatched failures must not distort the controlled
        # rate, and vice versa).
        all_attempts_completion_rate: dict[str, object] = {}
        for arm, counts in by_arm_outcome.items():
            n = sum(counts.values())
            successes = counts.get("completed", 0)
            all_attempts_completion_rate[arm] = {
                "n": n,
                "rate": (successes / n) if n else None,
            }

        capability_mismatch_attempts = sum(
            1 for record in records if record.capability_mismatch
        )
        incomplete_attempts = sum(
            1
            for record in records
            if record.outcome in _INCOMPLETE_OUTCOMES
            or record.total_tokens is None
            or record.wall_seconds is None
        )

        uncertainty: dict[str, object] = {
            "controlled": {
                "completion_rate": controlled_completion_rate,
                "wall_seconds": {
                    arm: _mean_median_n(values)
                    for arm, values in wall_seconds_by_arm.items()
                },
                "total_tokens": {
                    arm: _mean_median_n(values)
                    for arm, values in total_tokens_by_arm.items()
                },
            },
            "all_attempts": {
                "completion_rate": all_attempts_completion_rate,
                "capability_mismatch": capability_mismatch_attempts,
                "incomplete": incomplete_attempts,
                "unmatched": len(unmatched_attempts),
                "invalid": len(invalid_records),
            },
        }

        # Pairs eligible toward the sufficiency rule -- strictly
        # "controlled" unless the rule relaxes the complete-costs
        # requirement, in which case a pair whose only defect is an
        # unknown cost (not a running/abandoned outcome) also counts.
        eligible_pairs = list(controlled_pairs)
        if not active_rule.require_complete_costs:
            eligible_pairs.extend(
                pair
                for pair in incomplete_pairs
                if pair.native.outcome not in _INCOMPLETE_OUTCOMES
                and pair.harness.outcome not in _INCOMPLETE_OUTCOMES
            )
        if manifest is not None:
            # Fail closed: a pair only counts toward sufficiency when
            # BOTH its native and harness records are individually
            # verified against this exact manifest's fixture content
            # (Sol review c2d3c500) -- a mismatched or unverified record
            # on either side excludes the whole pair, it is never
            # silently relabelled under the supplied manifest's splits.
            eligible_pairs = [
                pair
                for pair in eligible_pairs
                if pair.native in verified_records and pair.harness in verified_records
            ]
        eligible_tasks = sorted({pair.task_id for pair in eligible_pairs})
        eligible_pairs_by_split: dict[str, int] = {}
        for pair in eligible_pairs:
            task = tasks_by_id.get(pair.task_id)
            split_key = task.split if task is not None else "unknown"
            eligible_pairs_by_split[split_key] = (
                eligible_pairs_by_split.get(split_key, 0) + 1
            )

        gaps: list[str] = []
        if len(eligible_pairs) < active_rule.min_controlled_pairs:
            gaps.append(
                f"{len(eligible_pairs)} controlled pairs (rule needs "
                f"{active_rule.min_controlled_pairs})"
            )
        if len(eligible_tasks) < active_rule.min_tasks:
            gaps.append(
                f"{len(eligible_tasks)} tasks covered (rule needs "
                f"{active_rule.min_tasks})"
            )
        for split_name, minimum in active_rule.min_pairs_per_split.items():
            have = eligible_pairs_by_split.get(split_name, 0)
            if have < minimum:
                gaps.append(f"{split_name} pairs {have} (rule needs {minimum})")
        if invalid_slots:
            gaps.append(
                f"{len(invalid_records)} records in {len(invalid_slots)} "
                "duplicate-repeat-slot collision(s) excluded from pairing "
                "(see TrialLedger.invalid())"
            )
        if manifest is not None and unverified_records:
            gaps.append(
                f"{len(unverified_records)} record(s) have no verified "
                "fixture context (task_fixture_digest unknown -- never "
                "registered, or appended without a FingerprintRegistry) "
                "and are excluded from split-based sufficiency"
            )
        if manifest is not None and mismatched_context_records:
            cohorts = ", ".join(
                f"{digest}: {count}"
                for digest, count in sorted(context_cohorts.items())
            )
            gaps.append(
                f"{len(mismatched_context_records)} record(s) are bound to "
                "a fixture context that does not match the supplied "
                f"manifest (expected {expected_task_fixture_digest}) and "
                f"are excluded from sufficiency, not relabelled: {cohorts}"
            )

        evidence_sufficient = len(gaps) == 0

        context: dict[str, object] = {
            "expected_task_fixture_digest": expected_task_fixture_digest,
            "verified_records": len(verified_records),
            "mismatched_context_records": len(mismatched_context_records),
            "unverified_records": len(unverified_records),
            "context_cohorts": dict(context_cohorts),
            #: Records whose ``task_fixture_digest`` was stored as
            #: ``task_fixture_source="attested"`` -- asserted by a
            #: caller (e.g. a bare ``--task-fixture-digest`` override)
            #: rather than independently linked via a
            #: ``FingerprintRegistry`` (Sol review 19c37b81, reviewed
            #: commit 455e52c). Reported regardless of ``registry``/
            #: ``manifest``: an attested record can never be
            #: ``verified`` above until its fingerprint is
            #: registered/imported.
            "attested_records": len(attested_records),
        }

        return LedgerSummary(
            total=len(records),
            outcome_counts=outcome_counts,
            by_split=by_split,
            by_difficulty=by_difficulty,
            span_days=span_days,
            completed_count=completed_count,
            checkpoint_reached=checkpoint_reached,
            evidence_sufficient=evidence_sufficient,
            coverage=coverage,
            uncertainty=uncertainty,
            gaps=tuple(gaps),
            context=context,
        )
