"""Bind an immutable role-package snapshot when a seat is provisioned or
rotated (INFRA-215, role-packages plan Task 2, seat half).

Design doc: ``docs/superpowers/specs/2026-09-06-role-runtime-experimentation-
design.md``, sections "Assignable role packages" and "Seat configuration and
capabilities". Task 1 (``role_packages.py``) gave Harness an immutable,
content-addressed package snapshot and a write-once seat-generation binding
store. This module is the seat-provisioning glue that actually produces a
:class:`~hermes_orchestrator.role_packages.RolePackageSource` for a concrete
``(project_key, role)`` at the moment a seat comes into existence -- so an
active seat's package is bound once, durably, and never silently drifts
when a prompt file changes underneath it.
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from hermes_orchestrator.codex_merger import MERGER_GOAL
from hermes_orchestrator.config import Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.instance_profiles import (
    PACKAGE_REVISION_KEY,
    ProfileSelection,
    RevisionCheck,
    load_overlay,
    record_selection_in,
    select_profile,
)
from hermes_orchestrator.operator_memory import MEMORY_HEADER, memory_block
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.role_packages import (
    RolePackageConflict,
    RolePackageSnapshot,
    RolePackageSource,
    RolePackageStore,
    SeatPackageBinding,
    resolve_snapshot,
)

# The signature of ``hermes_orchestrator.runtime.resolve_prompt_file``:
# resolve a durable prompt asset by name, preferring the activated runtime
# artifact over the (possibly stale) source checkout. Imported lazily by
# callers to avoid a runtime->cells->seat_packages->runtime import cycle;
# accepted here as a plain callable so this module never has to import
# ``runtime`` itself.
PromptResolver = Callable[..., Path]

_PROMPT_FILES: dict[str, str] = {
    "implementer": "claude-lead.md",
    "merger": "codex-merger.md",
    # INFRA-260: the global portfolio orchestrator's durable default
    # prompt asset -- registered so a configured orchestrator
    # role_package with no explicit ``prompt_file`` (the version-2
    # topology shape ``role_topology.to_role_bindings`` produces for
    # ``config/roles.yaml``'s ``orchestrator`` template) still resolves
    # and binds, instead of refusing loudly for "no durable default".
    "orchestrator": "hermes-orchestrator.md",
}

# INFRA-393 S4: a role's durable default prompt is now keyed on its
# CURRENTLY configured runtime too -- consulted BEFORE the role-wide
# ``_PROMPT_FILES`` fallback above, which stays the codex-pinned merger
# default so a codex-configured project's resolution is byte-identical
# to before this table existed.
#
# INFRA-395 registers the Coordinator's claude-code prompt in the same
# table: the ``orchestrator`` entry in ``_PROMPT_FILES`` above stays
# ``hermes-orchestrator.md``, so a hermes-runtime Coordinator resolves
# byte-identically to before this entry existed. A configured
# ``prompt_file`` on the binding still wins over both, as it always has.
_RUNTIME_PROMPT_FILES: dict[tuple[str, str], str] = {
    ("merger", "claude-code"): "claude-merger.md",
    ("orchestrator", "claude-code"): "claude-coordinator.md",
    # Codex seats: the lead's delegation guidance names Codex's own
    # multi-agent tool; the Reviewer's seat contract is runtime-neutral.
    ("implementer", "codex-cli"): "codex-lead.md",
    ("merger", "codex-cli"): "claude-merger.md",
}


def _default_prompt_file(role: str, runtime: str) -> str | None:
    """The role's durable default prompt file for ``runtime``, or the
    role-wide default when no runtime-specific one is registered."""

    return _RUNTIME_PROMPT_FILES.get((role, runtime)) or _PROMPT_FILES.get(role)

Role = Literal["implementer", "merger", "orchestrator"]


def orchestrator_launch_pins(settings: Any) -> dict[str, Any]:
    """INFRA-395 (critique I1/I5): the launch pins a claude-code-runtime
    Coordinator generation freezes into its snapshot's hashed
    ``binding`` material -- ``{"profile": <exact alias>, "unattended":
    <bool>}`` read from the topology's ``orchestrator``-kind template.

    Frozen rather than read live for two reasons. A generation must
    relaunch (respawn, daemon restart, rollback rebuild) exactly as it
    was bound even after the topology moves on or is reverted to
    hermes -- so the CLAUDE_CONFIG_DIR alias and the
    ``--dangerously-skip-permissions`` opt-in cannot come from today's
    template. And because both ride the content hash, editing either
    is a visible ``binding_drift`` that only ``orchestrator-workspace
    adopt-binding`` applies, under a successor generation.

    Returns ``{}`` for every case that is not a claude-code
    orchestrator template (no topology, a legacy version-1
    ``roles.yaml``, a hermes template -- even one that happens to
    declare ``profile``), so a hermes Coordinator's snapshot, and its
    content hash, are byte for byte what they were before these fields
    existed.
    """

    topology = getattr(settings, "topology", None)
    if topology is None:
        return {}
    for assignment in topology.global_roles():
        if assignment.kind != "orchestrator":
            continue
        template = topology.templates.get(assignment.role)
        if template is None or template.runtime != "claude-code":
            return {}
        return {
            "profile": template.profile,
            "unattended": bool(template.unattended),
        }
    return {}

# INFRA-304 (Sol correction f522683d, packet 1): the operative review
# contract is a durable prompt ASSET, resolved through the very same
# ``prompt_resolver`` every role prompt already resolves through -- so it
# comes from the ACTIVATED runtime, never from the worker's own checkout.
# ``docs/review-contract.md`` stays the human-readable canonical source;
# this asset carries the same condensed operative content (sections 1, 2
# and 5) and is what actually ships inside a resolved role package.
REVIEW_CONTRACT_PROMPT_FILE = "review-contract.md"

#: The roles whose resolved instructions embed the review contract. The
#: orchestrator is deliberately excluded: it neither writes candidates nor
#: reviews them, so the contract is not part of its operative role text.
REVIEW_CONTRACT_ROLES: frozenset[str] = frozenset({"implementer", "merger"})

#: The first heading of :data:`REVIEW_CONTRACT_PROMPT_FILE`. Its presence
#: in already-resolved instruction text means the contract is ALREADY
#: carried (an operator who inlined it into a custom role prompt, or a
#: re-resolution of text that was itself built here), so it is never
#: embedded twice -- the resolved instructions, and therefore the package
#: content hash, stay a pure function of the two assets.
REVIEW_CONTRACT_MARKER = "# Review contract for changed operations"

#: The field labels the packaged contract's BRIEF SECTION carries
#: (INFRA-304, Sol correction 10ef7694). A managed child brief counts as
#: CONTRACTED only when it carries :data:`REVIEW_CONTRACT_MARKER` *and*
#: every one of these -- entry point, state change and side effects,
#: identity and revision checks, retry and recovery, refusal behavior,
#: and the only-applicable-cases rule. Detecting on the marker alone
#: would admit a brief that merely quotes the heading; detecting on the
#: labels alone would admit a lead's own paraphrase. Both together are
#: what the PreToolUse boundary admits without transforming.
REVIEW_CONTRACT_BRIEF_LABELS: tuple[str, ...] = (
    "**Entry point.**",
    "**State change and side effects.**",
    "**Identity and revision checks.**",
    "**Retry and recovery.**",
    "**Refusal behavior.**",
    "apply only the cases that exist for the operation",
)


def brief_contract_section(instructions: str) -> str | None:
    """The packaged review contract carried by resolved ``instructions``.

    INFRA-304 (Sol correction 10ef7694): the PreToolUse boundary appends
    exactly this text to an uncontracted child brief, and it is read from
    the seat's own adopted package snapshot -- never from a prompt file
    on whatever checkout the hook process happens to run in.
    ``None`` when the instructions carry no contract at all (a role
    outside :data:`REVIEW_CONTRACT_ROLES`, or a deployment whose package
    predates the asset), which is the one case the boundary is inert for.
    """

    index = instructions.find(REVIEW_CONTRACT_MARKER)
    if index < 0:
        return None
    section = instructions[index:].strip()
    return section or None


def brief_carries_review_contract(prompt: str) -> bool:
    """Whether a submitted child brief ALREADY carries the contract's
    brief section (INFRA-304, Sol correction 10ef7694).

    The boundary's admit-unchanged predicate: a brief the lead already
    composed from the adopted package -- or a corrected retry of one the
    boundary refused -- is dispatched byte for byte as submitted, with no
    transform, no second append and no delivery journal.

    Matching is whitespace-normalized on both sides. The packaged asset
    itself hard-wraps its prose (``apply\nonly the cases ...``), and a
    lead that re-wraps the section it was handed -- or pastes it at a
    different indent -- has still delivered the contract; detecting on
    raw substrings would refuse-and-retry such a brief forever.
    """

    normalized = " ".join(prompt.split())
    if " ".join(REVIEW_CONTRACT_MARKER.split()) not in normalized:
        return False
    return all(
        " ".join(label.split()) in normalized
        for label in REVIEW_CONTRACT_BRIEF_LABELS
    )


# INFRA-541: the checked-in, per-project review checklist both the
# Builder's pre-submission critic and the Reviewer must read --
# ``config/review-checklists/<project_key>.md``. Only a short POINTER to
# it is embedded here, never its content: the checklist is a live,
# editable file (the Reviewer appends a line when a correction reveals a
# new recurring class), so every reader must open the current file at
# review time rather than act on a frozen copy from whatever moment this
# seat last launched.
CHECKLIST_ROOT = "config/review-checklists"

#: The roles whose resolved instructions embed the checklist pointer:
#: the Builder's lead (whose pre-submission critique brief must include
#: it) and the Reviewer (who reads it before verdict and appends to it).
#: Mirrors :data:`REVIEW_CONTRACT_ROLES`.
CHECKLIST_POINTER_ROLES: frozenset[str] = frozenset({"implementer", "merger"})

#: Detects an already-embedded pointer so composition stays idempotent,
#: exactly like :data:`REVIEW_CONTRACT_MARKER` above.
CHECKLIST_POINTER_MARKER = "Project review checklist:"


# INFRA-554 (Token S2): a one-line, opt-in behavioral guidance line
# composed into the Builder/lead's launch text only -- never the
# Reviewer's -- when the project configures
# ``ProjectConfig.long_wait_child_guidance``. Mirrors the checklist
# pointer's composition shape (:data:`CHECKLIST_POINTER_ROLES`,
# :meth:`SeatPackageBinder._compose_checklist_pointer`) one level
# narrower: only the lead (``implementer``) acts on a long-wait result,
# so only the lead's package carries it.
LONG_WAIT_GUIDANCE_ROLES: frozenset[str] = frozenset({"implementer"})

#: Detects an already-embedded line so composition stays idempotent,
#: exactly like :data:`CHECKLIST_POINTER_MARKER` above.
LONG_WAIT_GUIDANCE_MARKER = (
    "Never keep a child open across a wait longer than about 5 minutes"
)

#: The exact composed line (issue-suggested wording).
LONG_WAIT_GUIDANCE_TEXT = (
    f"{LONG_WAIT_GUIDANCE_MARKER}: run long jobs (full suites, "
    "rehearsals, CI waits) in the background (Monitor or a background "
    "shell) and brief a fresh short child on the result."
)


# INFRA-581: the shared Reviewer contract's rules 2 (project end-to-end
# gate) and 4 (target documents) are data-driven, not hard-coded to any
# one project -- this "Project review gates" section renders whichever
# of ``ProjectConfig.review_e2e_check``/``review_target_documents`` a
# project has declared into the Reviewer's own launch text. Only the
# Reviewer (``merger``) acts on these; the Builder's pre-submission
# critique is out of scope for this section.
REVIEW_GATES_ROLES: frozenset[str] = frozenset({"merger"})

#: Detects an already-embedded section so composition stays idempotent,
#: exactly like :data:`CHECKLIST_POINTER_MARKER` above.
REVIEW_GATES_MARKER = "Project review gates:"


def _checklist_pointer_text(checklist_path: Path) -> str:
    """The one-line per-project checklist pointer (INFRA-541).

    The path is absolute: a seat for another repository (PR2) works in a
    checkout where the harness's repo-relative path does not exist.
    """

    return (
        f"{CHECKLIST_POINTER_MARKER} `{checklist_path}` -- "
        "read it before review/critique; the Reviewer appends one line "
        "there when a correction reveals a new recurring class."
    )


#: The fixed separator between a role prompt and the embedded contract.
#: Part of the deterministic resolution contract: two binders resolving
#: the same two assets always produce byte-identical instructions and
#: therefore the same content hash.
_REVIEW_CONTRACT_SEPARATOR = "---"


#: INFRA-579 S7: the refusal code a replacement's template resolution
#: failure carries (registered in ``refusals``).
TEMPLATE_UNRESOLVED = "template_unresolved"


class ReplacementTemplateRefused(RuntimeError):
    """A rotation replacement's role template does not resolve from the
    CURRENT configuration (INFRA-579 S7).

    Raised by :meth:`SeatPackageBinder.preview_replacement_snapshot` in
    place of the former "no package" answer: a replacement whose own
    template cannot resolve used to launch through the cell's CURRENT
    (incumbent) worker generation -- ``for_seat``'s bound snapshot --
    rather than the configured template. Refusing before anything is
    allocated makes the rotation attempt yield instead."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


