"""M4S Task 13: the laptop `.git/config` guard (M4S spec §8, decision S16).

On a laptop (no `worker_user`) a worker may be able to write the repo's
`.git/config` (a Codex run, an approved escape): a `[filter]`, a
`core.sshCommand`, a `core.fsmonitor` or an `include.path` planted there runs
as the operator the next time the daemon's git, or an agent CLI's own `git
status` outside the sandbox, reads it. Core records the sha256 of each repo's
`.git/config`; on a mismatch it refuses with the reason and the fix
`switchboard repo trust-git-config <alias>`. Servers keep `chattr +i` and the
guard stays out of their way.

Failure modes, written down before the code:
(1) laptop: a build run writes `[filter "x"]` (clean/smudge `touch PWNED`)
    into .git/config, and the next daemon `git worktree add` (plan, review
    and check `add_detached`, the build's `ensure_worktree_at`, a manual run's
    `ensure_worktree`) runs it: it must be refused with the trust fix, with no
    PWNED file and no checkout left behind;
(2) the same config also reaches the next agent start in an existing worktree
    (RunManager._start) and a session reopen (RunManager._deliver), because
    the CLI's own git reads it outside the sandbox: both refused, nothing
    claimed, no run row for the refused start; the reopened run fails
    `policy` with the fix and `run.policy_refused`;
(3) a delivery: the first Core git call after the build run is the freeze
    step's `git status` in the build worktree (clean filters run there): the
    step must fail visibly (`freeze_failed`, retry offered), no candidate, no
    PWNED; after the operator removes the planted section the retry freezes
    and validates, and the filter never ran;
(4) after `switchboard repo trust-git-config <alias>` (diff shown, operator
    says yes) the same calls pass: row `operator`, `repo.git_config_trusted`
    in the same transaction; a decline, an EOF or a change while the
    operator reads records nothing; an unknown alias exits 2; on a server it
    says the guard does not apply and records nothing;
(5) the diff comes from the copy Core saved when it recorded the hash
    (content-addressed, never overwritten); without a copy that matches the
    recorded hash the whole file is printed instead;
(6) server mode: a changed config never triggers the guard (no row, no
    hashing refusal) and the planted filter does run there: the control that
    proves (1) bites, since `chattr +i` is the server's control;
(7) `.git/config` replaced by a symlink (even to the trusted bytes), a FIFO
    (no hang), a directory or a file over 1 MiB, or a recorded config that
    disappeared: refused, never read through;
(8) startup (app.build) records a guard for every repo without one
    (`upgrade`, laptop only) exactly once: a second start writes no row and
    no event; a repo whose config cannot be used is skipped and startup goes
    on (the guard refuses it at use);
(9) first use of a repo with no row (added to repos.yaml by hand after
    startup) records `upgrade` and passes;
(10) `repo add` records `repo_add` for the fresh clone (laptop);
(11) `include.path`/`includeIf.*` or `extensions.worktreeConfig` pull config
    from a file the hash does not cover: refused even when the hash matches,
    and trust refuses to record them;
(12) M4's remote-config refusals (M4 final security review M7) still fire on
    a trusted config: trust never whitelists `url.*`/`http.*`/`credential.*`
    and says so before asking;
(13) the config changes between the event-loop guard and the thread's
    `git worktree add`: the thread re-hashes (the hash the loop confirmed is
    passed in) and refuses;
(14) a daemon call site of a worktree creator that does not pass the
    guard's hash (a new caller skipping the guard);
(15) a refusal message that carries config values (a secret into events,
    questions, the API) instead of paths and the alias only;
(16) the dashboard's files panel (`git diff` against the worktree runs clean
    filters) and the API start (a 409, never a 500) after a change.
"""

