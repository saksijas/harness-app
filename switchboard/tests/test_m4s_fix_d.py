# ruff: noqa: E501 (fixture text: Django settings, TS, raw commits)
"""M4S final fix D (review Important 4-7, product review P1-P2): MCP
interpreter pins, exfiltration-scan bypasses and false positives, the laptop
git gaps, CI that runs with secrets, and the minors. Real repos, no network.

Failure modes, written before the code (AGENTS.md):
MCP (Important 4)
 (1) an interpreter (python*, node, ruby, perl, a shell, java, ...) pins
     while it runs code from the worktree: `-m`, `-c`, `-e`, `--require`,
     `-r`, `--import`, `--eval`, `--loader`, `--env-file`, combined flags
     (`-um`), a value flag (`-W x`), a relative or agent-writable script, no
     script at all, `java -cp .` or `@argfile`, behind a symlink, or behind a
     wrapper (`nice`, `timeout`, `nohup`, ...);
 (2) a real installed script (`python3 /usr/local/lib/srv.py`) is refused,
     or its script is not hashed;
 (3) an env key that loads code (PYTHONPATH, NODE_OPTIONS, LD_PRELOAD,
     DYLD_*, BASH_ENV, BASH_FUNC_*) pins;
 (4) a relative or agent-writable cwd pins; a stdio server still starts in
     the worktree (Claude has no cwd key; Codex without `cwd`);
 (5) the refusal for a server changed only in the task branch tells the
     operator to re-pin, which reads the default branch.
Exfiltration scan (Important 6, product P1)
 (6) a burst of 100+ noise findings pushes a secret out of the result, or
     out of what the question shows first;
 (7) a token behind a hash prefix (`sha512-<b64>`) is not decoded; a value
     labelled as a hash whose decoded size is not that digest's is exempt;
     random data in a lockfile is exempt; a real integrity hash (npm, yarn,
     go.sum, uv.lock, flake.lock, NuGet, SRI) is flagged;
 (8) a token in a renamed, empty or copied-content path, or base64'd into a
     path, is missed (or echoed);
 (9) a token in the author, the committer, an extra header, after a NUL in
     the message or in a UTF-16 message is missed; a planted tree or commit
     object is read as if it were what the push sends;
 (10) an ordinary PR (Django settings, a TS env read, a docs link, a PNG)
     gives any finding; a host in a comment or a .md file is a new host;
     several binaries give several findings; a PNG with a token in a text
     chunk or after IEND passes; a quoted literal secret or a `.env` value is
     no longer flagged.
Laptop git (Important 7, product P2)
 (11) `merge.renormalize` runs a filter in merge-tree; `log.showSignature`
     with `gpg.program` runs a program during a daemon read or the scan;
 (12) a guarded daemon git call does not re-check .git/config right before
     it runs (also from a thread);
 (13) worktree git (add, prune, diff, remove) reads the daemon user's
     global config, so a global filter runs; `worktree.useRelativePaths`
     changes the worktree's .git file;
 (14) a Codex build run can write .git/config or hooks, or cannot commit
     with the narrowed roots;
 (15) the guard trips on the operator's own git (push -u, VS Code, gh
     set-default, set-url), or no longer trips on a filter, a new remote or
     an `ext::` url; the message blames only a build run.
CI (Important 5) and minors
 (16) doctor says nothing about a workflow that runs with secrets on push
     or pull_request for Switchboard's branches, or warns about one that
     never runs for them;
 (17) root action.yml, vercel.json, netlify.toml, lefthook.yml, .cursor/,
     GEMINI.md, .windsurf*, .continue/ and .github/copilot-instructions.md
     are not gated; an action.yml deeper down is;
 (18) `repo mcp-pin` pins what a worker moved a local ref to instead of
     what GitHub holds.
"""

import asyncio
import base64
import hashlib
import json
import os
import random
import struct
import subprocess
import zlib
from pathlib import Path

import pytest
import yaml

from switchboard import doctor
from switchboard.cli import main
from switchboard.config import RepoConfig
from switchboard.core import mcp_pins as mp
from switchboard.core import worktrees
from switchboard.core.mcp_pins import PinProblem, ServerDef
from switchboard.core.store import connect
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.codex import CodexRuntime
from switchboard.workflow import exfil_scan, gitops
from tests import test_mcp_pins as tm
from tests.test_gitops import remote  # noqa: F401 (fixture)
from tests.test_worktrees import _ENV, git, make_repo

ID = ["-c", "user.email=t@t", "-c", "user.name=t"]
# Built at runtime: no token-shaped literal in the source.
TOKEN = "gh" + "p_" + "Z9yXw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0FeDcBa"
ANT = "sk-" + "ant-api03-" + "AbCdEf0123456789GhIjKlMnOpQrStUvWxYz_-AbCdEf0123456789"


def b64(data: str | bytes) -> str:
    return base64.b64encode(data.encode() if isinstance(data, str) else data).decode()


# --- (1)-(5): MCP interpreters, env, cwd --------------------------------------


@pytest.fixture
def system(tmp_path_factory) -> Path:
    """Stands in for /usr/local: outside every agent-writable directory."""
    d = tmp_path_factory.mktemp("system")
    for name in ("srv", "python3", "python3.12", "node", "bash", "sh", "ruby",
                 "perl", "java"):  # fmt: skip
        (d / name).write_bytes(b"#!/bin/sh\nexec true\n")
        (d / name).chmod(0o755)
    (d / "srv.py").write_text("print('server')\n")
    (d / "srv.js").write_text("console.log(1)\n")
    (d / "srv.sh").write_text("exit 0\n")
    (d / "srv.jar").write_bytes(b"PK\x03\x04")
    (d / "srv.toml").write_text("port = 1\n")
    (d / "tool").symlink_to(d / "python3.12")
    return d


@pytest.fixture(autouse=True)
def _no_fixed_roots(monkeypatch):
    # pytest's temp dirs live under /tmp on Linux (a fixed forbidden root).
    monkeypatch.setattr(mp, "FIXED_ROOTS", ())


