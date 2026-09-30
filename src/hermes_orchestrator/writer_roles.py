"""Worktree-lease writer roles and their two spellings (INFRA-518).

INFRA-400 slice 4. A leaf module (no imports from this package) so every
reader of ``worktree_leases.writer_role`` -- and of the
``worktree.writer_transferred`` event payload fields
``from_writer_role`` / ``to_writer_role`` -- can compare through ONE
canonicalizing helper without an import cycle.
"""

from __future__ import annotations

from collections.abc import Mapping

#: The exclusive-writer roles a worktree lease may carry (INFRA-222). The
#: directory is an operational resource with exactly one writer at a
#: time; the immutable review artifact is the recorded candidate SHA,
#: not the directory. Enforced here rather than as a column CHECK
#: because SQLite's ALTER TABLE ADD COLUMN cannot cheaply add a CHECK
#: alongside a NOT NULL default across supported SQLite versions.
#:
#: INFRA-375 correction f7b36ebc: ``"relinquished"`` is a THIRD,
#: transient role -- never a directory writer, only a durable proof
#: that the incumbent fable writer acknowledged and gave up authority
#: at an exact generation before a lease-owning session could be
#: proven stopped. Only :meth:`WorktreeLeases.relinquish_writer_in`
#: ever moves a lease INTO it (from ``"fable"``), and only the
#: escalated-recovery fence (``ReviewService.
#: restore_escalated_ci_repair_founder_in``) ever moves a lease OUT of
#: it (to ``"sol"``, via the same ``transfer_writer_in`` every other
#: fable/sol hand-over uses) -- it is never itself a target of an
#: ordinary submission or return.
#:
#: INFRA-518 (INFRA-400 slice 4): the roles are named for the ROLE, not
#: the model -- :data:`BUILDER_WRITER` / :data:`REVIEWER_WRITER`. Rows
#: and immutable ``worktree.writer_transferred`` payloads written before
#: the rename carry ``"fable"`` / ``"sol"``, so every reader compares
#: through :func:`canonical_writer_role` (and every SQL predicate through
#: :func:`writer_role_spellings` / :func:`writer_role_sql_in`), which
#: accepts both spellings for ever. What is WRITTEN is decided in one
#: place, the :data:`MINTED_WRITER_ROLES` table read by
#: :func:`minted_writer_role`.
BUILDER_WRITER = "builder"
REVIEWER_WRITER = "reviewer"
RELINQUISHED_WRITER = "relinquished"
WRITER_ROLES = frozenset({BUILDER_WRITER, REVIEWER_WRITER, RELINQUISHED_WRITER})

#: The pre-INFRA-518 spelling of each role. Read for ever (history is
#: immutable); written only while :data:`MINTED_WRITER_ROLES` still
#: names the legacy spelling for that role.
LEGACY_WRITER_SPELLINGS: Mapping[str, str] = {
    BUILDER_WRITER: "fable",
    REVIEWER_WRITER: "sol",
    RELINQUISHED_WRITER: RELINQUISHED_WRITER,
}
_WRITER_ROLE_ALIASES: Mapping[str, str] = {
    legacy: role for role, legacy in LEGACY_WRITER_SPELLINGS.items()
}

#: The spelling WRITTEN for each role. State A (INFRA-518, as first
#: shipped) minted the legacy spelling, so a pre-INFRA-518 binary could
#: roll back over anything this binary wrote. State B (INFRA-525, this
#: table, as shipped now) sets every value to the role name itself;
#: B -> A is safe because A's readers already accept both spellings.
MINTED_WRITER_ROLES: Mapping[str, str] = {
    BUILDER_WRITER: BUILDER_WRITER,
    REVIEWER_WRITER: REVIEWER_WRITER,
    RELINQUISHED_WRITER: RELINQUISHED_WRITER,
}


def canonical_writer_role(value: str | None) -> str | None:
    """The role-named writer for a stored or supplied ``writer_role``.

    ``"fable"`` -> ``"builder"``, ``"sol"`` -> ``"reviewer"``; a
    canonical name maps to itself. An unrecognized value is returned
    unchanged (so it never equals a role), and ``None`` stays ``None``.
    This is the ONLY way a writer role is compared (INFRA-518)."""

    if value is None:
        return None
    text = str(value)
    return _WRITER_ROLE_ALIASES.get(text, text)


def writer_role_spellings(role: str) -> tuple[str, str]:
    """Both stored spellings of ``role`` (either spelling accepted), for
    a parameterized ``writer_role IN (?, ?)`` predicate. A CAS on the
    same role therefore matches a row written under either spelling;
    the ``writer_generation`` it is paired with is what makes it exact.
    An unrecognized value is matched only as itself (the CAS then
    misses exactly as it did before INFRA-518).
    """

    canonical = str(canonical_writer_role(role))
    if canonical not in WRITER_ROLES:
        return (canonical, canonical)
    return (canonical, LEGACY_WRITER_SPELLINGS[canonical])


def writer_role_sql_in(role: str) -> str:
    """A literal ``IN (...)`` list of both spellings of ``role`` for a
    fixed SQL predicate. The values are this module's own constants,
    never input."""

    first, second = writer_role_spellings(role)
    return f"('{first}', '{second}')"


def minted_writer_role(role: str) -> str:
    """The spelling WRITTEN for ``role`` (a column value or an event
    payload field). :data:`MINTED_WRITER_ROLES` is the only switch
    between state A and state B."""

    canonical = canonical_writer_role(role)
    if canonical not in WRITER_ROLES:
        raise ValueError(f"{role!r} is not a recognized writer role")
    return MINTED_WRITER_ROLES[canonical]
