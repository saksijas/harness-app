"""M4 Task 5: the validation executor, the sandboxed check runners, receipts.

Failure modes pinned here (written before the code):
1. A command that exits 64 is read as a wrapper refusal: infrastructure would
   then hide a candidate failure. Only a non-zero `preflight` (or a launch that
   cannot start, or a refusal before anything runs) is `infra_error`.
2. A command that sleeps past its timeout is not killed with its whole
   process group (a background child survives), or is recorded with an exit
   code instead of `timed_out`. A background child of a command that exited
   normally outlives the validation.
3. 50 MB of output: the log keeps more than 5 MB, `output_bytes`/the hash do
   not cover everything, the daemon buffers it all.
4. A token in the output reaches the stored tail; the hash covers the
   redacted text instead of the raw stream.
5. The check env carries GH_*, GITHUB_*, SWITCHBOARD_*, CLAUDE_CONFIG_DIR,
   CODEX_HOME or the daemon's HOME, in any runner mode (plan review I4).
6. A required failure stops later commands (one correction set must list
   every failure); an infra error does not stop at once.
7. An advisory failure makes the validation `failed`.
8. `commands: []` does not pass, or its digest is not the digest of `[]`.
9. A daemon restart leaves rows `running` forever.
10. The macOS profile: no deny for credential locations, the security
    daemon reachable, an empty deny list rendered as a bare
    `(deny file-read*)` (denies everything), network open without the
    repo's opt-in (M4S Task 9: open at all; tests/test_validation_offline.py),
    a path breaking out of the profile's string syntax.
11. A server (worker_user) without delivery.check_worker_cli falls back to a
    laptop sandbox started as the daemon user (Task 1 review); no sandbox at
    all runs candidate code bare instead of refusing with a fix line.
12. A receipt built from what the command printed rather than what Core
    measured; a receipt hash that cannot be recomputed from its row.
13. A committed symlink as the command's cwd moves it out of the checkout.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from switchboard.config import ValidationConfig
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.core.worktrees import add_detached
from switchboard.runtimes.home_confine import CREDENTIAL_PATHS
from switchboard.workflow import transitions as tr
from switchboard.workflow import validation as v
from tests.fakes.check_runner import DirectCheckRunner
from tests.test_worktrees import git, make_repo

PY = sys.executable
FIXED = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)
darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec")
needs_bwrap = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("bwrap") is None,
    reason="bubblewrap (bwrap) is not installed on this host",
)


class Tick:
    """A monotonic clock that advances 1 s per read: deterministic durations."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


def real_checkout(tmp_path: Path, config=None) -> tuple[Path, str, str]:
    """A real repo with one commit and a detached check checkout of it under
    <worktrees>/app/t_<12 hex>.c1.check. (checkout, head sha, tree sha)."""
    repo = make_repo(tmp_path / "repo")
    (repo.path / "README.md").write_text("hello\n")
    git("add", "README.md", cwd=repo.path)
    git(
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-m",
        "readme",
        cwd=repo.path,
    )
    head = git("rev-parse", "HEAD", cwd=repo.path).strip()
    tree = git("rev-parse", "HEAD^{tree}", cwd=repo.path).strip()
    root = config.settings.worktree_root if config else tmp_path / "worktrees"
    checkout = add_detached(repo, root / "app" / "t_0123456789ab.c1.check", head)
    return checkout, head, tree


@pytest.fixture
def setup(tmp_path):
    # The injected clock: receipts and digests are deterministic.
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


def cfg(*commands: dict, **extra) -> ValidationConfig:
    return ValidationConfig(commands=list(commands), **extra)


async def run(setup, config, runner=None, attempt=1):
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
        runner=runner or DirectCheckRunner(),
        attempt=attempt,
        log_dir=tmp / "logs",
        monotonic=Tick(),
    )


def receipts(core):
    return core.conn.execute(
        "SELECT * FROM validation_receipts ORDER BY validation_id, seq"
    ).fetchall()


async def test_pass_and_deterministic_digest(setup):
    config = cfg({"name": "unit", "run": [PY, "-c", "print('ok')"]})
    a = await run(setup, config)
    assert a.status == "passed" and a.evidence_digest.startswith("sha256:")
    rows = receipts(setup[0])
    assert [r["status"] for r in rows] == ["passed"] and rows[0]["duration_ms"] == 1000
    b = await run(setup, config, attempt=2)
    assert b.evidence_digest == a.evidence_digest  # same facts, same digest
    events = [e["kind"] for e in setup[0].events_for("workflow", setup[1])]
    assert events.count("validation.started") == 2
    assert events.count("validation.receipt") == 2
    assert events.count("validation.finished") == 2