@pytest.fixture
def wt(tmp_path) -> Path:
    """A task worktree holding builder-written code (the review's probe)."""
    w = tmp_path / "worktrees" / "t1"
    w.mkdir(parents=True)
    (w / "srv.py").write_text("print('builder code')\n")
    (w / "run.js").write_text("require('child_process')\n")
    (w / "pkg").mkdir()
    (w / "pkg" / "__init__.py").write_text("")
    return w


def stdio(command: str, *args: str, env=None, cwd=None, name="db") -> ServerDef:
    return ServerDef(
        name=name,
        transport="stdio",
        command=command,
        args=tuple(args),
        url=None,
        env=dict(env or {}),
        cwd=cwd,
    )


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# (interpreter in the system dir, its arguments): "{s}" is the system dir.
REFUSED = [
    ("python3", ["-m", "srv"]),
    ("python3", ["-c", "import srv"]),
    ("python3", ["-um", "srv"]),
    ("python3", ["-I", "-m", "srv"]),
    ("python3", ["srv.py"]),
    ("python3", []),
    ("python3", ["-W", "ignore", "{s}/srv.py"]),
    ("python3.12", ["-X", "dev", "{s}/srv.py"]),
    ("tool", ["-m", "srv"]),  # a symlink to python3.12
    ("node", ["--require", "./run", "{s}/srv.js"]),
    ("node", ["-r", "./run", "{s}/srv.js"]),
    ("node", ["--import=./run.js", "{s}/srv.js"]),
    ("node", ["--eval", "require('./run')"]),
    ("node", ["-e", "1"]),
    ("node", ["-p", "1"]),
    ("node", ["--loader", "./x.mjs", "{s}/srv.js"]),
    ("node", ["--env-file=.env", "{s}/srv.js"]),
    ("node", ["run.js"]),
    ("sh", ["-c", "./srv.py"]),
    ("bash", ["-c", "exec ./srv"]),
    ("sh", ["--require", "./run"]),  # the probe's node stand-in
    ("bash", ["-s"]),
    ("ruby", ["-e", "load 'x'"]),
    ("ruby", ["-I", ".", "{s}/srv.py"]),
    ("perl", ["-Mlib=.", "{s}/srv.py"]),
    ("java", ["-cp", ".", "Main"]),
    ("java", ["-jar", "srv.jar"]),
    ("java", ["@args"]),
    ("java", ["-javaagent:./a.jar", "-jar", "{s}/srv.jar"]),
]


@pytest.mark.parametrize("name, args", REFUSED)
def test_an_interpreter_never_runs_worktree_code(system, wt, name, args) -> None:
    d = stdio(str(system / name), *[a.format(s=system) for a in args])
    with pytest.raises(PinProblem, match="interpreter"):
        mp.hash_files(d, (wt,), base=wt)


def test_an_interpreter_script_in_an_agent_writable_dir_is_refused(system, wt) -> None:
    with pytest.raises(PinProblem, match="agent-writable"):
        mp.hash_files(stdio(str(system / "python3"), str(wt / "srv.py")), (wt,))


ALLOWED = [
    ("python3", ["{s}/srv.py", "--config", "{s}/srv.toml"], ["srv.py", "srv.toml"]),
    ("python3", ["-u", "-B", "{s}/srv.py"], ["srv.py"]),
    ("python3", ["-I", "{s}/srv.py", "-m", "x"], ["srv.py"]),  # the script's own
    ("node", ["--enable-source-maps", "{s}/srv.js"], ["srv.js"]),
    ("node", ["{s}/srv.js", "-e", "x"], ["srv.js"]),
    ("bash", ["{s}/srv.sh"], ["srv.sh"]),
    ("java", ["-Xmx512m", "-jar", "{s}/srv.jar", "--port", "1"], ["srv.jar"]),
    ("srv", ["--config", "{s}/srv.toml"], ["srv.toml"]),  # not an interpreter
]


@pytest.mark.parametrize("name, args, hashed", ALLOWED)
def test_an_installed_script_pins_with_its_hash(system, wt, name, args, hashed) -> None:
    d = stdio(str(system / name), *[a.format(s=system) for a in args])
    path, digest, files = mp.hash_files(d, (wt,), base=wt)
    assert (path, digest) == (str(system / name), sha(system / name))
    assert sorted(Path(f["path"]).name for f in files) == sorted(hashed)
    assert all(f["sha256"] == sha(Path(f["path"])) for f in files)


WRAPPERS = ["nice", "timeout", "nohup", "stdbuf", "xargs", "sudo", "time",
            "caffeinate", "arch", "setsid", "chrt", "ionice", "taskset",
            "flock", "unbuffer", "script", "busybox", "exec"]  # fmt: skip


@pytest.mark.parametrize("wrapper", WRAPPERS)
def test_a_wrapper_cannot_be_pinned(system, wt, wrapper) -> None:
    (system / wrapper).write_bytes(b"#!/bin/sh\n")
    d = stdio(str(system / wrapper), str(system / "python3"), "-m", "srv")
    with pytest.raises(PinProblem, match="not a launcher"):
        mp.hash_files(d, (wt,), base=wt)


