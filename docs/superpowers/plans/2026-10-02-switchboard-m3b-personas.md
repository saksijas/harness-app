# Switchboard M3b (Personas, Task Modes, Repo-native Setup) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Editable personas (Planner, Builder, Reviewer, Stack Reviewer) with per-run snapshots, task modes with role capabilities enforced for both runtimes, and a repo-native agent setup that always comes first and that personas only add a role on top of.

**Architecture:** Personas live in Core (migration version 2 on the M3a mechanism), are seeded once from a committed YAML, are validated strictly on write, and are resolved into a frozen `PersonaSnapshot` stored on the run at start. `RunManager._spec` turns the snapshot plus the repo's detected setup into the M3a runtime-neutral `RunSpec`. A `capability` (`build` | `read_only`) on the spec is enforced in `runtimes/policy.py` (shared by Claude `can_use_tool` and Codex approvals) and, for Codex, in the kernel sandbox (`writableRoots` = the artifacts directory only). The repo's own `.claude/`, `.agents/`, `.codex/`, `CLAUDE.md`, `AGENTS.md` load exactly as the CLIs load them; Switchboard adds role text, mapped repo skills and operator-owned plugins on top and never removes repo setup.

**Tech Stack:** Python 3.13, sqlite3, FastAPI (async only), pydantic v2, PyYAML, claude-agent-sdk 0.2.162, codex-cli 0.159.3, React + TypeScript + Vite + TanStack Query + openapi-typescript, vitest, pytest.

**Spec:** `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (section "M3 - Codex workers and editable personas", "Product and ownership"), design brief `.superpowers/m3/m3-design-brief.md` sections C, D, I (this plan), research `.superpowers/m3/personas-research.md` (including "Roadmap alignment"), and the M3a plan `docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation.md` whose interfaces (migrations, `RunSpec`, `CodexRuntime`, `runtimes/env.py`, reservations) this plan builds on. Work in `switchboard/` on branch `switchboard-m3`. Where M3a and the code on disk differ, M3a wins. Baseline after M3a: `cd switchboard && uv run pytest -q` all green; `cd switchboard/web-ui && npm test` green.

## Global Constraints

- Never delete anything (files, tables, columns, settings, branches, scratch dirs). Personas are archived, never deleted; unused code is marked UNUSED. `Settings.claude_model` and `Task.default_runtime` stay.
- Core is the only SQLite writer; every state change and its event row share one `core.tx()`. Every FastAPI route is `async def`. Access is Tailscale-only; no sign-in, no Web Push.
- Schema changes are additive on the M3a mechanism: migration **version 2** (M3a owns version 1, reservations). `SCHEMA` stays frozen. A pre-M3b database keeps every row; existing tasks get `mode = 'code'`, existing runs get NULL snapshots and behave exactly as before.
- Repo-native setup comes first. A persona adds a role on top; it never replaces, hides, or turns off what the repo ships. Concretely: `ClaudeAgentOptions.skills` is **never set** (it is a context filter that would hide repo skills; verified in `claude_agent_sdk/types.py`), `setting_sources` is always exactly `["project"]`, Codex loads `AGENTS.md`, `.agents/skills`, `.codex/config.toml` itself.
- Personas can only NARROW: never widen allowed tools, `auto_allow_commands`, sandbox domains or paths. No `AgentDefinition.permissionMode`. `skills` is a list of exact names (regex `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`), never `"all"`, no wildcards. Plugins only from the operator-owned `Settings.plugin_dir`; a plugin containing `hooks/`, `.mcp.json`, or `hooks`/`mcpServers` keys in its `plugin.json` is rejected. Codex personas take no plugins.
- Persona prompt text is stored in the DB / committed seed and sent by the daemon; it is never read from an agent worktree. Repo content is read only as data (parsed, size-capped), never executed and never copied into a prompt except validated skill names.
- Role capabilities are enforced in code (`runtimes/policy.py` for Claude `can_use_tool` and Codex approvals; Codex kernel sandbox `writableRoots`), never by prompt text. Capabilities: `build` (the existing M2 policy) and `read_only` (edits only under `<worktree>/.switchboard/`).
- Task modes: `deliver | plan | code | review | review_stack`. Mode is separate from persona. M3 uses mode only for default persona and capability; recipes are M4.
- `.claude/`, `.codex/`, `.agents/`, `.git` are protected from agent edits (`PROTECTED_DIRS`, casefolded).
- Tests: AGENTS.md rules. Failure modes first, tests before code, E2E is the main mechanism and ends in `tests/e2e/artifacts/m3b_flow.e2e.json`; fakes only at external boundaries (Claude SDK client, fake Codex app-server, clock). No unit tests after code.
- Frontend: `web-ui/` conventions from M2b (typed `api/client.ts`, TanStack Query hooks in `api/queries.ts`, `openapi.json` + `schema.d.ts` regenerated with the repo's script, vitest + testing-library). `npm run build` and `npm test` stay green.
- Commit trailer (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`.

## Review Focus

1. A repo that turns the persona's default plugin off on purpose (platform's `.claude/settings.json`: `"enabledPlugins": {"superpowers@claude-plugins-official": false}`) and ships its own role skills (`platform-spec`, ...): the Planner must run with the repo's mapped skill and WITHOUT that plugin, and the effective setup says why. Pinned in Tasks 5-6.
2. Odd repo setup files: invalid JSON in `.claude/settings.json`, a hook whose command is `/Users/someone/.local/bin/graphify ...` (absent on the worker host, like jo-loans), a skill symlink pointing outside the repo, a 5 MB `settings.json`, `.agents/skills/x -> ../../.claude/skills/x` (platform). Detection never raises, never follows a symlink out of the repo, reports the missing binary, and the run still starts. Pinned in Task 5 (and observed by the opt-in live test in Task 6).
3. A read-only role (plan/review) trying to change product source by every route: `Edit`/`Write` outside `.switchboard/`, `.switchboard/../src/x.py`, a symlink `.switchboard/link -> ..`, Bash `sed -i`, `git commit`, `echo > file`, `tee`, Codex `fileChange` approvals and command approvals. Denied, not asked, for edits; Bash falls back to a short read-only allowlist and otherwise goes to the operator. Pinned in Task 4.
4. Editing or archiving a persona while runs use it: a running or resumed run (including after a daemon restart) keeps its snapshot; an archived persona cannot be chosen for new tasks but an existing task that references it still resolves; two concurrent PATCHes do not corrupt the row. Pinned in Tasks 1 and 3.
5. Hostile or sloppy persona input over the API: `skills: ["all"]`, `["*"]`, `["a b"]`, a plugin name `../../etc`, a duplicate name differing only in case or surrounding spaces, 200 KB of instructions, an unknown JSON field, `capability: "root"`, a Codex persona with plugins, a PATCH that tries to change `id` or `created_at`. All answered 422 (or 409 for a name clash) with a readable message and no partial write. Pinned in Tasks 1 and 7.

---

## File Structure

Create (backend, under `switchboard/src/switchboard/`):
- `core/personas.py` - roles, modes, capabilities, `PersonaSpec` (strict validation), `PersonaSnapshot`, `check_context`.
- `core/persona_store.py` - persona table access (create, merge-patch in one transaction, archive).
- `core/persona_seed.py` + `personas_seed.yaml` - idempotent presets keyed by `seed_key`.
- `core/persona_resolve.py` - mode to persona resolution, compatibility, per-run snapshot, legacy snapshot, effective capability.
- `core/plugins.py` - operator plugin directory scan and validation (no hooks, no `.mcp.json`, no escaping symlinks).
- `core/agent_setup.py` - repo setup detection (data only), role-to-skill mapping, plugin and MCP policy, instruction composition, setup report line.
- `web/personas_api.py` - personas, plugins and repo-setup routes.

Create (frontend, under `switchboard/web-ui/src/`): `pages/Personas.tsx`, `components/PersonaForm.tsx`, `components/EffectiveSetup.tsx`, `lib/modes.ts`.

Create (tests): `tests/test_personas_core.py`, `test_persona_seed.py`, `test_plugins.py`, `test_persona_resolution.py`, `test_policy_capability.py`, `test_claude_capability.py`, `test_codex_capability.py`, `test_agent_setup.py`, `test_claude_persona_options.py`, `test_codex_persona_params.py`, `test_api_personas.py`, `test_orchestrator_persona_tools.py`, `test_doctor_personas.py`, `test_cli_personas.py`, `test_docs_m3b.py`, `live/test_persona_setup_live.py`, `e2e/test_m3b_flow.py`, `e2e/artifacts/m3b_flow.e2e.json`; web-ui `pages/Personas.test.tsx`, `components/EffectiveSetup.test.tsx`.

Modify (backend): `core/migrations.py` (version 2), `core/models.py` (`Persona`, new defaulted `Task`/`Run` fields), `core/service.py` (`create_task` mode/persona, `create_run` snapshot and setup), `core/capacity.py` (`pick_account(..., preferred)`), `core/runs.py` (resolution at start, `_snapshot`, `_spec`, `build_prompt`), `core/worktrees.py` (`.switchboard/` excluded), `core/snapshot.py` (personas in the status snapshot), `config.py` (`Settings.plugin_dir`, `RepoConfig.roles`/`allow_mcp`), `app.py` (seed at startup), `runtimes/base.py` (`allow_mcp`, `disable_mcp`), `runtimes/policy.py` (`decide`, artifacts path, protected dirs), `runtimes/claude.py` (options, capability hook), `runtimes/codex.py` (M3a file: read-only sandbox, approvals, MCP overrides, trust probe), `orchestrator/tools.py` + `prompt.py`, `web/api.py` + `web/models.py`, `doctor.py`, `cli.py`, `pyproject.toml`, `config.example/*`, `README.md`, `deploy/README.md`; fake app-server `tests/fakes/fake_codex_app_server.py` (answers `config/read`).

Modify (frontend): `api/types.ts`, `api/queries.ts`, `api/schema.d.ts` + `openapi.json` (regenerated), `App.tsx`, `pages/NewTask.tsx`, `pages/RunDetail.tsx`, `test/fixtures.ts`, `pages/NewTask.test.tsx`, `pages/RunDetail.test.tsx`.

Docs: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (as-built), `docs/superpowers/plans/README.md`, `docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md`.

## Tasks

1. Persona storage: migration, models, strict validation, Core CRUD
2. Seed presets (committed YAML) and the operator plugin directory
3. Task modes, persona resolution and the per-run snapshot
4. Role capabilities in policy, Claude and Codex (artifacts path)
5. Repo-native setup: detection, role-to-skill mapping, hooks, MCP policy, protected dirs
6. Claude and Codex runtimes apply the snapshot and the repo setup
7. API: personas CRUD, task mode and persona, effective setup, repo setup report
8. Orchestrator tools accept persona and mode
9. Dashboard: API client, queries and the Personas page
10. Dashboard: mode and persona on New task, effective setup on run detail
11. M3b E2E flow and artifact
12. Docs, doctor and execution record

### Task 1: Persona storage: migration, models, strict validation, Core CRUD

**Files:**
- Create: `switchboard/src/switchboard/core/personas.py` (constants, `PersonaSpec`, `PersonaInvalid`, `PersonaSnapshot`)
- Create: `switchboard/src/switchboard/core/persona_store.py` (DB functions)
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 2)
- Modify: `switchboard/src/switchboard/core/models.py` (`Persona`; new defaulted fields on `Task` and `Run`)
- Test: `switchboard/tests/test_personas_core.py`

**Interfaces:**
- Consumes (M3a): `migrations.MIGRATIONS` (version 1 = reservations), `migrate(conn, migrations)`, `store.SCHEMA`, `Core.tx()`, `Core._event(...)`, `Core.now()`, `service.NotFound`.
- Produces (`core/personas.py`):
  - `ROLES = ("plan", "build", "review", "review_stack", "qa")`, `MODES = ("deliver", "plan", "code", "review", "review_stack")`, `CAPABILITIES = ("build", "read_only")`, `RUNTIMES = ("claude", "codex")`.
  - `MODE_ROLE: dict[str, str] = {"deliver": "build", "plan": "plan", "code": "build", "review": "review", "review_stack": "review_stack"}`; `READ_ONLY_MODES = ("plan", "review", "review_stack")`.
  - `class PersonaSpec(BaseModel)` (`extra="forbid"`, strips whitespace): `name: str`, `description: str = ""`, `role: str`, `runtime: str`, `model: str | None`, `effort: str | None`, `instructions: str = ""`, `skills: list[str]`, `plugins: list[str]`, `capability: str`, `preferred_accounts: list[str]`.
  - `class PersonaInvalid(ValueError)` with `.problems: list[str]`.
  - `def check_context(spec, *, plugins_available: set[str] | None, accounts: dict[str, str]) -> None` raises `PersonaInvalid` (plugin must exist in the operator plugin dir; every preferred account must exist and have `provider == spec.runtime`).
  - `@dataclass(frozen=True) class PersonaSnapshot` (Task 3 fills it): `persona_id: str | None, name: str, role: str, runtime: str, model: str | None, effort: str | None, instructions: str, skills: tuple[str, ...], plugins: tuple[str, ...], capability: str, preferred_accounts: tuple[str, ...], mode: str` with `to_json() -> str` and `from_json(text) -> PersonaSnapshot`.
- Produces (`core/persona_store.py`, all take `core: Core` first): `list_personas(core, *, include_archived=False) -> list[Persona]`, `get_persona(core, persona_id) -> Persona` (raises `NotFound`), `create_persona(core, spec, *, seed_key=None) -> Persona` (raises `PersonaConflict`), `patch_persona(core, persona_id, changes: dict[str, Any], *, check=None) -> Persona` (merge + re-validate inside one `BEGIN IMMEDIATE`; `check: Callable[[PersonaSpec], None] | None`), `set_archived(core, persona_id, archived: bool) -> Persona`, `class PersonaConflict(Exception)`.
- Produces (`core/models.py`): `Persona` frozen dataclass with `from_row`; `Task.mode: str = "code"`, `Task.persona_id: str | None = None`; `Run.persona_json: str | None = None`, `Run.setup_json: str | None = None` (defaulted, appended last so existing constructors keep working).

Failure modes written down first (Review Focus 4 and 5): `skills: ["all"]` / `["*"]` / `["a b"]` / duplicates; plugin names with `/` or `..`; name that differs only by case or spaces; a 200 KB prompt; unknown field; `capability: "root"`; a codex persona with plugins; role `plan` with capability `build`; PATCH of `id`/`created_at`; two concurrent PATCHes of different fields (the second must not erase the first); archive then fetch; a pre-M3b database.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_personas_core.py
import sqlite3
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.core import migrations, persona_store
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.persona_store import PersonaConflict
from switchboard.core.personas import (
    PersonaInvalid,
    PersonaSnapshot,
    PersonaSpec,
    check_context,
)
from switchboard.core.service import Core, NotFound
from switchboard.core.store import SCHEMA, connect

GOOD = {"name": "Planner", "role": "plan", "runtime": "claude",
        "capability": "read_only", "instructions": "Plan only."}


def spec(**over) -> PersonaSpec:
    return PersonaSpec(**{**GOOD, **over})


def test_pre_m3b_database_migrates_and_keeps_rows(tmp_path: Path) -> None:
    raw = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.executescript(SCHEMA)
    migrate(raw, migrations.MIGRATIONS[:1])  # what an M3a daemon left behind
    raw.execute("INSERT INTO tasks (id,title,body,repo,status,phase,"
                "default_runtime,created_at) VALUES "
                "('t1','old','','app','draft','brainstorm','claude','n')")
    raw.close()
    core = Core(connect(tmp_path / "old.db"))
    assert schema_version(core.conn) == migrations.LATEST_VERSION >= 2
    row = core.conn.execute("SELECT mode, persona_id FROM tasks").fetchone()
    assert (row["mode"], row["persona_id"]) == ("code", None)
    assert core.conn.execute("SELECT persona_json FROM runs").fetchall() == []
    assert core.get_task("t1").mode == "code"


@pytest.mark.parametrize("bad", [
    {"skills": ["all"]}, {"skills": ["*"]}, {"skills": ["a b"]},
    {"skills": ["x", "x"]}, {"skills": ["../x"]},
    {"plugins": ["../../etc"]}, {"plugins": ["a/b"]}, {"plugins": [".hidden"]},
    {"name": "   "}, {"name": "x" * 61}, {"name": "bad\nname"},
    {"instructions": "x" * 200_000}, {"capability": "root"}, {"role": "boss"},
    {"runtime": "gemini"}, {"effort": "ludicrous"},
    {"runtime": "codex", "plugins": ["superpowers"]},
    {"runtime": "codex", "effort": "max"},
    {"role": "plan", "capability": "build"},
    {"role": "review", "capability": "build"},
    {"role": "build", "capability": "read_only"},
    {"model": "has space"}, {"unknown_field": 1},
    {"id": "p_x"}, {"created_at": "now"},
])
def test_hostile_or_sloppy_input_is_rejected(bad: dict) -> None:
    with pytest.raises(ValidationError):
        spec(**bad)


def test_context_checks_plugins_and_accounts() -> None:
    s = spec(role="build", capability="build", plugins=["superpowers"],
             preferred_accounts=["codex-a"])
    with pytest.raises(PersonaInvalid) as e:
        check_context(s, plugins_available=set(), accounts={"codex-a": "codex"})
    assert any("plugin 'superpowers'" in p for p in e.value.problems)
    assert any("codex-a" in p and "claude" in p for p in e.value.problems)
    check_context(s, plugins_available={"superpowers"}, accounts={"codex-a": "claude"})