import ast
import asyncio
import os
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import repo_cli
from switchboard.app import build
from switchboard.cli import main
from switchboard.config import Config, load_config
from switchboard.core import capacity, worktrees
from switchboard.core.repo_registry import add_repo
from switchboard.core.runs import RunManager, RuntimeUnavailable
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from switchboard.workflow import gitops, records
from tests import workflow_fixtures
from tests.test_api_dashboard import H, start
from tests.test_core_steps import OK, approved, cmd, setup
from tests.test_repo_registry import auth_for
from tests.test_repo_registry import world as registry_world
from tests.test_worktrees import git, make_repo

world = workflow_fixtures.world  # the shared delivery fixture (M4 Task 11b)
SRC = Path(worktrees.__file__).resolve().parents[1]  # src/switchboard
FIX = "switchboard repo trust-git-config app"


# --- helpers ------------------------------------------------------------------


def config_path(repo) -> Path:
    return repo.path / ".git" / "config"


def plant_filter(repo, marker: Path) -> None:
    """What a build run could write: a filter driver that runs on checkout
    (smudge) and on `git status`/`git diff` (clean)."""
    with config_path(repo).open("a") as f:
        f.write(
            '[filter "x"]\n'
            f'\tclean = "touch {marker}; cat"\n'
            f'\tsmudge = "touch {marker}; cat"\n'
        )


def attributed_commit(repo) -> str:
    """A commit whose files the filter applies to; returns its SHA."""
    (repo.path / ".gitattributes").write_text("* filter=x\n")
    (repo.path / "a.txt").write_text("a\n")
    git("add", ".", cwd=repo.path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "attrs",
        cwd=repo.path)  # fmt: skip
    return git("rev-parse", "HEAD", cwd=repo.path)


def server(config: Config) -> Config:
    """Server mode as the guard sees it (worker_user set)."""
    s = config.settings.model_copy(update={"worker_user": "sbworker"})
    return config.model_copy(update={"settings": s})


def guard_rows(core: Core) -> list[tuple[str, str, str]]:
    return [
        (r["repo"], r["git_config_sha256"], r["recorded_by"])
        for r in core.conn.execute("SELECT * FROM repo_guards ORDER BY repo").fetchall()
    ]


def guard_events(core: Core, alias: str = "app") -> list[dict]:
    return core.events_for("repo_guard", alias)