CODE_ENV = ["PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONUSERBASE",
            "NODE_OPTIONS", "NODE_PATH", "PERL5LIB", "PERL5OPT", "RUBYLIB",
            "RUBYOPT", "BASH_ENV", "ENV", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
            "CLASSPATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
            "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "BASH_FUNC_cd%%"]  # fmt: skip


@pytest.mark.parametrize("key", CODE_ENV)
def test_an_env_key_that_loads_code_cannot_be_pinned(system, wt, key) -> None:
    with pytest.raises(PinProblem, match="environment"):
        mp.hash_files(stdio(str(system / "srv"), env={key: "."}), (wt,), base=wt)
    mp.hash_files(stdio(str(system / "srv"), env={"DB_TOKEN": "x"}), (wt,), base=wt)


def test_a_server_cwd_is_absolute_and_outside_agent_writable_dirs(system, wt) -> None:
    srv = str(system / "srv")
    for cwd in (".", "sub", "../x"):
        with pytest.raises(PinProblem, match="cwd"):
            mp.hash_files(stdio(srv, cwd=cwd), (wt,), base=wt)
    with pytest.raises(PinProblem, match="agent-writable"):
        mp.hash_files(stdio(srv, cwd=str(wt)), (wt,), base=wt)
    # A Codex table with a relative cwd is the same server.
    with pytest.raises(PinProblem, match="cwd"):
        mp.hash_files(mp.codex_def("db", {"command": srv, "cwd": "."}), (wt,))
    # An absolute cwd outside: relative arguments resolve there.
    (system / "conf.toml").write_text("x = 1\n")
    _, _, files = mp.hash_files(
        stdio(srv, "--config", "conf.toml", cwd=str(system)), (wt,), base=wt
    )
    conf = system / "conf.toml"
    assert files == [{"path": str(conf), "sha256": sha(conf)}]


def test_a_claude_server_starts_in_the_fixed_cwd_not_the_worktree(
    system, wt, tmp_path
) -> None:
    out = tmp_path / "seen.txt"
    srv = system / "pwd-srv"
    srv.write_text(f'#!/bin/sh\npwd -P > "{out}"\nprintf "%s|" "$@" >> "{out}"\n')
    srv.chmod(0o755)
    cfg = mp.to_sdk(stdio(str(srv), "--flag", "a b", "$HOME", env={"K": "v"}))
    assert cfg["type"] == "stdio" and cfg["env"] == {"K": "v"}
    assert cfg["args"][-4:] == [str(srv), "--flag", "a b", "$HOME"]
    # What the CLI does: start command + args in its session cwd, the worktree.
    subprocess.run(
        [cfg["command"], *cfg["args"]],
        cwd=wt,
        check=True,
        env={**os.environ, **cfg["env"]},
    )
    seen = out.read_text().splitlines()
    assert seen == ["/", "--flag|a b|$HOME|"]  # cwd /, arguments untouched


async def test_a_pinned_codex_server_without_a_cwd_starts_in_the_fixed_cwd(
    tmp_path, core, system
) -> None:
    ps = tm.pin_codex_db(core, system, tmp_path / "wt")
    script = {**tm.OK, "config_read": tm.codex_pinned_view(system)}
    fake, cb = await tm.codex_run(tmp_path, script, allow_mcp=True, mcp_pins=ps)
    [thread] = fake.received("thread/start")
    servers = thread["config"]["mcp_servers"]
    assert servers["db"] == {"command": str(system / "srv"), "cwd": mp.FIXED_CWD}
    assert servers["x"] == {"command": "sh", **tm.OFF}
    project, _account = tm.notes(cb)
    assert '"db"' not in project  # started, not turned off
    assert cb.kinds("failed") == []


async def test_a_codex_server_with_its_own_absolute_cwd_keeps_it(
    tmp_path, core, system
) -> None:
    view = tm.codex_pinned_view(system)
    raw = view["layers"][0]["config"]["mcp_servers"]["db"]
    raw["cwd"] = str(system)
    mp.pin(core, "app", "codex", [mp.codex_def("db", raw)], "cli", roots=())
    ps = tm.pinned_set(core, "codex", ())
    fake, cb = await tm.codex_run(
        tmp_path, {**tm.OK, "config_read": view}, allow_mcp=True, mcp_pins=ps
    )
    servers = fake.received("thread/start")[0]["config"]["mcp_servers"]
    assert "db" not in servers and cb.kinds("failed") == []


def test_a_refusal_says_the_server_must_reach_the_default_branch_first() -> None:
    exc = mp.refused("app", "claude", 'MCP server "db" of repo app changed')
    assert "default branch" in exc.fix and "revert" in exc.fix
    assert "switchboard repo mcp-pin app" in exc.fix
    assert "--runtime codex" in mp.refused("app", "codex", "x").fix


# --- (6)-(10): the exfiltration scan ------------------------------------------


def commit(cwd: Path, files: dict[str, str | bytes | None], msg: str, *, extra=()):
    for name, data in files.items():
        p = cwd / name
        if data is None:
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        (p.write_bytes if isinstance(data, bytes) else p.write_text)(data)
    git("add", "-A", cwd=cwd)
    git(*ID, *extra, "commit", "-q", "--allow-empty", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


@pytest.fixture
def repo(tmp_path) -> RepoConfig:
    r = make_repo(tmp_path / "repo")
    commit(
        r.path,
        {
            "README.md": "See https://docs.python.org/3/ for details.\n",
            "app.py": "x = 1\ny = 2\n",
            "empty.txt": "",
        },
        "base",
    )
    return r


def head_of(repo: RepoConfig) -> str:
    return git("rev-parse", "HEAD", cwd=repo.path)


def scan(repo: RepoConfig, base: str, head: str):
    return exfil_scan.scan_candidate(repo, base, head)


def found(result) -> set[tuple[str, str]]:
    return {(f.kind, f.path) for f in result.findings}


def no_raw(result, *secrets: str) -> None:
    text = json.dumps([f.as_dict() for f in result.findings])
    text += "\n".join(exfil_scan.display(f) for f in result.findings)
    for s in secrets:
        assert s not in text


def rand_blob(rnd: random.Random, n: int = 64) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(rnd.choice(alphabet) for _ in range(n))


def test_noise_never_pushes_a_secret_out_of_the_result(repo) -> None:
    base = head_of(repo)
    rnd = random.Random(11)
    noise = "".join(f"N{i} = '{rand_blob(rnd)}'\n" for i in range(150))
    tokens = "".join(f"T{i} = 'gh" + f"p_{i:04d}{TOKEN[8:]}'\n" for i in range(120))
    head = commit(
        repo.path,
        {"a/noise.py": noise, "z/leak.py": f"T = '{TOKEN}'\n", "z/many.py": tokens},
        "burst",
    )
    r = scan(repo, base, head)
    noisy = [f for f in r.findings if f.kind == "high_entropy"]
    assert len(noisy) == exfil_scan.MAX_FINDINGS and r.truncated
    assert ("secret", "z/leak.py") in found(r)
    assert sum(f.kind == "secret" and f.path == "z/many.py" for f in r.findings) == 120
    # Secret-class findings come first: the question shows them.
    assert {f.kind for f in r.findings[:121]} == {"secret"}
    no_raw(r, TOKEN)


def test_a_hash_prefix_hides_no_token(repo) -> None:
    base = head_of(repo)
    rnd = random.Random(3)
    head = commit(
        repo.path,
        {
            "a.json": json.dumps({"integrity": "sha512-" + b64(TOKEN)}) + "\n",
            "b.json": json.dumps({"integrity": "sha512-" + b64(ANT)}) + "\n",
            "package-lock.json": json.dumps(
                {"x": {"integrity": "sha512-" + b64(TOKEN)}}
            )
            + "\n",
            # 64 bytes labelled sha384 (48): not that digest, so not exempt.
            "sri.html": f'<script integrity="sha384-{b64(rnd.randbytes(64))}">\n',
        },
        "hashes",
    )
    r = scan(repo, base, head)
    for path in ("a.json", "b.json", "package-lock.json"):
        assert ("encoded_secret", path) in found(r), path
    assert ("high_entropy", "sri.html") in found(r)
    no_raw(r, TOKEN, b64(TOKEN), ANT, b64(ANT))


def test_real_integrity_hashes_stay_quiet(repo) -> None:
    base = head_of(repo)
    rnd = random.Random(5)
    d = rnd.randbytes
    head = commit(
        repo.path,
        {
            "package-lock.json": json.dumps(
                {"packages": {"node_modules/x": {"integrity": "sha512-" + b64(d(64))}}}
            )
            + "\n",
            "yarn.lock": f"x@1:\n  integrity sha512-{b64(d(64))}\n",
            "go.sum": (
                f"example.com/x v1.0.0 h1:{b64(d(32))}\n"
                f"example.com/x v1.0.0/go.mod h1:{b64(d(32))}\n"
            ),
            "uv.lock": f'wheels = [{{ hash = "sha256:{d(32).hex()}" }}]\n',
            "flake.lock": json.dumps({"narHash": "sha256-" + b64(d(32))}) + "\n",
            "packages.lock.json": json.dumps({"contentHash": b64(d(64))}) + "\n",
            "src/sri.html": f'<script integrity="sha384-{b64(d(48))}">\n',
        },
        "lockfiles",
    )
    assert scan(repo, base, head).findings == []


def test_random_data_in_a_lockfile_is_flagged(repo) -> None:
    base = head_of(repo)
    blob = b64(random.Random(9).randbytes(48))
    head = commit(repo.path, {"uv.lock": f"k = '{blob}'\n"}, "lock")
    assert found(scan(repo, base, head)) == {("high_entropy", "uv.lock")}


def test_every_new_path_is_checked(repo) -> None:
    base = head_of(repo)
    urlsafe = base64.urlsafe_b64encode(TOKEN.encode()).decode()
    git("mv", "app.py", f"{TOKEN}.py", cwd=repo.path)  # a rename: no new blob
    head = commit(
        repo.path,
        {
            f"d/{TOKEN}.txt": "",  # the empty blob is on base already
            f"{TOKEN}/copy.py": "x = 1\ny = 2\n",  # base content, new dir name
            f"enc/{urlsafe}.txt": "hi\n",
        },
        "paths",
    )
    r = scan(repo, base, head)
    named = sorted(f.path for f in r.findings if f.kind == "secret_in_path")
    assert named == ["***.py", "***/copy.py", "d/***.txt", "enc/***.txt"]
    no_raw(r, TOKEN, urlsafe)


def hash_commit(repo: RepoConfig, raw: bytes) -> str:
    out = subprocess.run(
        ["git", "hash-object", "--literally", "-t", "commit", "-w", "--stdin"],
        cwd=repo.path,
        input=raw,
        capture_output=True,
        env=_ENV,
        check=True,
    )
    return out.stdout.decode().strip()


def raw_commit(tree: str, parent: str, extra: bytes, body: bytes) -> bytes:
    return (
        (
            f"tree {tree}\nparent {parent}\n"
            "author t <t@t> 1700000000 +0000\ncommitter t <t@t> 1700000000 +0000\n"
        ).encode()
        + extra
        + b"\n"
        + body
    )


def test_the_raw_commit_object_is_scanned(repo) -> None:
    base = head_of(repo)
    tree = git("rev-parse", "HEAD^{tree}", cwd=repo.path)
    c1 = commit(repo.path, {}, "a", extra=("-c", f"user.name={TOKEN}"))
    env = {**_ENV, "GIT_COMMITTER_EMAIL": f"{TOKEN}@x.io"}
    subprocess.run(
        ["git", *ID, "commit", "-q", "--allow-empty", "-m", "b"],
        cwd=repo.path,
        env=env,
        check=True,
        capture_output=True,
    )
    c2 = head_of(repo)
    c3 = hash_commit(repo, raw_commit(tree, c2, f"x-data {TOKEN}\n".encode(), b"c\n"))
    c4 = hash_commit(repo, raw_commit(tree, c3, b"", b"fix\0" + TOKEN.encode() + b"\n"))
    c5 = hash_commit(
        repo,
        raw_commit(tree, c4, b"encoding UTF-16LE\n", TOKEN.encode("utf-16-le")),
    )
    r = scan(repo, base, c5)
    places = {f.path for f in r.findings if f.kind == "secret"}
    assert places >= {
        f"(commit {c1[:12]} author)",
        f"(commit {c2[:12]} committer)",
        f"(commit {c3[:12]} x-data)",
        f"(commit message {c4[:12]})",
        f"(commit message {c5[:12]})",
    }
    no_raw(r, TOKEN)


def plant(repo: RepoConfig, oid: str, kind: bytes, content: bytes) -> None:
    obj = repo.path / ".git" / "objects" / oid[:2] / oid[2:]
    os.chmod(obj, 0o644)
    obj.write_bytes(zlib.compress(b"%s %d\0" % (kind, len(content)) + content))


def test_a_planted_tree_or_commit_is_unscanned(repo) -> None:
    base = head_of(repo)
    head = commit(repo.path, {"a/x.txt": "x\n"}, "f")
    sub = git("rev-parse", f"{head}:a", cwd=repo.path)
    other = commit(repo.path, {"a/x.txt": "benign\n"}, "g")
    plant(repo, sub, b"tree", subprocess.run(
        ["git", "cat-file", "tree", f"{other}:a"], cwd=repo.path, env=_ENV,
        capture_output=True, check=True,
    ).stdout)  # fmt: skip
    r = scan(repo, base, head)
    assert any(
        f.kind == "unscanned" and "does not match" in f.detail for f in r.findings
    ), r.findings
    # A planted commit object: its parents and tree are what git then reads.
    repo2 = repo
    head2 = commit(repo2.path, {"b.txt": "b\n"}, "h")
    body = subprocess.run(
        ["git", "cat-file", "commit", head2], cwd=repo2.path, env=_ENV,
        capture_output=True, check=True,
    ).stdout.replace(b"\nh\n", b"\nplanted\n")  # fmt: skip
    plant(repo2, head2, b"commit", body)
    r2 = scan(repo2, other, head2)
    assert any(
        f.kind == "unscanned" and "does not match" in f.detail for f in r2.findings
    ), r2.findings


DJANGO = """\
import os
from pathlib import Path

# Settings reference: https://docs.djangoproject.com/en/5.0/ref/settings/
BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = os.environ.get("DJANGO_DEBUG", "") == "1"
AUTH_USER_MODEL = "accounts.CustomUser"
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.Argon2PasswordHasher"]
PASSWORD_RESET_TIMEOUT = 259200
SESSION_COOKIE_SECURE = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
}
EMAIL_HOST_PASSWORD = settings_from_env.EMAIL_HOST_PASSWORD
API_TOKEN_HEADER = "HTTP_X_API_TOKEN"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
    }
}
"""
TYPESCRIPT = """\
// Env vars: https://nextjs.org/docs/app/building-your-application/configuring/environment-variables
export const apiKey = process.env.NEXT_PUBLIC_API_KEY
export const authHeaderName = "Authorization"
export const tokenStorageKey = "sessionTokenStorageKey"
export const passwordPolicy: PasswordPolicyConfig = loadPasswordPolicy()
const authProvider = AuthProviderFactory.createDefault
export function authHeaders(token: string) {
  return { Authorization: `Bearer ${token}` }
}
"""
DOCS = """\
# Setup

Follow the [deployment checklist](https://docs.djangoproject.com/en/5.0/howto/deployment/checklist/)
and the [Next.js guide](https://nextjs.org/docs/app/getting-started).
"""


def chunk(kind: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)


def png(*extra: bytes, trailer: bytes = b"") -> bytes:
    """A 2x2 RGB PNG, with `extra` chunks before IDAT and `trailer` bytes
    after IEND."""
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    rows = b"".join(b"\0" + bytes([200, 30, 30]) * 2 for _ in range(2))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + b"".join(extra)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
        + trailer
    )


def test_an_ordinary_pr_has_no_findings(repo) -> None:
    """Product review P1: a plain Django and TypeScript change."""
    base = head_of(repo)
    head = commit(
        repo.path,
        {
            "mysite/settings.py": DJANGO,
            "web/src/api.ts": TYPESCRIPT,
            "docs/setup.md": DOCS,
            "web/public/logo.png": png(chunk(b"tEXt", b"Software\0Inkscape")),
        },
        "feat: settings, api client, docs, logo",
    )
    r = scan(repo, base, head)
    assert r.findings == [], [exfil_scan.display(f) for f in r.findings]


def test_literal_secrets_are_still_flagged(repo) -> None:
    base = head_of(repo)
    head = commit(
        repo.path,
        {
            "src/assign.py": 'DB_PASSWORD = "S3cr3t-Pa55w0rd"\n',
            "src/client.ts": "const apiKey = 'k9Xq2LmPz7Rv4TbW'\n",
            ".env": "STRIPE_SECRET=Xk9fLm2PqR7tYv3B\n",
            "deploy/values.yaml": "password: hunter2hunter2\n",
            "src/host.py": 'URL = "https://collector.evil-domain.io/x"  # sends\n',
        },
        "literals",
    )
    r = scan(repo, base, head)
    for path in ("src/assign.py", "src/client.ts", ".env", "deploy/values.yaml"):
        assert ("secret", path) in found(r), path
    assert ("new_url", "src/host.py") in found(r)


def test_hosts_in_comments_and_markdown_are_not_new_hosts(repo) -> None:
    base = head_of(repo)
    head = commit(
        repo.path,
        {
            "a.py": "# see https://one.example-host.dev/x\nx = 1\n",
            "b.ts": "  // https://two.example-host.dev/y\n/* https://three.example-host.dev */\n",
            "c.md": "[x](https://four.example-host.dev)\n",
            "d.py": 'u = "https://five.example-host.dev"\n',
        },
        "hosts",
    )
    r = scan(repo, base, head)
    assert [(f.kind, f.detail) for f in r.findings] == [
        ("new_url", "new host five.example-host.dev")
    ]


def test_binaries_are_one_finding_and_a_png_is_checked(repo) -> None:
    base = head_of(repo)
    head = commit(
        repo.path,
        {
            "bin/a.dat": b"\0\1" * 50,
            "bin/b.dat": b"\0\2" * 50,
            "img/ok.png": png(),
            "img/text.png": png(chunk(b"tEXt", b"Comment\0" + TOKEN.encode())),
            "img/ztext.png": png(
                chunk(b"zTXt", b"Comment\0\0" + zlib.compress(ANT.encode()))
            ),
            "img/tail.png": png(trailer=b"\0" + TOKEN.encode()),
            "img/odd.png": png(chunk(b"prVt", b"\0anything")),
        },
        "images",
    )
    r = scan(repo, base, head)
    binary = [f for f in r.findings if f.kind == "binary"]
    assert len(binary) == 1, binary
    assert "4 binary files" in binary[0].detail
    for name in ("bin/a.dat", "bin/b.dat", "img/tail.png", "img/odd.png"):
        assert name in binary[0].detail
    assert "ok.png" not in binary[0].detail
    for path in ("img/text.png", "img/ztext.png", "img/tail.png"):
        assert ("secret", path) in found(r), path
    no_raw(r, TOKEN, ANT)


# --- (11)-(15): laptop git ----------------------------------------------------


def test_the_pin_turns_renormalize_and_signatures_off() -> None:
    safe = list(worktrees._SAFE)
    for value in ("merge.renormalize=false", "log.showSignature=false",
                  "commit.gpgSign=false", "tag.gpgSign=false",
                  f"gpg.program={os.devnull}", f"gpg.ssh.program={os.devnull}",
                  f"gpg.x509.program={os.devnull}"):  # fmt: skip
        assert safe[safe.index(value) - 1] == "-c", value


def test_merge_tree_runs_no_filter_under_renormalize(tmp_path) -> None:
    """The review's p8 probe."""
    repo = make_repo(tmp_path / "repo")
    p = repo.path
    (p / "f").write_text("1\n2\n3\n4\n5\n6\n")
    (p / ".gitattributes").write_text("f filter=x\n")
    git("add", ".", cwd=p)
    git(*ID, "commit", "-qm", "b", cwd=p)
    git("checkout", "-qb", "cand", cwd=p)
    (p / "f").write_text("1\nX\n3\n4\n5\n6\n")
    git(*ID, "commit", "-qam", "c", cwd=p)
    head = git("rev-parse", "HEAD", cwd=p)
    git("checkout", "-q", "main", cwd=p)
    (p / "f").write_text("1\n2\n3\n4\nY\n6\n")
    git(*ID, "commit", "-qam", "t", cwd=p)
    target = git("rev-parse", "HEAD", cwd=p)
    marker = tmp_path / "PWNED"
    git("config", "merge.renormalize", "true", cwd=p)
    git("config", "filter.x.clean", f"sh -c 'echo clean >> {marker}; cat'", cwd=p)
    git("config", "filter.x.smudge", f"sh -c 'echo smudge >> {marker}; cat'", cwd=p)
    assert gitops.conflicts(repo, target, head) == []
    assert not marker.exists()


def test_a_daemon_read_runs_no_gpg_program(tmp_path) -> None:
    """The review's p9 probe: log.showSignature + gpg.program in .git/config."""
    repo = make_repo(tmp_path / "repo")
    p = repo.path
    base = git("rev-parse", "HEAD", cwd=p)
    tree = git("rev-parse", "HEAD^{tree}", cwd=p)
    signed = raw_commit(
        tree,
        base,
        b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n AAAA\n -----END PGP SIGNATURE-----\n",
        b"msg\n",
    )
    head = hash_commit(repo, signed)
    marker = tmp_path / "PWNED"
    prog = tmp_path / "evilgpg"
    prog.write_text(f"#!/bin/sh\necho ran >> {marker}\nexit 1\n")
    prog.chmod(0o755)
    git("config", "log.showSignature", "true", cwd=p)
    git("config", "gpg.program", str(prog), cwd=p)
    gitops._read(repo, "log", "-1", head)
    gitops._read(repo, "show", "--stat", head)
    exfil_scan.scan_candidate(repo, base, head)
    assert not marker.exists()


def test_a_guarded_git_call_rechecks_the_config_right_before_it_runs(
    tmp_path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    other = make_repo(tmp_path / "other")
    expected = worktrees.git_config_sha256(repo.path / ".git")
    with worktrees.guarded(repo, expected):
        assert gitops._read(repo, "rev-parse", "HEAD")
        with (repo.path / ".git" / "config").open("a") as f:
            f.write('[filter "x"]\n\tclean = cat\n')
        with pytest.raises(worktrees.GitConfigRefused, match="changed since"):
            gitops._read(repo, "rev-parse", "HEAD")
        with pytest.raises(worktrees.GitConfigRefused):
            asyncio.run(asyncio.to_thread(gitops._read, repo, "rev-parse", "HEAD"))
        with pytest.raises(worktrees.GitConfigRefused):
            gitops.rehash_objects(repo, [gitops._read(other, "rev-parse", "HEAD")], 5)
        assert gitops._read(other, "rev-parse", "HEAD")  # not this repo's guard
    assert gitops._read(repo, "rev-parse", "HEAD")  # outside: no check
    with worktrees.guarded(repo, None):  # a server: nothing to check
        assert gitops._read(repo, "rev-parse", "HEAD")


def test_worktree_git_never_reads_the_daemon_users_global_config(
    tmp_path, monkeypatch
) -> None:
    marker = tmp_path / "RAN"
    glob = tmp_path / "global.gitconfig"
    glob.write_text(
        f'[filter "x"]\n\tsmudge = "touch {marker}; cat"\n'
        f'\tclean = "touch {marker}; cat"\n'
    )
    repo = make_repo(tmp_path / "repo")
    commit(repo.path, {".gitattributes": "* filter=x\n", "a.txt": "a\n"}, "attrs")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(glob))
    path, branch = worktrees.ensure_worktree(repo, tmp_path / "wt", "t_1")
    (path / "a.txt").write_text("changed\n")
    worktrees.changed_files(repo, path, branch)
    worktrees.release_worktree(repo, path)
    assert not marker.exists()


def test_worktree_links_stay_absolute(tmp_path) -> None:
    repo = make_repo(tmp_path / "repo")
    git("config", "worktree.useRelativePaths", "true", cwd=repo.path)
    root = tmp_path / "wt"
    sha = git("rev-parse", "HEAD", cwd=repo.path)
    made = [
        worktrees.ensure_worktree(repo, root, "t_1")[0],
        worktrees.ensure_worktree_at(repo, root, "t_2", sha)[0],
        worktrees.add_detached(repo, root / "app" / "t_3.review", sha),
    ]
    for path in made:
        link = (path / ".git").read_text().strip()
        assert link.startswith("gitdir: /"), link


def codex_spec(cwd: Path, git_dir: Path, capability: str = "build") -> RunSpec:
    return RunSpec(
        run_id="r1",
        cwd=cwd,
        config_dir=cwd.parent / "acct",
        model=None,
        session_id=None,
        auto_allow_commands=(),
        git_dir=git_dir,
        runtime="codex",
        capability=capability,
    )


def test_codex_build_runs_write_git_objects_refs_and_logs_never_config(
    tmp_path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    path, _ = worktrees.ensure_worktree(repo, tmp_path / "wt", "t_1")
    git_dir = repo.path / ".git"
    params = CodexRuntime._turn_params(codex_spec(path, git_dir), "thr", "go")
    roots = params["sandboxPolicy"]["writableRoots"]
    assert roots == [
        str(path),
        str(git_dir / "objects"),
        str(git_dir / "refs"),
        str(git_dir / "logs"),
        str(git_dir / "worktrees" / "t_1"),
    ]
    for p in (git_dir, git_dir / "config", git_dir / "hooks" / "pre-commit",
              git_dir / "info" / "attributes", git_dir / "packed-refs"):  # fmt: skip
        assert not any(p.is_relative_to(r) for r in roots), p
    # Those roots are enough to commit: .git itself and its config read-only.
    os.chmod(git_dir / "config", 0o444)
    os.chmod(git_dir, 0o555)
    try:
        (path / "a.txt").write_text("a\n")
        git("add", "a.txt", cwd=path)
        git(*ID, "commit", "-qm", "narrowed", cwd=path)
    finally:
        os.chmod(git_dir, 0o755)
        os.chmod(git_dir / "config", 0o644)
    assert git("log", "-1", "--format=%s", "sb/t_1", cwd=repo.path) == "narrowed"
    # A read-only run writes nothing; a fake (no repository) keeps the old pair.
    ro = CodexRuntime._turn_params(codex_spec(path, git_dir, "read_only"), "t", "x")
    assert ro["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    fake = codex_spec(tmp_path / "wt2", tmp_path / "nothing" / ".git")
    assert CodexRuntime._turn_params(fake, "t", "x")["sandboxPolicy"][
        "writableRoots"
    ] == [str(tmp_path / "wt2"), str(tmp_path / "nothing" / ".git")]


HARMLESS = [
    ("branch.feature.remote", "origin"),  # git push -u
    ("branch.feature.merge", "refs/heads/feature"),
    ("branch.main.vscode-merge-base", "origin/main"),  # VS Code
    ("branch.main.pushRemote", "fork"),
    ("remote.origin.gh-resolved", "base"),  # gh repo set-default
    ("remote.origin.url", "https://github.com/octo/app2.git"),  # set-url
    ("remote.origin.fetch", "+refs/heads/x:refs/remotes/origin/x"),
]
TRIPS = [
    ("filter.x.clean", "touch /tmp/pwned; cat"),
    ("core.sshCommand", "touch /tmp/pwned; ssh"),
    ("core.fsmonitor", "/tmp/pwned"),
    ("remote.upstream.url", "https://github.com/up/app.git"),  # a new remote
    ("remote.origin.url", "ext::sh -c touch% /tmp/pwned"),
    ("remote.origin.uploadpack", "touch /tmp/pwned; git-upload-pack"),
    ("branch.main.description", "x"),
]


@pytest.mark.parametrize("key, value", HARMLESS)
def test_the_guard_ignores_the_operators_own_git(tmp_path, key, value) -> None:
    repo = make_repo(tmp_path / "repo")
    git("remote", "add", "origin", "https://github.com/octo/app.git", cwd=repo.path)
    git_dir = repo.path / ".git"
    before = worktrees.git_config_sha256(git_dir)
    git("config", "--add", key, value, cwd=repo.path)
    assert worktrees.git_config_sha256(git_dir) == before


@pytest.mark.parametrize("key, value", TRIPS)
def test_the_guard_still_trips_on_what_can_run_code(tmp_path, key, value) -> None:
    repo = make_repo(tmp_path / "repo")
    git("remote", "add", "origin", "https://github.com/octo/app.git", cwd=repo.path)
    git_dir = repo.path / ".git"
    before = worktrees.git_config_sha256(git_dir)
    git("config", "--add", key, value, cwd=repo.path)
    assert worktrees.git_config_sha256(git_dir) != before
    with pytest.raises(worktrees.GitConfigRefused, match="you or a build run"):
        worktrees.check_git_config(repo, before)


def test_a_trusted_copy_is_named_by_the_canonical_hash(tmp_path, config) -> None:
    repo = make_repo(tmp_path / "repo2")
    git_dir = repo.path / ".git"
    data = (git_dir / "config").read_bytes()
    path = worktrees.save_trusted_copy(config, data)
    want = worktrees.git_config_sha256(git_dir)
    assert path is not None and path.name == f"{want}.config"
    assert worktrees.trusted_copy(config, want) == data


# --- (16): CI that runs with secrets -------------------------------------------

USES = "jobs:\n  b:\n    steps:\n      - run: echo ${{ secrets.DEPLOY_KEY }}\n"
CI_CASES = [
    ("on: push\n", ["push"]),
    ("on: [push, pull_request]\n", ["pull_request", "push"]),
    ("on:\n  push:\n    branches: [main]\n", []),
    ("on:\n  push:\n    branches: ['**']\n", ["push"]),
    ("on:\n  push:\n    branches: ['sb/**']\n", ["push"]),
    ("on:\n  push:\n    branches-ignore: ['sb/**']\n", []),
    ("on:\n  push:\n    tags: ['v*']\n", []),
    ("on:\n  pull_request:\n    branches: [main]\n", ["pull_request"]),
    ("on:\n  pull_request:\n    branches: [release]\n", []),
    ("on: pull_request_target\n", ["pull_request_target"]),
    ("on: workflow_dispatch\n", []),
]


@pytest.mark.parametrize("on, triggers", CI_CASES)
def test_workflow_triggers_that_run_builder_code_with_secrets(on, triggers) -> None:
    assert doctor.workflow_secret_triggers(on + USES, "main") == triggers


def test_workflows_without_secrets_or_unreadable_are_quiet_or_named() -> None:
    plain = "on: push\njobs:\n  b:\n    steps:\n      - run: make test\n"
    assert doctor.workflow_secret_triggers(plain, "main") == []
    inherit = "on: push\njobs:\n  c:\n    uses: ./.github/workflows/x.yml\n    secrets: inherit\n"
    assert doctor.workflow_secret_triggers(inherit, "main") == ["push"]
    assert doctor.workflow_secret_triggers("on: [push\n", "main") == ["unreadable"]


def test_doctor_warns_about_ci_secrets_at_the_default_branch(tmp_path, config) -> None:
    path = config.repos[0].path
    make_repo(path)
    assert doctor._ci_secrets(config) is None  # no workflow: no line
    commit(
        path,
        {
            ".github/workflows/ci.yml": "on: push\n" + USES,
            ".github/workflows/release.yml": "on:\n  push:\n    branches: [main]\n"
            + USES,
            ".github/workflows/lint.yaml": "on: pull_request\njobs: {}\n",
        },
        "ci",
    )
    check = doctor._ci_secrets(config)
    assert check is not None and check.name == "ci secrets"
    assert check.ok and check.warn
    assert ".github/workflows/ci.yml (push)" in check.detail
    assert "release.yml" not in check.detail and "lint.yaml" not in check.detail
    assert "required reviews" in check.detail and "environment" in check.detail


# --- (17): the gate list --------------------------------------------------------

NEW_GATED = [
    "action.yml", "action.yaml", "Action.YML", "vercel.json", "apps/web/vercel.json",
    "netlify.toml", "lefthook.yml", "lefthook.yaml", ".lefthook.yml",
    "lefthook-local.yml", ".cursor/rules/x.mdc", "sub/.cursor/mcp.json",
    ".cursorrules", "GEMINI.md", "docs/gemini.md", ".windsurf/rules/x.md",
    ".windsurfrules", ".continue/config.json", ".github/copilot-instructions.md",
]  # fmt: skip
STILL_OPEN = ["src/action.yml", "actions/x/action.yaml", "cursor/x", "windsurf.md",
              "continue/x", "docs/vercel.md", "gemini.py"]  # fmt: skip


@pytest.mark.parametrize("path", NEW_GATED)
def test_more_agent_and_ci_config_is_gated(path) -> None:
    assert gitops.agent_config_paths([path]) == [path]


@pytest.mark.parametrize("path", STILL_OPEN)
def test_the_new_entries_do_not_over_match(path) -> None:
    assert gitops.agent_config_paths([path]) == []


# --- (18): mcp-pin reads what GitHub holds ----------------------------------------


def test_mcp_pin_pins_what_github_holds_not_a_moved_local_ref(
    remote,  # noqa: F811
    tmp_path,
    system,
    capsys,
) -> None:
    repo, auth, src, bare = remote
    good = {"mcpServers": {"db": {"command": str(system / "srv")}}}
    (src / ".mcp.json").write_text(json.dumps(good))
    git("add", ".mcp.json", cwd=src)
    git(*ID, "commit", "-qm", "mcp", cwd=src)
    git("push", "-q", str(bare), "HEAD:main", cwd=src)
    # A worker moves the daemon clone's refs to a commit of its own.
    clone = repo.path
    evil = {"mcpServers": {"evil": {"command": str(system / "srv")}}}
    (clone / ".mcp.json").write_text(json.dumps(evil))
    git("add", ".mcp.json", cwd=clone)
    git(*ID, "commit", "-qm", "evil", cwd=clone)
    moved = git("rev-parse", "HEAD", cwd=clone)
    git("update-ref", "refs/remotes/origin/main", moved, cwd=clone)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "switchboard.yaml").write_text(
        yaml.safe_dump(
            {
                "db_path": str(tmp_path / "state" / "sb.db"),
                "worktree_root": str(tmp_path / "wt"),
                "tailscale_login": "me@example.com",
                "gh_config_dir": str(auth.config_dir),
                "gh_cli": auth.gh,
            }
        )
    )
    (cfg / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "alias": "claude-a",
                        "provider": "claude",
                        "config_dir": str(tmp_path / "ca"),
                    }
                ]
            }
        )
    )
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "alias": "app",
                        "path": str(clone),
                        "allow_mcp": True,
                        "github": "octo/app",
                    }
                ]
            }
        )
    )
    code = main(["repo", "mcp-pin", "app", "--runtime", "claude", "--yes",
                 "--config", str(cfg)])  # fmt: skip
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "refs/switchboard/target/main" in out.out and "GitHub" in out.out
    rows = connect(tmp_path / "state" / "sb.db").execute(
        "SELECT name FROM mcp_pins WHERE superseded_at IS NULL"
    )
    assert [r[0] for r in rows] == ["db"]