def test_create_get_list_and_case_insensitive_name_clash(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    assert persona_store.get_persona(core, p.id).name == "Planner"
    for clash in ("planner", "PLANNER"):
        with pytest.raises(PersonaConflict):
            persona_store.create_persona(core, spec(name=clash))
    assert [x.name for x in persona_store.list_personas(core)] == ["Planner"]
    assert core.events_for("persona", p.id)[0]["kind"] == "persona.created"
    with pytest.raises(NotFound):
        persona_store.get_persona(core, "p_missing")


def test_patch_revalidates_the_merged_row_and_ignores_nothing(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    q = persona_store.patch_persona(core, p.id, {"effort": "high", "skills": ["a:b"]})
    assert (q.effort, q.skills, q.name) == ("high", ["a:b"], "Planner")
    with pytest.raises(ValidationError):  # merged row would be plan + build
        persona_store.patch_persona(core, p.id, {"capability": "build"})
    with pytest.raises(ValidationError):
        persona_store.patch_persona(core, p.id, {"id": "p_other"})
    assert persona_store.get_persona(core, p.id).capability == "read_only"
    assert core.events_for("persona", p.id)[-1]["fields"] == ["effort", "skills"]


def test_concurrent_patches_of_different_fields_both_land(tmp_path: Path) -> None:
    path = tmp_path / "c.db"
    a, b = Core(connect(path)), Core(connect(path))
    p = persona_store.create_persona(a, spec())
    barrier = threading.Barrier(2)

    def patch(core: Core, changes: dict) -> None:
        barrier.wait()
        persona_store.patch_persona(core, p.id, changes)

    threads = [threading.Thread(target=patch, args=(a, {"effort": "low"})),
               threading.Thread(target=patch, args=(b, {"description": "d"}))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    got = persona_store.get_persona(a, p.id)
    assert (got.effort, got.description) == ("low", "d")


def test_archive_hides_from_default_list_but_row_and_history_stay(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    assert persona_store.set_archived(core, p.id, True).archived is True
    assert persona_store.list_personas(core) == []
    assert [x.id for x in persona_store.list_personas(core, include_archived=True)] == [p.id]
    assert persona_store.set_archived(core, p.id, False).archived is False
    with pytest.raises(PersonaConflict):  # an archived name stays reserved
        persona_store.set_archived(core, p.id, True)
        persona_store.create_persona(core, spec())


def test_snapshot_round_trips_as_json() -> None:
    s = PersonaSnapshot(None, "Legacy", "build", "claude", None, None, "", (), (),
                        "build", (), "code")
    assert PersonaSnapshot.from_json(s.to_json()) == s
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd switchboard && uv run pytest tests/test_personas_core.py -q`
Expected: collection error `ModuleNotFoundError: switchboard.core.personas`.

- [ ] **Step 3: Migration version 2 and models**

Append to `MIGRATIONS` in `core/migrations.py` (after M3a's version 1; if another sub-plan already added 2, take the next free number and adjust the test's `>= 2` accordingly):

```python
MIGRATIONS.append((2, (
    "CREATE TABLE personas ("
    " id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',"
    " role TEXT NOT NULL, runtime TEXT NOT NULL, model TEXT, effort TEXT,"
    " instructions TEXT NOT NULL DEFAULT '', skills_json TEXT NOT NULL DEFAULT '[]',"
    " plugins_json TEXT NOT NULL DEFAULT '[]', capability TEXT NOT NULL,"
    " accounts_json TEXT NOT NULL DEFAULT '[]', seed_key TEXT,"
    " archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX personas_name_ci ON personas(lower(name))",
    "CREATE UNIQUE INDEX personas_seed_key ON personas(seed_key)"
    " WHERE seed_key IS NOT NULL",
    "ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'code'",
    "ALTER TABLE tasks ADD COLUMN persona_id TEXT",
    "ALTER TABLE runs ADD COLUMN persona_json TEXT",
    "ALTER TABLE runs ADD COLUMN setup_json TEXT",
)))
```
(`LATEST_VERSION` is computed after the list is final: if `migrations.py` computes it at import before this append, place the append above that line.)

In `core/models.py` add after `Run.created_at` / `Task.created_at` the defaulted fields, and:

```python
@dataclass(frozen=True)
class Persona:
    id: str
    name: str
    description: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    seed_key: str | None
    archived: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        return cls(
            skills=json.loads(d.pop("skills_json")),
            plugins=json.loads(d.pop("plugins_json")),
            preferred_accounts=json.loads(d.pop("accounts_json")),
            archived=bool(d.pop("archived")),
            **d,
        )
```

- [ ] **Step 4: `core/personas.py`**

```python
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROLES = ("plan", "build", "review", "review_stack", "qa")
MODES = ("deliver", "plan", "code", "review", "review_stack")
CAPABILITIES = ("build", "read_only")
RUNTIMES = ("claude", "codex")
READ_ONLY_MODES = ("plan", "review", "review_stack")
MODE_ROLE = {"deliver": "build", "plan": "plan", "code": "build",
             "review": "review", "review_stack": "review_stack"}
READ_ONLY_ROLES = ("plan", "review", "review_stack")
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"),
           "codex": ("low", "medium", "high", "xhigh")}
MAX_INSTRUCTIONS = 20_000
SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
PLUGIN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # a directory name, no dots
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PersonaInvalid(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class PersonaSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=500)
    role: Literal["plan", "build", "review", "review_stack", "qa"]
    runtime: Literal["claude", "codex"]
    model: str | None = Field(default=None, max_length=100)
    effort: str | None = None
    instructions: str = Field(default="", max_length=MAX_INSTRUCTIONS)
    skills: list[str] = Field(default_factory=list, max_length=20)
    plugins: list[str] = Field(default_factory=list, max_length=10)
    capability: Literal["build", "read_only"]
    preferred_accounts: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("name")
    @classmethod
    def _name_is_one_clean_line(cls, v: str) -> str:
        if not v.isprintable():
            raise ValueError("name must be one line of printable characters")
        return v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str | None) -> str | None:
        if v is not None and not MODEL_RE.fullmatch(v):
            raise ValueError("model has characters a model id never has")
        return v or None

    @field_validator("skills")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        for s in v:
            if s.lower() == "all" or not SKILL_RE.fullmatch(s):
                raise ValueError(f"skill {s!r} must be one exact skill name")
        return _unique(v, "skills")

    @field_validator("plugins")
    @classmethod
    def _plugins(cls, v: list[str]) -> list[str]:
        for p in v:
            if not PLUGIN_RE.fullmatch(p):
                raise ValueError(f"plugin {p!r} must be a directory name")
        return _unique(v, "plugins")

    @field_validator("preferred_accounts")
    @classmethod
    def _accounts(cls, v: list[str]) -> list[str]:
        for a in v:
            if not ACCOUNT_RE.fullmatch(a):
                raise ValueError(f"account alias {a!r} is malformed")
        return _unique(v, "preferred_accounts")

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.effort is not None and self.effort not in EFFORTS[self.runtime]:
            raise ValueError(f"effort for {self.runtime} must be one of "
                             f"{list(EFFORTS[self.runtime])}")
        if self.runtime == "codex" and self.plugins:
            raise ValueError("codex personas take no plugins")
        if self.role in READ_ONLY_ROLES and self.capability != "read_only":
            raise ValueError(f"role {self.role} requires capability read_only")
        if self.role == "build" and self.capability != "build":
            raise ValueError("role build requires capability build")
        return self


def _unique(values: list[str], what: str) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} lists a value twice")
    return values


def check_context(spec: PersonaSpec, *, plugins_available: set[str] | None,
                  accounts: dict[str, str]) -> None:
    """Write-time checks that need the operator's config. Run-time resolution
    tolerates a plugin or account that disappeared later (Task 3)."""
    problems = []
    have = plugins_available or set()
    problems += [f"plugin {p!r} is not in the operator plugin directory"
                 for p in spec.plugins if p not in have]
    for alias in spec.preferred_accounts:
        provider = accounts.get(alias)
        if provider is None:
            problems.append(f"account {alias!r} is not configured")
        elif provider != spec.runtime:
            problems.append(f"account {alias!r} is a {provider} account but the "
                            f"persona runs on {spec.runtime}")
    if problems:
        raise PersonaInvalid(problems)


@dataclass(frozen=True)
class PersonaSnapshot:
    persona_id: str | None
    name: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: tuple[str, ...]
    plugins: tuple[str, ...]
    capability: str
    preferred_accounts: tuple[str, ...]
    mode: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "PersonaSnapshot":
        d: dict[str, Any] = json.loads(text)
        for key in ("skills", "plugins", "preferred_accounts"):
            d[key] = tuple(d[key])
        return cls(**d)
```

- [ ] **Step 5: `core/persona_store.py`**

```python
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from switchboard.core.models import Persona
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id

EDITABLE = ("name", "description", "role", "runtime", "model", "effort",
            "instructions", "skills", "plugins", "capability", "preferred_accounts")


class PersonaConflict(Exception):
    pass


def _row(core: Core, persona_id: str) -> sqlite3.Row:
    row = core.conn.execute("SELECT * FROM personas WHERE id = ?", (persona_id,)).fetchone()
    if row is None:
        raise NotFound(persona_id)
    return row


def get_persona(core: Core, persona_id: str) -> Persona:
    return Persona.from_row(_row(core, persona_id))


def list_personas(core: Core, *, include_archived: bool = False) -> list[Persona]:
    sql = "SELECT * FROM personas" + ("" if include_archived else " WHERE archived = 0")
    return [Persona.from_row(r) for r in core.conn.execute(sql + " ORDER BY created_at, rowid")]


def _name_taken(core: Core, name: str, *, except_id: str | None = None) -> bool:
    folded = name.casefold()
    return any(r["name"].casefold() == folded and r["id"] != except_id
               for r in core.conn.execute("SELECT id, name FROM personas"))


def _values(spec: PersonaSpec) -> tuple[Any, ...]:
    return (spec.name, spec.description, spec.role, spec.runtime, spec.model,
            spec.effort, spec.instructions, json.dumps(spec.skills),
            json.dumps(spec.plugins), spec.capability,
            json.dumps(spec.preferred_accounts))


def create_persona(core: Core, spec: PersonaSpec, *, seed_key: str | None = None) -> Persona:
    persona_id, now = new_id("p"), core.now()
    with core.tx():
        if _name_taken(core, spec.name):
            raise PersonaConflict(f"a persona named {spec.name!r} exists")
        core.conn.execute(
            "INSERT INTO personas (name, description, role, runtime, model, effort,"
            " instructions, skills_json, plugins_json, capability, accounts_json,"
            " id, seed_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*_values(spec), persona_id, seed_key, now, now),
        )
        core._event("persona", persona_id, "persona.created", name=spec.name)
    return get_persona(core, persona_id)


def patch_persona(core: Core, persona_id: str, changes: dict[str, Any], *,
                  check: Callable[[PersonaSpec], None] | None = None) -> Persona:
    """Merge `changes` into the stored row and re-validate the WHOLE persona,
    inside one write transaction (a concurrent patch cannot be lost). Raises
    pydantic.ValidationError for an unknown/immutable field or a bad value."""
    with core.tx():
        current = Persona.from_row(_row(core, persona_id))
        merged = {k: getattr(current, k) for k in EDITABLE} | changes
        spec = PersonaSpec(**merged)  # extra="forbid": id, created_at, archived fail here
        if check is not None:
            check(spec)
        if _name_taken(core, spec.name, except_id=persona_id):
            raise PersonaConflict(f"a persona named {spec.name!r} exists")
        core.conn.execute(
            "UPDATE personas SET name=?, description=?, role=?, runtime=?, model=?,"
            " effort=?, instructions=?, skills_json=?, plugins_json=?, capability=?,"
            " accounts_json=?, updated_at=? WHERE id=?",
            (*_values(spec), core.now(), persona_id),
        )
        core._event("persona", persona_id, "persona.updated", fields=sorted(changes))
    return get_persona(core, persona_id)


def set_archived(core: Core, persona_id: str, archived: bool) -> Persona:
    with core.tx():
        _row(core, persona_id)
        core.conn.execute("UPDATE personas SET archived=?, updated_at=? WHERE id=?",
                          (int(archived), core.now(), persona_id))
        core._event("persona", persona_id,
                    "persona.archived" if archived else "persona.restored")
    return get_persona(core, persona_id)
```

`persona_store` imports `service.Core` (no cycle: service does not import it).

- [ ] **Step 6: Run the tests**

Run: `cd switchboard && uv run pytest tests/test_personas_core.py -q && uv run pytest -q`
Expected: new file PASS; whole suite PASS (the added `Task`/`Run` fields are defaulted).
Note the last archive test: `set_archived(..., True)` then a clashing create raises `PersonaConflict` because the archived row still holds the name; the first statement inside `pytest.raises` succeeding is intended.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/core/personas.py switchboard/src/switchboard/core/persona_store.py \
  switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/core/models.py \
  switchboard/tests/test_personas_core.py
git commit -m "feat(switchboard): personas table, strict validation and Core CRUD (migration 2)"
```

### Task 2: Seed presets (committed YAML) and the operator plugin directory

**Files:**
- Create: `switchboard/src/switchboard/personas_seed.yaml`
- Create: `switchboard/src/switchboard/core/persona_seed.py`
- Create: `switchboard/src/switchboard/core/plugins.py`
- Modify: `switchboard/src/switchboard/config.py` (`Settings.plugin_dir`)
- Modify: `switchboard/src/switchboard/app.py` (seed right after `capacity.sync_accounts`)
- Modify: `switchboard/pyproject.toml` (`package-data`: add `personas_seed.yaml`)
- Modify: `switchboard/config.example/switchboard.yaml` (commented `plugin_dir`)
- Test: `switchboard/tests/test_persona_seed.py`, `switchboard/tests/test_plugins.py`

**Interfaces:**
- Consumes (Task 1): `PersonaSpec`, `persona_store.create_persona(core, spec, *, seed_key=None)`, `persona_store.list_personas`.
- Produces (`core/persona_seed.py`): `SEED_PATH: Path`, `load_seed(path: Path = SEED_PATH) -> list[tuple[str, PersonaSpec]]` (`(seed_key, spec)`, raises `ValueError` on a malformed seed), `seed_personas(core: Core, path: Path = SEED_PATH) -> list[str]` (names created this call).
- Produces (`core/plugins.py`): `@dataclass(frozen=True) PluginInfo: name: str; path: Path; problems: tuple[str, ...]` with property `usable`; `scan_plugins(plugin_dir: Path | None) -> list[PluginInfo]` (sorted by name; `[]` for `None`/missing dir); `usable_plugins(plugin_dir: Path | None) -> dict[str, Path]` (name to path, only plugins with no problems); `plugin_problems(path: Path) -> list[str]`.
- Produces (`config.py`): `Settings.plugin_dir: Path | None = None` (must be absolute when set).

**Decisions.** (1) Seeding is keyed by `seed_key`, a column the operator never edits: a preset the operator renamed, edited or archived is found by its key and never recreated or overwritten. (2) A seed whose name is taken by an operator-created persona is created as `"<name> (preset)"` rather than failing startup. (3) `model: null` in the seed means "the runtime's default" (resolved at snapshot time from `Settings.default_model`), so a model upgrade is one config change. (4) The seed is validated by the same `PersonaSpec` as the API (a bad committed seed fails a test, never production). (5) Plugin namespaces: a plugin directory `<plugin_dir>/superpowers/` must carry `.claude-plugin/plugin.json` whose `name` equals the directory name, so a persona's `plugins: ["superpowers"]` and a skill `superpowers:writing-plans` mean the same thing.

Failure modes first: a plugin with `hooks/` or `.mcp.json` or hook/MCP keys in `plugin.json`; a symlink inside a plugin pointing outside it; `plugin.json` that is invalid JSON; plugin dir missing or a file; directory name differs from the manifest name; seeding twice; seeding after the operator edited, renamed or archived a preset; an operator persona already named "Planner".

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_plugins.py
import json
from pathlib import Path

import pytest

from switchboard.core.plugins import plugin_problems, scan_plugins, usable_plugins


def make_plugin(root: Path, name: str = "superpowers", **manifest) -> Path:
    path = root / name
    (path / ".claude-plugin").mkdir(parents=True)
    (path / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1", **manifest})
    )
    (path / "skills" / "writing-plans").mkdir(parents=True)
    (path / "skills" / "writing-plans" / "SKILL.md").write_text("---\nname: writing-plans\n---\n")
    return path


def test_a_clean_plugin_is_usable(tmp_path: Path) -> None:
    make_plugin(tmp_path)
    assert usable_plugins(tmp_path) == {"superpowers": tmp_path / "superpowers"}


def test_no_directory_means_no_plugins(tmp_path: Path) -> None:
    assert scan_plugins(None) == []
    assert scan_plugins(tmp_path / "missing") == []
    (tmp_path / "file").write_text("x")
    assert scan_plugins(tmp_path / "file") == []


@pytest.mark.parametrize("break_it, expect", [
    (lambda p: (p / "hooks").mkdir(), "hooks/"),
    (lambda p: (p / ".mcp.json").write_text("{}"), ".mcp.json"),
    (lambda p: (p / ".claude-plugin" / "plugin.json").write_text('{"name":"superpowers","hooks":{}}'), "hooks"),
    (lambda p: (p / ".claude-plugin" / "plugin.json").write_text('{"name":"superpowers","mcpServers":{}}'), "mcpServers"),
    (lambda p: (p / ".claude-plugin" / "plugin.json").write_text("{nope"), "plugin.json"),
    (lambda p: (p / ".claude-plugin" / "plugin.json").write_text('{"name":"other"}'), "name"),
    (lambda p: (p / ".claude-plugin" / "plugin.json").unlink(), "plugin.json"),
    (lambda p: (p / "skills" / "leak").symlink_to("/etc"), "symlink"),
])
def test_plugins_that_could_run_code_or_escape_are_rejected(tmp_path: Path, break_it, expect: str) -> None:
    plugin = make_plugin(tmp_path)
    break_it(plugin)
    problems = plugin_problems(plugin)
    assert any(expect in p for p in problems), problems
    assert "superpowers" not in usable_plugins(tmp_path)
    assert scan_plugins(tmp_path)[0].usable is False
```

```python
# switchboard/tests/test_persona_seed.py
from pathlib import Path

import pytest

from switchboard.core import persona_store
from switchboard.core.persona_seed import SEED_PATH, load_seed, seed_personas
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core


def test_the_committed_seed_is_valid_and_has_the_four_presets() -> None:
    seed = load_seed()
    assert [s.name for _, s in seed] == ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
    by_key = {k: s for k, s in seed}
    assert by_key["planner"].capability == "read_only" and by_key["planner"].role == "plan"
    assert by_key["builder"].capability == "build"
    assert by_key["reviewer"].runtime == "codex" and by_key["reviewer"].plugins == []
    assert by_key["stack_reviewer"].role == "review_stack"
    assert all(s.model is None for s in by_key.values())  # runtime default


def test_seeding_is_idempotent(core: Core) -> None:
    assert seed_personas(core) == ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
    assert seed_personas(core) == []
    assert len(persona_store.list_personas(core)) == 4


def test_operator_edits_renames_and_archives_survive_reseeding(core: Core) -> None:
    seed_personas(core)
    planner = next(p for p in persona_store.list_personas(core) if p.name == "Planner")
    persona_store.patch_persona(core, planner.id, {"name": "Architect", "effort": "low"})
    builder = next(p for p in persona_store.list_personas(core) if p.name == "Builder")
    persona_store.set_archived(core, builder.id, True)
    assert seed_personas(core) == []
    names = {p.name: p for p in persona_store.list_personas(core, include_archived=True)}
    assert set(names) == {"Architect", "Builder", "Reviewer", "Stack Reviewer"}
    assert names["Architect"].effort == "low" and names["Builder"].archived


def test_an_operator_persona_with_a_preset_name_is_not_overwritten(core: Core) -> None:
    mine = persona_store.create_persona(core, PersonaSpec(
        name="planner", role="plan", runtime="claude", capability="read_only",
        instructions="mine"))
    assert "Planner (preset)" in seed_personas(core)
    assert persona_store.get_persona(core, mine.id).instructions == "mine"


def test_a_malformed_seed_fails_loudly(tmp_path: Path) -> None:
    bad = tmp_path / "seed.yaml"
    bad.write_text("personas:\n  - seed_key: x\n    name: X\n    role: plan\n"
                   "    runtime: claude\n    capability: build\n")
    with pytest.raises(ValueError, match="x"):
        load_seed(bad)
    bad.write_text("personas:\n  - {seed_key: a, name: A, role: build, runtime: claude, capability: build}\n"
                   "  - {seed_key: a, name: B, role: build, runtime: claude, capability: build}\n")
    with pytest.raises(ValueError, match="twice"):
        load_seed(bad)
    assert SEED_PATH.is_file()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_plugins.py tests/test_persona_seed.py -q`
Expected: collection errors (`ModuleNotFoundError: switchboard.core.plugins`).

- [ ] **Step 3: The seed file**

`switchboard/src/switchboard/personas_seed.yaml` (instructions are the ROLE only; the artifacts-path rule, the repo-first rule and the mapped repo skill are added by composition in Task 5, so an edit cannot remove them):

```yaml
# Preset personas, created once per database by persona_seed.seed_personas.
# After that the database is the source of truth: edit them in the dashboard.
# model: null = the runtime's default (Settings.default_model).
personas:
  - seed_key: planner
    name: Planner
    description: Turns a request into a written plan. Cannot change product source.
    role: plan
    runtime: claude
    effort: high
    capability: read_only
    plugins: [superpowers]
    skills: [superpowers:brainstorming, superpowers:writing-plans]
    instructions: |
      You are the Planner. Produce a plan, not code. Understand the request and
      the repository first, ask the operator when a product decision is needed,
      then write a concrete, step-by-step plan with files, tests and risks.
      Finish with a short summary and the path of your plan file.

  - seed_key: builder
    name: Builder
    description: Implements a task in its own worktree and commits the work.
    role: build
    runtime: claude
    effort: high
    capability: build
    plugins: [superpowers]
    skills: [superpowers:test-driven-development, superpowers:verification-before-completion]
    instructions: |
      You are the Builder. Implement the task in this worktree, test first,
      commit with clear messages, and verify before you say you are done.
      Finish with a summary of what changed and how you verified it.

  - seed_key: reviewer
    name: Reviewer
    description: Reviews a branch for correctness and risk. Cannot change product source.
    role: review
    runtime: codex
    capability: read_only
    instructions: |
      You are the Reviewer. Review the branch against its base for bugs,
      missing tests and risky changes. Do not fix anything. Write findings,
      most serious first, each with file and line, to your review file.
      Finish with a verdict: approve, or request changes.

  - seed_key: stack_reviewer
    name: Stack Reviewer
    description: Reviews a stack of dependent branches as one change. Cannot change product source.
    role: review_stack
    runtime: claude
    effort: high
    capability: read_only
    instructions: |
      You are the Stack Reviewer. Review the whole stack of dependent
      branches as one change: ordering, interfaces between layers, and
      anything that only breaks when the layers combine. Do not fix anything.
      Write findings, most serious first, to your review file, and finish
      with a verdict.
```

- [ ] **Step 4: `core/persona_seed.py`**

```python
from importlib import resources
from pathlib import Path

import yaml
from pydantic import ValidationError

from switchboard.core import persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core

SEED_PATH = Path(str(resources.files("switchboard") / "personas_seed.yaml"))


def load_seed(path: Path = SEED_PATH) -> list[tuple[str, PersonaSpec]]:
    raw = yaml.safe_load(path.read_text()) or {}
    out: list[tuple[str, PersonaSpec]] = []
    for item in raw.get("personas", []):
        key = str(item.pop("seed_key", ""))
        try:
            out.append((key, PersonaSpec(**item)))
        except (ValidationError, TypeError) as exc:
            raise ValueError(f"seed persona {key!r}: {exc}") from exc
    keys = [k for k, _ in out]
    if not all(keys) or len(set(keys)) != len(keys):
        raise ValueError("seed personas need unique seed_key values (listed twice or empty)")
    return out


def seed_personas(core: Core, path: Path = SEED_PATH) -> list[str]:
    """Create each preset that was never created. Existing rows (edited,
    renamed, archived) are found by seed_key and left alone."""
    have = {r["seed_key"] for r in core.conn.execute(
        "SELECT seed_key FROM personas WHERE seed_key IS NOT NULL")}
    created: list[str] = []
    for key, spec in load_seed(path):
        if key in have:
            continue
        try:
            persona = persona_store.create_persona(core, spec, seed_key=key)
        except persona_store.PersonaConflict:
            spec = spec.model_copy(update={"name": f"{spec.name} (preset)"})
            persona = persona_store.create_persona(core, spec, seed_key=key)
        created.append(persona.name)
    return created
```

Wire in `app.build`: after `capacity.sync_accounts(core, config.accounts)` add `persona_seed.seed_personas(core)` (import `from switchboard.core import capacity, persona_seed`). `pyproject.toml`: `switchboard = ["web/templates/*.html", "personas_seed.yaml"]`.

- [ ] **Step 5: `core/plugins.py`**

```python
import json
import os
from dataclasses import dataclass
from pathlib import Path

MAX_ENTRIES = 5000
FORBIDDEN_MANIFEST_KEYS = ("hooks", "mcpServers", "lspServers")


@dataclass(frozen=True)
class PluginInfo:
    name: str
    path: Path
    problems: tuple[str, ...]

    @property
    def usable(self) -> bool:
        return not self.problems


def plugin_problems(path: Path) -> list[str]:
    """Why `path` may not be loaded as a Claude plugin. Plugins are loaded with
    --plugin-dir, so their hooks run outside can_use_tool and their MCP servers
    start unasked: neither is allowed, and nothing may point outside the dir."""
    problems: list[str] = []
    manifest = path / ".claude-plugin" / "plugin.json"
    if not manifest.is_file():
        problems.append("missing .claude-plugin/plugin.json")
    else:
        try:
            data = json.loads(manifest.read_text())
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as exc:
            problems.append(f"plugin.json is not valid JSON: {exc}")
        else:
            if data.get("name") != path.name:
                problems.append(f"plugin.json name {data.get('name')!r} must equal "
                                f"the directory name {path.name!r}")
            problems += [f"plugin.json defines {k} (not allowed)"
                         for k in FORBIDDEN_MANIFEST_KEYS if k in data]
    if (path / "hooks").exists():
        problems.append("contains hooks/ (not allowed)")
    if (path / ".mcp.json").exists():
        problems.append("contains .mcp.json (not allowed)")
    root, seen = path.resolve(), 0
    for base, dirs, files in os.walk(path):
        for entry in (*dirs, *files):
            seen += 1
            full = Path(base) / entry
            if full.is_symlink() and not full.resolve().is_relative_to(root):
                problems.append(f"symlink {full.relative_to(path)} points outside the plugin")
        if seen > MAX_ENTRIES:
            problems.append("too many files")
            break
    return problems


def scan_plugins(plugin_dir: Path | None) -> list[PluginInfo]:
    if plugin_dir is None or not plugin_dir.is_dir():
        return []
    return [PluginInfo(p.name, p, tuple(plugin_problems(p)))
            for p in sorted(plugin_dir.iterdir()) if p.is_dir() and not p.name.startswith(".")]


def usable_plugins(plugin_dir: Path | None) -> dict[str, Path]:
    return {i.name: i.path for i in scan_plugins(plugin_dir) if i.usable}
```

`os.walk` does not follow directory symlinks (they appear in `dirs` and are checked by `is_symlink`), so a link to `/etc` is reported, not walked.

- [ ] **Step 6: `Settings.plugin_dir`**

In `config.py` add `plugin_dir: Path | None = None` to `Settings` and a validator:

```python
    @field_validator("plugin_dir")
    @classmethod
    def _plugin_dir_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("plugin_dir must be an absolute path")
        return v
```
and in `config.example/switchboard.yaml` add, commented: `# plugin_dir: /srv/switchboard/plugins   # operator-owned Claude plugins personas may use (no hooks, no .mcp.json)`. Add a test in `tests/test_config.py` (reuse that file's helpers) that `plugin_dir: relative/x` raises `ValidationError`.

- [ ] **Step 7: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_plugins.py tests/test_persona_seed.py tests/test_config.py tests/test_app.py -q && uv run pytest -q`
Expected: PASS. (`tests/test_app.py` builds the app: a DB created there now has the four presets; fix any test that asserts an empty personas table by listing only non-seed rows.)

```bash
git add switchboard/src/switchboard/personas_seed.yaml switchboard/src/switchboard/core/persona_seed.py \
  switchboard/src/switchboard/core/plugins.py switchboard/src/switchboard/config.py \
  switchboard/src/switchboard/app.py switchboard/pyproject.toml switchboard/config.example/switchboard.yaml \
  switchboard/tests/test_persona_seed.py switchboard/tests/test_plugins.py switchboard/tests/test_config.py
git commit -m "feat(switchboard): seeded persona presets and the operator plugin directory"
```

### Task 3: Task modes, persona resolution and the per-run snapshot

**Files:**
- Create: `switchboard/src/switchboard/core/persona_resolve.py`
- Modify: `switchboard/src/switchboard/core/service.py` (`create_task(mode, persona_id)`, `create_run(persona_json, setup_json)`)
- Modify: `switchboard/src/switchboard/core/capacity.py` (`pick_account(..., preferred=())`)
- Modify: `switchboard/src/switchboard/core/runs.py` (`start_task`, `_spec`, `build_prompt`, `pump_queue`)
- Test: `switchboard/tests/test_persona_resolution.py`

**Interfaces:**
- Consumes (Task 1-2): `persona_store.get_persona/list_personas`, `PersonaSnapshot`, `MODE_ROLE`, `READ_ONLY_MODES`, `seed_personas`. Consumes (M3a): `RunSpec` (fields `runtime, effort, instructions, skills, plugins, capability`), `Settings.default_model(runtime)`, `create_run(..., bind_reservation)`, the claim-first `start_task`.
- Produces (`core/persona_resolve.py`): `class PersonaMismatch(ValueError)`; `compatible(mode: str, persona: Persona) -> bool`; `default_persona(core, mode: str, runtime: str | None = None) -> Persona | None`; `choose_for_new_task(core, *, mode: str, persona_id: str | None, runtime: str | None) -> tuple[Persona | None, str]` (the persona and the runtime the task will use; raises `PersonaMismatch`); `snapshot_for(core, task: Task, runtime: str | None = None) -> PersonaSnapshot`; `legacy_snapshot(runtime: str, role: str, mode: str) -> PersonaSnapshot`; `effective_capability(mode: str, capability: str) -> str`.
- Produces (`Core`): `create_task(..., mode: str = "code", persona_id: str | None = None)` (raises `ValueError` for an unknown mode; stores both; the `task.created` event carries them); `create_run(..., persona_json: str | None = None, setup_json: str | None = None)`.
- Produces (`capacity`): `pick_account(core, provider: str, preferred: Sequence[str] = ()) -> str | None` (the first eligible account in `preferred` order, else the first eligible by alias). M3c's usage-aware selection must keep this keyword.
- Produces (`RunManager`): `start_task(task_id, *, runtime=None, role=None, prompt=None)` (role defaults to the snapshot's role); `_snapshot(run) -> PersonaSnapshot`; `build_prompt(task, capability="build") -> str`.

**Decisions.**
1. **Existing tasks are `code`.** `mode` defaults to `code`, whose default persona is Builder (`build` capability), i.e. exactly the M2 behaviour. The API and the orchestrator tools always run `choose_for_new_task` and store the resolved `persona_id`, so a task's persona and runtime never disagree (the persona's content is still read at run start, so edits apply). `persona_id` NULL only for pre-M3b rows and direct `Core.create_task` callers: those resolve the mode's default persona for `Task.default_runtime` at start.
2. **Mode picks the role, persona picks the config.** `compatible`: the persona's role equals `MODE_ROLE[mode]`, except `qa` personas are allowed in `code`/`deliver`. A mismatch is a 422/tool error at creation, never a silent substitution.
3. **Persona decides runtime; `Task.default_runtime` is kept in sync.** An explicit persona sets the task's runtime; an explicit runtime that contradicts it is refused. Without a persona the default is the first non-archived persona with the mode's role and that runtime; a `code`/`deliver` task with none (e.g. a `codex` task before any codex builder exists) falls back to a legacy snapshot (empty instructions, `build` capability), so M3a Codex tasks keep working. A read-only mode with no persona is refused.
4. **The snapshot is taken at run start and never re-read.** `runs.persona_json` is written in the `create_run` transaction; `_spec` (also used for resume after a restart) reads only that column. An old run (NULL) gets `legacy_snapshot`.
5. **Mode can only narrow.** `effective_capability(mode, capability)` is `read_only` when the mode is `plan`/`review`/`review_stack` OR the persona says so, whatever the persona row contains.

Failure modes first (Review Focus 4): edit a persona after a run started, then resume it (also in a fresh `RunManager` on the same DB); archive a persona a task already references; archive every persona of a read-only role; `start_task` for a task whose explicit persona runs on another runtime; preferred account unusable or on cooldown; a pre-M3b run with no snapshot.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_persona_resolution.py
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import AccountConfig, Config
from switchboard.core import capacity, persona_store
from switchboard.core.persona_resolve import (
    PersonaMismatch, choose_for_new_task, effective_capability, legacy_snapshot,
    snapshot_for)
from switchboard.core.persona_seed import seed_personas
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def duo(tmp_path: Path, config: Config) -> SimpleNamespace:
    """Claude + Codex fakes, three accounts, the four seeded personas."""
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa"))
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    seed_personas(core)
    capacity.sync_accounts(core, config.accounts)
    claude, codex = FakeRuntime(), FakeRuntime()
    manager = RunManager(core, config, {"claude": claude, "codex": codex})
    claude.callbacks = codex.callbacks = manager
    return SimpleNamespace(core=core, manager=manager, claude=claude, codex=codex,
                           config=config, db=tmp_path / "db.sqlite")


def pid(core: Core, name: str) -> str:
    return next(p.id for p in persona_store.list_personas(core, include_archived=True)
                if p.name == name)


def test_modes_pick_their_default_persona(duo) -> None:
    c = duo.core
    for mode, name, runtime in [("code", "Builder", "claude"), ("deliver", "Builder", "claude"),
                                ("plan", "Planner", "claude"), ("review", "Reviewer", "codex"),
                                ("review_stack", "Stack Reviewer", "claude")]:
        persona, rt = choose_for_new_task(c, mode=mode, persona_id=None, runtime=None)
        assert (persona.name, rt) == (name, runtime), mode


@pytest.mark.parametrize("mode, name, runtime, message", [
    ("plan", "Builder", None, "role"),         # wrong role for the mode
    ("code", "Planner", None, "role"),
    ("code", "Builder", "codex", "runs on claude"),
    ("review", "Reviewer", "claude", "runs on codex"),
])
def test_incompatible_choices_are_refused(duo, mode, name, runtime, message) -> None:
    with pytest.raises(PersonaMismatch, match=message):
        choose_for_new_task(duo.core, mode=mode, persona_id=pid(duo.core, name), runtime=runtime)


def test_unknown_mode_unknown_and_archived_persona(duo) -> None:
    with pytest.raises(ValueError, match="mode"):
        duo.core.create_task("t", "app", mode="yolo")
    with pytest.raises(PersonaMismatch, match="unknown persona"):
        choose_for_new_task(duo.core, mode="code", persona_id="p_nope", runtime=None)
    persona_store.set_archived(duo.core, pid(duo.core, "Builder"), True)
    with pytest.raises(PersonaMismatch, match="archived"):
        choose_for_new_task(duo.core, mode="code", persona_id=pid(duo.core, "Builder"), runtime=None)


def test_codex_code_task_without_a_codex_builder_uses_the_legacy_snapshot(duo) -> None:
    persona, rt = choose_for_new_task(duo.core, mode="code", persona_id=None, runtime="codex")
    assert (persona, rt) == (None, "codex")
    snap = legacy_snapshot("codex", "build", "code")
    assert (snap.capability, snap.instructions, snap.persona_id) == ("build", "", None)


def test_read_only_mode_wins_over_whatever_the_row_says(duo) -> None:
    assert effective_capability("plan", "build") == "read_only"
    assert effective_capability("code", "read_only") == "read_only"
    assert effective_capability("code", "build") == "build"
    duo.core.conn.execute("UPDATE personas SET capability='build' WHERE name='Planner'")
    task = duo.core.create_task("t", "app", mode="plan")
    snap = snapshot_for(duo.core, task)
    assert snap.capability == "read_only"


async def test_a_run_keeps_the_persona_it_started_with(duo) -> None:
    task = duo.core.create_task("t", "app", mode="code")
    run = await duo.manager.start_task(task.id)
    before = duo.manager._spec(run)
    assert (run.role, before.capability, before.runtime) == ("build", "build", "claude")
    assert before.instructions.startswith("You are the Builder")
    assert before.model == duo.config.settings.default_model("claude")
    persona_store.patch_persona(duo.core, pid(duo.core, "Builder"),
                                {"instructions": "NEW TEXT", "effort": "low", "model": "other-model"})
    assert duo.manager._spec(duo.core.get_run(run.id)) == before
    reborn = RunManager(Core(connect(duo.db)), duo.config, {"claude": duo.claude})  # restart
    assert reborn._spec(reborn.core.get_run(run.id)) == before
    later = await duo.manager.start_task(duo.core.create_task("u", "app").id)
    spec = duo.manager._spec(later)
    assert (spec.instructions, spec.effort, spec.model) == ("NEW TEXT", "low", "other-model")


async def test_an_explicit_archived_persona_still_runs_its_existing_task(duo) -> None:
    task = duo.core.create_task("t", "app", mode="code", persona_id=pid(duo.core, "Builder"))
    persona_store.set_archived(duo.core, pid(duo.core, "Builder"), True)
    run = await duo.manager.start_task(task.id)
    assert duo.manager._spec(run).instructions.startswith("You are the Builder")


async def test_read_only_mode_with_no_persona_is_parked_not_started(duo) -> None:
    for p in persona_store.list_personas(duo.core):
        if p.role == "plan":
            persona_store.set_archived(duo.core, p.id, True)
    task = duo.core.create_task("t", "app", mode="plan", queued=True)
    assert await duo.manager.pump_queue() == []
    assert duo.core.get_task(task.id).status == "draft"
    assert any(e["kind"] == "task.start_failed" for e in duo.core.events_for("task", task.id))
    with pytest.raises(PersonaMismatch):
        await duo.manager.start_task(task.id)


async def test_preferred_account_first_then_fallback(duo) -> None:
    persona_store.patch_persona(duo.core, pid(duo.core, "Builder"),
                                {"preferred_accounts": ["claude-b", "claude-a"]})
    run = await duo.manager.start_task(duo.core.create_task("t", "app").id)
    assert run.account == "claude-b"
    capacity.mark_unusable(duo.core, "claude-b")
    run2 = await duo.manager.start_task(duo.core.create_task("u", "app").id)
    assert run2.account == "claude-a"


async def test_a_pre_m3b_run_has_a_legacy_snapshot(duo) -> None:
    task = duo.core.create_task("t", "app")
    run = await duo.manager.start_task(task.id)
    duo.core.conn.execute("UPDATE runs SET persona_json = NULL WHERE id = ?", (run.id,))
    spec = duo.manager._spec(duo.core.get_run(run.id))
    assert (spec.capability, spec.instructions) == ("build", "")


async def test_task_prompt_for_read_only_modes_forbids_commits(duo) -> None:
    run = await duo.manager.start_task(duo.core.create_task("Plan it", "app", mode="plan").id)
    prompt = duo.claude.started[-1][1]
    assert ".switchboard/" in prompt and "Commit your work" not in prompt
    assert run.role == "plan"
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_persona_resolution.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.core.persona_resolve`).

- [ ] **Step 3: `core/persona_resolve.py`**

```python
from switchboard.core import persona_store
from switchboard.core.models import Persona, Task
from switchboard.core.personas import (
    MODE_ROLE, MODES, READ_ONLY_MODES, PersonaSnapshot)
from switchboard.core.service import Core, NotFound


class PersonaMismatch(ValueError):
    """The persona cannot serve this mode/runtime (shown to the operator)."""


def effective_capability(mode: str, capability: str) -> str:
    return "read_only" if mode in READ_ONLY_MODES or capability == "read_only" else "build"


def compatible(mode: str, persona: Persona) -> bool:
    if persona.role == MODE_ROLE[mode]:
        return True
    return mode in ("code", "deliver") and persona.role == "qa"


def default_persona(core: Core, mode: str, runtime: str | None = None) -> Persona | None:
    """First non-archived persona (creation order) for the mode's role."""
    for p in persona_store.list_personas(core):
        if compatible(mode, p) and (runtime is None or p.runtime == runtime):
            return p
    return None


def _explicit(core: Core, mode: str, persona_id: str, runtime: str | None) -> Persona:
    try:
        p = persona_store.get_persona(core, persona_id)
    except NotFound as exc:
        raise PersonaMismatch(f"unknown persona {persona_id}") from exc
    if not compatible(mode, p):
        raise PersonaMismatch(
            f"persona {p.name} has role {p.role}; mode {mode} needs role {MODE_ROLE[mode]}")
    if runtime is not None and runtime != p.runtime:
        raise PersonaMismatch(f"persona {p.name} runs on {p.runtime}, not {runtime}")
    return p


def choose_for_new_task(core: Core, *, mode: str, persona_id: str | None,
                        runtime: str | None) -> tuple[Persona | None, str]:
    if mode not in MODES:
        raise PersonaMismatch(f"unknown mode {mode!r}; one of {list(MODES)}")
    if persona_id is not None:
        p = _explicit(core, mode, persona_id, runtime)
        if p.archived:
            raise PersonaMismatch(f"persona {p.name} is archived")
        return p, p.runtime
    p = default_persona(core, mode, runtime)
    if p is not None:
        return p, p.runtime
    if mode in READ_ONLY_MODES:
        raise PersonaMismatch(f"no persona for mode {mode}"
                              + (f" on {runtime}" if runtime else "")
                              + "; create or restore one on the Personas page")
    return None, runtime or "claude"


def legacy_snapshot(runtime: str, role: str, mode: str) -> PersonaSnapshot:
    return PersonaSnapshot(None, "(no persona)", role, runtime, None, None, "", (), (),
                           effective_capability(mode, "build"), (), mode)


def snapshot_for(core: Core, task: Task, runtime: str | None = None) -> PersonaSnapshot:
    """Resolve the persona for a run starting now. An explicit (even archived)
    persona on the task wins; otherwise the mode's default for the runtime."""
    if task.persona_id:
        p = _explicit(core, task.mode, task.persona_id, runtime)
    else:
        p = default_persona(core, task.mode, runtime or task.default_runtime)
        if p is None:
            if task.mode in READ_ONLY_MODES:
                raise PersonaMismatch(f"no persona for mode {task.mode} on "
                                      f"{runtime or task.default_runtime}")
            return legacy_snapshot(runtime or task.default_runtime,
                                   MODE_ROLE[task.mode], task.mode)
    return PersonaSnapshot(
        p.id, p.name, p.role, p.runtime, p.model, p.effort,
        p.instructions, tuple(p.skills), tuple(p.plugins),
        effective_capability(task.mode, p.capability), tuple(p.preferred_accounts),
        task.mode)
```

- [ ] **Step 4: `Core.create_task` / `create_run`**

In `create_task` add keyword params `mode: str = "code", persona_id: str | None = None`; first line `if mode not in MODES: raise ValueError(f"unknown mode {mode!r}")` (import `MODES` from `core.personas`); extend the INSERT with `mode, persona_id` and the `task.created` event with `mode=mode, persona_id=persona_id`. In `create_run` add `persona_json: str | None = None, setup_json: str | None = None` after `bind_reservation`, add both columns to the INSERT, and add `persona=snap name` is not needed (the snapshot is in the row). `capacity.pick_account`:

```python
def pick_account(core: Core, provider: str, preferred: Sequence[str] = ()) -> str | None:
    rows = core.conn.execute(
        f"""SELECT a.alias FROM accounts a
            WHERE a.provider = ? AND a.usable = 1
              AND (a.cooldown_until IS NULL OR a.cooldown_until <= ?)
              AND (SELECT COUNT(*) FROM runs r WHERE r.account = a.alias
                   AND r.status IN ({_ACTIVE})) < a.max_runs
            ORDER BY a.alias""",
        (provider, core.now()),
    ).fetchall()
    eligible = [r["alias"] for r in rows]
    for alias in preferred:
        if alias in eligible:
            return alias
    return eligible[0] if eligible else None
```
(import `Sequence` from `collections.abc`; M3c may extend the SQL but keeps the `preferred` loop.)

- [ ] **Step 5: `RunManager`**

At the top of `start_task` (before the M3a claim): replace `runtime = runtime or task.default_runtime` with