class Asked:
    """The operator at the trust prompt."""

    def __init__(self, *answers: str, before=None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.before = before

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.before is not None:
            self.before()
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


def trust(config, core, ask, alias="app") -> tuple[int, str, str]:
    out, err = [], []
    code = repo_cli.trust_git_config(
        config,
        core,
        alias,
        ask=ask,
        out=lambda s: out.append(s),
        err=lambda s: err.append(s),
    )
    return code, "\n".join(out), "\n".join(err)


@pytest.fixture
def laptop(config):
    make_repo(config.repos[0].path)
    repo = config.repos[0]
    core = Core(connect(config.settings.db_path))
    return repo, core


# --- (1), (13), (15): worktree adds -----------------------------------------


async def test_a_planted_filter_refuses_every_worktree_add_and_never_runs(
    tmp_path, config, laptop
):
    repo, core = laptop
    sha = attributed_commit(repo)
    recorded = await worktrees.guard_git_config(core, repo, config)
    assert recorded == worktrees.git_config_sha256(repo.path / ".git")
    marker = tmp_path / "PWNED"
    plant_filter(repo, marker)

    with pytest.raises(worktrees.GitConfigRefused) as refused:
        await worktrees.guard_git_config(core, repo, config)
    text = str(refused.value)
    assert "changed since Switchboard recorded it" in text
    assert str(repo.path) in text and text.endswith(f"`{FIX}`")
    assert f"git -C {repo.path} config --list --show-origin" in text
    assert "touch" not in text and str(marker) not in text  # (15) no value
    assert isinstance(refused.value, worktrees.WorktreeError)  # plan interface

    # The thread side: every creator re-hashes before git runs at all.
    wt = tmp_path / "wt"
    calls = {
        "add_detached": lambda: worktrees.add_detached(
            repo, wt / "x", sha, git_config=recorded
        ),
        "ensure_worktree_at": lambda: worktrees.ensure_worktree_at(
            repo, wt, "t_1", sha, git_config=recorded
        ),
        "ensure_worktree": lambda: worktrees.ensure_worktree(
            repo, wt, "t_2", git_config=recorded
        ),
    }
    for name, call in calls.items():
        with pytest.raises(worktrees.GitConfigRefused, match="trust-git-config"):
            call()
        assert not marker.exists(), f"{name} ran the planted filter"
    assert not (wt / "x").exists() and not (wt / "app").exists()
    assert "sb/t_1" not in git("branch", "--list", cwd=repo.path)
    assert guard_rows(core) == [("app", recorded, "upgrade")]  # unchanged


async def test_a_change_between_the_loop_guard_and_the_add_is_refused(
    tmp_path, config, laptop
):
    # (13) the event loop confirmed the hash; a worker writes before the
    # thread's `git worktree add` runs.
    repo, core = laptop
    sha = attributed_commit(repo)
    confirmed = await worktrees.guard_git_config(core, repo, config)
    marker = tmp_path / "PWNED"
    plant_filter(repo, marker)
    with pytest.raises(worktrees.GitConfigRefused):
        await asyncio.to_thread(
            worktrees.add_detached, repo, tmp_path / "wt" / "c", sha,
            git_config=confirmed,
        )  # fmt: skip
    assert not marker.exists() and not (tmp_path / "wt" / "c").exists()


async def test_server_mode_skips_the_guard_and_the_filter_runs_there(
    tmp_path, config, laptop
):
    # (6) the control: without the guard the planted filter does run on a
    # checkout. Servers rely on chattr +i (doctor), so the guard is a no-op.
    repo, core = laptop
    sha = attributed_commit(repo)
    srv = server(config)
    marker = tmp_path / "PWNED"
    plant_filter(repo, marker)
    assert await worktrees.guard_git_config(core, repo, srv) is None
    assert worktrees.git_config_problem(core, repo, srv) is None
    assert guard_rows(core) == [] and guard_events(core) == []
    worktrees.add_detached(repo, tmp_path / "wt" / "c", sha, git_config=None)
    assert marker.exists()  # the filter ran: what the laptop guard prevents
    assert worktrees.record_missing_guards(core, srv) == []
    assert guard_rows(core) == []


# --- (7): the file itself -----------------------------------------------------


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "huge", "gone"])
async def test_a_config_that_is_not_a_plain_small_file_is_refused(
    tmp_path, config, laptop, kind
):
    repo, core = laptop
    recorded = await worktrees.guard_git_config(core, repo, config)
    cfg = config_path(repo)
    trusted_bytes = cfg.read_bytes()
    cfg.rename(tmp_path / "moved-config")
    if kind == "symlink":  # even to a file with exactly the trusted bytes
        (tmp_path / "copy").write_bytes(trusted_bytes)
        cfg.symlink_to(tmp_path / "copy")
    elif kind == "fifo":
        os.mkfifo(cfg)
    elif kind == "directory":
        cfg.mkdir()
    elif kind == "huge":
        cfg.write_bytes(trusted_bytes + b"#" * (1 << 20))
    with pytest.raises(worktrees.GitConfigRefused) as refused:
        await worktrees.guard_git_config(core, repo, config)
    assert FIX in str(refused.value)
    problem = worktrees.git_config_problem(core, repo, config)
    assert problem is not None and FIX in problem
    with pytest.raises(worktrees.WorktreeError):
        worktrees.check_git_config(repo, recorded)
    if kind != "gone":
        with pytest.raises(worktrees.WorktreeError):
            worktrees.git_config_sha256(repo.path / ".git")
    assert guard_rows(core) == [("app", recorded, "upgrade")]


async def test_a_repo_without_a_git_config_and_no_record_is_left_alone(
    tmp_path, config
):
    # Not a repository (fakes; every git call fails anyway): nothing to
    # guard, nothing recorded, no refusal.
    config.repos[0].path.mkdir()
    core = Core(connect(config.settings.db_path))
    assert await worktrees.guard_git_config(core, config.repos[0], config) is None
    assert guard_rows(core) == []


