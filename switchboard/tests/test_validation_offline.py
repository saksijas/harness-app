"""M4S Task 9: validation commands always run offline; `network: true` is
refused everywhere (spec §5.7, E4/S6).

Failure modes, written down before the code:
1. Admission lets a repo with a `network: true` command through: on a
   server, on a laptop with the old `macos_network`/`linux_network` opt-in,
   or when the only such command is optional. Or the refusal writes a row,
   or lacks the command names, the repo alias or the fix line.
2. An already-admitted delivery (admitted before the upgrade, or repos.yaml
   edited after admission) reaches validation and the command is launched:
   the runner's `preflight` or `launch` is called for it.
3. A required refused command is sent to the builder as a correction (it
   cannot edit repos.yaml, so a cycle would be burnt for nothing) instead of
   ending the step as `infra_error` with the fix; an optional one blocks the
   validation, or makes the other commands not run, or its receipt claims
   measured facts (an exit code, a receipt hash) it never had.
4. `macos_network: true` / `linux_network: true` still open the network:
   the macOS profile loses `(deny network*)`, the bwrap argv loses
   `--unshare-net`, or the server hop gets `1`. A runner handed a
   `network: true` spec directly builds a launch for it.
5. Config load: an old config with `network: true` or the old opt-in keys
   stops loading (the daemon would not start and doctor could not list the
   repos), or loads silently without naming the repo, the command and the
   fix.
6. `network_commands` misses a command or reorders them.
(check-worker's `network` argument is pinned in tests/test_deploy.py.)
"""

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from switchboard.config import ValidationCommand, ValidationConfig, load_config
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.workflow import intake as i
from switchboard.workflow import transitions as tr
from switchboard.workflow import validation as v
from tests import workflow_fixtures
from tests.fakes.check_runner import DirectCheckRunner
from tests.test_validation import real_checkout, separate_state

world = workflow_fixtures.world

PY = sys.executable
FIXED = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
NET = {"name": "deps", "run": ["npm", "ci"], "network": True}
UNIT = {"name": "unit", "run": [PY, "-c", "print('ok')"]}


def test_the_refusal_text_names_the_fix():
    assert v.NETWORK_REFUSED == (
        "validation commands run offline (M4S); remove `network: true` and make "
        "the check work without the network: commit a lockfile and a vendored "
        "or cached dependency set"
    )


def test_network_commands_lists_every_one_in_order():
    cfg = ValidationConfig(
        commands=[
            {**NET, "name": "b"},
            UNIT,
            {**NET, "name": "a", "required": False},
        ]
    )
    assert v.network_commands(cfg) == ["b", "a"]
    assert v.network_commands(ValidationConfig(commands=[UNIT])) == []
    assert v.network_commands(ValidationConfig()) == []


# --- (1) admission -------------------------------------------------------------


def counts(core):
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("tasks", "workflows", "task_sources", "events", "workflow_steps")
    }


async def admit(world):
    brief = i.FormSource().capture(title="t", repo="app", body="b", now=world.clock())
    return await i.admit_delivery(
        world.engine,
        brief,
        personas=i.DeliveryPersonas(),
        admitted_by="operator",
        via="api",
        start=False,
    )


@pytest.mark.parametrize(
    ("platform", "worker_user", "opt_in"),
    [
        ("linux", "sbworker", {}),  # a server
        ("darwin", None, {"macos_network": True}),  # the old macOS opt-in
        ("linux", None, {"linux_network": True}),  # the old Linux opt-in
        ("darwin", None, {"macos_network": True, "linux_network": True}),
    ],
)
async def test_admission_refuses_network_everywhere(
    world, monkeypatch, platform, worker_user, opt_in
):
    monkeypatch.setattr(i, "PLATFORM", platform)
    monkeypatch.setattr(i.validation, "sandbox_problem", lambda *a, **k: None)
    monkeypatch.setattr(world.config.settings, "worker_user", worker_user)
    cmds = [
        ValidationCommand(**UNIT),
        ValidationCommand(**NET),
        ValidationCommand(name="audit", run=["npm", "audit"], network=True),
    ]
    world.set_repo(validation=ValidationConfig(commands=cmds, **opt_in))
    before = counts(world.core)
    with pytest.raises(i.AdmissionRefused) as got:
        await admit(world)
    assert counts(world.core) == before
    assert got.value.reason == (
        "repo app: validation commands deps, audit ask for the network"
    )
    assert got.value.fix == v.NETWORK_REFUSED