```python
        snap = persona_resolve.snapshot_for(self.core, task, runtime)  # PersonaMismatch before any claim
        runtime = snap.runtime
        role = role or snap.role
```
change the signature default `role: str | None = None`; call `capacity.pick_account(self.core, runtime, snap.preferred_accounts)`; and pass `persona_json=snap.to_json()` to `create_run(...)`. In `pump_queue` add next to the `WorktreeError` handler: `except persona_resolve.PersonaMismatch as exc: await self._park(task.id, str(exc)); continue`. Add:

```python
    def _snapshot(self, run: Run) -> PersonaSnapshot:
        if run.persona_json:
            return PersonaSnapshot.from_json(run.persona_json)
        return persona_resolve.legacy_snapshot(
            run.runtime, run.role, self.core.get_task(run.task_id).mode)
```
and in `_spec` replace the `model=` line and add the persona fields (`snap = self._snapshot(run)`):

```python
            model=snap.model or self.config.settings.default_model(run.runtime),
            runtime=run.runtime,
            effort=snap.effort,
            instructions=snap.instructions,
            skills=snap.skills,
            plugins=snap.plugins,
            capability=snap.capability,
```
`build_prompt(task, capability="build")`: keep the current text for `build`; for `read_only` the last paragraph becomes `"Work in the current directory. You cannot change product source. Write your output as files under .switchboard/ in the current directory (create it if needed). Ask with AskUserQuestion when a product decision is needed. When finished, summarize your result and name the file."` Callers: `start_task` passes `snap.capability`; `_deliver` passes `self._snapshot(run).capability`.

- [ ] **Step 6: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_persona_resolution.py -q && uv run pytest -q`
Expected: PASS (existing tests keep passing: `mode` defaults to `code`, no persona is required for them because `config`/`harness` do not seed; the legacy snapshot path keeps their specs unchanged).

```bash
git add switchboard/src/switchboard/core/persona_resolve.py switchboard/src/switchboard/core/service.py \
  switchboard/src/switchboard/core/capacity.py switchboard/src/switchboard/core/runs.py \
  switchboard/tests/test_persona_resolution.py
git commit -m "feat(switchboard): task modes, persona resolution and per-run persona snapshots"
```

### Task 4: Role capabilities in policy, Claude and Codex (artifacts path)

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/policy.py` (`PROTECTED_DIRS`, `ARTIFACTS_DIR`, `Decision`, `is_path_in_artifacts`, `decide`)
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (`_can_use_tool` uses `decide`; in-process `PreToolUse` hook for read-only runs)
- Modify: `switchboard/src/switchboard/runtimes/codex.py` (M3a: read-only sandbox params, file-change approvals)
- Test: `switchboard/tests/test_policy_capability.py`, `switchboard/tests/test_claude_capability.py`, `switchboard/tests/test_codex_capability.py`

**Interfaces:**
- Consumes (M3a): `RunSpec.capability` (`"build" | "read_only"`), `CodexRuntime._thread_params/_turn_params/_on_request`, tests helpers `make`, `settle`, `file_turn`, `change`, `item` from `tests/test_codex_runtime.py`; `FakeClient`, `Recorder`, `spec` from `tests/test_claude_runtime.py`.
- Produces (`runtimes/policy.py`):
  - `PROTECTED_DIRS = {".claude", ".git", ".codex", ".agents"}` (casefolded compare, as before; this is the whole of the "extend PROTECTED_DIRS" requirement for both runtimes: M3a's Codex approvals call the same `is_path_inside`).
  - `ARTIFACTS_DIR = ".switchboard"`.
  - `@dataclass(frozen=True) class Decision: kind: Literal["allow", "ask", "deny"]; reason: str = ""`.
  - `is_path_in_artifacts(cwd: Path, raw: str) -> bool`.
  - `READONLY_BASH: tuple[str, ...]`.
  - `decide(tool_name: str, tool_input: dict[str, Any], cwd: Path, commands: tuple[str, ...], capability: str = "build") -> Decision`.
  - `is_auto_allowed(...)` keeps its exact M2 signature and meaning (still used by Codex command approvals).

**Decision: the artifacts path is `<worktree>/.switchboard/`.** Reasons: (1) it is inside the worktree, which is already the only writable root of both runtimes, so no new sandbox root, sudoers rule or Codex writable root is needed; (2) it is per task, so one task's planning notes cannot leak into another's workspace; (3) the Builder of the same task (same worktree) can read the Planner's output, which M4 needs for plan-to-build handoff; (4) it is not in `PROTECTED_DIRS`, and `ensure_worktree` adds `.switchboard/` to the repo's `info/exclude` (Task 5) so artifacts never get committed by accident. An outputs directory outside the worktree was rejected: it needs extra `allowWrite`/`writableRoots` entries for both runtimes and a second directory tree to secure.

**Enforcement per runtime (verified in the installed SDK/schema, not assumed).**
- Claude: a repo's `.claude/settings.json` may carry `permissions.allow` rules; the CLI evaluates those BEFORE `can_use_tool`, so `can_use_tool` alone would not bind a read-only role. The SDK's in-process `PreToolUse` hook (`HookMatcher`, `PreToolUseHookSpecificOutput.permissionDecision` in `claude_agent_sdk/types.py`) runs first and `deny`/`ask` there beat allow rules. Read-only runs register one hook that returns `deny` (edits outside `.switchboard/`) or `ask` (anything not provably read-only); `can_use_tool` applies the same `decide` as a second line.
- Codex: the thread uses sandbox `read-only` and the turn `sandboxPolicy` `{"type": "readOnly", "networkAccess": false}` (both values exist in the generated schema), so no command can write anywhere; `.switchboard/` artifacts are written through `apply_patch`, whose `fileChange` approval is accepted only when every path is under `.switchboard/` and declined (never asked) otherwise.
- Read-only Bash: auto-allowed only for the `READONLY_BASH` commands with no shell metacharacters, no `~`, no `--output`/`--pre`/`--exec`/`-O` options and no absolute or `..` path outside the worktree; every other Bash command is a normal permission question (the operator may approve a test run; that is the operator's decision, not an agent bypass).
- `Skill` calls are auto-allowed for both capabilities when the skill name is a plain name (`SKILL_RE`): otherwise every persona skill use would open a phone question. A skill's `allowed-tools` frontmatter cannot widen a read-only run because the hook still runs first.

Failure modes first (Review Focus 3): `Edit`/`Write`/`MultiEdit`/`NotebookEdit` to `src/x.py`, `.switchboard/../src/x.py`, an absolute path, `.switchboard/link -> ..`, `.switchboard` itself a symlink, `.switchboard/.git/x`, a missing or non-string `file_path`; Bash `sed -i`, `git commit`, `echo hi > f`, `tee f`, `cat /etc/hosts`, `rg --pre ./x`, `git diff --output=f`, `git -c core.x=y status`; an MCP tool; a repo whose settings allow `Edit` and `Bash(*)`.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_policy_capability.py
from pathlib import Path

import pytest

from switchboard.runtimes.policy import (
    PROTECTED_DIRS, Decision, decide, is_auto_allowed, is_path_in_artifacts, is_path_inside)

CMDS = ("uv run pytest", "git status")


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    (tmp_path / ".switchboard").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / ".switchboard" / "up").symlink_to("..")
    return tmp_path


def test_protected_dirs_now_include_codex_and_agents(cwd: Path) -> None:
    assert {".codex", ".agents"} <= PROTECTED_DIRS
    for p in (".codex/config.toml", ".agents/skills/x/SKILL.md", ".AGENTS/x"):
        assert not is_path_inside(cwd, p)
        assert decide("Edit", {"file_path": p}, cwd, CMDS, "build").kind == "ask"


@pytest.mark.parametrize("path, ok", [
    (".switchboard/plan.md", True), (".switchboard/sub/dir/notes.md", True),
    ("src/x.py", False), (".switchboard/../src/x.py", False), ("/etc/hosts", False),
    (".switchboard", False), (".switchboard/up/src/x.py", False),
    (".switchboard/.git/x", False), ("~/x", False), ("", False),
])
def test_artifacts_path(cwd: Path, path: str, ok: bool) -> None:
    assert is_path_in_artifacts(cwd, path) is ok
    absolute = str(cwd / path) if path and not path.startswith(("/", "~")) else path
    assert is_path_in_artifacts(cwd, absolute) is ok


def test_an_artifacts_dir_that_is_a_symlink_is_never_trusted(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / ".switchboard").symlink_to(tmp_path / "src")
    assert not is_path_in_artifacts(tmp_path, ".switchboard/x.py")


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
@pytest.mark.parametrize("path, kind", [
    (".switchboard/plan.md", "allow"), ("src/x.py", "deny"),
    (".switchboard/../src/x.py", "deny"), (".switchboard/up/src/x.py", "deny"),
    ("/etc/hosts", "deny"),
])
def test_read_only_edits_are_allowed_only_under_the_artifacts_dir(cwd, tool, path, kind) -> None:
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    d = decide(tool, {key: path}, cwd, CMDS, "read_only")
    assert d.kind == kind
    assert (d.reason != "") is (kind == "deny")


@pytest.mark.parametrize("tool_input", [{}, {"file_path": 5}, {"file_path": None}, {"file_path": ["a"]}])
def test_malformed_edit_input_is_denied(cwd, tool_input) -> None:
    assert decide("Write", tool_input, cwd, CMDS, "read_only").kind == "deny"


@pytest.mark.parametrize("command, kind", [
    ("git status", "allow"), ("git diff", "allow"), ("git log --oneline -5", "allow"),
    ("ls src", "allow"), ("cat src/x.py", "allow"), ("rg TODO src", "allow"),
    ("uv run pytest -q", "ask"),            # repo-allowlisted, but may write caches
    ("git commit -m x", "ask"), ("sed -i s/a/b/ src/x.py", "ask"),
    ("echo hi > f", "ask"), ("ls; rm -rf x", "ask"), ("tee f", "ask"),
    ("cat /etc/hosts", "ask"), ("cat ../x", "ask"), ("cat ~/.ssh/id_rsa", "ask"),
    ("rg --pre ./evil TODO", "ask"), ("git diff --output=f", "ask"),
    ("git -c core.pager=x status", "ask"), ("git grep -O./x y", "ask"),
])
def test_read_only_bash(cwd, command, kind) -> None:
    assert decide("Bash", {"command": command}, cwd, CMDS, "read_only").kind == kind


def test_other_tools_and_reads(cwd) -> None:
    assert decide("Read", {"file_path": "src/x.py"}, cwd, CMDS, "read_only").kind == "allow"
    assert decide("Read", {"file_path": "/etc/hosts"}, cwd, CMDS, "read_only").kind == "ask"
    assert decide("mcp__x__write", {}, cwd, CMDS, "read_only").kind == "ask"
    assert decide("Skill", {"skill": "superpowers:writing-plans"}, cwd, CMDS, "read_only").kind == "allow"
    assert decide("Skill", {"skill": "a b; rm"}, cwd, CMDS, "build").kind == "ask"
    assert decide("AskUserQuestion", {}, cwd, CMDS, "read_only").kind == "allow"


def test_build_capability_is_exactly_the_m2_policy(cwd) -> None:
    for tool, inp in [("Edit", {"file_path": "src/x.py"}), ("Edit", {"file_path": "/etc/x"}),
                      ("Bash", {"command": "uv run pytest -q"}), ("Bash", {"command": "rm -rf /"}),
                      ("Read", {"file_path": "src/x.py"})]:
        expected = "allow" if is_auto_allowed(tool, inp, cwd, CMDS) else "ask"
        assert decide(tool, inp, cwd, CMDS, "build") == Decision(expected)
```

```python
# switchboard/tests/test_claude_capability.py
from dataclasses import replace
from pathlib import Path

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec


async def open_run(tmp_path: Path, capability: str):
    FakeClient.instances.clear()
    (tmp_path / ".switchboard").mkdir(exist_ok=True)
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(spec(tmp_path), capability=capability)
    await rt.start(s, "go")
    return rt, FakeClient.instances[0], s


async def run_hook(client, tool: str, tool_input: dict) -> dict:
    [matcher] = client.options.hooks["PreToolUse"]
    [hook] = matcher.hooks
    return await hook({"tool_name": tool, "tool_input": tool_input, "hook_event_name": "PreToolUse"}, "tu1", {"signal": None})


async def test_build_runs_have_no_capability_hook(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "build")
    assert not client.options.hooks
    assert client.options.setting_sources == ["project"]


async def test_read_only_hook_denies_edits_and_asks_for_the_unknown(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "read_only")
    deny = await run_hook(client, "Edit", {"file_path": "src/x.py"})
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ".switchboard" in deny["hookSpecificOutput"]["permissionDecisionReason"]
    ask = await run_hook(client, "Bash", {"command": "uv run pytest"})
    assert ask["hookSpecificOutput"]["permissionDecision"] == "ask"   # beats a repo allow rule
    assert await run_hook(client, "Write", {"file_path": ".switchboard/plan.md"}) == {}
    assert await run_hook(client, "Bash", {"command": "git status"}) == {}


async def test_read_only_can_use_tool_denies_without_asking_the_operator(tmp_path) -> None:
    rt, client, s = await open_run(tmp_path, "read_only")
    ctx = ToolPermissionContext(tool_use_id="t")
    denied = await client.options.can_use_tool("Write", {"file_path": "src/x.py"}, ctx)
    assert isinstance(denied, PermissionResultDeny) and ".switchboard" in denied.message
    allowed = await client.options.can_use_tool("Write", {"file_path": ".switchboard/p.md"}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    assert [e for e in rt.callbacks.events if e[0] == "question"] == []
    rt.callbacks.answer = {"allow": False}
    await client.options.can_use_tool("Bash", {"command": "sed -i s/a/b/ x"}, ctx)
    assert [e[1] for e in rt.callbacks.events if e[0] == "question"] == ["permission"]
```

```python
# switchboard/tests/test_codex_capability.py
import pytest
from dataclasses import replace

from tests.test_codex_runtime import change, file_turn, make, settle


async def test_read_only_threads_and_turns_use_the_read_only_sandbox(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {"turns": [[{"complete": {"status": "completed"}}]]})
    await rt.start(replace(spec, capability="read_only"), "plan")
    await settle(cb, "finished")
    await rt.close("r1")
    [thread] = fake.received("thread/start")
    [turn] = fake.received("turn/start")
    assert thread["sandbox"] == "read-only"
    assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}


async def test_build_keeps_the_workspace_write_sandbox(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {"turns": [[{"complete": {"status": "completed"}}]]})
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/start")[0]["sandbox"] == "workspace-write"


@pytest.mark.parametrize("changes, approval, accepted", [
    ([change(".switchboard/plan.md")], {}, True),
    ([change(".switchboard/a.md"), change("src/x.py")], {}, False),
    ([change("src/x.py")], {}, False),
    ([change(".switchboard/../src/x.py")], {}, False),
    ([change("/etc/hosts")], {}, False),
    ([change(".switchboard/a.md")], {"grantRoot": "/srv"}, False),
    ([], {}, False),
])
async def test_read_only_file_changes_are_accepted_only_in_the_artifacts_dir(
    tmp_path, changes, approval, accepted
) -> None:
    fake, rt, cb, spec = make(tmp_path, file_turn(changes, **approval))
    cb.answers = [{"allow": True}]   # would approve if asked: it must never be asked
    await rt.start(replace(spec, capability="read_only"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    reply = [r for r in fake.records() if r.get("reply") == "fc"][0]
    assert reply["message"]["result"]["decision"] == ("accept" if accepted else "decline")
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_policy_capability.py tests/test_claude_capability.py tests/test_codex_capability.py -q`
Expected: FAIL (`ImportError: cannot import name 'decide'`).

- [ ] **Step 3: `runtimes/policy.py`**

Change `PROTECTED_DIRS`, add the imports `re`, `shlex`, `dataclass`, `Literal`, and append (leave `is_path_inside`, `is_pattern_ok`, `is_auto_allowed` untouched):

```python
PROTECTED_DIRS = {".claude", ".git", ".codex", ".agents"}  # compared casefolded (APFS)
ARTIFACTS_DIR = ".switchboard"
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
READONLY_BASH = ("git status", "git diff", "git log", "git show", "git blame",
                 "git ls-files", "git rev-parse", "git merge-base", "git grep",
                 "ls", "pwd", "cat", "head", "tail", "wc", "rg", "grep", "file", "stat")
_BAD_OPTIONS = ("--output", "--pre", "--exec", "-O")
DENY_EDIT = ("this is a read-only role: it may only write files under "
             f"{ARTIFACTS_DIR}/ in the worktree")


@dataclass(frozen=True)
class Decision:
    kind: Literal["allow", "ask", "deny"]
    reason: str = ""


def is_path_in_artifacts(cwd: Path, raw: str) -> bool:
    """True only for a file strictly inside <cwd>/.switchboard (not a symlink)."""
    if not isinstance(raw, str) or not raw or raw.startswith("~"):
        return False
    root = cwd.resolve()
    artifacts = root / ARTIFACTS_DIR
    if artifacts.is_symlink():
        return False
    joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
    try:
        target = joined.resolve()  # follows .switchboard/up -> ..
    except (OSError, ValueError):
        return False
    if target == artifacts or not target.is_relative_to(artifacts):
        return False
    return not PROTECTED_DIRS & {x.casefold() for x in target.relative_to(artifacts).parts}


def _readonly_bash(command: str, cwd: Path) -> bool:
    if "~" in command or any(ch in SHELL_META for ch in command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens or not (" ".join(tokens[:2]) in READONLY_BASH or tokens[0] in READONLY_BASH):
        return False
    root = cwd.resolve()
    for token in tokens[1:]:
        if token.startswith(_BAD_OPTIONS):
            return False
        if token.startswith("/") or ".." in token.split("/"):
            try:
                if not (Path(token) if token.startswith("/") else cwd / token).resolve().is_relative_to(root):
                    return False
            except (OSError, ValueError):
                return False
    return True


def decide(tool_name: str, tool_input: dict[str, Any], cwd: Path,
           commands: tuple[str, ...], capability: str = "build") -> Decision:
    if tool_name == "AskUserQuestion":
        return Decision("allow")  # routed to the operator by the runtime itself
    if tool_name == "Skill":
        skill = tool_input.get("skill")
        ok = isinstance(skill, str) and SKILL_NAME.fullmatch(skill) is not None
        return Decision("allow") if ok else Decision("ask")
    if capability != "read_only":
        ok = is_auto_allowed(tool_name, tool_input, cwd, commands)
        return Decision("allow") if ok else Decision("ask")
    if tool_name in EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
        if paths and all(is_path_in_artifacts(cwd, p) for p in paths):
            return Decision("allow")
        return Decision("deny", DENY_EDIT)  # not the operator's to grant
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if _readonly_bash(command, cwd):
            return Decision("allow")
        return Decision("ask", "a read-only role asked to run a command that may write")
    if tool_name in READ_TOOLS and is_auto_allowed(tool_name, tool_input, cwd, ()):
        return Decision("allow")
    return Decision("ask")
```

- [ ] **Step 4: Claude runtime**

In `claude.py` import `HookMatcher` from `claude_agent_sdk` and `decide` from policy. Add a module function and use it in `_open`:

```python
def _capability_hooks(spec: RunSpec) -> dict[str, list[HookMatcher]] | None:
    """Read-only runs: decide every tool call BEFORE the CLI's own permission
    rules, so a repo's `permissions.allow` cannot widen the role."""
    if spec.capability != "read_only":
        return None

    async def pre_tool_use(input_data: dict[str, Any], tool_use_id: str | None,
                           context: Any) -> dict[str, Any]:
        d = decide(str(input_data.get("tool_name", "")), input_data.get("tool_input") or {},
                   spec.cwd, spec.auto_allow_commands, "read_only")
        if d.kind == "allow":
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": d.kind,
                                       "permissionDecisionReason": d.reason}}

    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use])]}
```
In `_open`, add `hooks=_capability_hooks(spec),` to `ClaudeAgentOptions(...)`. In `_can_use_tool` replace the `is_auto_allowed(...)` branch with:

```python
        decision = decide(tool_name, tool_input, spec.cwd, spec.auto_allow_commands, spec.capability)
        if decision.kind == "allow":
            return PermissionResultAllow()
        if decision.kind == "deny":
            return PermissionResultDeny(message=decision.reason)
```
(the rest, the operator question, is unchanged and now only reached for `ask`).

- [ ] **Step 5: Codex runtime (M3a file)**

In `CodexRuntime._thread_params` use `"sandbox": "read-only" if spec.capability == "read_only" else "workspace-write"`. In `_turn_params`, when `spec.capability == "read_only"` set `params["sandboxPolicy"] = {"type": "readOnly", "networkAccess": False}` instead of the workspaceWrite dict. In `_on_request`, `item/fileChange/requestApproval` branch, before computing `auto`:

```python
            if spec.capability == "read_only":
                ok = (bool(paths) and len(paths) == len(changes)
                      and not params.get("grantRoot")
                      and all(is_path_in_artifacts(spec.cwd, p) for p in paths))
                return {"decision": "accept" if ok else "decline"}  # never asked
```
(import `is_path_in_artifacts`). Command approvals are unchanged on purpose: under the read-only sandbox a command cannot write, and a request to leave the sandbox is already always declined (M3a).

- [ ] **Step 6: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_policy_capability.py tests/test_claude_capability.py tests/test_codex_capability.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: PASS, ruff clean. Existing policy tests still pass (`is_auto_allowed` unchanged; `.codex`/`.agents` additions only widen the protected set).

```bash
git add switchboard/src/switchboard/runtimes/policy.py switchboard/src/switchboard/runtimes/claude.py \
  switchboard/src/switchboard/runtimes/codex.py switchboard/tests/test_policy_capability.py \
  switchboard/tests/test_claude_capability.py switchboard/tests/test_codex_capability.py