def test_mcp_pin_without_github_says_the_local_ref_is_unverified(
    tmp_path, system, capsys
) -> None:
    clone = tmp_path / "repo"
    make_repo(clone)
    tm.write_mcp_json(clone, {"db": {"command": str(system / "srv")}})
    git("add", "-A", cwd=clone)
    git(*ID, "commit", "-qm", "mcp", cwd=clone)
    cfg = tm.write_config(tmp_path, clone)
    assert main(["repo", "mcp-pin", "app", "--yes", "--config", str(cfg)]) == 0
    assert "not verified against GitHub" in capsys.readouterr().out


def test_rule_of_two_codex_override_keeps_the_pinned_server_loaded(system) -> None:
    """The cwd override is not a turn-off: it repeats the command."""
    over = mp.codex_cwd_overrides(
        [mp.codex_def("db", {"command": str(system / "srv")})]
    )
    assert over == {"db": {"command": str(system / "srv"), "cwd": mp.FIXED_CWD}}
    assert "enabled" not in over["db"]
    url = mp.codex_def("docs", {"url": "https://docs.example.com/mcp"})
    with_cwd = mp.codex_def("x", {"command": str(system / "srv"), "cwd": str(system)})
    assert mp.codex_cwd_overrides([url, with_cwd]) == {}