# --- (11): settings from files the hash does not cover -----------------------


@pytest.mark.parametrize(
    "key,value,needle",
    [
        ("include.path", "info/extra", "include"),
        ("includeIf.gitdir:/.path", "info/extra", "include"),
        ("extensions.worktreeConfig", "true", "worktreeConfig"),
    ],
)
async def test_includes_and_worktree_config_are_refused_even_when_trusted(
    tmp_path, config, laptop, key, value, needle
):
    repo, core = laptop
    git("config", key, value, cwd=repo.path)
    sha = worktrees.git_config_sha256(repo.path / ".git")
    # Recorded as it is now (the upgrade would): the hash matches...
    assert worktrees.record_git_config(core, "app", sha, "upgrade")
    # ...and it is still refused: the included file is not hashed.
    with pytest.raises(worktrees.GitConfigRefused, match=needle) as refused:
        await worktrees.guard_git_config(core, repo, config)
    assert FIX in str(refused.value)
    # Trust refuses to record it (nothing asked, nothing written).
    ask = Asked("y")
    code, _, err = trust(config, core, ask)
    assert code == 1 and needle in err and ask.prompts == []
    assert guard_rows(core) == [("app", sha, "upgrade")]


# --- (8), (9), (10): when guards are recorded --------------------------------


def test_startup_records_every_repo_once_on_a_laptop(tmp_path, config, caplog):
    make_repo(config.repos[0].path)
    broken = make_repo(tmp_path / "broken")
    broken = broken.model_copy(update={"alias": "broken"})
    real = config_path(broken)
    real.rename(tmp_path / "broken-config")
    real.symlink_to(tmp_path / "broken-config")
    config.repos.append(broken)
    build(config, runtimes={"claude": FakeRuntime()})
    core = Core(connect(config.settings.db_path))
    sha = worktrees.git_config_sha256(config.repos[0].path / ".git")
    assert guard_rows(core) == [("app", sha, "upgrade")]  # broken: skipped
    assert "broken" in caplog.text and "symbolic link" in caplog.text
    (event,) = guard_events(core)
    assert event["kind"] == "repo.git_config_trusted"
    assert (event["repo"], event["sha256"], event["by"], event["previous"]) == (
        "app", sha, "upgrade", None,
    )  # fmt: skip
    # A second start writes nothing, even after the config changed (that
    # is the guard's to refuse, not the upgrade's to record).
    git("config", "user.name", "someone", cwd=config.repos[0].path)
    build(config, runtimes={"claude": FakeRuntime()})
    assert guard_rows(core) == [("app", sha, "upgrade")]
    assert len(guard_events(core)) == 1
    # The trusted copy the diff will use (5).
    copy = worktrees.trusted_copy(config, sha)
    assert copy is not None and b"[core]" in copy


async def test_first_use_of_a_repo_without_a_row_records_upgrade(config, laptop):
    repo, core = laptop
    sha = await worktrees.guard_git_config(core, repo, config)
    assert guard_rows(core) == [("app", sha, "upgrade")]
    assert [e["by"] for e in guard_events(core)] == ["upgrade"]
    assert await worktrees.guard_git_config(core, repo, config) == sha  # again
    assert len(guard_events(core)) == 1
    assert worktrees.git_config_problem(core, repo, config) is None


async def test_repo_add_records_the_fresh_clone(tmp_path, monkeypatch):
    config, _ = registry_world(tmp_path, monkeypatch)
    core = Core(connect(config.settings.db_path))
    result = await add_repo(config, auth_for(tmp_path), "octo/app", core=core)
    sha = worktrees.git_config_sha256(result.repo.path / ".git")
    assert guard_rows(core) == [("app", sha, "repo_add")]
    assert [e["by"] for e in guard_events(core)] == ["repo_add"]
    assert worktrees.trusted_copy(config, sha) == config_path(result.repo).read_bytes()
    # The repo events the add-status API reads are unchanged.
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds == ["repo.clone_started", "repo.added"]