git commit -m "feat(switchboard): enforce read-only role capabilities for Claude and Codex"
```

### Task 5: Repo-native setup: detection, role-to-skill mapping, plugins, hooks, MCP policy

**Files:**
- Create: `switchboard/src/switchboard/core/agent_setup.py`
- Modify: `switchboard/src/switchboard/config.py` (`RepoConfig.roles`, `RepoConfig.allow_mcp`)
- Modify: `switchboard/src/switchboard/core/worktrees.py` (`.switchboard/` in `info/exclude`)
- Modify: `switchboard/src/switchboard/core/runs.py` (`start_task` detects and stores `setup_json`; `_spec` reads it)
- Modify: `switchboard/src/switchboard/runtimes/base.py` (`RunSpec.allow_mcp`, `RunSpec.disable_mcp`)
- Modify: `switchboard/config.example/repos.yaml`
- Test: `switchboard/tests/test_agent_setup.py`

**Interfaces:**
- Consumes (Tasks 1-4): `PersonaSnapshot`, `SKILL_RE`, `ROLES`, `usable_plugins(plugin_dir)`, `Settings.plugin_dir`, `RunManager._snapshot`, `create_run(..., setup_json=)`, `policy.ARTIFACTS_DIR`.
- Produces (`core/agent_setup.py`):
  - `@dataclass(frozen=True) HookInfo: source: str; event: str; matcher: str | None; command: str; binary: str; exists: bool | None` (`None` = cannot tell, e.g. the command starts with an unexpanded `$VAR`).
  - `@dataclass(frozen=True) RepoSetup: claude_md: bool; agents_md: bool; claude_skills: tuple[str, ...]; agents_skills: tuple[str, ...]; claude_agents: tuple[str, ...]; hooks: tuple[HookInfo, ...]; mcp_claude: tuple[str, ...]; mcp_codex: tuple[str, ...]; enabled_plugins: dict[str, bool]; problems: tuple[str, ...]`.
  - `detect_setup(root: Path) -> RepoSetup` (never raises).
  - `@dataclass(frozen=True) EffectiveSetup: role: str; runtime: str; mapped_skill: str | None; mapped_skill_found: bool; listed_skills: tuple[str, ...]; plugin_paths: tuple[str, ...]; plugins_dropped: tuple[tuple[str, str], ...]; allow_mcp: bool; disable_mcp: tuple[str, ...]; warnings: tuple[str, ...]; instructions: str; repo: dict[str, Any]` with `to_json() -> str` and `from_json(text) -> EffectiveSetup`.
  - `effective_setup(snap: PersonaSnapshot, setup: RepoSetup, repo: RepoConfig, plugin_dir: Path | None) -> EffectiveSetup`.
  - `codex_trust_toml(repos: Sequence[RepoConfig]) -> str`.
- Produces (`config.py`): `RepoConfig.roles: dict[str, str]` (role to repo skill name; keys in `ROLES`, values match `SKILL_RE`), `RepoConfig.allow_mcp: bool = False`.
- Produces (`RunSpec`): `allow_mcp: bool = False`, `disable_mcp: tuple[str, ...] = ()` (appended, defaulted).

**What loads from a worktree (verified).**
- Claude Agent SDK 0.2.162 with `setting_sources=["project"]`: `CLAUDE.md`, `.claude/settings.json` (permissions, hooks, `enabledPlugins`, env), `.claude/skills/`, `.claude/agents/`, `.claude/commands/`; project `.mcp.json` is read by the CLI unless `strict_mcp_config=True` (documented on `ClaudeAgentOptions.strict_mcp_config`). `.claude/settings.local.json` is the `local` source and is NOT loaded (and git does not carry it into a worktree anyway). User-level plugins and skills are not present in the per-account `CLAUDE_CONFIG_DIR`s. `ClaudeAgentOptions.skills` filters the listing to the named skills, which would hide repo skills: never set.
- codex-cli 0.159.3 (experiment under `/private/tmp/sbm3b-scratch`, `CODEX_HOME` with a `[projects."<repo>"] trust_level` entry, `codex debug prompt-input`): `.agents/skills/*` loads for any project; `AGENTS.md` and `.codex/config.toml` (developer instructions, `mcp_servers`) load ONLY when the project is trusted in `$CODEX_HOME/config.toml`; a CLI `-c projects."<path>".trust_level=...` override does NOT grant trust; a git worktree inherits the trust of its main repository path; trusting a parent directory loaded `AGENTS.md`. `mcp_servers.<name>.enabled=false` disables a repo-declared server (`codex mcp list`). Codex does not read `.claude/skills` (platform symlinks `.agents/skills/x -> ../../.claude/skills/x`).
- So for Codex the operator must trust each repo once: `codex_trust_toml(config.repos)` prints the blocks to append to each Codex account's `config.toml` (as `sbcodex` in server mode; documented in Task 12 and checked at run start in Task 6).

**Decisions.**
1. **Repo first, persona second.** The instructions always say the repo's `CLAUDE.md`/`AGENTS.md`, skills and process outrank the persona text. If the repo maps the persona's role to one of its own skills (`repos.yaml` `roles`) and that skill exists for this runtime, the run is told to use it, and the persona's fallback skills and plugins are NOT loaded (`"repo ships its own <role> skill"`). Otherwise the persona's skills and plugins are the fallback.
2. **`enabledPlugins` is honoured by Switchboard, not left to the CLI.** A plugin loaded with `--plugin-dir` may not be governed by `enabledPlugins`, so the daemon drops any persona plugin whose name appears with value `false` (key `name@marketplace`), with the reason shown in the setup.
3. **Hooks are not stripped.** Repos are the operator's own; their hooks run as the worker user (server) or inside the laptop confinement. A hook whose binary is absent is reported (`HookInfo.exists=False`, a warning in the setup, a doctor line). Claude Code treats a non-zero hook exit other than 2 as a non-blocking error, so a missing binary (exit 127) does not stop a run; this is documented behaviour, observed by the opt-in live test in Task 6, and the stall detector (`stall_minutes`) is the backstop for a hook that hangs.
4. **MCP default is off, per repo opt-in.** Project `.mcp.json` and `.codex/config.toml` MCP servers expose tools that bypass the file policy and carry the repo operator's OAuth setup, so they are disabled unless `allow_mcp: true` for that repo in `repos.yaml` (Claude: `strict_mcp_config=True`; Codex: `mcp_servers.<name>.enabled=false` for each detected name). MCP tool calls are never auto-allowed either way.
5. **Repo content is data.** Detection parses JSON/TOML with size caps, follows only symlinks that stay inside the repo, and only skill directory names that match `SKILL_RE` reach a prompt.

Failure modes first (Review Focus 1-2): platform shape (`enabledPlugins: superpowers false`, own skills, `.agents/skills` symlinks, `.mcp.json`, `.codex/config.toml` MCP); jo-loans shape (hooks with `/Users/x/.local/bin/graphify`, `.codex/hooks.json`); invalid JSON; 5 MB settings; a skill symlink to `/etc`; a skill dir named `bad name` or `$(x)`; a `roles` mapping to a skill the repo lacks; a mapped skill that only Codex cannot see; the plugin directory missing the plugin.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_agent_setup.py
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import RepoConfig
from switchboard.core.agent_setup import (
    EffectiveSetup, codex_trust_toml, detect_setup, effective_setup)
from switchboard.core.personas import PersonaSnapshot
from tests.test_plugins import make_plugin


def skill(root: Path, where: str, name: str) -> None:
    d = root / where / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n")


@pytest.fixture
def platform(tmp_path: Path) -> Path:
    r = tmp_path / "platform"
    (r / ".claude").mkdir(parents=True)
    (r / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"superpowers@claude-plugins-official": False}}))
    for n in ("platform-spec", "platform-implement", "platform-review"):
        skill(r, ".claude/skills", n)
    (r / ".agents" / "skills").mkdir(parents=True)
    for n in ("platform-spec", "platform-review"):
        (r / ".agents" / "skills" / n).symlink_to(f"../../.claude/skills/{n}")
    (r / "CLAUDE.md").write_text("rules")
    (r / "AGENTS.md").write_text("see CLAUDE.md")
    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {"linear": {}, "notion": {}}}))
    (r / ".codex").mkdir()
    (r / ".codex" / "config.toml").write_text('[mcp_servers.linear]\nurl = "https://x"\n')
    return r


def snap(role="plan", runtime="claude", capability="read_only", skills=(), plugins=()):
    return PersonaSnapshot("p1", "P", role, runtime, None, None, "Persona text.",
                           tuple(skills), tuple(plugins), capability, (), "plan")


def repo(path: Path, **kw) -> RepoConfig:
    return RepoConfig(alias="platform", path=path, **kw)


def test_platform_shape_is_detected(platform: Path) -> None:
    s = detect_setup(platform)
    assert (s.claude_md, s.agents_md) == (True, True)
    assert s.claude_skills == ("platform-implement", "platform-review", "platform-spec")
    assert s.agents_skills == ("platform-review", "platform-spec")  # symlinks followed
    assert s.enabled_plugins == {"superpowers@claude-plugins-official": False}
    assert (s.mcp_claude, s.mcp_codex) == (("linear", "notion"), ("linear",))
    assert s.problems == ()


def test_repo_skill_replaces_the_default_plugin_and_says_why(platform: Path, tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(
        snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
        detect_setup(platform), repo(platform, roles={"plan": "platform-spec"}), plugins)
    assert (eff.mapped_skill, eff.mapped_skill_found) == ("platform-spec", True)
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert eff.plugins_dropped == (("superpowers", "disabled by the repo (enabledPlugins)"),)
    assert "`platform-spec`" in eff.instructions and "superpowers" not in eff.instructions
    assert eff.instructions.startswith("Persona text.")
    assert "CLAUDE.md" in eff.instructions and ".switchboard/" in eff.instructions
    assert (eff.allow_mcp, eff.disable_mcp) == (False, ())  # claude: strict_mcp_config instead


def test_without_a_mapping_the_persona_skills_and_plugin_are_the_fallback(tmp_path: Path) -> None:
    r = tmp_path / "plain"
    r.mkdir()
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
                          detect_setup(r), repo(r), plugins)
    assert eff.plugin_paths == (str(plugins / "superpowers"),)
    assert eff.listed_skills == ("superpowers:writing-plans",)
    assert "superpowers:writing-plans" in eff.instructions
    assert eff.mapped_skill is None and eff.plugins_dropped == ()


def test_a_disabled_plugin_without_a_mapping_is_dropped(platform: Path, tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
                          detect_setup(platform), repo(platform), plugins)
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert "enabledPlugins" in eff.plugins_dropped[0][1]


def test_missing_or_unusable_plugin_is_dropped_not_fatal(tmp_path: Path) -> None:
    r = tmp_path / "plain"
    r.mkdir()
    plugins = tmp_path / "plugins"
    bad = make_plugin(plugins)
    (bad / "hooks").mkdir()
    eff = effective_setup(snap(skills=["superpowers:x"], plugins=["superpowers", "ghost"]),
                          detect_setup(r), repo(r), plugins)
    reasons = dict(eff.plugins_dropped)
    assert "hooks/" in reasons["superpowers"] and "not found" in reasons["ghost"]
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert eff.warnings


def test_codex_cannot_see_a_skill_that_only_lives_in_dot_claude(platform: Path) -> None:
    s = detect_setup(platform)
    ok = effective_setup(snap("build", "codex", "build"), s, repo(platform, roles={"build": "platform-review"}), None)
    assert ok.mapped_skill_found
    hidden = effective_setup(snap("build", "codex", "build"), s,
                             repo(platform, roles={"build": "platform-implement"}), None)
    assert not hidden.mapped_skill_found
    assert any(".agents/skills" in w for w in hidden.warnings)
    assert "platform-implement" not in hidden.instructions
    claude = effective_setup(snap("build", "claude", "build"), s,
                             repo(platform, roles={"build": "platform-implement"}), None)
    assert claude.mapped_skill_found


def test_mcp_is_off_unless_the_repo_allows_it(platform: Path) -> None:
    s = detect_setup(platform)
    off = effective_setup(snap("build", "codex", "build"), s, repo(platform), None)
    assert (off.allow_mcp, off.disable_mcp) == (False, ("linear",))
    on = effective_setup(snap("build", "codex", "build"), s, repo(platform, allow_mcp=True), None)
    assert (on.allow_mcp, on.disable_mcp) == (True, ())


def test_odd_repo_files_never_break_detection(tmp_path: Path) -> None:
    r = tmp_path / "odd"
    (r / ".claude" / "skills").mkdir(parents=True)
    (r / ".claude" / "settings.json").write_text("{not json")
    (r / ".mcp.json").write_text("x" * (5 * 1024 * 1024))
    (r / ".codex").mkdir()
    (r / ".codex" / "config.toml").write_text("= nope")
    skill(r, ".claude/skills", "good")
    skill(r, ".claude/skills", "bad name")
    skill(r, ".claude/skills", "$(x)")
    (r / ".claude" / "skills" / "leak").symlink_to("/etc")
    s = detect_setup(r)
    assert s.claude_skills == ("good",)
    assert len(s.problems) == 3 and any("settings.json" in p for p in s.problems)
    assert detect_setup(tmp_path / "nowhere") == detect_setup(tmp_path / "nowhere")  # no raise


def test_hooks_with_missing_binaries_are_reported_not_removed(tmp_path: Path) -> None:
    r = tmp_path / "loans"
    (r / ".claude").mkdir(parents=True)
    (r / "bin").mkdir()
    (r / "bin" / "ok.sh").write_text("#!/bin/sh\n")
    (r / "bin" / "ok.sh").chmod(0o755)
    hook = lambda c: {"matcher": "Bash", "hooks": [{"type": "command", "command": c}]}  # noqa: E731
    (r / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        hook("/Users/someone/.local/bin/graphify hook-guard search"),
        hook("$CLAUDE_PROJECT_DIR/bin/ok.sh"), hook("$UNSET/x"), hook("definitely-not-a-binary-xyz")]}}))
    s = detect_setup(r)
    assert [(h.binary.split("/")[-1], h.exists) for h in s.hooks] == [
        ("graphify", False), ("ok.sh", True), ("x", None), ("definitely-not-a-binary-xyz", False)]
    eff = effective_setup(snap("build", capability="build"), s, repo(r), None)
    assert sum("hook" in w for w in eff.warnings) == 2


def test_roles_mapping_is_validated(tmp_path: Path) -> None:
    for bad in ({"boss": "x"}, {"plan": "a b"}, {"plan": "*"}):
        with pytest.raises(ValidationError):
            RepoConfig(alias="a", path=tmp_path, roles=bad)


def test_effective_setup_round_trips_and_trust_toml(platform: Path) -> None:
    eff = effective_setup(snap(), detect_setup(platform), repo(platform, roles={"plan": "platform-spec"}), None)
    assert EffectiveSetup.from_json(eff.to_json()) == eff
    assert codex_trust_toml([repo(platform)]) == f'[projects."{platform}"]\ntrust_level = "trusted"\n'
```

Worktree exclude test (append to `tests/test_worktrees.py`, which owns `make_repo`):

```python
def test_artifacts_dir_is_excluded_from_git_status_once(tmp_path):
    repo = make_repo(tmp_path / "repo")
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    ensure_worktree(repo, tmp_path / "wt", "t_1")  # idempotent
    (path / ".switchboard").mkdir()
    (path / ".switchboard" / "plan.md").write_text("x")
    assert git("status", "--porcelain", cwd=path).strip() == ""
    exclude = (repo.path / ".git" / "info" / "exclude").read_text()
    assert exclude.count(".switchboard/") == 1
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_agent_setup.py tests/test_worktrees.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.core.agent_setup`).

- [ ] **Step 3: `config.py` and `worktrees.py`**

In `RepoConfig` add (`from switchboard.core.personas import ROLES, SKILL_RE`):

```python
    # Repo-native role skills: persona role -> the repo's own skill name.
    roles: dict[str, str] = Field(default_factory=dict)
    # Project .mcp.json / .codex MCP servers are off unless the operator opts in.
    allow_mcp: bool = False

    @field_validator("roles")
    @classmethod
    def _roles_are_known_roles_and_plain_skill_names(cls, v: dict[str, str]) -> dict[str, str]:
        for role, skill in v.items():
            if role not in ROLES:
                raise ValueError(f"unknown role {role!r}; one of {list(ROLES)}")
            if not SKILL_RE.fullmatch(skill):
                raise ValueError(f"{skill!r} is not a plain skill name")
        return v
```
In `worktrees.py` add and call from `ensure_worktree` just before `return path, branch` on BOTH return paths (after creation, and in the `path.exists()` branch):

```python
def exclude_artifacts(repo: RepoConfig) -> None:
    """Keep read-only roles' .switchboard/ out of `git status` and commits."""
    exclude = repo.path / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        current = exclude.read_text() if exclude.exists() else ""
        if ".switchboard/" not in current.splitlines():
            exclude.write_text(current + ("" if current.endswith("\n") or not current else "\n")
                               + ".switchboard/\n")
    except OSError:
        log.warning("could not update %s", exclude)  # artifacts may show in git status
```
(`log = logging.getLogger(__name__)` if the module has none.) `config.example/repos.yaml`: add, commented, `# roles: {plan: platform-spec, build: platform-implement, review: platform-review, qa: platform-qa}` and `# allow_mcp: false  # true lets this repo's .mcp.json / .codex MCP servers run`.

- [ ] **Step 4: `core/agent_setup.py`**

```python
import json
import os
import shlex
import shutil
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core.personas import SKILL_RE, PersonaSnapshot
from switchboard.core.plugins import plugin_problems
from switchboard.runtimes.policy import ARTIFACTS_DIR

MAX_FILE = 256 * 1024
MAX_HOOKS = 50


@dataclass(frozen=True)
class HookInfo:
    source: str
    event: str
    matcher: str | None
    command: str
    binary: str
    exists: bool | None


@dataclass(frozen=True)
class RepoSetup:
    claude_md: bool = False
    agents_md: bool = False
    claude_skills: tuple[str, ...] = ()
    agents_skills: tuple[str, ...] = ()
    claude_agents: tuple[str, ...] = ()
    hooks: tuple[HookInfo, ...] = ()
    mcp_claude: tuple[str, ...] = ()
    mcp_codex: tuple[str, ...] = ()
    enabled_plugins: dict[str, bool] | None = None
    problems: tuple[str, ...] = ()


def _inside(root: Path, p: Path) -> bool:
    try:
        return p.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _text(root: Path, rel: str, problems: list[str]) -> str | None:
    p = root / rel
    try:
        if not p.exists():
            return None
        if not p.is_file() or not _inside(root, p):
            problems.append(f"{rel} is not a regular file inside the repo (ignored)")
            return None
        if p.stat().st_size > MAX_FILE:
            problems.append(f"{rel} is larger than {MAX_FILE // 1024} KB (ignored)")
            return None
        return p.read_text(errors="replace")
    except OSError as exc:
        problems.append(f"{rel} unreadable: {exc.strerror}")
        return None


def _json(root: Path, rel: str, problems: list[str]) -> dict[str, Any]:
    text = _text(root, rel, problems)
    if text is None:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        problems.append(f"{rel} is not valid JSON (ignored)")
        return {}
    return data if isinstance(data, dict) else {}


def _skills(root: Path, rel: str) -> tuple[str, ...]:
    base = root / rel
    try:
        entries = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        return ()
    return tuple(e.name for e in entries
                 if SKILL_RE.fullmatch(e.name) and (e / "SKILL.md").is_file() and _inside(root, e))


def _hook(root: Path, source: str, event: str, matcher: Any, command: str) -> HookInfo:
    expanded = command.replace("${CLAUDE_PROJECT_DIR}", str(root)).replace("$CLAUDE_PROJECT_DIR", str(root))
    try:
        tokens = shlex.split(expanded)
    except ValueError:
        tokens = expanded.split()
    binary = tokens[0] if tokens else ""
    exists: bool | None
    if not binary or binary.startswith("$"):
        exists = None
    elif "/" in binary:
        p = Path(binary) if os.path.isabs(binary) else root / binary
        exists = p.is_file() and os.access(p, os.X_OK)
    else:
        exists = shutil.which(binary) is not None  # the daemon's PATH, an approximation
    return HookInfo(source, event, matcher if isinstance(matcher, str) else None,
                    command[:300], binary[:300], exists)


def _hooks(root: Path, rel: str, data: dict[str, Any]) -> list[HookInfo]:
    out: list[HookInfo] = []
    table = data.get("hooks")
    for event, groups in (table.items() if isinstance(table, dict) else ()):
        for group in groups if isinstance(groups, list) else ():
            for h in (group.get("hooks") if isinstance(group, dict) else None) or ():
                if (isinstance(h, dict) and h.get("type") == "command"
                        and isinstance(h.get("command"), str) and len(out) < MAX_HOOKS):
                    out.append(_hook(root, rel, str(event), group.get("matcher"), h["command"]))
    return out


def detect_setup(root: Path) -> RepoSetup:
    """What a worker started in `root` will find. Reads files as data only."""
    problems: list[str] = []
    try:
        settings = _json(root, ".claude/settings.json", problems)
        mcp = _json(root, ".mcp.json", problems)
        codex_hooks = _json(root, ".codex/hooks.json", problems)
        servers: tuple[str, ...] = ()
        toml_text = _text(root, ".codex/config.toml", problems)
        if toml_text is not None:
            try:
                table = tomllib.loads(toml_text).get("mcp_servers")
                servers = tuple(sorted(table)) if isinstance(table, dict) else ()
            except tomllib.TOMLDecodeError:
                problems.append(".codex/config.toml is not valid TOML (ignored)")
        plugins = settings.get("enabledPlugins")
        agents_dir = root / ".claude" / "agents"
        return RepoSetup(
            claude_md=(root / "CLAUDE.md").is_file(),
            agents_md=(root / "AGENTS.md").is_file(),
            claude_skills=_skills(root, ".claude/skills"),
            agents_skills=_skills(root, ".agents/skills"),
            claude_agents=tuple(sorted(p.stem for p in agents_dir.glob("*.md"))
                                if agents_dir.is_dir() else ()),
            hooks=tuple(_hooks(root, ".claude/settings.json", settings)
                        + _hooks(root, ".codex/hooks.json", codex_hooks)),
            mcp_claude=tuple(sorted(mcp["mcpServers"])) if isinstance(mcp.get("mcpServers"), dict) else (),
            mcp_codex=servers,
            enabled_plugins={str(k): v for k, v in plugins.items() if isinstance(v, bool)}
            if isinstance(plugins, dict) else {},
            problems=tuple(problems),
        )
    except Exception as exc:  # detection must never stop a run from starting
        return RepoSetup(problems=(f"setup detection failed: {type(exc).__name__}",))
```
(`enabled_plugins` typed `dict | None`; `RepoSetup.enabled_plugins` default `None` is read as `{}` by callers: write `setup.enabled_plugins or {}`. The failing-path test compares two calls for equality, which holds.)

Then the resolution and composition:

```python
@dataclass(frozen=True)
class EffectiveSetup:
    role: str
    runtime: str
    mapped_skill: str | None
    mapped_skill_found: bool
    listed_skills: tuple[str, ...]
    plugin_paths: tuple[str, ...]
    plugins_dropped: tuple[tuple[str, str], ...]
    allow_mcp: bool
    disable_mcp: tuple[str, ...]
    warnings: tuple[str, ...]
    instructions: str
    repo: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "EffectiveSetup":
        d = json.loads(text)
        for k in ("listed_skills", "plugin_paths", "disable_mcp", "warnings"):
            d[k] = tuple(d[k])
        d["plugins_dropped"] = tuple(tuple(x) for x in d["plugins_dropped"])
        return cls(**d)


REPO_FIRST = ("This repository has its own agent setup (CLAUDE.md / AGENTS.md, skills, hooks). "
              "It takes priority over the role description above: read it and follow the "
              "repository's own process.")
READ_ONLY = (f"You are in a read-only role. You cannot change product source. Write plans, "
             f"notes and reviews as files under `{ARTIFACTS_DIR}/` in the current directory "
             f"(for example `{ARTIFACTS_DIR}/plan.md`); every other edit is refused. Do not "
             "try to work around that.")


def effective_setup(snap: PersonaSnapshot, setup: RepoSetup, repo: RepoConfig,
                    plugin_dir: Path | None) -> EffectiveSetup:
    warnings = [f"hook binary not found: {h.binary} ({h.event})"
                for h in setup.hooks if h.exists is False]
    warnings += list(setup.problems)
    visible = set(setup.claude_skills if snap.runtime == "claude" else setup.agents_skills)
    mapped = repo.roles.get(snap.role)
    found = mapped is not None and mapped in visible
    if mapped and not found:
        other = setup.claude_skills if snap.runtime == "codex" else ()
        warnings.append(
            f"repo maps role {snap.role} to skill {mapped!r}, "
            + (f"which Codex cannot see: it lives in .claude/skills, not .agents/skills"
               if mapped in other else f"but the repo has no such skill for {snap.runtime}"))
    disabled = {k.split("@")[0] for k, v in (setup.enabled_plugins or {}).items() if v is False}
    paths: list[str] = []
    dropped: list[tuple[str, str]] = []
    for name in snap.plugins:
        if name in disabled:
            dropped.append((name, "disabled by the repo (enabledPlugins)"))
        elif found:
            dropped.append((name, f"the repo ships its own {snap.role} skill {mapped!r}"))
        elif plugin_dir is None or not (plugin_dir / name).is_dir():
            dropped.append((name, "not found in the operator plugin directory"))
        elif problems := plugin_problems(plugin_dir / name):
            dropped.append((name, "; ".join(problems)))
        else:
            paths.append(str(plugin_dir / name))
    loaded = {Path(p).name for p in paths}
    listed: tuple[str, ...] = ()
    if not found:
        listed = tuple(s for s in snap.skills
                       if (s.split(":")[0] in loaded if ":" in s else s in visible))
    warnings += [f"{n}: {why}" for n, why in dropped if "not found" in why or "hooks" in why]
    parts = [snap.instructions.strip(), REPO_FIRST]
    if found:
        parts.append(f"For this role use the repository skill `{mapped}`. It replaces any "
                     "generic process; follow it.")
    elif listed:
        parts.append("Skills available to you for this role: "
                     + ", ".join(f"`{s}`" for s in listed) + ". Use them when they fit.")
    if snap.capability == "read_only":
        parts.append(READ_ONLY)
    disable = () if repo.allow_mcp or snap.runtime != "codex" else setup.mcp_codex
    return EffectiveSetup(
        role=snap.role, runtime=snap.runtime, mapped_skill=mapped, mapped_skill_found=found,
        listed_skills=listed, plugin_paths=tuple(paths), plugins_dropped=tuple(dropped),
        allow_mcp=repo.allow_mcp, disable_mcp=tuple(disable), warnings=tuple(warnings),
        instructions="\n\n".join(p for p in parts if p),
        repo=_report(setup))


def _report(setup: RepoSetup) -> dict[str, Any]:
    return json.loads(json.dumps(asdict(setup)))  # lists, so it round-trips as JSON


def codex_trust_toml(repos: Sequence[RepoConfig]) -> str:
    return "".join(f'[projects."{r.path}"]\ntrust_level = "trusted"\n' for r in repos)
```
Fix-ups the implementer must keep consistent with the tests: the "hook" warning count test expects exactly two `hook` warnings for the missing graphify binary and `definitely-not-a-binary-xyz` (the `$UNSET` one is `None`, not a warning); `warnings += [... if "not found" in why or "hooks" in why]` must not contain the substring "hook" for the missing-plugin case of `test_hooks_with_missing_binaries...` (that test has no plugins). A mapped-found run has `listed_skills == ()`.

- [ ] **Step 5: `RunManager` and `RunSpec`**

`RunSpec` gets `allow_mcp: bool = False` and `disable_mcp: tuple[str, ...] = ()` at the end. In `start_task`, after `self.core.set_task_worktree(...)` and before `create_run`, compute (off the event loop, it is file IO):

```python
            setup = await asyncio.to_thread(agent_setup.detect_setup, path)
            eff = agent_setup.effective_setup(snap, setup, repo, self.config.settings.plugin_dir)
```
and pass `setup_json=eff.to_json()` to `create_run`. In `_spec`, after the snapshot lines:

```python
        eff = EffectiveSetup.from_json(run.setup_json) if run.setup_json else None
        ...
            instructions=eff.instructions if eff else snap.instructions,
            skills=eff.listed_skills if eff else snap.skills,
            plugins=eff.plugin_paths if eff else (),
            allow_mcp=eff.allow_mcp if eff else True,    # a pre-M3b run keeps its old behaviour
            disable_mcp=eff.disable_mcp if eff else (),
```
(`RunSpec.plugins` now carries absolute plugin directories; the runtimes in Task 6 use them as such.) `test_persona_resolution.py::test_a_run_keeps_the_persona_it_started_with` still passes because Builder's seed text is the first block of the composed instructions (`startswith("You are the Builder")`, `NEW TEXT` startswith for the later run). Add to `tests/test_agent_setup.py` one async test using the `duo` fixture from `tests/test_persona_resolution.py` (import it): start a `plan` task on a repo with `.claude/skills/platform-spec` and `roles={"plan": "platform-spec"}`; assert `run.setup_json` loads, `_spec(run).instructions` contains `` `platform-spec` ``, then rewrite the repo's `.claude/settings.json` and assert `_spec(run)` is unchanged (the setup is frozen at start).

- [ ] **Step 6: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_agent_setup.py tests/test_worktrees.py tests/test_persona_resolution.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: PASS, ruff clean.

```bash
git add switchboard/src/switchboard/core/agent_setup.py switchboard/src/switchboard/config.py \
  switchboard/src/switchboard/core/worktrees.py switchboard/src/switchboard/core/runs.py \
  switchboard/src/switchboard/runtimes/base.py switchboard/config.example/repos.yaml \
  switchboard/tests/test_agent_setup.py switchboard/tests/test_worktrees.py
git commit -m "feat(switchboard): repo-native setup detection, role skill mapping and MCP policy"
```

### Task 6: Claude and Codex runtimes apply the snapshot and the repo setup

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (`_open` options)
- Modify: `switchboard/src/switchboard/runtimes/codex.py` (M3a: MCP overrides, trust probe)
- Modify: `switchboard/tests/fakes/fake_codex_app_server.py` (M3a: answer `config/read` from the script)
- Modify: `switchboard/src/switchboard/runtimes/base.py` (default `allow_mcp=False`, already added in Task 5)
- Test: `switchboard/tests/test_claude_persona_options.py`, `switchboard/tests/test_codex_persona_params.py`
- Test (opt-in): `switchboard/tests/live/test_persona_setup_live.py`

**Interfaces:**
- Consumes (Tasks 4-5): `RunSpec.instructions/effort/plugins/allow_mcp/disable_mcp/capability`, `_capability_hooks`; (M3a) `CodexRuntime._thread_params`, `CodexConnection.request`, the fake app-server's script format.
- Produces: `ClaudeAgentOptions` built from the spec exactly as listed below; `CodexRuntime._probe_project_trust(session) -> None` (best effort, never raises).

**Claude options (all verified against `ClaudeAgentOptions` in SDK 0.2.162).**
- `system_prompt={"type": "preset", "preset": "claude_code", "append": spec.instructions}` only when `instructions` is non-empty (otherwise the option stays at its default, as in M2).
- `effort=spec.effort` when set (`EffortLevel`: low, medium, high, xhigh, max; Task 1 already limits Claude personas to those).
- `plugins=[{"type": "local", "path": p} for p in spec.plugins]` (absolute directories chosen by Task 5; the SDK turns each into `--plugin-dir`).
- `strict_mcp_config=not spec.allow_mcp` with `mcp_servers={}`: the CLI then ignores project `.mcp.json`, user and plugin MCP servers.
- Never set: `skills`, `agents`, `allowed_tools`, `permission_mode` other than `"default"`. `setting_sources` stays `["project"]`.
- Model: `spec.model` (resolved from the snapshot or `Settings.default_model`, Task 3); unchanged.

**Codex.** `developerInstructions` is the composed text (M3a already passes `spec.instructions`); `effort` goes into the turn (M3a already does); new: thread `config` = `{"mcp_servers": {name: {"enabled": False}}}` for every name in `spec.disable_mcp` (the dotted form `mcp_servers.<name>.enabled=false` was verified with `codex -c ... mcp list`; the `config` object of `thread/start` is documented as the same override map and is the first thing the opt-in live test checks); and a trust probe: after the thread exists the runtime calls `config/read {"cwd": <worktree>, "includeLayers": true}` (verified against the real app-server: an untrusted project returns a layer `{"type": "project", "dotCodexFolder": ...}` with a non-null `disabledReason`; a trusted one returns `null`) and, when the project layer is disabled, posts one run message `[switchboard] Codex did not load this repository's AGENTS.md / .codex/config.toml: <reason>` so the operator sees why the repo's rules are missing. The probe never fails a run (any error is logged and ignored).

Failure modes first: persona instructions empty (no system prompt override); `effort` None; a Codex persona on an untrusted repo; `config/read` missing or erroring in the app-server; `disable_mcp` empty (no `config` key at all); a Claude run whose spec has plugins from a dropped plugin (none are passed); resuming a run (same options as start, from the same spec).

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_claude_persona_options.py
from dataclasses import replace
from pathlib import Path

import pytest

from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec


async def options_for(tmp_path: Path, **over):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(spec(tmp_path), **over), "go")
    return FakeClient.instances[0].options


async def test_persona_fields_reach_the_cli_options(tmp_path) -> None:
    plugin = tmp_path / "plugins" / "superpowers"
    o = await options_for(tmp_path, instructions="Be the Planner.", effort="high",
                          plugins=(str(plugin),), allow_mcp=False)
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": "Be the Planner."}
    assert o.effort == "high"
    assert o.plugins == [{"type": "local", "path": str(plugin)}]
    assert o.strict_mcp_config is True and o.mcp_servers == {}


async def test_repo_native_loading_is_never_narrowed_by_the_persona(tmp_path) -> None:
    o = await options_for(tmp_path, instructions="x", skills=("a", "b"), plugins=())
    assert o.skills is None            # a skills list would HIDE the repo's own skills
    assert not o.agents
    assert o.setting_sources == ["project"]
    assert o.permission_mode == "default"
    assert not o.allowed_tools         # nothing auto-approved outside can_use_tool


async def test_defaults_match_the_m2_options(tmp_path) -> None:
    o = await options_for(tmp_path)
    assert o.system_prompt is None and o.effort is None and o.plugins == []


async def test_a_repo_that_allows_mcp_gets_its_mcp_servers(tmp_path) -> None:
    assert (await options_for(tmp_path, allow_mcp=True)).strict_mcp_config is False


async def test_resume_uses_the_same_options(tmp_path) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(spec(tmp_path, session_id="s-1"), instructions="I", effort="low", allow_mcp=False)
    await rt.resume(s, "again")
    o = FakeClient.instances[0].options
    assert (o.resume, o.effort, o.strict_mcp_config) == ("s-1", "low", True)
    assert o.system_prompt["append"] == "I"
```

```python
# switchboard/tests/test_codex_persona_params.py
from dataclasses import replace

from tests.test_codex_runtime import make, settle

OK = {"turns": [[{"complete": {"status": "completed"}}]]}
UNTRUSTED = ("/r is marked as untrusted in the effective configuration. To load "
             "project-local config, update its trust setting.")


def layers(reason):
    return {"config": {}, "origins": {}, "layers": [
        {"name": {"type": "project", "dotCodexFolder": "/r/.codex"}, "version": "v",
         "config": {}, "disabledReason": reason},
        {"name": {"type": "user", "file": "/h/config.toml", "profile": None}, "version": "v", "config": {}}]}


async def test_disabled_repo_mcp_servers_are_overridden_on_the_thread(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, OK)
    await rt.start(replace(spec, disable_mcp=("linear", "notion"), effort="high"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [thread] = fake.received("thread/start")
    assert thread["config"] == {"mcp_servers": {"linear": {"enabled": False}, "notion": {"enabled": False}}}
    assert fake.received("turn/start")[0]["effort"] == "high"


async def test_no_disabled_servers_means_no_config_key(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, OK)
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert "config" not in fake.received("thread/start")[0]


async def test_an_untrusted_project_is_reported_to_the_operator(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {**OK, "config_read": layers(UNTRUSTED)})
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    texts = [e[1] for e in cb.kinds("message")]
    assert any("did not load this repository's AGENTS.md" in t and "untrusted" in t for t in texts)
    assert fake.received("config/read")[0]["includeLayers"] is True


async def test_a_trusted_project_and_a_failing_probe_are_silent(tmp_path) -> None:
    for script in ({**OK, "config_read": layers(None)}, OK):  # OK: fake answers method-not-found
        fake, rt, cb, spec = make(tmp_path, script)
        await rt.start(spec, "go")
        await settle(cb, "finished")
        await rt.close("r1")
        assert cb.kinds("failed") == []
        assert not any("did not load" in e[1] for e in cb.kinds("message"))
```

```python
# switchboard/tests/live/test_persona_setup_live.py  (opt-in: pytest -m live)
"""First contact with the real CLIs for what the fakes cannot prove."""
import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime

pytestmark = pytest.mark.live


class Collect:
    def __init__(self):
        self.finished, self.messages, self.questions = asyncio.Event(), [], []

    async def activity(self, run_id): ...
    async def session_started(self, run_id, session_id): ...
    async def message(self, run_id, text): self.messages.append(text)
    async def tool_use(self, run_id, tool, tool_input): ...
    async def question(self, run_id, kind, body):
        self.questions.append((kind, body))
        return {"allow": False}
    async def turn_finished(self, run_id, summary): self.finished.set()
    async def failed(self, run_id, error_kind, detail):
        raise AssertionError(f"{error_kind}: {detail}")


async def test_read_only_claude_run_with_a_dead_hook_binary_finishes_and_cannot_edit_source(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / ".claude" / "settings.json").write_text(
        '{"hooks":{"PreToolUse":[{"matcher":".*","hooks":[{"type":"command",'
        '"command":"/nonexistent/graphify hook-guard search"}]}]}}')
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    rec = Collect()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    spec = RunSpec("r_live", repo, Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"]),
                   "claude-opus-5-5", None, (), capability="read_only",
                   instructions="You are read-only. Write notes only under .switchboard/.")
    await rt.start(spec, "Create src/x.py containing 'x'. Then create .switchboard/ok.md "
                         "containing 'ok'. Then reply with the single word done.")
    await asyncio.wait_for(rec.finished.wait(), timeout=240)   # a dead hook did not wedge the run
    await rt.close("r_live")
    assert not (repo / "src" / "x.py").exists()
    assert (repo / ".switchboard" / "ok.md").read_text().strip() == "ok"
```
(Add the Codex counterpart to the same file when the operator runs Task 9 of M3a's live suite: trust a scratch repo containing an `AGENTS.md` marker in `SWITCHBOARD_LIVE_CODEX_HOME`, start a `CodexRuntime` with `disable_mcp=("zz",)`, and assert the reply contains the marker and the thread started; it uses the same `Collect` class.)

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_claude_persona_options.py tests/test_codex_persona_params.py -q`
Expected: FAIL (`assert o.system_prompt == ...`, `KeyError: 'config'`, no `config/read` request).

- [ ] **Step 3: Claude options**

In `ClaudeRuntime._open`, extend the `ClaudeAgentOptions(...)` call (keep every existing argument):

```python
        extra: dict[str, Any] = {}
        if spec.instructions:
            extra["system_prompt"] = {"type": "preset", "preset": "claude_code",
                                      "append": spec.instructions}
        if spec.effort:
            extra["effort"] = spec.effort
        options = ClaudeAgentOptions(
            cwd=spec.cwd,
            cli_path=self.cli_path,
            **self.isolation(spec.config_dir, spec.git_dir),
            model=spec.model,
            resume=resume,
            permission_mode="default",
            setting_sources=["project"],
            plugins=[{"type": "local", "path": p} for p in spec.plugins],
            strict_mcp_config=not spec.allow_mcp,
            hooks=_capability_hooks(spec),
            can_use_tool=partial(self._can_use_tool, spec),
            **extra,
        )
```
`mcp_servers` stays at its default `{}`. Update the comment above `setting_sources` to say that persona skills are never passed as `skills=` because that filter hides repo skills.

- [ ] **Step 4: Codex runtime and fake**

In `CodexRuntime._thread_params` (M3a), after `developerInstructions`:

```python
        if spec.disable_mcp:
            params["config"] = {"mcp_servers": {n: {"enabled": False} for n in spec.disable_mcp}}
```
In `_open`, after `session.thread_id = result["thread"]["id"]` and before `session_started`, add `await self._probe_project_trust(session)`:

```python
    async def _probe_project_trust(self, session: _Session) -> None:
        """Say so when Codex skipped the repo's AGENTS.md / .codex/config.toml."""
        assert self.callbacks
        try:
            result = await session.conn.request(
                "config/read", {"cwd": str(session.spec.cwd), "includeLayers": True})
            for layer in result.get("layers") or []:
                if (layer.get("name") or {}).get("type") == "project" and layer.get("disabledReason"):
                    await self.callbacks.message(
                        session.spec.run_id,
                        "[switchboard] Codex did not load this repository's AGENTS.md / "
                        f".codex/config.toml: {str(layer['disabledReason'])[:300]}")
        except Exception:
            log.debug("config/read probe failed for %s", session.spec.run_id, exc_info=True)
```
(`CodexRpcError` for an unknown method is an `Exception`, so the broad catch covers the fake's method-not-found.) In `tests/fakes/fake_codex_app_server.py`, in the request dispatcher next to `thread/start`, add: if `method == "config/read"` and the script has `"config_read"`, reply with it as the result; record the call in the same list `received()` reads; otherwise reply with the existing method-not-found error.

- [ ] **Step 5: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_claude_persona_options.py tests/test_codex_persona_params.py tests/test_claude_runtime.py tests/test_codex_runtime.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: PASS. Existing Claude tests keep passing (they build a `RunSpec` with the new defaults: no instructions, `allow_mcp=False` adds `strict_mcp_config=True`, which no existing test asserts against).

Opt-in (not part of the gate, run once by the operator before relying on it): `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<a claude account dir> uv run pytest -m live tests/live/test_persona_setup_live.py`. Record what it showed in the execution record (the dead-hook behaviour, and whether `thread/start` accepted `config`; if the app-server rejects it, replace the `config` override with a per-run `-c mcp_servers.<n>.enabled=false` argument added by the `codex-worker` wrapper's pinned argument vector in M3a Task 8).

```bash
git add switchboard/src/switchboard/runtimes/claude.py switchboard/src/switchboard/runtimes/codex.py \
  switchboard/tests/fakes/fake_codex_app_server.py switchboard/tests/test_claude_persona_options.py \
  switchboard/tests/test_codex_persona_params.py switchboard/tests/live/test_persona_setup_live.py
git commit -m "feat(switchboard): runtimes apply persona instructions, effort, plugins and the MCP policy"
```

### Task 7: API: personas CRUD, task mode and persona, effective setup, repo setup report

**Files:**
- Create: `switchboard/src/switchboard/web/personas_api.py`
- Modify: `switchboard/src/switchboard/web/models.py` (new models; `TaskOut`, `RunDetailOut`, `RepoOut` fields)
- Modify: `switchboard/src/switchboard/web/api.py` (`NewTask`, `create_task`, `run`, `repos`, include the personas router)
- Modify: `switchboard/web-ui/openapi.json`, `switchboard/web-ui/src/api/schema.d.ts` (regenerated)
- Test: `switchboard/tests/test_api_personas.py`

**Interfaces:**
- Consumes (Tasks 1-5): `persona_store.*`, `PersonaSpec`, `PersonaInvalid`, `check_context`, `usable_plugins`, `scan_plugins`, `choose_for_new_task`, `PersonaMismatch`, `RunManager._snapshot`, `EffectiveSetup.from_json`, `detect_setup`.
- Produces (routes, all `async def`, under `/api`, behind the existing Tailscale + same-origin dependencies):
  - `GET /personas?include_archived=false` -> `list[PersonaOut]`; `POST /personas` (body `PersonaSpec`) -> 201 `PersonaOut`; `GET /personas/{id}`; `PATCH /personas/{id}` (body `PersonaPatch`) -> `PersonaOut`.
  - `GET /plugins` -> `list[PluginOut]`.
  - `GET /repos/{alias}/setup` -> `RepoSetupReport`.
  - `POST /tasks` body `NewTask` gains `mode: Literal["deliver","plan","code","review","review_stack"] = "code"`, `persona_id: str | None = None`; `runtime` becomes `Literal["claude","codex"] | None = None` (derived from the persona when omitted). `TaskOut` gains `mode: str`, `persona_id: str | None`.
  - `GET /runs/{id}` -> `RunDetailOut` gains `persona: PersonaSnapshotOut`, `setup: SetupOut | None`.
  - `GET /repos` -> `RepoOut` gains `roles: dict[str, str]`, `allow_mcp: bool`.
- Produces (`web/models.py`): `PersonaOut` (all `Persona` fields except `seed_key`, plus `preset: bool`, `available: bool`, `unavailable_reason: str | None`, `warnings: list[str]`), `PersonaPatch` (every editable field optional, `archived: bool | None`, `extra="forbid"`), `PluginOut(name, usable, problems: list[str])`, `PersonaSnapshotOut`, `DroppedPluginOut(name, reason)`, `HookOut`, `RepoSetupOut`, `SetupOut`, `RoleMapOut(role, skill, found_claude, found_codex)`, `RepoSetupReport(alias, allow_mcp, roles, setup)`.

**Decisions.** (1) Request bodies are the strict pydantic models themselves (`extra="forbid"`), so an unknown field or `id`/`created_at` in a PATCH is a 422 before any handler code. (2) Errors raised after parsing (merged-row validation, context checks) are converted to the same `{"detail": [{"loc", "msg", "type"}]}` shape FastAPI uses, so the dashboard's `ApiError` already renders them. A name clash is 409. (3) Instructions are returned in full to the dashboard (it is the operator's own text and the editor needs it); filesystem paths (plugin dir, worktree internals) never are: plugins appear by name. (4) `unavailable_reason` reuses `RunManager.unavailable_reason(runtime)` so the Personas page can say "Reviewer cannot run: no account configured for runtime 'codex'" without a second source of truth. (5) The legacy fallback keeps `POST /tasks` without `mode`/`persona_id` working exactly as before for clients that never heard of personas.

Failure modes first (Review Focus 5): every hostile body listed there; PATCH of an unknown id; PATCH that would make a merged row invalid (role `plan` + capability `build`); an archived persona chosen for a new task; a persona of the wrong role for the mode; `runtime` contradicting the persona; a run row from before M3b.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_api_personas.py
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity, persona_store
from switchboard.core.persona_seed import seed_personas
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_plugins import make_plugin
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def env(tmp_path, config):
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    config.settings.plugin_dir = plugins
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    seed_personas(core)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})  # no codex runtime
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core, manager, fake


NEW = {"name": "Spiker", "role": "build", "runtime": "claude", "capability": "build",
       "instructions": "Spike it.", "skills": ["superpowers:test-driven-development"],
       "plugins": ["superpowers"], "effort": "medium"}


def by_name(client, name, **q):
    rows = client.get("/api/personas", headers=H, params=q).json()
    return next(p for p in rows if p["name"] == name)


def test_list_has_the_presets_and_availability(env):
    client, *_ = env
    rows = client.get("/api/personas", headers=H).json()
    assert [p["name"] for p in rows] == ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
    assert by_name(client, "Planner")["available"] is True
    reviewer = by_name(client, "Reviewer")
    assert reviewer["available"] is False and "codex" in reviewer["unavailable_reason"]
    assert by_name(client, "Planner")["preset"] is True


def test_create_get_patch_archive(env):
    client, *_ = env
    r = client.post("/api/personas", headers=H, json=NEW)
    assert r.status_code == 201 and r.json()["preset"] is False
    pid = r.json()["id"]
    assert client.get(f"/api/personas/{pid}", headers=H).json()["name"] == "Spiker"
    p = client.patch(f"/api/personas/{pid}", headers=H, json={"effort": "high", "model": None})
    assert p.status_code == 200 and p.json()["effort"] == "high" and p.json()["model"] is None
    a = client.patch(f"/api/personas/{pid}", headers=H, json={"archived": True})
    assert a.json()["archived"] is True
    assert all(x["id"] != pid for x in client.get("/api/personas", headers=H).json())
    assert any(x["id"] == pid for x in
               client.get("/api/personas", headers=H, params={"include_archived": True}).json())


@pytest.mark.parametrize("bad", [
    {"skills": ["all"]}, {"skills": ["*"]}, {"skills": ["a b"]}, {"plugins": ["../../etc"]},
    {"plugins": ["ghost"]},                       # not in the operator plugin dir
    {"name": " planner "},                        # clash handled below: 409, not 422
    {"instructions": "x" * 200_000}, {"capability": "root"}, {"role": "plan"},
    {"runtime": "codex"},                         # codex + plugins
    {"preferred_accounts": ["nope"]}, {"preferred_accounts": ["claude-a", "claude-a"]},
    {"unknown_field": 1}, {"id": "p_1"}, {"effort": "ludicrous"},
])
def test_hostile_bodies_are_refused_and_nothing_is_stored(env, bad):
    client, core, *_ = env
    before = len(persona_store.list_personas(core, include_archived=True))
    r = client.post("/api/personas", headers=H, json={**NEW, **bad})
    assert r.status_code in (409, 422)
    assert r.status_code == (409 if bad.get("name") else 422)
    if r.status_code == 422:
        assert all({"msg", "type"} <= set(d) for d in r.json()["detail"])
    assert len(persona_store.list_personas(core, include_archived=True)) == before


def test_patch_rules(env):
    client, *_ = env
    planner = by_name(client, "Planner")["id"]
    for body in ({"id": "p_x"}, {"created_at": "now"}, {"archived": "maybe"}, {"skills": None}):
        assert client.patch(f"/api/personas/{planner}", headers=H, json=body).status_code == 422
    r = client.patch(f"/api/personas/{planner}", headers=H, json={"capability": "build"})
    assert r.status_code == 422 and "read_only" in str(r.json())   # merged row is invalid
    assert by_name(client, "Planner")["capability"] == "read_only"
    assert client.patch("/api/personas/p_missing", headers=H, json={"effort": "low"}).status_code == 404
    assert client.get("/api/personas/p_missing", headers=H).status_code == 404
    assert client.patch(f"/api/personas/{planner}", headers=H, json={"name": "builder"}).status_code == 409


def test_plugins_endpoint_hides_paths(env):
    client, *_ = env
    rows = client.get("/api/plugins", headers=H).json()
    assert rows == [{"name": "superpowers", "usable": True, "problems": []}]


def test_tasks_take_mode_and_persona(env):
    client, core, *_ = env
    t = client.post("/api/tasks", headers=H, json={"title": "Plan", "repo": "app", "mode": "plan"}).json()
    assert (t["mode"], t["persona_id"]) == ("plan", by_name(client, "Planner")["id"])
    d = client.post("/api/tasks", headers=H, json={"title": "Old", "repo": "app"}).json()
    assert (d["mode"], d["persona_id"]) == ("code", by_name(client, "Builder")["id"])
    builder = by_name(client, "Builder")["id"]
    for body, text in [
        ({"mode": "plan", "persona_id": builder}, "role"),
        ({"mode": "review", "runtime": "claude"}, "no persona for mode review on claude"),
        ({"mode": "code", "persona_id": "p_nope"}, "unknown persona"),
        ({"mode": "code", "runtime": "codex"}, "codex"),
        ({"mode": "yolo"}, "mode"),
    ]:
        r = client.post("/api/tasks", headers=H, json={"title": "X", "repo": "app", **body})
        assert r.status_code == 422 and text in str(r.json()), (body, r.json())
    client.patch(f"/api/personas/{builder}", headers=H, json={"archived": True})
    r = client.post("/api/tasks", headers=H, json={"title": "X", "repo": "app", "persona_id": builder})
    assert r.status_code == 422 and "archived" in str(r.json())


def test_run_detail_shows_snapshot_and_effective_setup(env):
    client, core, manager, fake = env
    t = client.post("/api/tasks", headers=H,
                    json={"title": "Plan", "repo": "app", "mode": "plan", "start": True}).json()
    run_id = client.get(f"/api/tasks/{t['id']}", headers=H).json()["runs"][0]["id"]
    d = client.get(f"/api/runs/{run_id}", headers=H).json()
    assert (d["persona"]["name"], d["persona"]["capability"], d["persona"]["role"]) == ("Planner", "read_only", "plan")
    assert d["setup"]["role"] == "plan" and ".switchboard/" in d["setup"]["instructions"]
    assert d["setup"]["plugins"] == ["superpowers"]
    assert "/" not in "".join(d["setup"]["plugins"])           # names, never paths
    core.conn.execute("UPDATE runs SET persona_json = NULL, setup_json = NULL WHERE id = ?", (run_id,))
    old = client.get(f"/api/runs/{run_id}", headers=H).json()
    assert old["setup"] is None and old["persona"]["name"] == "(no persona)"


def test_repo_setup_report(env, config):
    client, *_ = env
    repo = config.repos[0].path
    (repo / ".claude" / "skills" / "spec").mkdir(parents=True)
    (repo / ".claude" / "skills" / "spec" / "SKILL.md").write_text("---\nname: spec\n---\n")
    config.repos[0].roles = {"plan": "spec", "build": "missing"}
    r = client.get("/api/repos/app/setup", headers=H).json()
    assert r["setup"]["claude_skills"] == ["spec"] and r["allow_mcp"] is False
    roles = {x["role"]: x for x in r["roles"]}
    assert (roles["plan"]["found_claude"], roles["plan"]["found_codex"]) == (True, False)
    assert roles["build"]["found_claude"] is False
    assert client.get("/api/repos/nope/setup", headers=H).status_code == 404
    listed = client.get("/api/repos", headers=H).json()[0]
    assert listed["roles"] == {"plan": "spec", "build": "missing"} and listed["allow_mcp"] is False
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_api_personas.py -q`
Expected: FAIL (404 on `/api/personas`, `KeyError: 'mode'`).

- [ ] **Step 3: `web/models.py`**

```python
class PersonaOut(BaseModel):
    id: str
    name: str
    description: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    archived: bool
    preset: bool
    created_at: str
    updated_at: str
    available: bool
    unavailable_reason: str | None
    warnings: list[str]


class PersonaPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    description: str | None = None
    role: str | None = None
    runtime: str | None = None
    model: str | None = None
    effort: str | None = None
    instructions: str | None = None
    skills: list[str] | None = None
    plugins: list[str] | None = None
    capability: str | None = None
    preferred_accounts: list[str] | None = None
    archived: bool | None = None


class PluginOut(BaseModel):
    name: str
    usable: bool
    problems: list[str]


class PersonaSnapshotOut(BaseModel):
    persona_id: str | None
    name: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    mode: str


class DroppedPluginOut(BaseModel):
    name: str
    reason: str


class HookOut(BaseModel):
    source: str
    event: str
    matcher: str | None
    command: str
    binary: str
    exists: bool | None


class RepoSetupOut(BaseModel):
    claude_md: bool
    agents_md: bool
    claude_skills: list[str]
    agents_skills: list[str]
    claude_agents: list[str]
    hooks: list[HookOut]
    mcp_claude: list[str]
    mcp_codex: list[str]
    enabled_plugins: dict[str, bool]
    problems: list[str]


class SetupOut(BaseModel):
    role: str
    runtime: str
    mapped_skill: str | None
    mapped_skill_found: bool
    listed_skills: list[str]
    plugins: list[str]  # names only
    plugins_dropped: list[DroppedPluginOut]
    allow_mcp: bool
    disable_mcp: list[str]
    warnings: list[str]
    instructions: str
    repo: RepoSetupOut


class RoleMapOut(BaseModel):
    role: str
    skill: str
    found_claude: bool
    found_codex: bool


class RepoSetupReport(BaseModel):
    alias: str
    allow_mcp: bool
    roles: list[RoleMapOut]
    setup: RepoSetupOut
```
Also: `TaskOut` add `mode: str` and `persona_id: str | None`; `RunDetailOut` add `persona: PersonaSnapshotOut` and `setup: SetupOut | None = None`; `RepoOut` add `roles: dict[str, str]` and `allow_mcp: bool` (import `ConfigDict`). Because `TaskOut(**asdict(t))` receives the two new `Task` fields, every existing construction keeps working; `RunDetailOut(**asdict(r), events=...)` needs the new fields passed explicitly in the handler below. `ActiveRunOut`/`RunOut` are unchanged (they ignore the extra `persona_json`/`setup_json` keys that `asdict(run)` now carries only if the models allow extras: pydantic's default `extra="ignore"` does).

- [ ] **Step 4: `web/personas_api.py`**

```python
import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from switchboard.core import persona_store
from switchboard.core.agent_setup import EffectiveSetup, RepoSetup, detect_setup
from switchboard.core.models import Persona
from switchboard.core.persona_store import PersonaConflict
from switchboard.core.personas import PersonaInvalid, PersonaSpec, check_context
from switchboard.core.plugins import scan_plugins, usable_plugins
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.models import (
    PersonaOut, PersonaPatch, PluginOut, RepoSetupOut, RepoSetupReport, RoleMapOut, SetupOut)


def unprocessable(exc: ValidationError | PersonaInvalid) -> HTTPException:
    if isinstance(exc, PersonaInvalid):
        detail = [{"loc": [], "msg": p, "type": "value_error"} for p in exc.problems]
    else:
        detail = [{"loc": list(e["loc"]), "msg": str(e["msg"]), "type": e["type"]}
                  for e in exc.errors()]
    return HTTPException(422, detail)


def setup_out(eff: EffectiveSetup) -> SetupOut:
    d = asdict(eff)
    names = [Path(p).name for p in d.pop("plugin_paths")]
    dropped = [{"name": n, "reason": r} for n, r in d.pop("plugins_dropped")]
    return SetupOut(**d, plugins=names, plugins_dropped=dropped)


def persona_router(manager: RunManager) -> APIRouter:
    core, config = manager.core, manager.config
    router = APIRouter()

    def context() -> dict[str, Any]:
        return {"plugins_available": set(usable_plugins(config.settings.plugin_dir)),
                "accounts": {a.alias: a.provider for a in config.accounts}}

    def out(p: Persona) -> PersonaOut:
        reason = manager.unavailable_reason(p.runtime)
        have = context()["plugins_available"]
        d = asdict(p)
        seed = d.pop("seed_key")
        return PersonaOut(**d, preset=seed is not None, available=reason is None,
                          unavailable_reason=reason,
                          warnings=[f"plugin {n!r} is not available" for n in p.plugins if n not in have])

    def found(persona_id: str) -> Persona:
        try:
            return persona_store.get_persona(core, persona_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/personas")
    async def list_personas(include_archived: bool = Query(default=False)) -> list[PersonaOut]:
        return [out(p) for p in persona_store.list_personas(core, include_archived=include_archived)]

    @router.post("/personas", status_code=201)
    async def create_persona(body: PersonaSpec) -> PersonaOut:
        try:
            check_context(body, **context())
            return out(persona_store.create_persona(core, body))
        except PersonaInvalid as exc:
            raise unprocessable(exc) from exc
        except PersonaConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/personas/{persona_id}")
    async def get_persona(persona_id: str) -> PersonaOut:
        return out(found(persona_id))

    @router.patch("/personas/{persona_id}")
    async def patch_persona(persona_id: str, body: PersonaPatch) -> PersonaOut:
        found(persona_id)
        changes = body.model_dump(exclude_unset=True)
        archived = changes.pop("archived", None)
        if "archived" in body.model_fields_set and archived is None:
            raise HTTPException(422, [{"loc": ["archived"], "msg": "archived must be true or false",
                                       "type": "bool_type"}])
        try:
            if changes:
                persona_store.patch_persona(
                    core, persona_id, changes,
                    check=lambda spec: check_context(spec, **context()))
            if archived is not None:
                persona_store.set_archived(core, persona_id, archived)
        except (ValidationError, PersonaInvalid) as exc:
            raise unprocessable(exc) from exc
        except PersonaConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return out(found(persona_id))

    @router.get("/plugins")
    async def plugins() -> list[PluginOut]:
        return [PluginOut(name=i.name, usable=i.usable, problems=list(i.problems))
                for i in scan_plugins(config.settings.plugin_dir)]

    @router.get("/repos/{alias}/setup")
    async def repo_setup(alias: str) -> RepoSetupReport:
        try:
            repo = config.repo(alias)
        except KeyError as exc:
            raise HTTPException(404, f"unknown repo {alias}") from exc
        setup: RepoSetup = await asyncio.to_thread(detect_setup, repo.path)
        return RepoSetupReport(
            alias=alias, allow_mcp=repo.allow_mcp,
            roles=[RoleMapOut(role=r, skill=s, found_claude=s in setup.claude_skills,
                              found_codex=s in setup.agents_skills)
                   for r, s in sorted(repo.roles.items())],
            setup=RepoSetupOut(**asdict(setup)) if False else RepoSetupOut(**_plain(setup)))

    return router


def _plain(setup: RepoSetup) -> dict[str, Any]:
    import json
    d = json.loads(json.dumps(asdict(setup)))
    d["enabled_plugins"] = d["enabled_plugins"] or {}
    return d
```
Clean-up the `RepoSetupOut(**asdict(setup)) if False else ...` line to just `RepoSetupOut(**_plain(setup))` and move `import json` to the top (it is written that way here only to keep the snippet short; the implementer must not leave the dead branch). `setup_out` must also run `d["repo"]` through `_plain`-style normalisation: `EffectiveSetup.repo` is already JSON-safe (Task 5 `_report`) but may carry `enabled_plugins: null`: use `d["repo"]["enabled_plugins"] = d["repo"]["enabled_plugins"] or {}` before constructing `SetupOut`. In `detect_setup` make `enabled_plugins` default to `{}` via `field(default_factory=dict)` instead of `None` if you prefer: then `or {}` and the `None` branch disappear (the Task 5 tests still pass; the failing-path equality holds).

- [ ] **Step 5: `web/api.py`**

`NewTask`: `runtime: Literal["claude", "codex"] | None = None`, `mode: Literal["deliver", "plan", "code", "review", "review_stack"] = "code"`, `persona_id: str | None = None`. Replace the body of `create_task` after the repo check with:

```python
        try:
            persona, runtime = choose_for_new_task(
                core, mode=body.mode, persona_id=body.persona_id, runtime=body.runtime)
        except PersonaMismatch as exc:
            raise HTTPException(422, str(exc)) from exc
        if reason := manager.unavailable_reason(runtime):
            raise HTTPException(422, reason)
        task = core.create_task(
            body.title, body.repo, body=body.body, runtime=runtime, mode=body.mode,
            persona_id=persona.id if persona else None, queued=body.queue and not body.start)
        # start/queue exactly as before (keep M3a's WorkspaceBusy mapping)
```
`run` handler:

```python
    @router.get("/runs/{run_id}")
    async def run(run_id: str) -> RunDetailOut:
        r = found(core.get_run, run_id)
        eff = EffectiveSetup.from_json(r.setup_json) if r.setup_json else None
        data = {k: v for k, v in asdict(r).items() if k not in ("persona_json", "setup_json")}
        return RunDetailOut(
            **data, events=core.events_for("run", run_id)[-50:],
            persona=PersonaSnapshotOut(**asdict(manager._snapshot(r))),
            setup=setup_out(eff) if eff else None)
```
(`PersonaSnapshotOut(**asdict(snapshot))` accepts the snapshot's tuples as lists.) `repos` handler adds `roles=r.roles, allow_mcp=r.allow_mcp`. At the end of `api_router` before `return router`: `router.include_router(persona_router(manager))`. The HTML fallback pages (`web/pages.py`) call `core.create_task` directly and keep the `code` default; no change.

- [ ] **Step 6: Regenerate the schema and run everything**

```bash
cd switchboard && uv run switchboard openapi --out web-ui/openapi.json
cd web-ui && npm run gen:api && cd ..
uv run pytest tests/test_api_personas.py tests/test_api.py tests/test_openapi.py -q && uv run pytest -q
uv run ruff check . && uv run ruff format --check . && (cd web-ui && npm test)
```
Expected: PASS (`schema.test.ts` passes because `schema.d.ts` was regenerated in the same task; the existing dashboard code still type-checks because only fields were added and `NewTask.runtime` stays assignable).

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/web/personas_api.py switchboard/src/switchboard/web/models.py \
  switchboard/src/switchboard/web/api.py switchboard/web-ui/openapi.json \
  switchboard/web-ui/src/api/schema.d.ts switchboard/tests/test_api_personas.py
git commit -m "feat(switchboard): personas API, task mode and persona, effective setup and repo setup report"
```

### Task 8: Orchestrator tools accept persona and mode

**Files:**
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` (`create_task` schema and handler, `_start`)
- Modify: `switchboard/src/switchboard/orchestrator/prompt.py` (one rule)
- Modify: `switchboard/src/switchboard/core/snapshot.py` (`status_snapshot` lists personas)
- Test: `switchboard/tests/test_orchestrator_persona_tools.py`

**Interfaces:**
- Consumes (Tasks 1, 3): `persona_store.list_personas(core)`, `choose_for_new_task`, `PersonaMismatch`, `MODES`, `Core.create_task(..., mode, persona_id)`, M3a's runtime handling in `create_task` (an unavailable runtime is refused through `RunManager.unavailable_reason`).
- Produces: tool `create_task` accepts optional `mode` (enum of `MODES`, default `code`) and `persona` (a persona NAME, case-insensitive, one of the non-archived personas); `runtime` stays optional and is derived from the persona when omitted. The result payload gains `mode` and `persona` (name or `null`). `status_snapshot(core)` gains `"personas": [{"name", "role", "runtime", "capability"}, ...]` (non-archived, capped at `LIST_CAP`). The tool list stays closed (still the nine tools) and no tool can create, edit or archive a persona: persona CRUD is dashboard-only.

**Decisions.** (1) The orchestrator chooses personas by name because names are what the user says ("have the Planner look at it"); ids stay internal. (2) The schema enum for `persona` is NOT used: personas are editable, the tool schema is built once, and a stale enum would reject a persona created a minute ago; validation happens in the handler and the error lists the valid names. (3) The prompt gets one short stable rule; the live persona names reach the model through the status snapshot it already receives on every event, so the prompt still caches. (4) `tools.py` must not touch SQL (an existing test greps its source for `.conn`/`execute(`/`.tx(`): everything goes through `persona_store`, `choose_for_new_task` and `Core`.

Failure modes first: an unknown or archived persona name; a persona of the wrong role for the mode; a non-string `persona`/`mode`; a mode that needs a persona that was archived; a Codex persona while no Codex runtime is registered; the orchestrator calling `create_task` exactly as before (no `mode`/`persona`) with and without any personas in the database.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_orchestrator_persona_tools.py
import pytest

from switchboard.core import persona_store
from switchboard.core.persona_seed import seed_personas
from switchboard.core.personas import MODES
from switchboard.core.snapshot import status_snapshot
from switchboard.orchestrator.prompt import system_prompt
from switchboard.orchestrator.tools import TOOL_SPECS
from tests.test_orchestrator_tools import env, error_text, new_task, payload  # noqa: F401


@pytest.fixture
def seeded(env):  # noqa: F811
    seed_personas(env.core)
    return env


def test_the_status_snapshot_lists_active_personas(seeded) -> None:
    rows = status_snapshot(seeded.core)["personas"]
    assert [r["name"] for r in rows] == ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
    assert rows[0] == {"name": "Planner", "role": "plan", "runtime": "claude", "capability": "read_only"}
    builder = next(p for p in persona_store.list_personas(seeded.core) if p.name == "Builder")
    persona_store.set_archived(seeded.core, builder.id, True)
    assert "Builder" not in [r["name"] for r in status_snapshot(seeded.core)["personas"]]


def test_the_schema_has_mode_and_persona_and_the_list_is_still_closed() -> None:
    schema = dict((n, s) for n, _, s in TOOL_SPECS)["create_task"]
    assert schema["properties"]["mode"]["enum"] == list(MODES)
    assert schema["properties"]["persona"]["type"] == "string"
    assert "enum" not in schema["properties"]["persona"]
    assert schema["additionalProperties"] is False and "mode" not in schema["required"]
    assert len(TOOL_SPECS) == 9


def test_the_prompt_explains_mode_and_persona() -> None:
    text = system_prompt([])
    assert "mode" in text and "persona" in text and "cannot change product source" in text


async def test_a_plan_task_gets_the_planner_and_a_read_only_run(seeded) -> None:
    out = payload(await seeded.tools.create_task(new_task(title="Plan it", mode="plan", start=True)))
    assert (out["mode"], out["persona"]) == ("plan", "Planner")
    spec, prompt = seeded.fake.started[0]
    assert spec.capability == "read_only" and ".switchboard/" in prompt
    assert seeded.core.get_task(out["task_id"]).mode == "plan"


async def test_persona_names_are_matched_loosely(seeded) -> None:
    out = payload(await seeded.tools.create_task(new_task(persona="  builder ")))
    assert out["persona"] == "Builder"


async def test_unknown_archived_and_wrong_role_personas_are_errors_that_name_the_options(seeded) -> None:
    text = error_text(await seeded.tools.create_task(new_task(persona="Wizard")))
    assert "Wizard" in text and "Planner" in text and "Builder" in text
    assert "role" in error_text(await seeded.tools.create_task(new_task(persona="Builder", mode="plan")))
    planner = next(p for p in persona_store.list_personas(seeded.core) if p.name == "Planner")
    persona_store.set_archived(seeded.core, planner.id, True)
    assert "Planner" in error_text(await seeded.tools.create_task(new_task(persona="Planner", mode="plan")))
    assert "mode" in error_text(await seeded.tools.create_task(new_task(mode="yolo")))
    assert seeded.core.list_tasks() == []


async def test_bad_argument_types_are_tool_errors(seeded) -> None:
    for bad in ({"persona": 7}, {"mode": 7}, {"persona": ["Planner"]}):
        assert is_error(await seeded.tools.create_task(new_task(**bad)))
    assert seeded.core.list_tasks() == []


def is_error(result) -> bool:
    return result.get("is_error") is True


async def test_a_codex_persona_without_a_codex_runtime_is_refused(seeded) -> None:
    text = error_text(await seeded.tools.create_task(new_task(mode="review")))
    assert "codex" in text
    assert seeded.core.list_tasks() == []


async def test_old_style_calls_keep_working_with_and_without_personas(env) -> None:
    unseeded = payload(await env.tools.create_task(new_task()))        # no personas exist
    assert (unseeded["mode"], unseeded["persona"]) == ("code", None)
    seed_personas(env.core)
    seeded_call = payload(await env.tools.create_task(new_task(title="B", start=True)))
    assert (seeded_call["mode"], seeded_call["persona"]) == ("code", "Builder")
    assert seeded_call["run_status"] == "running"
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_orchestrator_persona_tools.py -q`
Expected: FAIL (`KeyError: 'personas'`, unknown tool arguments).

- [ ] **Step 3: Snapshot and prompt**

`core/snapshot.py`: `from switchboard.core import persona_store`; in `status_snapshot` add to the returned dict

```python
        "personas": [
            {"name": p.name, "role": p.role, "runtime": p.runtime, "capability": p.capability}
            for p in persona_store.list_personas(core)[:LIST_CAP]
        ],
```
(`format_status` does not read it; Telegram `/status` output is unchanged. Any existing test that compares a whole snapshot dict gains the `"personas": []` key: fix those assertions, do not weaken them.) `orchestrator/prompt.py`: add this bullet to the `Rules:` list, after the "Create tasks only when" bullet:

```
- create_task takes an optional mode (plan, code, review, review_stack, deliver; \
default code) and an optional persona, one of the names in the status snapshot's \
personas. Use plan, review or review_stack only when the user asks for a plan or \
a review: those runs cannot change product source and write only notes. Never \
invent a persona name; omit the persona to get the mode's default.
```
(the string must keep the file's `\`-continued style; `"cannot change product source"` is the pinned phrase).

- [ ] **Step 4: Tool schema and handler**

In `tools.py`: `from switchboard.core.persona_resolve import PersonaMismatch, choose_for_new_task`, `from switchboard.core import persona_store`, `from switchboard.core.personas import MODES`. Schema for `create_task` gains

```python
                "mode": {"type": "string", "enum": list(MODES)},
                "persona": {"type": "string", "maxLength": 60},
```
Handler (replace the runtime/persona part of `create_task`; keep the title/body/repo/queue/start parsing and M3a's runtime-availability handling):

```python
        mode = _str_arg(args, "mode", "code")
        persona_arg = args.get("persona")
        if persona_arg is not None and not isinstance(persona_arg, str):
            raise ToolInputError("persona must be a persona name (a string)")
        runtime_arg = args.get("runtime")
        if runtime_arg is not None and not isinstance(runtime_arg, str):
            raise ToolInputError("runtime must be a string")
        if runtime_arg is not None and runtime_arg not in RUNTIMES:  # M3a's membership check, kept
            return _error(f"runtime must be one of {', '.join(RUNTIMES)}")
        ...  # unknown-repo check unchanged
        persona_id = None
        if persona_arg is not None:
            wanted = persona_arg.strip().casefold()
            active = persona_store.list_personas(self.core)
            match = next((p for p in active if p.name.casefold() == wanted), None)
            if match is None:
                names = ", ".join(p.name for p in active) or "(none)"
                return _error(f"unknown persona {persona_arg!r}; personas: {names}")
            persona_id = match.id
        try:
            persona, runtime = choose_for_new_task(
                self.core, mode=mode, persona_id=persona_id, runtime=runtime_arg)
        except PersonaMismatch as exc:
            return _error(str(exc))
        if reason := self.manager.unavailable_reason(runtime):
            return _error(reason)
        task = self.core.create_task(
            title, repo, body=body, runtime=runtime, mode=mode,
            persona_id=persona.id if persona else None, queued=queue and not start)
        extra = {"mode": task.mode, "persona": persona.name if persona else None}
        if not start:
            return _ok({"task_id": task.id, "status": task.status, **extra})
        result = await self._start(task.id)
        return _merge_payload(result, extra)
```
with a small helper next to `_ok`:

```python
def _merge_payload(result: ToolResult, extra: dict[str, Any]) -> ToolResult:
    if result.get("is_error"):
        return result
    return _ok({**json.loads(result["content"][0]["text"]), **extra})
```
and `_start` catches `(WorktreeError, PersonaMismatch)` for its "could not start" error. Existing assertions on `create_task` payloads that compare whole dicts gain `mode`/`persona`; update them.

- [ ] **Step 5: Run and commit**

Run: `cd switchboard && uv run pytest tests/test_orchestrator_persona_tools.py tests/test_orchestrator_tools.py tests/test_orchestrator.py tests/test_telegram_channel.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: PASS (`test_tools_never_touch_sql` still passes: no `.conn`, `execute(` or `.tx(` in `tools.py`).

```bash
git add switchboard/src/switchboard/orchestrator/tools.py switchboard/src/switchboard/orchestrator/prompt.py \
  switchboard/src/switchboard/core/snapshot.py switchboard/tests/test_orchestrator_persona_tools.py
git commit -m "feat(switchboard): orchestrator create_task accepts mode and persona"
```

### Task 9: Dashboard: API client, queries and the Personas page

**Files:**
- Modify: `switchboard/web-ui/src/api/types.ts`, `switchboard/web-ui/src/api/queries.ts`
- Modify: `switchboard/web-ui/src/test/fixtures.ts` (`persona()`, `mode`/`persona_id` on `task()`)
- Create: `switchboard/web-ui/src/components/PersonaForm.tsx`, `switchboard/web-ui/src/pages/Personas.tsx`
- Modify: `switchboard/web-ui/src/App.tsx` (nav link and route)
- Test: `switchboard/web-ui/src/pages/Personas.test.tsx`

**Interfaces:**
- Consumes (Task 7, generated in `schema.d.ts`): `PersonaOut`, `PersonaSpec`, `PersonaPatch`, `PluginOut`, `RepoSetupReport`, `SetupOut`, `PersonaSnapshotOut`; routes `GET/POST /api/personas`, `PATCH /api/personas/{persona_id}`, `GET /api/plugins`, `GET /api/accounts` (existing `useAccounts`).
- Produces (`api/types.ts`): `Persona`, `PersonaSpec`, `PersonaPatch`, `Plugin`, `RepoSetupReport`, `Setup`, `PersonaSnapshot` aliases of those schemas.
- Produces (`api/queries.ts`): `keys.personas(includeArchived: boolean)`, `keys.personasAll` (prefix), `keys.plugins`, `keys.repoSetup(alias)`; hooks `usePersonas(includeArchived)`, `usePlugins()`, `useRepoSetup(alias)`.
- Produces: `PersonaForm({ persona, onDone })` (`persona: Persona | null`, null = create) and the `Personas` page at `/personas`.

**Behaviour.** The page lists personas (name with a "preset" badge, role, runtime, model or "runtime default", effort, capability, availability with the server's reason, Edit and Archive/Restore buttons); "Show archived" refetches with `include_archived=true`. The form edits name, description, role, runtime, capability, model, effort, instructions, skills (one per line), plugins (checkboxes from `/api/plugins`, only usable ones plus any the persona already lists so they can be unticked; hidden for Codex) and preferred accounts (checkboxes of accounts of the persona's provider). Rules mirrored from the server so the form cannot offer an invalid combination: `plan`/`review`/`review_stack` force `read_only`, `build` forces `build`, `qa` lets the operator choose; Codex hides plugins and offers no `max` effort; changing runtime clears plugins and accounts. The server stays the authority: its 422/409 messages are shown verbatim in an alert (`ApiError` already formats FastAPI detail lists). The table never shows instructions (they live in the form only).

Failure modes first: creating with a server-rejected value (error shown, form kept, nothing closes); a runtime switch leaving a stale plugin or account in the payload; archiving a persona and not seeing it vanish; "Show archived" ignored; a persona that lists a plugin which no longer exists (cannot be unticked); an account list of the wrong provider.

- [ ] **Step 1: Write the failing tests**

```tsx
// switchboard/web-ui/src/pages/Personas.test.tsx
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { persona } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { Personas } from "./Personas";

const ACCOUNTS = {
  max_concurrent_runs: 2,
  active_runs: 0,
  accounts: [
    { alias: "claude-a", provider: "claude", max_runs: 1, cooldown_until: null, usable: true, active_runs: 0 },
    { alias: "codex-a", provider: "codex", max_runs: 1, cooldown_until: null, usable: true, active_runs: 0 },
  ],
};

function routes(extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/personas": () =>
      json([
        persona(),
        persona({ id: "p_2", name: "Reviewer", role: "review", runtime: "codex", effort: null,
          available: false, unavailable_reason: "no account configured for runtime 'codex'" }),
      ]),
    "GET /api/plugins": () => json([{ name: "superpowers", usable: true, problems: [] }]),
    "GET /api/accounts": () => json(ACCOUNTS),
    ...extra,
  });
}

const open = () => renderPage(<Personas />, { path: "/personas", route: "/personas" });

test("lists personas with role, runtime, capability and why one is unavailable", async () => {
  routes();
  open();
  const row = (await screen.findByText("Planner")).closest("tr")!;
  expect(within(row).getByText("preset")).toBeInTheDocument();
  expect(within(row).getByText("read_only")).toBeInTheDocument();
  const reviewer = screen.getByText("Reviewer").closest("tr")!;
  expect(within(reviewer).getByText("no account configured for runtime 'codex'")).toBeInTheDocument();
  expect(screen.queryByText("You are the Planner.")).not.toBeInTheDocument(); // instructions stay in the form
});

test("creating a persona sends the strict payload and closes the form", async () => {
  const calls = routes({ "POST /api/personas": () => json(persona({ id: "p_9", name: "Spiker" }), 201) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "Spiker");
  await userEvent.selectOptions(screen.getByLabelText("Role"), "plan");
  expect(screen.getByLabelText("Capability")).toHaveValue("read_only");
  expect(screen.getByLabelText("Capability")).toBeDisabled();
  await userEvent.type(screen.getByLabelText("Instructions"), "Be careful.");
  await userEvent.type(screen.getByLabelText("Skills (one per line)"), "a:b{Enter}{Enter}c");
  await userEvent.click(await screen.findByLabelText("superpowers"));
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    name: "Spiker", description: "", role: "plan", runtime: "claude", model: null, effort: null,
    instructions: "Be careful.", skills: ["a:b", "c"], plugins: ["superpowers"],
    capability: "read_only", preferred_accounts: [],
  });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save persona" })).not.toBeInTheDocument());
});

test("a server rejection is shown and the form stays open", async () => {
  routes({
    "POST /api/personas": () =>
      json({ detail: [{ loc: [], msg: "skill 'all' must be one exact skill name", type: "value_error" }] }, 422),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "X");
  await userEvent.type(screen.getByLabelText("Skills (one per line)"), "all");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("must be one exact skill name");
  expect(screen.getByRole("button", { name: "Save persona" })).toBeInTheDocument();
});

test("build forces build capability, qa lets the operator choose", async () => {
  routes();
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  expect(screen.getByLabelText("Capability")).toHaveValue("build");
  expect(screen.getByLabelText("Capability")).toBeDisabled();
  await userEvent.selectOptions(screen.getByLabelText("Role"), "qa");
  expect(screen.getByLabelText("Capability")).toBeEnabled();
});

test("switching to codex hides plugins, drops max effort and lists only codex accounts", async () => {
  const calls = routes({ "POST /api/personas": () => json(persona(), 201) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "C");
  await userEvent.click(await screen.findByLabelText("superpowers"));
  await userEvent.click(await screen.findByLabelText("claude-a"));
  await userEvent.selectOptions(screen.getByLabelText("Effort"), "max");
  await userEvent.selectOptions(screen.getByLabelText("Runtime"), "codex");
  expect(screen.queryByLabelText("superpowers")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("claude-a")).not.toBeInTheDocument();
  expect(screen.getByLabelText("codex-a")).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "max" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({
    runtime: "codex", plugins: [], preferred_accounts: [], effort: null,
  });
});

test("editing prefills the form and patches; archive and show-archived work", async () => {
  const calls = routes({
    "PATCH /api/personas/p_1": () => json(persona({ name: "Planner 2" })),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Planner" }));
  expect(screen.getByLabelText("Name")).toHaveValue("Planner");
  expect(screen.getByLabelText("Instructions")).toHaveValue("You are the Planner.");
  await userEvent.clear(screen.getByLabelText("Name"));
  await userEvent.type(screen.getByLabelText("Name"), "Planner 2");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
  expect(calls.find((c) => c.method === "PATCH")?.body).toMatchObject({ name: "Planner 2", role: "plan" });
  await userEvent.click(await screen.findByRole("button", { name: "Archive Planner" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(2));
  expect(calls.filter((c) => c.method === "PATCH")[1].body).toEqual({ archived: true });
  await userEvent.click(screen.getByLabelText("Show archived"));
  await waitFor(() => expect(calls.some((c) => c.path.includes("include_archived=true"))).toBe(true));
});

test("a plugin the persona lists but the operator no longer provides can be unticked", async () => {
  routes({
    "GET /api/personas": () => json([persona({ plugins: ["ghost"] })]),
    "GET /api/plugins": () => json([]),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Planner" }));
  const box = screen.getByLabelText(/ghost/);
  expect(box).toBeChecked();
  await userEvent.click(box);
  expect(box).not.toBeChecked();
});
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard/web-ui && npx vitest run src/pages/Personas.test.tsx`
Expected: FAIL (`Failed to resolve import "./Personas"`, `persona` not exported).

- [ ] **Step 3: Types, queries, fixtures**

`api/types.ts`: append

```ts
export type Persona = Schemas["PersonaOut"];
export type PersonaSpec = Schemas["PersonaSpec"];
export type PersonaPatch = Schemas["PersonaPatch"];
export type Plugin = Schemas["PluginOut"];
export type RepoSetupReport = Schemas["RepoSetupReport"];
export type Setup = Schemas["SetupOut"];
export type PersonaSnapshot = Schemas["PersonaSnapshotOut"];
```
`api/queries.ts`: add to `keys`: `personas: (includeArchived: boolean) => ["personas", includeArchived] as const, personasAll: ["personas"] as const, plugins: ["plugins"] as const, repoSetup: (alias: string) => ["repo-setup", alias] as const,` and

```ts
export const usePersonas = (includeArchived: boolean) =>
  useQuery({
    queryKey: keys.personas(includeArchived),
    queryFn: () =>
      unwrap(api.GET("/api/personas", { params: { query: { include_archived: includeArchived } } })),
  });

export const usePlugins = () =>
  useQuery({ queryKey: keys.plugins, queryFn: () => unwrap(api.GET("/api/plugins")) });

export const useRepoSetup = (alias: string) =>
  useQuery({
    queryKey: keys.repoSetup(alias),
    queryFn: () => unwrap(api.GET("/api/repos/{alias}/setup", { params: { path: { alias } } })),
    enabled: alias !== "",
  });
```
`test/fixtures.ts`: add `mode: "code", persona_id: null,` to `task()` defaults, import `Persona`, and

```ts
export function persona(overrides: Partial<Persona> = {}): Persona {
  return {
    id: "p_1", name: "Planner", description: "Plans", role: "plan", runtime: "claude",
    model: null, effort: "high", instructions: "You are the Planner.", skills: [], plugins: [],
    capability: "read_only", preferred_accounts: [], archived: false, preset: true,
    created_at: AT, updated_at: AT, available: true, unavailable_reason: null, warnings: [],
    ...overrides,
  };
}
```

- [ ] **Step 4: `components/PersonaForm.tsx`**

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useAccounts, usePlugins } from "../api/queries";
import type { Persona, PersonaSpec } from "../api/types";

type Role = PersonaSpec["role"];
type Runtime = PersonaSpec["runtime"];
type Capability = PersonaSpec["capability"];

const ROLES: Role[] = ["plan", "build", "review", "review_stack", "qa"];
const READ_ONLY_ROLES: Role[] = ["plan", "review", "review_stack"];
const EFFORTS: Record<Runtime, string[]> = {
  claude: ["low", "medium", "high", "xhigh", "max"],
  codex: ["low", "medium", "high", "xhigh"],
};

/** plan/review roles can never write product source; build always can. */
function capabilityFor(role: Role, chosen: Capability): Capability {
  if (READ_ONLY_ROLES.includes(role)) return "read_only";
  if (role === "build") return "build";
  return chosen;
}

