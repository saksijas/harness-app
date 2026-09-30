"""Validated, non-secret configuration for the orchestrator."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hermes_orchestrator.background_jobs import (
    JobsConfig,
    JobsConfigError,
    load_jobs_config,
)
from hermes_orchestrator.cmux import (
    DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
    MAX_LEAD_CONTEXT_CEILING_TOKENS,
    MIN_LEAD_CONTEXT_CEILING_TOKENS,
)
from hermes_orchestrator.model_tiers import KNOWN_TIER_NAMES
from hermes_orchestrator.operator_notify import (
    NotificationsConfig,
    NotificationsConfigError,
    load_notifications_config,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.role_topology import (
    TOPOLOGY_VERSION,
    DesiredTopology,
    TopologyError,
    WorkspaceIdentity,
    load_topology,
    to_role_bindings,
)
from hermes_orchestrator.standard_mcp import (
    StandardMcpConfigError,
    StandardMcpServer,
    load_standard_mcp_servers,
)

_SECRET_KEY_PARTS = ("token", "secret", "password", "api_key", "email", "phone")
NonEmptyId = Annotated[str, Field(min_length=1)]

# Replicated from ``orchestrator_workspace._NAME`` (INFRA-181): a wake
# target's ``session_name`` rides the same bounded-token grammar as the
# Hermes pane session name it must ultimately match. config.py stays a
# lightweight, dependency-free module -- the pattern is duplicated here
# rather than importing the orchestrator_workspace module (and its cmux
# dependencies) into this foundational one.
_SESSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# INFRA-215: an experiment/variant id rides the exact same bounded-token
# grammar as ``_SESSION_NAME`` above -- a non-empty, printable identifier
# with no whitespace or path-hostile characters.
_EXPERIMENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

# Mirrors ``attribution_source.ORDINARY_EXPERIMENT_ID`` /
# ``ORDINARY_VARIANT_ID`` verbatim. Duplicated here (rather than
# imported) so this foundational, dependency-free config module never
# depends on ``attribution_source`` (which itself imports ``Settings``
# from here) -- importing it would be circular. These are the explicit
# "no experiment is running" sentinel cohort; a real configured
# experiment can never claim them, or a project's own live cohort could
# collide with the ordinary one and be indistinguishable from it.
_RESERVED_ORDINARY_EXPERIMENT_ID = "ordinary"
_RESERVED_ORDINARY_VARIANT_ID = "baseline"


class PreviewEvidenceConfig(BaseModel):
    """The project's REAL preview/deployment evidence provider.

    INFRA-361 (Sol correction e2327a29 packet 1). The predecessor of this
    model was a bare ``preview: Literal['required', 'none']``: a project
    could declare that it owed exact-head preview evidence without ever
    naming WHERE that evidence is read from, so ``'required'`` had exactly
    one reachable outcome -- ``unavailable`` -- and no project could ever
    merge. A declared obligation must name its provider, so this model
    replaces the bare literal and there is no ``'required'`` mode at all.

    ``provider`` selects one of the two bounded exact-head reads the
    orchestrator's EXISTING authenticated GitHub REST surface can serve
    (``github.GitHubHeadEvidenceClient``):

    - ``'github_deployment'`` reads the newest deployment status of the
      newest deployment GitHub holds for the EXACT head in
      ``environment`` -- the shape every preview host (Vercel, Netlify,
      Render, a deploy workflow) publishes through the Deployments API.
      Its evidence revision is that deployment and deployment-status id.
    - ``'github_status'`` reads the commit status ``context`` from the
      EXACT head's combined status -- the shape a CI job that publishes
      its own preview URL uses. Its evidence revision is that status's
      id and ``updated_at``.

    Validation is fail-closed in BOTH directions: a deployment provider
    with no ``environment`` and a status provider with no ``context``
    would each be a declared obligation with no answerable question, so
    they are refused at load time rather than at merge time.
    """

    model_config = ConfigDict(extra="forbid")

    provider: Literal["github_deployment", "github_status"]
    #: The deployment environment (``'github_deployment'`` only).
    environment: str = "preview"
    #: The commit-status context (``'github_status'`` only, required).
    context: str = ""

    @model_validator(mode="after")
    def _validate_provider_shape(self) -> PreviewEvidenceConfig:
        if self.provider == "github_deployment":
            if not self.environment.strip():
                raise ValueError(
                    "preview provider 'github_deployment' requires a "
                    "non-empty environment"
                )
            if self.context:
                raise ValueError(
                    "preview provider 'github_deployment' does not take a "
                    "commit-status context"
                )
        else:
            if not self.context.strip():
                raise ValueError(
                    "preview provider 'github_status' requires a non-empty "
                    "commit-status context"
                )
        return self


#: The value of ``ProjectConfig.preview`` for a repository that publishes
#: no preview or deployment evidence at all.
PREVIEW_NONE = "none"


class PostMergeAbConfig(BaseModel):
    """INFRA-551: the post-merge A/B comparison one project opts into.

    After a merge lands on the project's integration branch the harness
    checks the newest merged sha out in ``checkout`` (a DEDICATED
    harness-owned checkout: it is force-checked-out and ``git clean
    -fdq``-ed on every run -- untracked files go, IGNORED ones such as
    ``node_modules/`` and ``output_root`` stay -- so it must never be a
    checkout anyone edits, nor a folder inside another repository; it
    must be the root of its own git worktree), runs ``capture_argv`` there to produce
    the candidate arm, then ``diff_argv``.

    Placeholders substituted in every argv element: ``{merge_sha}`` (the
    merged sha), ``{checkout}`` (the checkout path) and ``{report_path}``
    (a file in the run's own directory the diff writes its JSON report
    to). Use ``pnpm -s`` (silent) so pnpm adds no banner, e.g.
    ``capture_argv: [pnpm, -s, "ab:capture", --arm, <id>, --sha,
    "{merge_sha}", --worktree, "{checkout}"]``.

    * The capture must echo the sha it captured -- a line
      ``captured_sha=<sha>`` or a JSON object with a string ``"sha"`` on
      its stdout -- and it must equal the merge sha, else the run is
      errored.
    * The diff report is read from ``{report_path}`` when the diff argv
      names it, else from the last complete JSON object on the diff's
      stdout. A regression is a NON-ZERO diff exit whose report counts
      ``"regressions"`` above zero. Exit 0 is a pass. Anything else (an
      ``{"error": ...}`` report, no report, a crash, the timeout) is an
      errored run, never a regression.

    The comparison never gates a merge.
    """

    model_config = ConfigDict(extra="forbid")

    checkout: Path
    capture_argv: tuple[str, ...] = Field(min_length=1)
    diff_argv: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: int = Field(default=3600, ge=1)
    max_attempts: int = Field(default=3, ge=1)
    #: A checkout-relative directory (the A/B arms' output) the per-run
    #: ``git clean`` also keeps when it is untracked but NOT ignored.
    #: ``None`` keeps only ignored files.
    output_root: str | None = None

    @field_validator("output_root")
    @classmethod
    def _output_root_inside_checkout(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = Path(value).parts
        if not value.strip("/") or Path(value).is_absolute() or ".." in parts:
            raise ValueError(
                "post_merge_ab.output_root must be a relative path inside "
                "the checkout"
            )
        return value


class RehearsalConfig(BaseModel):
    """INFRA-605: the resumable verification pipeline one project opts into.

    ``manifest`` names the project's rehearsal manifest
    (``rehearsal_manifest.RehearsalManifest``), relative to the config
    root like ``repo_path``. ``tools rehearse plan <issue>`` reads it when
    no ``--manifest`` is given. Later slices add the refresh keys; each
    is added only with the runtime that reads it (``extra="forbid"``).
    """

    model_config = ConfigDict(extra="forbid")

    manifest: Path


class ProjectConfig(BaseModel):
    """Routing and repository metadata for one registered project."""

    model_config = ConfigDict(extra="forbid")

    linear_team: str = Field(min_length=1)
    # INFRA-428: the alias this project is registered under in
    # ``config/projects.yaml``. It is NOT an operator-authored key:
    # ``load_settings`` overwrites it unconditionally with the mapping
    # key, so anything written here in YAML is ignored rather than
    # refused. It exists because a project's identity is otherwise
    # absent from every derived path -- ``dedicated_issue_path``
    # derives ``<root>/<repo_path.name>-issue-<ID>``, so two projects
    # that share one ``repo_path`` (this host has three) derive the
    # SAME path for the same issue id. ``issue_worktree_root`` below
    # puts the alias back into the derivation. ``None`` -- a
    # ``ProjectConfig`` built directly rather than loaded -- keeps the
    # pre-INFRA-428 derivation byte-for-byte.
    project_key: str | None = None
    # INFRA-505: the operator-facing short id a managed seat's cmux
    # workspace title carries, e.g. "AO" for ``[AO] Builder``. Optional --
    # ``None`` (every configuration written before this field existed)
    # falls back to ``project_key`` itself (see ``effective_short_id``),
    # so a project that never configures this keeps whatever alias it is
    # already registered under as its title's bracketed identity.
    short_id: str | None = None
    repo_path: Path
    # The dedicated lead/candidate worktree, when it differs from
    # ``repo_path`` (the stable primary checkout ``repo_path`` is
    # required to be). Optional: projects with no separate lead
    # worktree simply omit it.
    lead_worktree: Path | None = None
    # INFRA-385: the one configured root a dedicated ISSUE (and child/
    # recovery) worktree is derived under, replacing the previous
    # unconditional ``repo_path.parent`` derivation. ``None`` (the
    # default, and every existing configuration, byte-for-byte) keeps
    # deriving from ``repo_path.parent`` -- see ``issue_worktree_root``
    # below, the one property every derivation site reads. A relative
    # value is resolved against the config root exactly like
    # ``repo_path`` in ``load_settings``, and validated there: it must
    # be absolute after resolution, must not equal ``repo_path``, must
    # not be inside ``repo_path``, and ``repo_path`` must not be inside
    # it -- a project's issue lanes and its stable primary checkout can
    # never nest inside one another.
    #
    # INFRA-428: this is the SHARED harness worktrees root, not one
    # project's folder. Each project gets its own folder
    # ``<worktree_root>/<project_key>/`` underneath it -- see
    # ``issue_worktree_root``. Every project may therefore configure
    # the same literal value and still never collide.
    worktree_root: Path | None = None
    integration_branch: str = Field(min_length=1)
    github_repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")
    # INFRA-532 (correction eca56ce7): DEPRECATED, ACCEPTED AND IGNORED.
    # This was the INFRA-469 ownership proof -- a discovered pull request
    # was "ours" if its author's GitHub login matched one of these. That
    # proof does not hold: the operator's own pull requests share the
    # Harness publishing login, so a login match proves nothing. Ownership
    # is now decided the ONE way, for every pull-request-aware path: the
    # durable ``harness_opened`` predicate in ``pull_request_ownership.py``
    # (a ``candidate_pull_requests`` row, an ``aggregate_pull_requests``
    # designation, or a ``ci_repair_custody`` row naming the pull
    # request's number). Nothing in this codebase reads this field. It is
    # kept, with its previous type and default, only so existing
    # ``config/projects.yaml`` files that still set it (e.g. to
    # ``["j-paterson"]``) keep loading under ``extra="forbid"`` instead of
    # failing every settings load with ``extra_forbidden``. Do not read it;
    # do not reject configs that set it.
    own_pull_request_authors: tuple[str, ...] = ()
    # Explicit CI policy. ``circleci`` reconciles merged candidates against
    # CircleCI at intake boundaries and treats every non-success (including
    # a 404 for an unconfigured project) as ambiguous, fail-closed. ``none``
    # declares that CircleCI is not one of this project's required
    # authorities (see ``ci_authorities`` below): with no ``ci_authorities``
    # declared at all this still means the repository has no CI, and merged
    # items resolve durably as ``ci_not_configured`` with zero provider
    # calls, exactly as before. A CI 404 is never inferred as ``none``.
    #
    # INFRA-333: ``ci`` is kept, byte-for-byte, as the legacy convenience
    # every existing caller (``project.ci == "circleci"`` in
    # ``merge_flow.py``/``runtime.py``/``reconcile.py``) still reads, and
    # its meaning stays exactly what those call sites need: whether
    # CircleCI is a required authority. The real, extensible declaration is
    # ``ci_authorities`` below; ``ci`` is validated for agreement with it in
    # ``_validate_ci_authorities``.
    ci: Literal["circleci", "none"] = "circleci"
    # INFRA-333: the explicit set of CI authorities a merged candidate must
    # satisfy before its post-merge ledger row resolves. Every one of these
    # is evaluated at each reconciliation; a terminal failure from ANY of
    # them fails the item, and every one of them must succeed for the item
    # to resolve. ``None`` (the default) means the project did not declare
    # this explicitly, and it is derived from ``ci`` for backward
    # compatibility: ``"circleci"`` -> ``("circleci",)``, ``"none"`` ->
    # ``()``. When declared explicitly it must agree with ``ci`` on
    # whether ``"circleci"`` is included -- a project whose only authority
    # is GitHub Actions declares ``ci: none`` (CircleCI genuinely is not
    # required) with ``ci_authorities: ["github_actions"]``; declaring
    # ``ci: circleci`` without ``"circleci"`` among the authorities, or
    # ``ci: none`` WITH it, is a configuration error caught at load time.
    # INFRA-550: ``"github_pull_request"`` is the merged pull request's
    # OWN GitHub Actions checks, read on its exact head sha -- for a
    # repository whose real tests run only ``on: pull_request``, so the
    # merged branch carries nothing but preview deployments. Opt-in per
    # project, e.g. ``ci_authorities: [circleci, github_pull_request]``.
    ci_authorities: (
        tuple[
            Literal["circleci", "github_actions", "github_pull_request"], ...
        ]
        | None
    ) = None
    # INFRA-509: CircleCI workflow NAMES (``circleci.Workflow.name``, e.g.
    # ``"Preview Deployment (Mission Control)"``) that never block a merge
    # settling as succeeded and never open a CI correction, however they
    # terminate -- folded into the SAME ``non_blocking`` workflow-id set
    # ``CircleCiStatusAdapter.check`` already builds for a held manual
    # approval or a cancelled-with-no-failed-job workflow
    # (``circleci.py``, next to ``manual_hold_success``/
    # ``cancelled_no_failure``). Empty by default (the default, and every
    # existing configuration, byte-for-byte): every workflow is blocking
    # exactly as before. This is deliberately per-project, not global --
    # a workflow non-blocking for one project's repository is an ordinary
    # required workflow for another's.
    #
    # INFRA-620: this is the project's ``ci.ignore_checks`` setting (the
    # control-center name): checks shown but never waited on. INFRA-550
    # applies the same names to the merged pull request's own GitHub
    # checks and INFRA-620 to the merge-sha GitHub Actions authority, by
    # exact check-run name. There is deliberately no second key: a nested
    # ``ci:`` block cannot exist beside the scalar ``ci`` policy above.
    ci_non_blocking_workflows: tuple[str, ...] = ()
    # INFRA-578: the ordinary pull request's pre-merge hold. When set, no
    # merge except a repair of the red run (the CI repair custody's own
    # corrective, or a candidate implementing the run's ``ci_failure``
    # correction) lands while ``ci_merge_ledger`` holds an open red run on
    # the project's integration branch (``integration_head_red``, a
    # zero-write ``deferred`` settle outcome). The pull request head's own
    # CI is never waited on (operator ruling 2026-09-27: never hold a merge
    # waiting on CI; fix forward). Off by default (every existing
    # configuration, byte-for-byte): the hold replaces INFRA-165's "a
    # failed branch never blocks an unrelated branch's merge" only for the
    # projects that opt in. Requires ``ci: circleci``, the policy that
    # records the ledger. Operator ruling 2026-09-27 on Reviewer correction
    # 48319f0d packet 1: the field stays and stays off by default.
    ci_pre_merge_gate: bool = False
    # INFRA-361: the explicit preview/deployment obligation. ``'none'``
    # (the default, and every existing configuration, byte-for-byte)
    # declares that this repository publishes no preview or deployment
    # evidence, so the founding aggregate merge gate has nothing to prove
    # beyond CI. Otherwise this names the REAL provider the exact-head
    # evidence is read from (:class:`PreviewEvidenceConfig`), and that
    # evidence must be durably successful before the aggregate pull
    # request may cross the GitHub merge boundary.
    #
    # Sol correction e2327a29 packet 1: the predecessor literal
    # ``'required'`` declared the obligation without naming a provider,
    # so its only reachable outcome was ``unavailable``. It is gone --
    # a configuration that still says ``preview: required`` fails to
    # load, naming the provider shape, rather than loading into a
    # project that can never merge.
    preview: PreviewEvidenceConfig | Literal["none"] = PREVIEW_NONE
    # INFRA-198 P2: true only for the project whose merged integration
    # branch IS this orchestrator's own runtime (agent-orchestration).
    # A terminal merge of a self-host project triggers a durable
    # self-host activation intent (see ``post_merge.PostMergeAdvance``)
    # instead of waiting on a manual operator-side ``runtime-activate
    # --apply``.
    self_host: bool = False
    # INFRA-386 S3: where WorktreeCustodian's RecoveryArchivePort
    # (``worktree_recovery.RecoveryArchiveWriter``) preserves a dirty or
    # otherwise-unretained checkout's uncommitted/unmerged work before
    # the automatic cleanup attempt removes it. Optional, resolved
    # relative to the repo root exactly like ``repo_path`` when given as
    # a relative path (see ``load_settings`` below). ``None`` (the
    # default, and every existing project configuration, byte-for-byte)
    # means this project's leases get no recovery archive: a dirty or
    # unretained lease the automatic attempt would otherwise remove
    # instead defers truthfully (``archive_unavailable`` /
    # ``no_retention_evidence``) rather than losing anything.
    worktree_recovery_archive_dir: Path | None = None
    # INFRA-540: the low-water mark for the daemon's graph auto-admit
    # step (``graph_auto_admit.GraphAutoAdmit``). While this project has
    # fewer admitted-and-unclaimed queue rows than this, the daemon
    # admits its next dependency-ready graph steps up to it. Opt-in:
    # ``None`` (the default, so every existing project) and ``0`` both
    # leave the step off for this project.
    auto_admit_low_water: int | None = Field(default=None, ge=0)
    # INFRA-554 (Token S2): composes one behavioral guidance line into
    # this project's Builder/lead launch text -- never keep a child open
    # across a wait longer than about 5 minutes; run a long job (a full
    # suite, a rehearsal, a CI wait) in the background and brief a fresh
    # short child on the result. Opt-in: ``False`` (the default, and
    # every existing project, byte-for-byte) composes nothing, exactly
    # the pre-INFRA-554 launch text. A runtime that predates this field
    # refuses an unknown ``projects.yaml`` key (``extra="forbid"``), so
    # the operator sets this only once the runtime carrying it has
    # activated.
    long_wait_child_guidance: bool = False
    # INFRA-584: how many INFRA-383 advance-review offers this project's
    # Reviewer seat may hold at once -- one per queued candidate, offered
    # in release order. The real review wake stays one at a time
    # whatever this is. ``1`` (the default, and every existing project)
    # keeps the INFRA-383 shape: one project-scoped offer, made only
    # while the Reviewer is otherwise free; above 1, per-issue offers go
    # out while it reviews. Advisory, with no compare-and-set: the
    # daemon's offer walk is the only writer of NEW offers, but the
    # ``packet-fetch`` and ``advance-review`` CLI handlers also write
    # (they fetch an offer or record its evidence), and a race with them
    # can only make a pass under-count and offer later, never exceed the
    # cap. Lowering the cap does not retire offers already live: they
    # stay answerable and count until they are answered or their
    # candidate leaves the queue; only new offers wait. The bound of 8
    # covers the deepest queue observed when this was built (six
    # candidates behind one open pull request) with room to spare, while
    # staying under the release walk's own depth (``RELEASE_WALK_LIMIT``,
    # 10), past which a candidate is never offered.
    advance_review_offers: int = Field(default=1, ge=1, le=8)
    # INFRA-551: the post-merge A/B comparison
    # (``post_merge_ab.PostMergeAbRunner``). Opt-in: ``None`` (the
    # default, and every existing project, byte-for-byte) runs nothing.
    # Like every key added after a runtime, set it only once the runtime
    # carrying it has activated (``extra="forbid"``). A relative
    # ``checkout`` is resolved against the config root like
    # ``repo_path``.
    post_merge_ab: PostMergeAbConfig | None = None
    # INFRA-581: this project's declared end-to-end check, read by the
    # shared Reviewer contract's rule 2 (project end-to-end gate) so
    # that rule is data-driven rather than hard-coded to one project. A
    # short human string naming the check and describing what it
    # covers, e.g. "nightly-e2e -- the full checkout rehearsal against a
    # production copy". When set, ``SeatPackageBinder`` renders it into
    # the Reviewer's launch text (see ``seat_packages._compose_review_
    # gates``): a candidate may never lower this check's passing count,
    # and its evidence must state the exact count. ``None`` (the
    # default, and every existing project, byte-for-byte) declares no
    # end-to-end check and composes nothing for it.
    review_e2e_check: str | None = None
    # INFRA-581: this project's target documents, read by the shared
    # Reviewer contract's rule 4 (target documents) so that rule is
    # data-driven too. Rendered verbatim, in order, into the Reviewer's
    # launch text when non-empty: the Reviewer checks candidate
    # behaviour against these documents, not only against the issue
    # text describing a step toward them. ``()`` (the default, and every
    # existing project, byte-for-byte) declares no target documents.
    review_target_documents: tuple[str, ...] = ()
    # INFRA-605: this project's rehearsal manifest (resumable verification
    # pipeline). Opt-in: ``None`` (the default, and every existing
    # project, byte-for-byte) declares none, and ``tools rehearse plan``
    # then needs ``--manifest``. A relative ``manifest`` resolves against
    # the config root like ``repo_path``.
    rehearsal: RehearsalConfig | None = None

    @model_validator(mode="after")
    def _validate_post_merge_ab(self) -> ProjectConfig:
        """INFRA-551: an A/B regression is routed as a failure of the
        merge's CI ledger row, and a project with no CI authorities has
        no ledger custody to route it through (its rows resolve as
        ``ci_not_configured``), so the pairing is refused at load."""

        if self.post_merge_ab is not None and self.ci == "none":
            raise ValueError(
                "INFRA-551: post_merge_ab requires ci == 'circleci' so an "
                "A/B regression has post-merge CI custody to route through"
            )
        return self

    @model_validator(mode="after")
    def _validate_ci_authorities(self) -> ProjectConfig:
        """Derive or validate ``ci_authorities`` against legacy ``ci``.

        INFRA-333. Every existing reader of ``ci`` (``project.ci ==
        "circleci"``/``"none"`` in ``merge_flow.py``, ``runtime.py`` and
        ``reconcile.py``) uses it to ask exactly one question: is CircleCI
        one of this project's required authorities? So that stays its
        precise, permanent meaning even though ``ci_authorities`` is now
        the real, extensible declaration: ``ci == "circleci"`` iff
        ``"circleci"`` is a declared authority, ``ci == "none"`` iff it is
        not -- regardless of whether ``"github_actions"`` is *also*
        declared. A project whose only authority is GitHub Actions
        therefore declares ``ci: none`` (CircleCI genuinely is not one of
        its authorities) alongside ``ci_authorities: [github_actions]``,
        and every existing CircleCI-specific call site still does exactly
        the right thing by reading ``ci`` alone.

        ``ci_authorities`` left unset (``None``) is derived from ``ci``
        byte-for-byte, so every existing configuration keeps its current
        behavior untouched: ``"circleci"`` -> ``("circleci",)``, ``"none"``
        -> ``()``. When a project declares ``ci_authorities`` explicitly,
        it must agree with ``ci`` under the rule above rather than
        silently overriding or being overridden by it.

        INFRA-333 bounded fix: a non-empty ``ci_authorities`` also
        requires ``ci == "circleci"``, full stop -- a GitHub-only project
        (``ci: none`` + ``ci_authorities: [github_actions]``) is REFUSED
        here rather than loaded. Post-merge custody is not yet
        provider-agnostic: every ``ci_policy(...) == "circleci"`` gate in
        ``reviews.py`` (the ci-pending check, the writer return, the
        settlement call, the merge obligation) and ``reconcile.py``'s
        ``ci_not_configured`` branch is still keyed on the legacy ``ci``
        field alone, so a project that declared only GitHub Actions as an
        authority would settle its review at merge time and silently lose
        post-merge acceptance the moment a GitHub Actions job failed
        after merge. This refusal is removed once custody itself reads
        ``ci_authorities``.
        """

        if self.ci_pre_merge_gate and self.ci != "circleci":
            raise ValueError(
                "INFRA-578: ci_pre_merge_gate holds merges on the CircleCI "
                f"merge ledger, so it requires ci == 'circleci', not "
                f"{self.ci!r}"
            )
        if self.ci_authorities is None:
            self.ci_authorities = ("circleci",) if self.ci == "circleci" else ()
            return self
        if self.ci_authorities and self.ci != "circleci":
            raise ValueError(
                "INFRA-333: ci_authorities "
                f"{self.ci_authorities!r} is non-empty but ci is "
                f"{self.ci!r}; post-merge custody is keyed on the legacy "
                "ci field until custody is provider-agnostic, so a "
                "non-empty ci_authorities requires ci == 'circleci' "
                "for now"
            )
        expected_ci = "circleci" if "circleci" in self.ci_authorities else "none"
        if self.ci != expected_ci:
            raise ValueError(
                f"project ci is {self.ci!r} but ci_authorities is "
                f"{self.ci_authorities!r}; ci must be {expected_ci!r} to "
                "agree on whether circleci is a required authority"
            )
        return self

    @property
    def lead_cwd(self) -> Path:
        """The one canonical managed lead cwd for this project.

        Sol correction c5600e31: bootstrap trust, cmux seat/cell launch,
        rotation, and restart reconciliation must all agree on a single
        directory, or an eligible profile can pass bootstrap against one
        path while the actual Claude seat launches in another — landing
        on the untrusted repository trust prompt. This property is that
        single source of truth: every site that used to read
        ``project.lead_worktree or project.repo_path`` inline, or
        ``project.repo_path`` alone for seat/cell composition, must read
        ``project.lead_cwd`` instead.
        """

        return self.lead_worktree or self.repo_path

    @property
    def effective_short_id(self) -> str:
        """The operator-facing short id used in seat workspace titles
        (INFRA-505), e.g. ``"AO"`` for ``[AO] Builder`` -- the
        configured :attr:`short_id`, or this project's own registered
        alias (:attr:`project_key`) when none was configured.
        """

        return self.short_id or self.project_key or ""

    @property
    def project_worktree_root(self) -> Path:
        """The project's OWN folder -- the one root every checkout this
        project owns is derived under (INFRA-385, renamed INFRA-428).

        This is the canonical name. :attr:`issue_worktree_root` is kept
        as its alias because issue lanes were the first and, until
        INFRA-428 slice B, the only consumer; slice B's review-lane
        checkout (:attr:`review_lane_cwd`) is the second, and slice E's
        live lead checkout will be the third. The folder holds more than
        issue lanes now, so the name that says "issue" is the alias and
        the name that says "project" is the property.

        ``worktree_root`` unset falls back to :attr:`legacy_issue_worktree_root`
        (``repo_path.parent``) -- the exact derivation every issue lane
        used before this property existed, so every project without an
        explicit ``worktree_root`` keeps landing new issue worktrees in
        the same place, byte-for-byte. Every production derivation site
        (``worktrees.dedicated_issue_path`` and its callers) reads THIS
        property, never ``repo_path.parent`` directly.

        INFRA-428: when a root IS configured, this is
        ``<worktree_root>/<project_key>`` -- the project's own folder
        under the shared harness worktrees root, which is also where
        the review lane checkout and the live lead checkout land
        (slices B and E). The alias is appended here rather than left
        to the operator because ``dedicated_issue_path`` derives the
        directory NAME from ``repo_path.name`` alone: three projects on
        this host share one ``repo_path``, so the name is identical for
        them and only the parent can tell their lanes apart. Appending
        the alias makes that parent distinct for any two aliases that
        are PLAIN PATH SEGMENTS, so the natural configuration -- every
        project naming the same shared root -- can no longer make two
        projects collide. The claim is bounded on purpose: the alias is
        joined as a path segment and nothing normalises it, so two
        aliases that differ textually but traverse to one directory
        (``ao`` and ``other/../ao``) still resolve to a single lane.
        That is a self-inflicted operator typo with no live consequence,
        and closing it would mean a new load-time refusal on the alias
        shape, which this slice deliberately does not add. What IS
        closed is the invariant that matters: ``load_settings`` runs
        :func:`validate_worktree_root_disjoint_from_repo_path` against
        the path derived HERE, not against the bare configured root, so
        a traversing alias cannot land a lane inside ``repo_path``. The
        derived directory name is still untouched, so a relocation
        stays a pure parent change and never a rename.

        ``project_key`` unset returns the configured root unchanged,
        exactly as INFRA-385 shipped it. No LOADED configuration can
        reach that branch: :func:`load_settings` is the only site in
        ``src/`` that builds a ``ProjectConfig`` and it always sets the
        key from the registry alias, and no ``model_copy`` or
        dump/reload round-trip drops it. The branch exists so a
        ``ProjectConfig`` constructed DIRECTLY (every such site today is
        in ``tests/``) keeps INFRA-385's exact behaviour.
        """

        if self.worktree_root is None:
            return self.legacy_issue_worktree_root
        if not self.project_key:
            return self.worktree_root
        return self.worktree_root / self.project_key

    @property
    def issue_worktree_root(self) -> Path:
        """Alias of :attr:`project_worktree_root`, kept as the name 43
        call sites in ``src/`` and ``tests/`` already read.

        INFRA-428 slice B: an alias rather than a rename because the
        two names are the same path and always will be -- an issue
        lane's parent IS the project's folder. Renaming 43 sites to
        prove that would be churn; leaving the folder's only name
        saying "issue" while the review lane lands in it would be a
        lie. So the docstring above the canonical property states what
        the folder is, and this one line says the old name still
        reaches it.
        """

        return self.project_worktree_root

    @property
    def review_lane_cwd(self) -> Path:
        """The managed Reviewer's own checkout (INFRA-396, relocated by
        INFRA-428 slice B).

        ``worktree_root`` unset returns ``repo_path`` -- byte-for-byte
        what INFRA-396 shipped and what every Reviewer on this host
        runs in today, so merging this slice moves nothing and creates
        nothing. Once a project configures the shared root, its
        Reviewer's checkout is a sibling of its issue lanes inside the
        project's own folder, named on the same convention
        ``worktrees.dedicated_issue_path`` uses
        (``<repo_path.name>-issue-<ID>`` -> ``<repo_path.name>-review``),
        so ``git worktree list`` reads as one family.

        Deriving it from :attr:`project_worktree_root` rather than from
        ``repo_path`` directly is what keeps the two projects that share
        one ``repo_path`` on this host from deriving one Reviewer
        checkout between them: the project folder is the only segment
        that tells them apart.

        Why an unset root keeps ``repo_path`` instead of deriving a
        sibling unconditionally: the issue's own outcome is that nothing
        project-specific is created at ``~``. ``repo_path.parent`` is
        ``~`` on this host, so an unconditional derivation would create
        exactly the checkout the issue exists to stop. The lane moves
        when, and only when, there is a project folder to move it into.
        """

        if self.worktree_root is None:
            return self.repo_path
        return self.project_worktree_root / f"{self.repo_path.name}-review"

    @property
    def legacy_issue_worktree_root(self) -> Path:
        """The pre-INFRA-385 default issue worktree root, unconditionally.

        Kept distinct from :attr:`issue_worktree_root` so an EXISTING
        lease created before a project's ``worktree_root`` was
        configured -- sitting at the old ``repo_path.parent`` derived
        path -- still validates: ``worktrees.validate_issue_worktree_lease``
        accepts a lease at either this path or the configured
        :attr:`project_worktree_root` path until ``worktree-relocate``
        moves the lane.
        """

        return self.repo_path.parent

    @property
    def scratch_worktree_root(self) -> Path:
        """The project's OWNED root for throwaway scratch checkouts
        (INFRA-428 slice C) -- ``Work/harness/scratch/<project>``.

        A Builder's scratch worktree is not an issue lane: it holds no
        ``worktree_leases`` row and cannot hold one
        (``worktrees.validate_issue_worktree_lease`` requires the path
        to equal ``dedicated_issue_path()``), so it is never derived
        from :attr:`issue_worktree_root`. It gets its own sibling root,
        derived from the SAME configured ``worktree_root`` slice A
        turned on rather than from a second configuration key: the
        shared harness root's ``worktrees`` folder has a ``scratch``
        sibling, and each project owns its own folder underneath it,
        named by the same alias :attr:`issue_worktree_root` uses. So a
        host whose ``worktree_root`` is ``Work/harness/worktrees`` gets
        ``Work/harness/scratch/<project>`` with no further
        configuration, which is the layout INFRA-428 asks for.

        ``worktree_root`` unset (every project on this host today) has
        no shared root to hang a sibling from, so the scratch root
        stays beside the legacy issue root instead --
        ``<repo_path.parent>/<repo_path.name>-scratch/<project>`` --
        the same place, and the same shape, as the legacy
        ``<repo_path.name>-issue-<ID>`` lanes. Configuring
        ``worktree_root`` moves NEW scratch checkouts under the shared
        root; nothing already on disk moves, because nothing durable
        stores this path -- it is re-derived at every call.

        Bounded, like :attr:`issue_worktree_root`'s own claim, and for
        the same reason -- no new load-time refusal is added here. The
        derived root is disjoint from ``repo_path`` for every
        configuration except one exotic shape: a ``repo_path`` that IS
        the derived ``<worktree_root>.parent/scratch`` directory (a
        primary checkout literally named ``scratch``, sitting beside
        the shared worktrees root). Such a scratch checkout would land
        inside the primary checkout. It stays sweepable rather than
        silently permanent -- the untracked sweep hard-excludes
        ``repo_path`` itself, not paths under it -- and an alias-shape
        or layout validator is exactly the new fail-closed state the
        operator rule says not to add for a configuration no host has.
        """

        if self.worktree_root is None:
            base = (
                self.legacy_issue_worktree_root / f"{self.repo_path.name}-scratch"
            )
        else:
            base = self.worktree_root.parent / "scratch"
        if not self.project_key:
            return base
        return base / self.project_key

    @property
    def artifact_root(self) -> Path:
        """The project's OWNED root for ``artifact-dir`` working
        directories (INFRA-558) --
        ``<worktree_root.parent>/artifacts/<project>``.

        A sibling of ``worktree_root``, exactly like
        :attr:`scratch_worktree_root`'s ``.../scratch/<project>`` --
        INFRA-558 correction 1b6bfb08 packet 4: nesting artifacts
        directly under ``worktree_root`` (the predecessor shape) would
        share a directory level with every project's own worktree
        folder, so a project literally keyed ``artifacts`` would
        collide with this root.

        ``worktree_root`` unset (every project on this host today) has
        no shared root to hang a sibling from, so this stays beside the
        legacy issue root instead, on the same
        ``<repo_path.name>-<suffix>`` naming convention
        :attr:`scratch_worktree_root` and :attr:`review_lane_cwd`
        already use --
        ``<repo_path.parent>/<repo_path.name>-artifacts/<project>``.
        """

        if self.worktree_root is None:
            base = (
                self.legacy_issue_worktree_root / f"{self.repo_path.name}-artifacts"
            )
        else:
            base = self.worktree_root.parent / "artifacts"
        if not self.project_key:
            return base
        return base / self.project_key


class LinearStatusIds(BaseModel):
    """Team-specific workflow identifiers for the approved projection states.

    ``Backlog`` (INFRA-349) is the one OPTIONAL SOURCE-only entry: a
    team whose issues are filed into an initial planning state may
    declare that state's id here so it is recognised by exact id rather
    than only by Linear's ``WorkflowState.type``. Declaring it does NOT
    make Backlog a projection target --
    :class:`~hermes_orchestrator.linear.LinearProjection` still has no
    such literal, so Hermes can never move an issue INTO it -- and
    LEAVING IT UNSET is fully supported: an unconfigured planning state
    is still recognised from its workflow-state type (see
    :mod:`hermes_orchestrator.linear`). ``QA`` stays optional for the
    unrelated reason that a team may have no QA state at all.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    backlog: str | None = Field(default=None, alias="Backlog", min_length=1)
    todo: str = Field(alias="Todo", min_length=1)
    in_development: str = Field(alias="In Development", min_length=1)
    review: str = Field(alias="Review", min_length=1)
    qa: str | None = Field(default=None, alias="QA", min_length=1)
    done: str = Field(alias="Done", min_length=1)

    def as_mapping(self) -> dict[str, str]:
        """Return the exact public workflow labels consumed by LinearProjection."""

        statuses = {
            "Todo": self.todo,
            "In Development": self.in_development,
            "Review": self.review,
            "Done": self.done,
        }
        if self.qa is not None:
            statuses["QA"] = self.qa
        if self.backlog is not None:
            statuses["Backlog"] = self.backlog
        return statuses


