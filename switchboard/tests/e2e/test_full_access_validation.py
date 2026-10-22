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
"""

import http.server
import os
import sys
import threading
from pathlib import Path

import yaml

from switchboard.config import TELEGRAM_TOKEN_ENV
from switchboard.workflow import intake, records, validation
from tests.e2e.fa_harness import FullAccessWorld
from tests.e2e.m4_harness import QUEUE_FILES, Agents, to_build_gated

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
    def do_GET(self) -> None:  # noqa: N802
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
        assert w.engine.check_runner is None
        # 1. admitted with `network: true`, built, validated unsandboxed
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (full-access validation)")
        a.build(f["build_run"], files=QUEUE_FILES, message="queue: 409")
        a.finish(f["build_run"])
        cand = w.wait(
            lambda: next(
                iter(w.call(records.candidates_of, w.core, w.wf_id)), None
            ),
            "the candidate",
        )
        va = w.wait(
            lambda: next(
                (
                    v
                    for v in w.call(records.validations_of, w.core, cand.id)
                    if v.status != "running"
                ),
                None,
            ),
            "the validation",
            seconds=60,
        )
        receipts = w.call(records.receipts_of, w.core, va.id)
        rows = [[r.name, r.required, r.network, r.status, r.timed_out]
                for r in receipts]  # fmt: skip
        assert va.status == "passed", (va.status, rows)
        assert rows == [
            ["home", True, False, "passed", False],
            ["net", True, True, "passed", False],
            ["slow", False, False, "failed", True],
        ], rows
        runner = [r.runner for r in receipts]
        assert {d["sandbox"] for d in runner} == {"none (full access)"}
        assert all(d["wrapper"] == "none" for d in runner)
        home, secret = seen_home.read_text().split("\n")
        assert home == os.environ["HOME"]
        assert secret in ("", "<unset>") and SECRET not in seen_home.read_text()
        pid = int(child_pid.read_text())
        w.wait(lambda: not alive(pid), "the timed-out command's child gone")
        w.record(
            "1 app (full access): network admitted, no sandbox, the real HOME,"
            " no daemon secret, the timeout's group killed",
            validation=va.status,
            receipts=rows,
            sandbox=sorted({d["sandbox"] for d in runner}),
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
        lib = w.config.repo("lib")
        try:
            intake._check_validation(w.engine, lib)
        except intake.AdmissionRefused as exc:
            refused = exc.reason
        else:  # pragma: no cover - the assertion below names it
            refused = None
        assert refused is not None and "ask for the network" in refused
        intake._check_validation(w.engine, w.config.repo("app"))  # admitted
        w.record(
            "2 lib (full_access: false): sandboxed, network: true refused",
            lib_argv0=Path(argv0).name,
            refused=refused,
        )
    finally:
        w.stop()
        server.shutdown()
    w.write_artifact(ARTIFACT)