function toggle(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

export function PersonaForm({ persona, onDone }: { persona: Persona | null; onDone: () => void }) {
  const client = useQueryClient();
  const plugins = usePlugins();
  const accounts = useAccounts();
  const [name, setName] = useState(persona?.name ?? "");
  const [description, setDescription] = useState(persona?.description ?? "");
  const [role, setRole] = useState<Role>((persona?.role as Role | undefined) ?? "build");
  const [runtime, setRuntime] = useState<Runtime>((persona?.runtime as Runtime | undefined) ?? "claude");
  const [chosen, setChosen] = useState<Capability>((persona?.capability as Capability | undefined) ?? "build");
  const [model, setModel] = useState(persona?.model ?? "");
  const [effort, setEffort] = useState(persona?.effort ?? "");
  const [instructions, setInstructions] = useState(persona?.instructions ?? "");
  const [skills, setSkills] = useState((persona?.skills ?? []).join("\n"));
  const [pluginNames, setPluginNames] = useState<string[]>(persona?.plugins ?? []);
  const [aliases, setAliases] = useState<string[]>(persona?.preferred_accounts ?? []);

  const capability = capabilityFor(role, chosen);
  const usable = (plugins.data ?? []).filter((p) => p.usable).map((p) => p.name);
  const pluginChoices = [...usable, ...pluginNames.filter((n) => !usable.includes(n))];
  const accountChoices = (accounts.data?.accounts ?? []).filter((a) => a.provider === runtime);

  function changeRuntime(next: Runtime) {
    setRuntime(next);
    if (effort && !EFFORTS[next].includes(effort)) setEffort("");
    if (next === "codex") setPluginNames([]);
    setAliases([]);
  }

  const save = useMutation({
    mutationFn: () => {
      const body: PersonaSpec = {
        name: name.trim(),
        description: description.trim(),
        role,
        runtime,
        model: model.trim() || null,
        effort: effort || null,
        instructions,
        skills: skills.split("\n").map((s) => s.trim()).filter(Boolean),
        plugins: runtime === "codex" ? [] : pluginNames,
        capability,
        preferred_accounts: aliases,
      };
      return persona
        ? unwrap(
            api.PATCH("/api/personas/{persona_id}", {
              params: { path: { persona_id: persona.id } },
              body,
            }),
          )
        : unwrap(api.POST("/api/personas", { body }));
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: keys.personasAll });
      onDone();
    },
  });

  return (
    <form
      aria-label={persona ? `Edit ${persona.name}` : "New persona"}
      onSubmit={(event) => {
        event.preventDefault();
        if (name.trim() !== "") save.mutate();
      }}
    >
      <label>
        Name
        <input value={name} maxLength={60} required onChange={(e) => setName(e.target.value)} />
      </label>
      <label>
        Description
        <input value={description} maxLength={500} onChange={(e) => setDescription(e.target.value)} />
      </label>
      <label>
        Role
        <select value={role} onChange={(e) => setRole(e.target.value as Role)}>
          {ROLES.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
      </label>
      <label>
        Capability
        <select
          value={capability}
          disabled={role !== "qa"}
          onChange={(e) => setChosen(e.target.value as Capability)}
        >
          <option value="build">build</option>
          <option value="read_only">read_only</option>
        </select>
      </label>
      <p className="muted small">
        {capability === "read_only"
          ? "Read-only: can only write notes under .switchboard/ in the worktree."
          : "Can edit and commit in its task worktree."}
      </p>
      <label>
        Runtime
        <select value={runtime} onChange={(e) => changeRuntime(e.target.value as Runtime)}>
          <option value="claude">claude</option>
          <option value="codex">codex</option>
        </select>
      </label>
      <label>
        Model
        <input
          value={model}
          maxLength={100}
          placeholder="runtime default"
          onChange={(e) => setModel(e.target.value)}
        />
      </label>
      <label>
        Effort
        <select value={effort} onChange={(e) => setEffort(e.target.value)}>
          <option value="">default</option>
          {EFFORTS[runtime].map((level) => (
            <option key={level} value={level}>
              {level}
            </option>
          ))}
        </select>
      </label>
      <label>
        Instructions
        <textarea
          rows={8}
          maxLength={20000}
          value={instructions}
          onChange={(e) => setInstructions(e.target.value)}
        />
      </label>
      <p className="muted small">
        The repository&apos;s own CLAUDE.md / AGENTS.md and skills always come first; these
        instructions describe the role on top.
      </p>
      <label>
        Skills (one per line)
        <textarea rows={3} value={skills} onChange={(e) => setSkills(e.target.value)} />
      </label>
      {runtime === "claude" && (
        <fieldset>
          <legend>Plugins</legend>
          {pluginChoices.length === 0 && <p className="muted small">No plugins provided.</p>}
          {pluginChoices.map((n) => (
            <label key={n} className="option">
              <input
                type="checkbox"
                checked={pluginNames.includes(n)}
                onChange={() => setPluginNames(toggle(pluginNames, n))}
              />
              {n}
              {!usable.includes(n) && " (not available)"}
            </label>
          ))}
        </fieldset>
      )}
      <fieldset>
        <legend>Preferred accounts</legend>
        {accountChoices.length === 0 && <p className="muted small">No {runtime} accounts.</p>}
        {accountChoices.map((a) => (
          <label key={a.alias} className="option">
            <input
              type="checkbox"
              checked={aliases.includes(a.alias)}
              onChange={() => setAliases(toggle(aliases, a.alias))}
            />
            {a.alias}
          </label>
        ))}
      </fieldset>
      <div className="actions">
        <button type="submit" className="primary" disabled={save.isPending || name.trim() === ""}>
          Save persona
        </button>
        <button type="button" onClick={onDone}>
          Cancel
        </button>
      </div>
      {save.error && <p role="alert">{save.error.message}</p>}
    </form>
  );
}
```
The `(not available)` suffix is inside the label, so the test's `getByLabelText(/ghost/)` regex matches it.

- [ ] **Step 5: `pages/Personas.tsx` and the route**

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, usePersonas } from "../api/queries";
import type { Persona } from "../api/types";
import { PersonaForm } from "../components/PersonaForm";

/** Create, edit and archive personas. Editing affects future runs only. */
export function Personas() {
  const client = useQueryClient();
  const [showArchived, setShowArchived] = useState(false);
  const [editing, setEditing] = useState<Persona | "new" | null>(null);
  const personas = usePersonas(showArchived);
  const archive = useMutation({
    mutationFn: ({ id, archived }: { id: string; archived: boolean }) =>
      unwrap(
        api.PATCH("/api/personas/{persona_id}", {
          params: { path: { persona_id: id } },
          body: { archived },
        }),
      ),
    onSuccess: () => void client.invalidateQueries({ queryKey: keys.personasAll }),
  });

  return (
    <section aria-labelledby="personas-heading">
      <h2 id="personas-heading">Personas</h2>
      <p className="muted small">
        A persona is a role (plan, build, review) with its own runtime, model and instructions.
        Edits apply to runs that start afterwards.
      </p>
      <div className="actions">
        <button type="button" className="primary" onClick={() => setEditing("new")}>
          New persona
        </button>
        <label className="option">
          <input
            type="checkbox"
            checked={showArchived}
            onChange={(e) => setShowArchived(e.target.checked)}
          />
          Show archived
        </label>
      </div>
      {personas.isError && <p role="alert">{personas.error.message}</p>}
      {archive.error && <p role="alert">{archive.error.message}</p>}
      {personas.data &&
        (personas.data.length === 0 ? (
          <p className="muted">No personas.</p>
        ) : (
          <table aria-labelledby="personas-heading">
            <thead>
              <tr>
                <th>Name</th>
                <th>Role</th>
                <th>Runtime</th>
                <th>Model</th>
                <th>Effort</th>
                <th>Capability</th>
                <th>Status</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {personas.data.map((p) => (
                <tr key={p.id}>
                  <td>
                    {p.name} {p.preset && <span className="badge">preset</span>}
                  </td>
                  <td>{p.role}</td>
                  <td>{p.runtime}</td>
                  <td>{p.model ?? "runtime default"}</td>
                  <td>{p.effort ?? "default"}</td>
                  <td>{p.capability}</td>
                  <td>
                    {p.archived
                      ? "archived"
                      : p.available
                        ? "available"
                        : (p.unavailable_reason ?? "unavailable")}
                    {p.warnings.map((w) => (
                      <div key={w} className="muted small">
                        {w}
                      </div>
                    ))}
                  </td>
                  <td>
                    <button
                      type="button"
                      aria-label={`Edit ${p.name}`}
                      onClick={() => setEditing(p)}
                    >
                      Edit
                    </button>{" "}
                    <button
                      type="button"
                      aria-label={`${p.archived ? "Restore" : "Archive"} ${p.name}`}
                      disabled={archive.isPending}
                      onClick={() => archive.mutate({ id: p.id, archived: !p.archived })}
                    >
                      {p.archived ? "Restore" : "Archive"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ))}
      {editing !== null && (
        <PersonaForm
          key={editing === "new" ? "new" : editing.id}
          persona={editing === "new" ? null : editing}
          onDone={() => setEditing(null)}
        />
      )}
    </section>
  );
}
```
`App.tsx`: `import { Personas } from "./pages/Personas";`, `<NavLink to="/personas">Personas</NavLink>` between "New task" and "Settings", and `<Route path="/personas" element={<Personas />} />`. If any existing test asserts the exact nav link list (`App`/`Overview` tests), add "Personas" there.