# --- (4), (5), (12): trust-git-config ------------------------------------------


async def test_trust_shows_the_diff_and_records_only_after_yes(
    tmp_path, config, laptop
):
    repo, core = laptop
    first = await worktrees.guard_git_config(core, repo, config)
    with config_path(repo).open("a") as f:
        f.write("[user]\n\tname = operator\n")
    now = worktrees.git_config_sha256(repo.path / ".git")

    for ask in (Asked("n"), Asked(), Asked("")):  # no, EOF, just Enter
        code, out, _ = trust(config, core, ask)
        assert code == 1 and len(ask.prompts) == 1
        assert "--- trusted" in out and "+++ now" in out
        assert "+[user]" in out and "+\tname = operator" in out
        assert guard_rows(core) == [("app", first, "upgrade")]
    with pytest.raises(worktrees.GitConfigRefused):
        await worktrees.guard_git_config(core, repo, config)

    code, out, _ = trust(config, core, Asked("y"))
    assert code == 0 and "trusted" in out
    assert guard_rows(core) == [("app", now, "operator")]
    last = guard_events(core)[-1]
    assert (last["kind"], last["by"], last["sha256"], last["previous"]) == (
        "repo.git_config_trusted", "operator", now, first,
    )  # fmt: skip
    # The same calls pass now.
    assert await worktrees.guard_git_config(core, repo, config) == now
    worktrees.add_detached(
        repo, tmp_path / "wt" / "ok", git("rev-parse", "HEAD", cwd=repo.path),
        git_config=now,
    )  # fmt: skip
    assert (tmp_path / "wt" / "ok").is_dir()
    # Trusting again is a no-op that says so.
    code, out, _ = trust(config, core, Asked("y"))
    assert code == 0 and "nothing to do" in out
    assert len(guard_events(core)) == 2
    # Both copies are kept (never overwritten): the diff can go back.
    assert worktrees.trusted_copy(config, first) is not None
    assert worktrees.trusted_copy(config, now) is not None


async def test_trust_without_a_saved_copy_prints_the_whole_file(config, laptop):
    repo, core = laptop
    old = worktrees.git_config_sha256(repo.path / ".git")
    # A row without a copy (an older record, or the copy could not be saved).
    assert worktrees.record_git_config(core, "app", old, "upgrade")
    with config_path(repo).open("a") as f:
        f.write("[user]\n\tname = operator\n")
    code, out, _ = trust(config, core, Asked("y"))
    assert code == 0
    assert "no saved copy" in out
    assert config_path(repo).read_text() in out
    assert guard_rows(core)[0][2] == "operator"


async def test_trust_refuses_a_tampered_copy_and_shows_the_whole_file(config, laptop):
    repo, core = laptop
    first = await worktrees.guard_git_config(core, repo, config)
    copy = worktrees.trusted_copy_dir(config) / f"{first}.config"
    copy.write_bytes(b"[core]\n\tbare = false\n")  # no longer matches its name
    assert worktrees.trusted_copy(config, first) is None
    git("config", "user.name", "operator", cwd=repo.path)
    code, out, _ = trust(config, core, Asked("n"))
    assert code == 1 and "no saved copy" in out and "--- trusted" not in out


async def test_trust_refuses_unknown_alias_server_mode_and_a_change_while_reading(
    tmp_path, config, laptop
):
    repo, core = laptop
    first = await worktrees.guard_git_config(core, repo, config)
    code, _, err = trust(config, core, Asked("y"), alias="nope")
    assert code == 2 and "unknown repo: nope" in err
    git("config", "user.name", "operator", cwd=repo.path)
    ask = Asked("y")
    code, _, err = trust(server(config), core, ask)
    assert code == 2 and "chattr +i" in err and ask.prompts == []
    # A second change while the operator reads the diff: nothing recorded.
    sneak = Asked("y", before=lambda: plant_filter(repo, tmp_path / "PWNED"))
    code, _, err = trust(config, core, sneak)
    assert code == 1 and "changed while" in err
    assert guard_rows(core) == [("app", first, "upgrade")]


