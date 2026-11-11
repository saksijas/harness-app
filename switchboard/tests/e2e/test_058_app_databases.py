"""058: an app database per build worktree, copied from a template built from
the repo's own migrations and seed scripts (spec
2026-11-11-058-app-databases-design; the operator's decision of 2026-11-11:
seeded test data, never a prod or staging copy).

Ways it can fail, written before the code:
1. two tasks of one repo share a DB, or a task's DB is not named by its
   SB_DB_NAME, or is not a copy of the current template;
2. the copy fails because the template takes connections (it must be
   IS_TEMPLATE, ALLOW_CONNECTIONS false);
3. a closed task keeps its DB; a drop that fails at close is lost instead of
   swept, or is swept twice;
4. a refresh drops a template a task DB still came from, or keeps old unused
   ones forever; a pinned baseline is pruned or becomes current by itself;
5. a refusal (no template, closed task, unknown baseline, taken label, a
   create on another baseline) writes a row or an event;
6. a Postgres failure leaves a `creating` row, or shows the server's text;
7. the URL carries a password, or a config with a password or a remote host
   loads;
8. a failing create at start blocks the agent's run;
9. a refresh seeds from something other than the default branch's committed
   migrations and seeds (an uncommitted file or an untracked .env in the
   operator's clone), or a seed step sees the daemon's own DATABASE_URL (a
   prod or staging one) instead of the template being built;
10. a failing seed step leaves a half-built template, a row, or its seed
    checkout, or shows its output (which can carry data) in the error;
11. a refresh with neither `app_db.seed` nor `--dump` writes anything.

Postgres is faked at the subprocess boundary (`app_db._run`): FakePostgres
reads the argv `psql`/`pg_restore` get and keeps a catalog with Postgres's
rules for the statements Core sends. The seed steps (`fake-migrate`,
`fake-seed`) go through the same boundary: they read the files of the checkout
they run in and write them into the database DATABASE_URL names. The checkout
itself is real git.
"""

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from switchboard.config import AppDbConfig
from switchboard.core import app_db
from tests.e2e import m4_harness
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.m4s_security_harness import run_cli

ARTIFACT = "058_app_databases"
ADMIN = "postgresql://postgres@127.0.0.1:5432/postgres"
SEED = [
    {"run": ["fake-migrate", "deploy"]},
    {"run": ["fake-seed", "--fixtures", "demo"], "cwd": "db"},
]
SEEDED = "schema-1+demo-loans-1"


