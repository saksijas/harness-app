"""Full-access validation (t_89d034dd7471): on a full-access repo Core's
validation runs the repo's real commands like the operator would: no
sandbox-exec or bubblewrap, the operator's HOME (pnpm's default store,
docker's config) and the network open, so `network: true` is admitted and
runs. Receipts say plainly that nothing confined the run (`none (full
access)`). A `full_access: false` repo is unchanged: offline in the
sandbox, `network: true` refused at admission.

The real daemon (FullAccessWorld) with NO injected check runner: the
engine picks `validation.runner_for(config, repo=...)` per repo. The
network is a local HTTP server the test starts on 127.0.0.1 (tests never
reach the internet).

Failure modes written down before the code:
1. a full-access repo still sandboxed (argv starts with sandbox-exec or
   bwrap), or its HOME the scratch `.switchboard/home`;
2. `network: true` still refused at admission or in the step;
3. a receipt that claims a sandbox that was not there;
4. a timeout that leaves the command's children running;
5. a daemon secret (SWITCHBOARD_TELEGRAM_TOKEN) reaching the command;
6. a `full_access: false` repo loosened: unsandboxed, or `network: true`
   admitted.

031 Task 14: the commands run through the daemon's `runner_for` and
`execute` as a test helper's checks do (Deliver's validate step ran them
before, and its admission refused a `network: true` command on a sandboxed
repo; Core runs no check for a composed task).
"""

import asyncio
import http.server
import os
import sys
import threading

import yaml

from switchboard.config import TELEGRAM_TOKEN_ENV
from switchboard.workflow import validation
from tests.e2e.fa_harness import FullAccessWorld

ARTIFACT = "full_access_validation"
SECRET = "123456:telegram-secret-for-validation"

HOME_PY = (
    "import os, sys\n"
    "open(sys.argv[1], 'w').write(os.environ['HOME'] + '\\n' + "
    f"os.environ.get({TELEGRAM_TOKEN_ENV!r}, '<unset>'))\n"
)
NET_PY = (
    "import sys, urllib.request\n"
    "body = urllib.request.urlopen(sys.argv[1], timeout=10).read().decode()\n"
    "assert body == 'full access', body\n"
    "print('fetched', body)\n"
)
SLOW_PY = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen(['sleep', '300'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(300)\n"
)


class _Ok(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"full access"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return None


def serve_local() -> tuple[http.server.HTTPServer, str]:
    server = http.server.HTTPServer(("127.0.0.1", 0), _Ok)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/ok"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0): ask ps for its state
    out = os.popen(f"ps -o stat= -p {pid}").read().strip()
    return bool(out) and not out.startswith("Z")


def set_validation(w: FullAccessWorld, alias: str, commands: list[dict]) -> None:
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    for repo in data["repos"]:
        if repo["alias"] == alias:
            repo["validation"] = {"commands": commands}
    path.write_text(yaml.safe_dump(data))


def test_full_access_validation(tmp_path, monkeypatch) -> None:
    server, url = serve_local()
    seen_home, child_pid = tmp_path / "seen_home.txt", tmp_path / "child.pid"
    w = FullAccessWorld(tmp_path, monkeypatch)
    w.check_runner = None  # the daemon's own runner_for, per repo
    monkeypatch.setenv(TELEGRAM_TOKEN_ENV, SECRET)
    py = sys.executable
    set_validation(
        w,
        "app",
        [
            {"name": "home", "run": [py, "-c", HOME_PY, str(seen_home)]},
            {"name": "net", "run": [py, "-c", NET_PY, url], "network": True},
            {"name": "slow", "run": [py, "-c", SLOW_PY, str(child_pid)],
             "timeout_seconds": 2, "required": False},
        ],
    )  # fmt: skip
    set_validation(
        w, "lib", [{"name": "net", "run": [py, "-c", NET_PY, url], "network": True}]
    )
    w.start()
    try:
        # 1. app's commands, `network: true` included, run unsandboxed
        runner = validation.runner_for(w.config, repo="app")
        assert isinstance(runner, validation.FullAccessCheckRunner)
        repo = w.config.repo("app")
        assert repo.validation is not None
        rows, described = [], []
        for c in repo.validation.commands:
            cmd = validation.CommandSpec.from_config(c, repo.validation)
            ran = asyncio.run(
                validation.execute(
                    runner.launch(w.repo_path, cmd), cmd.timeout,
                    tmp_path / f"{cmd.name}.log",
                )
            )  # fmt: skip
            status = "passed" if ran.exit_code == 0 and not ran.timed_out else "failed"
            rows.append([cmd.name, cmd.required, cmd.network, status, ran.timed_out])
            described.append(runner.describe())
        assert rows == [
            ["home", True, False, "passed", False],
            ["net", True, True, "passed", False],
            ["slow", False, False, "failed", True],
        ], rows
        assert {d["sandbox"] for d in described} == {"none (full access)"}
        assert all(d["wrapper"] == "none" for d in described)
        home, secret = seen_home.read_text().split("\n")
        assert home == os.environ["HOME"]
        assert secret in ("", "<unset>") and SECRET not in seen_home.read_text()
        pid = int(child_pid.read_text())
        w.wait(lambda: not alive(pid), "the timed-out command's child gone")
        w.record(
            "1 app (full access): network run, no sandbox, the real HOME,"
            " no daemon secret, the timeout's group killed",
            receipts=rows,
            sandbox=sorted({d["sandbox"] for d in described}),
            home_is_real=True,
            child_alive=alive(pid),
        )

        # 2. lib (full_access: false): the sandbox's argv, network refused
        lib_runner = validation.runner_for(w.config, repo="lib")
        app_runner = validation.runner_for(w.config, repo="app")
        assert isinstance(app_runner, validation.FullAccessCheckRunner)
        cmd = validation.CommandSpec("unit", ("true",), ".", 60, True, False)
        argv0 = lib_runner.launch(w.lib_path, cmd).argv[0]
        assert argv0 in (validation.SANDBOX_EXEC, "bwrap"), argv0
        app_argv = app_runner.launch(w.repo_path, cmd).argv
        assert app_argv[0] not in (validation.SANDBOX_EXEC, "bwrap")
        # a `network: true` command never runs in the sandbox
        net = validation.CommandSpec("net", ("true",), ".", 60, True, True)
        try:
            lib_runner.launch(w.lib_path, net)
        except validation.SandboxRefusal as exc:
            refused = str(exc)
        else:  # pragma: no cover - the assertion below names it
            refused = None
        assert refused is not None
        w.record(
            "2 lib (full_access: false): sandboxed, a network command refused",
            lib_sandboxed=argv0 in (validation.SANDBOX_EXEC, "bwrap"),
            refused=refused,
        )
    finally:
        w.stop()
        server.shutdown()
    w.write_artifact(ARTIFACT)
