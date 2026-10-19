"""Personas, plugins and repo-setup routes (M3b Task 7).

Every route is `async def` and touches the database only from the event-loop
thread (one shared sqlite connection; Core is the only writer). Filesystem
scans (the operator plugin directory, a repo's agent setup) run in a worker
thread BEFORE any write transaction and are passed in as data. Filesystem
paths never leave this module: plugins appear by name.
"""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from switchboard.core import persona_store
from switchboard.core.agent_setup import EffectiveSetup, RepoSetup, detect_setup
from switchboard.core.models import Persona
from switchboard.core.persona_resolve import PAIR_SEED_KEYS  # Pair Task 8
from switchboard.core.persona_store import PersonaConflict
from switchboard.core.personas import (
    PersonaInvalid,
    PersonaSnapshot,
    PersonaSpec,
    check_context,
)
from switchboard.core.plugins import scan_plugins, usable_plugins
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.models import (
    PersonaOut,
    PersonaPatch,
    PluginOut,
    RepoSetupOut,
    RepoSetupReport,
    RoleMapOut,
    SetupOut,
)

MAX_ERROR_MSG = 300


def error_item(loc: Any, msg: Any, type_: Any) -> dict[str, Any]:
    """One 422 entry: `loc`, `msg` (capped: a validator message may quote the
    refused value) and `type`. Never `input` or `ctx`, so a refused body is
    not echoed back."""
    text = str(msg)
    if len(text) > MAX_ERROR_MSG:
        text = text[: MAX_ERROR_MSG - 3] + "..."
    where = [x if isinstance(x, int) else str(x) for x in loc]
    return {"loc": where, "msg": text, "type": str(type_)}


def unprocessable(exc: ValidationError | PersonaInvalid) -> HTTPException:
    """The same `{"detail": [{"loc", "msg", "type"}]}` shape the app uses for
    a request body it refuses, so the dashboard renders both alike."""
    if isinstance(exc, PersonaInvalid):
        detail = [error_item(["body"], p, "value_error") for p in exc.problems]
    else:
        detail = [
            error_item(["body", *e["loc"]], e["msg"], e["type"]) for e in exc.errors()
        ]
    return HTTPException(422, detail)


def _plain_repo(report: dict[str, Any]) -> dict[str, Any]:
    d = json.loads(json.dumps(report))  # tuples -> lists
    d["enabled_plugins"] = d.get("enabled_plugins") or {}
    return d


def setup_out(eff: EffectiveSetup, snap: PersonaSnapshot | None = None) -> SetupOut:
    """The run's effective setup with plugin names instead of paths. A plugin
    dir that is a symlink is stored at its resolved path, whose last part
    need not be the plugin's name, so the names come from the snapshot (the
    persona's plugins minus the dropped ones) when they line up."""
    d = asdict(eff)
    paths = d.pop("plugin_paths")
    dropped = [{"name": n, "reason": r} for n, r in d.pop("plugins_dropped")]
    gone = {x["name"] for x in dropped}
    loaded = [n for n in (snap.plugins if snap else ()) if n not in gone]
    names = loaded if len(loaded) == len(paths) else [Path(p).name for p in paths]
    d["repo"] = _plain_repo(d["repo"])
    return SetupOut(**d, plugins=names, plugins_dropped=dropped)


def persona_router(manager: RunManager) -> APIRouter:
    core, config = manager.core, manager.config
    router = APIRouter()

    async def usable() -> set[str]:
        # Filesystem only (no database): a worker thread is fine here.
        return set(await asyncio.to_thread(usable_plugins, config.settings.plugin_dir))

    def accounts() -> dict[str, str]:
        return {a.alias: a.provider for a in config.accounts}

    def out(p: Persona, have: set[str]) -> PersonaOut:
        reason = manager.unavailable_reason(p.runtime)
        d = asdict(p)
        seed = d.pop("seed_key")
        return PersonaOut(
            **d,
            preset=seed is not None,
            improve_only=seed == "scout",  # P5a final
            pair_only=seed in PAIR_SEED_KEYS,  # Pair Task 8
            available=reason is None,
            unavailable_reason=reason,
            warnings=[
                f"plugin {n!r} is not available" for n in p.plugins if n not in have
            ],
        )

    def found(persona_id: str) -> Persona:
        try:
            return persona_store.get_persona(core, persona_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/personas")
    async def list_personas(
        include_archived: bool = Query(default=False),
    ) -> list[PersonaOut]:
        have = await usable()
        return [
            out(p, have)
            for p in persona_store.list_personas(
                core, include_archived=include_archived
            )
        ]

    @router.post("/personas", status_code=201)
    async def create_persona(body: PersonaSpec) -> PersonaOut:
        have = await usable()
        try:
            # Create checks every plugin it names.
            check_context(body, plugins_available=have, accounts=accounts())
            created = persona_store.create_persona(core, body)
        except PersonaInvalid as exc:
            raise unprocessable(exc) from exc
        except PersonaConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return out(created, have)

    @router.get("/personas/{persona_id}")
    async def get_persona(persona_id: str) -> PersonaOut:
        return out(found(persona_id), await usable())

    @router.patch("/personas/{persona_id}")
    async def patch_persona(persona_id: str, body: PersonaPatch) -> PersonaOut:
        found(persona_id)
        changes = body.model_dump(exclude_unset=True)
        if "archived" in changes and changes["archived"] is None:
            raise HTTPException(
                422,
                [
                    {
                        "loc": ["body", "archived"],
                        "msg": "archived must be true or false",
                        "type": "bool_type",
                    }
                ],
            )
        archived = changes.pop("archived", None)
        have = await usable()  # scanned before the write transaction
        known = accounts()

        def check(spec: PersonaSpec, current: Persona) -> None:
            # Only NEWLY added plugins must be usable now: a preset naming a
            # plugin this host rejects (the stock superpowers ships hooks/)
            # stays editable; the run drops it and says why. Accounts alike:
            # an alias the operator removed later does not block an unrelated
            # edit (the run skips it); a configured one must still match.
            check_context(
                spec,
                plugins_available=have | set(current.plugins),
                accounts=known,
                accounts_kept=set(current.preferred_accounts),
            )

        try:
            if changes:
                persona_store.patch_persona(core, persona_id, changes, check=check)
            if archived is not None:
                persona_store.set_archived(core, persona_id, archived)
        except (ValidationError, PersonaInvalid) as exc:
            raise unprocessable(exc) from exc
        except PersonaConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        return out(found(persona_id), have)

    @router.get("/plugins")
    async def plugins() -> list[PluginOut]:
        scanned = await asyncio.to_thread(scan_plugins, config.settings.plugin_dir)
        return [
            PluginOut(name=i.name, usable=i.usable, problems=list(i.problems))
            for i in scanned
        ]

    @router.get("/repos/{alias}/setup")
    async def repo_setup(alias: str) -> RepoSetupReport:
        try:
            repo = config.repo(alias)
        except KeyError as exc:
            raise HTTPException(404, f"unknown repo {alias}") from exc
        setup: RepoSetup = await asyncio.to_thread(detect_setup, repo.path)
        return RepoSetupReport(
            alias=alias,
            allow_mcp=repo.allow_mcp,
            roles=[
                RoleMapOut(
                    role=r,
                    skill=s,
                    found_claude=s in setup.claude_skills,
                    found_codex=s in setup.agents_skills,
                )
                for r, s in sorted(repo.roles.items())
            ],
            setup=RepoSetupOut(**_plain_repo(asdict(setup))),
        )

    return router