class LinearTeamConfig(BaseModel):
    """One registered Linear team's immutable routing identifiers."""

    model_config = ConfigDict(extra="forbid")

    team_id: str = Field(min_length=1)
    status_ids: LinearStatusIds


class LinearRuntimeConfig(BaseModel):
    """Non-secret Linear routing used only by an active local runtime."""

    model_config = ConfigDict(extra="forbid")

    assignee_ids: dict[Literal["operator", "ryan"], NonEmptyId] = Field(
        min_length=2,
        max_length=2,
    )
    teams: dict[str, LinearTeamConfig] = Field(min_length=1)


class HermesWakeTarget(BaseModel):
    """Where and how a committed lead terminal wake is routed.

    ``kind == "command"`` keeps the legacy behavior: ``wake_command``
    (declared on :class:`HermesRuntimeConfig`) is executed once per wake
    with its orchestration metadata as JSON on stdin, and exit status
    zero is the only acceptance signal -- no durable ack from the
    consumer is possible, so ``require_ack`` is meaningless for this
    kind and stays byte-compatible at ``False`` when resolved from a
    bare legacy ``wake_command``.

    ``kind == "orchestrator-surface"`` routes to the live Nous Hermes
    Agent session in the Orchestrator workspace's lower (Hermes) pane
    (see ``orchestrator_workspace.hermes_pane_command``). Delivery is
    proven, not assumed: the transport typing the envelope only proves
    the packet reached a live pane, never that the consumer resumed --
    so ``require_ack`` defaults to ``True`` here, holding the wake in
    the ``signaled`` state (see ``lead_wakes``) until the consumer's own
    ``ack_wake`` command durably confirms delivery. ``resignal_after_seconds``
    bounds how long a signaled-but-unacknowledged wake waits before the
    supervisor retypes the envelope, repairing a missed delivery without
    a wake storm. ``session_name`` names the durable Hermes session the
    envelope must land in; left unset, it defaults to the lifecycle's
    own configured Hermes session name at wiring time.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["command", "orchestrator-surface"]
    session_name: str | None = None
    require_ack: bool = True
    resignal_after_seconds: int = Field(default=300, ge=30)

    @model_validator(mode="after")
    def _validate_session_name(self) -> HermesWakeTarget:
        if self.session_name is not None and _SESSION_NAME.fullmatch(
            self.session_name
        ) is None:
            raise ValueError(
                "wake_target.session_name must be one bounded token"
            )
        return self


class HermesRuntimeConfig(BaseModel):
    """Direct Hermes wake delivery for the production daemon.

    ``wake_command`` is executed once per committed lead terminal wake with
    the wake's orchestration metadata as JSON on stdin (``command`` wake
    target only); ``wake_id`` is the consumer's idempotency key and exit
    status zero is the only acceptance signal. Without this file the
    daemon leaves wakes on the ``pending_wakes``/``ack_wake`` fallback
    surface.

    ``wake_target`` selects and configures the routing kind (see
    :class:`HermesWakeTarget`). When absent but ``wake_command`` is set,
    it resolves to a legacy ``command`` target with ``require_ack=False``
    so existing deployments are byte-compatible; a ``command`` target
    (explicit or resolved) always requires ``wake_command``.
    """

    model_config = ConfigDict(extra="forbid")

    wake_command: list[NonEmptyId] | None = Field(default=None, min_length=1)
    wake_target: HermesWakeTarget | None = None

    @model_validator(mode="after")
    def _resolve_wake_target(self) -> HermesRuntimeConfig:
        if self.wake_target is None:
            if not self.wake_command:
                raise ValueError(
                    "hermes config requires either wake_command or "
                    "wake_target"
                )
            self.wake_target = HermesWakeTarget(
                kind="command", require_ack=False
            )
        elif self.wake_target.kind == "command" and not self.wake_command:
            raise ValueError(
                "wake_target kind 'command' requires wake_command"
            )
        return self


class CmuxRuntimeConfig(BaseModel):
    """Optional cmux terminal visibility for the production daemon.

    ``cli`` is the argv prefix of the bundled cmux CLI. Presence of
    ``config/cmux.yaml`` enables durable workspace/surface bindings and
    metadata-only status publication; without it the orchestrator runs
    with no terminal visibility at all. The socket password never appears
    here — it is read from the Keychain at call time.
    """

    model_config = ConfigDict(extra="forbid")

    cli: list[NonEmptyId] = Field(min_length=1)
    # Classic seats run each lead as the native interactive Claude TUI
    # inside its own cmux surface; the daemon then launches no
    # -p/stream-JSON shadow process for it.
    classic_leads: bool = True


class ResourcePolicy(BaseModel):
    """Resource thresholds; null values keep admission observation-only."""

    model_config = ConfigDict(extra="forbid")

    calibrated: bool = False
    yellow_available_memory_gib: float | None = Field(default=None, gt=0)
    red_available_memory_gib: float | None = Field(default=None, gt=0)
    yellow_available_disk_gib: float | None = Field(default=None, gt=0)
    red_available_disk_gib: float | None = Field(default=None, gt=0)
    yellow_swap_growth_gib_per_hour: float | None = Field(default=None, gt=0)
    yellow_load_ratio: float | None = Field(default=None, gt=0)
    hysteresis_samples: int = Field(default=2, ge=1, le=20)
    #: INFRA-585 S5: when the latest FRESH disk sample reads at or below
    #: ``yellow_available_disk_gib``, the daemon's maintenance tick runs
    #: an extra bounded, backoff-blind worktree/checkout/runtime reclaim
    #: pass (``_run_disk_reclaim_pass`` in ``cli.py``) instead of waiting
    #: for the ordinary sweep's own backoff schedule to catch up. ``False``
    #: disables ONLY that automatic pass; ``worktree-cleanup --now`` still
    #: runs it on demand regardless of this flag.
    reclaim_on_yellow: bool = True
    #: INFRA-610: the free disk heavy jobs need to be admitted at all
    #: (the host's heavy-job floor, 25 GiB). Below it heavy work is
    #: blocked, so reclaim must start ABOVE it, not at the (lower) yellow
    #: floor.
    heavy_job_disk_floor_gib: float = Field(default=25.0, gt=0)
    #: INFRA-610: the same pass also runs EARLY, while free disk is still
    #: above the yellow floor: at or below ``heavy_job_disk_floor_gib +
    #: reclaim_disk_margin_gib`` (35 GiB by default), read from the fresh
    #: sample and independent of the pressure classification, so reclaim
    #: starts before heavy jobs are fenced by their floor rather than
    #: only after. ``0`` triggers at the heavy-job floor itself. Gated by
    #: ``reclaim_on_yellow`` like the floor trigger.
    reclaim_disk_margin_gib: float = Field(default=10.0, ge=0)


class RuntimeRetentionConfig(BaseModel):
    """INFRA-585 S4: how many superseded ``runtimes/<sha>`` generations
    stay on disk once a fresh generation activates.

    Live disk use reached ~152 ``runtimes/<sha>`` directories (~40 GB)
    and ~140 ``checkouts/<sha>`` directories (~35 GB) because nothing
    ever pruned either (INFRA-585 plan, "Deploy retention"). The
    ACTIVE generation is always kept regardless of this value; the
    lower bound of 1 keeps at least the immediately prior generation
    besides it, since ``RuntimeActivator.reactivate`` rolls back to
    that generation's ``runtimes/<sha>`` directory. The upper bound of
    20 mirrors this module's other small bounded-retention fields
    (e.g. ``PolicyConfig.hysteresis_samples`` above) -- generous for any
    real rollback window, never unbounded.
    """

    model_config = ConfigDict(extra="forbid")

    keep_generations: int = Field(default=2, ge=1, le=20)


_COMMAND_CLASS_PATTERN = r"^[a-z][a-z0-9_-]*$"

# INFRA-296 correction 4e219aa4 packet 5: ``allow_inf_nan=False`` (packet
# 6 of the prior correction) rejects NaN and both infinities, but a very
# large *finite* value -- 1e300, 1e308 -- still validates and then
# overflows ``float(value) * _GIB`` to ``inf`` inside
# ``ClassificationBounds.from_policy`` (command_permits.py), which raises
# an unhandled ``OverflowError`` converting that ``inf`` with ``int()``.
# ``_MAX_RSS_GIB`` is a documented, generously large practical ceiling
# (1 PiB of RSS -- no real process tree gets anywhere near it) chosen so
# that ``value * _GIB`` (``_GIB == 1024**3``) never approaches float
# overflow (``_MAX_RSS_GIB * 1024**3 == 2**50`` bytes, far below both
# ``sys.float_info.max`` and the point where a Python float loses
# integral precision at ``2**53``).
_MAX_RSS_GIB = 1_048_576  # 2**20 GiB == 1 PiB


class VerificationClassification(BaseModel):
    """INFRA-296: bounds that classify a verification run by the resource
    it actually used, measured on the holder's descendant process tree
    while a host-wide command permit is held.

    ``heavy_node`` is any tree that spawned a Node/TypeScript/Vitest
    descendant or whose peak RSS exceeded ``heavy_rss_gib``.
    ``python_light`` is a tree with no such descendant, peak RSS at or
    under ``light_rss_gib`` and at most ``light_process_cap`` live
    descendants, whose caller also declared an isolated worktree with
    independent fixtures. Everything else is ``python_other``. The
    bounds only label evidence rows; nothing here relaxes any limit.
    ``min_light_runs`` is the number of measured, correctly-declared
    light runs (with zero heavy incidence among declared-light runs)
    the evidence must show before ``verification_admission:
    resource_classified`` could ever be honoured.
    """

    model_config = ConfigDict(extra="forbid")

    # INFRA-296 correction 77c0baea packet 6: ``gt=0`` alone admits
    # ``float("inf")``, which validates here but overflows the
    # byte conversion in ``ClassificationBounds.from_policy``
    # (``int(float("inf") * _GIB)``), disabling both
    # ``command-permit run`` and ``report``. ``allow_inf_nan=False``
    # rejects NaN and both infinities for these two bounds at this
    # configuration boundary, before that conversion and before the
    # ``_heavy_bound_not_below_light`` ordering check below ever runs.
    #
    # INFRA-296 correction 4e219aa4 packet 5: ``allow_inf_nan=False``
    # alone still admits an enormous *finite* value (``1e300``,
    # ``1e308``) that overflows the very same byte conversion once
    # multiplied by ``_GIB`` -- ``float`` arithmetic, not ``int``,
    # overflows to ``inf`` first, and ``int(inf)`` then raises
    # ``OverflowError``. ``le=_MAX_RSS_GIB`` closes that gap with an
    # explicit, documented finite ceiling well clear of any real RSS
    # value and far below where ``value * _GIB`` could ever approach
    # float overflow.
    light_rss_gib: float = Field(
        default=1.0, gt=0, le=_MAX_RSS_GIB, allow_inf_nan=False
    )
    light_process_cap: int = Field(default=8, ge=1)
    heavy_rss_gib: float = Field(
        default=2.0, gt=0, le=_MAX_RSS_GIB, allow_inf_nan=False
    )
    min_light_runs: int = Field(default=20, ge=1)

    @model_validator(mode="after")
    def _heavy_bound_not_below_light(self) -> VerificationClassification:
        if self.heavy_rss_gib < self.light_rss_gib:
            raise ValueError(
                "heavy_rss_gib must be at least light_rss_gib "
                f"({self.heavy_rss_gib} < {self.light_rss_gib})"
            )
        return self


class ThroughputPolicy(BaseModel):
    """Fable lead throughput policy, as data rather than prose.

    INFRA-215 controls plan Task 2: the contract cap on concurrent
    implementation work and the serialization rule for host-wide
    exclusive command classes (typechecking today) are configuration,
    not something only stated in ``prompts/claude-lead.md``.
    """

    model_config = ConfigDict(extra="forbid")

    #: Active implementation slices per project Implementer. Six is the
    #: contract cap; this field can only narrow it, never widen it.
    max_slices: int = Field(default=6, ge=1, le=6)
    refill_on_child_completion: bool = True
    candidate_cadence: Literal["issue-sized"] = "issue-sized"
    candidate_max_hold_minutes: int = Field(default=60, ge=1)
    lead_context_read: Literal["one-read"] = "one-read"
    child_return: Literal["commit-ready"] = "commit-ready"
    rotate_context_tokens: int = Field(default=250_000, ge=50_000)
    #: Command classes that must serialize host-wide: at most one such
    #: command may run at a time across every seat and child. Entries
    #: are non-empty lowercase identifiers (``typecheck``, not
    #: ``Typecheck`` or ``""``).
    serialized_command_classes: tuple[
        Annotated[str, Field(pattern=_COMMAND_CLASS_PATTERN)], ...
    ] = ("typecheck",)
    #: INFRA-598: the counted ``heavy`` permit class (test suites,
    #: integration runs, migration rehearsals, builds) admits at most this
    #: many concurrent holders per seat -- a lead session plus every child
    #: it launched. A typecheck stays host-wide exclusive above AND also
    #: counts toward this same per-seat cap: acquiring it takes one of
    #: these slots first, then its own exclusive lock.
    seat_heavy_slots: int = Field(default=2, ge=1, le=16)
    #: INFRA-296: how verification permits admit work. ``serialized`` is
    #: the current behaviour (one holder per command class host-wide).
    #: ``resource_classified`` is the future policy that would admit
    #: independent lightweight Python checks concurrently; requesting it
    #: is REFUSED with a typed reason (``command_permits.evaluate_admission``)
    #: until the permit evidence ledger shows
    #: ``verification_classification.min_light_runs`` measured light runs
    #: with zero heavy incidence, and even then this runtime still
    #: serializes -- the relaxed behaviour is not implemented.
    verification_admission: Literal["serialized", "resource_classified"] = (
        "serialized"
    )
    verification_classification: VerificationClassification = (
        VerificationClassification()
    )

    # PR2 efficiency findings (INFRA-215 comment 93bddd6a, 2026-09-07):
    # reported observations and proposals from a user, not verified
    # benchmarks. Each field is one variable, retained only once measured
    # per docs/superpowers/plans/2026-09-06-pr2-throughput-experiments.md.

    #: Test concurrency (e.g. Vitest workers), independent of
    #: ``serialized_command_classes``: a serialized class such as
    #: ``typecheck`` still runs one at a time host-wide even when test
    #: workers run concurrently.
    test_worker_cap: int = Field(default=4, ge=1, le=16)
    #: Each lane requests the host-wide serialized-command permit after its
    #: own edits, runs its own check, and fixes its own failures before
    #: returning commit-ready, instead of accumulating a repair lane.
    typecheck_ownership: Literal["producing-lane"] = "producing-lane"
    #: Lane briefs require at least one helper test that runs the real
    #: projection/application against a schema-shaped fixture rather than
    #: a mock that can hide a missing id, a missing Date field, or an
    #: identical-identity linkage mismatch.
    fixture_realism: Literal["schema-shaped"] = "schema-shaped"
    #: Shared-file or otherwise coupled edits get one owner in fewer,
    #: larger slices; independent-file work stays concurrent.
    coupled_edits: Literal["single-owner"] = "single-owner"
    #: Formatters run against explicit files only, never a directory.
    formatting_scope: Literal["explicit-files"] = "explicit-files"
    #: How the rehearsal database is prepared for a run: restoring the
    #: full dump (current default) or cloning a pristine template
    #: (``CREATE DATABASE ... TEMPLATE``), proposed but unmeasured.
    rehearsal_database: Literal["restore", "template-clone"] = "restore"


class ProjectExperiment(BaseModel):
    """One project's configured experiment/variant cohort (INFRA-215).

    The durable, validated replacement for a test-only injectable
    callback: ``LiveAttributionSource.experiment_for``
    (``attribution_source.py``) resolves a project's live cohort from
    exactly this configured data, failing closed rather than guessing
    when the data cannot be trusted.

    ``experiment_id``/``variant_id`` are non-empty bounded tokens (the
    same grammar as ``HermesWakeTarget.session_name``). The reserved
    ordinary cohort (``"ordinary"``/``"baseline"``) names the explicit
    no-experiment case everywhere else in the system and can never
    itself be configured here -- a candidate's provenance/attribution
    already uses those exact strings to mean "no experiment is
    running," so a configured experiment claiming either one would be
    silently indistinguishable from having no experiment at all.
    """

    model_config = ConfigDict(extra="forbid")

    experiment_id: str = Field(pattern=_EXPERIMENT_ID_PATTERN)
    variant_id: str = Field(pattern=_EXPERIMENT_ID_PATTERN)

    @model_validator(mode="after")
    def _reject_reserved_ordinary_ids(self) -> ProjectExperiment:
        if self.experiment_id == _RESERVED_ORDINARY_EXPERIMENT_ID:
            raise ValueError(
                f"experiment_id {self.experiment_id!r} is reserved for "
                "the ordinary (no-experiment) cohort and cannot be "
                "configured as an experiment"
            )
        if self.variant_id == _RESERVED_ORDINARY_VARIANT_ID:
            raise ValueError(
                f"variant_id {self.variant_id!r} is reserved for the "
                "ordinary (no-experiment) cohort and cannot be "
                "configured as an experiment variant"
            )
        return self


#: ``project_key -> ProjectExperiment``. Cross-referenced against
#: ``settings.projects`` at :func:`load_settings` time -- an unknown
#: project key fails the load with a clear error rather than silently
#: configuring a cohort nothing will ever resolve.
ExperimentsConfig = dict[str, ProjectExperiment]


class PolicyConfig(BaseModel):
    """Global orchestration policy."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["observe", "active"] = "observe"
    # INFRA-508: optimistic CI. This was ``Literal[2]``, which made the
    # merge window's capacity un-raisable -- an operator attempt to set
    # it to 8 failed config load outright and had to be reverted. Any
    # positive integer is now accepted; the live value
    # (config/policies.yaml) is the one that actually governs how many
    # merges may sit with unresolved post-merge CI before the window
    # defers the next approved verdict (``ci_window.CiWindow.has_capacity``,
    # the single real merge-window entry point both the ordinary review
    # merge and ``aggregate-pr land`` share).
    max_unresolved_ci_merges: int = Field(default=2, ge=1)
    context_prepare_percent: int = Field(default=70, ge=1, le=100)
    context_rotate_percent: int = Field(default=80, ge=1, le=100)
    max_active_session_hours: int = Field(default=6, ge=1)
    # Context window used to derive the context percentage from the latest
    # assistant usage (input + cache read + cache creation tokens).
    context_window_tokens: int = Field(default=200_000, ge=1_000)
    # INFRA-436: the context ceiling every managed lead seat launches
    # under, carried as ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` so Claude
    # Code auto-summarizes at that size instead of at the top of its
    # 1M window. Measured 2026-09-22 (docs/infra-436-diagnosis.md):
    # leads averaged 479,037 tokens of context on EVERY message -- 61%
    # of the fleet's cache reads -- because the only ceiling in force
    # was the model's own, and the mean context of a sawtooth is the
    # midpoint of its floor and its ceiling. The default is
    # ``context_window_tokens`` (200,000) -- see
    # ``cmux.DEFAULT_LEAD_CONTEXT_CEILING_TOKENS`` for why it is that
    # and not ``x context_rotate_percent``.
    #
    # The bounds are Claude Code's OWN admissible range (100k-1M), not
    # a defensive invention: outside it the binary does not refuse, it
    # silently means something else -- it clamps a sub-100k value UP to
    # 100,000, and a value too wide to compose as one token launches
    # with no ceiling at all. A configuration here therefore either
    # means what it says or fails the load.
    #
    # ``0`` disables it: the launch then carries no ceiling token at
    # all and stores the command it always did. That is the supported
    # way to clear this -- the environment variable takes precedence
    # over the in-pane ``/autocompact``, so an operator inside the pane
    # cannot raise it back without a relaunch.
    lead_context_ceiling_tokens: int = Field(
        default=DEFAULT_LEAD_CONTEXT_CEILING_TOKENS,
        ge=0,
        le=MAX_LEAD_CONTEXT_CEILING_TOKENS,
    )
    stall_consultations_before_automation: Literal[2] = 2
    resource_sample_retention_hours: int = Field(default=24, ge=1, le=168)
    # INFRA-199 Finding 2: the idle-boundary dispatcher must never
    # authorize new work from a resource sample it cannot trust as
    # current. Samples persist for `resource_sample_retention_hours`
    # (hours), but the daemon's own sampling tick runs every tens of
    # seconds, so a bound of a few minutes is the tight, tunable MVP
    # freshness policy: comfortably longer than one tick, far shorter
    # than the retention window.
    resource_sample_freshness_minutes: int = Field(default=5, ge=1, le=60)
    # INFRA-585: how long a nominated scratch checkout whose HEAD is still
    # the head it was created at stays protected. Past the window, an
    # unchanged start head is retention evidence on its own (nothing was
    # ever committed there), so the cleanup sweep may reclaim it.
    scratch_start_head_window_minutes: int = Field(default=60, ge=1, le=10080)
    # INFRA-593: how long a composed target (claim + lease + ``published``
    # package) may wait for its exact-session ACK. Past it the daemon
    # expires the target (``target_expiry``): the assignment is
    # superseded, the claim closed, the lease handed to the custodian, and
    # the still-queued issue dispatches again.
    target_ack_timeout_minutes: int = Field(default=30, ge=1, le=1440)
    # INFRA-255: the production state.db grew from 17 MB to 176 MB
    # because nothing pruned settled channel churn (superseded/closed
    # ``channel_registrations``, their ``channel.closed`` journal
    # entries, settled ``channel_events`` rows, and acknowledged
    # ``channel.reregistered`` maintenance receipts). Mirrors
    # ``resource_sample_retention_hours`` exactly -- same bound (1-168
    # hours, default 24) applied by ``ChannelRetention.sweep`` the same
    # way ``Service.tick`` applies the resource-sample retention.
    channel_retention_hours: int = Field(default=24, ge=1, le=168)
    # Rows deleted per table per sweep. A 180k-row backlog must drain
    # across a handful of ticks rather than hold a single multi-second
    # write lock, so this is bounded well below a size that could stall
    # the daemon's tick cadence.
    channel_retention_batch: int = Field(default=5000, ge=100, le=100_000)
    # INFRA-333 P4: the total CircleCI pipeline-list pages
    # ``ci_window.CiWindow`` may search across ALL settlement attempts for
    # one exact (project_key, merge_sha, provider, branch, revision)
    # identity, once its durable continuation (``CiWindow.
    # lookup_continuation``) lets each attempt resume exactly where the
    # last one's page bound was exhausted instead of restarting at page
    # 1. Generous by default -- ``CircleCiClient``'s own per-attempt bound
    # is already 30 pages (thousands of pipelines) -- so raising this is
    # an explicit operator decision for a branch with a genuinely
    # pathological amount of pipeline history, never a silent default a
    # normal project would ever approach.
    ci_lookup_max_pages: int = Field(default=300, ge=1)
    resource_thresholds: ResourcePolicy = Field(default_factory=ResourcePolicy)
    # INFRA-585 S4: bounded deploy retention. See
    # ``RuntimeRetentionConfig`` for the default and its bounds.
    runtime_retention: RuntimeRetentionConfig = Field(
        default_factory=RuntimeRetentionConfig
    )
    # INFRA-613: the least time a runtime activation's health probe waits
    # for the restarted daemon's ``daemon.started`` before rolling back.
    # The probe waits the recent p95 of measured startups plus a margin
    # (``activation.verify_timeout_for``) but never less than this; with
    # no startup history it waits exactly this. Startup took 60-120s+
    # (INFRA-616), so the old fixed 60s rolled back every activation.
    # At least 300s: a lower floor with no startup history reproduces the
    # original rollback of every activation. At most the 3600s cap on the
    # derived timeout (``activation.APPLY_VERIFY_CAP_SECONDS``).
    activation_verify_floor_seconds: float = Field(
        default=300.0, ge=300.0, le=3600.0
    )
    throughput: ThroughputPolicy = Field(default_factory=ThroughputPolicy)
    # INFRA-215: per-project experiment/variant cohort assignments.
    # Default empty -- with no entries every project resolves to the
    # ordinary (no-experiment) cohort. Project keys are validated
    # against ``settings.projects`` in :func:`load_settings`, not here
    # -- ``PolicyConfig`` alone has no visibility into ``projects.yaml``.
    experiments: ExperimentsConfig = Field(default_factory=dict)
    # INFRA-556 Token S4 (tool offloading): restrict every WORKER seat's
    # Claude Code launch to exactly the MCP servers named in its
    # harness-generated ``--mcp-config channels/<session>.mcp.json`` by
    # adding ``--strict-mcp-config`` to the launch command
    # (``cmux_surfaces.classic_channel_command``).
    #
    # This field replaces an earlier ``worker_mcp_exclusions: tuple[str,
    # ...]`` attempt (a filter over ``config/mcp.yaml``'s
    # ``standard_mcp_servers`` before it merged into the generated MCP
    # config) that turned out to be a no-op in the live deployment:
    # ``config/mcp.yaml`` never declares ``notion`` at all, and the
    # live ``channels/*.mcp.json`` files list only ``harness-control``.
    # Notion reaches every worker seat (and every implementer child,
    # which inherits its parent lead's already-launched process) from
    # the operator profile's USER-scope Claude Code config
    # (``~/.claude-max-c/.claude.json``'s ``mcpServers``), which
    # ``standard_mcp_servers`` filtering never touched. ``--strict-
    # mcp-config`` is the lever that actually reaches that: per
    # ``claude --help``, it restricts the session to only the servers
    # named in the passed ``--mcp-config`` file, ignoring user/project/
    # local-scope MCP configuration entirely.
    #
    # ``harness-control`` is unaffected: it is written directly into
    # the harness-generated ``--mcp-config`` file itself (see
    # ``channel_names.CHANNEL_SERVER_NAME``), so strict mode never
    # drops it. Plugins (``--plugin-dir``/``--plugin-url``, e.g. the
    # fakechat channel plugin) are an entirely separate CLI mechanism
    # from MCP servers and are not affected by ``--strict-mcp-config``
    # either -- see ``docs/infra-556-candidate-notes.md`` for the full
    # verification.
    #
    # Default off: every existing deployment's launch command is
    # unchanged, byte for byte, until an operator opts in. Turning it
    # on is not free: ``channel_trust``'s trust-anchor rotation gate
    # (``_argv_matches_template``) requires an exact token-count match
    # between a captured trust anchor and the seat's next launch argv,
    # so every already-trusted worker seat's first rotation/restart
    # after this flips on will see one more token than its anchor and
    # hit a one-time ``TrustRefused`` re-trust, by design -- see the
    # candidate notes for detail. This field does not affect the
    # Coordinator at all: its seat launch
    # (``orchestrator_workspace.claude_coordinator_pane_command``)
    # composes a plain ``claude ...`` command with no ``--mcp-config``
    # flag at all, so ``classic_channel_command`` (the only place this
    # flag is threaded) is never in its call path.
    worker_strict_mcp_config: bool = False
    # INFRA-553 Token S1 ("handoff log + clean restart at boundaries
    # instead of mid-task auto-compact"): INFRA-436's
    # ``lead_context_ceiling_tokens`` already reaches every
    # ``CmuxLeadSeater``-managed seat -- the Builder/implementer lead,
    # the harness lead -- and, because the ceiling is carried as the
    # PROCESS-WIDE ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` environment
    # variable, their children too. It does NOT reach the Coordinator:
    # a claude-code-runtime Coordinator seat launches through a wholly
    # separate boundary
    # (``orchestrator_workspace.claude_coordinator_pane_command``, the
    # same one ``worker_strict_mcp_config``'s own comment above notes
    # composes no ``--mcp-config`` either) that today composes only
    # ``CLAUDE_CONFIG_DIR`` and no ceiling at all -- confirmed by
    # ``docs/infra-436-candidate-notes.md``'s own deduction 1 ("The
    # Coordinator is not covered ... a different boundary and a
    # different slice"). That gap is why a Coordinator (and, process-
    # wide, its own children) has been measured launching under a
    # model's native ~1M window and compacting only near it, instead of
    # at the ~200k ceiling the Builder lead already gets.
    #
    # This flag closes exactly that gap: when true, the Coordinator's
    # pane command composes the SAME ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
    # token, at the SAME ``lead_context_ceiling_tokens`` value, through
    # the SAME grammar (``cmux.auto_compact_window_token``) INFRA-436
    # already shipped and tested. There is no separate numeric field:
    # one flag, one already-reviewed ceiling value.
    #
    # A distinct MODEL ALIAS (e.g. plain ``opus`` in place of an
    # extended-context ``opus[1m]``) was also considered, since Claude
    # Code's own alias resolution is what actually puts a seat on a 1M-
    # context model in the first place. It is not available here: every
    # ``--model`` value this harness ever composes (Builder, Coordinator
    # alike) already passes through a bounded bare-token grammar --
    # ``launch_packages.MODEL_PATTERN`` / ``cmux_surfaces.
    # _MODEL_VALUE_PATTERN`` / this module's own
    # ``_MODEL_OR_PROVIDER_TOKEN`` -- that admits only
    # ``[A-Za-z0-9._-]``, so a ``[1m]``-suffixed literal could never be
    # threaded through any of them; the configured model tier is
    # already the bare ``opus`` alias (``config/model-tiers.yaml``,
    # ``config/roles.yaml``). The auto-compact ceiling is the only lever
    # this harness's launch grammar can actually pull, and the ticket's
    # own framing accepts either.
    #
    # Default off: every existing deployment's Coordinator pane command
    # is unchanged, byte for byte, until an operator opts in -- and no
    # committed config yaml sets it. Rollback: set this back to
    # ``False`` (equivalently, set ``lead_context_ceiling_tokens: 0``,
    # which clears the composed token for every seat this policy
    # reaches, Coordinator included) and relaunch the seat -- the
    # ceiling is read once at process start, so a change here never
    # touches an already-running Coordinator until its next launch,
    # exactly as INFRA-436 already established for the Builder lead.
    coordinator_context_ceiling: bool = False
    # INFRA-579 S10: the daemon's role-drift reconciler
    # (``role_drift_reconcile.RoleDriftReconciler``), which relaunches a
    # Builder or Reviewer seat whose runtime/model/provider/role-package
    # drifted from ``config/roles.yaml``. Opt-in PER PROJECT (operator
    # decision S10): the project keys listed here are reconciled; every
    # other project gets no reconciler write and no launch, and ``roles
    # status`` only REPORTS its drift, as before. Default ``[]`` (off
    # everywhere). ``false`` is accepted as ``[]``; ``true`` is refused
    # (it would opt every project in at once). Rollback: drop the project
    # from the list; an episode left open stays in the journal (``roles
    # status`` still shows it) and is resumed or superseded when the
    # project is listed again, and a merger-switch fence it left on the
    # reviewer channel is released by the next daemon tick
    # (``role_drift_reconcile.release_switch_fence``).
    role_drift_reconcile: tuple[str, ...] = ()

    @field_validator("role_drift_reconcile", mode="before")
    @classmethod
    def _role_drift_reconcile_projects(cls, value: object) -> object:
        if value is False or value is None:
            return ()
        if value is True:
            raise ValueError(
                "role_drift_reconcile is opt-in per project: list the project "
                "keys to reconcile (e.g. role_drift_reconcile: [demo]), not true"
            )
        return value

    @model_validator(mode="after")
    def _reject_a_ceiling_the_binary_would_not_honour(self) -> PolicyConfig:
        # INFRA-436: the other half of the field's bound. ``0``
        # (disabled) and anything from the minimum up are meant
        # literally; a positive value BELOW it is not -- Claude Code
        # raises it to the minimum, so a 50,000 ceiling would be a
        # 100,000 cap while the settings file says 50,000.
        ceiling = self.lead_context_ceiling_tokens
        if 0 < ceiling < MIN_LEAD_CONTEXT_CEILING_TOKENS:
            raise ValueError(
                f"lead_context_ceiling_tokens {ceiling} is below "
                f"{MIN_LEAD_CONTEXT_CEILING_TOKENS}, the smallest context "
                "ceiling Claude Code honours -- it would silently be raised "
                f"to {MIN_LEAD_CONTEXT_CEILING_TOKENS}. Use 0 to disable the "
                "ceiling, or a value in "
                f"{MIN_LEAD_CONTEXT_CEILING_TOKENS}-"
                f"{MAX_LEAD_CONTEXT_CEILING_TOKENS}"
            )
        return self


