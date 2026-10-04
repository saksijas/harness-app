"""Preset personas from the committed personas_seed.yaml.

Seeding is keyed by seed_key (a column the operator never edits): a preset the
operator renamed, edited or archived is found by its key and left alone. A
preset whose name an operator persona already holds is created as
"<name> (preset)" (or "(preset 2)", ...) instead of failing startup. The seed
is validated by the same PersonaSpec as the API, so a bad committed seed fails
a test, never production. Seeding never fails startup: a preset another
seeder created concurrently (the unique seed_key index fires) or one whose
every fallback name is taken is skipped, the latter with a warning.
"""

import logging
import sqlite3
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from switchboard.core import persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core

log = logging.getLogger(__name__)

SEED_PATH = Path(str(resources.files("switchboard") / "personas_seed.yaml"))
MAX_NAME_TRIES = 10


def load_seed(path: Path = SEED_PATH) -> list[tuple[str, PersonaSpec]]:
    """(seed_key, spec) in file order. Raises ValueError on a malformed seed."""
    try:
        raw: Any = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {exc}") from exc
    if not isinstance(raw, dict) or "personas" not in raw:
        raise ValueError(f"{path}: expected a mapping with a personas list")
    items = raw["personas"]
    if not isinstance(items, list):
        raise ValueError(f"{path}: personas must be a list")
    out: list[tuple[str, PersonaSpec]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{path}: each persona must be a mapping, got {item!r}")
        fields = dict(item)
        key = fields.pop("seed_key", None)
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{path}: persona {fields.get('name')!r} has no seed_key")
        try:
            out.append((key, PersonaSpec(**fields)))
        except (ValidationError, TypeError) as exc:
            raise ValueError(f"seed persona {key!r}: {exc}") from exc
    keys = [k for k, _ in out]
    if len(set(keys)) != len(keys):
        raise ValueError(f"{path}: a seed_key is listed twice")
    return out


def _fallback_names(name: str) -> list[str]:
    return [f"{name} (preset)"] + [
        f"{name} (preset {n})" for n in range(2, MAX_NAME_TRIES + 1)
    ]


def seed_personas(core: Core, path: Path = SEED_PATH) -> list[str]:
    """Create each preset that was never created; returns the names created
    this call. The seed file is read before any write transaction."""
    seed = load_seed(path)
    have = {
        r["seed_key"]
        for r in core.conn.execute(
            "SELECT seed_key FROM personas WHERE seed_key IS NOT NULL"
        )
    }
    created: list[str] = []
    for key, spec in seed:
        if key in have:
            continue
        candidates = [
            spec,
            *(spec.model_copy(update={"name": n}) for n in _fallback_names(spec.name)),
        ]
        for attempt in candidates:
            try:
                persona = persona_store.create_persona(core, attempt, seed_key=key)
            except persona_store.PersonaConflict:
                continue
            except sqlite3.IntegrityError:
                if _seeded(core, key):
                    break  # a concurrent seeder created this preset first
                continue  # a name taken under a different case rule
            created.append(persona.name)
            break
        else:
            log.warning(
                "seed persona %r skipped: every fallback name for %r is taken",
                key,
                spec.name,
            )
    return created


def _seeded(core: Core, key: str) -> bool:
    return (
        core.conn.execute(
            "SELECT 1 FROM personas WHERE seed_key = ?", (key,)
        ).fetchone()
        is not None
    )
