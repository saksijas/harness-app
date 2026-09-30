"""The seat-bound reviewer channel store (INFRA-393 Slice 3, S3).

:class:`SeatReviewerChannels` is the least-risk split the binding
design (``docs/infra-393-runtime-seat-adapter-design.md``, section (a)
item 4) recommends: a ``CodexMerger`` subclass rather than a fresh
``ChannelStore`` implementation, because the durable half of
``CodexMerger`` -- wake registration, admission, release
(``codex_merger.py:3995-5940``) plus the CI-repair queue
(``:7151-7936``) -- already never touches ``self._rpc`` at all (design
section 0, finding 1). Every one of those durable methods is inherited
UNCHANGED here and works identically for a seat whose ``thread_id`` is
a ``project_cells.cell_id`` instead of a Codex App-Server thread id --
``register_wake``, ``record_wake_delivery_success``,
``record_wake_dispatch``, ``admit_wake`` and friends never cared which
kind of string ``thread_id`` was, only that it stayed exactly the same
one across a compare-and-swap.

This class overrides ONLY:

- ``__init__`` -- no ``rpc``, no ``prompt_file``; validates the
  project's merger binding through
  ``runtime_adapters.resolve_role("merger", runtime)`` instead of
  ``CodexMerger``'s own Codex-only pin.
- ``_configured_identity`` -- same reason, read through the bound
  runtime's own adapter rather than always resolving ``"codex"``.
- The channel-LIFECYCLE methods design section (a) item 4 names:
  ``ensure_thread``, ``ensure_thread_owner_aware``, ``thread_status``,
  ``resolve_uncertain_channel``, ``begin_replacement``,
  ``complete_replacement`` and ``model_proven`` -- rebuilt to be
  seat-based per design section (c) O4 (identity, model/provider
  proof, activity, refusal) -- plus :meth:`SeatReviewerChannels.
  rotate_seat`, the one-transaction rotation ``reviewer-seat rotate``
  calls (``rotate_seat_in``/``bind_seat_in`` are the same operations on
  a caller's transaction, so the CLI commits them together with the
  project pair). The channel generation and the seat's worker
  generation are independent after a rotation; :class:`BoundSeat`
  journals the exact seat each channel generation is bound to, while
  the merger package is always keyed by the CHANNEL's own ``(thread_id,
  generation)`` (see ``_package_binding_matches``).
- Every OTHER inherited method that references ``self._rpc`` (there is
  no RPC transport at all on this class -- ``self._rpc`` does not
  exist as an attribute) is overridden here to raise the typed
  :class:`SeatRuntimeUnsupported`, never a bare ``AttributeError``.

Everything else -- the ~40 other inherited methods, including every
``ChannelStore`` protocol method and every method
``MergerTurnService`` calls directly (``read_channel``,
``admitted_stack_binding``, ``complete_admitted_wake``/``_in``,
``next_releasable_candidate``, ``releasable_exact_candidate``,
``release_delivered_wake``, ``register_wake``, ``record_wake_*``,
``admit_wake``, ``clear_wake_dispatch``) -- is inherited verbatim.
``tests/test_reviewer_channel_store.py``'s guard test proves none of
that reachable surface references ``self._rpc``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.codex_merger import (
    ChannelRecoveryRefused as ChannelRecoveryRefused,
)
from hermes_orchestrator.codex_merger import (
    CodexMerger,
    MergerBindingUnsupported,
    MergerModelMismatch,
    MergerPackageIntegrityLost,
    MergerThreadUncertain,
    ReviewerChannel,
    StaleChannelError,
    _reviewer_is_held,
)
from hermes_orchestrator.codex_merger import (
    MergerThread as MergerThread,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.manifests import CandidateManifest
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.role_runtime_adapters import RoleRuntimeUnsupported
from hermes_orchestrator.role_runtime_adapters import (
    resolve as resolve_role_runtime_adapter,
)

#: The provider label persisted for a Claude seat's reviewer channel
#: when the bound runtime's adapter declares no fixed provider pin
#: (``runtime_adapters.RuntimeAdapter.provider`` is ``None`` for
#: claude-code -- "Claude Code's own login", per that field's own
#: docstring) AND the project's ``RoleBinding`` supplies no explicit
#: override (claude-code is not in ``role_bindings.
#: _PROVIDER_SELECTABLE_RUNTIMES``, so it never can). This is a
#: durable IDENTITY FACT this store persists and proves against, not
#: an authentication credential or a second pin -- exactly as
#: ``codex_merger.MERGER_PROVIDER`` ("openai") is one for Codex.
CLAUDE_SEAT_PROVIDER = "anthropic"


#: The two events that journal the exact seat a reviewer channel
#: generation is bound to -- written in the SAME transaction as the
#: ``reviewer_channels`` write they describe (:meth:`SeatReviewerChannels.
#: _bind_fresh_channel`, :meth:`SeatReviewerChannels.rotate_seat`).
SEAT_BOUND_EVENT = "reviewer_seat.bound"
SEAT_ROTATED_EVENT = "reviewer_seat.rotated"

#: Journaled once per wake a rotation hands back to ordinary delivery
#: (see :meth:`SeatReviewerChannels.rotate_seat`).
WAKE_REQUEUED_FOR_ROTATION_EVENT = "wake.requeued_for_seat_rotation"

#: Every column a proven delivery writes on ``wake_deliveries``
#: (migration 0091) plus the aggregate/repair binding an ADMISSION
#: writes (migrations 0110/0118, ``CodexMergerFlow.admit_wake``). A wake
#: requeued for a rotated seat clears ALL of them, so the redelivery to
#: the new seat records its own receipt and its own admission proof and
#: the retired seat's proof can never settle it.
#:
#: INFRA-397: the four ``stack_aggregate_*`` columns are listed for
#: completeness -- an admission binding must never survive a requeue and
#: be consumed against a superseded aggregate revision. They are in
#: practice inert: only ``CodexMerger.admit_wake`` writes them, in the
#: same statement that sets ``state = 'admitted'``, and an ``admitted``
#: wake is never requeued (see
#: :meth:`SeatReviewerChannels._requeue_wakes_held_by`), so they are
#: already NULL for every state this tuple is applied to.
_WAKE_DELIVERY_PROOF_FIELDS: tuple[str, ...] = (
    "dispatch_key",
    "dispatch_thread_id",
    "dispatch_generation",
    "dispatched_at",
    "input_digest",
    "admission_kind",
    "admission_proof_json",
    "admitted_at",
    "stack_aggregate_pr_number",
    "stack_aggregate_revision",
    "stack_aggregate_head_sha",
    "stack_aggregate_custody_id",
)


@dataclass(frozen=True, slots=True)
class BoundSeat:
    """The exact seat one reviewer-channel generation is bound to.

    ``reviewer_channels`` itself carries only ``(thread_id,
    generation)`` -- the reviewing cell and the CHANNEL's own
    generation, which is seeded from the seat's worker generation at
    bind time and then bumps by one on every rotation, independently of
    ``worker_bindings.generation``. ``worker_generation``/``session_id``
    are the seat's own identity at the moment the channel generation
    was bound; a worker binding that has since moved on (the same cell
    re-seated without a ``reviewer-seat rotate``) no longer matches and
    every dispatch to it refuses ``seat_generation_stale``.
    """

    project_key: str
    cell_id: str
    channel_generation: int
    worker_generation: int
    session_id: str


def read_bound_seat(
    executor: Any,
    project_key: str,
    *,
    thread_id: str,
    channel_generation: int,
) -> BoundSeat | None:
    """The seat journaled for EXACTLY this channel generation, or
    ``None`` when none was (a row written outside bind/rotate).

    **Why the journal and not a column** (INFRA-393 I2a): the identity
    is appended by ``reviewer_seat.bound``/``reviewer_seat.rotated`` in
    the same transaction as the channel write, so it is exactly as
    durable and atomic as a column would be, while a new
    ``reviewer_channels`` column would need a migration renumbered
    against three in-flight branches and the schema-version assertions
    of a dozen unrelated suites. The match is on the event's own
    ``(project, cell_id, channel_generation)`` -- never "the latest
    event": a channel generation is minted exactly once per
    ``reviewer_channels`` row, so at most one event names it. Only a
    deleted-and-rebound row can repeat a pair, and then the row that
    exists now is the one journaled last, so the highest ``sequence``
    (append order, not a clock) among the exact matches is taken.

    ``executor`` is a :class:`~hermes_orchestrator.db.Database` or an
    open ``sqlite3.Connection`` -- the bare-database ``review-context``
    CLI and an in-transaction caller share this one reader.
    """

    rows = executor.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE aggregate_type = 'reviewer_channel' AND aggregate_id = ? "
        "AND event_type IN (?, ?) ORDER BY sequence DESC",
        (f"reviewer_channel:{project_key}", SEAT_BOUND_EVENT, SEAT_ROTATED_EVENT),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("cell_id") != thread_id:
            continue
        worker_generation = payload.get("worker_generation")
        session_id = payload.get("session_id")
        recorded = payload.get("channel_generation")
        if recorded is None and row["event_type"] == SEAT_BOUND_EVENT:
            # A bind seeds the channel generation FROM the worker
            # generation, so an event that predates the explicit field
            # still names it exactly.
            recorded = worker_generation
        if (
            recorded != channel_generation
            or not isinstance(worker_generation, int)
            or not isinstance(session_id, str)
        ):
            continue
        return BoundSeat(
            project_key=project_key,
            cell_id=thread_id,
            channel_generation=channel_generation,
            worker_generation=worker_generation,
            session_id=session_id,
        )
    return None


def review_package_generation(
    executor: Any, cell_id: str, session_id: str
) -> int | None:
    """INFRA-495: the key a review-lane seat's merger package is bound
    under -- the reviewer CHANNEL generation whose journaled seat is
    exactly ``(cell_id, session_id)`` -- or ``None`` when no channel
    currently names that session.

    A Reviewer's package is never bound at its seat cell's WORKER
    generation (see ``SeatReviewerChannels._package_binding_matches``),
    and worker and channel generations share the one
    ``(seat_id, generation)`` key space of ``seat_package_bindings``: a
    worker generation can therefore name an OLDER channel generation's
    package. Every restart path that relaunches a review-lane seat
    resolves through this instead. A pure read.
    """

    row = executor.execute(
        "SELECT project_key, generation FROM reviewer_channels "
        "WHERE thread_id = ?",
        (cell_id,),
    ).fetchone()
    if row is None:
        return None
    generation = int(row["generation"])
    bound = read_bound_seat(
        executor,
        str(row["project_key"]),
        thread_id=cell_id,
        channel_generation=generation,
    )
    if bound is None or bound.session_id != session_id:
        return None
    return generation


def seat_matches_channel(
    executor: Any,
    project_key: str,
    *,
    thread_id: str,
    channel_generation: int,
    cell_id: str,
    worker_generation: int,
    session_id: str,
) -> bool:
    """The ONE staleness rule every reader shares (the deliverer's
    seat-ref resolution, ``review-context``, ``ensure_thread``'s replay,
    ``resolve_uncertain_channel``): is ``(cell_id, worker_generation,
    session_id)`` the exact seat this channel generation is bound to?

    Proven against the journaled :class:`BoundSeat`. A channel row with
    no journaled seat at all falls back to the strict legacy rule --
    the channel generation must EQUAL the worker generation -- so such
    a row is never treated as bound to more than it could have been.
    """

    if cell_id != thread_id:
        return False
    bound = read_bound_seat(
        executor,
        project_key,
        thread_id=thread_id,
        channel_generation=channel_generation,
    )
    if bound is None:
        return worker_generation == channel_generation
    return (
        bound.worker_generation == worker_generation
        and bound.session_id == session_id
    )


def admitted_unsettled_event_ids(executor: Any, project_key: str) -> list[str]:
    """Read only: the project's ``admitted`` wakes whose verdict is
    not settled yet.

    A rotation never touches an admitted wake -- INFRA-397: that
    state is written only by ``CodexMerger.admit_wake`` from
    ``MergerTurnService._settle_wake``, so it names a settlement
    already in flight behind a durable ``submitted_verdicts`` row.
    ``reviewer-seat bind|rotate``, ``start-lane --lane review`` and
    ``roles status`` print these so the in-flight settlement the
    rotation left behind is never invisible; nothing is refused because
    of them.

    ``executor`` is a :class:`~hermes_orchestrator.db.Database` or an
    open ``sqlite3.Connection``, as for :func:`read_bound_seat`."""

    return [
        str(row["event_id"])
        for row in executor.execute(
            "SELECT w.event_id FROM wake_deliveries AS w "
            "WHERE w.project_key = ? AND w.state = 'admitted' "
            "AND NOT EXISTS (SELECT 1 FROM submitted_verdicts AS s "
            "WHERE s.event_id = w.event_id AND s.state = 'settled') "
            "ORDER BY w.rowid ASC",
            (project_key,),
        ).fetchall()
    ]


class SeatRuntimeUnsupported(RuntimeError):
    """Raised by every inherited ``CodexMerger`` method this class does
    not override that references ``self._rpc`` -- there is no RPC
    transport on a :class:`SeatReviewerChannels` instance at all (no
    ``rpc`` constructor parameter, no ``self._rpc`` attribute ever
    assigned). Typed and self-describing (never a bare
    ``AttributeError`` from a missing attribute) so a caller that
    reaches one of these Codex-only methods by mistake gets an
    actionable refusal naming exactly which one.
    """

    def __init__(self, method_name: str) -> None:
        self.method_name = method_name
        super().__init__(
            f"{method_name!r} is a Codex App-Server RPC-only method; "
            "SeatReviewerChannels has no RPC transport to run it against"
        )


class SelfReviewRefused(RuntimeError):
    """INFRA-393 design section (c) O6: a bind (or rotation) was
    refused, with zero writes, because the reviewing seat is the
    project's active development (Builder) cell or session, or the exact
    cell or session that implemented a candidate this project's
    ``candidate_provenance`` names.

    ``reason`` is always ``"self_review_refused"`` -- the one typed,
    actionable string this refusal is ever raised with.
    """

    def __init__(self, reason: str = "self_review_refused") -> None:
        self.reason = reason
        super().__init__(reason)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


class SeatReviewerChannels(CodexMerger):
    """A ``ChannelStore`` (and ``MergerTurnService`` collaborator)
    backed by an already-launched, unmanaged seat instead of a Codex
    App-Server RPC thread.

    ``thread_id`` (every inherited durable method's own term) is this
    project's reviewing ``project_cells.cell_id``; ``generation`` is
    this store's own channel generation, seeded from the seat's
    ``worker_bindings.generation`` at bind time and bumped by
    :meth:`complete_replacement` on every rotation (design section (c)
    O4) -- it is not required to stay numerically equal to the current
    ``worker_bindings.generation`` after a same-cell worker rotation
    that never itself replaces the reviewer channel.
    """

    def __init__(
        self,
        *,
        database: Database,
        projects: Mapping[str, ProjectConfig],
        now: Callable[[], datetime] | None = None,
        wake_claim_lease_seconds: float = 300.0,
        merger_binding: Callable[[str], Any] | None = None,
        package_binder: Any | None = None,
        package_store: RolePackageStore | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        software_revision: str | None = None,
        cohort: Callable[[str], tuple[str, str] | None] | None = None,
        administrative_reproof: (
            Callable[[str, CandidateManifest], bool] | None
        ) = None,
    ) -> None:
        # Deliberately NOT calling ``CodexMerger.__init__`` (or
        # ``super().__init__``) -- that constructor requires ``rpc`` and
        # ``prompt_file`` and always runs ``_validate_merger_binding``'s
        # Codex-only pin. Every attribute it sets that a RETAINED
        # (non-overridden, non-RPC) inherited method reads is set here
        # too, so those methods see byte-identical collaborators;
        # ``self._rpc``/``self._timeout``/``self._contract`` are never
        # set at all -- there is no RPC transport and no prompt file.
        if wake_claim_lease_seconds < 0:
            raise ValueError("wake claim lease must not be negative")
        self._merger_binding: Callable[[str], Any] = merger_binding or (
            lambda project_key: _LegacySeatRuntimeBinding()
        )
        self._package_binder = package_binder
        self._package_store = package_store
        self._provider_sessions = provider_sessions
        self._software_revision = software_revision
        self._cohort = cohort
        self._administrative_reproof = administrative_reproof
        self._database = database
        self._events = EventStore(database)
        self._projects = dict(projects)
        self._now = now or (lambda: datetime.now(UTC))
        self._wake_claim_lease_seconds = wake_claim_lease_seconds
        # Fail closed at construction, exactly like ``CodexMerger``'s own
        # constructor -- every configured project's binding must resolve
        # to a usable, ENABLED runtime identity before any channel row
        # exists for any of them.
        for project_key in self._projects:
            self._configured_identity(project_key)

    # -- identity ---------------------------------------------------------

    def configured_identity(self, project_key: str) -> tuple[str, str]:
        """:meth:`_configured_identity` as a public, pure read.

        INFRA-396 (critique M-2): the managed review lane resolves the
        project's merger model/provider BEFORE it opens its install
        transaction, so a misconfigured binding refuses with this
        module's own typed error ahead of the first write instead of
        an ``assert`` firing mid-transaction. No writes, no caching.
        """

        return self._configured_identity(project_key)

    def _configured_identity(self, project_key: str) -> tuple[str, str]:
        """Resolve and validate this project's CURRENTLY configured
        merger binding through
        ``runtime_adapters.resolve_role("merger", runtime)`` (design
        section (a) item 4) instead of ``CodexMerger``'s Codex-only
        ``_validate_merger_binding``.

        Propagates :class:`~hermes_orchestrator.role_runtime_adapters.
        RoleRuntimeUnsupported` (never swallowed) when the bound
        runtime does not have the merger role enabled at all. When the
        resolved adapter has NO model pin for this role (every runtime
        but Codex today), the model/provider are read from the binding
        itself -- an operator-configured, non-empty model is required
        (:class:`MergerBindingUnsupported` ``"model_invalid"`` fails
        closed on an empty one); a missing provider override falls
        back to the adapter's own pin, else :data:`CLAUDE_SEAT_PROVIDER`.
        """

        binding = self._merger_binding(project_key)
        adapter = resolve_role_runtime_adapter("merger", binding.runtime)
        pinned_model = adapter.identity_policy.required_model
        if pinned_model is not None:
            provider = adapter.identity_policy.required_provider
            assert provider is not None
            return pinned_model, provider
        model = getattr(binding, "model", None)
        if not isinstance(model, str) or not model:
            raise MergerBindingUnsupported("model_invalid")
        provider = (
            getattr(binding, "provider", None)
            or adapter.identity_policy.required_provider
            or CLAUDE_SEAT_PROVIDER
        )
        return model, str(provider)

    # -- self-review (design section (c) O6, bind-time half) --------------

    def _refuse_self_review(self, project_key: str, seat_ref: SeatRef) -> None:
        """Refuse (zero writes -- this method only reads) when the
        reviewing seat named by ``seat_ref`` is not independent of the
        seat that builds this project's candidates. Checked before any
        read or write of ``reviewer_channels`` at bind/rotation time.

        Three exact comparisons, any one of which refuses:

        1. **The project's ACTIVE development cell** (INFRA-393 M3):
           ``seat_ref.seat_id`` is the ``project_cells`` row that is
           ``active`` on the ``development`` lane for this project, or
           ``seat_ref.session_id`` is that cell's session (its
           ``project_cells.session_id`` or its active
           ``worker_bindings.session_id``). This is the Builder itself,
           whether or not it has emitted a candidate yet -- binding it
           would otherwise wedge only later, at ``submit-review``.
        2. **The implementer of any candidate still in the review
           queue**: every ``candidate_provenance`` row whose exact
           ``(project, issue, candidate_sha)`` has a ``wake_deliveries``
           row that is not terminal (``completed``/``deferred``/
           ``rejected``) -- the candidates this seat would actually be
           handed.
        3. **The most recently captured provenance row**, kept from the
           original slice as a conservative extra: it can only ever add
           a refusal, never grant a bind the first two would refuse.

        A project with no development cell and no captured provenance
        has nothing to compare against and is never refused here.

        The design's O4 account-identity comparison (``profiles.
        profile_account_identity``) is DEFERRED: resolving a real
        account fingerprint needs either a ``claude auth status`` probe
        or the INFRA-370 account-switch records, and this method reads
        nothing beyond cell ids, session ids and generations.
        """

        development = self._database.execute(
            "SELECT cell_id, session_id FROM project_cells "
            "WHERE project_key = ? AND state = 'active' "
            "AND lane_role = 'development'",
            (project_key,),
        ).fetchall()
        for cell in development:
            builder_cell_id = str(cell["cell_id"])
            if builder_cell_id == seat_ref.seat_id:
                raise SelfReviewRefused()
            if _opt_str(cell["session_id"]) == seat_ref.session_id:
                raise SelfReviewRefused()
            builder_binding = self._database.execute(
                "SELECT session_id FROM worker_bindings "
                "WHERE cell_id = ? AND state = 'active'",
                (builder_cell_id,),
            ).fetchone()
            if (
                builder_binding is not None
                and _opt_str(builder_binding["session_id"]) == seat_ref.session_id
            ):
                raise SelfReviewRefused()

        implementers = self._database.execute(
            "SELECT p.implementer_seat_id, p.implementer_generation "
            "FROM candidate_provenance AS p "
            "JOIN wake_deliveries AS w ON w.project_key = p.project_key "
            "AND w.issue_id = p.issue_id AND w.candidate_sha = p.candidate_sha "
            "WHERE p.project_key = ? "
            "AND w.state NOT IN ('completed', 'deferred', 'rejected')",
            (project_key,),
        ).fetchall()
        latest = self._database.execute(
            "SELECT implementer_seat_id, implementer_generation "
            "FROM candidate_provenance WHERE project_key = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        for row in (*implementers, *(() if latest is None else (latest,))):
            implementer_seat_id = _opt_str(row["implementer_seat_id"])
            if implementer_seat_id is None:
                continue
            if implementer_seat_id == seat_ref.seat_id:
                raise SelfReviewRefused()
            implementer_generation = row["implementer_generation"]
            if implementer_generation is None:
                continue
            binding = self._database.execute(
                "SELECT session_id FROM worker_bindings "
                "WHERE cell_id = ? AND generation = ?",
                (implementer_seat_id, int(implementer_generation)),
            ).fetchone()
            if (
                binding is not None
                and _opt_str(binding["session_id"]) == seat_ref.session_id
            ):
                raise SelfReviewRefused()

    def refuse_self_review(self, project_key: str, seat_ref: SeatRef) -> None:
        """The read-only self-review preflight (:meth:`_refuse_self_review`)
        for a caller that orders it ahead of its own checks --
        ``reviewer-seat bind|rotate`` names ``self_review_refused`` for
        the Builder's own cell before the broader account-separation
        refusal. Bind and rotate still run it themselves."""

        self._refuse_self_review(project_key, seat_ref)

    # -- package-hash proof (design section (c) O4) ------------------------

    def _package_binding_matches(
        self,
        seat_id: str,
        generation: int,
        *,
        expected_model: str,
        executor: Any | None = None,
    ) -> bool:
        """True only when a ``seat_package_bindings`` row exists for
        this exact ``(seat_id, generation)`` naming role ``"merger"``,
        a runtime this registry still recognizes, and exactly
        ``expected_model`` -- mirrors ``duo_check._merger_identity``'s
        ``package_matches`` shape (``duo_check.py:213-226``), the
        existing check with this identical structure design section
        (a) item 4 points to.

        **The ONE package key of a seat reviewer** is the reviewer
        channel's own ``(thread_id, generation)`` -- the reviewing
        ``cell_id`` and the CHANNEL generation, never the seat's worker
        generation. It is the key every other reader already uses
        (``duo_check._merger_identity``, ``role_reconcile._walk_merger``,
        ``seat_packages.adopt_active_seats``, ``project_teams.
        _reviewer_package_state`` and every inherited ``CodexMerger``
        reader of ``_resolve_bound_contract(thread_id, generation)``),
        it is re-proven by every rotation (the channel generation bumps;
        a same-cell worker re-seat alone never moves it), and it cannot
        collide with an implementer package: only a development-lane
        cell binds packages at its worker generations, and such a cell
        is refused as a reviewer (``project_teams.
        ReviewerSeatCollision``).
        """

        row = (self._database if executor is None else executor).execute(
            "SELECT r.role AS package_role, r.canonical_json AS package_json "
            "FROM seat_package_bindings AS p "
            "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
            "WHERE p.seat_id = ? AND p.generation = ?",
            (seat_id, generation),
        ).fetchone()
        if row is None:
            return False
        try:
            package = json.loads(str(row["package_json"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        binding_payload = package.get("binding") if isinstance(package, dict) else None
        binding_runtime = (
            binding_payload.get("runtime")
            if isinstance(binding_payload, dict)
            else None
        )
        try:
            resolve_role_runtime_adapter("merger", str(binding_runtime))
            runtime_registered = True
        except RoleRuntimeUnsupported:
            runtime_registered = False
        return (
            row["package_role"] == "merger"
            and isinstance(binding_payload, dict)
            and runtime_registered
            and binding_payload.get("model") == expected_model
        )

    def bound_seat(self, project_key: str) -> BoundSeat | None:
        """The exact seat this project's CURRENT channel generation is
        bound to (see :func:`read_bound_seat`), or ``None`` when there
        is no channel or no seat was journaled for it."""

        channel = self.read_channel(project_key)
        if channel is None:
            return None
        return read_bound_seat(
            self._database,
            project_key,
            thread_id=channel.thread_id,
            channel_generation=channel.generation,
        )

    def model_proven(self, project_key: str) -> bool:
        """Seat variant of ``CodexMerger.model_proven``: additionally
        REQUIRES the bound ``seat_package_bindings`` row itself (design
        section (c) O4, "model_proven is overridden to require the
        package hash to match") -- never falls back to "today's
        configured identity" the way the base class's
        ``_expected_identity_for_channel`` does when no binding row
        exists at all. ``_resolve_bound_contract`` (inherited,
        non-RPC) already verifies the bound content hash's recomputed
        sha256 -- a hash mismatch raises :class:`MergerPackageIntegrityLost`,
        reported here as ``False`` exactly like the base class does.
        """

        channel = self.read_channel(project_key)
        if channel is None or channel.model_verified_at is None:
            return False
        try:
            contract = self._resolve_bound_contract(
                channel.thread_id, channel.generation
            )
        except MergerPackageIntegrityLost:
            return False
        if contract is None:
            return False
        if not self._package_binding_matches(
            channel.thread_id, channel.generation, expected_model=contract.model
        ):
            return False
        try:
            expected_model, expected_provider = self._configured_identity(project_key)
        except Exception:
            return False
        return (
            channel.model == contract.model == expected_model
            and channel.provider == expected_provider
        )

    # -- channel lifecycle (design section (c) O4) -------------------------

    async def ensure_thread(
        self, project_key: str, *, seat_ref: SeatRef
    ) -> MergerThread:
        """Bind (first time) or verify (thereafter) this project's
        reviewer channel against the ALREADY-RUNNING seat ``seat_ref``
        names.

        Unlike ``CodexMerger.ensure_thread`` -- which discovers,
        adopts, or creates a REMOTE App-Server thread over RPC -- this
        seat variant never creates or discovers anything remotely: the
        seat itself is an ordinary, already-launched session (design
        section (d), "Slice 3 versus slice 4"), so binding is a pure
        durable-row operation. ``seat_ref.seat_id`` becomes this
        channel's ``thread_id`` (the reviewing cell_id, per O4);
        ``seat_ref.generation`` (the seat's WORKER generation) seeds
        this channel's OWN generation counter, and the exact ``(cell,
        worker generation, session)`` is journaled in the same
        transaction (:class:`BoundSeat`).

        **Replay.** A channel already bound to exactly this seat
        (:func:`seat_matches_channel`) returns unchanged with zero
        writes. **Refusal.** ``self_review_refused`` (before any read of
        the channel) and :class:`StaleChannelError` for a channel bound
        to any other seat -- both zero writes.
        """

        with self._database.transaction() as connection:
            channel = self.bind_seat_in(connection, project_key, seat_ref=seat_ref)
        return MergerThread(project_key=project_key, thread_id=channel.thread_id)

    def bind_seat_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        seat_ref: SeatRef,
        package_hash: str | None = None,
    ) -> ReviewerChannel:
        """Connection-scoped :meth:`ensure_thread`: the first bind (or
        its replay) on the CALLER's open transaction, so ``reviewer-seat
        bind`` commits the channel row, its ``reviewer_seat.bound``
        event, the merger package binding and the project pair's
        reviewer member together or not at all.

        Every check reads through ``connection``. A refusal raises
        before this method's first write, so even a caller that then
        commits keeps nothing of it.
        """

        self._project(project_key)
        self._configured_identity(project_key)
        self._refuse_self_review(project_key, seat_ref)
        channel = self._read_channel_in(connection, project_key)
        if channel is None:
            return self._bind_fresh_channel_in(
                connection, project_key, seat_ref, package_hash=package_hash
            )
        if not seat_matches_channel(
            connection,
            project_key,
            thread_id=channel.thread_id,
            channel_generation=channel.generation,
            cell_id=seat_ref.seat_id,
            worker_generation=seat_ref.generation,
            session_id=seat_ref.session_id,
        ):
            raise StaleChannelError(
                f"reviewer channel for {project_key} is bound to "
                f"{channel.thread_id!r} generation {channel.generation}, "
                f"not seat {seat_ref.seat_id!r} worker generation "
                f"{seat_ref.generation} session {seat_ref.session_id!r}"
            )
        return channel

    def _read_channel_in(
        self, connection: sqlite3.Connection, project_key: str
    ) -> ReviewerChannel | None:
        """``read_channel`` on the caller's transaction. ``Database``
        owns exactly one connection, so the inherited reader already
        sees this transaction's writes; the assertion keeps that
        assumption honest."""

        assert connection.in_transaction
        return self.read_channel(project_key)

    def _prove_package_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        seat_id: str,
        channel_generation: int,
        model: str,
        package_hash: str | None = None,
    ) -> bool:
        """Bind (when a binder is wired and the key is still free) and
        prove the merger package for one exact CHANNEL key, on the
        caller's transaction. Returns whether the key now carries an
        intact merger package naming ``model``.

        The bind sits in a savepoint: a key already holding a different
        package raises ``RolePackageConflict`` AFTER the snapshot insert,
        and that partial write must not survive into the caller's
        commit. A conflict is never raised from here -- the row stays
        unverified, and the pair's own write path
        (``ProjectTeamService.replace_reviewer_member``) names the typed
        refusal.

        ``package_hash`` (INFRA-495): the EXACT package a managed launch
        ran the seat under. It is bound by that frozen identity
        (``SeatPackageBinder.bind_seat_in(content_hash=...)``, the
        INFRA-302 mechanism) instead of re-resolving today's
        configuration, so what the channel binds is what the pane runs.
        The caller stores that snapshot in this same transaction first;
        an unstored hash raises ``FrozenPackageNotStored`` and rolls the
        caller's whole transaction back.
        """

        from hermes_orchestrator.role_packages import RolePackageConflict

        if self._package_binder is not None:
            connection.execute("SAVEPOINT reviewer_seat_package")
            try:
                self._package_binder.bind_seat_in(
                    connection,
                    seat_id,
                    channel_generation,
                    project_key,
                    "merger",
                    content_hash=package_hash,
                )
            except RolePackageConflict:
                connection.execute("ROLLBACK TO reviewer_seat_package")
            finally:
                connection.execute("RELEASE reviewer_seat_package")
        return self._package_binding_matches(
            seat_id, channel_generation, expected_model=model, executor=connection
        )

    def _bind_fresh_channel_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        seat_ref: SeatRef,
        *,
        package_hash: str | None = None,
    ) -> ReviewerChannel:
        model, provider = self._configured_identity(project_key)
        project = self._project(project_key)
        stamp = self._now().isoformat()
        profile_alias = self._profile_alias(seat_ref)
        try:
            connection.execute(
                "INSERT INTO reviewer_channels("
                "project_key, thread_id, generation, state, "
                "integration_branch, model, provider, model_verified_at, "
                "heartbeat_enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, 'ready', ?, ?, ?, NULL, 0, ?, ?)",
                (
                    project_key,
                    seat_ref.seat_id,
                    seat_ref.generation,
                    project.integration_branch,
                    model,
                    provider,
                    stamp,
                    stamp,
                ),
            )
        except sqlite3.IntegrityError as error:
            raise StaleChannelError(
                f"reviewer channel for {project_key} was bound concurrently"
            ) from error
        # ``model_verified_at`` is decided and written in the SAME
        # transaction as the row (never a second one a crash could
        # separate from it). A first bind seeds the channel generation
        # from the worker generation, so the package key is that value.
        if self._prove_package_in(
            connection,
            project_key,
            seat_id=seat_ref.seat_id,
            channel_generation=seat_ref.generation,
            model=model,
            package_hash=package_hash,
        ):
            connection.execute(
                "UPDATE reviewer_channels SET model_verified_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ?",
                (stamp, project_key, seat_ref.seat_id, seat_ref.generation),
            )
        self._events.append(
            connection,
            EventInput(
                event_type=SEAT_BOUND_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=f"reviewer_channel:{project_key}",
                correlation_id=project_key,
                actor="reviewer_channel_store",
                payload={
                    "project_key": project_key,
                    "cell_id": seat_ref.seat_id,
                    "channel_generation": seat_ref.generation,
                    "worker_generation": seat_ref.generation,
                    "session_id": seat_ref.session_id,
                    "profile_alias": profile_alias,
                },
            ),
        )
        channel = self._read_channel_in(connection, project_key)
        assert channel is not None
        return channel

    def _profile_alias(self, seat_ref: SeatRef) -> str | None:
        """The seat's profile ALIAS (a config-dir name, never credential
        material), journaled for the operator beside the bound seat."""

        row = self._database.execute(
            "SELECT profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND generation = ?",
            (seat_ref.seat_id, seat_ref.generation),
        ).fetchone()
        return None if row is None else _opt_str(row["profile_alias"])

    async def ensure_thread_owner_aware(
        self, project_key: str, *, owner_probe: Any = None
    ) -> MergerThread:
        """Seat variant: there is no owner-desktop recovery concept at
        all (no RPC transport to probe) -- ``owner_probe`` is accepted
        only for call-site compatibility with ``MergerTurnService``
        and is never consulted, exactly the fall-through the base
        class's own docstring describes for a topology with neither a
        callable ``thread_activity`` nor ``discover_owner``. Proves the
        durable channel is already bound and ``ready``; there is
        nothing this method can do to bind or repair one itself --
        binding requires an explicit :class:`SeatRef` via
        ``reviewer-seat bind``.
        """

        self._project(project_key)
        channel = self.read_channel(project_key)
        if channel is None or channel.state != "ready":
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} is not bound and ready; "
                "bind a seat through reviewer-seat bind first"
            )
        return MergerThread(project_key=project_key, thread_id=channel.thread_id)

    async def thread_status(self, thread_id: str) -> str | None:
        """Durable, fail-closed-to-``"active"`` liveness read for the
        seat bound to ``thread_id`` (this channel's cell_id) -- design
        section (c) O4's Activity rule, restated for the one binary
        Codex's own ``thread_status`` answers with a live App-Server
        read: ``"active"`` (an outstanding delivered/admitted wake, or
        a received packet whose work is still open) or ``"idle"``
        (neither). Never a Codex-specific transport string like
        ``"notLoaded"`` -- there is no remote transport for this
        runtime to report one from. ``None`` when no reviewer channel
        names this thread at all.

        INFRA-393 M4: ``received`` is a TERMINAL packet state -- a
        packet stays ``received`` forever -- so "a received packet
        exists" can never be the test (it would report ``active`` from
        the first fetch onward). A received packet counts only while
        the exact work it carries is still open
        (:meth:`_received_packet_pending`).
        """

        row = self._database.execute(
            "SELECT project_key FROM reviewer_channels WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None
        project_key = str(row["project_key"])
        outstanding = self._database.execute(
            "SELECT EXISTS(SELECT 1 FROM wake_deliveries WHERE "
            "project_key = ? AND state IN ('delivered', 'admitted'))",
            (project_key,),
        ).fetchone()
        if outstanding is not None and outstanding[0]:
            return "active"
        return "active" if self._received_packet_pending(project_key) else "idle"

    def _received_packet_pending(self, project_key: str) -> bool:
        """True iff a ``received`` merger packet's OWN work is still
        open, joined on exact identity (never "any received row"):

        - a review-wake packet whose ``dispatch_key`` is the LIVE
          dispatch receipt of a ``wake_deliveries`` row still
          ``pending``/``claimed`` -- fetched by the seat, admission not
          committed yet (once it is, the wake is ``delivered`` and the
          caller's first check already covers it; once the wake is
          completed, deferred, rejected, stalled or requeued under a
          new receipt, the packet no longer counts);
        - a CI-repair packet whose subject names a ``ci_repair_wakes``
          row still ``delivered`` (not yet repaired, escalated or
          retired).

        Read DEFENSIVELY: ``seat_packets`` may not exist at all yet (a
        deployment that has not applied migration 0128), which is never
        a crash, just "no outstanding packet known".
        """

        try:
            row = self._database.execute(
                "SELECT EXISTS(SELECT 1 FROM seat_packets AS p "
                "WHERE p.project_key = ? AND p.role = 'merger' "
                "AND p.state = 'received' AND ("
                "EXISTS(SELECT 1 FROM wake_deliveries AS w "
                "WHERE w.project_key = p.project_key "
                "AND w.dispatch_key = p.dispatch_key "
                "AND w.state IN ('pending', 'claimed')) "
                "OR EXISTS(SELECT 1 FROM ci_repair_wakes AS c "
                "WHERE c.project_key = p.project_key "
                "AND c.state = 'delivered' "
                "AND p.subject_ref = 'ci-repair:' || c.project_key || ':' "
                "|| c.merge_sha)))",
                (project_key,),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return bool(row is not None and row[0])

    async def resolve_uncertain_channel(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        owner_probe: Any = None,
        extra_conflict_check: Callable[[], str | None] | None = None,
        expected_held_event_id: str | None = None,
    ) -> ReviewerChannel:
        """Seat variant of the ``uncertain -> ready`` recovery: no RPC
        probe of any kind (``owner_probe`` accepted only for
        ``MergerTurnService`` call-site compatibility, never
        consulted). Recovery is proven entirely from durable facts:
        the cell's ACTIVE ``worker_bindings`` row must still be the
        exact seat this channel generation is bound to
        (:func:`seat_matches_channel` -- resolved by cell, never by
        assuming the channel and worker generations are equal), no
        OTHER wake may hold
        the reviewer (unless ``expected_held_event_id`` names the
        exact one that does), and ``extra_conflict_check`` (when
        given) must not name a live conflict.
        """

        self._project(project_key)
        channel = self.read_channel(project_key)
        if (
            channel is None
            or channel.thread_id != expected_thread_id
            or channel.generation != expected_generation
        ):
            raise StaleChannelError(
                f"reviewer channel for {project_key} does not match the "
                "expected uncertain thread and generation"
            )
        if channel.state != "uncertain":
            raise StaleChannelError(
                f"reviewer channel for {project_key} is {channel.state!r}, "
                "not 'uncertain'"
            )
        binding_row = self._database.execute(
            "SELECT generation, session_id FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (expected_thread_id,),
        ).fetchone()
        if binding_row is None or not seat_matches_channel(
            self._database,
            project_key,
            thread_id=expected_thread_id,
            channel_generation=expected_generation,
            cell_id=expected_thread_id,
            worker_generation=int(binding_row["generation"]),
            session_id=str(binding_row["session_id"]),
        ):
            raise StaleChannelError(
                f"seat {expected_thread_id!r} generation "
                f"{expected_generation} is no longer the active worker "
                "binding"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if _reviewer_is_held(
                connection,
                project_key,
                except_event_id=expected_held_event_id or "",
                stamp=stamp,
            ):
                raise ChannelRecoveryRefused("verdict_outstanding")
            if extra_conflict_check is not None:
                conflict = extra_conflict_check()
                if conflict is not None:
                    raise ChannelRecoveryRefused(conflict)
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'ready', updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state = 'uncertain'",
                (stamp, project_key, expected_thread_id, expected_generation),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} changed underneath "
                    "resolve_uncertain_channel"
                )
        channel = self.read_channel(project_key)
        assert channel is not None
        return channel

    def begin_replacement(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        reason: str,
    ) -> ReviewerChannel:
        """Fence the channel (``replacing``: no wake is claimed against
        it) ahead of a rotation -- the base class's exact CAS, plus the
        seat identity the replacement starts from, journaled in the
        SAME transaction.

        ``reviewer-seat rotate`` does NOT need this step:
        :meth:`rotate_seat` is one transaction from any state. It stays
        for a caller that must fence first and install later; a channel
        left ``replacing`` (a crash, or a refused second phase) is
        recovered by :meth:`rotate_seat` under the same ``(thread,
        generation)``, never a dead end.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'replacing', "
                "replacement_reason = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state != 'replacing'",
                (reason, stamp, project_key, expected_thread_id, expected_generation),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} does not match the "
                    "expected thread and generation"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="reviewer_seat.replacement_begun",
                    aggregate_type="reviewer_channel",
                    aggregate_id=f"reviewer_channel:{project_key}",
                    correlation_id=project_key,
                    actor="reviewer_channel_store",
                    payload={
                        "project_key": project_key,
                        "cell_id": expected_thread_id,
                        "channel_generation": expected_generation,
                        "reason": reason,
                    },
                ),
            )
        channel = self.read_channel(project_key)
        assert channel is not None
        return channel

    def complete_replacement(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        new_thread_id: str,
        new_session_id: str,
        model: str | None = None,
        provider: str | None = None,
    ) -> ReviewerChannel:
        """The second phase of a fenced rotation: exactly
        :meth:`rotate_seat`, but only from ``replacing``. The new seat
        is ``new_thread_id``'s ACTIVE worker binding, which must carry
        ``new_session_id``."""

        binding = self._database.execute(
            "SELECT generation, session_id FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (new_thread_id,),
        ).fetchone()
        if binding is None or str(binding["session_id"]) != new_session_id:
            raise StaleChannelError(
                f"session {new_session_id!r} is not the active worker "
                f"binding of seat {new_thread_id!r}"
            )
        return self._install_seat(
            project_key,
            expected_thread_id=expected_thread_id,
            expected_generation=expected_generation,
            seat_ref=SeatRef(
                runtime=self._merger_binding(project_key).runtime,
                project_key=project_key,
                role="merger",
                seat_id=new_thread_id,
                generation=int(binding["generation"]),
                session_id=new_session_id,
            ),
            reason=None,
            from_states=("replacing",),
            model=model,
            provider=provider,
        )

    def rotate_seat(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        seat_ref: SeatRef,
        reason: str = "reviewer_seat_rotate",
    ) -> ReviewerChannel:
        """Rotate this project's reviewer channel onto ``seat_ref`` --
        the production entry point of ``reviewer-seat rotate`` (design
        section (c) O4).

        **State change, ONE transaction.** ``reviewer_channels`` moves
        from exactly ``(expected_thread_id, expected_generation)`` --
        in ANY state, including a ``replacing`` a crashed or refused
        earlier rotation left behind -- to ``(seat_ref.seat_id,
        generation + 1, 'ready')``, with ``prior_thread_id``,
        ``model``/``provider`` and ``model_verified_at`` (stamped only
        when the merger package bound to the NEW channel key -- bound
        here when a binder is wired -- proves the model). The
        same transaction journals ``reviewer_seat.rotated`` with the
        exact :class:`BoundSeat`, and hands every wake the retired seat
        still held back to ordinary delivery (below).

        **Identity checks, all before the first write.** The configured
        merger identity resolves; the requested model/provider equal
        it; :meth:`_refuse_self_review` passes; and, inside the
        transaction, ``seat_ref`` is exactly the ACTIVE
        ``worker_bindings`` row of its cell. The channel generation
        bumps by one and is never compared with
        ``seat_ref.generation`` -- rotating cell-A at channel generation
        3 onto cell-B at worker generation 1 yields channel ``(cell-B,
        4)`` bound to ``BoundSeat(cell-B, 4, worker 1)``.

        **Outstanding wakes.** Every wake a retired binding still
        holds with no settled verdict, review or merge settlement --
        ``delivered``, ``claimed``, or ``pending`` under a dispatch
        receipt -- is returned to a clean ``pending`` with its delivery
        binding, claim, dispatch receipt and admission proof cleared
        (journaled ``wake.requeued_for_seat_rotation``; see
        :meth:`_requeue_wakes_held_by`): ordinary delivery then
        dispatches exactly one new packet to the new seat, whose own
        receipt admits it and whose ``submit-review`` settles it. The
        retired binding may be a Claude seat or the Codex App-Server
        thread of a project being flipped -- nothing here reaches
        either, so the flip works with Codex unreachable. The retired
        reviewer can no longer submit (its thread/generation no longer
        match the channel). A verdict row the retired binding left
        ``submitted`` (persisted, never settled) does not hold the wake
        back: the new seat's submission supersedes it. A wake whose
        verdict is settled, or that is ``admitted`` (INFRA-397: that
        state means a settlement is already in flight, not that the
        Reviewer is reading), is settlement's business and is left
        untouched.

        **Replay.** The identical call after it committed -- the
        channel is already ``(seat_ref.seat_id, expected_generation +
        1)``, came from ``expected_thread_id``, and is bound to exactly
        ``seat_ref`` -- returns the channel with zero writes.
        **Competing mutation.** Two rotations from the same expected
        channel serialize on the write lock; the second finds neither
        its expectation nor its own result and raises
        :class:`StaleChannelError` with zero writes.
        **Refusal.** :class:`SelfReviewRefused`,
        :class:`StaleChannelError`, :class:`MergerModelMismatch`,
        ``MergerBindingUnsupported`` -- all before any write.
        """

        with self._database.transaction() as connection:
            return self.rotate_seat_in(
                connection,
                project_key,
                expected_thread_id=expected_thread_id,
                expected_generation=expected_generation,
                seat_ref=seat_ref,
                reason=reason,
            )

    def rotate_seat_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        seat_ref: SeatRef,
        reason: str = "reviewer_seat_rotate",
        package_hash: str | None = None,
    ) -> ReviewerChannel:
        """Connection-scoped :meth:`rotate_seat`: the identical rotation
        on the CALLER's open transaction, so ``reviewer-seat rotate``
        commits the channel move, the requeued wakes, the merger package
        binding and the project pair's reviewer member together or not
        at all. Every refusal raises before this method's first write.
        """

        return self._install_seat_in(
            connection,
            project_key,
            expected_thread_id=expected_thread_id,
            expected_generation=expected_generation,
            seat_ref=seat_ref,
            reason=reason,
            from_states=None,
            package_hash=package_hash,
        )

    def _install_seat(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        seat_ref: SeatRef,
        reason: str | None,
        from_states: tuple[str, ...] | None,
        model: str | None = None,
        provider: str | None = None,
    ) -> ReviewerChannel:
        with self._database.transaction() as connection:
            return self._install_seat_in(
                connection,
                project_key,
                expected_thread_id=expected_thread_id,
                expected_generation=expected_generation,
                seat_ref=seat_ref,
                reason=reason,
                from_states=from_states,
                model=model,
                provider=provider,
            )

    def _install_seat_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        seat_ref: SeatRef,
        reason: str | None,
        from_states: tuple[str, ...] | None,
        model: str | None = None,
        provider: str | None = None,
        package_hash: str | None = None,
    ) -> ReviewerChannel:
        self._project(project_key)
        if not seat_ref.seat_id:
            raise ValueError("replacement seat id must not be empty")
        expected_model, expected_provider = self._configured_identity(project_key)
        resolved_model = model if model is not None else expected_model
        resolved_provider = provider if provider is not None else expected_provider
        if resolved_model != expected_model or resolved_provider != expected_provider:
            raise MergerModelMismatch(
                f"replacement for {project_key} requested "
                f"model={resolved_model!r} provider={resolved_provider!r}, "
                f"expected {expected_model!r}/{expected_provider!r}"
            )
        self._refuse_self_review(project_key, seat_ref)
        profile_alias = self._profile_alias(seat_ref)
        stamp = self._now().isoformat()
        new_generation = expected_generation + 1
        current = connection.execute(
            "SELECT thread_id, generation, state, prior_thread_id "
            "FROM reviewer_channels WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        replay = (
            current is not None
            and str(current["thread_id"]) == seat_ref.seat_id
            and int(current["generation"]) == new_generation
            and _opt_str(current["prior_thread_id"]) == expected_thread_id
            and str(current["state"]) == "ready"
            and read_bound_seat(
                connection,
                project_key,
                thread_id=seat_ref.seat_id,
                channel_generation=new_generation,
            )
            == BoundSeat(
                project_key=project_key,
                cell_id=seat_ref.seat_id,
                channel_generation=new_generation,
                worker_generation=seat_ref.generation,
                session_id=seat_ref.session_id,
            )
        )
        if replay:
            # This exact rotation already committed -- zero writes.
            channel = self._read_channel_in(connection, project_key)
            assert channel is not None
            return channel
        if (
            current is None
            or str(current["thread_id"]) != expected_thread_id
            or int(current["generation"]) != expected_generation
            or (from_states is not None and str(current["state"]) not in from_states)
        ):
            raise StaleChannelError(
                f"reviewer channel for {project_key} does not match "
                "the expected thread and generation"
            )
        active = connection.execute(
            "SELECT generation, session_id FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (seat_ref.seat_id,),
        ).fetchone()
        if (
            active is None
            or int(active["generation"]) != seat_ref.generation
            or str(active["session_id"]) != seat_ref.session_id
        ):
            raise StaleChannelError(
                f"seat {seat_ref.seat_id!r} worker generation "
                f"{seat_ref.generation} session {seat_ref.session_id!r} "
                "is not the active worker binding"
            )
        cursor = connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, "
            "generation = ?, state = 'ready', prior_thread_id = ?, "
            "replacement_reason = coalesce(?, replacement_reason), "
            "contract_version = NULL, updated_at = ?, model = ?, "
            "provider = ?, model_verified_at = NULL "
            "WHERE project_key = ? AND thread_id = ? AND generation = ? "
            "AND state = ?",
            (
                seat_ref.seat_id,
                new_generation,
                expected_thread_id,
                reason,
                stamp,
                resolved_model,
                resolved_provider,
                project_key,
                expected_thread_id,
                expected_generation,
                str(current["state"]),
            ),
        )
        if cursor.rowcount != 1:
            raise StaleChannelError(
                f"reviewer channel for {project_key} changed underneath the rotation"
            )
        # The proof is bound at the NEW channel key and the stamp taken
        # from it, on this same transaction.
        if self._prove_package_in(
            connection,
            project_key,
            seat_id=seat_ref.seat_id,
            channel_generation=new_generation,
            model=resolved_model,
            package_hash=package_hash,
        ):
            connection.execute(
                "UPDATE reviewer_channels SET model_verified_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ?",
                (stamp, project_key, seat_ref.seat_id, new_generation),
            )
        requeued = self._requeue_wakes_held_by(
            connection,
            project_key,
            new_thread_id=seat_ref.seat_id,
            new_generation=new_generation,
            stamp=stamp,
        )
        self._recompute_heartbeat(connection, project_key, stamp)
        self._events.append(
            connection,
            EventInput(
                event_type=SEAT_ROTATED_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=f"reviewer_channel:{project_key}",
                correlation_id=project_key,
                actor="reviewer_channel_store",
                payload={
                    "project_key": project_key,
                    "cell_id": seat_ref.seat_id,
                    "channel_generation": new_generation,
                    "worker_generation": seat_ref.generation,
                    "session_id": seat_ref.session_id,
                    "profile_alias": profile_alias,
                    "prior_cell_id": expected_thread_id,
                    "prior_channel_generation": expected_generation,
                    "prior_state": str(current["state"]),
                    "requeued_event_ids": requeued,
                },
            ),
        )
        channel = self._read_channel_in(connection, project_key)
        assert channel is not None
        return channel

    def _requeue_wakes_held_by(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        new_thread_id: str,
        new_generation: int,
        stamp: str,
    ) -> list[str]:
        """On the rotation's own transaction: hand every wake a RETIRED
        binding still holds, and that nobody has reviewed yet, back to
        ordinary delivery (see :meth:`rotate_seat`, "Outstanding
        wakes"). The retired binding is whatever the wake itself
        records -- a Claude seat, or the Codex App-Server thread a
        project is being flipped away from; nothing here reaches either.

        Three shapes are requeued, each by a compare-and-swap on the
        exact state it was read in:

        * ``delivered`` to any ``(thread, generation)`` -- after this
          rotation none can equal the freshly minted channel generation,
          so ``admit_wake``'s own channel compare-and-swap could never
          settle it and it would hold the reviewer for good. Mirrors
          ``register_wake``'s stale-delivery reopen and
          ``legacy_wake_requeue`` (predicates: no SETTLED verdict, no
          review, no settlement; a verdict row still ``submitted`` for
          the retired binding does not hold the wake back -- the new
          seat's submission supersedes it).
        * ``claimed`` -- a delivery in flight against the retired
          binding. Its claim token is voided, so a late success from
          that deliverer fails its own token and channel compare-and-
          swap.
        * ``pending`` with a dispatch receipt naming a retired binding
          -- dispatched, never admitted.

        ``admitted`` is deliberately NOT one of them (INFRA-397). It does
        not mean "the Reviewer is reading the packet": the ONLY writer of
        ``state = 'admitted'`` is ``CodexMerger.admit_wake``
        (``codex_merger.py``), reached only from
        ``MergerTurnService._settle_wake`` AFTER a durable
        ``submitted_verdicts`` row exists -- so an admitted wake is a
        SETTLEMENT IN FLIGHT, already past the admission compare-and-swap
        and on its way to the ``reviews``/``merge_settlements`` write.
        Requeueing it would race a live settlement that never re-reads
        the wake state, re-offer a candidate that is about to be merged,
        and strand the new seat's submission on the verdict row's primary
        key. The retired seat's mid-read state -- no verdict yet -- is
        ``delivered``, which the first arm above already requeues.

        Every one ends ``pending`` with no binding, no claim, no receipt,
        no admission proof and no aggregate/repair binding
        (:data:`_WAKE_DELIVERY_PROOF_FIELDS`), its orphaned seat packet
        (when the retired binding was a seat) superseded, and one
        ``wake.requeued_for_seat_rotation`` event naming what it was.
        ``admitted`` wakes and any wake with a settled verdict, a
        ``reviews`` row or a merge settlement are settlement's business
        and are never touched (:meth:`admitted_unsettled_event_ids` shows
        the operator the admitted ones).
        """

        held = connection.execute(
            "SELECT event_id, issue_id, candidate_sha, state, thread_id, "
            "generation, dispatch_key, dispatch_thread_id, dispatch_generation "
            "FROM wake_deliveries WHERE project_key = ? AND ("
            "(state = 'delivered' AND claim_token IS NULL) "
            "OR state = 'claimed' "
            "OR (state = 'pending' AND dispatch_key IS NOT NULL "
            "AND NOT (dispatch_thread_id IS ? AND dispatch_generation IS ?))"
            ") ORDER BY rowid ASC",
            (project_key, new_thread_id, new_generation),
        ).fetchall()
        requeued: list[str] = []
        for wake in held:
            event_id = str(wake["event_id"])
            prior_state = str(wake["state"])
            # A verdict row still ``submitted`` is NOT a settlement: it is
            # a verdict persisted and never settled (a crash in between,
            # or an approval parked on an occupied PR slot), bound to the
            # retired binding. Left alone it would strand the wake for
            # good; requeued, the new seat's ``submit-review`` supersedes
            # the stale row (``MergerTurnService.submit_review``).
            settled_elsewhere = any(
                connection.execute(
                    f"SELECT 1 FROM {table} WHERE project_key = ? "
                    f"AND event_id = ?{extra} LIMIT 1",
                    (project_key, event_id),
                ).fetchone()
                is not None
                for table, extra in (
                    ("submitted_verdicts", " AND state = 'settled'"),
                    ("reviews", ""),
                    ("merge_settlements", ""),
                )
            )
            if settled_elsewhere:
                continue
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'pending', "
                "thread_id = NULL, generation = NULL, claim_token = NULL, "
                "claim_expires_at = NULL, "
                + "".join(f"{field} = NULL, " for field in _WAKE_DELIVERY_PROOF_FIELDS)
                + "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = ?",
                (stamp, project_key, event_id, prior_state),
            )
            if cursor.rowcount != 1:
                continue
            dispatch_key = _opt_str(wake["dispatch_key"])
            if dispatch_key is not None:
                self._supersede_seat_packet_in(connection, dispatch_key, stamp)
            requeued.append(event_id)
            # ``delivered`` and ``admitted`` hold the retired binding on
            # the wake's own ``thread_id``/``generation``; ``claimed`` and
            # a dispatched ``pending`` hold it on the dispatch receipt.
            bound = prior_state in ("delivered", "admitted")
            self._events.append(
                connection,
                EventInput(
                    event_type=WAKE_REQUEUED_FOR_ROTATION_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="reviewer_channel_store",
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "issue_id": str(wake["issue_id"]),
                        "candidate_sha": str(wake["candidate_sha"]),
                        "prior_state": (
                            "dispatched" if prior_state == "pending" else prior_state
                        ),
                        "prior_thread_id": _opt_str(
                            wake["thread_id" if bound else "dispatch_thread_id"]
                        ),
                        "prior_generation": wake[
                            "generation" if bound else "dispatch_generation"
                        ],
                        "prior_dispatch_key": dispatch_key,
                        "new_thread_id": new_thread_id,
                        "new_generation": new_generation,
                    },
                ),
            )
        return requeued

    def admitted_unsettled_event_ids(self, project_key: str) -> list[str]:
        """Read only: :func:`admitted_unsettled_event_ids` on this
        store's database."""

        return admitted_unsettled_event_ids(self._database, project_key)

    @staticmethod
    def _supersede_seat_packet_in(
        connection: sqlite3.Connection, dispatch_key: str, stamp: str
    ) -> None:
        """Retire the unfetched seat packet a cleared receipt orphaned,
        and its open ``HARNESS_PACKET_READY`` signal -- the same two
        writes as ``ClaudeCodeSeatAdapter.supersede``, restated so this
        store never imports the adapter. A Codex receipt has no packet
        (no row matches); a pre-0128 state has no table at all."""

        try:
            connection.execute(
                "UPDATE seat_packets SET state = 'superseded' "
                "WHERE dispatch_key = ? AND state = 'published'",
                (dispatch_key,),
            )
        except sqlite3.OperationalError:
            return
        connection.execute(
            "UPDATE channel_events SET state = 'superseded', updated_at = ? "
            "WHERE kind = 'HARNESS_PACKET_READY' AND packet_id = ? "
            "AND state IN ('pending', 'published')",
            (stamp, dispatch_key[:32]),
        )

    # -- every other inherited RPC-only method: typed refusal --------------

    def _unsupported(self, method_name: str) -> NoReturn:
        raise SeatRuntimeUnsupported(method_name)

    async def _prove_adopted_identity(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_prove_adopted_identity")

    async def archive_task(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("archive_task")

    async def verify_chatgpt_auth(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("verify_chatgpt_auth")

    async def read_rate_limits(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("read_rate_limits")

    async def interrupt(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("interrupt")

    async def _resume_thread_rpc(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_resume_thread_rpc")

    async def _load_persisted_thread(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_load_persisted_thread")

    async def _read_thread(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_read_thread")

    async def discover_existing_sol_tasks(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("discover_existing_sol_tasks")

    async def _create(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_create")

    async def _restore_visibility(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_restore_visibility")

    async def _resolve_pinned_section(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_resolve_pinned_section")

    async def deliver_contract(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("deliver_contract")

    async def _set_goal(self, *args: Any, **kwargs: Any) -> Any:
        self._unsupported("_set_goal")


class _LegacySeatRuntimeBinding:
    """The implicit binding a :class:`SeatReviewerChannels` gets when it
    is constructed without a ``merger_binding`` callable -- refuses
    immediately (every runtime except the two ``runtime_adapters``
    registers for the merger role needs an explicit configured
    binding), never silently defaults to a specific runtime the way
    ``CodexMerger``'s own ``_LegacyMergerBinding`` defaults to
    ``"codex"``: unlike the Codex reviewer, a Claude (or future)
    seat's runtime is never implicit.
    """

    runtime = "unconfigured"