async def test_admission_refuses_an_optional_network_command(world, monkeypatch):
    monkeypatch.setattr(i.validation, "sandbox_problem", lambda *a, **k: None)
    lint = ValidationCommand(**{**NET, "name": "lint", "required": False})
    world.set_repo(validation=ValidationConfig(commands=[lint]))
    with pytest.raises(i.AdmissionRefused, match="lint ask for the network"):
        await admit(world)
    # The same repo without the flag is admitted.
    world.set_repo(validation=ValidationConfig(commands=[ValidationCommand(**UNIT)]))
    assert (await admit(world)).task


# --- (2, 3) the validation step -------------------------------------------------


class Spy(DirectCheckRunner):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, str]] = []

    def preflight(self, checkout, cmd):
        self.seen.append(("preflight", cmd.name))
        return super().preflight(checkout, cmd)

    def launch(self, checkout, cmd):
        self.seen.append(("launch", cmd.name))
        return super().launch(checkout, cmd)


@pytest.fixture
def setup(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"), clock=lambda: FIXED)
    checkout, head, tree = real_checkout(tmp_path)
    task = core.create_task("t", "app", mode="deliver")
    wf = tr.create_workflow(
        core,
        task_id=task.id,
        personas={},
        cycle_cap=5,
        branch="sb/x",
        base_ref="main",
        repo_slug="o/r",
    )
    step = tr.admit(core, wf, by="operator", via="api", start_sha=head, message_id=None)
    with core.tx():
        core.conn.execute(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json, files_changed,"
            " status, created_at, updated_at) VALUES ('cd_1', ?, ?, 1, 'sb/x', ?, ?, ?,"
            " 'refs/remotes/origin/main', ?, '[]', 1, 'frozen', 'now', 'now')",
            (wf, step, head, tree, head, head),
        )
        ws = tr.add_workspace_tx(
            core, task_id=task.id, kind="check", path=str(checkout), candidate_id="cd_1"
        )
    return core, wf, ws, tmp_path, checkout, head, tree


async def run(setup, config, runner):
    core, wf, ws, tmp, checkout, head, tree = setup
    return await v.run_validation(
        core,
        wf_id=wf,
        candidate_id="cd_1",
        candidate_sha=head,
        tree_sha=tree,
        checkout=checkout,
        workspace_id=ws,
        validation=config,
        runner=runner,
        attempt=1,
        log_dir=tmp / "logs",
    )


def rows(core):
    return core.conn.execute(
        "SELECT * FROM validation_receipts ORDER BY validation_id, seq"
    ).fetchall()


async def test_a_required_network_command_is_refused_and_nothing_runs(setup):
    spy = Spy()
    config = ValidationConfig(
        commands=[UNIT, NET], macos_network=True, linux_network=True
    )
    out = await run(setup, config, spy)
    assert spy.seen == []  # not even the offline command's preflight
    assert out.status == "infra_error" and out.evidence_digest is None
    assert out.infra_reason == (
        f"validation commands deps ask for the network; fix: {v.NETWORK_REFUSED}"
    )
    got = rows(setup[0])
    assert [(r["name"], r["status"]) for r in got] == [("deps", "refused")]
    r = got[0]
    assert (r["network"], r["required"], r["exit_code"], r["receipt_sha256"]) == (
        1,
        1,
        None,
        None,
    )
    assert r["output_tail"] == v.NETWORK_REFUSED and r["finished_at"]
    val = setup[0].conn.execute("SELECT * FROM validations").fetchone()
    assert (val["status"], val["evidence_digest"]) == ("infra_error", None)
    events = setup[0].events_for("workflow", setup[1])
    finished = [e for e in events if e["kind"] == "validation.finished"]
    assert len(finished) == 1 and v.NETWORK_REFUSED in finished[0]["reason"]


async def test_an_optional_network_command_is_refused_and_advisory(setup):
    spy = Spy()
    lint = {**NET, "name": "lint", "required": False}
    out = await run(setup, ValidationConfig(commands=[lint, UNIT]), spy)
    assert ("preflight", "lint") not in spy.seen and ("launch", "lint") not in spy.seen
    assert ("launch", "unit") in spy.seen  # the offline command still runs
    assert (out.status, out.failed, out.advisory_failed) == ("passed", (), ("lint",))
    got = rows(setup[0])
    assert [(r["name"], r["status"]) for r in got] == [
        ("lint", "refused"),
        ("unit", "passed"),
    ]
    assert got[0]["receipt_sha256"] is None and got[0]["exit_code"] is None
    assert got[0]["output_tail"] == v.NETWORK_REFUSED
    # The evidence covers what Core measured: the one receipt that ran.
    assert out.evidence_digest == v.evidence_digest([got[1]["receipt_sha256"]])


# --- (4) the runners -------------------------------------------------------------


OFFLINE = v.CommandSpec(
    "unit", ("true",), ".", 10, True, False, macos_network=True, linux_network=True
)
ONLINE = v.CommandSpec(
    "deps", ("npm", "ci"), ".", 10, True, True, macos_network=True, linux_network=True
)


def test_the_old_opt_ins_change_nothing_on_macos(tmp_path, config):
    separate_state(config, tmp_path)
    runner = v.SandboxCheckRunner(config, mode="macos")
    profile = runner.launch(tmp_path, OFFLINE).argv[2]
    assert "(deny network*)" in profile and "(allow network*)" not in profile
    for build in (runner.preflight, runner.launch):
        with pytest.raises(v.SandboxRefusal, match="run offline"):
            build(tmp_path, ONLINE)


def test_the_old_opt_ins_change_nothing_on_linux(tmp_path, config):
    separate_state(config, tmp_path)
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="linux")
    assert "--unshare-net" in runner.launch(checkout, OFFLINE).argv
    assert "--unshare-net" in runner.preflight(checkout, OFFLINE).argv
    for build in (runner.preflight, runner.launch):
        with pytest.raises(v.SandboxRefusal, match="run offline"):
            build(checkout, ONLINE)


