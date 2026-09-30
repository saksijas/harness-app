"""Shared harness-managed layout roots.

INFRA-558 correction 1b6bfb08 packet 1: :mod:`hermes_orchestrator.
checkout_guard` only allowed each project's ``repo_path``/``lead_cwd``,
so a Builder or child could not ``mkdir`` inside its own managed issue
worktree, scratch checkout, review lane, or artifact directory. This
module is the ONE place that answers "is this path something the
harness itself manages" -- :mod:`checkout_guard` and the stray report
both import it, so the two can never disagree about what "in layout"
means.

Critique M1 of that correction: a root must name a managed PLACE, never
the directory those places happen to sit in. The legacy issue-worktree
root is ``repo_path.parent`` -- ``~`` or ``~/Work`` on this host -- so
adding it made the whole home directory "managed": the guard allowed
``mkdir ~/Work/anything`` and ``git worktree add ~/<repo>-issue-X``,
and the stray report found nothing. Legacy lanes
(``<repo_path.parent>/<repo_path.name>-issue-<ID>``) are therefore
never a root by shape: a legacy lane is in layout exactly when a LIVE
``worktree_leases`` row holds it (:func:`live_lease_paths`), so a
leased one stays writable and unreported while an unleased one (or a
new one created by hand) is a stray. And :func:`managed_layout_roots`
refuses, as a backstop, any candidate root that is ``$HOME`` or one of
its ancestors, or that is the parent directory of a project's
``repo_path``/``lead_cwd`` outside the harness layout -- whichever
property produced it (see :func:`_too_broad`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

from hermes_orchestrator.config import Settings

#: The ``worktree_leases.state`` values that still hold a checkout --
#: ``worktrees.LIVE_LEASE_STATES``, repeated here rather than imported
#: so the checkout guard (run on every Bash call) never imports the
#: worktree lifecycle module; ``tests/test_managed_roots.py`` pins the
#: two equal.
LIVE_LEASE_STATES: frozenset[str] = frozenset(
    {"active", "checkpointed", "reclaiming"}
)


def _resolved(path: Path) -> Path | None:
    try:
        return path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _too_broad(
    root: Path, *, home: Path | None, parents: set[Path], layout: set[Path]
) -> bool:
    """A candidate root that would swallow unmanaged directories:
    ``$HOME`` itself or any ancestor of it; or the directory a
    project's own checkout (``repo_path``/``lead_cwd``) sits in --
    ``~`` or ``~/Work`` on this host -- unless that directory lies
    strictly INSIDE a shared harness layout root (``worktree_root``'s
    parent), where a relocated checkout's parent is the project's own
    managed folder."""

    if home is not None and (root == home or root in home.parents):
        return True
    if root not in parents:
        return False
    return not any(base in root.parents for base in layout)


def managed_layout_roots(
    settings: Settings, *, leased_paths: Iterable[Path] = ()
) -> tuple[Path, ...]:
    """Every root the orchestrator itself creates checkouts, scratch
    worktrees, artifact directories, review lanes, or durable state
    under. Resolved (symlinks followed, ``strict=False``) and
    de-duplicated, preserving first-seen order.

    ``settings.state_dir``; for each project that configures a
    ``worktree_root``, its PARENT -- the shared harness layout root
    (e.g. ``~/Work/harness``); for every project ``repo_path``,
    ``lead_cwd``, ``project_worktree_root``, ``scratch_worktree_root``,
    ``review_lane_cwd`` and ``artifact_root``; and each of
    ``leased_paths`` (the checkouts live leases hold, see
    :func:`live_lease_paths` -- how a legacy lane outside every root
    stays in layout). ``legacy_issue_worktree_root`` is deliberately
    NOT a root (critique M1: it is ``repo_path.parent``), and every
    candidate :func:`_too_broad` rejects is dropped -- which also drops
    ``project_worktree_root`` for a project with no ``worktree_root``,
    since it falls back to that same parent. A path that raises while
    resolving is skipped rather than failing the whole call.
    """

    home = _resolved(Path("~"))
    parents: set[Path] = set()
    layout: set[Path] = set()
    for project in settings.projects.values():
        for anchor in (project.repo_path, project.lead_cwd):
            resolved = _resolved(anchor)
            if resolved is not None:
                parents.add(resolved.parent)
        if project.worktree_root is not None:
            base = _resolved(project.worktree_root.parent)
            if base is not None:
                layout.add(base)

    seen: dict[Path, None] = {}

    def add(path: Path | None) -> None:
        if path is None:
            return
        resolved = _resolved(path)
        if resolved is None or _too_broad(
            resolved, home=home, parents=parents, layout=layout
        ):
            return
        seen.setdefault(resolved, None)

    add(settings.state_dir)
    for project in settings.projects.values():
        if project.worktree_root is not None:
            add(project.worktree_root.parent)
        add(project.repo_path)
        add(project.lead_cwd)
        add(project.project_worktree_root)
        add(project.scratch_worktree_root)
        add(project.review_lane_cwd)
        add(project.artifact_root)
    for path in leased_paths:
        add(path)
    return tuple(seen)


def live_lease_paths(connection: sqlite3.Connection) -> tuple[Path, ...]:
    """The checkout path of every ``worktree_leases`` row still in a
    live state (:data:`LIVE_LEASE_STATES`), read on the caller's own
    connection. Raises :class:`sqlite3.Error` on a database that cannot
    answer -- each caller decides what that means."""

    placeholders = ",".join("?" for _ in LIVE_LEASE_STATES)
    rows = connection.execute(
        f"SELECT path FROM worktree_leases WHERE state IN ({placeholders})",
        tuple(sorted(LIVE_LEASE_STATES)),
    ).fetchall()
    return tuple(Path(str(row[0])) for row in rows if row[0])


def read_live_lease_paths(state_dir: Path) -> tuple[Path, ...]:
    """:func:`live_lease_paths` over ``state_dir/state.db``, opened
    ``mode=ro`` for this one read and closed again. A database that
    does not exist yet has no leases (``()``); one that exists but
    cannot be read raises :class:`sqlite3.Error`."""

    state_db = state_dir / "state.db"
    if not state_db.exists():
        return ()
    connection = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    try:
        return live_lease_paths(connection)
    finally:
        connection.close()


def in_layout(path: Path, roots: Iterable[Path]) -> bool:
    """True when ``path`` (resolved, symlinks followed, ``strict=False``)
    equals or is under any of ``roots``. ``roots`` are used as given --
    :func:`managed_layout_roots` already returns them resolved."""

    resolved = path.expanduser().resolve(strict=False)
    for root in roots:
        if resolved == root:
            return True
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        return True
    return False
