"""INFRA-445 slice A: open a Reviewer-OWNED aggregate integration branch.

The diagnosis (``docs/infra-445-diagnosis.md`` sections 5 and 8.2) names two
missing steps, and this module is the SECOND one -- the larger one. Merge
authority for an aggregate pull request is today an ``approved`` review
whose ``reviewed_sha`` is the pull request's head AND whose ``branch``
equals the pull request's head branch. A member's ``reviews.branch`` is
its own branch, so no member can ever be promoted, and an
``integration/<project>-<designation_revision>`` branch is nobody's
candidate branch: ``founding_review_id`` is unfillable for it for ever.
An owned branch therefore needs a FOUNDER-LESS designation before the
branch-ownership question is even reachable, and that is what
``aggregate-pr open`` creates.

One command, four durable effects, in this exact order:

1. the seed -- one EMPTY commit on top of the fetched
   ``origin/<integration branch>``, made in a DETACHED scratch worktree
   and pushed as ``refs/heads/integration/<project>-<revision>``. GitHub
   refuses a pull request with no commits, and an empty seed makes member
   #1 symmetric with every other member: no member is ever the founder;
2. the pull request -- published through the EXISTING
   :class:`~hermes_orchestrator.pull_request_publication.PullRequestPublisher`,
   never by hand, so the one-open-PR rule, the publication journal, the
   adoption/reconcile paths and ``awaiting_integration_binding`` all keep
   working exactly as they do for a candidate;
3. the designation -- ``AggregatePrCoordinator.designate`` with
   ``authority_kind='integration'``, ``integration_seed_sha`` = the seed
   and ``founding_candidate_sha`` = the seed, ``founding_review_id`` NULL
   for ever.

Nothing local is created: the scratch worktree is detached and removed,
and the branch is created by refspec push, so a crash leaves no local
residue and a replay re-derives everything from the ONE durable remote
fact -- the ref. See the "Slice A" review contract in
``docs/infra-445-candidate-notes.md`` for the per-crash-window recovery.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator import command_names
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.git import GitError
from hermes_orchestrator.merge import (
    AUTHORITY_INTEGRATION,
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePullRequest,
)

#: The namespace the Reviewer's own integration branches live in. The
#: diagnosis (section 7) confirmed it is unused: ``git grep 'integration/'``
#: over ``src`` returns nothing, so no existing reader can mistake one of
#: these for a candidate branch.
INTEGRATION_BRANCH_PREFIX = "integration/"

#: A project key safe to interpolate into a ref. Deliberately narrower
#: than ``git.py``'s ``_REF_PATTERN`` -- no ``/`` -- so the branch name
#: keeps exactly two components and can never collide with another
#: namespace.
_PROJECT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: The publication outcomes that mean "this exact head has a pull
#: request, and its number is known". ``'published'`` is a create this
#: call performed; ``'reused'`` is the adoption of an existing pull
#: request at the identical head -- the state a replay after a crash
#: between the create and the designation converges through.
PUBLISHED_STATES = frozenset({"published", "reused"})


class IntegrationBranchRefused(AggregatePrConflict):
    """``aggregate-pr open`` refused, with zero durable writes.

    A subclass of :class:`~hermes_orchestrator.merge.AggregatePrConflict`
    so the CLI's existing ``aggregate-pr`` refusal handler treats it as
    the fail-closed, non-zero-exit refusal it is, while ``error_type`` in
    the JSON refusal still names this case exactly.
    """


class SeedGit(Protocol):
    """The worktree-mutating surface ``open`` needs (``WorktreeGit``)."""

    def worktree_add_detached(
        self, repo_path: Path, path: Path, sha: str
    ) -> None: ...

    def commit_empty(self, path: Path, message: str) -> str: ...

    def push_new_branch(
        self, path: Path, remote: str, sha: str, branch: str
    ) -> None: ...

    def worktree_remove(self, repo_path: Path, path: Path) -> None: ...

    def worktree_prune(self, repo_path: Path) -> None: ...


class SeedVerifier(Protocol):
    """The read-only git surface ``open`` needs (``GitVerifier``)."""

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None: ...

    def remote_head(
        self, repo_path: Path, remote: str, branch: str
    ) -> str | None: ...

    def head_of(self, repo_path: Path, ref: str) -> str: ...

    def first_parent(self, repo_path: Path, commit: str) -> str: ...

    def tree_of(self, repo_path: Path, commit: str) -> str: ...

    def is_ancestor(self, repo_path: Path, commit: str, ref: str) -> bool: ...


class Publisher(Protocol):
    """The publication surface (``PullRequestPublisher``)."""

    def ensure(
        self,
        project_key: str,
        *,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        first_event_id: str,
        title: str,
        body: str,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class OpenedIntegrationBranch:
    """One completed ``aggregate-pr open``."""

    project_key: str
    repository: str
    branch: str
    base_branch: str
    seed_sha: str
    base_head_sha: str
    pr_number: int
    designation_revision: int
    publication_id: str | None
    #: ``'created'`` when this call pushed the seed, ``'reused'`` when the
    #: owned ref already existed at a proven seed (a replay after a crash
    #: between the push and the publication).
    seed_action: str
    designation: AggregatePullRequest


def integration_branch_name(project_key: str, designation_revision: int) -> str:
    """``integration/<project>-<designation_revision>``, validated.

    The designation revision is part of the NAME, not just the row, so a
    released designation's branch is never reused by its successor: a
    stale local clone, an open review comment or a CI run that still
    names the old branch can never be mistaken for the new one.
    """

    if _PROJECT_KEY_PATTERN.match(project_key) is None:
        raise IntegrationBranchRefused(
            f"project key {project_key!r} cannot be part of a git ref; an "
            "integration branch needs a key of letters, digits, '.', '_' "
            "and '-' only"
        )
    if designation_revision < 1:
        raise IntegrationBranchRefused(
            "a designation revision is always at least 1"
        )
    return f"{INTEGRATION_BRANCH_PREFIX}{project_key}-{designation_revision}"


class IntegrationBranchOpener:
    """Create, publish and designate one Reviewer-owned integration branch."""

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        coordinator: AggregatePrCoordinator,
        publisher: Publisher,
        verifier: SeedVerifier,
        seed_git: SeedGit,
        database: Any,
        scratch_root: Path,
        remote: str = "origin",
    ) -> None:
        self._projects = projects
        self._coordinator = coordinator
        self._publisher = publisher
        self._verifier = verifier
        self._seed_git = seed_git
        self._database = database
        self._scratch_root = scratch_root
        self._remote = remote

    # -- the one operation ------------------------------------------------

    def open(
        self,
        project_key: str,
        *,
        by: str,
        base_branch: str | None = None,
    ) -> OpenedIntegrationBranch:
        """Open the project's aggregate integration pull request.

        Every refusal below happens BEFORE the first remote mutation and
        writes nothing at all.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise IntegrationBranchRefused(f"unknown project {project_key!r}")
        base = project.integration_branch if base_branch is None else base_branch
        if base != project.integration_branch:
            # ``--base`` is an explicit assertion, never a choice:
            # ``designate`` refuses any pull request whose base is not the
            # configured integration branch, so accepting a different one
            # here would create a branch and a pull request that the very
            # next step throws away.
            raise IntegrationBranchRefused(
                f"base {base!r} is not the integration branch "
                f"{project.integration_branch!r} configured for project "
                f"{project_key!r}; an aggregate pull request may only "
                "target the integration branch"
            )

        designation_revision = self._next_designation_revision(project_key)
        branch = integration_branch_name(project_key, designation_revision)

        try:
            seed_sha, base_head_sha, seed_action = self._seed(
                project.repo_path, base=base, branch=branch
            )
        except GitError as error:
            raise IntegrationBranchRefused(
                f"the integration branch {branch!r} could not be seeded: "
                f"{error}"
            ) from error

        outcome = self._publisher.ensure(
            project_key,
            repository=project.github_repo,
            head_ref=branch,
            head_sha=seed_sha,
            base_ref=base,
            first_event_id=(
                f"aggregate-open:{project_key}:{designation_revision}"
            ),
            title=(
                f"Integration {designation_revision}: {project_key} "
                "aggregate candidates"
            ),
            body=_publication_body(
                project_key,
                branch=branch,
                base=base,
                seed_sha=seed_sha,
                designation_revision=designation_revision,
            ),
        )
        if outcome.state not in PUBLISHED_STATES or outcome.pr_number is None:
            # The one-open-PR rule lands here: another open pull request
            # toward the integration branch leaves the publication
            # ``pending`` with ``open_pull_request_occupied``. The seed
            # ref survives, so retrying after that pull request lands is
            # this same command with no new commit.
            #
            # ``awaiting_integration_binding`` is deliberately NOT a
            # success here even though delivery treats it as a satisfied
            # publication: it means the publisher recorded this head as a
            # STACK MEMBER of somebody else's pull request, which is
            # never what opening an integration branch wanted, and it
            # carries no ``pr_number`` to designate anyway.
            raise IntegrationBranchRefused(
                f"the integration pull request for {branch!r} was not "
                f"published ({outcome.state}: {outcome.reason}); the seed "
                f"{seed_sha} is already pushed, so re-run "
                f"{command_names.render('aggregate-pr', 'open')} once the "
                "reason is cleared"
            )

        designation = self._coordinator.designate(
            project_key,
            int(outcome.pr_number),
            by=by,
            authority_kind=AUTHORITY_INTEGRATION,
            integration_seed_sha=seed_sha,
        )
        return OpenedIntegrationBranch(
            project_key=project_key,
            repository=project.github_repo,
            branch=branch,
            base_branch=base,
            seed_sha=seed_sha,
            base_head_sha=base_head_sha,
            pr_number=int(outcome.pr_number),
            designation_revision=designation.designation_revision,
            publication_id=outcome.publication_id,
            seed_action=seed_action,
            designation=designation,
        )

    # -- internals --------------------------------------------------------

    def _next_designation_revision(self, project_key: str) -> int:
        """The revision this ``open`` will designate under, or refuse.

        A LIVE designation of any authority refuses here, zero-write, and
        names its clearing command. That refusal is the one-open-PR rule
        stated where it can still be free: were it left to the publisher,
        a second ``open`` would find the live designation through the
        custody resolver and be recorded
        ``awaiting_integration_binding`` -- the seed branch registered as
        a STACK MEMBER of the pull request it was meant to replace.
        """

        row = self._database.execute(
            "SELECT state, designation_revision, pr_number, authority_kind "
            "FROM aggregate_pull_requests WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if row is None:
            return 1
        if str(row["state"]) != "closed":
            raise IntegrationBranchRefused(
                f"project {project_key!r} already has a live "
                f"{row['authority_kind']} aggregate pull request "
                f"#{row['pr_number']} at designation revision "
                f"{row['designation_revision']}; retire it first with "
                f"{command_names.render('aggregate-pr', 'release')}"
            )
        return int(row["designation_revision"]) + 1

    def _seed(
        self, repo_path: Path, *, base: str, branch: str
    ) -> tuple[str, str, str]:
        """``(seed_sha, base_head_sha, action)`` for the owned branch."""

        self._verifier.fetch(repo_path, self._remote, base)
        base_head_sha = self._verifier.head_of(
            repo_path, f"{self._remote}/{base}"
        )
        published = self._verifier.remote_head(repo_path, self._remote, branch)
        if published is not None:
            self._verifier.fetch(repo_path, self._remote, branch)
            self._prove_seed(repo_path, published, base=base)
            return published, base_head_sha, "reused"
        return (
            self._push_seed(repo_path, branch=branch, base_head_sha=base_head_sha),
            base_head_sha,
            "created",
        )

    def _prove_seed(self, repo_path: Path, sha: str, *, base: str) -> None:
        """Refuse unless ``sha`` really is an empty seed of this base.

        Two facts, both cheap and both exact: the commit changes nothing
        (its tree is its first parent's), and its parent is contained in
        this project's integration branch. Together they say "this ref
        was opened by this command, from this history" without pinning
        the parent to the CURRENT ``origin/<base>`` -- which would refuse
        a perfectly good replay merely because the integration branch
        moved between the push and the retry.

        Anything else is a foreign branch occupying the name: refused
        here rather than adopted, because adopting it would designate a
        head nobody proved.
        """

        parent = self._verifier.first_parent(repo_path, sha)
        if self._verifier.tree_of(repo_path, sha) != self._verifier.tree_of(
            repo_path, parent
        ):
            raise IntegrationBranchRefused(
                f"the integration branch already exists at {sha}, which is "
                "not an empty seed commit; it was not opened by hermes "
                "aggregate-pr open"
            )
        if not self._verifier.is_ancestor(
            repo_path, parent, f"{self._remote}/{base}"
        ):
            raise IntegrationBranchRefused(
                f"the integration branch already exists at {sha}, whose "
                f"parent {parent} is not contained in {self._remote}/{base}"
            )

    def _push_seed(
        self, repo_path: Path, *, branch: str, base_head_sha: str
    ) -> str:
        """Create the one empty seed commit and push it as ``branch``.

        The scratch worktree is DETACHED and removed unconditionally, so
        nothing local survives this call: no branch to collide with a
        retry, no checkout to leak. The push is leased on absence
        (INFRA-484, :meth:`WorktreeGit.push_new_branch`): a remote ref
        that exists by the time the push lands -- at any commit -- rejects
        it, which is the right answer when the ``remote_head`` probe above
        answered wrongly (a transport failure can look like absence) or
        was overtaken by a ref created after it.
        """

        worktree = self._scratch_root / (
            f"{branch.replace('/', '-')}-{uuid.uuid4().hex[:8]}"
        )
        self._scratch_root.mkdir(parents=True, exist_ok=True)
        self._seed_git.worktree_add_detached(repo_path, worktree, base_head_sha)
        try:
            seed = self._seed_git.commit_empty(
                worktree,
                f"Open integration branch {branch}\n\n"
                "Empty seed commit: the aggregate pull request's base, so "
                "every approved member is incorporated the same way and "
                "none of them founds the pull request.",
            )
            self._seed_git.push_new_branch(
                worktree, self._remote, seed, branch
            )
            return seed
        finally:
            with suppress(Exception):
                self._seed_git.worktree_remove(repo_path, worktree)
            with suppress(Exception):
                self._seed_git.worktree_prune(repo_path)


def _publication_body(
    project_key: str,
    *,
    branch: str,
    base: str,
    seed_sha: str,
    designation_revision: int,
) -> str:
    return (
        f"Reviewer-owned aggregate integration branch for `{project_key}` "
        f"(designation revision {designation_revision}).\n\n"
        f"- head: `{branch}` (owned by the Reviewer; never a Builder "
        "branch)\n"
        f"- base: `{base}`\n"
        f"- seed: `{seed_sha}` (one empty commit; this pull request has no "
        "founding review)\n\n"
        "Approved candidates are incorporated onto this head through "
        f"`{command_names.render('aggregate-pr')}` and land together under "
        "one CI run "
        "(INFRA-445)."
    )
