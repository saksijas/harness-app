"""Personas, task mode/persona, effective setup and the repo setup report over
HTTP (M3b Task 7, Review Focus 5).

Failure modes, written before the code:
- hostile or sloppy persona bodies (`skills: ["all"]`, `["*"]`, `["a b"]`, a
  plugin `../../etc`, an unknown plugin, a name that differs only in case or
  surrounding spaces, 200 KB of instructions, an unknown field, `capability:
  "root"`, a Codex persona with plugins, unknown or duplicated accounts, a bad
  effort) are stored anyway or answered with a 500 instead of 422/409;
- a PATCH that changes `id`, `created_at`, `seed_key`, `updated_at` or an
  unknown key escapes as a pydantic error (500) or writes part of the change;
- a PATCH that makes the merged row invalid (plan + build) is stored;
- a PATCH of a seeded persona whose stock plugin the operator scan rejects
  (superpowers ships hooks/) fails although it adds no plugin (only NEWLY
  added plugins are checked; create checks all of them);
- the plugin directory is scanned inside the DB write transaction;
- a PATCH that both renames into a clash and archives archives anyway;
- plugin paths leak to the dashboard (names only);
- `POST /tasks` ignores mode/persona, keeps `default_runtime` out of sync with
  the persona, accepts an archived or wrong-role persona or a runtime the
  persona does not run on;
- `POST /tasks/{id}/queue` checks `default_runtime` instead of the runtime the
  task's persona resolves to (refusing a runnable task or queueing one that
  can never start), or a persona mismatch there is a 500;
- run detail of a pre-M3b run (NULL snapshot and setup) is a 500.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.config import AccountConfig
from switchboard.core import capacity, persona_store
from switchboard.core.persona_seed import seed_personas
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web import personas_api
from switchboard.web.api import api_router, install_error_handlers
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
    install_error_handlers(app)  # as `build()` does
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core, manager, fake


NEW = {
    "name": "Spiker",
    "role": "build",
    "runtime": "claude",
    "capability": "build",
    "instructions": "Spike it.",
    "skills": ["superpowers:test-driven-development"],
    "plugins": ["superpowers"],
    "effort": "medium",
}


def by_name(client, name, **q):
    rows = client.get("/api/personas", headers=H, params=q).json()
    return next(p for p in rows if p["name"] == name)


def rows(core):
    return persona_store.list_personas(core, include_archived=True)


def test_list_has_the_presets_and_availability(env):
    client, *_ = env
    listed = client.get("/api/personas", headers=H).json()
    assert [p["name"] for p in listed] == [
        "Planner",
        "Builder",
        "Reviewer",
        "Stack Reviewer",
        "Helper Reviewer",  # P2c Task 3
        "Helper Researcher",  # P2c Task 3
        "Scout",
        "Pair Author",  # Pair Task 8
        "Pair Reviewer",  # Pair Task 8
        "Jam",  # 047 Task 2
        "Diagrammer",  # 087 T1
    ]
    assert by_name(client, "Planner")["available"] is True
    reviewer = by_name(client, "Reviewer")
    assert reviewer["available"] is False and "codex" in reviewer["unavailable_reason"]
    assert by_name(client, "Planner")["preset"] is True
    assert "seed_key" not in by_name(client, "Planner")
    assert by_name(client, "Planner")["warnings"] == []


def test_create_get_patch_archive(env):
    client, *_ = env
    r = client.post("/api/personas", headers=H, json=NEW)
    assert r.status_code == 201 and r.json()["preset"] is False
    pid = r.json()["id"]
    assert client.get(f"/api/personas/{pid}", headers=H).json()["name"] == "Spiker"
    p = client.patch(
        f"/api/personas/{pid}", headers=H, json={"effort": "high", "model": None}
    )
    assert p.status_code == 200 and p.json()["effort"] == "high"
    assert p.json()["model"] is None
    a = client.patch(f"/api/personas/{pid}", headers=H, json={"archived": True})
    assert a.json()["archived"] is True
    assert all(x["id"] != pid for x in client.get("/api/personas", headers=H).json())
    archived = client.get(
        "/api/personas", headers=H, params={"include_archived": True}
    ).json()
    assert any(x["id"] == pid for x in archived)
    back = client.patch(f"/api/personas/{pid}", headers=H, json={"archived": False})
    assert back.json()["archived"] is False


@pytest.mark.parametrize(
    "bad",
    [
        {"skills": ["all"]},
        {"skills": ["*"]},
        {"skills": ["a b"]},
        {"plugins": ["../../etc"]},
        {"plugins": ["ghost"]},  # not in the operator plugin dir
        {"name": " planner "},  # clash: 409, not 422
        {"name": "PLANNER"},
        {"instructions": "x" * 200_000},
        {"capability": "root"},
        {"role": "plan"},
        {"runtime": "codex"},  # codex + plugins
        {"preferred_accounts": ["nope"]},
        {"preferred_accounts": ["claude-a", "claude-a"]},
        {"unknown_field": 1},
        {"id": "p_1"},
        {"effort": "ludicrous"},
        {"skills": ["a b" * 70_000]},  # the validator's message names it
        {"instructions": "a\x00b"},  # NUL fails the Claude CLI at spawn
        {"instructions": "bell\x07"},
        {"description": "esc\x1b[31m"},
        {"name": "\uff30lanner"},  # fullwidth P: NFKC folds it to Planner
    ],
)
def test_hostile_bodies_are_refused_and_nothing_is_stored(env, bad):
    client, core, *_ = env
    before = rows(core)
    r = client.post("/api/personas", headers=H, json={**NEW, **bad})
    assert r.status_code == (409 if bad.get("name") else 422), r.json()
    if r.status_code == 422:
        assert all({"msg", "type"} <= set(d) for d in r.json()["detail"])
        # The body is never echoed back: only loc/msg/type, msg capped.
        assert all(set(d) == {"loc", "msg", "type"} for d in r.json()["detail"])
        assert all(len(d["msg"]) <= 300 for d in r.json()["detail"])
        assert len(r.content) < 4_000
    else:
        assert "exists" in r.json()["detail"]
    assert rows(core) == before


def test_patch_rules(env):
    client, core, *_ = env
    planner = by_name(client, "Planner")["id"]
    before = persona_store.get_persona(core, planner)
    for body in (
        {"id": "p_x"},
        {"created_at": "now"},
        {"updated_at": "now"},
        {"seed_key": "builder"},
        {"unknown": 1},
        {"archived": "maybe"},
        {"archived": None},
        {"skills": None},
        {"skills": ["all"]},
        {"effort": "low", "id": "p_x"},  # no partial write of the valid part
    ):
        r = client.patch(f"/api/personas/{planner}", headers=H, json=body)
        assert r.status_code == 422, (body, r.json())
        assert all({"msg", "type"} <= set(d) for d in r.json()["detail"]), body
    r = client.patch(
        f"/api/personas/{planner}", headers=H, json={"capability": "build"}
    )
    assert r.status_code == 422 and "read_only" in str(r.json())  # merged row
    assert persona_store.get_persona(core, planner) == before
    missing = client.patch("/api/personas/p_missing", headers=H, json={"effort": "low"})
    assert missing.status_code == 404
    assert client.get("/api/personas/p_missing", headers=H).status_code == 404
    clash = client.patch(
        f"/api/personas/{planner}", headers=H, json={"name": "builder"}
    )
    assert clash.status_code == 409 and "exists" in clash.json()["detail"]
    # A rename into a clash does not archive either: no partial write.
    both = client.patch(
        f"/api/personas/{planner}",
        headers=H,
        json={"name": " Builder ", "archived": True},
    )
    assert both.status_code == 409
    assert persona_store.get_persona(core, planner) == before


def test_store_patch_errors_are_readable_422s(env, monkeypatch):
    """`patch_persona` raises pydantic.ValidationError for fields the request
    model lets through (a value the merged PersonaSpec refuses): mapped to the
    FastAPI 422 shape, never a 500."""
    client, core, *_ = env
    planner = by_name(client, "Planner")["id"]
    before = persona_store.get_persona(core, planner)
    r = client.patch(
        f"/api/personas/{planner}", headers=H, json={"preferred_accounts": ["a b"]}
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail and all({"loc", "msg", "type"} <= set(d) for d in detail)
    assert "malformed" in str(detail)
    assert persona_store.get_persona(core, planner) == before
    # A message naming a huge value is capped on this path too.
    huge = client.patch(
        f"/api/personas/{planner}", headers=H, json={"skills": ["a b" * 70_000]}
    )
    assert huge.status_code == 422 and len(huge.content) < 4_000
    assert all(len(d["msg"]) <= 300 for d in huge.json()["detail"])
    assert persona_store.get_persona(core, planner) == before


def test_text_keeps_newlines_tabs_and_carriage_returns(env):
    client, *_ = env
    body = {**NEW, "instructions": "a\n\tb\r\nc", "description": "one\ttwo"}
    r = client.post("/api/personas", headers=H, json=body)
    assert r.status_code == 201, r.json()
    assert r.json()["instructions"] == "a\n\tb\r\nc"
    bad = client.patch(
        f"/api/personas/{r.json()['id']}", headers=H, json={"instructions": "x\x00"}
    )
    assert bad.status_code == 422 and "control" in str(bad.json())


def test_a_removed_account_does_not_block_unrelated_edits(env, config):
    client, *_ = env
    planner = by_name(client, "Planner")["id"]
    r = client.patch(
        f"/api/personas/{planner}", headers=H, json={"preferred_accounts": ["claude-a"]}
    )
    assert r.status_code == 200
    config.accounts[:] = [a for a in config.accounts if a.alias != "claude-a"]
    ok = client.patch(f"/api/personas/{planner}", headers=H, json={"description": "x"})
    assert ok.status_code == 200, ok.json()
    assert ok.json()["preferred_accounts"] == ["claude-a"]
    # A NEWLY added alias must still be configured...
    new = client.patch(
        f"/api/personas/{planner}",
        headers=H,
        json={"preferred_accounts": ["claude-a", "ghost"]},
    )
    assert new.status_code == 422 and "ghost" in str(new.json())
    assert "claude-a" not in str(new.json()["detail"])
    # ...and a configured alias still has to match the persona's runtime.
    config.accounts.append(
        AccountConfig(
            alias="codex-a", provider="codex", config_dir=config.accounts[0].config_dir
        )
    )
    wrong = client.patch(
        f"/api/personas/{planner}",
        headers=H,
        json={"preferred_accounts": ["claude-a", "codex-a"]},
    )
    assert wrong.status_code == 422 and "codex-a" in str(wrong.json())
    # Dropping the removed alias is always allowed.
    gone = client.patch(
        f"/api/personas/{planner}", headers=H, json={"preferred_accounts": []}
    )
    assert gone.status_code == 200 and gone.json()["preferred_accounts"] == []


@pytest.fixture
def stock_plugin_env(env, config):
    """The stock superpowers plugin as shipped: it contains hooks/, so the
    operator scan rejects it, and the seeded Planner/Builder still name it."""
    (config.settings.plugin_dir / "superpowers" / "hooks").mkdir()
    make_plugin(config.settings.plugin_dir, "clean")
    make_plugin(config.settings.plugin_dir, "hooked")
    (config.settings.plugin_dir / "hooked" / "hooks").mkdir()
    return env


def test_patch_checks_only_newly_added_plugins(stock_plugin_env):
    client, core, *_ = stock_plugin_env
    planner = by_name(client, "Planner")
    assert planner["plugins"] == ["superpowers"]
    assert planner["warnings"] == ["plugin 'superpowers' is not available"]
    ok = client.patch(
        f"/api/personas/{planner['id']}", headers=H, json={"effort": "low"}
    )
    assert ok.status_code == 200 and ok.json()["effort"] == "low"
    # Re-sending the same list adds nothing new: still fine.
    same = client.patch(
        f"/api/personas/{planner['id']}", headers=H, json={"plugins": ["superpowers"]}
    )
    assert same.status_code == 200
    added = client.patch(
        f"/api/personas/{planner['id']}",
        headers=H,
        json={"plugins": ["superpowers", "hooked"]},
    )
    assert added.status_code == 422 and "hooked" in str(added.json())
    assert "superpowers" not in str(added.json()["detail"])
    clean = client.patch(
        f"/api/personas/{planner['id']}",
        headers=H,
        json={"plugins": ["superpowers", "clean"]},
    )
    assert clean.status_code == 200 and clean.json()["plugins"] == [
        "superpowers",
        "clean",
    ]
    # Dropping the rejected plugin is always allowed.
    dropped = client.patch(
        f"/api/personas/{planner['id']}", headers=H, json={"plugins": ["clean"]}
    )
    assert dropped.status_code == 200 and dropped.json()["warnings"] == []
    # Create still checks every plugin it names.
    before = rows(core)
    r = client.post("/api/personas", headers=H, json=NEW)
    assert r.status_code == 422 and "superpowers" in str(r.json())
    assert rows(core) == before


def test_plugin_dir_is_scanned_outside_the_write_transaction(env, monkeypatch):
    client, core, *_ = env
    seen: list[bool] = []
    real = personas_api.usable_plugins

    def spy(plugin_dir):
        seen.append(core.conn.in_transaction)
        return real(plugin_dir)

    monkeypatch.setattr(personas_api, "usable_plugins", spy)
    planner = by_name(client, "Planner")["id"]
    seen.clear()
    r = client.patch(f"/api/personas/{planner}", headers=H, json={"effort": "low"})
    assert r.status_code == 200
    r = client.post("/api/personas", headers=H, json=NEW)
    assert r.status_code == 201
    assert seen and not any(seen)


def test_plugins_endpoint_hides_paths(env):
    client, *_ = env
    listed = client.get("/api/plugins", headers=H).json()
    assert listed == [{"name": "superpowers", "usable": True, "problems": []}]


def test_plugins_endpoint_names_the_problem(stock_plugin_env):
    client, *_ = stock_plugin_env
    listed = {p["name"]: p for p in client.get("/api/plugins", headers=H).json()}
    assert listed["superpowers"]["usable"] is False
    assert listed["superpowers"]["problems"] == ["contains hooks/ (not allowed)"]
    assert listed["clean"] == {"name": "clean", "usable": True, "problems": []}


def test_tasks_take_mode_and_persona(env):
    client, core, *_ = env
    planner = by_name(client, "Planner")["id"]
    builder = by_name(client, "Builder")["id"]
    t = client.post(
        "/api/tasks", headers=H, json={"title": "Plan", "repo": "app", "mode": "plan"}
    ).json()
    assert (t["mode"], t["persona_id"], t["default_runtime"]) == (
        "plan",
        planner,
        "claude",
    )
    d = client.post(
        "/api/tasks", headers=H, json={"title": "Old", "repo": "app"}
    ).json()
    assert (d["mode"], d["persona_id"]) == ("code", builder)
    for body, text in [
        ({"mode": "plan", "persona_id": builder}, "role"),
        (
            {"mode": "review", "runtime": "claude"},
            "no persona for mode review on claude",
        ),
        ({"mode": "review"}, "codex"),  # the Reviewer runs on codex: unavailable
        ({"mode": "code", "persona_id": "p_nope"}, "unknown persona"),
        ({"mode": "code", "runtime": "codex"}, "codex"),
        ({"persona_id": builder, "runtime": "codex"}, "runs on claude"),
        ({"mode": "yolo"}, "mode"),
    ]:
        before = len(core.list_tasks())
        r = client.post(
            "/api/tasks", headers=H, json={"title": "X", "repo": "app", **body}
        )
        assert r.status_code == 422 and text in str(r.json()), (body, r.json())
        assert len(core.list_tasks()) == before
    client.patch(f"/api/personas/{builder}", headers=H, json={"archived": True})
    r = client.post(
        "/api/tasks",
        headers=H,
        json={"title": "X", "repo": "app", "persona_id": builder},
    )
    assert r.status_code == 422 and "archived" in str(r.json())


def test_queue_checks_the_persona_runtime_not_default_runtime(env):
    client, core, *_ = env
    reviewer = by_name(client, "Reviewer")["id"]
    builder = by_name(client, "Builder")["id"]
    planner = by_name(client, "Planner")["id"]
    # default_runtime says claude (available), the persona runs on codex
    # (no runtime, no account): refused before it reaches the queue.
    stuck = core.create_task(
        "R", "app", runtime="claude", mode="review", persona_id=reviewer
    )
    r = client.post(f"/api/tasks/{stuck.id}/queue", headers=H)
    assert r.status_code == 422 and "codex" in r.json()["detail"]
    assert core.get_task(stuck.id).status == "draft"
    # default_runtime says codex (unavailable), the persona runs on claude:
    # it is queued and started.
    fine = core.create_task(
        "B", "app", runtime="codex", mode="code", persona_id=builder
    )
    r = client.post(f"/api/tasks/{fine.id}/queue", headers=H)
    assert r.status_code == 200 and r.json()["status"] in ("queued", "active")
    assert core.list_runs(task_id=fine.id)[0].runtime == "claude"
    # A persona that cannot serve the mode is a readable 422, not a 500.
    wrong = core.create_task("W", "app", mode="review", persona_id=planner)
    r = client.post(f"/api/tasks/{wrong.id}/queue", headers=H)
    assert r.status_code == 422 and "role" in r.json()["detail"]
    assert core.get_task(wrong.id).status == "draft"


def test_run_detail_shows_snapshot_and_effective_setup(env):
    client, core, manager, _ = env
    t = client.post(
        "/api/tasks",
        headers=H,
        json={"title": "Plan", "repo": "app", "mode": "plan", "start": True},
    ).json()
    run_id = client.get(f"/api/tasks/{t['id']}", headers=H).json()["runs"][0]["id"]
    d = client.get(f"/api/runs/{run_id}", headers=H).json()
    assert (d["persona"]["name"], d["persona"]["capability"], d["persona"]["role"]) == (
        "Planner",
        "read_only",
        "plan",
    )
    assert (
        d["setup"]["role"] == "plan" and ".switchboard/" in d["setup"]["instructions"]
    )
    assert d["setup"]["plugins"] == ["superpowers"]
    assert "/" not in "".join(d["setup"]["plugins"])  # names, never paths
    assert "plugin_paths" not in d["setup"] and "persona_json" not in d
    assert d["setup"]["repo"]["enabled_plugins"] == {}
    core.conn.execute(
        "UPDATE runs SET persona_json = NULL, setup_json = NULL WHERE id = ?", (run_id,)
    )
    old = client.get(f"/api/runs/{run_id}", headers=H).json()
    assert old["setup"] is None and old["persona"]["name"] == "(no persona)"
    run = core.get_run(run_id)
    assert manager.snapshot_of(run) == manager._snapshot(run)  # the public name


def test_repo_setup_report(env, config):
    client, *_ = env
    repo = config.repos[0].path
    (repo / ".claude" / "skills" / "spec").mkdir(parents=True)
    (repo / ".claude" / "skills" / "spec" / "SKILL.md").write_text(
        "---\nname: spec\n---\n"
    )
    config.repos[0].roles = {"plan": "spec", "build": "missing"}
    r = client.get("/api/repos/app/setup", headers=H).json()
    assert r["setup"]["claude_skills"] == ["spec"] and r["allow_mcp"] is False
    roles = {x["role"]: x for x in r["roles"]}
    assert (roles["plan"]["found_claude"], roles["plan"]["found_codex"]) == (
        True,
        False,
    )
    assert roles["build"]["found_claude"] is False
    assert client.get("/api/repos/nope/setup", headers=H).status_code == 404
    listed = client.get("/api/repos", headers=H).json()[0]
    assert listed["roles"] == {"plan": "spec", "build": "missing"}
    assert listed["allow_mcp"] is False


# M3b final review P2: the mode's default persona prefers one whose runtime
# can run here (a configured account, a registered runtime), then falls back
# to creation order. No Codex account here, so the seeded Codex Reviewer is
# skipped for an operator-created Claude review persona.
def test_default_persona_prefers_a_runtime_with_a_configured_account(env):
    client, core, *_ = env
    made = client.post(
        "/api/personas",
        headers=H,
        json={
            "name": "Claude Reviewer",
            "role": "review",
            "runtime": "claude",
            "capability": "read_only",
            "instructions": "Review it.",
        },
    )
    assert made.status_code == 201, made.text
    r = client.post(
        "/api/tasks",
        headers=H,
        json={"title": "R", "repo": "app", "mode": "review", "start": True},
    )
    assert r.status_code == 201, r.text
    assert r.json()["persona_id"] == made.json()["id"]
    assert r.json()["default_runtime"] == "claude"
    assert core.list_runs(task_id=r.json()["id"])[0].runtime == "claude"
    # The Reviewer (codex, created first) is still refused when asked for.
    reviewer = by_name(client, "Reviewer")["id"]
    explicit = client.post(
        "/api/tasks",
        headers=H,
        json={"title": "X", "repo": "app", "mode": "review", "persona_id": reviewer},
    )
    assert explicit.status_code == 422 and "codex" in explicit.text


# M3b final review P6: changing the role of a persona that open tasks name
# would silently break them (their mode no longer fits: PersonaMismatch at
# start). The PATCH is a 409 naming how many open tasks use it; other edits
# and archiving stay allowed, and a closed task does not count.
def test_role_change_is_refused_while_open_tasks_use_the_persona(env):
    client, *_ = env
    made = client.post("/api/personas", headers=H, json=NEW).json()
    tasks = [
        client.post(
            "/api/tasks",
            headers=H,
            json={"title": t, "repo": "app", "persona_id": made["id"], **extra},
        ).json()
        for t, extra in [("A", {}), ("B", {"queue": True}), ("C", {})]
    ]
    assert [t["persona_id"] for t in tasks] == [made["id"]] * 3
    url = f"/api/personas/{made['id']}"
    to_qa = {"role": "qa"}
    r = client.patch(url, headers=H, json=to_qa)
    assert r.status_code == 409, r.text
    assert "3 open tasks" in r.json()["detail"]
    assert client.get(url, headers=H).json()["role"] == "build"  # not written
    # Other edits, the same role and archiving are fine.
    assert client.patch(url, headers=H, json={"effort": "high"}).status_code == 200
    assert client.patch(url, headers=H, json={"role": "build"}).status_code == 200
    for t in tasks[:2]:
        closed = client.post(
            f"/api/tasks/{t['id']}/close", headers=H, json={"status": "done"}
        )
        assert closed.status_code == 200
    r = client.patch(url, headers=H, json=to_qa)
    assert r.status_code == 409 and "1 open task" in r.json()["detail"]
    archived = client.patch(url, headers=H, json={"archived": True})
    assert archived.status_code == 200 and archived.json()["archived"] is True
    client.post(
        f"/api/tasks/{tasks[2]['id']}/close", headers=H, json={"status": "cancelled"}
    )
    r = client.patch(url, headers=H, json=to_qa)
    assert r.status_code == 200 and r.json()["role"] == "qa"


# Pair Task 8 fix 1
def test_the_pair_presets_are_marked_pair_only(env) -> None:
    client, *_ = env
    listed = client.get("/api/personas", headers=H).json()
    flags = {p["name"]: p["pair_only"] for p in listed}
    assert flags["Pair Author"] and flags["Pair Reviewer"]
    assert not any(v for k, v in flags.items() if not k.startswith("Pair "))
# end Pair Task 8 fix 1
