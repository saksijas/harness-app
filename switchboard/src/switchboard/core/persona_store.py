import json
import sqlite3
import unicodedata
from collections.abc import Callable
from typing import Any

from switchboard.core.models import Persona
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id

EDITABLE = (
    "name",
    "description",
    "role",
    "runtime",
    "model",
    "effort",
    "instructions",
    "skills",
    "plugins",
    "capability",
    "preferred_accounts",
)


class PersonaConflict(Exception):
    pass


def _row(core: Core, persona_id: str) -> sqlite3.Row:
    row = core.conn.execute(
        "SELECT * FROM personas WHERE id = ?", (persona_id,)
    ).fetchone()
    if row is None:
        raise NotFound(persona_id)
    return row


def get_persona(core: Core, persona_id: str) -> Persona:
    return Persona.from_row(_row(core, persona_id))


def list_personas(core: Core, *, include_archived: bool = False) -> list[Persona]:
    sql = "SELECT * FROM personas" + ("" if include_archived else " WHERE archived = 0")
    return [
        Persona.from_row(r)
        for r in core.conn.execute(sql + " ORDER BY created_at, rowid")
    ]


def name_key(name: str) -> str:
    """What two persona names must not share: NFKC (a fullwidth P, U+FF30,
    folds to a plain P, so it cannot sit next to "Planner") then case-folded."""
    return unicodedata.normalize("NFKC", name).casefold()


def _name_taken(core: Core, name: str, *, except_id: str | None = None) -> bool:
    folded = name_key(name)
    return any(
        name_key(r["name"]) == folded and r["id"] != except_id
        for r in core.conn.execute("SELECT id, name FROM personas")
    )


def _open_tasks_using(core: Core, persona_id: str) -> int:
    """Tasks that name this persona and are not closed (done/cancelled)."""
    row = core.conn.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE persona_id = ?"
        " AND status NOT IN ('done', 'cancelled')",
        (persona_id,),
    ).fetchone()
    return int(row["n"])


def _values(spec: PersonaSpec) -> tuple[Any, ...]:
    return (
        spec.name,
        spec.description,
        spec.role,
        spec.runtime,
        spec.model,
        spec.effort,
        spec.instructions,
        json.dumps(spec.skills),
        json.dumps(spec.plugins),
        spec.capability,
        json.dumps(spec.preferred_accounts),
    )


def create_persona(
    core: Core, spec: PersonaSpec, *, seed_key: str | None = None
) -> Persona:
    persona_id, now = new_id("p"), core.now()
    with core.tx():
        if _name_taken(core, spec.name):
            raise PersonaConflict(f"a persona named {spec.name!r} exists")
        core.conn.execute(
            "INSERT INTO personas (name, description, role, runtime, model, effort,"
            " instructions, skills_json, plugins_json, capability, accounts_json,"
            " id, seed_key, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*_values(spec), persona_id, seed_key, now, now),
        )
        core._event("persona", persona_id, "persona.created", name=spec.name)
    return get_persona(core, persona_id)


def patch_persona(
    core: Core,
    persona_id: str,
    changes: dict[str, Any],
    *,
    check: Callable[[PersonaSpec, Persona], None] | None = None,
) -> Persona:
    """Merge `changes` into the stored row and re-validate the WHOLE persona,
    inside one write transaction (a concurrent patch cannot be lost). Raises
    pydantic.ValidationError for an unknown/immutable field or a bad value.
    `check(spec, current)` sees the merged spec and the row it replaces (so it
    can tell newly added values apart); it runs inside the transaction, so it
    must not do filesystem or network IO: scan first, pass the result in."""
    with core.tx():
        current = Persona.from_row(_row(core, persona_id))
        merged = {k: getattr(current, k) for k in EDITABLE} | changes
        # extra="forbid": id, created_at, archived fail here.
        spec = PersonaSpec(**merged)
        if check is not None:
            check(spec, current)
        changed = [k for k in EDITABLE if getattr(spec, k) != getattr(current, k)]
        if not changed:  # nothing to write: no updated_at bump, no event
            return current
        if _name_taken(core, spec.name, except_id=persona_id):
            raise PersonaConflict(f"a persona named {spec.name!r} exists")
        if spec.role != current.role:
            # An open task naming this persona would no longer fit its mode
            # (PersonaMismatch at start): refuse instead of breaking it.
            n = _open_tasks_using(core, persona_id)
            if n:
                raise PersonaConflict(
                    f"persona {current.name!r} is used by {n} open "
                    f"task{'s' if n != 1 else ''}; its role cannot change until "
                    "they are closed (archive it and create a new one instead)"
                )
        core.conn.execute(
            "UPDATE personas SET name=?, description=?, role=?, runtime=?, model=?,"
            " effort=?, instructions=?, skills_json=?, plugins_json=?, capability=?,"
            " accounts_json=?, updated_at=? WHERE id=?",
            (*_values(spec), core.now(), persona_id),
        )
        core._event("persona", persona_id, "persona.updated", fields=sorted(changed))
    return get_persona(core, persona_id)


def set_archived(core: Core, persona_id: str, archived: bool) -> Persona:
    with core.tx():
        _row(core, persona_id)
        core.conn.execute(
            "UPDATE personas SET archived=?, updated_at=? WHERE id=?",
            (int(archived), core.now(), persona_id),
        )
        core._event(
            "persona",
            persona_id,
            "persona.archived" if archived else "persona.restored",
        )
    return get_persona(core, persona_id)


# P5a final (rulings R16, R17): Scout's runs are Core's own (Improve page
# only): a hard budget, a capped model, and never in the orchestrator's view.
SCOUT_SEED_KEY = "scout"  # runtimes/tool_profiles.SCOUT_SEED_KEY
# 087 final fix (R8): the doc-pages job reads the Diagrammer's instructions;
# it never runs as an agent, so no model may name it (docpages/job.SEED_KEY)
DIAGRAMMER_SEED_KEY = "diagrammer"


# Pair Task 8 fix 1: seeds no model, task picker or status snapshot may see:
# Scout (Core's spare-quota agent) and the Pair pair (a pair workflow's own);
# 087: the Diagrammer (the doc-pages job's prompt, never an agent).
def hidden_seed_keys() -> frozenset[str]:
    from switchboard.runtimes.tool_profiles import (
        PAIR_AUTHOR_SEED_KEY,
        PAIR_REVIEWER_SEED_KEY,
    )

    return frozenset(
        {
            SCOUT_SEED_KEY,
            PAIR_AUTHOR_SEED_KEY,
            PAIR_REVIEWER_SEED_KEY,
            DIAGRAMMER_SEED_KEY,  # 087 final fix
        }
    )


# end Pair Task 8 fix 1


def scout_persona_ids(core: Core) -> frozenset[str]:
    """Every Scout persona's id, archived ones included."""
    rows = core.conn.execute(
        "SELECT id FROM personas WHERE seed_key = ?", (SCOUT_SEED_KEY,)
    ).fetchall()
    return frozenset(str(r["id"]) for r in rows)


def is_scout_task(core: Core, task: Any) -> bool:
    """The task runs the Scout persona."""
    pid = getattr(task, "persona_id", None)
    return pid is not None and pid in scout_persona_ids(core)


# end P5a final