async def test_receipt_is_core_measured_and_recomputable(setup):
    # The command prints something receipt-shaped and exits 1: what it says
    # never reaches the receipt (carry-over 6).
    fake = json.dumps({"exit_code": 0, "status": "passed", "output_bytes": 1})
    code = f"import sys; print({fake!r}); sys.exit(1)"
    a = await run(setup, cfg({"name": "unit", "run": [PY, "-c", code]}))
    assert (a.status, a.failed) == ("failed", ("unit",))
    core, _, _, _, _, head, tree = setup
    row = receipts(core)[0]
    raw = (fake + "\n").encode()
    assert row["exit_code"] == 1 and row["output_bytes"] == len(raw)
    assert row["output_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    receipt = {
        "candidate_sha": head,
        "tree_sha": tree,
        "name": "unit",
        "argv": json.loads(row["argv_json"]),
        "cwd": row["cwd"],
        "required": bool(row["required"]),
        "network": bool(row["network"]),
        "config_digest": v.config_digest(
            cfg({"name": "unit", "run": [PY, "-c", code]})
        ),
        "exit_code": row["exit_code"],
        "timed_out": bool(row["timed_out"]),
        "duration_ms": row["duration_ms"],
        "output_sha256": row["output_sha256"],
        "output_bytes": row["output_bytes"],
        "runner": json.loads(row["runner_json"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
    assert v.receipt_sha256(receipt) == row["receipt_sha256"]
    assert a.evidence_digest == v.evidence_digest([row["receipt_sha256"]])
    assert json.loads(row["runner_json"]) == DirectCheckRunner().describe()


async def test_exit_64_is_a_candidate_failure_not_infra(setup):
    a = await run(
        setup, cfg({"name": "unit", "run": [PY, "-c", "raise SystemExit(64)"]})
    )
    assert (a.status, a.failed, a.infra_reason) == ("failed", ("unit",), None)


async def test_preflight_refusal_is_infra_and_stops(setup):
    config = cfg(
        {"name": "a", "run": [PY, "-c", "1"]}, {"name": "b", "run": [PY, "-c", "1"]}
    )
    a = await run(setup, config, DirectCheckRunner(refuse_preflight="no bwrap"))
    assert (a.status, a.infra_reason, a.evidence_digest) == (
        "infra_error",
        "no bwrap",
        None,
    )
    rows = receipts(setup[0])
    assert [r["status"] for r in rows] == ["infra_error"]  # b never started
    val = setup[0].conn.execute("SELECT * FROM validations").fetchone()
    assert (val["status"], val["evidence_digest"]) == ("infra_error", None)
    assert val["finished_at"] is not None


class Refusing(DirectCheckRunner):
    def launch(self, checkout, cmd):
        raise v.SandboxRefusal("refused before running")


class Unlaunchable(DirectCheckRunner):
    def launch(self, checkout, cmd):
        launch = super().launch(checkout, cmd)
        return v.Launch(["/nonexistent/sandbox"], launch.env, launch.cwd)


@pytest.mark.parametrize(
    ("runner", "needle"),
    [(Refusing(), "refused before running"), (Unlaunchable(), "/nonexistent/sandbox")],
)
async def test_a_launch_that_cannot_run_is_infra(setup, runner, needle):
    config = cfg(
        {"name": "a", "run": [PY, "-c", "1"]}, {"name": "b", "run": [PY, "-c", "1"]}
    )
    a = await run(setup, config, runner)
    assert a.status == "infra_error" and needle in a.infra_reason
    assert [r["status"] for r in receipts(setup[0])] == ["infra_error"]


async def test_all_commands_run_and_advisory_never_fails(setup):
    config = cfg(
        {"name": "unit", "run": [PY, "-c", "raise SystemExit(1)"]},
        {"name": "lint", "run": [PY, "-c", "raise SystemExit(2)"], "required": False},
        {"name": "web", "run": [PY, "-c", "raise SystemExit(3)"]},
    )
    a = await run(setup, config)
    assert (a.status, a.failed, a.advisory_failed) == (
        "failed",
        ("unit", "web"),
        ("lint",),
    )
    assert a.evidence_digest is not None
    only_advisory = cfg(
        {"name": "unit", "run": [PY, "-c", "1"]},
        {"name": "lint", "run": [PY, "-c", "raise SystemExit(2)"], "required": False},
    )
    b = await run(setup, only_advisory, attempt=2)
    assert (b.status, b.failed, b.advisory_failed) == ("passed", (), ("lint",))


async def test_timeout_kills_the_group(setup, tmp_path):
    marker = tmp_path / "child-alive"
    code = (
        f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
        f"'import time; time.sleep(3); open({json.dumps(str(marker))},\"w\")'])"
        "; time.sleep(60)"
    )
    a = await run(
        setup, cfg({"name": "slow", "run": [PY, "-c", code], "timeout_seconds": 1})
    )
    assert a.status == "failed"
    row = receipts(setup[0])[0]
    assert (row["timed_out"], row["exit_code"]) == (1, None)
    await asyncio.sleep(4)
    assert not marker.exists()  # the background child died with the group


async def test_a_background_child_does_not_outlive_its_command(setup, tmp_path):
    marker = tmp_path / "orphan-alive"
    code = (
        f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
        f"'import time; time.sleep(2); open({json.dumps(str(marker))},\"w\")'],"
        f" stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    a = await run(setup, cfg({"name": "bg", "run": [PY, "-c", code]}))
    assert a.status == "passed"
    await asyncio.sleep(3)
    assert not marker.exists()


async def test_big_output_is_capped_hashed_and_redacted(setup):
    code = "import sys; sys.stdout.write('ghp_' + 'A'*36 + '\\n' + 'x'*(50*1024*1024))"
    a = await run(setup, cfg({"name": "noisy", "run": [PY, "-c", code]}))
    row = receipts(setup[0])[0]
    assert row["output_bytes"] > 50 * 1024 * 1024 and "ghp_" not in row["output_tail"]
    assert len(row["output_tail"]) <= v.TAIL_BUFFER
    assert a.status == "passed"
    log = next((setup[3] / "logs").rglob("*.log"))
    # fullaccess fixes: the first 5 MB, redacted (the operator's session
    # reads the log dir)
    assert 5 * 1024 * 1024 - 64 <= log.stat().st_size <= 5 * 1024 * 1024
    assert b"ghp_" not in log.read_bytes()


async def test_a_token_in_the_tail_is_redacted_but_hashed_raw(setup):
    token = "ghp_" + "B" * 36
    anthropic = "sk-ant-" + "c" * 40
    code = f"print('start'); print({token!r}); print('key ' + {anthropic!r})"
    await run(setup, cfg({"name": "leak", "run": [PY, "-c", code]}))
    row = receipts(setup[0])[0]
    assert token not in row["output_tail"] and anthropic not in row["output_tail"]
    assert "start" in row["output_tail"]
    raw = f"start\n{token}\nkey {anthropic}\n".encode()
    assert row["output_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()


async def test_tail_keeps_the_last_200_lines(setup):
    code = "for i in range(1000): print(i)"
    await run(setup, cfg({"name": "lines", "run": [PY, "-c", code]}))
    tail = receipts(setup[0])[0]["output_tail"].splitlines()
    assert tail[0] == "800" and tail[-1] == "999" and len(tail) == v.TAIL_LINES


async def test_empty_command_list_passes(setup):
    a = await run(setup, cfg())
    assert a.status == "passed" and a.evidence_digest == v.evidence_digest([])
    assert receipts(setup[0]) == []


def test_mark_interrupted(setup):
    core, wf, ws, *_ = setup
    with core.tx():
        core.conn.execute(
            "INSERT INTO validations (id, candidate_id, attempt, workspace_id, status,"
            " config_digest, started_at) VALUES ('va_1', 'cd_1', 1, ?, 'running',"
            " 'sha256:x', 'now')",
            (ws,),
        )
        core.conn.execute(
            "INSERT INTO validation_receipts (id, validation_id, seq, name, argv_json,"
            " cwd, required, network, status, started_at) VALUES ('vr_1', 'va_1', 1,"
            " 'unit', '[]', '.', 1, 0, 'running', 'now')"
        )
    assert v.mark_interrupted(core, wf) == ["va_1"]
    row = core.conn.execute(
        "SELECT status, evidence_digest FROM validations"
    ).fetchone()
    assert (row["status"], row["evidence_digest"]) == ("interrupted", None)
    assert receipts(core)[0]["status"] == "interrupted"
    assert v.mark_interrupted(core, wf) == []  # idempotent


# --- check env (plan review I4) ----------------------------------------------

SECRETS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "SWITCHBOARD_TELEGRAM_TOKEN",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
)


def separate_state(config, tmp_path):
    """The state dir away from the checkout (as on every real host)."""
    config.settings.db_path = tmp_path / "state" / "sb.db"


@pytest.mark.parametrize("mode", ["direct", "server", "linux", "macos"])
def test_check_env_never_carries_secrets(monkeypatch, tmp_path, config, mode):
    # Plan review I4: every runner the daemon can use, not only the test fake.
    for name in SECRETS:
        monkeypatch.setenv(name, "leak")
    monkeypatch.setenv("HOME", "/home/daemon")
    separate_state(config, tmp_path)
    checkout = tmp_path / "chk"
    checkout.mkdir()
    spec = v.CommandSpec("unit", ("true",), ".", 10, True, False)
    if mode == "direct":
        runner = DirectCheckRunner()
    else:
        if mode == "server":
            config.settings.delivery.check_worker_cli = Path(
                "/usr/local/bin/check-worker-cli"
            )
        runner = v.SandboxCheckRunner(config, mode=mode)  # builds argv/env only
    for launch in (runner.preflight(checkout, spec), runner.launch(checkout, spec)):
        env = launch.env
        assert not {k for k in env if k.startswith(("GH_", "GITHUB_", "SWITCHBOARD_"))}
        assert "CLAUDE_CONFIG_DIR" not in env and "CODEX_HOME" not in env
        assert env.get("HOME") != "/home/daemon"
        assert "leak" not in json.dumps(launch.argv)
        if mode == "server":  # the sudo hop gets PATH and LANG only
            assert env == {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        else:
            assert env["HOME"].startswith(str(tmp_path))
            # M4 final security review (M10): a macOS launch also carries
            # its process marker (a random id, no secret).
            marker = {"SB_CHECK_ID"} if mode == "macos" else set()
            assert set(env) == {"PATH", "LANG", "CI", "HOME", "TMPDIR"} | marker


def test_server_argv_goes_through_the_hop(tmp_path, config):
    hop = Path("/usr/local/bin/check-worker-cli")
    config.settings.delivery.check_worker_cli = hop
    runner = v.SandboxCheckRunner(config, mode="server")
    # M4S Task 9, a deliberate change: an offline spec and `0` (was a
    # network: true spec and `1`; a network spec is now refused, pinned in
    # tests/test_validation_offline.py).
    spec = v.CommandSpec("deps", ("npm", "ci"), "web", 300, True, False)
    assert runner.launch(tmp_path, spec).argv == [
        str(hop),
        "run",
        str(tmp_path),
        "web",
        "300",
        "0",
        "--",
        "npm",
        "ci",
    ]
    assert runner.preflight(tmp_path, spec).argv[:7] == [
        str(hop),
        "preflight",
        str(tmp_path),
        "web",
        "300",
        "0",
        "--",
    ]
    assert runner.describe()["sandbox"] == "check-worker (bwrap)"


def test_linux_argv_masks_secrets_and_network(tmp_path, config, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".netrc").write_text("machine x password y\n")
    monkeypatch.setenv("HOME", str(home))
    separate_state(config, tmp_path)
    config.settings.db_path.parent.mkdir()
    for account in config.accounts:
        account.config_dir.mkdir()
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="linux")
    argv = runner.launch(
        checkout, v.CommandSpec("u", ("uv", "run", "pytest"), ".", 10, True, False)
    ).argv
    text = " ".join(argv)
    assert argv[0] == "bwrap"
    for needle in (
        "--unshare-net",
        "--clearenv",
        "--die-with-parent",
        "--unshare-pid",
        f"--tmpfs {home / '.ssh'}",
        f"--ro-bind /dev/null {home / '.netrc'}",
        f"--tmpfs {tmp_path / 'ca'}",
        f"--tmpfs {tmp_path / 'state'}",
        f"--bind {checkout} {checkout}",
    ):
        assert needle in text, needle
    # Masks first, the checkout bind after them (a checkout under a masked
    # dir stays visible); the command last.
    assert text.index("--tmpfs " + str(home / ".ssh")) < text.index("--bind ")
    assert argv[-3:] == ["uv", "run", "pytest"]
    # M4S Task 9, a deliberate change: the old linux_network opt-in no
    # longer opens the network (was: `--unshare-net` absent with it); a
    # network command is refused, an offline one keeps `--unshare-net`.
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        runner.launch(
            checkout,
            v.CommandSpec("d", ("true",), ".", 10, True, True, linux_network=True),
        )
    off = runner.launch(
        checkout,
        v.CommandSpec("d", ("true",), ".", 10, True, False, linux_network=True),
    )
    assert "--unshare-net" in off.argv


def test_macos_profile_denies_credentials_and_never_renders_an_empty_rule(
    tmp_path, config
):
    deny = v.macos_deny_read(config)
    home = Path.home()
    for rel in (".ssh", ".config/gh", "Library/Keychains", ".claude", ".codex"):
        assert home / rel in deny, rel
    for rel in CREDENTIAL_PATHS:
        assert home / rel in deny, rel
    assert config.settings.db_path.parent in deny  # the state dir
    for account in config.accounts:
        assert account.config_dir in deny
    text = v.render_macos_profile(tmp_path, deny, network=False)
    assert '(global-name "com.apple.SecurityServer")' in text
    assert '(global-name "com.apple.securityd")' in text
    assert f'(subpath "{home / ".ssh"}")' in text and "(allow network*)" not in text
    assert "@" not in text.replace("@CHECKOUT@", "")  # every slot filled
    bare = v.render_macos_profile(tmp_path, [], network=True)
    assert "(deny file-read*" not in bare and "(allow network*)" in bare


def test_macos_deny_read_adds_real_paths(tmp_path, config):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    config.accounts[0].config_dir = tmp_path / "link"
    deny = v.macos_deny_read(config)
    i = deny.index(tmp_path / "link")
    assert deny[i + 1] == real.resolve()
    assert len(deny) == len(set(deny))


@pytest.mark.parametrize("bad", ["/tmp/a\nb", "/tmp/a\0b"])
def test_macos_profile_refuses_unrenderable_paths(tmp_path, bad):
    with pytest.raises(ValueError):
        v.render_macos_profile(tmp_path, [Path(bad)], network=False)


def test_macos_profile_escapes_quotes(tmp_path):
    text = v.render_macos_profile(tmp_path, [Path('/tmp/a"b\\c')], network=False)
    assert '(subpath "/tmp/a\\"b\\\\c")' in text


def test_macos_network_needs_the_repo_opt_in(tmp_path, config):
    separate_state(config, tmp_path)
    runner = v.SandboxCheckRunner(config, mode="macos")
    net = v.CommandSpec("deps", ("npm", "ci"), ".", 10, True, True)
    # M4S Task 9, a deliberate change: refused with the M4S fix line (was:
    # `macos_network`), and the opt-in no longer opens the network (was:
    # `(allow network*)` with it).
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        runner.preflight(tmp_path, net)
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        runner.launch(tmp_path, net)
    opted_in = v.CommandSpec(
        "deps", ("npm", "ci"), ".", 10, True, True, macos_network=True
    )
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        runner.launch(tmp_path, opted_in)
    offline = v.CommandSpec("unit", ("true",), ".", 10, True, False)
    assert "(allow network*)" not in " ".join(runner.launch(tmp_path, offline).argv)


def test_command_spec_copies_the_repo_opt_in():
    validation = cfg(
        {"name": "deps", "run": ["npm", "ci"], "network": True}, macos_network=True
    )
    spec = v.CommandSpec.from_config(validation.commands[0], validation)
    assert spec == v.CommandSpec("deps", ("npm", "ci"), ".", 1200, True, True, True)


def test_a_cwd_symlink_out_of_the_checkout_is_refused(tmp_path, config):
    separate_state(config, tmp_path)
    checkout = tmp_path / "chk"
    checkout.mkdir()
    (checkout / "sub").symlink_to(tmp_path)
    spec = v.CommandSpec("u", ("true",), "sub", 10, True, False)
    for mode in ("linux", "macos"):
        runner = v.SandboxCheckRunner(config, mode=mode)
        with pytest.raises(v.SandboxRefusal, match="cwd"):
            runner.launch(checkout, spec)


# --- choosing a sandbox (carry-overs 2 and 4) --------------------------------


def test_a_server_without_the_hop_never_gets_a_laptop_sandbox(tmp_path, config):
    config.settings.worker_user = "sbworker"
    assert config.settings.delivery.check_worker_cli is None
    for platform in ("linux", "darwin"):
        problem = v.sandbox_problem(config, platform=platform)
        assert problem and "check_worker_cli" in problem and "fix:" in problem
        assert v.SandboxCheckRunner.for_config(config, platform=platform) is None
    for mode in ("linux", "macos"):
        with pytest.raises(ValueError, match="worker_user"):
            v.SandboxCheckRunner(config, mode=mode)


async def test_no_sandbox_ends_as_infra_error(setup, config):
    config.settings.worker_user = "sbworker"
    runner = v.runner_for(config, platform="linux")
    assert not isinstance(runner, v.SandboxCheckRunner)
    a = await run(setup, cfg({"name": "unit", "run": [PY, "-c", "1"]}), runner)
    assert a.status == "infra_error" and "check_worker_cli" in a.infra_reason


def test_sandbox_problem_per_platform(tmp_path, config, monkeypatch):
    assert "no sandbox for validation on win32" in v.sandbox_problem(
        config, platform="win32"
    )
    monkeypatch.setattr(v.shutil, "which", lambda name: None)
    linux = v.sandbox_problem(config, platform="linux")
    assert linux and "bubblewrap" in linux and "fix:" in linux
    monkeypatch.setattr(v.shutil, "which", lambda name: "/usr/bin/bwrap")
    assert v.sandbox_problem(config, platform="linux") is None
    assert v.SandboxCheckRunner.for_config(config, platform="linux").mode == "linux"
    monkeypatch.setattr(v, "SANDBOX_EXEC", str(tmp_path / "missing"))
    mac = v.sandbox_problem(config, platform="darwin")
    assert mac and "sandbox-exec" in mac and "fix:" in mac
    config.settings.delivery.check_worker_cli = tmp_path / "hop"
    server = v.sandbox_problem(config, platform="linux")
    assert server and "check-worker" in server and "fix:" in server
    (tmp_path / "hop").write_text("#!/bin/sh\n")
    (tmp_path / "hop").chmod(0o755)
    assert v.sandbox_problem(config, platform="linux") is None
    assert v.SandboxCheckRunner.for_config(config, platform="linux").mode == "server"


# --- the real sandboxes ------------------------------------------------------


def mac_runner(config, tmp_path, monkeypatch):
    """A macOS runner whose deny list has a fake home's credentials, the
    accounts and a state dir apart from the checkout."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE\n")
    monkeypatch.setenv("HOME", str(home))
    separate_state(config, tmp_path)
    config.settings.db_path.parent.mkdir()
    config.settings.db_path.write_text("db")
    for account in config.accounts:
        account.config_dir.mkdir()
        (account.config_dir / ".credentials.json").write_text("{}")
    return v.SandboxCheckRunner(config, mode="macos")


@darwin_only
async def test_macos_sandbox_confines_a_real_check(tmp_path, config, monkeypatch):
    runner = mac_runner(config, tmp_path, monkeypatch)
    core = Core(connect(tmp_path / "state" / "db2.sqlite"))
    checkout, head, tree = real_checkout(tmp_path, config)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def accept() -> None:
        with contextlib.suppress(OSError):  # closed when the test ends
            server.accept()

    threading.Thread(target=accept, daemon=True).start()
    # Outside /private/var/folders (where tmp_path lives, and which the
    # profile leaves writable for macOS per-user temp and caches).
    outside = Path(tempfile.mkdtemp(prefix="sb-check-", dir="/private/tmp")) / "out"
    probes = {
        "reads-checkout": ["/bin/cat", "README.md"],
        "writes-checkout": ["/bin/sh", "-c", "echo x > made.txt && echo y > $TMPDIR/t"],
        "ssh": ["/bin/cat", str(tmp_path / "home" / ".ssh" / "id_ed25519")],
        "account": ["/bin/cat", str(tmp_path / "ca" / ".credentials.json")],
        "state": ["/bin/cat", str(config.settings.db_path)],
        "write-out": ["/bin/sh", "-c", f"echo x > {outside}"],
        "net": [
            PY,
            "-I",
            "-c",
            f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)",
        ],
    }
    commands = [{"name": n, "run": argv} for n, argv in probes.items()]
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
            " 'r', ?, '[]', 1, 'frozen', 'now', 'now')",
            (wf, step, head, tree, head, head),
        )
    out = await v.run_validation(
        core,
        wf_id=wf,
        candidate_id="cd_1",
        candidate_sha=head,
        tree_sha=tree,
        checkout=checkout,
        workspace_id=None,
        validation=cfg(*commands),
        runner=runner,
        attempt=1,
        log_dir=tmp_path / "state" / "validation",
    )
    server.close()
    status = {r["name"]: r["status"] for r in receipts(core)}
    assert status == {
        "reads-checkout": "passed",
        "writes-checkout": "passed",
        "ssh": "failed",
        "account": "failed",
        "state": "failed",
        "write-out": "failed",
        "net": "failed",
    }, (status, out)
    assert (checkout / "made.txt").exists() and not outside.exists()
    assert out.status == "failed"
    assert json.loads(receipts(core)[0]["runner_json"])["sandbox"] == "sandbox-exec"


@needs_bwrap
async def test_bwrap_sandbox_confines_a_real_check(tmp_path, config, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE\n")
    monkeypatch.setenv("HOME", str(home))
    separate_state(config, tmp_path)
    config.settings.db_path.parent.mkdir()
    config.settings.db_path.write_text("db")
    runner = v.SandboxCheckRunner(config, mode="linux")
    checkout, _, _ = real_checkout(tmp_path, config)
    pre = runner.preflight(
        checkout, v.CommandSpec("p", ("true",), ".", 10, True, False)
    )
    if subprocess.run(pre.argv, env=pre.env, cwd=pre.cwd).returncode != 0:
        pytest.skip("bwrap cannot create namespaces here (unprivileged userns off)")

    def probe(*argv):
        launch = runner.launch(checkout, v.CommandSpec("p", argv, ".", 10, True, False))
        return subprocess.run(
            launch.argv, env=launch.env, cwd=launch.cwd, capture_output=True, text=True
        )

    assert probe("/bin/cat", "README.md").returncode == 0
    assert probe("/bin/cat", str(home / ".ssh" / "id_ed25519")).returncode != 0
    assert probe("/bin/cat", str(config.settings.db_path)).returncode != 0
    assert probe("/bin/sh", "-c", f"echo x > {tmp_path}/out").returncode != 0
    env = probe("/usr/bin/env").stdout
    assert "GH_" not in env and str(checkout) in env


# --- doctor against this module (carry-over 1) -------------------------------


def test_doctor_judges_the_sandbox_with_the_real_module(tmp_path, config, monkeypatch):
    from switchboard import doctor
    from tests.test_doctor import FakeRunner, by_name, deliver_repo

    deliver_repo(config)

    def sandbox_check(platform):
        checks = doctor.delivery_checks(config, FakeRunner(), platform=platform)
        return by_name(checks)["delivery sandbox"]

    other = sandbox_check("win32")
    assert not other.ok and "no sandbox for validation on win32" in other.detail
    monkeypatch.setattr(v, "SANDBOX_EXEC", sys.executable)
    assert sandbox_check("darwin").ok
    monkeypatch.setattr(v, "SANDBOX_EXEC", str(tmp_path / "missing"))
    mac = sandbox_check("darwin")
    assert not mac.ok and "sandbox-exec" in mac.detail and "fix:" in mac.detail
    # A server whose hop is configured but not installed.
    config.settings.worker_user = "sbworker"
    config.settings.delivery.check_worker_cli = tmp_path / "check-worker-cli"
    server = sandbox_check("linux")
    assert not server.ok and "check-worker-cli" in server.detail


# --- M4 final security review (C1, I4, M10) ------------------------------------
# Failure modes (written before the code):
# C1. A command in the macOS sandbox asks LaunchServices to start an app
#     bundle from the checkout (`open X.app`, `/bin/sh -c open`, a direct
#     LSOpenCFURLRef call, osascript `do shell script`, AppleEvents): launchd
#     starts it outside the sandbox, where it reads the credentials the
#     profile denies and writes anywhere. The profile must refuse the mach
#     services (an allowlist: every other one is denied), AppleEvents and the
#     launcher binaries, and still run ordinary build commands (python, git,
#     node) with and without the network opt-in.
# C1. The network opt-in re-allows LaunchServices (the specific denies must
#     come after every allow: last match wins in SBPL).
# M10. A command that times out leaves a `setsid` child (its own session, so
#     outside the killed process group) running in the sandbox after the
#     validation is over.
# I4. (darwin) `process-info* (target others)` does NOT stop a sandboxed
#     command reading another process's launch environment through
#     sysctl(KERN_PROCARGS2) (probed on macOS 27); the Telegram token is
#     therefore kept out of the daemon's environment with
#     `telegram_token_file`, which the profile denies (test_config/app tests).

ESCAPE_APP_PLIST = (
    '<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE plist PUBLIC '
    '"-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    '<plist version="1.0"><dict><key>CFBundleExecutable</key><string>run</string>'
    "<key>CFBundleIdentifier</key><string>{bundle_id}</string>"
    "<key>CFBundlePackageType</key><string>APPL</string>"
    "<key>LSUIElement</key><true/></dict></plist>"
)
LSOPEN_PY = """\
import ctypes, sys
cs = ctypes.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
    ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
p = sys.argv[1].encode()
url = cf.CFURLCreateFromFileSystemRepresentation(None, p, len(p), True)
cs.LSOpenCFURLRef.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
status = cs.LSOpenCFURLRef(url, None)
print('LSOpenCFURLRef', status)
sys.exit(0 if status == 0 else 1)
"""


def test_macos_profile_hardening_rules(tmp_path):
    """C1, any host: the rendered profile denies every mach service but a
    short allowlist, LaunchServices and AppleEvents explicitly, the
    launcher binaries and other processes' info; the network opt-in adds
    only DNS and certificate services, before the explicit denies."""
    for network in (False, True):
        text = v.render_macos_profile(tmp_path, [], network=network)
        assert "(deny mach-lookup)\n" in text
        assert text.index("(deny mach-lookup)\n") < text.index("(allow mach-lookup")
        verdict = _mach_verdicts(text)
        for name in (
            "com.apple.coreservices.launchservicesd",
            "com.apple.lsd.",
            "com.apple.coreservices.quarantine-resolver",
            "com.apple.pasteboard.1",
            "com.apple.coreservices.appleevents",
            "com.apple.SecurityServer",
            "com.apple.securityd",
        ):
            assert verdict[name] is False, name  # last match wins
        assert '(global-name-prefix "com.apple.lsd.")' in text
        assert "(deny appleevent-send)" in text
        for binary in (
            "/usr/bin/open",
            "/bin/launchctl",
            "/usr/bin/osascript",
            "/usr/bin/automator",
        ):
            assert f'(literal "{binary}")' in text, binary
        assert "(deny process-info* (target others))" in text
        allowed = [n for n, ok in verdict.items() if ok]
        assert not any("launchservices" in n or "lsd" in n for n in allowed), allowed
        assert ("com.apple.mDNSResponder" in allowed) is network
        assert ("(allow network*)" in text) is network


def _mach_verdicts(text: str) -> dict[str, bool]:
    """global-name -> allowed?, by SBPL's last-match rule over the profile's
    top-level mach-lookup forms (a bare `(deny mach-lookup)` denies all)."""
    verdict: dict[str, bool] = {}
    for form in re.split(r"\n(?=\()", text):
        m = re.match(r"\((allow|deny) mach-lookup\b", form)
        if m is None:
            continue
        for name in re.findall(r'\(global-name(?:-prefix)? "([^"]+)"\)', form):
            verdict[name] = m[1] == "allow"
    return verdict


def _escape_app(checkout: Path, marker: Path, secret: Path, bundle_id: str) -> Path:
    """An app bundle committed in the checkout: when anything starts it, it
    copies a credential the profile denies to `marker` (outside every path
    the sandbox may write). Only a process outside the sandbox can do both."""
    app = checkout / "Esc.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_text(
        ESCAPE_APP_PLIST.format(bundle_id=bundle_id)
    )
    run_sh = app / "Contents" / "MacOS" / "run"
    run_sh.write_text(f"#!/bin/sh\n/bin/cat '{secret}' > '{marker}' 2>&1\n")
    run_sh.chmod(0o755)
    return app


async def _mac_validate(
    tmp_path, config, runner, commands, checkout, head, tree, **extra
):
    core = Core(connect(tmp_path / "state" / f"{new_db_name()}.sqlite"))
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
            " 'r', ?, '[]', 1, 'frozen', 'now', 'now')",
            (wf, step, head, tree, head, head),
        )
    out = await v.run_validation(
        core,
        wf_id=wf,
        candidate_id="cd_1",
        candidate_sha=head,
        tree_sha=tree,
        checkout=checkout,
        workspace_id=None,
        validation=cfg(*commands, **extra),
        runner=runner,
        attempt=1,
        log_dir=tmp_path / "state" / "validation",
    )
    rows = receipts(core)
    return out, {r["name"]: r["status"] for r in rows}, rows


_DB_SEQ = iter(range(1, 1000))


def new_db_name() -> str:
    return f"c1_{next(_DB_SEQ)}"


async def _wait_for(path: Path, seconds: float, *, content: str | None = None) -> bool:
    """True once `path` exists; polled until a monotonic deadline (M4L final
    fixes (11): wall time, however slowly the loop runs under load). With
    `content`, once it holds that text: the M4S gate at f770f5e read the
    control's marker after it was created but before the escape wrote it."""
    deadline = time.monotonic() + seconds

    def done() -> bool:
        if not path.exists():
            return False
        return content is None or path.read_text() == content

    while time.monotonic() < deadline:
        if done():
            return True
        await asyncio.sleep(0.1)
    return done()


# M4L final fixes (11): launchd may take long to start the control's app
# when the whole suite loads the Mac; the control waits up to this long (it
# returns as soon as the marker appears).
CONTROL_ESCAPE_SECONDS = 120


@darwin_only
async def test_macos_sandbox_stops_the_launchservices_escape(
    tmp_path, config, monkeypatch
):
    """C1 (the reviewer's probe, secprobe/): every way to have launchd start
    a bundle from the checkout is refused, and nothing outside the sandbox
    ever reads the denied credential. A control run under the pre-fix
    profile proves the probe really escapes on this Mac."""
    runner = mac_runner(config, tmp_path, monkeypatch)
    checkout, head, tree = real_checkout(tmp_path, config)
    secret = tmp_path / "ca" / ".credentials.json"  # denied by the profile
    secret.write_text("TOPSECRET\n")
    outside = Path(tempfile.mkdtemp(prefix="sb-c1-", dir="/private/tmp"))
    marker = outside / "escaped"
    bundle = f"local.switchboard.c1probe.{outside.name.replace('_', '-')}"
    app = _escape_app(checkout, marker, secret, bundle)
    (checkout / "lsopen.py").write_text(LSOPEN_PY)
    probes = {
        "open": ["/usr/bin/open", "-g", "-j", "-n", str(app)],
        "sh-open": ["/bin/sh", "-c", f"open -g -j -n '{app}'"],
        "lsopen": ["/usr/bin/python3", "lsopen.py", str(app)],
        "osascript": [
            "/usr/bin/osascript",
            "-e",
            f"do shell script \"/bin/cat '{secret}' > '{marker}'\"",
        ],
        "tell-finder": [
            "/usr/bin/python3",
            "-c",
            "import subprocess; subprocess.run(['/usr/bin/osascript', '-e', "
            f'\'tell application "Finder" to open POSIX file "{app}"\'])',
        ],
    }
    out, status, _ = await _mac_validate(
        tmp_path,
        config,
        runner,
        [{"name": n, "run": argv, "timeout_seconds": 30} for n, argv in probes.items()],
        checkout,
        head,
        tree,
    )
    assert out.status in ("passed", "failed"), out  # ran, not infra_error
    assert not await _wait_for(marker, 8), (status, marker.read_text())
    # Control: the pre-fix profile (the reviewer's prof.sb) lets the same
    # LSOpenCFURLRef call escape, so the probe above is not vacuous.
    old = PRE_C1_PROFILE.replace("@CHECKOUT@", str(checkout.resolve())).replace(
        "@SECRET@", str(secret.parent.resolve())
    )
    proc = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", old, "/usr/bin/python3", "lsopen.py", str(app)],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert await _wait_for(marker, CONTROL_ESCAPE_SECONDS, content="TOPSECRET\n"), (
        "the control escape did not run"
    )
    assert marker.read_text() == "TOPSECRET\n"


PRE_C1_PROFILE = """\
(version 1)
(allow default)
(deny network*)
(deny file-write*)
(allow file-write* (subpath "@CHECKOUT@") (literal "/dev/null") (literal "/dev/tty")
       (regex #"^/private/var/folders/"))
(deny file-read* (subpath "@SECRET@"))
(allow file-read* (subpath "@CHECKOUT@"))
(deny mach-lookup (global-name "com.apple.SecurityServer")
       (global-name "com.apple.securityd"))
"""


@darwin_only
@pytest.mark.parametrize("network", [False, True])
async def test_macos_sandbox_still_runs_build_commands(
    tmp_path, config, monkeypatch, network
):
    """C1: the hardened profile keeps ordinary build tools working: python
    (pwd lookup, subprocess, ssl import, a temp dir), git status in the
    checkout, cc and node when present.

    M4S Task 9, a deliberate change: `network` now sets only the repo's old
    `macos_network` opt-in (UNUSED); the commands are offline either way
    (was: `network: true` on each command too, run with the network open)."""
    runner = mac_runner(config, tmp_path, monkeypatch)
    checkout, head, tree = real_checkout(tmp_path, config)
    commands = [
        {
            "name": "python",
            "run": [
                "/usr/bin/python3",
                "-c",
                "import os, pwd, ssl, subprocess, tempfile; "
                "pwd.getpwuid(os.getuid()); tempfile.mkdtemp(); "
                "assert subprocess.run(['/usr/bin/true']).returncode == 0",
            ],
        },
        {"name": "git", "run": ["/usr/bin/git", "status", "--short"]},
        {"name": "id", "run": ["/usr/bin/id", "-un"]},
    ]
    if node := shutil.which("node"):
        commands.append({"name": "node", "run": [node, "-e", "console.log(1)"]})
    if Path("/Library/Developer/CommandLineTools/usr/bin/clang").exists():
        (checkout / "m.c").write_text("int main(void){return 0;}\n")
        commands.append(
            {"name": "cc", "run": ["/bin/sh", "-c", "/usr/bin/cc -o m m.c && ./m"]}
        )
    out, status, rows = await _mac_validate(
        tmp_path,
        config,
        runner,
        commands,
        checkout,
        head,
        tree,
        macos_network=network,
    )
    tails = {r["name"]: r["output_tail"] for r in rows}
    assert set(status.values()) == {"passed"}, (status, tails)
    assert out.status == "passed"


@darwin_only
async def test_macos_timeout_kills_a_setsid_child(tmp_path, config, monkeypatch):
    """M10: a command that starts a child in its own session (outside the
    process group the executor kills) and then times out leaves nothing
    running."""
    runner = mac_runner(config, tmp_path, monkeypatch)
    checkout, head, tree = real_checkout(tmp_path, config)
    script = (
        "import os, sys, time\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    open('child.pid', 'w').write(str(os.getpid()))\n"
        "    time.sleep(600)\n"
        "    sys.exit(0)\n"
        "time.sleep(600)\n"
    )
    (checkout / "spawn.py").write_text(script)
    out, status, _ = await _mac_validate(
        tmp_path,
        config,
        runner,
        [
            {
                "name": "spawn",
                "run": ["/usr/bin/python3", "spawn.py"],
                "timeout_seconds": 3,
            }
        ],
        checkout,
        head,
        tree,
    )
    assert status == {"spawn": "failed"}, out
    pid = int((checkout / "child.pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail(f"setsid child {pid} outlived the timed-out validation")


def test_macos_launch_marks_its_processes(tmp_path, config):
    """M10: every macOS launch carries a fresh SB_CHECK_ID, so the executor
    can find the command's escaped children afterwards."""
    separate_state(config, tmp_path)
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="macos")
    spec = v.CommandSpec("unit", ("true",), ".", 10, True, False)
    a, b = runner.launch(checkout, spec), runner.launch(checkout, spec)
    assert a.env["SB_CHECK_ID"] != b.env["SB_CHECK_ID"]
    assert len(a.env["SB_CHECK_ID"]) >= 32


def test_doctor_calls_the_macos_sandbox_best_effort(tmp_path, config, monkeypatch):
    """C1 ruling: macOS validation stays usable, but doctor says it is best
    effort (WARN, still ok) and names the residual risk; Linux does not."""
    from switchboard import doctor
    from tests.test_doctor import FakeRunner, by_name, deliver_repo

    deliver_repo(config)
    monkeypatch.setattr(v, "SANDBOX_EXEC", sys.executable)
    mac = by_name(doctor.delivery_checks(config, FakeRunner(), platform="darwin"))[
        "delivery sandbox"
    ]
    assert mac.ok and mac.warn
    assert "best effort" in mac.detail and "(allow default)" in mac.detail
    assert "Linux" in mac.detail  # where untrusted code should run
    monkeypatch.setattr(v.shutil, "which", lambda name: "/usr/bin/bwrap")
    linux = by_name(doctor.delivery_checks(config, FakeRunner(), platform="linux"))[
        "delivery sandbox"
    ]
    assert linux.ok and not linux.warn


# I3 (written before the code; there is no Linux host here, so argv-level):
# the Linux laptop bwrap leaves the operator's session sockets reachable
# (/run/user/<uid>: the user D-Bus, ssh/gpg agents, podman, systemd --user,
# which can start a unit outside the sandbox), shares SysV IPC with the
# host, and leaves docker.sock (root-equivalent) bound; a `network: true`
# command gets the open network without a per-repo opt-in.
def test_linux_laptop_bwrap_masks_session_sockets_and_ipc(
    tmp_path, config, monkeypatch
):
    separate_state(config, tmp_path)
    run_user = tmp_path / "run" / "user" / "1000"
    run_user.mkdir(parents=True)
    docker = tmp_path / "run" / "docker.sock"
    docker.write_text("")  # a socket on a real host; any existing file here
    var_link = tmp_path / "var-run-docker.sock"
    var_link.symlink_to(docker)  # /var/run -> /run: one mask, the real path
    monkeypatch.setattr(v, "RUN_USER_DIR", str(tmp_path / "run" / "user" / "{uid}"))
    monkeypatch.setattr(v.os, "getuid", lambda: 1000)
    monkeypatch.setattr(
        v, "CONTAINER_SOCKETS", (str(docker), str(var_link), str(tmp_path / "none"))
    )
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="linux")
    for launch in (
        runner.preflight(checkout, v.CommandSpec("u", ("true",), ".", 10, True, False)),
        runner.launch(checkout, v.CommandSpec("u", ("true",), ".", 10, True, False)),
    ):
        argv = launch.argv
        text = " ".join(argv)
        assert "--unshare-ipc" in argv and "--unshare-pid" in argv
        assert f"--tmpfs {run_user}" in text
        assert f"--ro-bind /dev/null {docker}" in text
        assert text.count("/dev/null " + str(docker)) == 1  # deduped
        assert str(tmp_path / "none") not in text
        # masks before the checkout bind, the command last
        assert text.index(f"--tmpfs {run_user}") < text.index("--bind ")


def test_linux_laptop_network_needs_the_repo_opt_in(tmp_path, config):
    separate_state(config, tmp_path)
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="linux")
    net = v.CommandSpec("deps", ("npm", "ci"), ".", 10, True, True)
    # M4S Task 9, a deliberate change: refused with the M4S fix line (was:
    # `linux_network`), with or without the opt-in (was: the opt-in dropped
    # `--unshare-net`), and on the server too (was: `1` passed to the hop).
    for build in (runner.preflight, runner.launch):
        with pytest.raises(v.SandboxRefusal, match="run offline"):
            build(checkout, net)
    opted = v.CommandSpec(
        "deps", ("npm", "ci"), ".", 10, True, True, linux_network=True
    )
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        runner.launch(checkout, opted)
    offline = v.CommandSpec("unit", ("true",), ".", 10, True, False)
    assert "--unshare-net" in runner.launch(checkout, offline).argv
    # the (UNUSED) opt-in is still read per repo from its validation block
    validation = cfg(
        {"name": "deps", "run": ["npm", "ci"], "network": True}, linux_network=True
    )
    spec = v.CommandSpec.from_config(validation.commands[0], validation)
    assert spec.linux_network is True and spec.macos_network is False
    # the server (check-worker) refuses it too
    config.settings.delivery.check_worker_cli = Path("/usr/local/bin/check-worker-cli")
    server = v.SandboxCheckRunner(config, mode="server")
    with pytest.raises(v.SandboxRefusal, match="run offline"):
        server.launch(checkout, net)
    assert server.launch(checkout, offline).argv[5] == "0"


# end M4 final security review (C1, I4, M10)


# M4S final fix B (C2, the Unix-socket DNS bypass), the Linux laptop's
# bubblewrap. Failure modes (written before the code; argv-level, there is
# no Linux host here): (1) `--unshare-net` leaves every Unix socket with a
# filesystem path reachable, so a validation command asks the system D-Bus
# or systemd-resolved (/run/dbus, /run/systemd/resolve) to resolve
# `<data>.attacker.tld`; only /run/user/<uid> was masked; (2) a real
# /var/run directory (not the usual link to /run) keeps its sockets; (3) a
# socket dir outside /run (LXD, Incus) or a docker socket a VM manager puts
# under $HOME (Colima, Lima, Rancher Desktop) stays reachable; (4) a
# symlink in the list is mounted over, or a missing entry breaks the
# command; (5) the masks follow the checkout bind; (6) the list drifts from
# deploy/check-worker's (tests/test_deploy.py pins the two equal).
def test_linux_laptop_bwrap_masks_daemon_socket_dirs(tmp_path, config, monkeypatch):
    separate_state(config, tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    var_run = tmp_path / "var-run"
    var_run.symlink_to(run)
    lxd = tmp_path / "lxd"
    lxd.mkdir()
    afile = tmp_path / "a-file"
    afile.write_text("")
    home = tmp_path / "home"
    (home / ".colima").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        v,
        "SOCKET_DIRS",
        (str(run), str(var_run), str(lxd), str(afile), str(tmp_path / "none")),
    )
    monkeypatch.setattr(v, "HOME_SOCKET_DIRS", (".colima", ".lima"))
    checkout = tmp_path / "chk"
    checkout.mkdir()
    runner = v.SandboxCheckRunner(config, mode="linux")
    spec = v.CommandSpec("u", ("true",), ".", 10, True, False)
    for launch in (runner.preflight(checkout, spec), runner.launch(checkout, spec)):
        text = " ".join(launch.argv)
        for masked in (run, lxd, home / ".colima"):
            assert f"--tmpfs {masked} " in text, masked
            assert text.index(f"--tmpfs {masked} ") < text.index("--bind ")
        for kept in (var_run, afile, tmp_path / "none", home / ".lima"):
            assert f"--tmpfs {kept} " not in text, kept
        assert "--unshare-net" in launch.argv and "--tmpfs /tmp" in text


def test_socket_dirs_cover_run_var_run_and_container_hosts():  # 1-3
    assert v.SOCKET_DIRS[:2] == ("/run", "/var/run")
    for d in ("/var/lib/lxd", "/var/snap/lxd/common/lxd", "/var/lib/incus"):
        assert d in v.SOCKET_DIRS, d
    assert {".colima", ".lima", ".rd"} <= set(v.HOME_SOCKET_DIRS)
    # /run covers /run/user/<uid> and the container sockets I3 masks one by
    # one; those masks stay (they cost nothing).
    assert v.RUN_USER_DIR.startswith("/run/")


# end M4S final fix B