class FrozenPackageNotStored(RuntimeError):
    """A staged takeover's frozen replacement package was named by
    ``content_hash`` but is not (yet) in ``role_package_snapshots``
    (INFRA-302 packet 5).

    Raised by :meth:`SeatPackageBinder.bind_seat` in place of its
    former ``None``-return for this exact case: binding a committed
    worker generation to a hash nothing ever materialized would
    silently attribute a package that was never proven launched, so a
    caller that must PROVE the binding before treating a takeover as
    complete (``ProjectCellService._finalize_transfer``) needs a loud,
    typed refusal here rather than an ordinary "attribution metadata
    only" ``None`` it could keep ignoring.
    """

# INFRA-215 restart reconciliation (operator audit 83f0d202): every seat
# that is currently ACTIVE was bound before this module's code was
# deployed, so it carries no role-package snapshot or seat-generation
# binding. ``SeatPackageBinder.adopt_active_seats`` back-fills exactly
# the bindings the normal provisioning/rotation call sites (``cells.py``,
# ``codex_merger.py``) would already have produced had they run under
# this code -- never anything a live seat did not already durably do.
_HARNESS_SKIP_REASON = "harness lane has no role package"

#: Journaled by :meth:`SeatPackageBinder.adopt_session_at_continuation`
#: (INFRA-304, Sol correction ce7bed08) -- the durable, deduplicated
#: record that one RUNNING implementer seat generation adopted a new
#: package at a supported safe continuation: what it was launched with,
#: what the live configuration desires, and what it is now actually
#: operating under.
SEAT_PACKAGE_ADOPTED_EVENT = "seat_package.continuation_adopted"

#: Journaled by :meth:`SeatPackageBinder.deliver_brief_contract`
#: (INFRA-304, Sol correction 10ef7694) -- the durable record that the
#: packaged review contract was actually DELIVERED into one managed child
#: brief at the PreToolUse boundary: the seat, its generation, the
#: package hash the section came from, and the packet the transformed
#: brief was dispatched for. Written in the SAME transaction as the
#: continuation adoption AND (Sol correction 6fd70b63) as the packet's
#: own ``planned`` -> ``reserved`` reservation, so it can never claim a
#: delivery for a packet that was not reserved, nor a reservation
#: survive a delivery that failed.
SEAT_PACKAGE_BRIEF_CONTRACT_EVENT = "seat_package.brief_contract_delivered"


@dataclass(frozen=True, slots=True)
class BriefContractDelivery:
    """The outcome of the PreToolUse contract boundary for ONE marked
    child brief (INFRA-304, Sol correction 10ef7694).

    Returned only when a live implementer seat was resolved AND its
    now-operative package actually carries the contract -- the two facts
    that make the submitted brief's missing section a refusable defect
    rather than a no-op. ``delivered`` is ``True`` only when the
    transformed prompt was computed and journaled inside the caller's
    own transaction; a ``False`` here is the boundary telling its caller
    that the brief is uncontracted and the transform was unavailable,
    which is the typed refusal's whole justification.

    INFRA-304 (Sol correction 6fd70b63): ``prompt`` is the PREPARED
    transform -- the exact brief the child is to receive, computed
    inside the reservation's own transaction and emitted by the caller
    only once that transaction has COMMITTED. It is ``None`` whenever
    nothing was prepared (``delivered`` is ``False``).
    """

    seat_id: str
    generation: int
    package_hash: str
    packet_id: str
    delivered: bool
    prompt: str | None = None