class FakePostgres:
    """The local server: `dbs` maps a name to its flags and contents."""

    def __init__(self) -> None:
        self.dbs: dict[str, dict] = {"postgres": self._db("")}
        self.log: list[str] = []
        self.fail: dict[str, str] = {}  # statement prefix -> stderr
        self.busy: set[str] = set()  # databases with an open session
        self.fail_tool: dict[str, tuple[int, str, str]] = {}  # seed tool -> result
        self.seed_envs: list[dict[str, str]] = []

    @staticmethod
    def _db(data: str) -> dict:
        return {"template": False, "conn": True, "data": data}

    def __call__(
        self,
        argv: list[str],
        timeout: float,
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        tool = Path(argv[0]).name
        if tool.startswith("fake-"):
            # `env` is the step's whole environment, as Core built it
            # (app_db.seed_env): what the real subprocess would get
            return self._seed_step(argv, cwd, env)
        url = argv[argv.index("-d") + 1]
        target = url.rsplit("/", 1)[1]
        if tool == "psql":
            assert argv[1:6] == ["-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"], argv
        if tool == "pg_restore":
            dump = Path(argv[-1])
            self.log.append(f"pg_restore {target} {dump.name}")
            return self._restore(target, dump.read_text())
        if "-f" in argv:
            dump = Path(argv[argv.index("-f") + 1])
            self.log.append(f"psql -f {target} {dump.name}")
            return self._restore(target, dump.read_text())
        stmt = argv[argv.index("-c") + 1]
        self.log.append(stmt)
        for prefix, err in self.fail.items():
            if stmt.startswith(prefix):
                return 3, "", err
        return self._sql(stmt)

    def _seed_step(
        self, argv: list[str], cwd: Path | None, env: dict[str, str] | None
    ) -> tuple[int, str, str]:
        """The repo's migrate and seed scripts: they read the checkout they
        run in and write the database DATABASE_URL names."""
        assert cwd is not None and env is not None, argv
        tool = Path(argv[0]).name
        target = env["DATABASE_URL"].rsplit("/", 1)[1]
        self.log.append(f"{shlex.join(argv)} (in {cwd.name}) -> {target}")
        self.seed_envs.append(dict(env))
        if tool in self.fail_tool:
            return self.fail_tool[tool]
        db = self.dbs.get(target)
        if db is None or db["template"]:
            return 1, "", f"cannot write {target}"
        if tool == "fake-migrate":
            db["data"] = (cwd / "db" / "schema.txt").read_text().strip()
        elif tool == "fake-seed":
            db["data"] += "+" + (cwd / "seed.txt").read_text().strip()
        else:
            raise AssertionError(f"FakePostgres: unexpected seed tool {argv!r}")
        return 0, "migrated\n", ""

    def _restore(self, db: str, text: str) -> tuple[int, str, str]:
        if db not in self.dbs:
            return 1, "", f'pg_restore: error: database "{db}" does not exist'
        self.dbs[db]["data"] = text
        return 0, "", ""

    def _sql(self, stmt: str) -> tuple[int, str, str]:
        q = r'"([a-z0-9_]+)"'
        if m := re.fullmatch(
            r"SELECT 1 FROM pg_database WHERE datname = '([a-z0-9_]+)'", stmt
        ):
            return 0, ("1\n" if m[1] in self.dbs else ""), ""
        if m := re.fullmatch(rf"DROP DATABASE IF EXISTS {q} WITH \(FORCE\)", stmt):
            db = self.dbs.get(m[1])
            if db is not None and db["template"]:
                return 3, "", "ERROR:  cannot drop a template database"
            self.dbs.pop(m[1], None)
            self.busy.discard(m[1])
            return 0, "", ""
        if m := re.fullmatch(rf"CREATE DATABASE {q}(?: TEMPLATE {q})?", stmt):
            if m[1] in self.dbs:
                return 3, "", f'ERROR:  database "{m[1]}" already exists'
            if m[2] is None:
                self.dbs[m[1]] = self._db("")
                return 0, "", ""
            src = self.dbs.get(m[2])
            if src is None:
                return 3, "", f'ERROR:  template database "{m[2]}" does not exist'
            if m[2] in self.busy or src["conn"]:
                # a source that takes connections may have one open
                return (
                    3,
                    "",
                    (
                        f'ERROR:  source database "{m[2]}" is being accessed'
                        " by other users"
                    ),
                )
            self.dbs[m[1]] = self._db(src["data"])
            return 0, "", ""
        if m := re.fullmatch(
            rf"ALTER DATABASE {q} WITH IS_TEMPLATE (true|false)"
            r" ALLOW_CONNECTIONS (true|false)",
            stmt,
        ):
            if m[1] not in self.dbs:
                return 3, "", f'ERROR:  database "{m[1]}" does not exist'
            self.dbs[m[1]]["template"] = m[2] == "true"
            self.dbs[m[1]]["conn"] = m[3] == "true"
            return 0, "", ""
        raise AssertionError(f"FakePostgres: unexpected statement {stmt!r}")

    def names(self) -> list[str]:
        return sorted(n for n in self.dbs if n != "postgres")


@pytest.fixture
def pg(monkeypatch) -> FakePostgres:
    fake = FakePostgres()
    monkeypatch.setattr(app_db, "_run", fake)
    return fake


def world(tmp_path, monkeypatch, **app: object) -> M4RWorld:
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(app_db={"admin_url": ADMIN, "seed": SEED, **app})
    commit_seeds(w, "schema-1", "demo-loans-1")
    return w


def commit_seeds(w: M4RWorld, schema: str, seed: str, *, push: bool = True) -> str:
    """The repo's migrations and seed data, committed on its default branch
    in the daemon's clone and (`push`) on "GitHub", where seeds come from."""
    sha = m4_harness.commit_files(
        w.repo_path,
        {"db/schema.txt": schema + "\n", "db/seed.txt": seed + "\n"},
        f"seeds {seed}",
        w.clock,
    )
    if push:
        m4_harness.git("push", "-q", str(w.bare), "main", cwd=w.repo_path)
    return sha


def seed_dir(w: M4RWorld) -> Path:
    return w.config.settings.db_path.parent / "app_db"


def dump(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def cli(w: M4RWorld, *argv: str) -> tuple[int, str, str]:
    return run_cli("appdb", *argv, "--config", str(w.cfg))


def start(w: M4RWorld, title: str) -> str:
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "body": "probe", "mode": "code",
              "start": True},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    w.settle()
    return r.json()["id"]


def rows(w: M4RWorld) -> list[dict]:
    return w.rows(
        "SELECT d.task_id, d.db_name, d.state, t.label FROM app_dbs d"
        " JOIN app_db_templates t ON t.id = d.template_id ORDER BY d.created_at"
    )


def templates(w: M4RWorld) -> list[dict]:
    return w.rows(
        "SELECT label, db_name, state, pinned, current FROM app_db_templates"
        " ORDER BY id"
    )


def events(w: M4RWorld, tid: str, prefix: str = "app_db.") -> list[str]:
    return [
        e["kind"] for e in w.call(w.core.events_for, "task", tid)
        if e["kind"].startswith(prefix)
    ]  # fmt: skip


def counts(w: M4RWorld) -> tuple[int, int, int]:
    return (
        w.rows("SELECT COUNT(*) AS n FROM app_dbs")[0]["n"],
        w.rows("SELECT COUNT(*) AS n FROM app_db_templates")[0]["n"],
        w.rows("SELECT COUNT(*) AS n FROM events WHERE kind LIKE 'app_db.%'")[0]["n"],
    )


def test_refresh_create_reset_close_and_sweep(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    w.start()
    try:
        # 1 refresh: the repo's migrations and seeds build the current
        # template, from the default branch's commit only: not an uncommitted
        # edit, not an untracked .env, not the daemon's DATABASE_URL
        (w.repo_path / "db" / "seed.txt").write_text("REAL CUSTOMER ROWS\n")
        (w.repo_path / ".env.local").write_text("DATABASE_URL=postgresql://prod\n")
        monkeypatch.setenv("DATABASE_URL", "postgresql://u@prod.example.com/jo")
        code, out, err = cli(w, "refresh", "app")
        assert code == 0, err
        (tpl,) = templates(w)
        assert tpl["state"] == "ready" and tpl["current"] == 1 and tpl["pinned"] == 0
        assert re.fullmatch(r"sbt_app_s\d{14}", tpl["db_name"])
        assert pg.dbs[tpl["db_name"]] == {
            "template": True, "conn": False, "data": SEEDED,
        }  # fmt: skip
        (src,) = w.rows("SELECT source, source_name, source_ref FROM app_db_templates")
        head = w.remote_sha("main")
        assert src == {"source": "seed", "source_name": "main", "source_ref": head}
        url = f"postgresql://postgres@127.0.0.1:5432/{tpl['db_name']}"
        assert [e["DATABASE_URL"] for e in pg.seed_envs] == [url, url]
        assert all(e["SB_DB_NAME"] == tpl["db_name"] for e in pg.seed_envs)
        # the step's whole environment, as Core built it: the daemon's own
        # DATABASE_URL (a prod one) and its other variables never reach it
        assert not any("prod" in v for e in pg.seed_envs for v in e.values())
        assert {k for e in pg.seed_envs for k in e} <= app_db.SEED_ENV_PASS | {
            "DATABASE_URL", "SB_APP_DB_URL", "SB_DB_NAME", "PGCONNECT_TIMEOUT",
        }  # fmt: skip
        assert [p.name for p in seed_dir(w).iterdir()] == [
            f"{tpl['db_name']}.seed.log"
        ]  # the seed checkout is gone; its log stays (0600)
        assert (seed_dir(w) / f"{tpl['db_name']}.seed.log").stat().st_mode & 0o77 == 0
        w.record(
            "1 refresh seeds the current template from the default branch",
            template=tpl["db_name"].replace(tpl["label"], "<label>"),
            flags=pg.dbs[tpl["db_name"]],
            source=src["source"],
            statements=[
                s.replace(tpl["label"], "<label>").replace(
                    tpl["db_name"] + ".checkout", "<checkout>"
                )
                for s in pg.log
            ],
        )
        # 2 two tasks start: each its own DB, named by its SB_DB_NAME
        a, b = start(w, "First task"), start(w, "Second task")
        names = [s.env["SB_DB_NAME"] for s, _ in w.fake("claude").started]
        envs = {t: next(n for n in names if n.endswith(t)) for t in (a, b)}
        assert [r["db_name"] for r in rows(w)] == [envs[a], envs[b]]
        assert envs[a] == f"sb_app_{a}" and envs[a] != envs[b]
        assert pg.dbs[envs[a]]["data"] == SEEDED and not pg.dbs[envs[a]]["template"]
        assert events(w, a) == ["app_db.created"]
        info = w.call(app_db.info, w.core, w.config, a)
        assert info.url == f"postgresql://postgres@127.0.0.1:5432/{envs[a]}"
        code, out, _ = cli(w, "info", a)
        assert code == 0 and info.url in out
        w.record(
            "2 two tasks: two DBs copied from the template",
            dbs=[r["db_name"].replace(a, "<a>").replace(b, "<b>") for r in rows(w)],
            url=info.url.replace(a, "<a>"),
        )
        # 3 reset: a fresh copy (a builder's writes are gone)
        pg.dbs[envs[a]]["data"] = "changed by the builder"
        code, _, err = cli(w, "reset", a)
        assert code == 0, err
        assert pg.dbs[envs[a]]["data"] == SEEDED
        assert events(w, a) == ["app_db.created", "app_db.reset"]
        # 4 close drops the DB and its row
        w.call(w.manager.close_task, a, "done")
        w.settle()
        assert envs[a] not in pg.dbs and [r["task_id"] for r in rows(w)] == [b]
        assert events(w, a)[-1] == "app_db.dropped"
        # 5 a drop that fails at close is swept at the next start, once
        pg.fail['DROP DATABASE IF EXISTS "' + envs[b]] = (
            "ERROR:  could not connect: secret-host details"
        )
        w.call(w.manager.close_task, b, "done")
        w.settle()
        assert rows(w)[0]["state"] == "dropping" and envs[b] in pg.dbs
        (failed,) = [
            e for e in w.call(w.core.events_for, "task", b)
            if e["kind"] == "app_db.failed"
        ]  # fmt: skip
        assert failed["reason"] == "server unreachable"
        assert "secret" not in str(failed)
        pg.fail.clear()
        w.restart()
        w.settle()
        assert rows(w) == [] and envs[b] not in pg.dbs
        swept = events(w, b, "workspace.swept")
        w.restart()
        w.settle()
        assert events(w, b, "workspace.swept") == swept and len(swept) == 1
        w.record(
            "3 reset, close drops, a failed drop is swept once",
            failed_reason=failed["reason"],
            after_sweep=pg.names() == [tpl["db_name"]],
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def test_refresh_prunes_unused_and_keeps_baselines(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch, create_on_start=False)
    w.start()
    try:
        assert cli(w, "refresh", "app", "--dump",
                   str(dump(tmp_path, "r.dump", "release-1.4")),
                   "--label", "v1_4_0")[0] == 0  # fmt: skip
        assert cli(w, "refresh", "app")[0] == 0  # seeded: demo-loans-1
        old = next(t for t in templates(w) if t["current"])
        a = start(w, "Keeps the old snapshot")
        assert rows(w) == []  # create_on_start: false
        got = w.call(app_db.create, w.core, w.config, a)
        assert got.template_label == old["label"]
        b = start(w, "On the baseline")
        base = w.call(app_db.create, w.core, w.config, b, baseline="v1_4_0")
        assert pg.dbs[base.db_name]["data"] == "release-1.4"
        # new seeds land on main; a second refresh builds from them: current
        # moves, the old snapshot stays (a uses it)
        commit_seeds(w, "schema-2", "demo-loans-2")
        monkeypatch.setattr(app_db, "_stamp", lambda core: "s20991231235959")
        assert cli(w, "refresh", "app")[0] == 0
        labels = {t["label"]: (t["current"], t["pinned"]) for t in templates(w)}
        assert labels == {
            "v1_4_0": (0, 1), old["label"]: (0, 0), "s20991231235959": (1, 0),
        }  # fmt: skip
        # reset moves a to the new data; the next prune drops the old snapshot
        w.call(app_db.reset, w.core, w.config, a)
        assert pg.dbs[got.db_name]["data"] == "schema-2+demo-loans-2"
        code, out, _ = cli(w, "prune", "app")
        assert code == 0 and old["db_name"] in out
        assert old["db_name"] not in pg.dbs
        assert [t["label"] for t in templates(w)] == ["v1_4_0", "s20991231235959"]
        # a pinned baseline in use is never pruned, even by name
        code, _, err = cli(w, "prune", "app", "--label", "v1_4_0")
        assert code == 2 and "in use" in err
        code, out, _ = cli(w, "templates", "app")
        assert code == 0 and "v1_4_0" in out
        w.record(
            "4 refresh moves current; prune keeps used and pinned templates",
            labels=sorted(labels),
            pruned_old=old["db_name"] not in pg.dbs,
            baseline_data=pg.dbs[base.db_name]["data"],
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_prune")


def test_refusals_write_nothing(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch, create_on_start=False)
    w.start()
    try:
        a = start(w, "Refusals")
        before = counts(w)
        refused = []
        for argv, clears in [
            (("create", a), "switchboard appdb refresh app`"),
            (("refresh", "app", "--dump", str(tmp_path / "missing.dump")), "dump"),
            (("reset", a), "switchboard appdb create"),
        ]:
            code, _, err = cli(w, *argv)
            assert code == 2 and clears in err, (argv, err)
            refused.append(err.strip())
        assert counts(w) == before and pg.names() == []
        stage = str(dump(tmp_path, "s.dump", "stage"))
        assert cli(w, "refresh", "app", "--dump", stage, "--label", "v1")[0] == 0
        before = counts(w)
        for argv in [
            ("create", a, "--baseline", "nope"),
            ("refresh", "app", "--dump", str(tmp_path / "s.dump"), "--label", "v1"),
            ("refresh", "app", "--dump", str(tmp_path / "s.dump"), "--label", "Bad!"),
        ]:
            code, _, err = cli(w, *argv)
            assert code == 2, (argv, err)
            refused.append(err.strip())
        assert counts(w) == before
        # no current template (only a baseline): create names the fix
        code, _, err = cli(w, "create", a)
        assert code == 2 and "--current" in err
        # a dump-restored template is never a seeded_only copy (072)
        with pytest.raises(app_db.AppDbRefused, match="not seeded"):
            w.call(app_db.create, w.core, w.config, a, baseline="v1",
                   seeded_only=True)  # fmt: skip
        assert counts(w) == before
        assert cli(w, "create", a, "--baseline", "v1")[0] == 0
        # created on v1: another baseline is a reset, not a second create
        assert cli(w, "refresh", "app", "--dump", str(tmp_path / "s.dump"),
                   "--label", "v2")[0] == 0  # fmt: skip
        before = counts(w)
        code, _, err = cli(w, "create", a, "--baseline", "v2")
        assert code == 2 and "switchboard appdb reset" in err
        assert counts(w) == before
        w.call(w.manager.close_task, a, "done")
        w.settle()
        before = counts(w)
        code, _, err = cli(w, "create", a, "--baseline", "v1")
        assert code == 2 and "closed" in err and counts(w) == before
        w.record("5 refusals write nothing", refusals=len(refused) + 3)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_refusals")


def test_failed_create_at_start_never_blocks(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    w.start()
    try:
        assert cli(w, "refresh", "app")[0] == 0
        pg.busy.add(templates(w)[0]["db_name"])
        a = start(w, "Template busy")
        assert w.rows("SELECT id FROM runs WHERE task_id = ?", a)  # the run started
        assert rows(w) == []  # no `creating` row left
        (failed,) = [
            e for e in w.call(w.core.events_for, "task", a)
            if e["kind"] == "app_db.failed"
        ]  # fmt: skip
        assert failed["op"] == "create" and failed["reason"] == "template busy"
        pg.busy.clear()
        got = w.call(app_db.create, w.core, w.config, a)
        assert got.state == "ready"
        w.record(
            "6 a failing create at start: the run starts, no row is left",
            reason=failed["reason"],
            retried=got.state,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_failed_start")


def test_seeds_run_from_github_never_a_local_ref(tmp_path, monkeypatch, pg):
    """Review C1: a sandboxed agent can move the clone's refs/heads/main;
    the seeds (run unsandboxed) come from main as GitHub has it."""
    w = world(tmp_path, monkeypatch)
    w.start()
    try:
        remote = w.remote_sha("main")
        # an agent moves the local main to a commit of its own (not pushed)
        planted = commit_seeds(w, "schema-evil", "rm -rf ~", push=False)
        assert m4_harness.git("rev-parse", "main", cwd=w.repo_path).strip() == planted
        assert planted != remote
        assert cli(w, "refresh", "app")[0] == 0
        (tpl,) = templates(w)
        (src,) = w.rows("SELECT source_ref FROM app_db_templates")
        assert src["source_ref"] == remote
        assert pg.dbs[tpl["db_name"]]["data"] == SEEDED
        w.record(
            "8 a moved local main does not change the seeded commit",
            seeded_remote=src["source_ref"] == remote,
            data=pg.dbs[tpl["db_name"]]["data"],
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_remote_base")


def test_failed_seed_leaves_nothing(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    w.start()
    try:
        pg.fail_tool["fake-seed"] = (
            1, "", "ERROR: duplicate key (email)=(jane@example.com)",
        )  # fmt: skip
        code, _, err = cli(w, "refresh", "app")
        assert code == 1 and "seed step 2: exit 1" in err
        assert "jane" not in err and "seed output:" in err
        assert templates(w) == [] and pg.names() == []
        (failed,) = [
            e for e in w.call(w.core.events_for, "repo", "app")
            if e["kind"] == "app_db.failed"
        ]  # fmt: skip
        assert failed["reason"] == "seed step 2: exit 1"
        (log_file,) = seed_dir(w).iterdir()  # the checkout is gone
        assert log_file.name.endswith(".seed.log") and "jane" in log_file.read_text()
        assert log_file.stat().st_mode & 0o77 == 0
        # a planted or left-over checkout dir is never reused
        pg.fail_tool.clear()
        monkeypatch.setattr(app_db, "_stamp", lambda core: "s20991231235959")
        planted = seed_dir(w) / "sbt_app_s20991231235959.checkout"
        planted.mkdir()
        (planted / "db").mkdir()
        (planted / "db" / "seed.txt").write_text("planted\n")
        assert cli(w, "refresh", "app")[0] == 0
        assert pg.dbs["sbt_app_s20991231235959"]["data"] == SEEDED
        assert not planted.exists()
        w.record(
            "7 a failing seed step: no template, no row, the output only in the log",
            reason=failed["reason"],
            retried=pg.dbs["sbt_app_s20991231235959"]["data"],
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_seed_failed")


def test_refresh_without_seed_or_dump_is_refused(tmp_path, monkeypatch, pg):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_repo(app_db={"admin_url": ADMIN})
    w.start()
    try:
        code, _, err = cli(w, "refresh", "app")
        assert code == 2 and "app_db.seed" in err and "--dump FILE" in err
        assert counts(w) == (0, 0, 0) and pg.names() == []
    finally:
        w.stop()


def test_seed_steps_get_an_allowlisted_environment(tmp_path, monkeypatch):
    """Review I1: an allowlist, not a denylist. Asserted at the real
    subprocess boundary (`subprocess.run`), through PgClient.seed."""
    seen: list[dict] = []

    def fake(argv, **kw):
        seen.append(dict(kw["env"], _cwd=str(kw["cwd"])))
        return subprocess.CompletedProcess(argv, 0, "", "")

    leaks = {
        "DATABASE_URL": "postgresql://u@prod.example.com/jo",
        "DIRECT_URL": "postgresql://u@prod.example.com/jo",
        "POSTGRES_PRISMA_URL": "postgresql://u@prod.example.com/jo",
        "DATABASE_PRIVATE_URL": "postgresql://u@prod.example.com/jo",
        "PGUSER": "prod_reader",
        "PGPASSWORD": "hunter2",
        "PGPORT": "5436",
        "PGHOST": "prod.example.com",
        "AWS_SECRET_ACCESS_KEY": "s3cr3t",
        "NODE_ENV": "production",
    }
    for k, v in leaks.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(app_db.subprocess, "run", fake)
    client = app_db.PgClient(AppDbConfig(admin_url=ADMIN))
    step = AppDbConfig(admin_url=ADMIN, seed=[{"run": ["pnpm", "db:seed"]}]).seed
    client.seed("sbt_app_v1", tmp_path, step, tmp_path / "seed.log")
    (env,) = seen
    url = "postgresql://postgres@127.0.0.1:5432/sbt_app_v1"
    assert env.pop("_cwd") == str(tmp_path.resolve())
    assert env["DATABASE_URL"] == url and env["SB_APP_DB_URL"] == url
    assert env["SB_DB_NAME"] == "sbt_app_v1" and env["PGCONNECT_TIMEOUT"] == "10"
    assert env["LANG"] == "en_US.UTF-8" and env["TMPDIR"] == str(tmp_path)
    assert set(env) <= app_db.SEED_ENV_PASS | {
        "DATABASE_URL", "SB_APP_DB_URL", "SB_DB_NAME", "PGCONNECT_TIMEOUT",
    }  # fmt: skip
    for k in leaks:
        if k != "DATABASE_URL":
            assert k not in env, k
    assert not any(v in env.values() for v in leaks.values())
    assert os.environ["DATABASE_URL"].endswith("/jo")  # the daemon's is untouched


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("postgresql://postgres:hunter2@127.0.0.1/postgres", "password"),
        ("postgresql://postgres@127.0.0.1/postgres?password=x", "password"),
        ("postgresql://postgres@staging.example.com/postgres", "local"),
        ("mysql://root@127.0.0.1/x", "postgresql://"),
    ],
)
def test_config_refuses_password_and_remote(url, why):
    with pytest.raises(ValidationError) as exc:
        AppDbConfig(admin_url=url)
    assert why in str(exc.value)
    assert "hunter2" not in str(exc.value)


def test_config_takes_a_socket_dir():
    got = AppDbConfig(admin_url="postgresql://postgres@/postgres?host=/tmp")
    assert got.create_on_start is True


@pytest.mark.parametrize(
    "query",
    [
        "hostaddr=10.0.0.5",  # libpq connects there, whatever host says
        "hostaddr=",
        "%68ostaddr=10.0.0.5",
        "dbname=postgres",  # would override the /sb_* path of a task URL
        "service=staging",
        "options=-c%20search_path%3Devil",
        "sslmode=disable&target_session_attrs=any",
    ],
)
def test_config_refuses_a_query_that_can_redirect(query):
    with pytest.raises(ValidationError) as exc:
        AppDbConfig(admin_url=f"postgresql://postgres@127.0.0.1/postgres?{query}")
    assert "may only carry" in str(exc.value)
    assert "10.0.0.5" not in str(exc.value) and "staging" not in str(exc.value)


def test_config_takes_a_safe_query():
    url = (
        "postgresql://postgres@/postgres?host=/tmp&port=5433&user=postgres"
        "&sslmode=disable&connect_timeout=5&application_name=sb"
    )
    assert AppDbConfig(admin_url=url).admin_url == url


def test_task_url_never_keeps_a_query_dbname():
    # A config that skipped validation still cannot point a task at /postgres.
    cfg = AppDbConfig.model_construct(
        admin_url="postgresql://postgres@/postgres?host=/tmp&%64bname=postgres"
        "&dbname=x&sslmode=disable",
        bin_dir=None,
        create_on_start=True,
    )
    got = app_db.PgClient(cfg).url("sb_app_t_1")
    assert got == "postgresql://postgres@/sb_app_t_1?host=/tmp&sslmode=disable"


def test_pg_tools_do_not_inherit_a_redirecting_environment(monkeypatch):
    seen: dict = {}

    def fake(argv, **kw):
        seen.update(kw["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGDATABASE", "PGHOST"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(app_db.subprocess, "run", fake)
    app_db._run(["psql"], 5)
    assert not {
        "PGHOSTADDR",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGDATABASE",
        "PGHOST",
    } & set(seen)
    assert seen["PGCONNECT_TIMEOUT"] == "10"


def test_psql_argv_is_a_list_with_no_shell(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def run(argv, timeout):
        seen.append(argv)
        return 0, "", ""

    monkeypatch.setattr(app_db, "_run", run)
    client = app_db.PgClient(AppDbConfig(admin_url=ADMIN, bin_dir=str(tmp_path)))
    client.create_from("sb_app_t_1", "sbt_app_v1")
    (argv,) = seen
    assert argv[0] == str(tmp_path / "psql")
    assert argv[1:] == [
        *shlex.split("-X -q -At -v ON_ERROR_STOP=1 -d " + ADMIN),
        "-c",
        'CREATE DATABASE "sb_app_t_1" TEMPLATE "sbt_app_v1"',
    ]
    with pytest.raises(ValueError):
        client.create_from('x"; DROP', "sbt_app_v1")


def test_yaml_example_loads(tmp_path):
    text = (
        "admin_url: postgresql://postgres@127.0.0.1:5432/postgres\n"
        "bin_dir: /opt/homebrew/opt/postgresql@17/bin\n"
        "create_on_start: true\n"
        "seed:\n"
        "  - run: [pnpm, --filter, '@jo/database', db:migrate:deploy]\n"
        "  - run: [pnpm, --filter, '@jo/database-scripts', db:seed]\n"
        "    timeout_seconds: 3600\n"
    )
    got = AppDbConfig(**yaml.safe_load(text))
    assert got.bin_dir.endswith("/bin") and len(got.seed) == 2
    assert got.seed[1].cwd == "." and got.seed[1].timeout_seconds == 3600


@pytest.mark.parametrize(
    "step",
    [
        {"run": "pnpm db:seed"},  # a shell string, not an argv
        {"run": []},
        {"run": ["pnpm"], "cwd": "../outside"},
        {"run": ["pnpm"], "cwd": "/abs"},
        {"run": ["pnpm"], "timeout_seconds": 0},
    ],
)
def test_config_refuses_a_bad_seed_step(step):
    with pytest.raises(ValidationError):
        AppDbConfig(admin_url=ADMIN, seed=[step])
