"""Mode to persona resolution and the per-run persona snapshot.

Mode picks the role, the persona picks runtime and config, and the capability
is the stricter of the two. The snapshot is taken once, at run start, and is
the only thing a run (or its resume after a restart) reads afterwards.
"""

import dataclasses  # fullaccess accounts
from collections.abc import Collection
from typing import Any

from switchboard.core import persona_store
from switchboard.core.models import Persona, Task
from switchboard.core.personas import MODE_ROLE, MODES, READ_ONLY_MODES, PersonaSnapshot
from switchboard.core.service import Core, NotFound

# M4S Task 5
from switchboard.runtimes.tool_profiles import (  # P5a Task 5: profile_for_persona
    CODEX_SETTINGS,
    PAIR_AUTHOR_SEED_KEY,  # Pair Task 8
    PAIR_REVIEWER_SEED_KEY,  # Pair Task 8
    profile_for_persona,
)


def _frozen_tools(capability: str, seed_key: str | None = None) -> dict[str, Any]:
    """The snapshot's tool profile and Codex settings for `capability`
    (the effective one: a read-only mode narrows the profile too)."""
    tools = profile_for_persona(capability, seed_key)
    return {"tools": tools, "codex": dict(CODEX_SETTINGS)}


# end M4S Task 5


# P2c Task 3: the helper personas (personas_seed.yaml) serve helper requests
# only: never a mode's default, so a review or plan task never lands on one.
HELPER_SEED_KEYS = (
    "helper-reviewer",
    "helper-researcher",
    "jam",  # 047 Task 2: jam
    "diagrammer",  # 087 T1
)
# end P2c Task 3


# Pair Task 8: the Pair personas serve a pair workflow only, never a mode's
# default (a code or review task must not land on one).
PAIR_SEED_KEYS = (PAIR_AUTHOR_SEED_KEY, PAIR_REVIEWER_SEED_KEY)
# end Pair Task 8


class PersonaMismatch(ValueError):
    """The persona cannot serve this mode/runtime (shown to the operator)."""


def effective_capability(mode: str, capability: str) -> str:
    """Mode can only narrow: read-only modes are read-only whatever the row says."""
    if mode in READ_ONLY_MODES or capability == "read_only":
        return "read_only"
    return "build"


def compatible(mode: str, persona: Persona) -> bool:
    if persona.role == MODE_ROLE[mode]:
        return True
    return mode in ("code", "deliver") and persona.role == "qa"


def default_persona(
    core: Core,
    mode: str,
    runtime: str | None = None,
    *,
    available: Collection[str] | None = None,
) -> Persona | None:
    """First non-archived persona (creation order) for the mode's role.

    `available`: the runtimes that can run here (a configured account and a
    registered runtime). A persona on one of them is preferred; without one,
    creation order decides (the caller then says why that runtime cannot
    run). None: no preference."""
    fits = [
        p
        for p in persona_store.list_personas(core)
        if compatible(mode, p)
        and (runtime is None or p.runtime == runtime)
        and p.seed_key not in HELPER_SEED_KEYS  # P2c Task 3
        and p.seed_key != "scout"  # P5a Task 5: Scout is never a default
        and p.seed_key not in PAIR_SEED_KEYS  # Pair Task 8
    ]
    if available is not None:
        preferred = [p for p in fits if p.runtime in available]
        fits = preferred or fits
    return fits[0] if fits else None


def _explicit(core: Core, mode: str, persona_id: str, runtime: str | None) -> Persona:
    try:
        p = persona_store.get_persona(core, persona_id)
    except NotFound as exc:
        raise PersonaMismatch(f"unknown persona {persona_id}") from exc
    if not compatible(mode, p):
        raise PersonaMismatch(
            f"persona {p.name} has role {p.role}; "
            f"mode {mode} needs role {MODE_ROLE[mode]}"
        )
    if runtime is not None and runtime != p.runtime:
        raise PersonaMismatch(f"persona {p.name} runs on {p.runtime}, not {runtime}")
    return p


def choose_for_new_task(
    core: Core,
    *,
    mode: str,
    persona_id: str | None,
    runtime: str | None,
    available: Collection[str] | None = None,
) -> tuple[Persona | None, str]:
    """The persona and the runtime a new task will use. Never substitutes:
    an incompatible explicit choice raises PersonaMismatch. `available`: see
    `default_persona` (used only when no persona is named)."""
    if mode not in MODES:
        raise PersonaMismatch(f"unknown mode {mode!r}; one of {list(MODES)}")
    if persona_id is not None:
        p = _explicit(core, mode, persona_id, runtime)
        if p.archived:
            raise PersonaMismatch(f"persona {p.name} is archived")
        return p, p.runtime
    p = default_persona(core, mode, runtime, available=available)
    if p is not None:
        return p, p.runtime
    if mode in READ_ONLY_MODES:
        raise PersonaMismatch(
            f"no persona for mode {mode}"
            + (f" on {runtime}" if runtime else "")
            + "; create or restore one on the Personas page"
        )
    return None, runtime or "claude"