class Settings(BaseModel):
    """Complete validated configuration used by the service."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    repo_root: Path
    state_dir: Path
    projects: dict[str, ProjectConfig]
    policy: PolicyConfig
    linear: LinearRuntimeConfig | None = None
    hermes: HermesRuntimeConfig | None = None
    cmux: CmuxRuntimeConfig | None = None
    # Neutral role bindings (spec 2026-09-06-role-runtime-experimentation-
    # design): with no config/roles.yaml the legacy Hermes + Claude Code +
    # Codex deployment resolves unchanged through the compatibility facade.
    roles: RoleBindingsConfig = Field(default_factory=RoleBindingsConfig)
    # INFRA-254: the declarative version-2 topology ``roles`` above was
    # adapted from, when ``config/roles.yaml`` declares ``version: 2``.
    # ``None`` for a legacy (or absent) roles file -- ``roles`` alone
    # keeps resolving runtime behavior unchanged either way.
    topology: DesiredTopology | None = None
    # INFRA-254 production correction (2026-09-07 21:20Z incident): set
    # whenever a version-2 ``config/roles.yaml`` fails
    # ``role_topology.load_topology`` -- every diagnostic joined together,
    # never truncated. ``load_settings`` never raises for this case (it
    # would take the daemon down on a bad topology deploy); it instead
    # falls back to legacy defaults (``roles`` stays the untouched
    # ``RoleBindingsConfig()`` and ``topology`` stays ``None``) and
    # records the failure here so ``roles validate``/``roles status`` and
    # the dashboard can surface it loudly instead of silently swallowing
    # it. ``None`` whenever the topology loaded cleanly (or there was
    # none to load).
    topology_error: str | None = None
    # INFRA-287: the configured Coordinator workspace identity, derived
    # from the ``workspace:`` block on the global orchestrator
    # template(s) of a cleanly loaded version-2 topology (see
    # ``load_settings``). ``None`` for a legacy (version-1) roles file,
    # an absent roles file, or a version-2 topology whose orchestrator
    # template(s) declare no ``workspace:`` block.
    # ``coordinator_identity.resolve_coordinator_identity`` is the ONLY
    # place either launch boundary (the daemon's ``runtime.open_runtime``
    # or the manual ``orchestrator-workspace ensure|smoke`` CLI command)
    # derives the identity from this field.
    coordinator_workspace: WorkspaceIdentity | None = None
    # INFRA-511: ``config/mcp.yaml``'s ``standard_mcp_servers`` -- the
    # connectors every generated ``channels/<session>.mcp.json`` carries
    # beside ``harness-control``. Empty (the default, and with no file)
    # generates exactly the pre-INFRA-511 config.
    standard_mcp_servers: tuple[StandardMcpServer, ...] = ()
    # INFRA-511: set when ``config/mcp.yaml`` is invalid. Like
    # ``topology_error``, a bad optional connector file never takes the
    # daemon, hooks or restore down: ``standard_mcp_servers`` stays empty
    # (seats launch with harness-control alone) and the value-free
    # diagnostic is surfaced by ``roles status`` and the daemon log.
    standard_mcp_error: str | None = None
    # INFRA-559: ``config/jobs.yaml`` -- the jobs the daemon schedules
    # and the opt-in supervised console. Absent (the default) runs
    # nothing. Like ``standard_mcp_error``, an invalid file never takes
    # the daemon down: ``jobs`` stays empty and the diagnostic is logged.
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    jobs_error: str | None = None
    # INFRA-622: ``config/notifications.yaml`` -- operator notifications
    # off-screen. Absent (the default) sends and writes nothing; an
    # invalid file never takes the daemon down: ``notifications`` stays
    # disabled and the diagnostic is logged.
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    notifications_error: str | None = None


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"configuration root must be a mapping: {path}")
    return loaded


def _reject_secret_like_keys(value: object, location: str = "projects") -> None:
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            key = str(raw_key).lower().replace("-", "_")
            if any(part in key for part in _SECRET_KEY_PARTS):
                raise ValueError(
                    f"secret-like key is not allowed at {location}.{raw_key}"
                )
            _reject_secret_like_keys(child, f"{location}.{raw_key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_secret_like_keys(child, f"{location}[{index}]")


# INFRA-254: the fallback known-tier list, used when a config root's
# ``config/model-tiers.yaml`` is absent or unparseable, so a topology
# known-list lookup never fails closed over an unrelated file.
# INFRA-476: it is now ``model_tiers.KNOWN_TIER_NAMES`` -- the tier names
# the runtime itself recognizes -- rather than a second hand-maintained
# literal. A config root with no tier file therefore still admits every
# tier a launch can actually name (``opus`` included); a root that HAS a
# readable file is still judged by that file alone.
_DEFAULT_TOPOLOGY_TIER_NAMES: tuple[str, ...] = KNOWN_TIER_NAMES


def known_projects_from_file(path: Path) -> tuple[str, ...]:
    """The project aliases a ``projects.yaml``-shaped file registers.

    Parses ``path`` the same way :func:`load_settings` parses
    ``config/projects.yaml`` to derive ``known_projects`` -- used by
    ``roles validate --projects-file`` so an operator can check a
    candidate role topology against an explicit (for example
    production-shaped) project registry, not only the live one under
    ``repo_root``.
    """

    document = _read_yaml(path)
    project_values = document.get("projects", {})
    if not isinstance(project_values, dict):
        raise ValueError(f"projects must be a mapping: {path}")
    return tuple(project_values)


def _topology_known_projects(resolved_root: Path) -> tuple[str, ...]:
    config_dir = resolved_root / "config"
    projects_path = config_dir / "projects.yaml"
    if not projects_path.exists():
        projects_path = config_dir / "projects.example.yaml"
    if not projects_path.exists():
        return ()
    try:
        return known_projects_from_file(projects_path)
    except (OSError, ValueError):
        # Same fail-open posture as ``_topology_known_tiers`` above: a
        # broken *unrelated* file never blocks a topology known-list
        # lookup. ``known_projects_from_file`` itself stays strict for
        # its other caller (``roles validate --projects-file``), where an
        # operator explicitly named this file and a bad shape should be
        # reported, not silently swallowed.
        return ()


def _topology_known_profiles(resolved_root: Path) -> tuple[str, ...]:
    profiles_path = resolved_root / "config" / "profiles.yaml"
    if not profiles_path.exists():
        return ()
    from hermes_orchestrator.profiles import ProfileRegistry

    try:
        registry = ProfileRegistry.load(profiles_path)
    except (OSError, ValueError):
        return ()
    # Every account, Claude or Codex: a template may name either.
    return tuple(sorted(profile.alias for profile in registry.all_profiles))


def _topology_known_tiers(resolved_root: Path) -> tuple[str, ...]:
    tiers_path = resolved_root / "config" / "model-tiers.yaml"
    if not tiers_path.exists():
        return _DEFAULT_TOPOLOGY_TIER_NAMES
    from hermes_orchestrator.model_tiers import load_model_tiers

    try:
        tiers = load_model_tiers(tiers_path)
    except (OSError, ValueError):
        return _DEFAULT_TOPOLOGY_TIER_NAMES
    return tuple(sorted(tiers))


def _topology_known_policies(policy: PolicyConfig) -> tuple[str, ...]:
    # "throughput" names ``PolicyConfig.throughput``; every configured
    # experiment cohort is itself a policy_ref a role template may name.
    cohorts = sorted(
        {experiment.experiment_id for experiment in policy.experiments.values()}
    )
    return ("throughput", *cohorts)


def _topology_known_policy_names(resolved_root: Path) -> tuple[str, ...]:
    config_dir = resolved_root / "config"
    policy_document = _read_yaml(config_dir / "policies.yaml")
    local_policy_path = config_dir / "policies.local.yaml"
    if local_policy_path.exists():
        policy_document.update(_read_yaml(local_policy_path))
    policy = PolicyConfig.model_validate(policy_document)
    return _topology_known_policies(policy)


class TopologyKnownLists(BaseModel):
    """The known-value lists ``role_topology.load_topology`` cross-checks.

    Derived independently of ``config/roles.yaml`` itself -- from the
    same projects/policy/profiles/model-tier configuration
    :func:`load_settings` already reads -- so a broken or in-progress
    topology file under review (``roles validate --file``) never
    prevents deriving the exact lists it would be checked against.
    """

    model_config = ConfigDict(frozen=True)

    projects: tuple[str, ...]
    profiles: tuple[str, ...]
    tiers: tuple[str, ...]
    policies: tuple[str, ...]


def topology_known_lists(
    repo_root: Path, *, projects_file: Path | None = None
) -> TopologyKnownLists:
    """Compute the known projects/profiles/tiers/policies for a repo root.

    ``projects_file``, when given, replaces the repo's own
    ``config/projects.yaml`` as the source of ``known_projects`` -- for
    ``roles validate --projects-file``, where an operator validates a
    candidate role topology against an explicit (for example
    production-shaped) project registry rather than the live one. A bad
    ``projects_file`` raises (``OSError``/``ValueError``): the operator
    named it explicitly, so a broken shape should be reported, not
    silently treated as "no known projects".
    """

    resolved_root = repo_root.expanduser().resolve(strict=False)
    projects = (
        known_projects_from_file(projects_file)
        if projects_file is not None
        else _topology_known_projects(resolved_root)
    )
    return TopologyKnownLists(
        projects=projects,
        profiles=_topology_known_profiles(resolved_root),
        tiers=_topology_known_tiers(resolved_root),
        policies=_topology_known_policy_names(resolved_root),
    )


def _coordinator_workspace_from_topology(
    topology: DesiredTopology,
) -> WorkspaceIdentity | None:
    """The configured Coordinator workspace identity a cleanly loaded
    version-2 topology's global orchestrator assignment(s) name
    (INFRA-287).

    ``None`` when no global orchestrator template declares a
    ``workspace:`` block. Raises ``ValueError`` when more than one
    global orchestrator assignment names templates with DIFFERENT
    configured identities -- ambiguity here is never silently resolved
    by picking one. (In practice ``role_topology.load_topology``'s own
    duplicate-ownership check already limits a valid topology to at
    most one global orchestrator assignment, since every ``project:
    null`` assignment must share the single ``(None, "orchestrator")``
    lane-ownership key -- this check stays defensive rather than relying
    on that invariant never changing.)
    """

    orchestrator_assignments = (
        assignment
        for assignment in topology.global_roles()
        if assignment.kind == "orchestrator"
    )
    workspace_identities: set[WorkspaceIdentity] = set()
    for assignment in orchestrator_assignments:
        template = topology.templates.get(assignment.role)
        if template is not None and template.workspace is not None:
            workspace_identities.add(template.workspace)
    if len(workspace_identities) > 1:
        raise ValueError(
            "conflicting configured Coordinator workspace identities: "
            + ", ".join(
                sorted(
                    f"{identity.name}/{identity.session_name}/{identity.title}"
                    for identity in workspace_identities
                )
            )
        )
    if not workspace_identities:
        return None
    return next(iter(workspace_identities))


def validate_worktree_root_disjoint_from_repo_path(
    *, alias: str, repo_path: Path, worktree_root: Path
) -> None:
    """Refuse a ``worktree_root`` equal to, containing, or contained by
    ``repo_path`` (INFRA-385): issue lanes can never be leased at, nest
    inside, or contain the stable primary checkout. It raises
    ``ValueError`` with the same typed messages ``load_settings`` has
    always raised, and is the single place either caller applies the
    invariant -- reused by ``load_settings`` for a project's configured
    ``worktree_root`` and by the ``worktree-relocate`` CLI's
    ``--worktree-root`` override, so neither can bypass the other's
    guard.

    INFRA-385 critique #2 (N4): the comparison is lexical, so both paths
    are RESOLVED here rather than trusted to arrive resolved. An
    absolute configured root never went through ``load_settings``'s
    ``.resolve()`` (only a relative one did), so
    ``/roots/../repo/lanes`` -- or a symlinked root -- read as disjoint
    from ``/repo`` and defeated the invariant.
    """

    repo_path = repo_path.expanduser().resolve(strict=False)
    worktree_root = worktree_root.expanduser().resolve(strict=False)
    if worktree_root == repo_path:
        raise ValueError(
            f"project {alias!r} worktree_root must not equal "
            "repo_path; issue lanes can never be leased at the "
            "stable primary checkout's own path"
        )
    if worktree_root.is_relative_to(repo_path):
        raise ValueError(
            f"project {alias!r} worktree_root must not be inside "
            "repo_path; issue lanes can never nest inside the "
            "stable primary checkout"
        )
    if repo_path.is_relative_to(worktree_root):
        raise ValueError(
            f"project {alias!r} repo_path must not be inside "
            "worktree_root; the stable primary checkout can never "
            "nest inside the configured issue worktree root"
        )


class SettingsLoadError(ValueError):
    """INFRA-481: the configuration under one repo_root failed to load.

    Still a :class:`ValueError` -- every fail-closed branch in
    :func:`load_settings` keeps refusing exactly as before, and existing
    ``except ValueError`` callers are unchanged. It carries the repo_root
    so the CLI entry can print ONE named refusal line instead of a
    traceback (see ``cli.main``).
    """

    def __init__(self, repo_root: Path, detail: str) -> None:
        super().__init__(f"repo_root {repo_root}: {detail}")
        self.repo_root = repo_root
        self.detail = detail


_UNKNOWN_PROJECT_PATTERN = re.compile(r"unknown project '([^']+)'")


def _workspace_topology_refusal(resolved_root: Path, topology_error: str) -> str:
    """The INFRA-287 fail-closed message, naming what to change.

    INFRA-481: when the topology failed because ``config/roles.yaml``
    assigns projects ``config/projects.yaml`` does not declare, say so
    plainly -- the file pair, the unknown keys and the edit that clears
    it -- before the raw diagnostics.
    """

    # Through command_names: bare ``harness`` is the bring-up script,
    # which restarts the orchestrator (INFRA-394).
    from hermes_orchestrator.command_names import render

    check = f"`{render('roles', 'validate', '--repo-root', str(resolved_root))}`"
    unknown = sorted(set(_UNKNOWN_PROJECT_PATTERN.findall(topology_error)))
    if unknown:
        remedy = (
            f"config/roles.yaml assigns project(s) {', '.join(unknown)} that "
            "config/projects.yaml does not declare; declare them in "
            "config/projects.yaml or remove their assignments from "
            f"config/roles.yaml, then check with {check}"
        )
    else:
        remedy = f"fix config/roles.yaml, then check with {check}"
    return (
        "config/roles.yaml declares a Coordinator workspace identity but "
        f"the topology failed to load: {remedy} (diagnostics: {topology_error})"
    )


def default_state_dir() -> Path:
    """The state directory when nothing names one: THE one spelling of it.

    INFRA-582: ``load_settings``, ``paths.resolve`` and the CLI's
    pre-settings boundaries all read this, never a copy of their own.
    Evaluated per call so ``HOME`` is read at use, not at import.
    """

    return Path.home() / ".local" / "share" / "hermes-orchestrator"


def load_settings(repo_root: Path, state_dir: Path | None = None) -> Settings:
    """Load repository configuration without creating runtime directories.

    Any configuration failure raises :class:`SettingsLoadError` (a
    ``ValueError``) naming the repo_root (INFRA-481).
    """

    try:
        return _load_settings(repo_root, state_dir)
    except SettingsLoadError:
        raise
    except (ValueError, yaml.YAMLError) as error:
        raise SettingsLoadError(
            repo_root.expanduser().resolve(strict=False), str(error)
        ) from error


def _load_settings(repo_root: Path, state_dir: Path | None) -> Settings:
    resolved_root = repo_root.expanduser().resolve(strict=False)
    config_dir = resolved_root / "config"
    projects_path = config_dir / "projects.yaml"
    if not projects_path.exists():
        projects_path = config_dir / "projects.example.yaml"

    projects_document = _read_yaml(projects_path)
    project_values = projects_document.get("projects", {})
    if not isinstance(project_values, dict):
        raise ValueError("projects must be a mapping")
    _reject_secret_like_keys(project_values)

    policy_document = _read_yaml(config_dir / "policies.yaml")
    local_policy_path = config_dir / "policies.local.yaml"
    if local_policy_path.exists():
        policy_document.update(_read_yaml(local_policy_path))
    policy = PolicyConfig.model_validate(policy_document)

    hermes_path = config_dir / "hermes.yaml"
    hermes = (
        HermesRuntimeConfig.model_validate(_read_yaml(hermes_path))
        if hermes_path.exists()
        else None
    )

    cmux_path = config_dir / "cmux.yaml"
    cmux = (
        CmuxRuntimeConfig.model_validate(_read_yaml(cmux_path))
        if cmux_path.exists()
        else None
    )

    standard_mcp_error: str | None = None
    try:
        standard_mcp_servers = load_standard_mcp_servers(config_dir)
    except StandardMcpConfigError as error:
        standard_mcp_servers = ()
        standard_mcp_error = str(error)

    jobs_error: str | None = None
    try:
        jobs = load_jobs_config(config_dir)
    except JobsConfigError as error:
        jobs = JobsConfig()
        jobs_error = str(error)

    notifications_error: str | None = None
    try:
        notifications = load_notifications_config(config_dir)
    except NotificationsConfigError as error:
        notifications = NotificationsConfig()
        notifications_error = str(error)

    linear_path = config_dir / "linear.yaml"
    linear = (
        LinearRuntimeConfig.model_validate(_read_yaml(linear_path))
        if linear_path.exists()
        else None
    )
    if policy.mode == "active" and linear is None:
        raise ValueError("active mode requires config/linear.yaml")

    projects: dict[str, ProjectConfig] = {}
    for alias, project in project_values.items():
        validated = ProjectConfig.model_validate(project)
        # INFRA-428: the registry key is the project's identity, and it
        # is the only thing that distinguishes projects sharing one
        # ``repo_path``. Set it unconditionally from the mapping key so
        # a stray ``project_key:`` in YAML is overwritten rather than
        # refused, and so no project can ever be loaded without one.
        validated = validated.model_copy(update={"project_key": alias})
        if not validated.repo_path.is_absolute():
            validated = validated.model_copy(
                update={
                    "repo_path": (resolved_root / validated.repo_path).resolve(
                        strict=False
                    )
                }
            )
        if (
            validated.worktree_recovery_archive_dir is not None
            and not validated.worktree_recovery_archive_dir.is_absolute()
        ):
            validated = validated.model_copy(
                update={
                    "worktree_recovery_archive_dir": (
                        resolved_root / validated.worktree_recovery_archive_dir
                    ).resolve(strict=False)
                }
            )
        ab = validated.post_merge_ab
        if ab is not None:
            # INFRA-551: the dedicated A/B checkout, resolved like
            # ``repo_path``. The any-project check after the loop keeps
            # it out of every ``repo_path``.
            ab_checkout = (resolved_root / ab.checkout.expanduser()).resolve(
                strict=False
            )
            validated = validated.model_copy(
                update={
                    "post_merge_ab": ab.model_copy(update={"checkout": ab_checkout})
                }
            )
        if validated.rehearsal is not None:
            # INFRA-605: the rehearsal manifest, resolved like ``repo_path``.
            manifest_path = (
                resolved_root / validated.rehearsal.manifest.expanduser()
            ).resolve(strict=False)
            validated = validated.model_copy(
                update={
                    "rehearsal": validated.rehearsal.model_copy(
                        update={"manifest": manifest_path}
                    )
                }
            )
        if validated.worktree_root is not None:
            # INFRA-385: a relative ``worktree_root`` is resolved against
            # the config root exactly like ``repo_path`` above.
            # A relative root resolves against the config root; an
            # absolute one wins the join and is resolved on its own.
            # Either way the stored value is absolute and resolved, so
            # every derivation site and the disjointness check below see
            # the same canonical path (INFRA-385 critique #2, N4).
            resolved_worktree_root = (
                resolved_root / validated.worktree_root.expanduser()
            ).resolve(strict=False)
            validated = validated.model_copy(
                update={"worktree_root": resolved_worktree_root}
            )
            # INFRA-428: validate the root production actually derives
            # from, ``<worktree_root>/<project_key>``, not the bare
            # configured root. The alias is joined as a path segment and
            # nothing normalises it, so an alias containing ``..`` can
            # push the derived root back INSIDE ``repo_path`` while the
            # configured root reads as disjoint -- defeating the one
            # invariant this validator exists to hold. Pointing the
            # EXISTING check at the real path closes that without adding
            # a check: ``project_key`` is set above, and the stored
            # ``worktree_root`` is already absolute and resolved, so
            # ``issue_worktree_root`` is too.
            validate_worktree_root_disjoint_from_repo_path(
                alias=alias,
                repo_path=validated.repo_path,
                worktree_root=validated.issue_worktree_root,
            )
        if (validated.repo_path / ".git").is_file():
            # A linked git worktree keeps `.git` as a file pointing at
            # the primary repository; that is exactly the checkout that
            # issue cleanup later removes. Every durable consumer of
            # this path — lead cwd, cmux workspace cwd, process-lease
            # cwd, resource sampling — must stay anchored to the stable
            # primary checkout, so a worktree path fails closed here.
            raise ValueError(
                f"project {alias!r} repo_path resolves to a linked git "
                "worktree; configure the stable primary checkout"
            )
        projects[alias] = validated
    # INFRA-551: the A/B checkout is force-checked-out and cleaned on
    # every run, so it may not be ANY project's repo_path nor lie inside
    # one (a folder in another repository would have git act on the
    # enclosing tree). Checked after the loop: every repo_path is known.
    for alias, project in projects.items():
        if project.post_merge_ab is None:
            continue
        ab_checkout = project.post_merge_ab.checkout
        for other_alias, other in projects.items():
            other_root = other.repo_path.resolve(strict=False)
            if ab_checkout == other_root or ab_checkout.is_relative_to(
                other_root
            ):
                raise ValueError(
                    f"project {alias!r} post_merge_ab.checkout {ab_checkout} "
                    f"is inside project {other_alias!r} repo_path "
                    f"{other_root}; use a dedicated checkout outside every "
                    "repo_path"
                )
    if linear is not None:
        missing_teams = sorted(
            {
                project.linear_team
                for project in projects.values()
                if project.linear_team not in linear.teams
            }
        )
        if missing_teams:
            raise ValueError(
                "projects reference unregistered Linear teams: "
                + ", ".join(missing_teams)
            )
    unknown_experiment_projects = sorted(
        key for key in policy.experiments if key not in projects
    )
    if unknown_experiment_projects:
        raise ValueError(
            "policy.experiments references unregistered project(s): "
            + ", ".join(unknown_experiment_projects)
        )
    unknown_reconcile_projects = sorted(
        {key for key in policy.role_drift_reconcile if key not in projects}
    )
    if unknown_reconcile_projects:
        raise ValueError(
            "policy.role_drift_reconcile references unregistered project(s): "
            + ", ".join(unknown_reconcile_projects)
        )

    roles_path = config_dir / "roles.yaml"
    topology: DesiredTopology | None = None
    topology_error: str | None = None
    coordinator_workspace: WorkspaceIdentity | None = None
    if not roles_path.exists():
        roles = RoleBindingsConfig()
    else:
        roles_document = _read_yaml(roles_path)
        if roles_document.get("version") == TOPOLOGY_VERSION:
            # INFRA-254 production correction (2026-09-07 21:20Z
            # incident): a bad version-2 topology must never take the
            # daemon down. Unlike the LEGACY (version-1) branch below --
            # unchanged, and still raises -- a failure here falls back to
            # the untouched legacy ``RoleBindingsConfig()`` defaults and
            # is recorded on ``topology_error`` for ``roles
            # validate``/``roles status`` and the dashboard to surface
            # loudly, instead of raising out of ``load_settings``.
            try:
                topology = load_topology(
                    roles_path,
                    known_projects=tuple(projects),
                    known_profiles=_topology_known_profiles(resolved_root),
                    known_tiers=_topology_known_tiers(resolved_root),
                    known_packages=None,
                    known_policies=_topology_known_policies(policy),
                )
            except TopologyError as error:
                topology = None
                topology_error = "; ".join(error.diagnostics)
                roles = RoleBindingsConfig()
            else:
                roles = to_role_bindings(topology)

            # INFRA-287: an explicitly configured Coordinator workspace
            # identity (a ``workspace:`` block under some template) must
            # never be silently replaced by the legacy ``orchestrator``
            # default just because the rest of the topology failed to
            # load -- unlike the INFRA-254 fallback above (which is the
            # right posture for every OTHER kind of topology mistake),
            # a malformed *explicit* identity configuration fails
            # closed here, taking ``load_settings`` down with every
            # diagnostic, rather than falling back.
            if topology_error is not None:
                raw_templates_doc = roles_document.get("templates", {})
                declares_workspace = isinstance(raw_templates_doc, dict) and any(
                    isinstance(raw_template, dict) and "workspace" in raw_template
                    for raw_template in raw_templates_doc.values()
                )
                if declares_workspace:
                    raise SettingsLoadError(
                        resolved_root,
                        _workspace_topology_refusal(resolved_root, topology_error),
                    )

            if topology is not None:
                coordinator_workspace = _coordinator_workspace_from_topology(topology)
        else:
            roles = RoleBindingsConfig.model_validate(roles_document)
    # Unknown adapters and missing role capabilities are rejected at load
    # time, before any admission can bind a seat to them.
    roles.validate_all()

    # INFRA-287: an explicit ``hermes.wake_target.session_name`` names
    # the durable Hermes session a committed wake's envelope must land
    # in -- if it disagrees with the configured Coordinator workspace's
    # own session, a wake would type into a session nothing actually
    # runs the Coordinator as. Fail closed rather than silently
    # preferring one or the other.
    if (
        hermes is not None
        and hermes.wake_target is not None
        and hermes.wake_target.session_name is not None
        and coordinator_workspace is not None
        and hermes.wake_target.session_name != coordinator_workspace.session_name
    ):
        raise ValueError(
            "hermes wake_target.session_name "
            f"{hermes.wake_target.session_name!r} conflicts with the "
            "configured Coordinator workspace session "
            f"{coordinator_workspace.session_name!r}"
        )

    resolved_state = (
        state_dir if state_dir is not None else default_state_dir()
    ).expanduser().resolve(strict=False)

    return Settings(
        repo_root=resolved_root,
        state_dir=resolved_state,
        projects=projects,
        policy=policy,
        linear=linear,
        hermes=hermes,
        cmux=cmux,
        roles=roles,
        topology=topology,
        topology_error=topology_error,
        coordinator_workspace=coordinator_workspace,
        standard_mcp_servers=standard_mcp_servers,
        standard_mcp_error=standard_mcp_error,
        jobs=jobs,
        jobs_error=jobs_error,
        notifications=notifications,
        notifications_error=notifications_error,
    )


# INFRA-276: the configuration read-back a freshly started supervised
# process journals on its own ``daemon.started`` event (see
# ``RuntimeActivator.confirm_startup``). A configuration adoption proves
# the supervised generation adopted the intended files from THIS record
# -- what the process itself loaded -- never from the adopter's view of
# the filesystem, which is exactly the divergence INFRA-276 closes.
EFFECTIVE_CONFIG_SCHEMA_VERSION = 1


def config_content_hash(path: Path) -> str:
    """The exact SHA-256 of one configuration file's bytes."""

    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def config_file_hashes(repo_root: Path) -> dict[str, str]:
    """``config/<relative path> -> sha256`` for EVERY regular file under
    ``<repo_root>/config``, local overrides and examples included.

    Keys are repo-relative POSIX paths, sorted, so two snapshots of the
    same tree compare equal and an unlisted path that changed is
    visible by hash. A missing ``config`` directory yields no entries.
    """

    config_dir = repo_root / "config"
    if not config_dir.is_dir():
        return {}
    hashes: dict[str, str] = {}
    for path in sorted(config_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(repo_root).as_posix()
        hashes[relative] = config_content_hash(path)
    return hashes


def effective_config_snapshot(settings: Settings) -> dict[str, Any]:
    """The JSON-safe read-back of what ``settings`` was loaded from.

    Carries the content hash of every file under ``config/`` plus the
    effective policy (mode and experiment cohorts) and topology summary
    (version, template names, assignments, or the recorded load error).
    Never carries file contents or secrets -- hashes and names only.
    """

    topology = settings.topology
    topology_summary: dict[str, Any] = {
        "version": None if topology is None else topology.version,
        "error": settings.topology_error,
        "templates": (
            [] if topology is None else sorted(topology.templates)
        ),
        "assignments": (
            []
            if topology is None
            else [
                {
                    "project_key": assignment.project_key,
                    "role": assignment.role,
                    "kind": assignment.kind,
                    "lane_role": assignment.lane_role,
                    "required": assignment.required,
                }
                for assignment in topology.assignments
            ]
        ),
    }
    return {
        "schema_version": EFFECTIVE_CONFIG_SCHEMA_VERSION,
        "repo_root": str(settings.repo_root),
        "hashes": config_file_hashes(settings.repo_root),
        "policy": {
            "mode": settings.policy.mode,
            "experiments": {
                project_key: {
                    "experiment_id": experiment.experiment_id,
                    "variant_id": experiment.variant_id,
                }
                for project_key, experiment in sorted(
                    settings.policy.experiments.items()
                )
            },
        },
        "topology": topology_summary,
    }
