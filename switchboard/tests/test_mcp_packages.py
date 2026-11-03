"""049 Task 4: installing npm and PyPI servers to a fixed path.

Failure modes, written before the code:
1. npm runs a package's install scripts (`--ignore-scripts` missing);
2. the pinned command is a launcher, a relative path or a script outside the
   package (a `bin` of `../../x`);
3. no version given and none pinned, so a later start runs other code;
4. a failed install is reported as a success;
5. the package dir lands under an agent-writable root (it would not pin).
No network: a fake runner records argv and writes the files npm/uv would.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from switchboard.core import mcp_packages as mp
from switchboard.core.mcp_pins import forbidden_roots, hash_files


@pytest.fixture
def tools(tmp_path, monkeypatch):
    bindir = tmp_path / "usr" / "bin"
    bindir.mkdir(parents=True)
    for name in ("npm", "node", "uv"):
        (bindir / name).write_text("#!/bin/sh\n")
    monkeypatch.setattr(mp.shutil, "which", lambda n: str(bindir / n))
    return bindir


class FakeRunner:
    def __init__(self, bin_field=None, code=0, version="9.9.9", entry="sentry-mcp"):
        self.calls: list[list[str]] = []
        self.bin_field = (
            bin_field if bin_field is not None else {"sentry-mcp": "dist/index.js"}
        )
        self.code = code
        self.version = version
        self.entry = entry

    async def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        name = Path(argv[0]).name
        if self.code:
            return self.code, "lots of output\nnpm ERR! 404 not found\n"
        if name == "npm" and argv[1] == "view":
            return 0, f"{self.version}\n"
        if name == "npm" and argv[1] == "install":
            prefix = Path(argv[argv.index("--prefix") + 1])
            pkg = argv[-1].rsplit("@", 1)[0]
            pdir = prefix / "node_modules" / pkg
            (pdir / "dist").mkdir(parents=True)
            (pdir / "dist" / "index.js").write_text("console.log(1)\n")
            (pdir / "package.json").write_text(json.dumps({"bin": self.bin_field}))
        if name == "uv" and argv[1] == "pip":
            py = Path(argv[argv.index("--python") + 1])
            py.parent.mkdir(parents=True, exist_ok=True)
            (py.parent / self.entry).write_text("#!/usr/bin/env python\n")
        return 0, ""


def run(coro):
    return asyncio.run(coro)


def test_npm_argv_ignore_scripts(config, tools):
    runner = FakeRunner()
    pkg = {
        "manager": "npm",
        "package": "@sentry/mcp-server",
        "version": "1.2.3",
        "args": ["--stdio"],
    }
    out, d = run(
        mp.install(config, "mi_1", "sentry", pkg, runner=runner, env={"T": "v"})
    )
    (argv,) = runner.calls
    target = config.settings.mcp_packages_dir / "sentry-mi_1"
    assert argv == [
        str(tools / "npm"), "install", "--ignore-scripts", "--no-audit", "--no-fund",
        "--prefix", str(target), "@sentry/mcp-server@1.2.3",
    ]  # fmt: skip
    assert out["dir"] == str(target) and out["version"] == "1.2.3"
    assert d.command == str(tools / "node")
    script = target / "node_modules" / "@sentry" / "mcp-server" / "dist" / "index.js"
    assert d.args == (str(script.resolve()), "--stdio")
    assert d.env == {"T": "v"}


def test_npm_bin_resolution(config, tools):
    pkg = {"manager": "npm", "package": "sentry-mcp", "version": "1.0.0", "args": []}
    _, d = run(
        mp.install(
            config, "mi_a", "s", pkg, runner=FakeRunner(bin_field="dist/index.js")
        )
    )
    assert d.args[0].endswith("dist/index.js")
    many = {"other": "dist/index.js", "sentry-mcp": "dist/index.js"}
    _, d = run(mp.install(config, "mi_b", "s", pkg, runner=FakeRunner(bin_field=many)))
    assert d.args[0].endswith("dist/index.js")
    with pytest.raises(mp.PackageError, match="several commands"):
        run(
            mp.install(
                config,
                "mi_c",
                "s",
                pkg,
                runner=FakeRunner(bin_field={"a": "x", "b": "y"}),
            )
        )
    with pytest.raises(mp.PackageError, match="inside the package"):
        run(
            mp.install(
                config,
                "mi_d",
                "s",
                pkg,
                runner=FakeRunner(bin_field="../../../../etc/hosts"),
            )
        )


def test_pypi_argv_and_entry(config, tools):
    runner = FakeRunner()
    pkg = {
        "manager": "pypi",
        "package": "sentry-tools",
        "version": "2.0",
        "entry": "sentry-mcp",
        "args": ["-v"],
    }
    out, d = run(mp.install(config, "mi_1", "sentry", pkg, runner=runner))
    target = Path(out["dir"])
    venv = target / "venv"
    assert runner.calls == [
        [str(tools / "uv"), "venv", str(venv)],
        [str(tools / "uv"), "pip", "install", "--python", str(venv / "bin" / "python"),
         "--only-binary", ":all:", "sentry-tools==2.0"],
    ]  # fmt: skip
    assert d.command == str(venv / "bin" / "sentry-mcp") and d.args == ("-v",)
    with pytest.raises(mp.PackageError, match="no command named"):
        run(mp.install(config, "mi_2", "sentry", pkg, runner=FakeRunner(entry="other")))


def test_version_pinned_when_missing(config, tools):
    runner = FakeRunner(version="3.4.5")
    pkg = {"manager": "npm", "package": "sentry-mcp", "version": None, "args": []}
    out, _ = run(mp.install(config, "mi_1", "s", pkg, runner=runner))
    assert runner.calls[0] == [str(tools / "npm"), "view", "sentry-mcp", "version"]
    assert runner.calls[1][-1] == "sentry-mcp@3.4.5" and out["version"] == "3.4.5"

    def pypi(req):
        assert str(req.url) == "https://pypi.org/pypi/sentry-mcp/json"
        return httpx.Response(200, json={"info": {"version": "0.7.1"}})

    pkg = {
        "manager": "pypi",
        "package": "sentry-mcp",
        "version": None,
        "entry": "sentry-mcp",
        "args": [],
    }
    out, _ = run(
        mp.install(
            config,
            "mi_2",
            "s",
            pkg,
            runner=FakeRunner(),
            transport=httpx.MockTransport(pypi),
        )
    )
    assert out["version"] == "0.7.1"
    with pytest.raises(mp.PackageError, match="no usable version"):
        run(mp.install(config, "mi_3", "s", {**pkg, "manager": "npm", "version": None},
                       runner=FakeRunner(version="not a version")))  # fmt: skip


def test_install_failure_message(config, tools):
    pkg = {"manager": "npm", "package": "sentry-mcp", "version": "1.0.0", "args": []}
    with pytest.raises(mp.PackageError) as err:
        run(mp.install(config, "mi_1", "s", pkg, runner=FakeRunner(code=1)))
    assert str(err.value) == "npm install failed (exit 1): npm ERR! 404 not found"
    # a retry gets a fresh directory; the failed one is kept
    run(mp.install(config, "mi_1", "s", pkg, runner=FakeRunner()))
    assert sorted(p.name for p in config.settings.mcp_packages_dir.iterdir()) == [
        "s-mi_1",
        "s-mi_1-2",
    ]


def test_dir_not_under_forbidden_roots(config, tools):
    pkg = {"manager": "npm", "package": "sentry-mcp", "version": "1.0.0", "args": []}
    _, d = run(mp.install(config, "mi_1", "s", pkg, runner=FakeRunner()))
    roots = [r for r in forbidden_roots(config) if r not in mp_test_tmp_roots()]
    path, digest, files = hash_files(d, roots)
    assert path == d.command and digest and [f["path"] for f in files] == [d.args[0]]


def mp_test_tmp_roots():
    # pytest's tmp_path lives under /tmp (Linux) or /private/var/folders: the
    # fixed roots stand in for "agent-writable", so leave them out here.
    from switchboard.core.mcp_pins import FIXED_ROOTS, _with_real

    return set(_with_real(FIXED_ROOTS))


def test_run_cmd_is_absolute_and_times_out(tmp_path):
    with pytest.raises(mp.PackageError, match="absolute"):
        run(mp.run_cmd(["npm", "view"], tmp_path, 5))
    code, out = run(mp.run_cmd(["/bin/sh", "-c", "echo hi; exit 2"], tmp_path, 5))
    assert (code, out) == (2, "hi\n")
    with pytest.raises(mp.PackageError, match="did not finish"):
        run(mp.run_cmd(["/bin/sleep", "30"], tmp_path, 0.5))
