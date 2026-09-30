"""The one layer that names ``project_teams`` states and member columns.

INFRA-519 (INFRA-400 slice 5). ``project_teams`` carries two
model-named durable identifiers: the half-bound states ``fable_bound`` /
``sol_bound`` (listed in migration 0058's CHECK constraint) and the
member columns ``fable_*`` / ``sol_*``. This module is the only place
either spelling is written down, so the rename can land in steps:

* **State A (INFRA-519, merged).** Readers accept both the old
  (``fable_bound`` / ``sol_bound``) and the role-named
  (``builder_bound`` / ``reviewer_bound``) state spellings. Writers keep
  storing the old spelling through :data:`MINTED_BOUND_STATES`, because
  migration 0058's CHECK admits only the old values. Existing rows are
  never rewritten. Columns keep their physical names and every SQL
  access outside this module goes through :class:`TeamColumns`.
* **State B (this module as shipped, INFRA-526).** Migration 0135
  rebuilt ``project_teams`` with the CHECK widened to admit both
  spellings, and :data:`MINTED_BOUND_STATES` now flips to the role
  names. Rollback is a forward revert, not an inverse migration: once
  0135 applies the live schema is 135, and a state-A binary (migrations
  max 134) is refused outright by the schema gate
  (``activation.py``/``reconcile.py``). The supported rollback keeps
  0135 live and reverts only :data:`MINTED_BOUND_STATES` to its state-A
  (legacy-spelling) mapping, giving a migration-max-135 binary that
  writes ``fable_bound``/``sol_bound`` again -- readers are unchanged
  from state A, so they still accept both spellings the widened CHECK
  admits. Columns keep their physical ``fable_*`` / ``sol_*`` names;
  renaming them was scoped out (see
  ``docs/infra-519-candidate-notes.md``).

``tests/test_project_team_names.py`` fails if a string literal naming a
bound state or a member column appears in ``src`` outside this module.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

# -- states ---------------------------------------------------------------

RESERVED: Final = "reserved"
BUILDER_BOUND: Final = "builder_bound"
REVIEWER_BOUND: Final = "reviewer_bound"
READY: Final = "ready"
UNCERTAIN: Final = "uncertain"
SUPERSEDED: Final = "superseded"
RETIRED: Final = "retired"

#: Pre-INFRA-519 stored spelling -> canonical role-named state. Rows
#: carrying these are permanent history and are never rewritten.
_LEGACY_STATE_SPELLINGS: Final[dict[str, str]] = {
    "fable_bound": BUILDER_BOUND,
    "sol_bound": REVIEWER_BOUND,
}

#: The spelling writers store for each half-bound state. State B
#: (INFRA-526): migration 0135 widened the CHECK, so writers now mint
#: the role name directly (an identity mapping).
MINTED_BOUND_STATES: Final[dict[str, str]] = {
    BUILDER_BOUND: BUILDER_BOUND,
    REVIEWER_BOUND: REVIEWER_BOUND,
}


def canonical_team_state(stored: str) -> str:
    """The role-named state for a stored ``project_teams.state``."""

    return _LEGACY_STATE_SPELLINGS.get(stored, stored)


def minted_team_state(canonical: str) -> str:
    """The spelling a writer stores for ``canonical``."""

    return MINTED_BOUND_STATES.get(canonical, canonical)


def team_state_spellings(canonical_states: Iterable[str]) -> tuple[str, ...]:
    """Every stored spelling of ``canonical_states``, for a SQL ``IN``."""

    spellings: list[str] = []
    for canonical in canonical_states:
        spellings.append(canonical)
        spellings.extend(
            legacy
            for legacy, target in _LEGACY_STATE_SPELLINGS.items()
            if target == canonical
        )
    return tuple(spellings)


#: Canonical states in which a team row is live (not superseded/retired).
LIVE_CANONICAL_TEAM_STATES: Final = (
    RESERVED,
    BUILDER_BOUND,
    REVIEWER_BOUND,
    READY,
    UNCERTAIN,
)
#: Every stored spelling of a live state, for SQL ``state IN (...)``.
LIVE_TEAM_STATES: Final = team_state_spellings(LIVE_CANONICAL_TEAM_STATES)


def is_live_team_state(stored: str) -> bool:
    """True when a stored state, in either spelling, is live."""

    return canonical_team_state(stored) in LIVE_CANONICAL_TEAM_STATES


# -- member columns ---------------------------------------------------------


class TeamColumns:
    """Physical ``project_teams`` member column names, by role.

    The columns keep their migration-0058 names; nothing renames them in
    state A. Code names a member column only through these constants.
    """

    BUILDER_CELL_ID: Final = "fable_cell_id"
    BUILDER_SESSION_ID: Final = "fable_session_id"
    BUILDER_PROFILE_ALIAS: Final = "fable_profile_alias"
    BUILDER_GENERATION: Final = "fable_generation"
    REVIEWER_THREAD_ID: Final = "sol_thread_id"
    REVIEWER_GENERATION: Final = "sol_generation"
    REVIEWER_MODEL: Final = "sol_model"
    REVIEWER_PROVIDER: Final = "sol_provider"
