"""Live sources for prospective candidate provenance/attribution (INFRA-215).

``CandidateEmitter`` (``emission.py``) and ``ReviewService`` (``reviews.py``)
both already accept optional collaborators to resolve, at the moment they
run, exactly who produced a candidate and under what live configuration:

* ``implementer_seat: Callable[[str, str], tuple[str, int] | None]`` --
  ``(project_key, issue_id) -> (seat_id, generation) | None``, the
  producing development cell's worker-binding identity.
* ``attribution_context: AttributionContextResolver`` (``role_packages.
  py``), i.e. ``Callable[[str], AttributionContext | None]`` -- called
  as ``attribution_context(project_key)`` with the candidate's OWN
  project, never with zero arguments -- the emitting/reviewing
  runtime's software revision, live throughput policy, and experiment
  cohort for that exact project.

Left unwired (the state before this module), every prospective capture
landed ``capture_state == 'partial'`` and review-time attribution fell
back to the legacy, no-producer-identity path. :class:`LiveAttributionSource`
is the durable, real-``Database`` implementation of both hooks. It is
built once in ``merge_flow.build_merge_flow`` and its bound methods are
handed to BOTH the emitter and the review service, so emission-time
capture and review-time attribution always agree on what produced a
candidate.
"""

from __future__ import annotations

from collections.abc import Callable

from hermes_orchestrator.config import Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.role_packages import AttributionContext
from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings

#: The explicit no-experiment cohort (INFRA-215). ``record_provenance_in``
#: (``role_packages.py``) marks a candidate's provenance ``'captured'``
#: only when EVERY field it tracks -- including ``experiment_id`` and
#: ``variant_id`` -- resolves to something other than ``None``. Without a
#: stable, always-present cohort for "no experiment is running", every
#: ordinary candidate (the overwhelming majority, absent a live
#: experiment) would be permanently capped at ``'partial'`` for lack of
#: an experiment identity it was never meant to have. Naming the
#: ordinary case explicitly -- rather than leaving it null -- means an
#: ordinary candidate's provenance is 'captured' exactly like an
#: experimental one's.
ORDINARY_EXPERIMENT_ID = "ordinary"
ORDINARY_VARIANT_ID = "baseline"

#: A caller-injectable source of the live experiment cohort: returns
#: ``(experiment_id, variant_id)`` when an experiment is configured and
#: active for the candidate about to be captured/attributed, or ``None``
#: when none is -- the ordinary cohort above is substituted in that case.
#: INFRA-215: the real source is now ``settings.policy.experiments``
#: (``config.py``), resolved per project through
#: :meth:`LiveAttributionSource.experiment_for`. This hook remains only
#: as a TEST-ONLY override of the legacy, non-project-aware
#: :meth:`LiveAttributionSource.attribution_context` path (no
#: ``project_key``) -- production wiring should prefer the configured,
#: project-aware resolver over injecting this callback.
ExperimentSource = Callable[[], tuple[str, str] | None]


def _active_git_sha(database: Database) -> str | None:
    """The active runtime activation's ``git_sha``, or ``None``.

    Reuses the EXACT read ``post_merge.py``'s
    ``_PostMergeAdvancer._current_activation`` performs (``SELECT ...
    FROM runtime_activations WHERE state = 'active'``) -- the same
    durable activation row ``activation.py``'s ``RuntimeActivator``
    writes -- rather than constructing a ``RuntimeActivator`` here,
    which would additionally require an ``EventStore`` this module has
    no other use for just to read one row. ``None`` only when no
    activation row exists at all (a deployment that has never durably
    activated); a table with a row always has exactly one ``'active'``
    row (``runtime_activations_one_active`` is a unique partial index).
    """

    row = database.execute(
        "SELECT git_sha FROM runtime_activations WHERE state = 'active'"
    ).fetchone()
    return None if row is None else str(row["git_sha"])