@dataclass(frozen=True, slots=True)
class AdoptionReport:
    """What :meth:`SeatPackageBinder.adopt_active_seats` did on one pass.

    ``adopted`` is every ``(seat_id, generation, role, content_hash)``
    this pass newly bound. ``already_bound`` counts every live seat
    generation (implementer or merger) that already carried a
    ``seat_package_bindings`` row -- a second pass over an unchanged
    live set adopts nothing and reports every row here instead, which
    is the idempotence the design doc requires. ``skipped`` is every
    ``(seat_id, generation, reason)`` this pass deliberately left
    unbound: a harness-lane cell (no role package exists for that
    lane) or a ``bind_seat`` call that itself returned ``None`` (an
    unreadable prompt file, a broken role-binding config, ...) --
    attribution is provenance metadata, never provisioning authority,
    so neither case raises. A :class:`~hermes_orchestrator.role_packages.
    RolePackageConflict` is the one exception: it is never caught here
    and propagates to the caller exactly as it does from ``bind_seat``
    itself.
    """

    adopted: tuple[tuple[str, int, str, str], ...]
    already_bound: int
    skipped: tuple[tuple[str, int, str], ...]


@dataclass(frozen=True, slots=True)
class SeatPackageAdoption:
    """What one seat generation WANTS versus what it actually CARRIES.

    INFRA-304 (Sol correction f522683d, packet 1): both halves are read
    from fields that already exist -- ``desired_content_hash`` is what
    :meth:`SeatPackageBinder.preview_snapshot` resolves from the live
    configuration and prompt assets RIGHT NOW (exactly what a
    replacement or a fresh provision would bind), and
    ``delivered_content_hash`` is the immutable
    ``seat_package_bindings`` row this generation is actually running
    under. Nothing here writes, wakes, or restarts anything: an ACTIVE
    generation whose two hashes differ keeps running its own frozen
    package until its next ordinary replacement/resume binds a new
    generation, which is the only bounded transition the design doc
    permits.

    ``delivered_content_hash`` is ``None`` for a genuinely unbound seat
    (a legacy/unmanaged generation), and ``desired_content_hash`` is
    ``None`` when the role has no durable prompt file at all -- the
    same "no package" answer :meth:`preview_snapshot` gives.

    INFRA-304 (Sol correction ce7bed08): ``delivered_content_hash`` is
    now the generation's OPERATIVE package
    (:meth:`~hermes_orchestrator.role_packages.RolePackageStore.
    operative`) -- the newest package it adopted at a supported safe
    continuation, falling back to its launch binding when it has adopted
    none. ``launch_content_hash`` keeps naming the immutable
    ``seat_package_bindings`` row it was STARTED with, so the two halves
    of a continuation adoption stay separately readable and neither is
    ever overstated: before any adoption the two are identical, which is
    byte-for-byte the pre-correction report.
    """

    seat_id: str
    generation: int
    role: str
    desired_content_hash: str | None
    delivered_content_hash: str | None
    launch_content_hash: str | None = None

    @property
    def adopted(self) -> bool:
        """True only when this generation already carries the package the
        current configuration would resolve for it."""

        return (
            self.desired_content_hash is not None
            and self.desired_content_hash == self.delivered_content_hash
        )


#: The ONE live-lead-seat predicate, shared byte-for-byte between the
#: standalone read (:meth:`SeatPackageBinder._live_lead_seat`) and the
#: transaction-scoped one (:meth:`SeatPackageBinder._live_lead_seat_in`),
#: so a continuation adoption and an in-reservation delivery can never
#: resolve different seats for the same session.
_LIVE_LEAD_SEAT_SQL = (
    "SELECT project_cells.cell_id AS cell_id, "
    "project_cells.project_key AS project_key, "
    "project_cells.lane_role AS lane_role, "
    "worker_bindings.generation AS generation "
    "FROM project_cells "
    "JOIN worker_bindings "
    "ON worker_bindings.cell_id = project_cells.cell_id "
    "AND worker_bindings.state = 'active' "
    "WHERE project_cells.session_id = ? "
    "AND project_cells.state = 'active' "
    "ORDER BY project_cells.updated_at DESC, project_cells.rowid DESC "
    "LIMIT 1"
)


def _live_lead_seat_with(
    executor: Any, session_id: str
) -> tuple[str, str, int] | None:
    """``(cell_id, project_key, generation)`` for ``session_id``, read
    through whichever executor the caller holds -- a :class:`~
    hermes_orchestrator.db.Database` for a standalone read, or an open
    :class:`sqlite3.Connection` for a read that must see the caller's own
    uncommitted transaction."""

    row = executor.execute(_LIVE_LEAD_SEAT_SQL, (session_id,)).fetchone()
    if row is None or str(row["lane_role"]) != "development":
        return None
    return (
        str(row["cell_id"]),
        str(row["project_key"]),
        int(row["generation"]),
    )


