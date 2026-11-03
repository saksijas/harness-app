"""049 Task 4: install an npm or PyPI MCP server to a fixed path instead of
running a launcher (spec §6, D9).

`npx -y pkg` and `uvx pkg` download code at every start, so no pin can cover
them. Core installs the package once, at an exact version, under
`<state_dir>/mcp-packages/<name>-<install_id>` (outside every agent-writable
root), and the install pins the installed binary:

- npm: `npm install --ignore-scripts --no-audit --no-fund --prefix <dir>
  <pkg>@<version>`; the pinned command is the absolute `node`, its one
  script the package's `bin` (absolute, under `<dir>`);
- PyPI: `uv venv <dir>/venv`, then `uv pip install --python
  <dir>/venv/bin/python --only-binary :all: <pkg>==<version>`; the pinned
  command is `<dir>/venv/bin/<entry>`.

No version given: Core resolves the latest (`npm view <pkg> version`, the
PyPI JSON API) and pins that. Install scripts never run (npm
`--ignore-scripts`, PyPI wheels only). 180 s, output capped, the minimal
environment of the probe (no daemon secret). Every command is absolute and
runs without a shell.
"""

# 049 Task 4
import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from switchboard.core.mcp_install_draft import NPM_NAME, PYPI_NAME, VERSION
from switchboard.core.mcp_pins import ServerDef
from switchboard.core.mcp_probe import scrubbed_env
from switchboard.steps import clean

if TYPE_CHECKING:
    from switchboard.config import Config

TIMEOUT = 180.0
OUTPUT_CAP = 64 * 1024
PYPI_JSON = "https://pypi.org/pypi/{}/json"
ENTRY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

# (argv, cwd, timeout) -> (exit code, combined output)
Runner = Callable[[list[str], Path, float], Awaitable[tuple[int, str]]]


class PackageError(Exception):
    """The package could not be installed; one safe line."""


async def run_cmd(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    """Run an absolute command (no shell) in its own process group with the
    minimal environment; kill the group at the timeout."""
    if not os.path.isabs(argv[0]):
        raise PackageError(f"not an absolute command: {Path(argv[0]).name}")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=scrubbed_env({}),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    out = bytearray()

    async def read() -> None:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(65536):
            out.extend(chunk)
            del out[:-OUTPUT_CAP]

    try:
        async with asyncio.timeout(timeout):
            await read()
            code = await proc.wait()
    except TimeoutError as exc:
        raise PackageError(
            f"{Path(argv[0]).name} did not finish within {timeout:g} s"
        ) from exc
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    return code, bytes(out).decode("utf-8", "replace")


def _tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise PackageError(f"{name} is not on the daemon's PATH")
    return os.path.abspath(found)


def _last_line(output: str) -> str:
    lines = [ln for ln in output.splitlines() if ln.strip()]
    return clean(lines[-1]) if lines else ""


async def _check(runner: Runner, argv: list[str], cwd: Path, what: str) -> str:
    code, output = await runner(argv, cwd, TIMEOUT)
    if code != 0:
        tail = _last_line(output)
        raise PackageError(f"{what} failed (exit {code}){': ' + tail if tail else ''}")
    return output


def _exact(version: str, what: str) -> str:
    version = version.strip()
    if not VERSION.fullmatch(version):
        raise PackageError(f"{what} answered no usable version")
    return version


def package_dir(config: "Config", name: str, install_id: str) -> Path:
    """A fresh directory for this attempt: `<name>-<install_id>`, then
    `-2`, `-3`, ... on a retry (a failed attempt's files are kept)."""
    root = config.settings.mcp_packages_dir
    base = root / f"{name}-{install_id}"
    path, n = base, 1
    while path.exists():
        n += 1
        path = base.with_name(f"{base.name}-{n}")
    return path


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _npm_bin(pkg_dir: Path, package: str) -> Path:
    meta_path = pkg_dir / "node_modules" / package / "package.json"
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError) as exc:
        raise PackageError(
            "the installed package has no readable package.json"
        ) from exc
    raw = meta.get("bin") if isinstance(meta, dict) else None
    if isinstance(raw, dict):
        bare = package.rsplit("/", 1)[-1]
        if len(raw) == 1:
            raw = next(iter(raw.values()))
        elif bare in raw:
            raw = raw[bare]
        else:
            raise PackageError(
                "the package has several commands and none named after it"
            )
    if not isinstance(raw, str) or not raw:
        raise PackageError("the package declares no command (package.json bin)")
    script = (meta_path.parent / raw).resolve()
    if not _inside(script, pkg_dir) or not script.is_file():
        raise PackageError("the package's command is not a file inside the package")
    return script