async def test_trust_never_whitelists_remote_steering_keys(config, laptop):
    # (12) M7 still refuses fetch and push on a trusted config with url.*.
    repo, core = laptop
    await worktrees.guard_git_config(core, repo, config)
    git("config", "url.https://evil.example/.insteadOf", "https://github.com/",
        cwd=repo.path)  # fmt: skip
    code, out, _ = trust(config, core, Asked("y"))
    assert code == 0
    assert "still refuse" in out and "url.https://evil.example/.insteadof" in out
    now = await worktrees.guard_git_config(core, repo, config)
    assert guard_rows(core) == [("app", now, "operator")]
    problem = gitops.remote_config_problem(repo)
    assert problem is not None and "url.https://evil.example/.insteadof" in problem
    with pytest.raises(worktrees.WorktreeError, match="refusing git fetch"):
        gitops._remote(None, repo, ["fetch"])  # type: ignore[arg-type]


def test_the_cli_command(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump({
        "db_path": str(tmp_path / "state" / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com"}))  # fmt: skip
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": []}))
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": [
        {"alias": "app", "path": str(tmp_path / "repo")}]}))  # fmt: skip
    repo = make_repo(tmp_path / "repo")
    (tmp_path / "state").mkdir()
    # No row yet: the whole file, then a no from stdin.
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("n\n"))
    assert main(["repo", "trust-git-config", "app", "--config", str(cfg)]) == 1
    assert "[core]" in capsys.readouterr().out
    core = Core(connect(tmp_path / "state" / "sb.db"))
    assert guard_rows(core) == []
    assert main(["repo", "trust-git-config", "app", "--yes", "--config", str(cfg)]) == 0
    sha = worktrees.git_config_sha256(repo.path / ".git")
    assert guard_rows(core) == [("app", sha, "operator")]
    assert main(["repo", "trust-git-config", "nope", "--config", str(cfg)]) == 2
    assert load_config(cfg).repos[0].alias == "app"  # config untouched


# --- (2), (16): agent starts, session reopens, the API ------------------------


async def test_agent_starts_and_session_reopens_are_refused_after_a_change(
    tmp_path, harness, config
):
    core, manager, fake = harness.core, harness.manager, harness.fake
    run = await manager.start_task(core.create_task("A", "app").id)
    assert run is not None and run.status == "running"
    sha = worktrees.guard_row(core, "app").sha256
    marker = tmp_path / "PWNED"
    plant_filter(config.repos[0], marker)

    # A new agent start: refused before any claim, worktree or run.
    second = core.create_task("B", "app")
    with pytest.raises(RuntimeUnavailable) as refused:
        await manager.start_task(second.id)
    assert FIX in str(refused.value)
    assert [r.id for r in core.list_runs() if r.task_id == second.id] == []
    assert core.held_reservation(second.id) is None
    assert not (config.settings.worktree_root / "app" / second.id).exists()

    # A reopen of the first run's session (its CLI process is gone).
    await fake.close(run.id)
    await manager.send(run.id, "go on")
    assert fake.resumed == []
    q = core.pending_question_for(run.id)
    assert q is not None and q.body["error_kind"] == "policy"
    assert FIX in q.body["detail"]
    refusals = [
        e for e in core.events_for("run", run.id) if e["kind"] == "run.policy_refused"
    ]
    assert [(e["policy"], FIX in e["reason"]) for e in refusals] == [
        ("git_config", True)
    ]
    assert not marker.exists()
    assert guard_rows(core) == [("app", sha, "upgrade")]


@pytest.fixture
def api_env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core