def test_the_server_hop_always_gets_network_0(tmp_path, config):
    config.settings.delivery.check_worker_cli = Path("/usr/local/bin/cwc")
    runner = v.SandboxCheckRunner(config, mode="server")
    assert runner.launch(tmp_path, OFFLINE).argv[5:7] == ["0", "--"]
    assert runner.preflight(tmp_path, OFFLINE).argv[5:7] == ["0", "--"]
    for build in (runner.preflight, runner.launch):
        with pytest.raises(v.SandboxRefusal, match="run offline"):
            build(tmp_path, ONLINE)


# --- (5) config load -------------------------------------------------------------


def _write_config(d: Path, repos: str) -> None:
    (d / "switchboard.yaml").write_text(
        "db_path: /var/lib/sb/sb.db\nworktree_root: /var/lib/sb/worktrees\n"
        "tailscale_login: me@example.com\n"
        "full_access: false\n"  # fullaccess: these pin the offline floor
    )
    (d / "accounts.yaml").write_text(
        "accounts:\n  - {alias: claude-a, provider: claude, config_dir: /x/ca}\n"
    )
    (d / "repos.yaml").write_text(repos)


OLD_REPOS = """
repos:
  - alias: app
    path: /srv/app
    validation:
      macos_network: true
      linux_network: true
      commands:
        - {name: unit, run: [uv, run, pytest]}
        - {name: deps, run: [npm, ci], network: true}
  - alias: web
    path: /srv/web
    validation:
      commands:
        - {name: unit, run: [npm, test]}
"""


def test_an_old_config_still_loads_and_names_the_fix(tmp_path, caplog):
    _write_config(tmp_path, OLD_REPOS)
    with caplog.at_level(logging.WARNING, logger="switchboard.config"):
        cfg = load_config(tmp_path)
    app = cfg.repo("app").validation
    assert app.macos_network and app.linux_network  # still readable
    assert app.commands[1].network
    text = caplog.text
    assert "repo 'app': validation commands deps ask for the network" in text
    assert v.NETWORK_REFUSED in text
    assert "validation.macos_network, validation.linux_network" in text
    assert "UNUSED" in text
    assert "'web'" not in text  # an offline repo is not mentioned


def test_a_reload_warns_for_a_new_network_command(tmp_path, caplog):
    _write_config(tmp_path, "repos:\n  - {alias: web, path: /srv/web}\n")
    cfg = load_config(tmp_path)
    (tmp_path / "repos.yaml").write_text(OLD_REPOS.replace("/srv/app", "/srv/app2"))
    with caplog.at_level(logging.WARNING, logger="switchboard.config"):
        cfg.reload_repos()
    assert "repo 'app': validation commands deps ask for the network" in caplog.text