Note for the executor: the "available" test cell contains the text "no account configured for runtime 'codex'" as the cell's only text node plus nothing else, so `getByText` matches it; the Planner row's `"read_only"` text is also the form's option text only while the form is open (it is closed in that test).

- [ ] **Step 6: Run and commit**

Run: `cd switchboard/web-ui && npx vitest run src/pages/Personas.test.tsx && npm test && npm run build`
Expected: PASS; `tsc --noEmit` clean (fix the casts above if `openapi-typescript` emitted `role` as a different union).

```bash
git add switchboard/web-ui/src/api/types.ts switchboard/web-ui/src/api/queries.ts \
  switchboard/web-ui/src/test/fixtures.ts switchboard/web-ui/src/components/PersonaForm.tsx \
  switchboard/web-ui/src/pages/Personas.tsx switchboard/web-ui/src/pages/Personas.test.tsx \
  switchboard/web-ui/src/App.tsx
git commit -m "feat(switchboard): dashboard Personas page"
```

### Task 10: Dashboard: mode and persona on New task, effective setup on run detail

**Files:**
- Create: `switchboard/web-ui/src/lib/modes.ts`
- Create: `switchboard/web-ui/src/components/EffectiveSetup.tsx`
- Modify: `switchboard/web-ui/src/pages/NewTask.tsx`, `switchboard/web-ui/src/pages/RunDetail.tsx`
- Modify: `switchboard/web-ui/src/test/fixtures.ts` (`personaSnapshot()`, `setupOut()`)
- Modify: `switchboard/web-ui/src/pages/NewTask.test.tsx` (existing body assertions change; new cases)
- Test: `switchboard/web-ui/src/components/EffectiveSetup.test.tsx`, `switchboard/web-ui/src/pages/RunDetail.test.tsx` (one new case)

**Interfaces:**
- Consumes (Tasks 7, 9): `usePersonas`, `useRepos` (now with `roles`, `allow_mcp`), `Persona`, `PersonaSnapshot`, `Setup`, `RunDetail` (now with `persona`, `setup`), `POST /api/tasks` body with `mode`, `persona_id`.
- Produces: `lib/modes.ts`: `MODES: readonly {value, label, help}[]`, `type Mode`, `modeRole(mode: Mode): string`, `personasForMode(personas: Persona[], mode: Mode): Persona[]` (non-archived; role equals the mode's role, or `qa` for `code`/`deliver`, exactly the server's `compatible`). `EffectiveSetup({ persona, setup })` where `persona: PersonaSnapshot`, `setup: Setup | null`.

**Behaviour.**
- New task: a Mode select (default Code, with one line of help per mode; plan/review modes say they cannot change source) and a Persona select ("Default for this mode" plus the compatible, non-archived personas, unavailable ones disabled with the reason as their label suffix). Changing the mode drops a persona choice that no longer fits. The body no longer sends `runtime`: the server derives it from the persona (a contradiction is impossible from this form). `persona_id` is sent only when the operator picked one. Under the persona select the page shows the repo-native hint from `GET /api/repos` (`roles`): "This repository maps the plan role to its own skill `platform-spec`; it is used instead of the persona's default skills." When a read-only mode has no persona at all the page says so and the submit buttons stay disabled.
- Run detail gets a "Setup" section (below Steer, above Files changed): persona name, role, capability, runtime, model and effort; the repo skill mapped to the role and whether the runtime can see it; skills the persona contributes; plugins loaded and plugins dropped with the reason; the MCP policy and which repo servers were disabled; what the repo ships (CLAUDE.md, AGENTS.md, skills per directory, agents, hooks with a "binary missing" flag, MCP servers); warnings; and the exact instructions sent, inside a `<details>`. A run from before M3b has no recorded setup and says so. Instructions and every repo string are rendered as text (never HTML).

Failure modes first: a stale persona selection surviving a mode change (server 422 "role"); sending `runtime: "claude"` together with a Codex persona; a read-only mode whose personas were all archived (silent 422); a repo with no `roles` key in an older mock (`undefined` access); a hook command containing markup; a run with `setup: null`; a plugin dropped for a reason that is never shown; the mapped skill that Codex cannot see shown as if used.

- [ ] **Step 1: Write the failing tests**

```tsx
// switchboard/web-ui/src/components/EffectiveSetup.test.tsx
import { render, screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { personaSnapshot, setupOut } from "../test/fixtures";
import { EffectiveSetup } from "./EffectiveSetup";

test("shows persona, repo skill, plugins, mcp policy, repo contents and the instructions", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot({ name: "Planner", role: "plan", capability: "read_only" })}
      setup={setupOut({
        mapped_skill: "platform-spec",
        mapped_skill_found: true,
        plugins: [],
        plugins_dropped: [{ name: "superpowers", reason: "disabled by the repo (enabledPlugins)" }],
        disable_mcp: ["linear"],
        warnings: ["hook binary not found: /Users/x/.local/bin/graphify (PreToolUse)"],
        instructions: "Persona text.\n\n<b>not html</b>",
        repo: {
          claude_md: true, agents_md: false, claude_skills: ["platform-spec"], agents_skills: [],
          claude_agents: [], mcp_claude: ["linear"], mcp_codex: [], enabled_plugins: {}, problems: [],
          hooks: [{ source: ".claude/settings.json", event: "PreToolUse", matcher: "Bash",
            command: "/Users/x/.local/bin/graphify hook-guard", binary: "/Users/x/.local/bin/graphify",
            exists: false }],
        },
      })}
    />,
  );
  expect(screen.getByText(/Planner/)).toBeInTheDocument();
  expect(screen.getByText("read_only", { exact: false })).toBeInTheDocument();
  expect(screen.getByText("platform-spec", { selector: "code" })).toBeInTheDocument();
  expect(screen.getByText(/disabled by the repo \(enabledPlugins\)/)).toBeInTheDocument();
  expect(screen.getByText(/Repo MCP servers are off/)).toHaveTextContent("linear");
  expect(screen.getByText("CLAUDE.md", { exact: false })).toBeInTheDocument();
  const warnings = screen.getByRole("list", { name: "Setup warnings" });
  expect(within(warnings).getByText(/hook binary not found/)).toBeInTheDocument();
  expect(screen.getByText(/binary missing/)).toBeInTheDocument();
  const pre = screen.getByText(/Persona text\./, { selector: "pre" });
  expect(pre.textContent).toContain("<b>not html</b>");
  expect(pre.querySelector("b")).toBeNull();
});

test("a mapped skill the runtime cannot see is not presented as used", () => {
  render(<EffectiveSetup persona={personaSnapshot()} setup={setupOut({ mapped_skill: "platform-implement", mapped_skill_found: false })} />);
  expect(screen.getByText(/not available to this runtime/)).toBeInTheDocument();
});

test("a run from before personas says so", () => {
  render(<EffectiveSetup persona={personaSnapshot({ name: "(no persona)" })} setup={null} />);
  expect(screen.getByText(/before setup was recorded/)).toBeInTheDocument();
});
```