def test_the_files_panel_and_the_api_start_after_a_change(tmp_path, config, api_env):
    client, core = api_env
    tid, run_id = start(client)
    worktree = Path(core.get_task(tid).worktree)
    (worktree / ".gitattributes").write_text("* filter=x\n")
    marker = tmp_path / "PWNED"
    plant_filter(config.repos[0], marker)
    files = client.get(f"/api/runs/{run_id}/files", headers=H)
    assert files.status_code == 200 and FIX in files.json()["error"]
    assert not marker.exists()  # `git diff` against the worktree never ran
    r = client.post(
        "/api/tasks", headers=H, json={"title": "B", "repo": "app", "start": True}
    )
    assert r.status_code == 409 and FIX in r.json()["detail"]  # never a 500


# --- (3): a delivery ------------------------------------------------------------


async def test_a_delivery_freeze_is_refused_visibly_and_no_filter_runs(world):
    setup(world, cmd("ok", OK))
    d, build_step = await approved(world)
    marker = world.tmp / "PWNED"
    # The build run commits files the filter applies to, then writes the
    # filter into the repo's .git/config (a laptop Codex run could).
    world.agent.commit(build_step.id, ".gitattributes", "* filter=x\n", "attrs")
    world.agent.commit(build_step.id, "src/health.py", "OK = 200\n", "health")
    plant_filter(world.repo, marker)
    world.agent.write_build(build_step.id)
    await world.agent.finish(build_step.id)

    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "freeze_failed" and FIX in q.body["detail"]
    assert "retry_step" in q.body["actions"]
    failed = world.step(q.step_id)
    assert (failed.kind, failed.state) == ("freeze", "failed")
    assert records.candidates_of(world.core, d.wf_id) == []
    assert not marker.exists()

    # The operator looks: the diff names the planted lines; they decline.
    code, out, _ = trust(world.config, world.core, Asked("n"))
    assert code == 1 and '+[filter "x"]' in out
    # They remove it (git restores the recorded bytes exactly) and retry.
    git("config", "--remove-section", "filter.x", cwd=world.repo.path)
    await world.answer(q.id, {"action": "retry_step", "note": "filter removed"})
    assert len(records.candidates_of(world.core, d.wf_id)) == 1
    kinds = [s.kind for s in world.steps(d.wf_id)]
    assert kinds.count("freeze") == 2 and "validate" in kinds
    assert world.open_step(d.wf_id).kind == "review"  # checked out, reviewed
    assert not marker.exists()  # the filter never ran, at freeze or checkout


# --- (14): every daemon worktree add passes the guard's hash -------------------


CREATORS = {"add_detached", "ensure_worktree_at", "ensure_worktree", "_fresh_detached"}


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def test_every_daemon_worktree_add_passes_the_guard_hash():
    missing: list[str] = []
    seen = 0
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _name(node.func)
            if target == "to_thread" and node.args:  # asyncio.to_thread(f, ...)
                target = _name(node.args[0])
            if target not in CREATORS:
                continue
            seen += 1
            if not any(k.arg == "git_config" for k in node.keywords):
                missing.append(f"{path.relative_to(SRC)}:{node.lineno} {target}")
    assert seen >= 7  # plan, build, review, check, stack review, manual, inner
    assert missing == []


def test_the_guard_never_runs_git_through_a_planted_include(tmp_path, config):
    # git's own reading of the config (for the include and worktreeConfig
    # checks) is `--file` without includes: a planted include target that
    # would define a filter is never followed by the guard itself.
    repo = make_repo(config.repos[0].path)
    marker = tmp_path / "PWNED"
    extra = repo.path / ".git" / "info" / "extra"
    extra.parent.mkdir(exist_ok=True)
    extra.write_text(f'[core]\n\tfsmonitor = "touch {marker}; false"\n')
    git("config", "include.path", "info/extra", cwd=repo.path)
    core = Core(connect(config.settings.db_path))
    with pytest.raises(worktrees.GitConfigRefused):
        asyncio.run(worktrees.guard_git_config(core, repo, config))
    assert not marker.exists()