async def _npm_latest(runner: Runner, npm: str, package: str, cwd: Path) -> str:
    out = await _check(runner, [npm, "view", package, "version"], cwd, "npm view")
    return _exact(_last_line(out), "npm view")


async def _pypi_latest(package: str, transport: httpx.AsyncBaseTransport | None) -> str:
    try:
        async with httpx.AsyncClient(transport=transport, timeout=30) as client:
            resp = await client.get(PYPI_JSON.format(package))
    except httpx.HTTPError as exc:
        raise PackageError(f"PyPI could not be reached ({type(exc).__name__})") from exc
    if resp.status_code != 200:
        raise PackageError(f"PyPI answered HTTP {resp.status_code} for the package")
    try:
        version = resp.json()["info"]["version"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PackageError("PyPI answered no usable version") from exc
    return _exact(str(version), "PyPI")


async def install(
    config: "Config",
    install_id: str,
    name: str,
    package: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    runner: Runner = run_cmd,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any], ServerDef]:
    """Install `package` and return (the package with its exact `version`
    and `dir`, the ServerDef to pin: the install's env values in `env`)."""
    manager, pkg = package["manager"], package["package"]
    args = tuple(package.get("args") or ())
    root = config.settings.mcp_packages_dir
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    if manager == "npm":
        if not NPM_NAME.fullmatch(pkg):
            raise PackageError("not an npm package name")
        npm, node = _tool("npm"), _tool("node")
        version = package.get("version") or await _npm_latest(runner, npm, pkg, root)
        version = _exact(version, "npm")
        target = package_dir(config, name, install_id)
        target.mkdir(mode=0o755, parents=True)
        await _check(
            runner,
            [npm, "install", "--ignore-scripts", "--no-audit", "--no-fund",
             "--prefix", str(target), f"{pkg}@{version}"],
            target,
            "npm install",
        )  # fmt: skip
        script = _npm_bin(target, pkg)
        d = ServerDef(
            name, "stdio", node, (str(script), *args), None, dict(env or {}), None
        )
    elif manager == "pypi":
        if not PYPI_NAME.fullmatch(pkg):
            raise PackageError("not a PyPI package name")
        entry = str(package.get("entry") or pkg)
        if not ENTRY.fullmatch(entry):
            raise PackageError("not a command name")
        uv = _tool("uv")
        version = package.get("version") or await _pypi_latest(pkg, transport)
        version = _exact(version, "PyPI")
        target = package_dir(config, name, install_id)
        target.mkdir(mode=0o755, parents=True)
        venv = target / "venv"
        await _check(runner, [uv, "venv", str(venv)], target, "uv venv")
        await _check(
            runner,
            [uv, "pip", "install", "--python", str(venv / "bin" / "python"),
             "--only-binary", ":all:", f"{pkg}=={version}"],
            target,
            "uv pip install",
        )  # fmt: skip
        command = venv / "bin" / entry
        if not command.is_file():
            raise PackageError(f"the package installed no command named {entry}")
        d = ServerDef(name, "stdio", str(command), args, None, dict(env or {}), None)
    else:
        raise PackageError("a package manager is npm or pypi")
    return {**package, "version": version, "dir": str(target)}, d


# end 049 Task 4