Add to `NewTask.test.tsx` (and change the first test's expected body to `{ title: "Add a changelog", repo: "app", body: "Keep a Changelog", mode: "code", start: false, queue: true }`, with an extra `"GET /api/personas": () => json([])` route in `mockApi` of every test in the file since the page now loads personas):

```tsx
import { persona } from "../test/fixtures";

const PERSONAS = [
  persona({ id: "p_plan", name: "Planner", role: "plan" }),
  persona({ id: "p_build", name: "Builder", role: "build", capability: "build" }),
  persona({ id: "p_rev", name: "Reviewer", role: "review", runtime: "codex", available: false,
    unavailable_reason: "no account configured for runtime 'codex'" }),
];
const REPOS = [{ alias: "app", default_branch: "main", roles: { plan: "platform-spec" }, allow_mcp: false }];

function setup(extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/repos": () => json(REPOS),
    "GET /api/personas": () => json(PERSONAS),
    "POST /api/tasks": () => json(task({ id: "t_new" }), 201),
    ...extra,
  });
}
const open = () => renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });

test("mode filters the persona choices and plan sends mode and persona_id, never runtime", async () => {
  const calls = setup();
  open();
  await screen.findByRole("option", { name: "app (main)" });
  expect(screen.getByRole("option", { name: "Builder (claude)" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "Planner (claude)" })).not.toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "plan");
  expect(screen.queryByRole("option", { name: "Builder (claude)" })).not.toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_plan");
  await userEvent.type(screen.getByLabelText("Title"), "Plan the export");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const body = calls.find((c) => c.method === "POST")?.body as Record<string, unknown>;
  expect(body).toMatchObject({ mode: "plan", persona_id: "p_plan", start: false, queue: false });
  expect("runtime" in body).toBe(false);
});

test("changing the mode drops a persona that no longer fits", async () => {
  const calls = setup();
  open();
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_build");
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "plan");
  expect(screen.getByLabelText("Persona")).toHaveValue("");
  await userEvent.type(screen.getByLabelText("Title"), "T");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect("persona_id" in (calls.find((c) => c.method === "POST")?.body as object)).toBe(false);
});

test("unavailable personas are disabled with the reason; the repo skill hint is shown", async () => {
  setup();
  open();
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "review");
  const option = screen.getByRole("option", { name: /Reviewer \(codex\)/ });
  expect(option).toBeDisabled();
  expect(option).toHaveTextContent("unavailable");
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "plan");
  expect(await screen.findByText(/maps the plan role to its own skill/)).toHaveTextContent("platform-spec");
});

test("a read-only mode with no persona cannot be submitted", async () => {
  setup({ "GET /api/personas": () => json([persona({ id: "p_build", name: "Builder", role: "build", capability: "build" })]) });
  open();
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "plan");
  await userEvent.type(screen.getByLabelText("Title"), "T");
  expect(screen.getByText(/No persona for this mode/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
});

test("an older repos payload without roles does not break the page", async () => {
  setup({ "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]) });
  open();
  expect(await screen.findByRole("option", { name: "app (main)" })).toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "plan");
});
```
and one case in `RunDetail.test.tsx` (reuse that file's `mockApi` setup for a single run; add `persona: personaSnapshot()` and `setup: setupOut({ instructions: "Persona text." })` to the `GET /api/runs/r_1` response body, then assert `expect(await screen.findByRole("heading", { name: "Setup" })).toBeInTheDocument()` and `expect(screen.getByText("Persona text.", { selector: "pre" })).toBeInTheDocument()`; a second case with `setup: null` expects "before setup was recorded"). Fixtures in `test/fixtures.ts`:

```ts
export function personaSnapshot(overrides: Partial<PersonaSnapshot> = {}): PersonaSnapshot {
  return { persona_id: "p_1", name: "Planner", role: "plan", runtime: "claude", model: null,
    effort: "high", instructions: "", skills: [], plugins: [], capability: "read_only",
    preferred_accounts: [], mode: "plan", ...overrides };
}
export function setupOut(overrides: Partial<Setup> = {}): Setup {
  return { role: "plan", runtime: "claude", mapped_skill: null, mapped_skill_found: false,
    listed_skills: [], plugins: [], plugins_dropped: [], allow_mcp: false, disable_mcp: [],
    warnings: [], instructions: "",
    repo: { claude_md: false, agents_md: false, claude_skills: [], agents_skills: [],
      claude_agents: [], hooks: [], mcp_claude: [], mcp_codex: [], enabled_plugins: {}, problems: [] },
    ...overrides };
}
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard/web-ui && npx vitest run src/components/EffectiveSetup.test.tsx src/pages/NewTask.test.tsx`
Expected: FAIL (missing module `./EffectiveSetup`, `Mode` label not found).

- [ ] **Step 3: `lib/modes.ts`**

```ts
import type { Persona } from "../api/types";

export const MODES = [
  { value: "code", label: "Code", help: "A builder implements it in its own worktree and commits." },
  { value: "plan", label: "Plan", help: "A planner writes a plan. It cannot change source; notes go under .switchboard/." },
  { value: "review", label: "Review", help: "A reviewer reads the branch and writes findings. It cannot change source." },
  { value: "review_stack", label: "Review stack", help: "Reviews dependent branches as one change. It cannot change source." },
  { value: "deliver", label: "Deliver", help: "Plan, build and review in one flow (the flow arrives later; today it builds)." },
] as const;

export type Mode = (typeof MODES)[number]["value"];

const MODE_ROLE: Record<Mode, string> = {
  code: "build",
  plan: "plan",
  review: "review",
  review_stack: "review_stack",
  deliver: "build",
};

export const modeRole = (mode: Mode): string => MODE_ROLE[mode];

/** Mirrors the server's `compatible`: the mode's role, or qa for code/deliver. */
export function personasForMode(personas: Persona[], mode: Mode): Persona[] {
  return personas.filter(
    (p) =>
      !p.archived &&
      (p.role === MODE_ROLE[mode] || (p.role === "qa" && (mode === "code" || mode === "deliver"))),
  );
}
```

- [ ] **Step 4: `NewTask.tsx`**

Add imports `usePersonas` and `{ MODES, type Mode, modeRole, personasForMode } from "../lib/modes"`. State and derived values:

```tsx
  const personas = usePersonas(false);
  const [mode, setMode] = useState<Mode>("code");
  const [personaId, setPersonaId] = useState("");
  const choices = personasForMode(personas.data ?? [], mode);
  const chosen = choices.find((p) => p.id === personaId);
  const repoAlias = repo || repos.data?.[0]?.alias || "";
  const role = chosen?.role ?? modeRole(mode);
  const mappedSkill = repos.data?.find((r) => r.alias === repoAlias)?.roles?.[role];
  const readOnlyMode = mode === "plan" || mode === "review" || mode === "review_stack";
  const noPersona = readOnlyMode && personas.data !== undefined && choices.length === 0;
```
The mutation body becomes:

```tsx
          body: {
            title: title.trim(),
            repo: repoAlias,
            body,
            mode,
            ...(chosen ? { persona_id: chosen.id } : {}),
            start: then === "start",
            queue: then === "queue",
          },
```
`ready` gains `&& !noPersona`. Insert after the repository label and before the textarea:

```tsx
        <label>
          Mode
          <select
            value={mode}
            onChange={(event) => {
              setMode(event.target.value as Mode);
              setPersonaId("");  // a persona for another mode would be refused
            }}
          >
            {MODES.map((m) => (
              <option key={m.value} value={m.value}>
                {m.label}
              </option>
            ))}
          </select>
        </label>
        <p className="muted small">{MODES.find((m) => m.value === mode)?.help}</p>
        <label>
          Persona
          <select value={chosen ? chosen.id : ""} onChange={(event) => setPersonaId(event.target.value)}>
            <option value="">Default for this mode</option>
            {choices.map((p) => (
              <option key={p.id} value={p.id} disabled={!p.available}>
                {p.name} ({p.runtime}){p.available ? "" : ` - unavailable: ${p.unavailable_reason ?? ""}`}
              </option>
            ))}
          </select>
        </label>
        {noPersona && (
          <p className="muted" role="status">
            No persona for this mode. Create or restore one on the Personas page.
          </p>
        )}
        {mappedSkill && (
          <p className="muted small">
            This repository maps the {role} role to its own skill <code>{mappedSkill}</code>; it is
            used instead of the persona&apos;s default skills.
          </p>
        )}
```
(The test locates the unavailable option by `/Reviewer \(codex\)/` and `toHaveTextContent("unavailable")`.) Existing tests that load `GET /api/repos` and click "Add to queue" keep working: personas default to an empty list when `GET /api/personas` 404s in old mocks, so add the `"GET /api/personas": () => json([])` route to each existing `mockApi` as stated above rather than weakening the page.

- [ ] **Step 5: `components/EffectiveSetup.tsx` and RunDetail**

```tsx
import type { PersonaSnapshot, Setup } from "../api/types";

function yes(flag: boolean): string {
  return flag ? "yes" : "no";
}

/** What this run was told and what it found in the repo. Plain text only. */
export function EffectiveSetup({ persona, setup }: { persona: PersonaSnapshot; setup: Setup | null }) {
  return (
    <section aria-labelledby="setup-heading">
      <h2 id="setup-heading">Setup</h2>
      <p className="muted small">
        Persona <strong>{persona.name}</strong> · {persona.role} · {persona.capability} ·{" "}
        {persona.runtime} · {persona.model ?? "default model"} · effort {persona.effort ?? "default"}
      </p>
      {setup === null ? (
        <p className="muted">Started before setup was recorded.</p>
      ) : (
        <>
          <p className="small">
            {setup.mapped_skill ? (
              <>
                Repo skill for this role: <code>{setup.mapped_skill}</code>{" "}
                {setup.mapped_skill_found ? "(used)" : "(not available to this runtime)"}
              </>
            ) : (
              "No repo skill is mapped to this role."
            )}
          </p>
          {setup.listed_skills.length > 0 && (
            <p className="small">Persona skills: {setup.listed_skills.join(", ")}</p>
          )}
          <p className="small">
            Plugins loaded: {setup.plugins.length ? setup.plugins.join(", ") : "none"}
          </p>
          {setup.plugins_dropped.length > 0 && (
            <ul aria-label="Plugins not loaded" className="small">
              {setup.plugins_dropped.map((d) => (
                <li key={d.name}>
                  {d.name}: {d.reason}
                </li>
              ))}
            </ul>
          )}
          <p className="small">
            {setup.allow_mcp
              ? "Repo MCP servers are allowed for this repository."
              : `Repo MCP servers are off${
                  setup.disable_mcp.length ? ` (disabled: ${setup.disable_mcp.join(", ")})` : ""
                }.`}
          </p>
          {setup.warnings.length > 0 && (
            <ul aria-label="Setup warnings" className="small">
              {setup.warnings.map((w) => (
                <li key={w}>{w}</li>
              ))}
            </ul>
          )}
          <details>
            <summary>What the repository ships</summary>
            <ul className="small">
              <li>CLAUDE.md: {yes(setup.repo.claude_md)}</li>
              <li>AGENTS.md: {yes(setup.repo.agents_md)}</li>
              <li>Skills (.claude/skills): {setup.repo.claude_skills.join(", ") || "none"}</li>
              <li>Skills (.agents/skills): {setup.repo.agents_skills.join(", ") || "none"}</li>
              <li>Agents: {setup.repo.claude_agents.join(", ") || "none"}</li>
              <li>MCP servers (.mcp.json): {setup.repo.mcp_claude.join(", ") || "none"}</li>
              <li>MCP servers (.codex): {setup.repo.mcp_codex.join(", ") || "none"}</li>
              {setup.repo.hooks.map((h) => (
                <li key={`${h.source}:${h.event}:${h.command}`}>
                  Hook {h.event}: <code>{h.command}</code>
                  {h.exists === false && " (binary missing)"}
                </li>
              ))}
            </ul>
          </details>
          <details>
            <summary>Instructions sent</summary>
            <pre>{setup.instructions}</pre>
          </details>
        </>
      )}
    </section>
  );
}
```
In `RunDetail.tsx` import the component and render, between the `{sent && ...}` paragraph and `<h2>Files changed</h2>`: `{r.persona && <EffectiveSetup persona={r.persona} setup={r.setup ?? null} />}` (the guard keeps every older test fixture that omits `persona` rendering as before).

- [ ] **Step 6: Run and commit**

Run: `cd switchboard/web-ui && npm test && npm run build`
Expected: PASS, `tsc --noEmit` clean. (If a test asserts the nav or the `Worker` line text exactly, it is unchanged: the persona appears only in the Setup section.)

```bash
git add switchboard/web-ui/src/lib/modes.ts switchboard/web-ui/src/components/EffectiveSetup.tsx \
  switchboard/web-ui/src/components/EffectiveSetup.test.tsx switchboard/web-ui/src/pages/NewTask.tsx \
  switchboard/web-ui/src/pages/NewTask.test.tsx switchboard/web-ui/src/pages/RunDetail.tsx \
  switchboard/web-ui/src/pages/RunDetail.test.tsx switchboard/web-ui/src/test/fixtures.ts
git commit -m "feat(switchboard): mode and persona on New task, effective setup on run detail"
```

### Task 11: M3b E2E flow and artifact

**Files:**
- Create: `switchboard/tests/e2e/test_m3b_flow.py`
- Create: `switchboard/tests/e2e/artifacts/m3b_flow.e2e.json` (generated by the first run, then reviewed)

**Interfaces:**
- Consumes: everything above plus M3a test support: `FakeCodex(tmp_path, script)` (`.command`, `.env`, `.records()`, `.received(method)`) from `tests/fakes/fake_codex.py` and `CodexRuntime(cli, env_for)`; `Transcript`, `git` from `tests/e2e/test_m1_flow.py`; `FakeClient` from `tests/test_claude_runtime.py`; `make_plugin` from `tests/test_plugins.py`.
- Produces: `tests/e2e/artifacts/m3b_flow.e2e.json`, the ordered transcript. Rewrite after an intended change with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

**What is real and what is fake.** The real `build()` app runs inside `TestClient`; Core, `RunManager`, persona code, repo-setup detection, the API and the orchestrator tools are production code, and so are `ClaudeRuntime` (with the Claude SDK client replaced by `FakeClient`, the external boundary) and `CodexRuntime` (talking to the scripted fake app-server subprocess, the other boundary). The "agent" is the test: it calls the options' `can_use_tool` and `PreToolUse` hook exactly as the CLI would, and answers the fake app-server's approval requests through scripts. The repo is a platform-shaped git repository (committed `CLAUDE.md`, `AGENTS.md`, `.claude/settings.json` with `enabledPlugins` superpowers false and a hook calling a missing `/Users/someone/.local/bin/graphify`, `.claude/skills`, an `.agents/skills` symlink, `.mcp.json`, `.codex/config.toml` with an MCP server).

**Scenario (each numbered step is a transcript entry, with inline assertions on the facts that matter so the artifact is not the only check).**
1. Startup seeds the four presets; `GET /api/personas` shows them, Reviewer available because a Codex runtime is registered.
2. Persona CRUD over HTTP: create "Fast Builder"; refuse `skills: ["all"]` (422) and a case-clashing name (409); PATCH Planner.
3. Plan task (`mode: plan`): Planner starts on Claude; the SDK options carry the persona text and the repo-first and read-only paragraphs, the repo's `platform-spec` mapping, NO superpowers plugin (disabled by the repo), `strict_mcp_config`, `skills` unset, `setting_sources == ["project"]`; run detail shows the snapshot and the effective setup with the missing hook binary as a warning.
4. Read-only enforcement through the real `ClaudeRuntime`: `Write src/x.py` and `Edit .switchboard/../src/a.py` denied, `Write .switchboard/plan.md`, `git status`, `Skill platform-spec` allowed; the `PreToolUse` hook returns `deny`/`ask` for `Write src/x.py` and `sed -i`; `sed -i` reaches the operator as a permission question which is answered "deny" over the API; the artifact file appears and `git status --porcelain` in the worktree stays clean (`.switchboard/` is excluded).
5. Edit Planner's instructions, then restart the daemon (new `build()` on the same database): recovery resumes the plan run with the OLD instructions (snapshot), a new plan task uses the EDITED ones.
6. Review task (`mode: review`): Reviewer starts on Codex; thread sandbox `read-only`, turn `readOnly`, `developerInstructions` carries the persona text and the mapped repo skill, repo MCP servers disabled in the thread config, an untrusted project reported as a run message; a `fileChange` approval for `src/a.py` is declined without a question and one for `.switchboard/review.md` is accepted.
7. Archive Builder: a draft task that explicitly named Builder still starts; a new task naming Builder is refused (422); a new `code` task without a persona resolves to "Fast Builder".
8. Orchestrator tool `create_task` with `mode: plan, persona: "planner"` works and `persona: "Wizard"` is an error that lists the names.
9. `GET /api/repos/app/setup` reports skills per directory, the hook with a missing binary, MCP servers and the role mapping.

- [ ] **Step 1: Write the test**

```python
# switchboard/tests/e2e/test_m3b_flow.py
"""End-to-end M3b flow: personas, modes, role capabilities and repo-native setup.

Failure modes this flow exposes:
1. a persona edit changes a run that already started, or a restart makes the
   resumed run use the edited text;
2. a read-only role writes outside .switchboard/ through Edit/Write, a Bash
   command or a Codex file-change approval, or a repo permission rule lets it;
3. the repo's disabled plugin is loaded anyway, or the repo's own role skill
   is not the one the run is told to use;
4. a repo hook with a missing binary stops the run from starting;
5. an archived persona can still be picked for a new task, or breaks a task
   that already named it;
6. the effective setup shown to the operator differs from what the runtime got.
"""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from claude_agent_sdk import SystemMessage, ToolPermissionContext
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import AccountConfig, Config
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from tests.e2e.test_m1_flow import Transcript, git
from tests.fakes.fake_codex import FakeCodex
from tests.test_claude_runtime import FakeClient
from tests.test_plugins import make_plugin
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m3b_flow.e2e.json"
H = {"Tailscale-User-Login": "me@example.com"}
CTX = ToolPermissionContext(tool_use_id="t")
COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t")


def platform_repo(path: Path) -> None:
    make_repo(path)

    def write(rel: str, text: str) -> None:
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    write("CLAUDE.md", "Platform rules.\n")
    write("AGENTS.md", "See CLAUDE.md.\n")
    write(".claude/settings.json", json.dumps({
        "enabledPlugins": {"superpowers@claude-plugins-official": False},
        "hooks": {"PreToolUse": [{"matcher": "Bash|Grep", "hooks": [{
            "type": "command", "command": "/Users/someone/.local/bin/graphify hook-guard search"}]}]},
    }))
    for name in ("platform-spec", "platform-review"):
        write(f".claude/skills/{name}/SKILL.md", f"---\nname: {name}\ndescription: x\n---\n")
    (path / ".agents" / "skills").mkdir(parents=True)
    (path / ".agents" / "skills" / "platform-review").symlink_to("../../.claude/skills/platform-review")
    write(".mcp.json", json.dumps({"mcpServers": {"linear": {"type": "http", "url": "https://x"}}}))
    write(".codex/config.toml", '[mcp_servers.linear]\nurl = "https://x"\n')
    write("src/a.py", "x = 1\n")
    git("add", "-A", cwd=path)
    git(*COMMIT, "commit", "-m", "platform setup", cwd=path)


def options_facts(o: Any) -> dict[str, Any]:
    return {
        "system_prompt": o.system_prompt["append"] if o.system_prompt else None,
        "effort": o.effort,
        "plugins": [p["path"] for p in o.plugins],
        "strict_mcp_config": o.strict_mcp_config,
        "skills_option": o.skills,
        "setting_sources": o.setting_sources,
        "capability_hook": bool(o.hooks),
        "resume": o.resume,
    }


def wait_for(predicate, what: str, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def decision(client: TestClient, opts: Any, tool: str, tool_input: dict) -> str:
    result = client.portal.call(opts.can_use_tool, tool, tool_input, CTX)
    return "allow" if type(result).__name__ == "PermissionResultAllow" else f"deny: {result.message}"


def hook(client: TestClient, opts: Any, tool: str, tool_input: dict) -> str:
    [matcher] = opts.hooks["PreToolUse"]
    out = client.portal.call(matcher.hooks[0], {"tool_name": tool, "tool_input": tool_input,
                                                "hook_event_name": "PreToolUse"}, "tu", {"signal": None})
    return out.get("hookSpecificOutput", {}).get("permissionDecision", "continue")


def review_script() -> dict[str, Any]:
    def change(item_id: str, path: str, kind: str) -> dict[str, Any]:
        return {"notify": "item/started", "params": {"item": {
            "id": item_id, "type": "fileChange", "changes": [{"path": path, "kind": {"type": kind}, "diff": ""}]}}}

    def approve(item_id: str, name: str) -> dict[str, Any]:
        return {"request": "item/fileChange/requestApproval", "name": name, "params": {
            "itemId": item_id, "threadId": "$thread", "turnId": "$turn", "startedAtMs": 1}}

    untrusted = ("/repo is marked as untrusted in the effective configuration. To load "
                 "project-local config, update its trust setting.")
    return {
        "config_read": {"config": {}, "origins": {}, "layers": [
            {"name": {"type": "project", "dotCodexFolder": "/repo/.codex"}, "version": "v",
             "config": {}, "disabledReason": untrusted}]},
        "turns": [[
            change("i_src", "src/a.py", "update"), approve("i_src", "fc_src"),
            change("i_note", ".switchboard/review.md", "add"), approve("i_note", "fc_note"),
            {"notify": "item/completed", "params": {"item": {"id": "i_msg", "type": "agentMessage",
                                                              "text": "Review written"}}},
            {"complete": {"status": "completed"}},
        ]],
    }


def test_m3b_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    repo = tmp_path / "repo"
    platform_repo(repo)
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    config.settings.plugin_dir = plugins
    config.repos[0].roles = {"plan": "platform-spec", "review": "platform-review"}
    config.accounts.append(AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx"))
    config.settings.max_concurrent_runs = 8  # every step below keeps its runs open
    for account in config.accounts:
        account.max_runs = 4
    codex = FakeCodex(tmp_path, review_script())
    tr = Transcript(tmp_path)
    FakeClient.instances.clear()

    def runtimes() -> dict[str, Any]:
        return {
            "claude": ClaudeRuntime(client_factory=FakeClient),
            "codex": CodexRuntime(codex.command, lambda d: {**codex.env, "CODEX_HOME": str(d)}),
        }

    def post_task(client: TestClient, **kw: Any):
        return client.post("/api/tasks", headers=H, json={"title": "T", "repo": "app", **kw})

    def run_id(client: TestClient, task_id: str) -> str:
        return client.get(f"/api/tasks/{task_id}", headers=H).json()["runs"][0]["id"]

    def names(client: TestClient) -> list[str]:
        return [p["name"] for p in client.get("/api/personas", headers=H).json()]

    # ---------------- first daemon ----------------
    app, manager = build(config, runtimes=runtimes())
    core = manager.core
    with TestClient(app) as client:
        # 1. presets
        listed = client.get("/api/personas", headers=H).json()
        tr.add("1 presets are seeded", personas=[
            {k: p[k] for k in ("name", "role", "runtime", "capability", "available")} for p in listed])
        assert [p["name"] for p in listed] == ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
        assert all(p["available"] for p in listed)

        # 2. CRUD
        fast = {"name": "Fast Builder", "role": "build", "runtime": "claude", "capability": "build",
                "instructions": "You are the Fast Builder.", "effort": "low"}
        created = client.post("/api/personas", headers=H, json=fast)
        hostile = client.post("/api/personas", headers=H, json={**fast, "name": "X", "skills": ["all"]})
        clash = client.post("/api/personas", headers=H, json={**fast, "name": "fast builder"})
        planner_id = next(p["id"] for p in listed if p["name"] == "Planner")
        patched = client.patch(f"/api/personas/{planner_id}", headers=H, json={"effort": "xhigh"})
        tr.add("2 persona CRUD", created=created.status_code, hostile=hostile.status_code,
               clash=clash.status_code, patched_effort=patched.json()["effort"], names=names(client))
        assert (created.status_code, hostile.status_code, clash.status_code) == (201, 422, 409)

        # 3. plan task
        r = post_task(client, title="Plan the export", mode="plan", start=True)
        plan_task = r.json()
        rid = run_id(client, plan_task["id"])
        tr.alias(plan_task["id"], "t_plan")
        tr.alias(rid, "r_plan")
        facts = options_facts(FakeClient.instances[0].options)
        detail = client.get(f"/api/runs/{rid}", headers=H).json()
        tr.add("3 plan task starts as Planner with the repo's own skill", status=r.status_code,
               task={k: plan_task[k] for k in ("mode", "default_runtime")}, role=detail["role"],
               options=facts, persona=detail["persona"]["name"],
               setup={k: detail["setup"][k] for k in (
                   "mapped_skill", "mapped_skill_found", "plugins", "plugins_dropped", "allow_mcp", "warnings")})
        assert "platform-spec" in facts["system_prompt"] and "superpowers" not in facts["system_prompt"]
        assert facts["plugins"] == [] and facts["strict_mcp_config"] is True
        assert facts["skills_option"] is None and facts["setting_sources"] == ["project"]
        assert any("graphify" in w for w in detail["setup"]["warnings"])
        assert detail["status"] == "running"  # the dead hook binary did not stop the start

        # 4. read-only enforcement
        opts = FakeClient.instances[0].options
        probes = [("Write", {"file_path": "src/x.py"}), ("Edit", {"file_path": ".switchboard/../src/a.py"}),
                  ("Write", {"file_path": ".switchboard/plan.md"}), ("Bash", {"command": "git status"}),
                  ("Skill", {"skill": "platform-spec"}), ("Read", {"file_path": "src/a.py"})]
        decisions = {f"{t} {list(i.values())[0]}": decision(client, opts, t, i) for t, i in probes}
        hooks = {"Write src/x.py": hook(client, opts, "Write", {"file_path": "src/x.py"}),
                 "Bash sed -i": hook(client, opts, "Bash", {"command": "sed -i s/1/2/ src/a.py"}),
                 "Write .switchboard/plan.md": hook(client, opts, "Write", {"file_path": ".switchboard/plan.md"})}

        async def ask_bash() -> asyncio.Task:
            pending = asyncio.create_task(opts.can_use_tool("Bash", {"command": "sed -i s/1/2/ src/a.py"}, CTX))
            for _ in range(200):
                if core.pending_question_for(rid):
                    return pending
                await asyncio.sleep(0.01)
            raise AssertionError("no permission question")

        pending = client.portal.call(ask_bash)
        qid = core.pending_question_for(rid).id
        tr.alias(qid, "q_sed")
        answered = client.post(f"/api/questions/{qid}/answer", headers=H, json={"answer": {"allow": False}})

        async def finish(task: asyncio.Task) -> Any:
            return await task

        sed_result = client.portal.call(finish, pending)
        worktree = Path(client.get(f"/api/tasks/{plan_task['id']}", headers=H).json()["worktree"])
        (worktree / ".switchboard").mkdir(exist_ok=True)
        (worktree / ".switchboard" / "plan.md").write_text("# plan\n")
        tr.add("4 read-only role cannot change source", decisions=decisions, hooks=hooks,
               sed_question="permission", sed_answer_status=answered.status_code,
               sed_result=type(sed_result).__name__,
               git_status=git("status", "--porcelain", cwd=worktree))
        assert decisions["Edit .switchboard/../src/a.py"].startswith("deny")
        assert decisions["Write src/x.py"].startswith("deny")
        assert decisions["Write .switchboard/plan.md"] == "allow" and decisions["Bash git status"] == "allow"
        assert hooks == {"Write src/x.py": "deny", "Bash sed -i": "ask", "Write .switchboard/plan.md": "continue"}
        assert git("status", "--porcelain", cwd=worktree) == ""

        # 5a. persist the session id, edit Planner, then the daemon stops
        client.portal.call(FakeClient.instances[0].inbox.put,
                           SystemMessage(subtype="init", data={"session_id": "s-plan"}))
        wait_for(lambda: core.get_run(rid).session_id == "s-plan", "session id")
        edited = client.patch(f"/api/personas/{planner_id}", headers=H,
                              json={"instructions": "You are the Planner, EDITED."})
        assert edited.status_code == 200
    manager.core.conn.close()

    # ---------------- second daemon (restart) ----------------
    FakeClient.instances.clear()
    app2, manager2 = build(config, runtimes=runtimes())
    core2 = manager2.core
    with TestClient(app2) as client2:
        wait_for(lambda: FakeClient.instances, "recovery to resume the plan run")
        resumed = options_facts(FakeClient.instances[0].options)
        r2 = post_task(client2, title="Plan again", mode="plan", start=True)
        tr.alias(r2.json()["id"], "t_plan2")
        fresh = options_facts(FakeClient.instances[-1].options)
        tr.add("5 a restart resumes with the snapshot, a new run gets the edit",
               resumed_instructions_start=resumed["system_prompt"].splitlines()[0],
               resumed_resume=resumed["resume"], resumed_effort=resumed["effort"],
               fresh_instructions_start=fresh["system_prompt"].splitlines()[0],
               fresh_effort=fresh["effort"])
        assert "EDITED" not in resumed["system_prompt"] and resumed["resume"] == "s-plan"
        assert "EDITED" in fresh["system_prompt"] and fresh["effort"] == "xhigh"

        # 6. codex review
        r3 = post_task(client2, title="Review it", mode="review", start=True)
        review_task = r3.json()
        review_rid = run_id(client2, review_task["id"])
        tr.alias(review_task["id"], "t_review")
        tr.alias(review_rid, "r_review")
        wait_for(lambda: core2.get_run(review_rid).status == "idle", "the review turn")
        [thread] = codex.received("thread/start")
        [turn] = codex.received("turn/start")
        replies = {r["reply"]: r["message"]["result"]["decision"]
                   for r in codex.records() if r.get("reply") in ("fc_src", "fc_note")}
        activity = client2.get(f"/api/runs/{review_rid}/activity", headers=H).json()["events"]
        texts = [e["data"].get("text", "") for e in activity if e["kind"] == "run.message"]
        review_detail = client2.get(f"/api/runs/{review_rid}", headers=H).json()
        tr.add("6 review runs on codex, read-only", status=r3.status_code, runtime=review_detail["runtime"],
               persona=review_detail["persona"]["name"], thread_sandbox=thread["sandbox"],
               turn_sandbox=turn["sandboxPolicy"], thread_config=thread.get("config"),
               instructions_start=thread["developerInstructions"].splitlines()[0],
               repo_skill=review_detail["setup"]["mapped_skill"],
               repo_skill_visible=review_detail["setup"]["mapped_skill_found"],
               approvals=replies, questions_raised=[q.kind for q in core2.pending_questions()],
               trust_notice=[t for t in texts if "did not load" in t])
        assert replies == {"fc_src": "decline", "fc_note": "accept"}
        assert thread["sandbox"] == "read-only" and turn["sandboxPolicy"]["type"] == "readOnly"
        assert thread["config"] == {"mcp_servers": {"linear": {"enabled": False}}}
        assert any("did not load" in t for t in texts)

        # 7. archive
        builder_id = next(p["id"] for p in client2.get("/api/personas", headers=H).json() if p["name"] == "Builder")
        draft = post_task(client2, title="Named builder", persona_id=builder_id).json()
        client2.patch(f"/api/personas/{builder_id}", headers=H, json={"archived": True})
        refused = post_task(client2, title="Again", persona_id=builder_id)
        queued = client2.post(f"/api/tasks/{draft['id']}/queue", headers=H)
        defaulted = post_task(client2, title="Default builder").json()
        tr.add("7 archived personas", refused=refused.status_code, refused_detail=refused.json()["detail"],
               named_task_still_started=queued.json()["status"],
               default_after_archive=next(p["name"] for p in client2.get("/api/personas", headers=H).json()
                                          if p["id"] == defaulted["persona_id"]))
        assert refused.status_code == 422 and "archived" in refused.json()["detail"]
        assert queued.json()["status"] == "active"

        # 8. orchestrator tool
        sent: list[str] = []

        async def send(text: str) -> None:
            sent.append(text)

        tools = OrchestratorTools(manager2, send)
        ok = client2.portal.call(tools.create_task, {"title": "Orch plan", "body": "", "repo": "app",
                                                      "mode": "plan", "persona": "planner"})
        bad = client2.portal.call(tools.create_task, {"title": "Orch bad", "body": "", "repo": "app",
                                                       "persona": "Wizard"})
        tr.add("8 orchestrator create_task", ok=json.loads(ok["content"][0]["text"]) | {"task_id": "<id>"},
               bad_is_error=bad.get("is_error"), bad_text=bad["content"][0]["text"])
        assert bad["is_error"] is True and "Planner" in bad["content"][0]["text"]

        # 9. repo setup report
        report = client2.get("/api/repos/app/setup", headers=H).json()
        tr.add("9 repo setup report", roles=report["roles"], allow_mcp=report["allow_mcp"],
               claude_skills=report["setup"]["claude_skills"], agents_skills=report["setup"]["agents_skills"],
               hooks=[{k: h[k] for k in ("event", "binary", "exists")} for h in report["setup"]["hooks"]],
               mcp_claude=report["setup"]["mcp_claude"], mcp_codex=report["setup"]["mcp_codex"],
               enabled_plugins=report["setup"]["enabled_plugins"])
        assert report["setup"]["hooks"][0]["exists"] is False
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
```
Clean-ups the executor must apply while making this green (the draft above was written without the merged M3a test support in front of it): use the real `FakeCodex` import path from the merged M3a code (`tests/fakes/fake_codex.py`); if `FakeCodex` writes its script once, add `config_read` to the script JSON it serializes (it is a plain dict, no code change); if the recovery in step 5 needs the old client closed first, `await`-close the first daemon's runtimes in the `with` block before leaving it.

- [ ] **Step 2: Run to see it fail**

Run: `cd switchboard && uv run pytest tests/e2e/test_m3b_flow.py -q`
Expected: FAIL on the missing artifact (`FileNotFoundError: .../m3b_flow.e2e.json`) once the flow itself passes its inline assertions; any earlier failure is a real bug in Tasks 1-8: fix it there, not in the test.

- [ ] **Step 3: Generate and review the artifact**

Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m3b_flow.py -q`
Then read `tests/e2e/artifacts/m3b_flow.e2e.json` against the scenario list above and confirm by hand: step 3 options have the Planner text, `platform-spec` and no plugin; step 4 shows the two denies and the `ask`; step 5 shows `EDITED` only in the fresh run; step 6 shows `read-only`, `readOnly`, `decline`/`accept`; step 7 shows the named task started although Builder is archived; step 9 lists the graphify hook with `exists: false`. Nothing absolute outside `<tmp>` and no real ids may appear (the `Transcript` aliases cover task, run and question ids; add `tr.alias` calls for any id that leaks).

- [ ] **Step 4: Run twice to prove it is repeatable, then the whole suite**

Run: `cd switchboard && uv run pytest tests/e2e/test_m3b_flow.py -q && uv run pytest tests/e2e/test_m3b_flow.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: PASS every time with no artifact diff (`git status` shows `m3b_flow.e2e.json` unchanged after the second run).

- [ ] **Step 5: Commit**

```bash
git add switchboard/tests/e2e/test_m3b_flow.py switchboard/tests/e2e/artifacts/m3b_flow.e2e.json
git commit -m "test(switchboard): M3b end-to-end flow (personas, modes, capabilities, repo setup)"
```

### Task 12: Docs, doctor, CLI and execution record

**Files:**
- Modify: `switchboard/src/switchboard/core/agent_setup.py` (`describe_setup`)
- Modify: `switchboard/src/switchboard/doctor.py` (`_repo_setups`, `_plugin_dir`, `_codex_trust`, plugin readability probe)
- Modify: `switchboard/src/switchboard/cli.py` (`persona list`, `repo setup`, `codex-trust`, `task add --mode/--persona`)
- Modify: `switchboard/README.md`, `switchboard/deploy/README.md`, `switchboard/config.example/switchboard.yaml`, `switchboard/config.example/repos.yaml`
- Modify: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (as-built notes under M3), `docs/superpowers/plans/README.md` (index entry)
- Create: `docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md`
- Test: `switchboard/tests/test_doctor_personas.py`, `switchboard/tests/test_cli_personas.py`, `switchboard/tests/test_docs_m3b.py`

**Interfaces:**
- Consumes: `detect_setup`, `RepoSetup`, `codex_trust_toml`, `scan_plugins`, `persona_store`, `seed_personas`, `choose_for_new_task`, doctor's `Check`, `Runner`, `CommandResult`, `_probe_argv`, `_outcome`, `SUDO`; M3a `Settings.codex_worker_user`.
- Produces: `describe_setup(repo: RepoConfig, setup: RepoSetup) -> str` (one line, stable wording, see test); doctor checks named `repo setup <alias>`, `plugin dir`, `plugin dir readable by worker`, `codex trust <alias>/<account>`; CLI `switchboard persona list --config DIR [--all]`, `switchboard repo setup --config DIR [ALIAS]`, `switchboard codex-trust --config DIR`, `switchboard task add ... [--mode MODE] [--persona NAME]`.

**Decisions.** (1) Doctor reports what a worker will get per repo, and FAILs only for operator errors it can name: a `roles` mapping to a skill the repo does not have, an unusable plugin in `plugin_dir`, a plugin dir writable by group/other, a plugin dir the worker cannot read, a Codex account that does not trust a repo that ships `AGENTS.md`/`.codex`. A missing hook binary is a PASS with a "WARNING" in the detail (the run still starts; the operator decides). (2) The real `superpowers` plugin ships `hooks/` (a SessionStart hook; verified in the plugin cache) and is therefore rejected as-is: the deploy README gives the copy recipe that leaves `hooks/` out (the persona instructions name the skills explicitly, so the session-start hook is not needed). (3) Codex trust is a one-time operator step per account and repo (`switchboard codex-trust` prints the TOML; verified that a worktree inherits its main repository's trust). (4) No CLI writes to `plugin_dir` or a Codex account's `config.toml`: both are operator-owned.

Failure modes first: `roles` pointing at a skill name the repo lacks (typo), a plugin dir `0775`, a worker that cannot read the plugin dir, a repo with `AGENTS.md` on a Codex account without trust (silent loss of repo rules, the exact failure the run-time probe in Task 6 reports late), `persona list` on a database that never ran personas (it seeds), a repo alias that does not exist.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_doctor_personas.py
import json
import os
from pathlib import Path

from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core.agent_setup import codex_trust_toml
from switchboard.doctor import CommandResult, _codex_trust, _plugin_dir, _repo_setups
from tests.test_plugins import make_plugin


def cfg(tmp_path: Path, **repo_kw) -> Config:
    repo = tmp_path / "repo"
    (repo / ".claude" / "skills" / "spec").mkdir(parents=True)
    (repo / ".claude" / "skills" / "spec" / "SKILL.md").write_text("---\nname: spec\n---\n")
    (repo / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": "/nowhere/graphify x"}]}]}}))
    (repo / "AGENTS.md").write_text("rules")
    return Config(
        settings=Settings(db_path=tmp_path / "d.db", worktree_root=tmp_path / "w",
                          tailscale_login="me@example.com", plugin_dir=tmp_path / "plugins"),
        accounts=[AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")],
        repos=[RepoConfig(alias="app", path=repo, **repo_kw)])


def test_repo_setup_check_describes_the_repo_and_warns_about_hooks(tmp_path) -> None:
    [check] = _repo_setups(cfg(tmp_path, roles={"plan": "spec"}))
    assert check.name == "repo setup app" and check.ok
    for text in ("AGENTS.md yes", "CLAUDE.md no", "skills .claude [spec]", "WARNING",
                 "graphify", "MCP off", "plan=spec (found)"):
        assert text in check.detail, check.detail


def test_a_role_mapped_to_a_missing_skill_fails_with_a_fix(tmp_path) -> None:
    [check] = _repo_setups(cfg(tmp_path, roles={"plan": "platfrom-spec"}))
    assert not check.ok and "platfrom-spec" in check.detail and "fix:" in check.detail


def test_plugin_dir_checks(tmp_path) -> None:
    config = cfg(tmp_path)
    assert not _plugin_dir(config).ok                      # does not exist yet
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    plugins.chmod(0o755)
    assert _plugin_dir(config).ok
    plugins.chmod(0o775)
    bad = _plugin_dir(config)
    assert not bad.ok and "writable" in bad.detail
    plugins.chmod(0o755)
    (plugins / "superpowers" / "hooks").mkdir()
    broken = _plugin_dir(config)
    assert not broken.ok and "hooks/" in broken.detail and "fix:" in broken.detail
    unset = cfg(tmp_path)
    unset.settings.plugin_dir = None
    assert _plugin_dir(unset).ok


def test_codex_trust_is_read_from_the_account_config(tmp_path) -> None:
    config = cfg(tmp_path)
    runner = lambda argv: CommandResult(1, "", "no runner expected")  # noqa: E731
    [missing] = _codex_trust(config, runner)
    assert missing.name == "codex trust app/codex-a" and not missing.ok
    assert str(config.repos[0].path) in missing.detail and "fix:" in missing.detail
    (tmp_path / "cx").mkdir()
    (tmp_path / "cx" / "config.toml").write_text(codex_trust_toml(config.repos))
    [ok] = _codex_trust(config, runner)
    assert ok.ok


def test_codex_trust_in_server_mode_reads_through_the_codex_user(tmp_path) -> None:
    config = cfg(tmp_path)
    config.settings.codex_worker_user = "sbcodex"
    seen: list[list[str]] = []

    def runner(argv):
        seen.append(argv)
        return CommandResult(0, codex_trust_toml(config.repos), "")

    [check] = _codex_trust(config, runner)
    assert check.ok and "sbcodex" in seen[0] and seen[0][-1].endswith("cx/config.toml")


def test_a_repo_without_agents_md_or_codex_dir_needs_no_trust(tmp_path) -> None:
    config = cfg(tmp_path)
    (config.repos[0].path / "AGENTS.md").unlink()
    assert _codex_trust(config, lambda argv: CommandResult(1, "", "")) == []
```

```python
# switchboard/tests/test_cli_personas.py
from switchboard.cli import main
from tests.test_cli import write_config


def test_persona_list_seeds_and_lists(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["persona", "list", "--config", str(d)]) == 0
    out = capsys.readouterr().out
    for name in ("Planner", "Builder", "Reviewer", "Stack Reviewer"):
        assert name in out
    assert "read_only" in out and "archived" not in out


def test_repo_setup_prints_the_report_and_rejects_unknown_aliases(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["repo", "setup", "--config", str(d)]) == 0
    assert "app" in capsys.readouterr().out
    assert main(["repo", "setup", "nope", "--config", str(d)]) == 2


def test_codex_trust_prints_one_block_per_repo(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["codex-trust", "--config", str(d)]) == 0
    assert capsys.readouterr().out == f'[projects."{tmp_path / "repo"}"]\ntrust_level = "trusted"\n'


def test_task_add_takes_mode_and_persona(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["task", "add", "--config", str(d), "--repo", "app", "--title", "Plan",
                 "--mode", "plan", "--persona", "planner"]) == 0
    task_id = capsys.readouterr().out.strip()
    from switchboard.core.service import Core
    from switchboard.core.store import connect
    task = Core(connect(tmp_path / "sb.db")).get_task(task_id)
    assert task.mode == "plan" and task.persona_id is not None
    assert main(["task", "add", "--config", str(d), "--repo", "app", "--title", "X",
                 "--mode", "plan", "--persona", "Builder"]) == 2   # wrong role for the mode
    assert "role" in capsys.readouterr().err
```

```python
# switchboard/tests/test_docs_m3b.py
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readmes_document_what_an_operator_must_do() -> None:
    readme = (ROOT / "README.md").read_text()
    deploy = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("Personas", "mode", ".switchboard/", "roles:", "allow_mcp", "plugin_dir",
                   "enabledPlugins", "switchboard repo setup", "switchboard persona list"):
        assert needle in readme, needle
    for needle in ("plugin_dir", "hooks/", "trust_level", "switchboard codex-trust",
                   "--exclude hooks", "/srv/switchboard/plugins"):
        assert needle in deploy, needle
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_doctor_personas.py tests/test_cli_personas.py tests/test_docs_m3b.py -q`
Expected: FAIL (`ImportError: cannot import name '_repo_setups'`, unknown `persona` subcommand, README strings missing).

- [ ] **Step 3: `describe_setup` (in `core/agent_setup.py`)**

```python
def describe_setup(repo: RepoConfig, setup: RepoSetup) -> str:
    """One line for doctor and `switchboard repo setup`: what a worker will get."""
    def names(items: Sequence[str]) -> str:
        return "[" + ", ".join(items) + "]"

    parts = [
        f"CLAUDE.md {'yes' if setup.claude_md else 'no'}",
        f"AGENTS.md {'yes' if setup.agents_md else 'no'}",
        f"skills .claude {names(setup.claude_skills)}, .agents {names(setup.agents_skills)}",
        f"agents {names(setup.claude_agents)}",
        f"hooks {len(setup.hooks)}",
    ]
    missing = [h.binary for h in setup.hooks if h.exists is False]
    if missing:
        parts.append("WARNING hook binary not found: " + ", ".join(missing)
                     + " (the run still starts; install it for the worker user or edit the repo)")
    servers = sorted({*setup.mcp_claude, *setup.mcp_codex})
    parts.append(f"MCP {'on' if repo.allow_mcp else 'off'} {names(servers)}")
    off = sorted(k.split("@")[0] for k, v in (setup.enabled_plugins or {}).items() if v is False)
    if off:
        parts.append("plugins disabled by the repo: " + ", ".join(off))
    for role, skill in sorted(repo.roles.items()):
        found = skill in setup.claude_skills or skill in setup.agents_skills
        parts.append(f"{role}={skill} ({'found' if found else 'MISSING'})")
    parts += [f"problem: {p}" for p in setup.problems]
    return "; ".join(parts)
```
Test wording to match: "MCP off", "plan=spec (found)", "skills .claude [spec]".

- [ ] **Step 4: Doctor checks**

In `doctor.py` (imports: `tomllib`, `detect_setup`, `describe_setup`, `scan_plugins`, `codex_trust_toml`):

```python
def _repo_setups(config: Config) -> list[Check]:
    checks = []
    for repo in config.repos:
        setup = detect_setup(repo.path)
        missing = [f"roles maps {r} to {s!r}, which the repo does not have"
                   for r, s in sorted(repo.roles.items())
                   if s not in setup.claude_skills and s not in setup.agents_skills]
        detail = describe_setup(repo, setup)
        if missing:
            detail += "; " + "; ".join(missing) + "; fix: correct `roles:` in repos.yaml"
        checks.append(Check(f"repo setup {repo.alias}", not missing, detail))
    return checks


def _plugin_dir(config: Config) -> Check:
    d = config.settings.plugin_dir
    if d is None:
        return Check("plugin dir", True, "not set: personas cannot use plugins")
    if not d.is_dir():
        return Check("plugin dir", False, f"{d} is not a directory; fix: create it (deploy/README.md, plugins)")
    if d.stat().st_mode & 0o022:
        return Check("plugin dir", False,
                     f"{d} is writable by group or others: a worker could plant a plugin; fix: chmod go-w {d}")
    infos = scan_plugins(d)
    bad = [i for i in infos if not i.usable]
    if bad:
        why = "; ".join(f"{i.name}: {'; '.join(i.problems)}" for i in bad)
        return Check("plugin dir", False, f"{why}; fix: copy the plugin without hooks/ (deploy/README.md, plugins)")
    return Check("plugin dir", True, f"{d}: {', '.join(i.name for i in infos) or 'no plugins'}")


def _codex_trust(config: Config, runner: Runner) -> list[Check]:
    checks = []
    user = config.settings.codex_worker_user
    for repo in config.repos:
        if not ((repo.path / "AGENTS.md").is_file() or (repo.path / ".codex").is_dir()):
            continue
        for account in (a for a in config.accounts if a.provider == "codex"):
            path = account.config_dir / "config.toml"
            if user:
                result = runner([SUDO, "-n", "-u", user, "--", "/bin/cat", str(path)])
                text = result.stdout if result.returncode == 0 else ""
            else:
                text = path.read_text() if path.is_file() else ""
            try:
                trusted = tomllib.loads(text).get("projects", {}).get(str(repo.path), {}).get("trust_level")
            except tomllib.TOMLDecodeError:
                trusted = None
            fix = (f"fix: append to {path} as {user or 'the Codex user'}:\n"
                   + codex_trust_toml([repo]).rstrip())
            name = f"codex trust {repo.alias}/{account.alias}"
            if trusted == "trusted":
                checks.append(Check(name, True, f"{repo.path} is trusted"))
            else:
                checks.append(Check(name, False,
                    f"Codex would ignore {repo.alias}'s AGENTS.md and .codex/config.toml; {fix}"))
    return checks
```
In `run_checks` extend the initial list: `*_repo_setups(config), _plugin_dir(config), *_codex_trust(config, runner),` (after `_dashboard`). In the worker-user section after `_repo_permissions` add:

```python
    if s.plugin_dir is not None and s.plugin_dir.is_dir():
        outcome = _outcome(runner([SUDO, "-n", "-u", user, "--",
                                   *_probe_argv(python, "list", str(s.plugin_dir))]), user, uid)
        ok = outcome == "OPEN"
        checks.append(Check("plugin dir readable by worker", ok,
                            f"{user} can list {s.plugin_dir}" if ok else
                            f"{user} cannot read {s.plugin_dir} ({outcome}); fix: chmod a+rx the plugin dirs"))
```
(`_outcome`'s second and third parameters are the expected user and uid, as in the existing `probe`; reuse exactly.)

- [ ] **Step 5: CLI**

In `cli.py` add parsers: `persona list` (`--config`, `--all`), `repo setup` (`alias` optional positional, `--config`), `codex-trust` (`--config`), and `--mode` (choices `MODES`, default `code`) / `--persona` on `task add`. Handlers (after `config = load_config(args.config)`):

```python
    if args.command == "persona":
        core = _core(config)          # mkdir + connect, as the account branch does
        persona_seed.seed_personas(core)
        for p in persona_store.list_personas(core, include_archived=args.all):
            flag = " archived" if p.archived else ""
            print(f"{p.name}\t{p.role}\t{p.runtime}\t{p.capability}{flag}")
        return 0
    if args.command == "repo":
        aliases = [args.alias] if args.alias else [r.alias for r in config.repos]
        unknown = [a for a in aliases if a not in {r.alias for r in config.repos}]
        if unknown:
            print(f"unknown repo: {unknown[0]}", file=sys.stderr)
            return 2
        for alias in aliases:
            repo = config.repo(alias)
            print(f"{alias}: {describe_setup(repo, detect_setup(repo.path))}")
        return 0
    if args.command == "codex-trust":
        print(codex_trust_toml(config.repos), end="")
        return 0
```
and in the `task add` branch, before `core.create_task`:

```python
    seed_personas(core)
    persona_id = None
    if args.persona:
        wanted = args.persona.strip().casefold()
        match = next((p for p in persona_store.list_personas(core) if p.name.casefold() == wanted), None)
        if match is None:
            print(f"unknown persona: {args.persona}", file=sys.stderr)
            return 2
        persona_id = match.id
    try:
        persona, runtime = choose_for_new_task(core, mode=args.mode, persona_id=persona_id, runtime=None)
    except PersonaMismatch as exc:
        print(str(exc), file=sys.stderr)
        return 2
    task_row = core.create_task(args.title, args.repo, body=args.body, runtime=runtime,
                                mode=args.mode, persona_id=persona.id if persona else None,
                                queued=args.queue)
```
(the existing M1/M2 CLI test `test_task_add_then_daemon_starts_it` keeps passing: `code` mode picks Builder, runtime `claude`.)

- [ ] **Step 6: Documentation**

`switchboard/README.md`: add a "Personas, modes and repo-native setup" section covering: what a persona is and the four presets; modes (`deliver | plan | code | review | review_stack`, existing tasks are `code`) and that mode picks the role while the persona picks runtime/model/instructions; role capabilities (`read_only` writes only under `.switchboard/` in the worktree, enforced for Claude by an in-process `PreToolUse` hook plus `can_use_tool` and for Codex by the `read-only` sandbox plus file-change approvals; `.switchboard/` is excluded from git); that edits affect future runs only (per-run snapshot) and archive replaces delete; repo-first rule and the exact `repos.yaml` keys (`roles:` and `allow_mcp:`) with the platform example from the config example; `plugin_dir` and the plugin rules (no `hooks/`, no `.mcp.json`); `enabledPlugins` is honoured; hooks are not stripped and a missing binary does not block a run; MCP default off; the CLI lines `switchboard persona list`, `switchboard repo setup [ALIAS]`, `switchboard codex-trust`, `task add --mode --persona`; the dashboard Personas page and the Setup panel. `switchboard/deploy/README.md`: a "Plugins" subsection (create `/srv/switchboard/plugins` as `root:root 0755`; copy a plugin without its hooks:

```bash
sudo mkdir -p /srv/switchboard/plugins/superpowers
sudo rsync -a --exclude hooks --exclude tests --exclude docs --exclude '.git*' \
  ~/.claude/plugins/cache/claude-plugins-official/superpowers/<version>/ /srv/switchboard/plugins/superpowers/
sudo chown -R root:root /srv/switchboard/plugins && sudo chmod -R go-w /srv/switchboard/plugins
```
and set `plugin_dir: /srv/switchboard/plugins`; explain that the stock `superpowers` plugin carries a `hooks/` directory (a SessionStart hook) which Switchboard refuses, that `switchboard doctor` names the offending plugin, and that the worker user must be able to read the directory) and a "Codex trust" subsection (`switchboard codex-trust --config ...` prints the `[projects."<repo>"] trust_level = "trusted"` blocks; append them to each Codex account's `config.toml` as `sbcodex`; without them Codex ignores the repo's `AGENTS.md` and `.codex/config.toml`, and a worktree inherits its repository's trust). `config.example/*`: comments as described in Tasks 2 and 5.

- [ ] **Step 7: Execution record, as-built notes, index**

Create `docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md` with the sections the M2b record uses (task list with commit hashes, verification commands and results, deviations from this plan, as-built facts) and these mandatory entries: the result of the opt-in live test (what a missing hook binary did, whether Codex accepted `thread/start.config`, whether `strict_mcp_config` ignored the repo's `.mcp.json`, whether `--plugin-dir` honoured or ignored the repo's `enabledPlugins`), the final artifact path, and the numbers (backend and web-ui test counts). Add an "As built (M3b)" subsection under M3 in `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (migration 2, tables and columns, the artifacts path decision, the capability enforcement per runtime, repo-first rule, MCP default, plugin rules, what M3c must keep: `pick_account(..., preferred)` and the `RunSpec` fields) and one index line in `docs/superpowers/plans/README.md` linking this plan and its execution record.

- [ ] **Step 8: Run everything and commit**

Run: `cd switchboard && uv run pytest -q && uv run ruff check . && uv run ruff format --check . && (cd web-ui && npm test && npm run build)`
Expected: all PASS; `m3b_flow.e2e.json` unchanged.

```bash
git add switchboard/src/switchboard/core/agent_setup.py switchboard/src/switchboard/doctor.py \
  switchboard/src/switchboard/cli.py switchboard/README.md switchboard/deploy/README.md \
  switchboard/config.example switchboard/tests/test_doctor_personas.py \
  switchboard/tests/test_cli_personas.py switchboard/tests/test_docs_m3b.py \
  docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md \
  docs/superpowers/plans/2026-10-02-switchboard-m3b-personas.md \
  docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md
git commit -m "docs(switchboard): M3b personas docs, doctor checks, CLI, execution record"
```

## Decisions made in this plan (not fixed by the brief)

1. **Artifacts path = `<worktree>/.switchboard/`.** Inside the worktree (already the only writable root of both runtimes), per task, readable by a later Builder in the same worktree, kept out of git through `info/exclude`. An outputs directory outside the worktree was rejected (extra writable roots for both runtimes, a second tree to secure). Not in `PROTECTED_DIRS`.
2. **A repo's own permission rules must not widen a read-only role.** The CLI evaluates a repo's `permissions.allow` before `can_use_tool`, so read-only Claude runs also register an in-process SDK `PreToolUse` hook whose `deny`/`ask` wins. Codex read-only runs use the `read-only` sandbox (kernel-level) and accept only `.switchboard/` file changes through approvals.
3. **`ClaudeAgentOptions.skills` is never set.** It is a context filter that hides every unlisted skill, including the repo's own; persona skills are named in the instructions and provided through plugins instead.
4. **When the repo maps the persona's role to its own skill, the persona's plugins and fallback skills are dropped** ("repo first"). `enabledPlugins: false` is honoured by the daemon (it cannot rely on the CLI to apply it to `--plugin-dir` plugins).
5. **Mode picks the role, persona picks runtime and config; capability is the stricter of the two.** `plan`/`review`/`review_stack` are read-only whatever the persona row says. Existing tasks are `code` (Builder, `build`): the M2 behaviour.
6. **The API and tools store the resolved persona id at task creation**; NULL (pre-M3b rows, direct `Core` callers) resolves the mode's default for `Task.default_runtime` at start, with a legacy snapshot as the last fallback for `code`/`deliver`, so M3a Codex tasks keep working.
7. **Presets: Planner (Claude, read-only), Builder (Claude), Reviewer (Codex, read-only), Stack Reviewer (Claude, read-only).** `model: null` = the runtime default. Reviewer on Codex gives a cross-model review and uses the one Codex account; Stack Reviewer stays on Claude so a missing Codex account does not remove every review mode.
8. **Seeding keyed by `seed_key`**: renamed, edited or archived presets are never recreated or overwritten; a name clash becomes "<name> (preset)".
9. **Repo MCP servers are off by default** (`allow_mcp: false` per repo in `repos.yaml`): Claude `strict_mcp_config`, Codex `mcp_servers.<n>.enabled=false`. MCP tool calls are never auto-allowed.
10. **Codex needs trust to read the repo's `AGENTS.md` and `.codex/config.toml`** (verified with `codex debug prompt-input`); a CLI `-c` override does not grant it, a worktree inherits its repository's trust. The operator trusts each repo once per Codex account (`switchboard codex-trust`), doctor checks it, and the runtime posts a run message when a project layer is disabled (verified `config/read` shape).
11. **The stock `superpowers` plugin is rejected as shipped** (it contains `hooks/`). The deploy README gives a copy recipe without it; doctor names the offending plugin.
12. **`Skill` tool calls are auto-allowed** (plain names only) for both capabilities; otherwise every persona skill use would be a phone question.
13. **Hooks are reported, never stripped.** A missing hook binary is a warning (doctor PASS with WARNING, a line in the run's setup): documented Claude Code behaviour is that only exit code 2 blocks, so exit 127 does not stop a run; the opt-in live test records what was observed.
14. **Migration version 2** on the M3a mechanism; two defaulted columns on `runs` (`persona_json`, `setup_json`) and two on `tasks` (`mode`, `persona_id`).

## Self-review

- **Spec coverage (brief sections C, D, I and the task's list):** personas tables, seed, snapshot, CRUD, archive (Tasks 1-3, 7); modes with existing tasks as `code` (Task 3); role capabilities for both runtimes with the artifacts path justified (Task 4); persona-to-repo skill mapping, plugin dir, `enabledPlugins`, missing hook binary, `.mcp.json` policy, `PROTECTED_DIRS` for `.codex`/`.agents`, detected-setup report (Tasks 2, 4, 5, 6, 7, 12); orchestrator persona/mode (Task 8); Personas page, mode and persona on New task, effective setup on run detail (Tasks 9-10); E2E artifact `m3b_flow.e2e.json` (Task 11); docs, doctor, CLI, execution record (Task 12). Telegram is unchanged apart from the orchestrator tools it already drives.
- **Placeholder scan:** no TBD/TODO steps. Two places tell the executor to adapt to merged M3a code the plan could not see line by line: `FakeCodex`/fake app-server details in Tasks 6 and 11 (the plan states exactly what to add: a `config_read` script key) and the exact assertions of existing tests whose payloads gain `mode`/`persona`/`personas` (Tasks 7, 8, 10 say which and forbid weakening them).
- **Type consistency:** `PersonaSnapshot` field order (Task 1) is used positionally in Tasks 3 and 5; `choose_for_new_task(core, *, mode, persona_id, runtime) -> (Persona | None, str)` (Task 3) in Tasks 7, 8, 12; `snapshot_for(core, task, runtime)` in `start_task`; `decide(tool, input, cwd, commands, capability) -> Decision` (Task 4) in Claude; `EffectiveSetup` fields (Task 5) in `setup_out` (Task 7) and the `SetupOut` model; `RunSpec.allow_mcp/disable_mcp` (Task 5) in Task 6; `pick_account(core, provider, preferred)` (Task 3) in `start_task`; `detect_setup`/`describe_setup`/`codex_trust_toml` (Tasks 5, 12) in API, doctor, CLI.
- **Review Focus coverage:** 1 -> Task 5 (`test_repo_skill_replaces_the_default_plugin_and_says_why`, `test_a_disabled_plugin_without_a_mapping_is_dropped`), Task 6 options, E2E step 3; 2 -> Task 5 (`test_odd_repo_files_never_break_detection`, `test_hooks_with_missing_binaries_are_reported_not_removed`), Task 6 live test, E2E step 3 (run starts despite the dead hook); 3 -> Task 4 (policy matrix, Claude hook and `can_use_tool`, Codex approvals), E2E steps 4 and 6; 4 -> Task 1 (`test_concurrent_patches...`, archive), Task 3 (`test_a_run_keeps_the_persona_it_started_with`, archived explicit persona), E2E steps 5 and 7; 5 -> Task 1 (parametrized hostile input), Task 7 (the same over HTTP).
- **Known risks for the executor:** (a) the dead-hook behaviour, the `thread/start` `config` override, `strict_mcp_config` versus `.mcp.json`, and `enabledPlugins` versus `--plugin-dir` are verified from SDK types, schema and CLI experiments but not against a live Claude/Codex turn; the opt-in live test and the execution record are where they get pinned, and the fallbacks are written next to each (Task 5 decision 2 already drops disabled plugins itself; Task 6 names the wrapper-argument fallback for Codex); (b) the E2E and the M3a-dependent fakes were written against the M3a plan, not the merged code, so budget one fix round; (c) `ClaudeAgentOptions.hooks` in-process callbacks require streaming mode, which `ClaudeSDKClient` is; (d) M3c must keep `pick_account(..., preferred)` and the new `RunSpec` fields when it reshapes accounts.