#: The work-claim roles that PRODUCE candidates (INFRA-293, Sol correction
#: fdcbbeb4 C04): the development lane and the harness lane. A ``review``
#: claim is the Reviewer's own and never an implementer identity.
PRODUCER_CLAIM_ROLES = frozenset({"development", "harness"})


class LiveAttributionSource:
    """Resolve a candidate's producing seat and live attribution context
    from durable state (INFRA-215).

    ``implementer_seat`` and ``attribution_context`` are bound methods,
    suitable to pass directly as ``CandidateEmitter``'s
    ``implementer_seat``/``attribution_context`` kwargs and
    ``ReviewService``'s ``attribution`` kwarg -- one instance, shared
    between both collaborators, so emission-time capture and
    review-time attribution never drift apart.

    ``experiment_for``/``attribution_context_for`` are the real,
    settings-backed per-project experiment resolver: ``project_key ->
    (experiment_id, variant_id)`` read from ``settings.policy.
    experiments`` (``config.py``), falling back to the explicit
    ordinary cohort for a project with no configured entry. Both
    ``CandidateEmitter.attribution_context`` and ``ReviewService.
    attribution`` are zero-argument callbacks bound once at wiring
    time, so a caller wanting THIS project's cohort must bind it in
    with ``attribution_context_for(project_key)`` rather than pass
    ``project_key`` through at call time.
    """

    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        events: EventStore | None = None,
        work_claims: WorkClaims | None = None,
        worker_bindings: WorkerBindings | None = None,
        active_git_sha: Callable[[], str | None] | None = None,
        experiment: ExperimentSource | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        events_store = events if events is not None else EventStore(database)
        self._work_claims = (
            work_claims
            if work_claims is not None
            else WorkClaims(database, events=events_store)
        )
        self._worker_bindings = (
            worker_bindings
            if worker_bindings is not None
            else WorkerBindings(database, events=events_store)
        )
        self._active_git_sha = (
            active_git_sha
            if active_git_sha is not None
            else (lambda: _active_git_sha(self._database))
        )
        self._experiment = experiment

    def implementer_seat(
        self, project_key: str, issue_id: str
    ) -> tuple[str, int] | None:
        """The issue's live producing seat identity, or ``None``.

        Never a guess: resolves ONLY when ``issue_id`` has exactly one
        active PRODUCING work claim in ``project_key`` -- a development-
        lane or harness-lane claim (:data:`PRODUCER_CLAIM_ROLES`; a
        ``review`` claim never produces a candidate) -- and that claim's
        cell has an active worker binding. Zero or more than one
        matching claim, or a claim with no active binding, answers
        ``None`` rather than picking one arbitrarily. Sol correction
        fdcbbeb4 C04: an authentic single harness-lane producer with its
        bound seat captures complete provenance exactly like a
        development-lane one; attribution is derived from the one
        authentic producing claim, not from a lane label.
        """

        claims = [
            claim
            for claim in self._work_claims.active_for_issue(issue_id)
            if claim.project_key == project_key
            and claim.role in PRODUCER_CLAIM_ROLES
        ]
        if len(claims) != 1:
            return None
        binding = self._worker_bindings.active_for_cell(claims[0].cell_id)
        if binding is None:
            return None
        return claims[0].cell_id, binding.generation

    def experiment_for(self, project_key: str) -> tuple[str, str]:
        """The configured ``(experiment_id, variant_id)`` cohort for
        ``project_key``, or the explicit ordinary cohort when the
        project has no configured experiment (INFRA-215).

        Reads durable, validated configuration
        (``settings.policy.experiments``, see ``config.py``) rather
        than an injectable test-only callback -- this is the real
        per-project experiment source. Fails closed rather than
        guessing when the configured data cannot be trusted:

        * ``experiment_unknown_project`` -- ``project_key`` does not
          name a project this orchestrator has registered at all
          (``settings.projects``). ``load_settings`` already refuses to
          load a ``policy.experiments`` entry naming an unregistered
          project, but this is defense in depth for a ``Settings``
          instance built directly (as tests do) rather than through
          ``load_settings``.
        * ``experiment_ambiguous`` -- the configured data resolves
          ``project_key`` to more than one cohort. ``policy.
          experiments`` is a mapping keyed one-to-one by project, so
          this cannot happen through that public, pydantic-validated
          surface; the check stays here defensively in case that
          invariant is ever violated by a future change to how
          ``policy.experiments`` is represented, exactly the way
          ``role_packages.record_attribution`` defends against a
          ``candidate_provenance`` row that is labeled ``'captured'``
          while still carrying a null field it should never have.
        """

        if project_key not in self._settings.projects:
            raise ValueError(
                f"experiment_unknown_project: {project_key!r} is not a "
                "registered project"
            )
        matches = [
            assignment
            for key, assignment in self._settings.policy.experiments.items()
            if key == project_key
        ]
        if len(matches) > 1:
            raise ValueError(
                f"experiment_ambiguous: project {project_key!r} resolves "
                f"to {len(matches)} configured experiment cohorts"
            )
        if not matches:
            return (ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID)
        assignment = matches[0]
        return (assignment.experiment_id, assignment.variant_id)

    def attribution_context(
        self, project_key: str | None = None
    ) -> AttributionContext:
        """The live software revision, throughput policy, and experiment
        cohort a candidate emitted or reviewed right now is produced
        under.

        ``software_revision`` is the active runtime activation's
        ``git_sha`` -- ``None`` only when no activation row exists at
        all. ``policy`` is always the live
        ``settings.policy.throughput`` mapping, the same one
        ``seat_packages.py`` hashes into a seat's package snapshot, so
        ``role_packages.policy_hash`` computed from this context matches
        a seat's own recorded policy hash whenever the policy has not
        changed since that seat was bound.

        ``experiment_id``/``variant_id`` resolve project-aware when
        ``project_key`` is given: :meth:`experiment_for` reads the
        project's configured cohort, or the explicit ordinary cohort
        when it has none -- never ``None`` either way, so an ordinary
        candidate's provenance is never held to ``'partial'`` for lack
        of an experiment. When ``project_key`` is ``None`` (legacy,
        non-project-aware callers), the cohort instead comes from the
        injected ``experiment`` hook when it resolves one, falling back
        to the same ordinary cohort otherwise -- unchanged from before
        this project-aware resolver existed. See
        :meth:`attribution_context_for` for how a caller whose
        collaborator only takes a zero-argument callback binds one
        project's cohort in ahead of time.
        """

        if project_key is not None:
            experiment_id, variant_id = self.experiment_for(project_key)
        else:
            cohort = self._experiment() if self._experiment is not None else None
            experiment_id, variant_id = (
                cohort
                if cohort is not None
                else (ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID)
            )
        return AttributionContext(
            software_revision=self._active_git_sha(),
            policy=self._settings.policy.throughput.model_dump(),
            experiment_id=experiment_id,
            variant_id=variant_id,
        )

    def attribution_context_for(
        self, project_key: str
    ) -> Callable[[], AttributionContext]:
        """Bind :meth:`attribution_context` to one project.

        ``CandidateEmitter``'s ``attribution_context`` kwarg and
        ``ReviewService``'s ``attribution`` kwarg are both
        zero-argument callbacks, bound once when the collaborator is
        constructed -- they take no ``project_key`` at call time. A
        caller (``merge_flow.build_merge_flow``) wiring one
        ``LiveAttributionSource`` across several projects should bind a
        separate closure per project with this method rather than
        passing the unbound :meth:`attribution_context` method
        directly, e.g.::

            emitter = CandidateEmitter(
                ...,
                attribution_context=source.attribution_context_for(project_key),
            )

        so each project's emitter/review service resolves ITS OWN
        configured experiment cohort, never another project's or the
        legacy hook-or-ordinary default.
        """

        def _resolve() -> AttributionContext:
            return self.attribution_context(project_key)

        return _resolve