class SeatPackageBinder:
    """Resolve and bind one seat's role-package snapshot.

    ``prompt_resolver`` is the existing ``resolve_prompt_file(name, *,
    repo_root, state_dir)`` (see ``hermes_orchestrator.runtime``) -- passed
    in rather than imported, so the durable runtime copy of a prompt wins
    exactly as it does for the daemon's own lead/harness launch, without
    this module importing ``runtime`` (which imports ``cells``, which would
    otherwise cycle back through any hook site that imports this module).
    """

    def __init__(
        self,
        store: RolePackageStore,
        *,
        settings: Settings,
        prompt_resolver: PromptResolver,
    ) -> None:
        self._store = store
        self._settings = settings
        self._prompt_resolver = prompt_resolver

    def _review_contract_text(self, seat_id: str, generation: int) -> str | None:
        """The packaged operative review contract, or ``None``.

        INFRA-304: resolved through the SAME ``prompt_resolver`` the role
        prompt itself is resolved through, so it always comes from the
        activated runtime artifact rather than whatever checkout a worker
        happens to sit in. A missing/unreadable asset is reported loudly
        on stderr and answered with ``None`` rather than raising:
        instruction composition must never become the reason a seat fails
        to come up (the same discipline :meth:`bind_seat` documents for
        every other resolution failure), and a deployment that never
        shipped the asset simply resolves the role prompt alone -- byte
        for byte what it resolved before this asset existed. Only
        ``OSError`` is treated this way; anything else propagates.
        """

        try:
            path = self._prompt_resolver(
                REVIEW_CONTRACT_PROMPT_FILE,
                repo_root=self._settings.repo_root,
                state_dir=self._settings.state_dir,
            )
            return path.read_text(encoding="utf-8")
        except OSError as error:
            print(
                f"seat-package resolution for seat {seat_id!r} generation "
                f"{generation}: the packaged review contract "
                f"{REVIEW_CONTRACT_PROMPT_FILE!r} could not be read "
                f"({type(error).__name__}: {error}); resolving the role "
                "prompt alone",
                file=sys.stderr,
            )
            return None

    def _compose_instructions(
        self, instructions: str, role: Role, seat_id: str, generation: int
    ) -> str:
        """``instructions`` with the operative review contract appended.

        INFRA-304: this is where the one canonical contract becomes part
        of the role package itself, for the two roles that act on it
        (:data:`REVIEW_CONTRACT_ROLES`) -- the Implementer's lead prompt
        and the Merger's prompt alike -- so BOTH resolved role
        instructions carry it and every downstream consumer (the
        materialized launch document a classic seat's
        ``--append-system-prompt-file`` reads, the Merger's contract
        turn) gets it with no extra delivery path.

        Deterministic and idempotent: a role outside
        :data:`REVIEW_CONTRACT_ROLES`, text that already carries
        :data:`REVIEW_CONTRACT_MARKER`, and an unresolvable asset all
        return ``instructions`` unchanged.
        """

        if role not in REVIEW_CONTRACT_ROLES:
            return instructions
        if REVIEW_CONTRACT_MARKER in instructions:
            return instructions
        contract = self._review_contract_text(seat_id, generation)
        if contract is None or not contract.strip():
            return instructions
        return (
            f"{instructions.rstrip(chr(10))}\n\n"
            f"{_REVIEW_CONTRACT_SEPARATOR}\n\n"
            f"{contract.strip()}\n"
        )

    def _compose_checklist_pointer(
        self, instructions: str, role: Role, project_key: str
    ) -> str:
        """``instructions`` with the per-project checklist pointer
        appended (INFRA-541).

        Deterministic and idempotent, mirroring
        :meth:`_compose_instructions`: a role outside
        :data:`CHECKLIST_POINTER_ROLES`, text that already carries
        :data:`CHECKLIST_POINTER_MARKER`, and a project with no checklist
        file yet all return ``instructions`` unchanged -- a missing
        checklist is never a resolution failure, and never renders as an
        empty section.
        """

        if role not in CHECKLIST_POINTER_ROLES:
            return instructions
        if CHECKLIST_POINTER_MARKER in instructions:
            return instructions
        checklist_path = (
            self._settings.repo_root / CHECKLIST_ROOT / f"{project_key}.md"
        )
        if not checklist_path.is_file():
            return instructions
        pointer = _checklist_pointer_text(checklist_path.resolve())
        return f"{instructions.rstrip(chr(10))}\n\n{pointer}\n"

    def _compose_long_wait_guidance(
        self, instructions: str, role: Role, project_key: str
    ) -> str:
        """``instructions`` with the long-wait child guidance line
        appended (INFRA-554), when the project has opted in.

        Deterministic and idempotent, mirroring
        :meth:`_compose_checklist_pointer`: a role outside
        :data:`LONG_WAIT_GUIDANCE_ROLES` (only the Builder/lead acts on a
        long-wait result, never the Reviewer), text that already carries
        :data:`LONG_WAIT_GUIDANCE_MARKER`, and a project that has not
        set ``ProjectConfig.long_wait_child_guidance`` all return
        ``instructions`` unchanged -- with the flag off, every project's
        launch text (and its package content hash) is byte-for-byte the
        pre-INFRA-554 resolution.
        """

        if role not in LONG_WAIT_GUIDANCE_ROLES:
            return instructions
        if LONG_WAIT_GUIDANCE_MARKER in instructions:
            return instructions
        project = self._settings.projects.get(project_key)
        if project is None or not project.long_wait_child_guidance:
            return instructions
        return f"{instructions.rstrip(chr(10))}\n\n{LONG_WAIT_GUIDANCE_TEXT}\n"

    def _compose_review_gates(
        self, instructions: str, role: Role, project_key: str
    ) -> str:
        """``instructions`` with the per-project "Project review gates"
        section appended (INFRA-581), naming this project's declared
        end-to-end check and target documents so the shared Reviewer
        contract's rules 2 and 4 are data-driven rather than hard-coded
        to one project.

        Mirrors :meth:`_compose_checklist_pointer`: a role outside
        :data:`REVIEW_GATES_ROLES` (only the Reviewer acts on these),
        text that already carries :data:`REVIEW_GATES_MARKER`, and a
        project that declares neither field all return ``instructions``
        unchanged -- a project with nothing declared composes nothing,
        and every existing project's launch text (and package content
        hash) stays byte-for-byte the pre-INFRA-581 resolution.
        """

        if role not in REVIEW_GATES_ROLES:
            return instructions
        if REVIEW_GATES_MARKER in instructions:
            return instructions
        project = self._settings.projects.get(project_key)
        if project is None:
            return instructions
        lines: list[str] = []
        if project.review_e2e_check:
            lines.append(
                f"- End-to-end check: {project.review_e2e_check}. A "
                "candidate may not lower this check's passing count; "
                "its evidence must state the exact count."
            )
        if project.review_target_documents:
            documents = ", ".join(project.review_target_documents)
            lines.append(
                f"- Target documents: {documents}. Check the "
                "candidate's behaviour against these, not only against "
                "the issue text."
            )
        if not lines:
            return instructions
        section = "\n".join([REVIEW_GATES_MARKER, *lines])
        return f"{instructions.rstrip(chr(10))}\n\n{section}\n"

    def _compose_operator_memory(
        self, instructions: str, role: Role, project_key: str
    ) -> str:
        """``instructions`` with the operator's standing memory appended
        (INFRA-618 slice 1, INFRA-630).

        Composed LAST, after the review contract and the per-project
        lines, so it also rides :func:`brief_contract_section` -- the
        text the PreToolUse gate delivers into a managed child brief.
        Mirrors :meth:`_compose_checklist_pointer`: text that already
        carries :data:`~hermes_orchestrator.operator_memory.MEMORY_HEADER`
        and a role with no memory file (or an empty/unreadable one) are
        returned unchanged, so a deployment with no memory resolves
        byte-for-byte the pre-INFRA-618 package and content hash.
        """

        if MEMORY_HEADER in instructions:
            return instructions
        block = memory_block(self._settings.repo_root, role, project_key)
        if block is None:
            return instructions
        return f"{instructions.rstrip(chr(10))}\n\n{block}\n"

    def _profile_reader(self) -> Database | None:
        """The database profile selection reads, or ``None`` when this
        binder cannot resolve profiles (a duck-typed roles resolver or a
        store without a database): resolution is then exactly the
        pre-profile one."""

        if not isinstance(self._settings.roles, RoleBindingsConfig):
            return None
        database = getattr(self._store, "database", None)
        return database if isinstance(database, Database) else None

    def _selection(
        self, reader: Any, project_key: str, role: Role
    ) -> ProfileSelection | None:
        """INFRA-513: the instance profile revision a NEW generation of
        ``(project_key, role)`` resolves through (``instance_profiles.
        select_profile``, a pure read), checked with the same
        :class:`RevisionCheck` retry applies (this runtime's roles,
        projects and ``config/model-tiers.yaml``)."""

        if reader is None:
            return None
        return select_profile(
            reader,
            project_key,
            role,
            check=RevisionCheck.from_settings(self._settings),
        )

    def _launch_selection(
        self, reader: Any, seat_id: str, generation: int
    ) -> ProfileSelection | None:
        """INFRA-513: the revision an EXISTING generation was launched
        on, read from its own launch package. A running generation keeps
        its recorded revision; only a new generation adopts a new one."""

        if reader is None:
            return None
        row = reader.execute(
            "SELECT role_package_snapshots.canonical_json FROM "
            "seat_package_bindings JOIN role_package_snapshots ON "
            "role_package_snapshots.content_hash = "
            "seat_package_bindings.content_hash "
            "WHERE seat_package_bindings.seat_id = ? "
            "AND seat_package_bindings.generation = ?",
            (seat_id, generation),
        ).fetchone()
        if row is None:
            return None
        try:
            binding = json.loads(str(row[0])).get("binding") or {}
        except (ValueError, AttributeError):
            return None
        revision_id = binding.get(PACKAGE_REVISION_KEY)
        if not isinstance(revision_id, str):
            return None
        overlay = load_overlay(reader, revision_id)
        if overlay is None:
            return None
        return ProfileSelection("launch", 0, revision_id, overlay)

    def _resolve_snapshot(
        self,
        project_key: str,
        role: Role,
        seat_id: str,
        generation: int,
        *,
        selection: ProfileSelection | None = None,
    ) -> RolePackageSnapshot | None:
        """The snapshot ``bind_seat`` would bind RIGHT NOW for
        ``(project_key, role)`` -- a pure read of the configured role
        binding, its prompt file, and (INFRA-304, for the implementer
        and merger roles) the packaged review contract embedded into the
        resolved instructions, plus (INFRA-541, same two roles) the
        per-project review-checklist pointer, (INFRA-554, the
        implementer role only, opt-in) the long-wait child guidance
        line, and (INFRA-581, the merger role only) the per-project
        "Project review gates" section naming this project's declared
        end-to-end check and target documents, and (INFRA-618, every
        role) the operator memory block, last; nothing stored or bound.

        INFRA-513: ``selection`` names the instance profile revision to
        resolve through; its id rides ``binding.profile_revision`` (and so
        the content hash). With no selection, or one that returned its
        scope to the base configuration, no key is added and the hash is
        byte-identical to the pre-profile resolution."""

        overlay = None if selection is None else selection.overlay
        revision_id = None if selection is None else selection.revision_id
        binding = (
            self._settings.roles.resolve(project_key, role)
            if overlay is None
            else self._settings.roles.resolve(project_key, role, profile=overlay)
        )
        prompt_name = binding.prompt_file or _default_prompt_file(
            role, binding.runtime
        )
        if prompt_name is None:
            print(
                f"seat-package binding for seat {seat_id!r} generation "
                f"{generation} (role {role!r}) did not complete: role "
                f"{role!r} has no durable default prompt file; "
                "configure roles.<role>.prompt_file (or the project "
                "override) before provisioning this seat",
                file=sys.stderr,
            )
            return None
        prompt_path = self._prompt_resolver(
            prompt_name,
            repo_root=self._settings.repo_root,
            state_dir=self._settings.state_dir,
        )
        instructions = self._compose_instructions(
            prompt_path.read_text(encoding="utf-8"), role, seat_id, generation
        )
        instructions = self._compose_checklist_pointer(
            instructions, role, project_key
        )
        instructions = self._compose_long_wait_guidance(
            instructions, role, project_key
        )
        instructions = self._compose_review_gates(
            instructions, role, project_key
        )
        instructions = self._compose_operator_memory(
            instructions, role, project_key
        )
        if binding.goal is not None:
            goal = binding.goal
        elif role == "merger":
            goal = MERGER_GOAL
        else:
            goal = ""
        source = RolePackageSource(
            package_id=binding.role_package,
            role=role,
            instructions=instructions,
            required_skills=binding.required_skills,
            optional_skills=binding.optional_skills,
            goal=goal,
            policy=self._settings.policy.throughput.model_dump(),
            # INFRA-215 Slice A: the configured provider is a real role
            # input that rides the immutable hash and the composed launch.
            provider=binding.provider,
            binding={
                "runtime": binding.runtime,
                "model": binding.model,
                "capabilities": list(binding.capabilities),
                "max_slices": binding.max_slices,
                # INFRA-395: a claude-code Coordinator's launch pins
                # ride the hash; empty for everything else.
                **(
                    orchestrator_launch_pins(self._settings)
                    if role == "orchestrator"
                    and binding.runtime == "claude-code"
                    else {}
                ),
                **(
                    {PACKAGE_REVISION_KEY: revision_id}
                    if revision_id is not None
                    else {}
                ),
            },
        )
        return resolve_snapshot(source)

    def preview_snapshot(
        self, project_key: str, role: Role
    ) -> RolePackageSnapshot | None:
        """INFRA-295: the exact package snapshot a NEW seat generation
        for ``(project_key, role)`` would be bound to by :meth:`bind_seat`
        -- computed from the current configuration with no store or
        bind write, so a rotation preflight can compose the replacement
        launch command against the replacement's package, never the
        incumbent's. ``None`` only when the role has no prompt file at
        all; every other resolution failure (an unreadable prompt file,
        a broken role binding) PROPAGATES -- unlike :meth:`bind_seat`,
        which swallows them so provisioning never fails on attribution
        metadata. The runtime's replacement-package preview mirrors
        ``bind_seat`` by mapping such a failure to "no package" (the
        legacy prompt the launch would then use), so preflight and
        launch resolve the same thing."""

        return self._resolve_snapshot(
            project_key,
            role,
            "<preview>",
            0,
            selection=self._selection(self._profile_reader(), project_key, role),
        )

    def preview_replacement_snapshot(
        self, project_key: str, role: Role
    ) -> RolePackageSnapshot | None:
        """:meth:`preview_snapshot` for a rotation REPLACEMENT (INFRA-579
        S7): the package the replacement's new generation is frozen to
        and later bound to, resolved from the current
        ``settings.roles.resolve`` answer (plus the live instance-profile
        overlay). ``None`` still means "the role has no prompt file at
        all"; a resolution failure raises :class:`ReplacementTemplateRefused`
        (``template_unresolved``) instead of degrading to the incumbent's
        bound snapshot. Only the template's own failure shapes map there:
        an unresolvable or unreadable prompt (``OSError``), a refused
        binding/profile/package or undecodable prompt (``ValueError``,
        which covers ``ProfileRefused``, ``RolePackageConflict`` and
        pydantic validation), and a missing configuration key
        (``LookupError``). Anything else -- a ``sqlite3.Error`` from the
        profile read, a transient runtime fault -- propagates unchanged."""

        try:
            return self.preview_snapshot(project_key, role)
        except (OSError, ValueError, LookupError) as error:
            raise ReplacementTemplateRefused(
                TEMPLATE_UNRESOLVED,
                f"the {role!r} template for project {project_key!r} does not "
                f"resolve from the current configuration "
                f"({type(error).__name__}: {error}); the replacement was not "
                "launched on the incumbent's bound package instead",
            ) from error

    def adoption_state(
        self,
        project_key: str,
        role: Role,
        seat_id: str,
        generation: int,
        *,
        next_generation: bool = False,
    ) -> SeatPackageAdoption:
        """The desired-versus-delivered package identity for one seat
        generation (INFRA-304, Sol correction f522683d, packet 1).

        A pure read of two EXISTING durable facts -- what
        :meth:`preview_snapshot` resolves from the live configuration
        (desired) and the ``seat_package_bindings`` row this generation
        actually carries (delivered). It never binds, stores, wakes,
        restarts, or otherwise touches the seat: an active implementer
        seat whose two hashes differ simply keeps running its own frozen
        package until the next ordinary replacement/resume binds a new
        generation, which is the one bounded transition the design doc
        permits for adopting a new package. Callers use it to REPORT the
        difference, never to force one.

        A resolution failure for the desired side (an unreadable prompt
        file, a broken role binding) is answered with a ``None`` desired
        hash rather than raised, mirroring :meth:`bind_seat`'s "never the
        reason a seat fails" contract -- a report must never be the thing
        that breaks a live seat.

        INFRA-513: the desired side resolves through the instance profile
        revision this generation was LAUNCHED on, never a newer one: a
        profile apply changes the next generation, not a running one.

        INFRA-516: ``next_generation`` asks instead what a NEW generation
        would be bound to -- the selection :meth:`preview_snapshot` and
        :meth:`bind_seat` use (the orchestrator scope's current rollout).
        ``orchestrator-workspace adopt-binding`` and the daemon's
        orchestrator replacement tick ask this: adopting IS the new
        generation.
        """

        reader = self._profile_reader()
        try:
            desired = self._resolve_snapshot(
                project_key,
                role,
                seat_id,
                generation,
                selection=(
                    self._selection(reader, project_key, role)
                    if next_generation
                    else self._launch_selection(reader, seat_id, generation)
                ),
            )
        except Exception as error:  # a report must never break a live seat
            print(
                f"seat-package adoption state for seat {seat_id!r} generation "
                f"{generation} (role {role!r}) could not resolve the desired "
                f"package: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            desired = None
        return self._adoption_report(
            seat_id, generation, role, None if desired is None else desired.content_hash
        )

    def _adoption_report(
        self,
        seat_id: str,
        generation: int,
        role: Role,
        desired_hash: str | None,
    ) -> SeatPackageAdoption:
        """The desired/operative/launch triple for one seat generation,
        read from the store with no writes of any kind."""

        launch = self._store.bound(seat_id, generation)
        operative = self._store.operative(seat_id, generation)
        return SeatPackageAdoption(
            seat_id=seat_id,
            generation=generation,
            role=role,
            desired_content_hash=desired_hash,
            delivered_content_hash=(
                None if operative is None else operative.content_hash
            ),
            launch_content_hash=None if launch is None else launch.content_hash,
        )

    def adopt_at_continuation(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        role: Role,
        seat_id: str,
        generation: int,
    ) -> SeatPackageAdoption:
        """Adopt the currently resolved package for one RUNNING seat
        generation, at a supported safe continuation (INFRA-304, Sol
        correction ce7bed08).

        This is the write half of :meth:`adoption_state`, and the ONLY
        thing it writes is an append: the newly resolved snapshot is
        stored write-once and appended to the generation's continuation
        lineage (:func:`~hermes_orchestrator.role_packages.
        continuation_seat_id`) on the CALLER's own transaction. The
        generation's immutable launch binding is never rewritten, no
        process is restarted, no thread is woken, and nothing about the
        live ``project_cells``/``worker_bindings``/``reviewer_channels``
        rows is touched -- the running worker keeps its active work and
        simply resolves the adopted package from its next instruction
        materialization onward.

        Idempotent: a continuation that re-resolves the package already
        operative appends nothing and reports ``adopted`` exactly as
        before.

        Resolution failure is attribution-shaped, exactly as in
        :meth:`bind_seat`: an unreadable prompt asset or a broken role
        binding is logged to stderr and answered with a ``None``
        ``desired_content_hash`` and no write, never an exception -- a
        continuation must never be the reason a running seat's next turn
        fails. :class:`~hermes_orchestrator.role_packages.
        RolePackageConflict` cannot arise here (the lineage row this
        appends is always a fresh generation nothing else writes) and is
        deliberately not caught, so it would still surface loudly.
        """

        try:
            # INFRA-513: a continuation keeps the generation's launched
            # profile revision (read on the caller's own connection).
            desired = self._resolve_snapshot(
                project_key,
                role,
                seat_id,
                generation,
                selection=self._launch_selection(
                    connection if self._profile_reader() is not None else None,
                    seat_id,
                    generation,
                ),
            )
        except RolePackageConflict:
            raise
        except Exception as error:  # a continuation must never break a seat
            print(
                f"seat-package continuation adoption for seat {seat_id!r} "
                f"generation {generation} (role {role!r}) did not complete: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            desired = None
        if desired is not None:
            self._store.adopt_continuation_in(
                connection, seat_id, generation, desired
            )
        return self._adoption_report(
            seat_id,
            generation,
            role,
            None if desired is None else desired.content_hash,
        )

    def _live_lead_seat(
        self, database: Database, session_id: str
    ) -> tuple[str, str, int] | None:
        """``(cell_id, project_key, generation)`` of the ACTIVE
        development-lane seat the Claude session ``session_id`` is bound
        to, or ``None``.

        Exactly the binding predicate every other lead hook uses -- the
        newest ``project_cells`` row with ``state = 'active'`` for this
        session, joined to its ``worker_bindings`` row with
        ``state = 'active'``. An unbound session, a retired generation,
        or a harness-lane cell answers ``None``: no row exists that a
        continuation could truthfully adopt (or deliver) for, so both
        callers stay completely inert for it.
        """

        return _live_lead_seat_with(database, session_id)

    def _live_lead_seat_in(
        self, connection: sqlite3.Connection, session_id: str
    ) -> tuple[str, str, int] | None:
        """:meth:`_live_lead_seat`, read on the CALLER's own connection
        (INFRA-304, Sol correction 6fd70b63) -- byte-identical predicate,
        proven inside the transaction that is reserving the packet."""

        return _live_lead_seat_with(connection, session_id)

    def deliver_brief_contract(
        self,
        database: Database,
        session_id: str,
        *,
        packet_id: str,
        connection: sqlite3.Connection,
        transform: Callable[[str], str | None] | None,
    ) -> BriefContractDelivery | None:
        """Deliver the packaged review contract INTO one managed child
        brief at the PreToolUse boundary (INFRA-304, Sol correction
        10ef7694).

        This is the write half of the boundary that makes an adoption
        reach the brief the child actually receives. Appending a package
        after the lead has already composed its ``tool_input`` changes
        nothing about that payload, so the delivery has to happen HERE,
        at the one boundary that can still rewrite it: ``transform`` is
        the caller's own rewrite, handed the exact contract section this
        seat's operative package carries, and it returns the prompt the
        child is to receive.

        INFRA-304 (Sol correction 6fd70b63): this runs on the CALLER's
        ``connection``, inside a transaction the caller already holds --
        it never opens or commits one itself. The one caller that
        matters is the packet ledger's own reservation
        (``PacketAdmission.admit(prepare_brief=...)`` composing this
        into ``SubagentPackets.reserve``'s ``after`` hook), so the
        continuation adoption, the computed transform and the
        :data:`SEAT_PACKAGE_BRIEF_CONTRACT_EVENT` journal entry commit
        with the ``planned`` -> ``reserved`` CAS itself: an exception
        raised anywhere here rolls the RESERVATION back too, leaving the
        packet ``planned``, unbound and retryable, rather than stranding
        a reserved packet for a child that never launched. Nothing is
        emitted from inside the transaction -- the prepared
        :attr:`BriefContractDelivery.prompt` is the caller's to emit
        once the commit has happened.

        Answers ``None`` -- the boundary is inert -- for a session bound
        to no live development seat, and for a seat whose operative
        package carries no contract at all (a role outside
        :data:`REVIEW_CONTRACT_ROLES`, or a deployment that never
        shipped the asset). ``transform=None`` means the caller CANNOT
        rewrite the submitted input: the contract section is resolved
        and reported (``delivered=False``) so the caller can refuse the
        uncontracted brief with a typed reason, and nothing at all is
        journaled. A ``transform`` that returns ``None`` found nothing to
        add (INFRA-618: the brief already carries every part of the
        section), which is inert too: ``None``, nothing journaled.
        """

        seat = self._live_lead_seat_in(connection, session_id)
        if seat is None:
            return None
        cell_id, project_key, generation = seat
        report = self.adopt_at_continuation(
            connection, project_key, "implementer", cell_id, generation
        )
        operative = self._store.operative_in(connection, cell_id, generation)
        if operative is None:
            return None
        snapshot = self._store.snapshot_in(connection, operative.content_hash)
        if snapshot is None:
            return None
        try:
            payload = json.loads(snapshot.canonical_json)
        except ValueError:
            payload = {}
        instructions = (
            str(payload.get("instructions") or "")
            if isinstance(payload, dict)
            else ""
        )
        section = brief_contract_section(instructions)
        if section is None:
            return None
        if transform is None:
            return BriefContractDelivery(
                seat_id=cell_id,
                generation=generation,
                package_hash=operative.content_hash,
                packet_id=packet_id,
                delivered=False,
            )
        prompt = transform(section)
        if prompt is None:
            # INFRA-618: the transform found nothing missing (the brief
            # already carries the contract and the memory block): the
            # brief is admitted as submitted, and nothing is journaled.
            return None
        EventStore(database).append(
            connection,
            EventInput(
                event_type=SEAT_PACKAGE_BRIEF_CONTRACT_EVENT,
                aggregate_type="project_cell",
                aggregate_id=cell_id,
                actor="seat_packages",
                payload={
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "generation": generation,
                    "packet_id": packet_id,
                    "package_hash": operative.content_hash,
                    "launch_package_hash": report.launch_content_hash,
                },
            ),
        )
        return BriefContractDelivery(
            seat_id=cell_id,
            generation=generation,
            package_hash=operative.content_hash,
            packet_id=packet_id,
            delivered=True,
            prompt=prompt,
        )

    def adopt_session_at_continuation(
        self, database: Database, session_id: str
    ) -> SeatPackageAdoption | None:
        """Adopt the resolved implementer package for the ACTIVE seat the
        Claude session ``session_id`` is bound to (INFRA-304, Sol
        correction ce7bed08).

        The safe-continuation entry point the lead's own hook boundary
        calls: it resolves the caller's live seat through exactly the
        binding predicate every other lead hook uses -- the newest
        ``project_cells`` row with ``state = 'active'`` for this session,
        joined to its ``worker_bindings`` row with ``state = 'active'``
        -- and adopts at that exact ``(cell_id, generation)`` pair. An
        unbound session, a retired generation, or a harness-lane cell is
        completely inert and answers ``None``: no row exists that this
        could truthfully adopt for.

        The append and its journal entry
        (:data:`SEAT_PACKAGE_ADOPTED_EVENT`, carrying the launch, desired
        and now-operative package hashes) commit in ONE transaction, so
        the durable record of desired-versus-delivered identity can never
        disagree with the binding it describes. The entry is written only
        when the operative package actually CHANGED, so a continuation
        that adopts nothing journals nothing and a replay is silent.
        """

        seat = self._live_lead_seat(database, session_id)
        if seat is None:
            return None
        cell_id, project_key, generation = seat
        with database.transaction() as connection:
            before = self._store.operative_in(connection, cell_id, generation)
            report = self.adopt_at_continuation(
                connection, project_key, "implementer", cell_id, generation
            )
            changed = report.delivered_content_hash is not None and (
                before is None
                or before.content_hash != report.delivered_content_hash
            )
            if changed:
                EventStore(database).append(
                    connection,
                    EventInput(
                        event_type=SEAT_PACKAGE_ADOPTED_EVENT,
                        aggregate_type="project_cell",
                        aggregate_id=cell_id,
                        actor="seat_packages",
                        payload={
                            "project_key": project_key,
                            "cell_id": cell_id,
                            "session_id": session_id,
                            "generation": generation,
                            "role": "implementer",
                            "launch_package_hash": report.launch_content_hash,
                            "desired_package_hash": report.desired_content_hash,
                            "delivered_package_hash": (
                                report.delivered_content_hash
                            ),
                        },
                    ),
                )
        return report

    def frozen_is_stored(self, content_hash: str) -> bool:
        """True when the snapshot ``content_hash`` names is durably stored
        (INFRA-302): the transfer proves this BEFORE any write, so a
        visible takeover can never retire the incumbent with a frozen
        package that could not be bound."""

        return self._store.snapshot(content_hash) is not None

    def bind_seat(
        self,
        seat_id: str,
        generation: int,
        project_key: str,
        role: Role,
        *,
        content_hash: str | None = None,
        profile: bool = True,
    ) -> SeatPackageBinding | None:
        """Bind ``seat_id``'s ``generation`` to its resolved package snapshot.

        INFRA-513: a new generation resolves through its instance profile
        selection (``profile=False`` -- used only by the back-fill of an
        already-running generation -- resolves without one), inside one
        transaction with the binding; see :meth:`_bind_selected_in`.

        ``content_hash`` (INFRA-302 visible takeover, Merger correction
        9c9f9386 packet 7) names the replacement package the staged
        takeover FROZE at preflight and actually launched: when given,
        the already-stored snapshot with that hash is bound directly
        instead of re-resolving live configuration at commit time, so
        the committed binding can never name a package other than the
        one running. A hash that is not stored raises
        :class:`FrozenPackageNotStored` (INFRA-302 packet 5, replacing
        the prior silent ``None``): the whole point of this branch is
        proving the exact launched package can be bound BEFORE a
        transfer is treated as complete, so a caller like
        ``ProjectCellService._finalize_transfer`` must be able to
        catch this and refuse the transfer rather than silently
        finishing it with no seat package bound -- never a live
        re-resolution.

        Builds a :class:`~hermes_orchestrator.role_packages.RolePackageSource`
        from the role binding ``settings.roles.resolve(project_key, role)``
        resolves to -- every field of the source is now a real, configurable
        role input rather than metadata-only (operator item 4):

        ``package_id`` is the binding's ``role_package``; ``instructions``
        is the full text of the role's configured prompt file, read through
        ``prompt_resolver`` so a missing/stale source-checkout copy never
        silently wins over an activated runtime artifact. The prompt file
        is ``binding.prompt_file`` when configured, else the durable
        default for this role's CURRENTLY configured runtime
        (``_default_prompt_file``, INFRA-393 S4): ``claude-lead.md`` for
        ``implementer``, ``codex-merger.md`` for a codex-bound ``merger``,
        ``claude-merger.md`` for a claude-code-bound ``merger``,
        ``hermes-orchestrator.md`` for a hermes-bound ``orchestrator``
        (INFRA-260), ``claude-coordinator.md`` for a claude-code-bound
        ``orchestrator`` (INFRA-395)). A
        role with no entry in ``_PROMPT_FILES``/``_RUNTIME_PROMPT_FILES``
        and no configured ``prompt_file`` is refused loudly (stderr +
        ``None``) rather than raising a bare ``KeyError``; every ``Role``
        today has a durable
        default, so this only guards a future role added without one.

        ``required_skills``/``optional_skills`` come straight from the
        binding (``()`` when unconfigured, matching prior behavior).
        ``goal`` is ``binding.goal`` when configured, else ``""`` for the
        implementer/orchestrator (their goal is not otherwise packaged as
        data) and ``codex_merger.MERGER_GOAL`` for the merger, imported
        rather than duplicated so the two never drift. ``policy`` is
        ``settings.policy.throughput.model_dump()``; and ``binding`` carries
        the resolved runtime/model/capabilities/max_slices actually seating
        this generation.

        Idempotent: binding the same generation to the same resolved
        inputs again is a no-op that returns the same (equal) binding --
        ``resolve_snapshot`` is a pure function of those inputs, so a
        second call for a generation that has not changed always
        recomputes the identical hash.

        A :class:`~hermes_orchestrator.role_packages.RolePackageConflict` --
        the same generation already bound to a *different* hash -- is
        deliberately NOT caught here and propagates to the caller: the
        design doc calls this exact case a bounded-transition violation
        ("An active seat does not silently change behavior when a source
        file changes"), so it must be loud, not swallowed as attribution
        noise.

        Every OTHER failure (an unreadable/missing prompt file, a broken
        role-binding config, a sqlite error, ...) is caught, logged to
        stderr, and answered with ``None`` -- binding a role-package
        snapshot is provenance/attribution metadata, not seat-provisioning
        authority, so it must never be the reason a seat fails to come up.
        The one exception is :class:`FrozenPackageNotStored`, which is
        the ``content_hash`` branch's own proof failure and is never
        downgraded to ``None`` -- see above.
        """

        if content_hash is not None:
            frozen = self._store.snapshot(content_hash)
            if frozen is None:
                raise FrozenPackageNotStored(
                    f"seat-package binding for seat {seat_id!r} generation "
                    f"{generation}: frozen replacement package "
                    f"{content_hash} is not stored; refusing to bind"
                )
            database = self._profile_reader() if profile else None
            if database is None:
                return self._store.bind(seat_id, generation, frozen)
            with database.transaction() as connection:
                bound = self._store.bind_in(connection, seat_id, generation, frozen)
                self._record_frozen_selection_in(
                    connection, database, frozen, project_key, role
                )
            return bound
        try:
            database = self._profile_reader() if profile else None
            if database is None:
                snapshot = self._resolve_snapshot(
                    project_key, role, seat_id, generation
                )
                if snapshot is None:
                    return None
                self._store.store(snapshot)
                return self._store.bind(seat_id, generation, snapshot)
            with database.transaction() as connection:
                return self._bind_selected_in(
                    connection, database, seat_id, generation, project_key, role
                )
        except RolePackageConflict:
            raise
        except Exception as error:  # attribution must never block provisioning
            print(
                f"seat-package binding for seat {seat_id!r} generation "
                f"{generation} (role {role!r}) did not complete: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return None

    def bind_seat_in(
        self,
        connection: sqlite3.Connection,
        seat_id: str,
        generation: int,
        project_key: str,
        role: Role,
        *,
        content_hash: str | None = None,
    ) -> SeatPackageBinding | None:
        """Connection-scoped :meth:`bind_seat` (INFRA-302 packet 3):
        identical behavior -- including the ``content_hash=`` frozen-
        package proof, the ``RolePackageConflict``/
        ``FrozenPackageNotStored`` propagation, and the "every other
        failure returns ``None``" attribution contract -- but writes
        through the CALLER's own transaction instead of opening
        ``BEGIN IMMEDIATE`` itself, so a seat-package binding can
        commit atomically with the transfer/provisioning transaction
        that produces the generation it names rather than as a
        separate write after the fact. See :meth:`bind_seat` for the
        full behavior this mirrors.
        """

        if content_hash is not None:
            frozen = self._store.snapshot(content_hash)
            if frozen is None:
                raise FrozenPackageNotStored(
                    f"seat-package binding for seat {seat_id!r} generation "
                    f"{generation}: frozen replacement package "
                    f"{content_hash} is not stored; refusing to bind"
                )
            bound = self._store.bind_in(connection, seat_id, generation, frozen)
            database = self._profile_reader()
            if database is not None:
                self._record_frozen_selection_in(
                    connection, database, frozen, project_key, role
                )
            return bound
        try:
            database = self._profile_reader()
            if database is None:
                snapshot = self._resolve_snapshot(
                    project_key, role, seat_id, generation
                )
                if snapshot is None:
                    return None
                return self._store.bind_in(connection, seat_id, generation, snapshot)
            return self._bind_selected_in(
                connection, database, seat_id, generation, project_key, role
            )
        except RolePackageConflict:
            raise
        except Exception as error:  # attribution must never block provisioning
            print(
                f"seat-package binding for seat {seat_id!r} generation "
                f"{generation} (role {role!r}) did not complete: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return None

    def _bind_selected_in(
        self,
        connection: sqlite3.Connection,
        database: Database,
        seat_id: str,
        generation: int,
        project_key: str,
        role: Role,
    ) -> SeatPackageBinding | None:
        """INFRA-513: resolve a NEW generation through its instance
        profile selection and bind it, recording what the selection proved
        (a new duo pin, or the rollout's launch-time failure) on the SAME
        transaction as the binding -- so the effective revision a package
        names and the pin the duo's second member will read commit
        together or not at all.

        A generation that is ALREADY bound (a configure retry or crash
        recovery re-binding the same ``(seat, generation)``) re-resolves
        through the revision it launched on, never the current selection:
        its binding is write-once, so an apply since its launch must not
        turn the identical re-bind into a ``RolePackageConflict``. Nothing
        is recorded for it."""

        if self._store.bound_in(connection, seat_id, generation) is not None:
            snapshot = self._resolve_snapshot(
                project_key,
                role,
                seat_id,
                generation,
                selection=self._launch_selection(connection, seat_id, generation),
            )
            if snapshot is None:
                return None
            return self._store.bind_in(connection, seat_id, generation, snapshot)
        selection = self._selection(connection, project_key, role)
        snapshot = self._resolve_snapshot(
            project_key, role, seat_id, generation, selection=selection
        )
        if snapshot is None:
            return None
        bound = self._store.bind_in(connection, seat_id, generation, snapshot)
        if selection is not None:
            record_selection_in(
                connection, selection, events=EventStore(database)
            )
        return bound

    def _record_frozen_selection_in(
        self,
        connection: sqlite3.Connection,
        database: Database,
        frozen: RolePackageSnapshot,
        project_key: str,
        role: Role,
    ) -> None:
        """INFRA-513: a frozen replacement package was chosen by a
        preflight :meth:`preview_snapshot` (a pure read), so the bind of
        that frozen hash records what the selection proved -- the
        rollout's launch-time failure, a new duo pin -- on the bind's own
        transaction, exactly as an ordinary launch does. The selection is
        re-read here and recorded only when it still names the revision
        the frozen package carries (``None`` for a base package); when a
        rollout landed between preflight and commit, the package does not
        claim it and nothing is recorded."""

        selection = self._selection(connection, project_key, role)
        if selection is None:
            return
        binding = json.loads(frozen.canonical_json)["binding"]
        if selection.revision_id != binding.get(PACKAGE_REVISION_KEY):
            return
        record_selection_in(connection, selection, events=EventStore(database))

    def _bind_seat_capturing_reason(
        self, seat_id: str, generation: int, project_key: str, role: Role
    ) -> tuple[SeatPackageBinding | None, str]:
        """``bind_seat``, plus the stderr message it printed on failure.

        ``RolePackageConflict`` is not touched here -- it propagates
        straight through, uncaptured, exactly as ``bind_seat`` raises
        it. A plain ``None`` result carries whatever ``bind_seat``
        printed to stderr as its human-readable reason, so
        :class:`AdoptionReport` is a complete, self-contained record
        of why a seat generation was skipped without requiring a
        caller to go re-read a log.
        """

        buffer = io.StringIO()
        with redirect_stderr(buffer):
            # INFRA-513: a back-fill of an already-running generation
            # never claims a profile revision it was not launched with.
            result = self.bind_seat(
                seat_id, generation, project_key, role, profile=False
            )
        if result is not None:
            return result, ""
        reason = buffer.getvalue().strip() or "bind_seat returned None"
        return None, reason

    def adopt_active_seats(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> AdoptionReport:
        """Back-fill role-package bindings for every currently ACTIVE seat.

        INFRA-215 restart reconciliation (operator audit 83f0d202): the
        binding call sites in ``cells.py`` (seat creation/rotation) and
        ``codex_merger.py`` (merger thread creation/replacement) only
        ever fire at the moment a seat comes into existence or rotates.
        Every seat that was already active before this module was
        deployed therefore has no ``role_package_snapshots`` row and no
        ``seat_package_bindings`` row -- this reconciles that gap by
        adopting each of them exactly as if it were being provisioned
        right now, without disturbing anything about the live seat
        itself.

        Two live-seat populations are adopted, each read directly
        (this module has no ORM layer over either table):

        * Every ``worker_bindings`` row with ``state = 'active'``,
          joined to its ``project_cells`` row for ``project_key`` and
          ``lane_role``. A development-lane row is bound as
          ``"implementer"``. A harness-lane row is skipped with
          :data:`_HARNESS_SKIP_REASON` -- ``role_bindings.py`` has no
          ``"harness"`` entry in its ``Role`` literal or its legacy
          defaults, so there is no role package a harness seat could
          resolve to; ``cells.py`` itself never calls ``bind_seat`` for
          a harness-lane cell (see ``_create_cell``/``rotate_cell``,
          both gated on ``lane_role == DEVELOPMENT_LANE``).
        * Every ``reviewer_channels`` row with ``state = 'ready'`` --
          the same "live merger identity" query ``reviews.py`` and
          ``codex_merger.py`` itself use (project_key is that table's
          primary key, so there is at most one live thread per
          project). It is adopted at its OWN current
          ``(thread_id, generation)`` pair, not hardcoded to generation
          1: ``codex_merger.py`` increments ``generation`` together
          with ``thread_id`` on every replacement
          (``complete_replacement``, ~line 1142), so a channel that has
          already rotated past its first thread has a live pair other
          than ``(thread_id, 1)`` -- adopting the row's actual current
          pair is what reproduces exactly what ``bind_seat`` would have
          been called with had this code been live at that channel's
          last configuration/replacement. The orchestrator generation
          is intentionally NOT touched here: it is adopted by
          ``runtime.resolve_orchestrator_package`` already.

        For each candidate ``(seat_id, generation)``: if
        ``seat_package_bindings`` already has a row for it, nothing is
        written and ``already_bound`` is incremented -- this is what
        makes a second call adopt nothing. Otherwise ``bind_seat`` is
        called exactly as the normal provisioning path would call it.
        A ``RolePackageConflict`` is not caught -- it is the one
        bounded-transition violation the design doc calls out, and
        must reach the caller loud, exactly as it does from
        ``bind_seat`` itself. Any other ``None`` result (an
        unreadable prompt file, a broken role-binding config, ...) is
        recorded in ``skipped`` with the reason ``bind_seat`` printed,
        and never raises -- attribution is provenance metadata here
        too, never provisioning authority.

        ``now`` is accepted only for interface symmetry with other
        reconciliation entry points that take a deterministic clock;
        every timestamp this method's writes produce is the
        underlying :class:`~hermes_orchestrator.role_packages.
        RolePackageStore`'s own clock (fixed at its construction), so
        ``now`` has nothing to stamp and is otherwise unused.

        Idempotent: nothing here mutates ``worker_bindings``,
        ``project_cells``, or ``reviewer_channels`` -- only
        ``role_package_snapshots``/``seat_package_bindings``, through
        ``bind_seat``, exactly as a normal seat provisioning call
        would.
        """

        adopted: list[tuple[str, int, str, str]] = []
        skipped: list[tuple[str, int, str]] = []
        already_bound = 0

        seat_rows = database.execute(
            "SELECT worker_bindings.cell_id AS seat_id, "
            "worker_bindings.generation AS generation, "
            "project_cells.project_key AS project_key, "
            "project_cells.lane_role AS lane_role "
            "FROM worker_bindings "
            "JOIN project_cells ON project_cells.cell_id = worker_bindings.cell_id "
            "WHERE worker_bindings.state = 'active'"
        ).fetchall()

        for row in seat_rows:
            seat_id = str(row["seat_id"])
            generation = int(row["generation"])
            project_key = str(row["project_key"])
            lane_role = str(row["lane_role"])

            if lane_role != "development":
                skipped.append((seat_id, generation, _HARNESS_SKIP_REASON))
                continue

            if self._store.bound(seat_id, generation) is not None:
                already_bound += 1
                continue

            result, reason = self._bind_seat_capturing_reason(
                seat_id, generation, project_key, "implementer"
            )
            if result is None:
                skipped.append((seat_id, generation, reason))
                continue
            adopted.append((seat_id, generation, "implementer", result.content_hash))

        merger_rows = database.execute(
            "SELECT project_key, thread_id, generation "
            "FROM reviewer_channels WHERE state = 'ready'"
        ).fetchall()

        for row in merger_rows:
            project_key = str(row["project_key"])
            thread_id = str(row["thread_id"])
            generation = int(row["generation"])

            if self._store.bound(thread_id, generation) is not None:
                already_bound += 1
                continue

            result, reason = self._bind_seat_capturing_reason(
                thread_id, generation, project_key, "merger"
            )
            if result is None:
                skipped.append((thread_id, generation, reason))
                continue
            adopted.append((thread_id, generation, "merger", result.content_hash))

        return AdoptionReport(
            adopted=tuple(adopted),
            already_bound=already_bound,
            skipped=tuple(skipped),
        )