def legacy_snapshot(runtime: str, role: str, mode: str) -> PersonaSnapshot:
    """No persona: empty instructions, the runtime defaults, M2 behaviour."""
    capability = effective_capability(mode, "build")
    return PersonaSnapshot(
        None,
        "(no persona)",
        role,
        runtime,
        None,
        None,
        "",
        (),
        (),
        capability,
        (),
        mode,
        **_frozen_tools(capability),  # M4S Task 5
    )


def snapshot_for(core: Core, task: Task, runtime: str | None = None) -> PersonaSnapshot:
    """Resolve the persona for a run starting now. An explicit (even archived)
    persona on the task wins; otherwise the mode's default for the runtime.

    Plugins and skills are copied as the persona names them: whether a plugin
    is usable on this host is decided (and a dropped one reported) when the
    run's effective setup is composed, never here, so a missing plugin cannot
    stop a run from starting."""
    if task.persona_id:
        p = _explicit(core, task.mode, task.persona_id, runtime)
    else:
        rt = runtime or task.default_runtime
        found = default_persona(core, task.mode, rt)
        if found is None:
            if task.mode in READ_ONLY_MODES:
                raise PersonaMismatch(f"no persona for mode {task.mode} on {rt}")
            return legacy_snapshot(rt, MODE_ROLE[task.mode], task.mode)
        p = found
    return PersonaSnapshot(
        p.id,
        p.name,
        p.role,
        p.runtime,
        p.model,
        p.effort,
        p.instructions,
        tuple(p.skills),
        tuple(p.plugins),
        effective_capability(task.mode, p.capability),
        tuple(p.preferred_accounts),
        task.mode,
        **_frozen_tools(  # M4S Task 5 (P5a Task 5: seed_key)
            effective_capability(task.mode, p.capability), p.seed_key
        ),
    )


# M4 Task 8
def snapshot_for_persona(core: Core, persona_id: str, mode: str) -> PersonaSnapshot:
    """A delivery step's snapshot: the workflow's persona, the step's mode.

    Never substitutes: a persona whose role cannot serve `mode` is refused
    (PersonaMismatch). Archived personas are allowed, as for tasks (the
    workflow recorded its personas when it started). The capability is
    narrowed by the mode, so a Planner persona marked `build` is still
    read-only in `plan`."""
    p = _explicit(core, mode, persona_id, None)
    return PersonaSnapshot(
        p.id,
        p.name,
        p.role,
        p.runtime,
        p.model,
        p.effort,
        p.instructions,
        tuple(p.skills),
        tuple(p.plugins),
        effective_capability(mode, p.capability),
        tuple(p.preferred_accounts),
        mode,
        **_frozen_tools(  # M4S Task 5 (P5a Task 5: seed_key)
            effective_capability(mode, p.capability), p.seed_key
        ),
    )


# end M4 Task 8


# fullaccess accounts
def on_runtime(snap: PersonaSnapshot, runtime: str) -> PersonaSnapshot:
    """The step's snapshot moved to `runtime` (the account fallback): that
    runtime's default model and effort (the persona's name its own runtime's),
    no plugins (Claude only); the same role, instructions, capability and
    tool profile, which each runtime applies its own way."""
    return dataclasses.replace(
        snap, runtime=runtime, model=None, effort=None, plugins=()
    )


# end fullaccess accounts


# Pair Task 8
def pair_personas(core: Core) -> tuple[str, str]:
    """(author_id, reviewer_id): the seeded Pair personas, an archived one
    included (the operator's edits and archive survive reseeding). The
    author must run on Claude and the reviewer on Codex; PersonaMismatch
    names what is missing or wrong."""
    found: dict[str, Persona] = {}
    for p in persona_store.list_personas(core, include_archived=True):
        if p.seed_key in PAIR_SEED_KEYS:
            found[p.seed_key] = p
    for key, runtime in (
        (PAIR_AUTHOR_SEED_KEY, "claude"),
        (PAIR_REVIEWER_SEED_KEY, "codex"),
    ):
        p = found.get(key)
        if p is None:
            raise PersonaMismatch(f"the {key} persona is missing; restart to reseed")
        if p.archived:
            raise PersonaMismatch(f"persona {p.name} is archived; restore it")
        if p.runtime != runtime:
            raise PersonaMismatch(
                f"persona {p.name} runs on {p.runtime}; Pair needs {runtime}"
            )
    return found[PAIR_AUTHOR_SEED_KEY].id, found[PAIR_REVIEWER_SEED_KEY].id


# end Pair Task 8
