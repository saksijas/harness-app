"""M4S Task 10: the root side of per-role egress (spec §5.3, §5.4): the
launcher `deploy/sb-netns-exec`, `deploy/egress-setup`, `deploy/egress-probe`,
the three systemd unit templates, the sudoers rule, the hop wrappers and the
nft backstop.

These are Linux host scripts that run as root. Here they run on any host as
the test user, from a copy whose literal paths (PATH, the namespace and
egress dirs, the staging dir) point at temp dirs, with stub `ip`, `setpriv`,
`getent`, `stat`, `systemctl`, `install`, `id`, `sha256sum` and `sudo` that
record their argv and env. Real namespaces, systemd, nft and sudo are the
live checklist's (spec §16, L16-L20). Kept in its own file (not appended to
test_deploy.py, which M4R appends to in parallel).

Failure modes, written before the code.

Launcher (sb-netns-exec):
1. a namespace name outside `^sb-(ro|b-[a-z0-9][a-z0-9-]{0,23})$` (sb-x,
   sb-b-UPPER, sb-b-$(id), ../sb-ro, a newline, sb-b-, sb-b--x, 25
   characters, empty) reaches `ip`;
2. a target outside {claude, codex, probe} (bash, Claude, a path, empty), a
   missing `--`, too few arguments, or arguments to the probe are accepted;
3. the namespace is not installed (/run/netns/<ns> missing), is not an nsfs
   mount, or has no installed hosts file, and the CLI starts anyway (in the
   host namespace, or behind no proxy);
4. the worker's environment carries a name outside the target's sudoers
   list (a canary bot token, SSH_AUTH_SOCK, LD_PRELOAD, the daemon's proxy
   variables, SB_EGRESS_NS, CODEX_HOME for Claude, the git pin for the
   probe), misses a kept one, or a daemon proxy variable overrides the
   launcher's; a value is evaluated instead of passed as is;
5. the drop is incomplete: another user, no --init-groups, capabilities or
   the bounding set kept, no --no-new-privs, a wrapper path not fixed;
6. a refusal echoes a value (the daemon reads stderr);
7. a variable chooses a path or a program (SB_NETNS_DIR/SB_EGRESS_DIR, the
   caller's PATH), the script uses a here-document (the kept TMPDIR is the
   daemon's), or a step forks instead of exec'ing;
8. the probe target's empty list breaks `set -u` (bash < 4.4: macOS runs
   these tests with bash 3.2).

egress-setup:
9. a staged `namespaces` line that is not a namespace name (sb-b-A, ../x), a
   duplicate, an unsorted list, a list without sb-ro, an empty file, a blank
   line or no final newline is installed;
10. a staged hosts line with `*`, an IP (1.1.1.1), a port, upper case, a
    trailing dot, a numeric or hex last label, a scheme, a comment, a blank
    line, a duplicate, an unsorted list, 254 characters, or a header sha
    that is not the sha of the lines after it (a NUL byte included) is
    installed; a refusal echoes the line;
11. one bad file after a good one leaves the good one installed (all files
    are checked before anything is installed);
12. a symlink, a missing file or a file over 64 KiB at a staged name is
    read;
13. a hosts file not root:sbproxy 0640, a sha file not 0644, or the sha
    written before the proxy restart (the daemon would start runs against
    the old list);
14. anything is removed: rm, rmdir, unlink, `ip netns del`, `systemctl
    disable` or stop; a namespace no longer listed is not reported "no
    longer wanted: <ns> (left in place)";
15. it runs without root, with stray arguments, with a relative or `..`
    --staging dir, on a systemd without NetworkNamespacePath/LoadCredential
    (< 248), or without the sbproxy group;
16. a namespace holding an interface other than lo is accepted, or keeps a
    sha that lets the daemon start runs in it;
17. an unchanged hosts file restarts the proxy (killing every tunnel), or a
    changed one does not;
18. the bash host, namespace and numeric-label rules drift from
    egress/hosts.py and the proxy's NS_RE;
19. what it installs is not what the daemon checks (runtimes/egress
    .check_ready) and the proxy loads (egress/proxy.load_hosts).

Units, sudoers, hop, nft, probe:
20. the socket is not inside the namespace or not on 127.0.0.1:3128, or is
    ordered before its namespace exists; the namespace unit forms an
    ordering cycle at boot with sockets.target, or deletes the namespace
    on stop;
21. the proxy runs as root, keeps capabilities, restarts forever on a
    refused hosts file (exit 64), runs from another venv, or reads its
    hosts file by a path sbproxy cannot reach (/etc/switchboard is 0750);
22. the launcher's sudoers rule runs as another user or path, keeps a name
    beyond the two wrappers' lists (SB_*, proxy variables, SWITCHBOARD_*),
    misses one, or the direct lines disappear; visudo rejects the file;
23. worker-cli / codex-worker-cli with SB_EGRESS_NS do not go through the
    launcher, pass the namespace in the environment instead of as an
    argument, or change today's line without it;
24. the nft backstop rule is missing or rejects instead of dropping, or
    the API-port rule is lost;
25. the probe reads the environment or the hosts file, or misreports a
    sealed namespace, an open host namespace or a proxy that is down.
"""

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.config import RepoConfig, RepoEgress
from switchboard.core.workspace_env import IDENTITY_NAMES  # P1 Task 1
from switchboard.egress import hosts as egress_hosts
from switchboard.egress import proxy as egress_proxy
from switchboard.egress.render import NS_RE, namespaces_for, render, write_staging
from switchboard.runtimes import egress as runtime_egress
from tests.test_deploy import CODEX_WORKER, DEPLOY, WORKER, keys
from tests.test_runtime_egress import checks, make_config

LIB = "/usr/local/libexec/switchboard"
NETNS_EXEC = f"{LIB}/sb-netns-exec"
PROBE = f"{LIB}/egress-probe"
PROXY_URL = "http://127.0.0.1:3128"
NEW_SCRIPTS = ("sb-netns-exec", "egress-setup", "egress-probe")
UNITS = (
    "switchboard-netns@.service",
    "switchboard-egress@.socket",
    "switchboard-egress@.service",
)
ROOT_PATH = "export PATH=/usr/sbin:/usr/bin:/sbin:/bin"
LO_ONLY = (
    "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN mode "
    "DEFAULT group default qlen 1000\\    link/loopback 00:00:00:00:00:00 brd "
    "00:00:00:00:00:00\n"
)
PASSWD = {
    "sbworker": "sbworker:x:990:990::/home/sbworker:/usr/sbin/nologin",
    "sbcodex": "sbcodex:x:991:991::/home/sbcodex:/usr/sbin/nologin",
}


def code_lines(name: str) -> list[str]:
    """The script's lines without comments and blank lines."""
    return keys(DEPLOY / name)


def kept_by(wrapper: str) -> list[str]:
    line = next(
        x for x in keys(DEPLOY / "sudoers") if x.startswith(f"Defaults!{wrapper} ")
    )
    return line.split('env_keep += "')[1].removesuffix('"').split()


def fixed_env(user: str) -> dict[str, str]:
    return {
        "HOME": f"/home/{user}",
        "USER": user,
        "LOGNAME": user,
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HTTPS_PROXY": PROXY_URL,
        "HTTP_PROXY": PROXY_URL,
        "https_proxy": PROXY_URL,
        "http_proxy": PROXY_URL,
        "NO_PROXY": "",
        "no_proxy": "",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


# --- stubs -------------------------------------------------------------------

# Each stub is written once per session; a world's bin dir holds symlinks
# to them, and a stub finds its world (record, knobs) by the path it was
# run as (new executables are slow to start the first time on macOS).
STUB_HEAD = """\
#!{python} -S
import json, os, sys
argv = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "record.jsonl"), "a") as f:
    f.write(json.dumps({{"cmd": os.path.basename(sys.argv[0]), "argv": argv,
                        "env": dict(os.environ)}}) + "\\n")
def knob(name, default):
    try:
        with open(os.path.join(here, "knob-" + name)) as f:
            return f.read()
    except FileNotFoundError:
        return default
"""

STUB_BODIES = {
    # The launcher's exec target and the hop's sudo: record only.
    "ip": """
if argv[:1] == ["-n"] and argv[2:] == ["-o", "link", "show"]:
    sys.stdout.write(knob("links", {lo!r}))
""",
    "sudo": "",
    "setpriv": "",
    "id": """
sys.stdout.write(knob("uid", "0") + "\\n")
""",
    "getent": """
db, name = argv
if knob("missing", "") == name:
    sys.exit(2)
if db == "passwd" and name in {passwd!r}:
    print({passwd!r}[name])
elif db == "group" and name == "sbproxy":
    print("sbproxy:x:992:")
else:
    sys.exit(2)
""",
    "stat": """
print(knob("fstype", "nsfs"))
""",
    "systemctl": """
if argv == ["--version"]:
    print(knob("systemd", "systemd 252 (252.30-1~deb12u2)"))
    print("+PAM +AUDIT +SELINUX")
# M4S final fix B: an aborted egress-setup (a unit that will not start)
if argv[:1] == ["enable"] and knob("enable-fails", ""):
    sys.exit(1)
""",
    # M4S final fix B: the launcher's mask stage (sb-netns-exec MASK_SH)
    "mount": """
if knob("mount-fails", ""):
    sys.exit(32)
""",
    "sha256sum": """
import hashlib
data = open(argv[0], "rb").read() if argv[:1] not in ([], ["-"]) else None
data = sys.stdin.buffer.read() if data is None else data
print(hashlib.sha256(data).hexdigest() + "  -")
""",
    "install": """
args, mode, directory, rest = list(argv), None, False, []
while args:
    a = args.pop(0)
    if a == "-d":
        directory = True
    elif a == "-m":
        mode = int(args.pop(0), 8)
    elif a in ("-o", "-g"):
        args.pop(0)
    elif a == "--":
        rest += args
        args = []
    else:
        rest.append(a)
if directory:
    for d in rest:
        os.makedirs(d, exist_ok=True)
        os.chmod(d, mode)
else:
    src, dst = rest
    with open(src, "rb") as f:
        data = f.read()
    with open(dst, "wb") as f:
        f.write(data)
    os.chmod(dst, mode)
""",
    # Never called: anything that removes fails loudly and is recorded.
    "rm": "sys.exit(1)\n",
    "rmdir": "sys.exit(1)\n",
    "unlink": "sys.exit(1)\n",
}


_STORE: list[Path] = []


def _stub_store() -> Path:
    if not _STORE:
        store = Path(tempfile.mkdtemp(prefix="sb-deploy-stubs-"))
        head = STUB_HEAD.format(python=sys.executable)
        for name, body in STUB_BODIES.items():
            path = store / name
            path.write_text(head + body.format(lo=LO_ONLY, passwd=PASSWD))
            path.chmod(0o755)
        _STORE.append(store)
    return _STORE[0]


def make_stubs(bin_dir: Path) -> Path:
    """Fill `bin_dir` with the stubs (for PATH); returns the file each of
    them appends its call to."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    store = _stub_store()
    for name in STUB_BODIES:
        (bin_dir / name).symlink_to(store / name)
    return bin_dir / "record.jsonl"


def knob(world: SimpleNamespace, name: str, value: str) -> None:
    (world.bin / f"knob-{name}").write_text(value)


def recorded(world: SimpleNamespace, cmd: str | None = None) -> list[dict[str, Any]]:
    if not world.record.exists():
        return []
    rows = [json.loads(line) for line in world.record.read_text().splitlines()]
    return [r for r in rows if cmd is None or r["cmd"] == cmd]


def copy_with(tmp_path: Path, name: str, literals: dict[str, str]) -> Path:
    """A copy of deploy/<name> with each literal line replaced; each must be
    a whole line of the original, exactly once (as wrapper_with_root does
    for codex-worker's constants)."""
    text = (DEPLOY / name).read_text()
    lines = text.splitlines()
    for old, new in literals.items():
        assert lines.count(old) == 1, (name, old)
        lines[lines.index(old)] = new
    copy = tmp_path / f"copy-{name}"
    copy.write_text("\n".join(lines) + "\n")
    copy.chmod(0o755)
    return copy


# --- launcher ----------------------------------------------------------------

LAUNCHER_LITERALS = (
    ROOT_PATH,
    "NETNS_DIR=/run/netns",
    "EGRESS_DIR=/etc/switchboard/egress",
)


def launcher_world(
    tmp_path: Path, namespaces: tuple[str, ...] = ("sb-ro", "sb-b-platform")
) -> SimpleNamespace:
    """A launcher copy whose namespaces live in temp dirs: `<netns>/<ns>`
    (stat says nsfs unless knob fstype) and `<egress>/<ns>.hosts`."""
    w = SimpleNamespace(
        bin=tmp_path / "bin", netns=tmp_path / "netns", egress=tmp_path / "egress"
    )
    w.record = make_stubs(w.bin)
    w.netns.mkdir()
    w.egress.mkdir()
    for ns in namespaces:
        (w.netns / ns).touch()
        (w.egress / f"{ns}.hosts").write_text("# sha256 x\napi.anthropic.com\n")
    w.script = copy_with(
        tmp_path,
        "sb-netns-exec",
        {
            ROOT_PATH: f"export PATH={w.bin}:/usr/bin:/bin",
            "NETNS_DIR=/run/netns": f"NETNS_DIR={w.netns}",
            "EGRESS_DIR=/etc/switchboard/egress": f"EGRESS_DIR={w.egress}",
        },
    )
    return w


def run_launcher(
    w: SimpleNamespace, *args: str, env: dict[str, str] | None = None, cwd=None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(w.script), *args],
        env={"PATH": "/usr/bin:/bin", **(env or {})},
        cwd=cwd,
        capture_output=True,
        text=True,
    )


LAUNCHER_MESSAGES = {
    "usage": "usage: sb-netns-exec <ns> <claude|codex|probe> -- <args>",
    "dashdash": "missing --",
    "ns": "bad namespace name",
    "target": "unknown target",
    "probe": "probe takes no arguments",
    "netns": "namespace is not installed; run egress-setup",
    "nsfs": "not a network namespace",
    "hosts": "namespace has no hosts file; run egress-setup",
    "user": "worker user missing",
}


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (("sb-ro", "claude"), "usage"),
        (("sb-ro",), "usage"),
        ((), "usage"),
        (("sb-ro", "claude", "-p", "x"), "dashdash"),
        (("sb-ro", "claude", "x", "--"), "dashdash"),
        (("sb-x", "claude", "--"), "ns"),
        (("sb-b-UPPER", "claude", "--"), "ns"),
        (("sb-b-$(id)", "claude", "--"), "ns"),
        (("../sb-ro", "claude", "--"), "ns"),
        (("sb-ro/..", "claude", "--"), "ns"),
        (("sb-ro\n", "claude", "--"), "ns"),
        (("sb-ro ", "claude", "--"), "ns"),
        (("sb-b-", "claude", "--"), "ns"),
        (("sb-b--x", "claude", "--"), "ns"),
        (("sb-b-a_b", "claude", "--"), "ns"),
        (("sb-b-" + "a" * 25, "claude", "--"), "ns"),
        (("", "claude", "--"), "ns"),
        (("-rf", "claude", "--"), "ns"),
        (("sb-ro", "bash", "--", "-c", "id"), "target"),
        (("sb-ro", "Claude", "--"), "target"),
        (("sb-ro", "../claude-worker", "--"), "target"),
        (("sb-ro", f"{LIB}/claude-worker", "--"), "target"),
        (("sb-ro", "", "--"), "target"),
        (("sb-ro", "probe", "--", "x"), "probe"),
        (("sb-b-missing", "claude", "--"), "netns"),
    ],
)
def test_launcher_refuses_with_a_constant_message(tmp_path, args, why):  # 1-3, 6
    w = launcher_world(tmp_path)
    proc = run_launcher(w, *args)
    assert proc.returncode == 64, proc.stderr
    assert proc.stderr == f"sb-netns-exec: {LAUNCHER_MESSAGES[why]}\n"
    assert proc.stdout == ""
    assert recorded(w, "ip") == []  # nothing entered
    for arg in args:
        if arg not in ("", "--", "claude", "codex", "probe", "sb-ro"):
            assert arg.strip() not in proc.stderr.removeprefix("sb-netns-exec: ")


def test_launcher_refuses_a_namespace_that_is_not_nsfs(tmp_path):  # 3
    w = launcher_world(tmp_path)
    knob(w, "fstype", "tmpfs")
    proc = run_launcher(w, "sb-ro", "claude", "--", "-p", "x")
    assert proc.returncode == 64
    assert proc.stderr == f"sb-netns-exec: {LAUNCHER_MESSAGES['nsfs']}\n"
    assert recorded(w, "ip") == []
    # stat is asked about the namespace path, as root sees it.
    (call,) = recorded(w, "stat")
    assert call["argv"] == ["-f", "-c", "%T", "--", str(w.netns / "sb-ro")]


def test_launcher_refuses_a_namespace_without_a_hosts_file(tmp_path):  # 3
    w = launcher_world(tmp_path)
    (w.netns / "sb-b-nohosts").touch()
    proc = run_launcher(w, "sb-b-nohosts", "codex", "--", "app-server")
    assert proc.returncode == 64
    assert proc.stderr == f"sb-netns-exec: {LAUNCHER_MESSAGES['hosts']}\n"
    assert recorded(w, "ip") == []


def test_launcher_refuses_a_missing_worker_user(tmp_path):  # 5
    w = launcher_world(tmp_path)
    knob(w, "missing", "sbcodex")
    proc = run_launcher(w, "sb-ro", "codex", "--", "app-server")
    assert proc.returncode == 64
    assert proc.stderr == f"sb-netns-exec: {LAUNCHER_MESSAGES['user']}\n"
    assert recorded(w, "ip") == []


HOSTILE = {
    "SWITCHBOARD_TELEGRAM_TOKEN": "canary-telegram",
    "GH_TOKEN": "canary-gh",
    "LINEAR_API_KEY": "canary-linear",
    "SSH_AUTH_SOCK": "/tmp/canary-agent.sock",
    "LD_PRELOAD": "/tmp/canary.so",
    "HTTPS_PROXY": "http://evil.example:8080",
    "https_proxy": "http://evil.example:8080",
    "NO_PROXY": "*",
    "SB_EGRESS_NS": "sb-ro",
    "SB_NETNS_DIR": "/tmp/canary-netns",
    "PYTHONPATH": "/tmp/canary-py",
}


def union_env(cwd: Path) -> dict[str, str]:
    """Every name either wrapper keeps, with a recognisable value (PWD is
    bash's own: it must name the cwd), plus hostile names."""
    names = set(kept_by(WORKER)) | set(kept_by(CODEX_WORKER))
    env = {n: f"v-{n}" for n in names}
    env["PWD"] = str(cwd)
    # A value is passed as one argument, never evaluated.
    env["GIT_CONFIG_VALUE_0"] = "$(touch /tmp/canary-eval) `id` x y\nz"
    env.update(HOSTILE)
    return env


def launched(w: SimpleNamespace) -> tuple[list[str], dict[str, str], list[str]]:
    """The recorded `ip` call: (argv before env -i's list, the env list as
    a dict, the wrapper and its arguments)."""
    (call,) = recorded(w, "ip")
    argv = call["argv"]
    start = argv.index("-i") + 1
    wrapper_at = next(i for i in range(start, len(argv)) if "=" not in argv[i])
    pairs = argv[start:wrapper_at]
    env = dict(p.split("=", 1) for p in pairs)
    assert len(env) == len(pairs)  # no name twice
    return argv[:start], env, argv[wrapper_at:]


def mask_script() -> str:
    """M4S final fix B: sb-netns-exec's MASK_SH, as bash builds it from its
    `MASK_SH=` and `MASK_SH+=` literal lines."""
    parts = []
    for line in code_lines("sb-netns-exec"):
        if line.startswith(("MASK_SH='", "MASK_SH+='")):
            assert line.endswith("'"), line
            parts.append(line.split("='", 1)[1][:-1])
    assert parts
    return "".join(parts)


def drop_prefix(ns: str, user: str) -> list[str]:
    # M4S final fix B, a deliberate change: a private mount namespace masks
    # the host's daemon sockets (MASK_SH) between `ip netns exec` and the
    # drop (was: `ip netns exec <ns> setpriv ...`).
    return [
        "netns", "exec", ns,
        "unshare", "--mount", "--propagation", "private", "--",
        "/bin/bash", "-c", mask_script(), "sb-netns-exec",
        "setpriv", f"--reuid={user}", f"--regid={user}",
        "--init-groups", "--inh-caps=-all", "--bounding-set=-all",
        "--no-new-privs", "--", "/usr/bin/env", "-i",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("target", "user", "wrapper", "names"),
    [
        ("claude", "sbworker", f"{LIB}/claude-worker", lambda: kept_by(WORKER)),
        ("codex", "sbcodex", f"{LIB}/codex-worker", lambda: kept_by(CODEX_WORKER)),
    ],
)
def test_launcher_enters_the_namespace_as_the_targets_user(
    tmp_path, target, user, wrapper, names
):  # 4, 5
    w = launcher_world(tmp_path)
    env = union_env(tmp_path)
    proc = run_launcher(
        w, "sb-b-platform", target, "--", "-p", "x y", env=env, cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr
    prefix, got, tail = launched(w)
    assert prefix == drop_prefix("sb-b-platform", user)
    assert tail == [wrapper, "-p", "x y"]
    # Exactly the names sudo keeps for this wrapper's direct line, with the
    # caller's values, plus the launcher's fixed ones.
    want = {n: env[n] for n in names()}
    assert got == {**want, **fixed_env(user)}
    flat = "\n".join(recorded(w, "ip")[0]["argv"])
    for value in HOSTILE.values():
        if value != "sb-ro":
            assert value not in flat, value
    for name in ("SSH_AUTH_SOCK", "LD_PRELOAD", "SB_EGRESS_NS", "PYTHONPATH"):
        assert name not in got
    assert not Path("/tmp/canary-eval").exists()


def test_launcher_passes_only_names_that_are_set(tmp_path):  # 4
    w = launcher_world(tmp_path)
    proc = run_launcher(
        w, "sb-ro", "claude", "--", "--print", env={"CLAUDE_CONFIG_DIR": "/a"},
        cwd=tmp_path,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    _, got, tail = launched(w)
    # PWD is bash's own variable: always the working directory.
    want = {"CLAUDE_CONFIG_DIR": "/a", "PWD": str(tmp_path), **fixed_env("sbworker")}
    assert got == want
    assert tail == [f"{LIB}/claude-worker", "--print"]


def test_launcher_probe_gets_no_worker_env(tmp_path):  # 4, 8
    w = launcher_world(tmp_path)
    proc = run_launcher(
        w, "sb-ro", "probe", "--", env=union_env(tmp_path), cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr
    prefix, got, tail = launched(w)
    assert prefix == drop_prefix("sb-ro", "sbworker")
    assert got == fixed_env("sbworker")
    assert tail == [PROBE]


def test_launcher_ignores_test_style_overrides(tmp_path):  # 7
    # The copy's own dirs are empty; dirs named by variables are not read.
    w = launcher_world(tmp_path, namespaces=())
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "sb-ro").touch()
    (elsewhere / "sb-ro.hosts").write_text("x.example.com\n")
    env = {"SB_NETNS_DIR": str(elsewhere), "SB_EGRESS_DIR": str(elsewhere),
           "NETNS_DIR": str(elsewhere), "EGRESS_DIR": str(elsewhere)}  # fmt: skip
    proc = run_launcher(w, "sb-ro", "claude", "--", env=env)
    assert proc.returncode == 64
    assert proc.stderr == f"sb-netns-exec: {LAUNCHER_MESSAGES['netns']}\n"


def test_launcher_paths_are_literals_and_every_step_execs():  # 5, 7
    lines = code_lines("sb-netns-exec")
    text = "\n".join(lines)
    assert (DEPLOY / "sb-netns-exec").read_text().startswith("#!/bin/bash\n")
    for literal in LAUNCHER_LITERALS:
        assert literal in lines, literal
    # PATH is set before any command runs; LC_ALL=C for the regex.
    assert lines[:3] == ["set -euo pipefail", "export LC_ALL=C", ROOT_PATH]
    # P1 Task 1: the run identity names are kept; no other SB_ name
    bare = text
    for name in IDENTITY_NAMES:
        bare = bare.replace(name, "")
    assert "SB_" not in bare  # no test override at all
    # end P1 Task 1
    assert "<<" not in text  # no here-document or here-string
    assert f"NS_RE='^{NS_RE.pattern}$'" in lines
    assert "LIB=/usr/local/libexec/switchboard" in lines
    for target, user, wrapper in (
        ("claude", "sbworker", "$LIB/claude-worker"),
        ("codex", "sbcodex", "$LIB/codex-worker"),
        ("probe", "sbworker", "$LIB/egress-probe"),
    ):
        assert f"{target}) user={user} wrapper={wrapper}" in text, target
    execs = [ln for ln in lines if ln.startswith("exec ")]
    # M4S final fix B, a deliberate change: the mask stage comes first (was:
    # `exec ip netns exec "$ns" setpriv --reuid="$user" ...`).
    assert execs == [
        'exec ip netns exec "$ns" unshare --mount --propagation private -- \\'
    ]
    assert '/bin/bash -c "$MASK_SH" sb-netns-exec \\' in lines
    assert 'setpriv --reuid="$user" --regid="$user" --init-groups \\' in lines


# M4S final fix B (C2, the Unix-socket DNS bypass). A network namespace does
# not isolate Unix sockets that have a filesystem path: inside `sb-ro` or
# `sb-b-*` (excluded_commands, approved Codex escapes, MCP servers, Claude
# Bash without its seccomp helper) the system D-Bus and systemd-resolved
# answer `getaddrinfo("<data>.attacker.tld")` through the host. Failure
# modes, written before the code:
# 26. /run/dbus, /run/systemd/resolve, /run/user or another daemon socket
#     dir (a real /var/run, LXD, Incus, /tmp/.X11-unix) stays visible to the
#     CLI; the list drifts from check-worker's;
# 27. the masks land in the host's mount namespace (no private one), or
#     after the drop to the worker user (which cannot mount);
# 28. a symlink in the list is mounted over, or a missing dir aborts;
# 29. a failed mount still starts the CLI (fail open), or the refusal
#     echoes a value or is not exit 64;
# 30. the mask stage forks instead of exec'ing, takes the caller's PATH or
#     a value of the caller as a path.
MASK_DIRS_LINE = (
    "MASK_SH='for d in /run /var/run /var/lib/lxd /var/snap/lxd/common/lxd "
    "/var/lib/incus /tmp/.X11-unix; do'"
)
MASK_FAILED = "sb-netns-exec: cannot mask the daemon sockets"


def test_launcher_masks_the_daemon_socket_dirs_statically():  # 26-30
    from switchboard.workflow.validation import SOCKET_DIRS

    lines = code_lines("sb-netns-exec")
    assert MASK_DIRS_LINE in lines
    dirs = MASK_DIRS_LINE.split("for d in ", 1)[1].split("; do", 1)[0].split()
    assert dirs[0] == "/run" and set(SOCKET_DIRS) <= set(dirs)
    assert "/tmp/.X11-unix" in dirs
    script = mask_script()
    assert '[ -d "$d" ] && [ ! -L "$d" ]' in script
    assert (
        "mount -t tmpfs -o mode=0755,nosuid,nodev,noexec,size=16k "
        'switchboard-mask "$d"' in script
    )
    assert f'echo "{MASK_FAILED}" >&2; exit 64;' in script
    assert script.endswith(' exec "$@"')
    # Only literals: no caller value names a path or a program.
    assert "$1" not in script and "${" not in script and "PATH" not in script
    # The mask stage runs as root in its own mount namespace, before setpriv.
    text = "\n".join(lines)
    assert (
        text.index("unshare --mount --propagation private --")
        < text.index('"$MASK_SH"')
        < text.index("setpriv --reuid")
    )


def mask_world(tmp_path: Path) -> tuple[SimpleNamespace, str, list[Path]]:
    """MASK_SH with its dir list pointed at temp paths: a real dir, a link
    to it (/var/run), a file, a missing one, another real dir."""
    w = SimpleNamespace(bin=tmp_path / "bin")
    w.record = make_stubs(w.bin)
    run = tmp_path / "run"
    run.mkdir()
    link = tmp_path / "var-run"
    link.symlink_to(run)
    afile = tmp_path / "a-file"
    afile.write_text("")
    lxd = tmp_path / "lxd"
    lxd.mkdir()
    dirs = [run, link, afile, tmp_path / "missing", lxd]
    script = mask_script()
    old = MASK_DIRS_LINE.split("='", 1)[1][:-1]
    assert script.startswith(old)
    script = "for d in " + " ".join(str(d) for d in dirs) + "; do" + script[len(old) :]
    return w, script, [run, lxd]


def run_mask(w: SimpleNamespace, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script, "sb-netns-exec", "setpriv", "--reuid=sbworker",
         "--", "x y"],
        env={"PATH": f"{w.bin}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )  # fmt: skip


def test_mask_stage_mounts_each_real_dir_then_execs(tmp_path):  # 26, 28, 30
    w, script, real = mask_world(tmp_path)
    proc = run_mask(w, script)
    assert proc.returncode == 0, proc.stderr
    assert [c["argv"] for c in recorded(w, "mount")] == [
        ["-t", "tmpfs", "-o", "mode=0755,nosuid,nodev,noexec,size=16k",
         "switchboard-mask", str(d)]
        for d in real
    ]  # fmt: skip
    (call,) = recorded(w, "setpriv")
    assert call["argv"] == ["--reuid=sbworker", "--", "x y"]
    order = [c["cmd"] for c in recorded(w)]
    assert order == ["mount", "mount", "setpriv"]


def test_a_failed_mask_never_starts_the_cli(tmp_path):  # 29
    w, script, _ = mask_world(tmp_path)
    knob(w, "mount-fails", "1")
    proc = run_mask(w, script)
    assert proc.returncode == 64
    assert proc.stderr == MASK_FAILED + "\n" and proc.stdout == ""
    assert recorded(w, "setpriv") == []
    assert len(recorded(w, "mount")) == 1  # the first failure stops it


linux_root_unshare = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or shutil.which("unshare") is None,
    reason="needs Linux, root and util-linux unshare (live: L25)",
)


@linux_root_unshare
def test_mask_stage_hides_the_dbus_and_resolved_sockets_for_real(tmp_path):  # 26, 27
    probe = (
        "import os, socket\n"
        "for p in ('/run/dbus/system_bus_socket',"
        " '/run/systemd/resolve/io.systemd.Resolve'):\n"
        "    s = socket.socket(socket.AF_UNIX)\n"
        "    try:\n"
        "        s.connect(p)\n"
        "        print('open', p)\n"
        "    except OSError:\n"
        "        print('blocked', p)\n"
        "print('run', sorted(os.listdir('/run')))\n"
    )
    before = sorted(os.listdir("/run"))
    proc = subprocess.run(
        ["unshare", "--mount", "--propagation", "private", "--", "/bin/bash", "-c",
         mask_script(), "sb-netns-exec", sys.executable, "-I", "-c", probe],
        capture_output=True, text=True,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert "open" not in proc.stdout.split()
    assert "run []" in proc.stdout
    assert sorted(os.listdir("/run")) == before  # the host's /run is untouched


# --- hop wrappers --------------------------------------------------------------


def hop(tmp_path: Path, name: str) -> SimpleNamespace:
    w = SimpleNamespace(bin=tmp_path / "bin")
    w.record = make_stubs(w.bin)
    text = (DEPLOY / name).read_text()
    assert text.count("/usr/bin/sudo") == 2
    w.script = tmp_path / name
    w.script.write_text(text.replace("/usr/bin/sudo", str(w.bin / "sudo")))
    return w


@pytest.mark.parametrize(
    ("name", "target", "user", "worker"),
    [
        ("worker-cli", "claude", "sbworker", WORKER),
        ("codex-worker-cli", "codex", "sbcodex", CODEX_WORKER),
    ],
)
def test_hop_goes_through_the_launcher_only_with_a_namespace(
    tmp_path, name, target, user, worker
):  # 23
    w = hop(tmp_path, name)
    for env, want in (
        (
            {"SB_EGRESS_NS": "sb-ro"},
            ["-n", "--", NETNS_EXEC, "sb-ro", target, "--", "-p", "x y"],
        ),
        (
            {"SB_EGRESS_NS": "sb-b-platform"},
            ["-n", "--", NETNS_EXEC, "sb-b-platform", target, "--", "-p", "x y"],
        ),
        # The launcher refuses a bad name; the hop passes it as an argument.
        (
            {"SB_EGRESS_NS": "../x"},
            ["-n", "--", NETNS_EXEC, "../x", target, "--", "-p", "x y"],
        ),
        ({}, ["-n", "-u", user, "--", worker, "-p", "x y"]),
        ({"SB_EGRESS_NS": ""}, ["-n", "-u", user, "--", worker, "-p", "x y"]),
    ):
        w.record.unlink(missing_ok=True)
        proc = subprocess.run(
            ["bash", str(w.script), "-p", "x y"],
            env={"PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        (call,) = recorded(w, "sudo")
        assert call["argv"] == want, env


def test_hop_lines_are_fixed_execs():  # 23
    for name, target in (("worker-cli", "claude"), ("codex-worker-cli", "codex")):
        lines = code_lines(name)
        line = f'exec /usr/bin/sudo -n -- {NETNS_EXEC} "$SB_EGRESS_NS" {target} -- "$@"'
        assert line in lines, name
        assert 'if [[ -n "${SB_EGRESS_NS:-}" ]]; then' in lines
        assert lines.index(line) < max(i for i, ln in enumerate(lines) if "-u sb" in ln)


# --- egress-setup --------------------------------------------------------------

SETUP_LITERALS = (
    ROOT_PATH,
    "STAGING=/srv/switchboard/egress-staging",
    "EGRESS_DIR=/etc/switchboard/egress",
    "NETNS_ETC=/etc/netns",
)


def setup_world(tmp_path: Path, config=None) -> SimpleNamespace:
    """egress-setup's copy with temp staging, egress and /etc/netns dirs;
    staging rendered from `config` (default: the T11 server config) by the
    daemon's own write_staging."""
    w = SimpleNamespace(
        bin=tmp_path / "bin",
        staging=tmp_path / "staging",
        egress=tmp_path / "etc-egress",
        netns_etc=tmp_path / "etc-netns",
    )
    w.record = make_stubs(w.bin)
    w.config = config if config is not None else make_config(tmp_path, server=True)
    write_staging(w.config, w.staging)
    w.script = copy_with(
        tmp_path,
        "egress-setup",
        {
            ROOT_PATH: f"export PATH={w.bin}:/usr/bin:/bin",
            "STAGING=/srv/switchboard/egress-staging": f"STAGING={w.staging}",
            "EGRESS_DIR=/etc/switchboard/egress": f"EGRESS_DIR={w.egress}",
            "NETNS_ETC=/etc/netns": f"NETNS_ETC={w.netns_etc}",
        },
    )
    return w


def run_setup(w: SimpleNamespace, *args: str) -> subprocess.CompletedProcess:
    w.record.unlink(missing_ok=True)
    return subprocess.run(
        ["bash", str(w.script), *args],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )


def stage(w: SimpleNamespace, name: str, body: str, header: str | None = None):
    """Write a staged hosts file whose header is the sha of `body` (so a
    refusal is for the body's rule, not the sha) unless `header` is given."""
    sha = hashlib.sha256(body.encode("latin-1")).hexdigest()
    head = header if header is not None else f"# sha256 {sha}\n"
    (w.staging / name).write_bytes((head + body).encode("latin-1"))


def assert_nothing_installed(w: SimpleNamespace) -> None:
    assert recorded(w, "install") == []
    assert [c["argv"] for c in recorded(w, "systemctl")] in ([], [["--version"]])
    assert not w.egress.exists()


def assert_never_removes(w: SimpleNamespace) -> None:
    for call in recorded(w):
        assert call["cmd"] not in ("rm", "rmdir", "unlink"), call
        joined = " ".join(call["argv"])
        for word in ("netns del", "netns delete", "disable", "stop", "mask"):
            assert word not in joined, call


def test_setup_installs_what_the_daemon_checks_and_the_proxy_loads(tmp_path):  # 13, 19
    w = setup_world(tmp_path)
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    spaces = namespaces_for(w.config)
    assert list(spaces) == ["sb-b-app", "sb-b-platform", "sb-ro"]
    files = render(w.config)
    work = w.egress / ".setup"
    installs = [c["argv"] for c in recorded(w, "install")]
    assert ["-d", "-m", "0755", "-o", "root", "-g", "root", "--",
            str(w.egress), str(w.netns_etc)] in installs  # fmt: skip
    assert ["-d", "-m", "0700", "-o", "root", "-g", "root", "--", str(work)] in installs
    netns = tmp_path / "run-netns"
    netns.mkdir()
    for ns, hosts in spaces.items():
        hosts_file, sha_file = w.egress / f"{ns}.hosts", w.egress / f"{ns}.sha256"
        assert hosts_file.read_text() == files[f"{ns}.hosts"]
        sha = hashlib.sha256("".join(f"{h}\n" for h in hosts).encode()).hexdigest()
        assert sha_file.read_text() == f"{sha}\n"
        assert oct(hosts_file.stat().st_mode & 0o777) == "0o640"
        assert oct(sha_file.stat().st_mode & 0o777) == "0o644"
        assert ["-m", "0640", "-o", "root", "-g", "sbproxy", "--",
                str(work / f"{ns}.hosts"), str(hosts_file)] in installs  # fmt: skip
        assert ["-m", "0644", "-o", "root", "-g", "root", "--",
                str(work / f"{ns}.sha256"), str(sha_file)] in installs  # fmt: skip
        resolv = w.netns_etc / ns / "resolv.conf"
        assert resolv.read_text() == ""
        assert ["-m", "0644", "-o", "root", "-g", "root", "--", "/dev/null",
                str(resolv)] in installs  # fmt: skip
        # What the daemon checks before every session open, and what the
        # namespace's proxy loads.
        (netns / ns).touch()
        plan = runtime_egress.EgressPlan(
            "netns", ns, hosts, (), runtime_egress.render.content_sha256(hosts)
        )
        runtime_egress.check_ready(plan, w.egress, netns)
        assert egress_proxy.load_hosts(hosts_file) == frozenset(hosts)
    calls = [c["argv"] for c in recorded(w, "systemctl")]
    for ns in spaces:
        assert ["enable", "--now", f"switchboard-netns@{ns}.service",
                f"switchboard-egress@{ns}.socket"] in calls  # fmt: skip
        assert ["try-restart", f"switchboard-egress@{ns}.service"] in calls
    assert [c["argv"] for c in recorded(w, "ip")] == [
        ["-n", ns, "-o", "link", "show"] for ns in spaces
    ]
    for ns in spaces:
        assert f"egress-setup: installed {ns} (" in proc.stdout
    assert "no longer wanted" not in proc.stdout
    assert_never_removes(w)


def test_setup_writes_the_sha_last(tmp_path):  # 13
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    for ns in namespaces_for(w.config):
        order = []
        for call in recorded(w):
            joined = " ".join(call["argv"])
            if call["cmd"] == "install" and joined.endswith(f"/{ns}.hosts"):
                order.append("hosts")
            elif call["cmd"] == "systemctl" and f"switchboard-netns@{ns}." in joined:
                order.append("enable")
            elif call["cmd"] == "ip" and ns in call["argv"]:
                order.append("lo")
            elif (
                call["cmd"] == "systemctl"
                and "try-restart" in joined
                and (f"@{ns}." in joined)
            ):
                order.append("restart")
            elif call["cmd"] == "install" and joined.endswith(f"/{ns}.sha256"):
                order.append("sha")
        # M4S final fix B, a deliberate change: a changed namespace's sha is
        # first overwritten with `pending` (was: ["hosts", "enable", "lo",
        # "restart", "sha"]); the sha a run starts against is still last.
        assert order == ["sha", "hosts", "enable", "lo", "restart", "sha"], ns
    # Unchanged on the next run: no `pending`, the sha rewritten last.
    assert run_setup(w).returncode == 0
    for ns in namespaces_for(w.config):
        shas = [
            c for c in recorded(w, "install")
            if " ".join(c["argv"]).endswith(f"/{ns}.sha256")
        ]  # fmt: skip
        assert len(shas) == 1, ns


# M4S final fix B: "changed" comes from the installed <ns>.sha256, and a
# changed namespace's sha is overwritten with `pending` before its hosts file
# is. Failure modes, written before the code:
# 31. a run that installed a new hosts file and then aborted (the lo check
#     refused, a unit would not start) leaves the hosts file current, so the
#     next run compares equal files, never restarts the proxy, and writes
#     the sha: the daemon starts runs while the proxy still enforces the
#     old (possibly wider) list;
# 32. after such an abort, the operator renders the old list again: the
#     sha still names it, the run restarts nothing, but a proxy started in
#     between (socket activation, a crash restart) loaded the aborted list.
def _restarts(w) -> list[list[str]]:
    calls = [c["argv"] for c in recorded(w, "systemctl")]
    return [argv for argv in calls if argv[0] == "try-restart"]


def _widen_app(w) -> str:
    """Stage sb-b-app's hosts plus one more (a wider list); its body."""
    body = (w.staging / "sb-b-app.hosts").read_text().split("\n", 1)[1]
    hosts = sorted({*body.split(), "wider.example.com"})
    new = "".join(f"{h}\n" for h in hosts)
    stage(w, "sb-b-app.hosts", new)
    return new


def test_setup_restarts_after_an_aborted_run_refused_by_the_lo_check(tmp_path):  # 31
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    new = _widen_app(w)
    knob(w, "links", LO_ONLY + "7: veth0@if8: <BROADCAST,UP> mtu 1500\n")
    proc = run_setup(w)
    assert proc.returncode == 64
    assert (w.egress / "sb-b-app.hosts").read_text().endswith(new)  # installed
    (w.bin / "knob-links").unlink()
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert _restarts(w) == [["try-restart", "switchboard-egress@sb-b-app.service"]]
    assert "installed sb-b-app (" in proc.stdout and "changed)" in proc.stdout
    sha = hashlib.sha256(new.encode()).hexdigest()
    assert (w.egress / "sb-b-app.sha256").read_text() == f"{sha}\n"


def test_setup_restarts_after_a_unit_failure_aborted_it(tmp_path):  # 31
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    old_sha = (w.egress / "sb-b-app.sha256").read_text()
    _widen_app(w)
    knob(w, "enable-fails", "1")
    proc = run_setup(w)
    assert proc.returncode != 0
    # No run may start against the half-installed namespace.
    marker = (w.egress / "sb-b-app.sha256").read_text()
    assert marker == "pending\n" and marker != old_sha
    (w.bin / "knob-enable-fails").unlink()
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert ["try-restart", "switchboard-egress@sb-b-app.service"] in _restarts(w)


def test_setup_restarts_when_an_aborted_list_is_rendered_back(tmp_path):  # 32
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    original = (w.staging / "sb-b-app.hosts").read_bytes()
    _widen_app(w)
    knob(w, "enable-fails", "1")
    assert run_setup(w).returncode != 0
    (w.bin / "knob-enable-fails").unlink()
    (w.staging / "sb-b-app.hosts").write_bytes(original)  # the old list again
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert ["try-restart", "switchboard-egress@sb-b-app.service"] in _restarts(w)
    assert (w.egress / "sb-b-app.hosts").read_bytes() == original


def test_setup_restarts_only_a_proxy_whose_hosts_changed(tmp_path):  # 17
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    again = run_setup(w)
    assert again.returncode == 0, again.stderr
    assert not [c for c in recorded(w, "systemctl") if c["argv"][0] == "try-restart"]
    # platform's builder gains a host: only its proxy restarts.
    platform = next(r for r in w.config.repos if r.alias == "platform")
    platform.egress = RepoEgress(hosts=["files.pythonhosted.org", "pypi.org"])
    write_staging(w.config, w.staging)
    changed = run_setup(w)
    assert changed.returncode == 0, changed.stderr
    restarts = [
        c["argv"] for c in recorded(w, "systemctl") if c["argv"][0] == "try-restart"
    ]
    assert restarts == [["try-restart", "switchboard-egress@sb-b-platform.service"]]
    assert "files.pythonhosted.org" in (w.egress / "sb-b-platform.hosts").read_text()
    assert_never_removes(w)


def test_setup_leaves_a_namespace_that_is_no_longer_wanted(tmp_path):  # 14
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    kept = {p.name: p.read_bytes() for p in w.egress.iterdir() if p.is_file()}
    w.config.repos[:] = [r for r in w.config.repos if r.alias != "app"]
    write_staging(w.config, w.staging)
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert "egress-setup: no longer wanted: sb-b-app (left in place)\n" in proc.stdout
    assert proc.stdout.count("no longer wanted") == 1
    for name in ("sb-b-app.hosts", "sb-b-app.sha256"):
        assert (w.egress / name).read_bytes() == kept[name]
    assert not [c for c in recorded(w) if "sb-b-app" in " ".join(c["argv"])]
    assert_never_removes(w)


def namespaces_case(text: str):
    return lambda w: (w.staging / "namespaces").write_text(text)


def hosts_case(body: str, ns: str = "sb-ro"):
    return lambda w: stage(w, f"{ns}.hosts", body)


def _symlinked(w):
    real = w.staging.parent / "elsewhere.hosts"
    real.write_bytes((w.staging / "sb-ro.hosts").read_bytes())
    (w.staging / "sb-ro.hosts").unlink()
    (w.staging / "sb-ro.hosts").symlink_to(real)


def _missing(w):
    (w.staging / "sb-ro.hosts").unlink()


def _big(w):
    stage(w, "sb-ro.hosts", "".join(f"h{i:05d}.example.com\n" for i in range(4000)))


def _bad_sha(w):
    stage(w, "sb-ro.hosts", "api.anthropic.com\n",
          header=f"# sha256 {'0' * 64}\n")  # fmt: skip


def _no_header(w):
    (w.staging / "sb-ro.hosts").write_text("api.anthropic.com\n")


def _nul(w):
    body = "api.anthropic.com\0\nclaude.ai\n"
    stage(w, "sb-ro.hosts", body)  # the header is the sha of the raw bytes


def _edited_after_render(w):
    path = w.staging / "sb-ro.hosts"
    path.write_text(path.read_text() + "zz.example.com\n")


SETUP_REFUSALS = {
    "ns upper": (namespaces_case("sb-b-A\nsb-ro\n"), "namespaces"),
    "ns traversal": (namespaces_case("../x\nsb-ro\n"), "namespaces"),
    "ns injection": (namespaces_case("sb-b-$(id)\nsb-ro\n"), "namespaces"),
    "ns duplicate": (namespaces_case("sb-ro\nsb-ro\n"), "namespaces"),
    "ns unsorted": (namespaces_case("sb-ro\nsb-b-app\n"), "namespaces"),
    "ns without sb-ro": (namespaces_case("sb-b-app\n"), "namespaces"),
    "ns empty": (namespaces_case(""), "namespaces"),
    "ns blank line": (namespaces_case("sb-b-app\n\nsb-ro\n"), "namespaces"),
    "ns no final newline": (namespaces_case("sb-b-app\nsb-ro"), "namespaces"),
    "wildcard": (hosts_case("*.npmjs.org\napi.anthropic.com\n"), "sb-ro.hosts"),
    "ip": (hosts_case("1.1.1.1\napi.anthropic.com\n"), "sb-ro.hosts"),
    "port": (hosts_case("api.anthropic.com\npypi.org:443\n"), "sb-ro.hosts"),
    "upper": (hosts_case("api.anthropic.com\npypi.ORG\n"), "sb-ro.hosts"),
    "trailing dot": (hosts_case("api.anthropic.com\npypi.org.\n"), "sb-ro.hosts"),
    "numeric label": (hosts_case("api.anthropic.com\nexample.123\n"), "sb-ro.hosts"),
    "hex label": (hosts_case("a.0x7f\napi.anthropic.com\n"), "sb-ro.hosts"),
    "scheme": (hosts_case("api.anthropic.com\nhttps://pypi.org\n"), "sb-ro.hosts"),
    "comment": (hosts_case("# x\napi.anthropic.com\n"), "sb-ro.hosts"),
    "blank": (hosts_case("api.anthropic.com\n\nclaude.ai\n"), "sb-ro.hosts"),
    "space": (hosts_case("api.anthropic.com \nclaude.ai\n"), "sb-ro.hosts"),
    "carriage return": (hosts_case("api.anthropic.com\r\nclaude.ai\n"), "sb-ro.hosts"),
    "duplicate": (hosts_case("claude.ai\nclaude.ai\n"), "sb-ro.hosts"),
    "unsorted": (hosts_case("claude.ai\napi.anthropic.com\n"), "sb-ro.hosts"),
    "too long": (
        hosts_case(".".join(["a" * 63] * 4) + "\n"),  # 255 characters
        "sb-ro.hosts",
    ),
    "no host": (hosts_case(""), "sb-ro.hosts"),
    "no final newline": (hosts_case("api.anthropic.com\nclaude.ai"), "sb-ro.hosts"),
    "header mismatch": (_bad_sha, "sb-ro.hosts"),
    "edited after render": (_edited_after_render, "sb-ro.hosts"),
    "no header": (_no_header, "sb-ro.hosts"),
    "nul byte": (_nul, "sb-ro.hosts"),
    "symlink": (_symlinked, "sb-ro.hosts"),
    "missing": (_missing, "sb-ro.hosts"),
    "over 64 KiB": (_big, "sb-ro.hosts"),
    # A bad builder file after a good one: nothing at all is installed.
    "second file bad": (
        hosts_case("*.evil.com\napi.anthropic.com\n", ns="sb-b-platform"),
        "sb-b-platform.hosts",
    ),
}


@pytest.mark.parametrize("case", list(SETUP_REFUSALS))
def test_setup_refuses_bad_staging_before_installing_anything(tmp_path, case):  # 9-12
    w = setup_world(tmp_path)
    mutate, where = SETUP_REFUSALS[case]
    mutate(w)
    proc = run_setup(w)
    assert proc.returncode == 64, (proc.stdout, proc.stderr)
    assert proc.stderr.startswith("egress-setup: "), proc.stderr
    assert where in proc.stderr, proc.stderr
    assert proc.stdout == ""
    for leak in ("npmjs", "1.1.1.1", ":443", "ORG", "123", "0x7f", "https", "evil",
                 "$(id)", "../x", "zz.example"):  # fmt: skip
        assert leak not in proc.stderr, (case, proc.stderr)
    assert_nothing_installed(w)


@pytest.mark.parametrize(
    ("args", "knobs", "message"),
    [
        (("x",), {}, "usage"),
        (("--staging",), {}, "usage"),
        (("--staging", "rel/dir"), {}, "--staging takes"),
        (("--staging", "/srv/../etc"), {}, "--staging takes"),
        (("--staging", "/srv/a b"), {}, "--staging takes"),
        ((), {"uid": "1000"}, "run as root"),
        ((), {"systemd": "systemd 247 (247.3-7)"}, "systemd 248 or later"),
        ((), {"systemd": "not systemd"}, "systemd 248 or later"),
        ((), {"missing": "sbproxy"}, "the sbproxy group"),
    ],
)
def test_setup_refuses_its_preconditions(tmp_path, args, knobs, message):  # 15
    w = setup_world(tmp_path)
    for name, value in knobs.items():
        knob(w, name, value)
    proc = run_setup(w, *args)
    assert proc.returncode == 64, proc.stderr
    assert proc.stderr.startswith("egress-setup: ") and message in proc.stderr
    assert_nothing_installed(w)


def test_setup_takes_a_staging_dir_argument(tmp_path):  # 15
    w = setup_world(tmp_path)
    other = tmp_path / "other-staging"
    shutil.copytree(w.staging, other)
    (w.staging / "namespaces").write_text("bad\n")  # the default is not read
    proc = run_setup(w, "--staging", str(other))
    assert proc.returncode == 0, proc.stderr
    assert (w.egress / "sb-ro.hosts").exists()
    link = tmp_path / "link-staging"
    link.symlink_to(other)
    proc = run_setup(w, "--staging", str(link))
    assert proc.returncode == 64 and "staging dir" in proc.stderr


def test_setup_refuses_a_namespace_with_more_than_lo(tmp_path):  # 16
    w = setup_world(tmp_path)
    assert run_setup(w).returncode == 0
    knob(w, "links", LO_ONLY + "7: veth0@if8: <BROADCAST,UP> mtu 1500\n")
    proc = run_setup(w)
    assert proc.returncode == 64
    assert "sb-b-app has an interface other than lo" in proc.stderr
    # The daemon starts no run there: its sha no longer matches.
    marker = (w.egress / "sb-b-app.sha256").read_text()
    hosts = namespaces_for(w.config)["sb-b-app"]
    plan = runtime_egress.EgressPlan(
        "netns", "sb-b-app", hosts, (), runtime_egress.render.content_sha256(hosts)
    )
    netns = tmp_path / "run-netns"
    netns.mkdir()
    (netns / "sb-b-app").touch()
    with pytest.raises(runtime_egress.EgressNotReady):
        runtime_egress.check_ready(plan, w.egress, netns)
    assert marker.split()[0] != plan.hosts_sha256
    assert_never_removes(w)


def test_setup_never_removes_anything_statically():  # 14
    text = "\n".join(code_lines("egress-setup"))
    for word in (r"\brm\b", r"\brmdir\b", r"\bunlink\b", r"netns del", r"\bdisable\b",
                 r"systemctl stop", r"\bmask\b", r"\bmv\b"):  # fmt: skip
        assert not re.search(word, text), word
    assert "SB_" not in text
    # PATH and the locale first; files root writes are its own (0600 unless
    # installed with a mode).
    assert code_lines("egress-setup")[:4] == [
        "set -euo pipefail",
        "export LC_ALL=C",
        ROOT_PATH,
        "umask 0077",
    ]


# The bash rules equal the Python ones (18): literally, and in behaviour on
# a corpus run through the real script (bash's own regex engine).


def bash_assignment(name: str, var: str) -> str:
    line = next(ln for ln in code_lines(name) if ln.startswith(f"{var}="))
    assert line.startswith(f"{var}='") and line.endswith("'"), line
    return line[len(var) + 2 : -1]


def test_setup_rules_equal_the_python_rules():  # 18
    assert bash_assignment("egress-setup", "HOST_RE") == (
        "^" + egress_hosts.HOST_PATTERN + "$"
    )
    # HOST_RE.pattern minus its length lookahead (bash checks 253 itself).
    assert egress_hosts.HOST_RE.pattern == (
        "^(?=.{1,253}$)" + bash_assignment("egress-setup", "HOST_RE")[1:]
    )
    assert bash_assignment("egress-setup", "NUMERIC_LABEL_RE") == (
        "^" + egress_hosts._NUMERIC_LABEL.pattern + "$"
    )
    for script in ("egress-setup", "sb-netns-exec"):
        assert bash_assignment(script, "NS_RE") == "^" + NS_RE.pattern + "$"
    assert NS_RE is egress_proxy.NS_RE
    assert "(( ${#host} > 253 ))" in "\n".join(code_lines("egress-setup"))


CORPUS = [
    "pypi.org", "files.pythonhosted.org", "a.b", "x-1.example.com", "0ab.io",
    "a" * 63 + ".com", ".".join(["a" * 63] * 3) + "." + "b" * 61,  # 253
    "xn--bcher-kva.example", "1password.com", "a.b-c.d",
    "a" * 64 + ".com", "-a.com", "a-.com", "a..b", ".a.b", "a.b.", "com",
    "1.1.1.1", "127.1", "example.123", "a.0x7f", "a.0x", "pypi.org:443",
    "*.npmjs.org", "pypi.org/x", "PyPI.org", "pypi_org.com", "a b.com",
    "exämple.com", "a.b\t",
]  # fmt: skip


def test_setup_accepts_exactly_what_the_python_rule_accepts(tmp_path):  # 18
    good = sorted(h for h in CORPUS if egress_hosts.is_valid_host(h))
    bad = [h for h in CORPUS if not egress_hosts.is_valid_host(h)]
    assert len(good) == 10 and len(bad) == len(CORPUS) - 10
    w = setup_world(tmp_path, builder_config(tmp_path))
    for host in bad:
        stage(w, "sb-ro.hosts", f"{host}\n")
        proc = run_setup(w)
        assert proc.returncode == 64, host
        assert "sb-ro.hosts line 2 is not an exact hostname" in proc.stderr, host
    assert_nothing_installed(w)
    stage(w, "sb-ro.hosts", "".join(f"{h}\n" for h in good))
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert (w.egress / "sb-ro.hosts").read_text().splitlines()[1:] == good


# --- units ---------------------------------------------------------------------


def unit(name: str) -> dict[str, list[str]]:
    """{section: [key=value, ...]} of a unit file (comments dropped)."""
    out: dict[str, list[str]] = {}
    section = ""
    for line in keys(DEPLOY / name):
        if line.startswith("["):
            section = line.strip("[]")
            out[section] = []
        else:
            out[section].append(line)
    return out


def test_netns_unit_creates_a_loopback_only_namespace_and_never_deletes():  # 20
    u = unit("switchboard-netns@.service")
    assert u["Service"] == [
        "Type=oneshot",
        "RemainAfterExit=yes",
        "ExecStart=-/usr/sbin/ip netns add %i",
        "ExecStart=/usr/sbin/ip -n %i link set lo up",
    ]
    # Early enough for the socket (sockets.target): no ordering cycle at boot.
    assert "DefaultDependencies=no" in u["Unit"]
    assert "Before=sockets.target shutdown.target" in u["Unit"]
    assert "Conflicts=shutdown.target" in u["Unit"]
    text = (DEPLOY / "switchboard-netns@.service").read_text()
    for word in ("ExecStop", "del", "/bin/sh", "Private", "Protect"):
        assert word not in "\n".join(keys(DEPLOY / "switchboard-netns@.service")), word
    assert "WantedBy=multi-user.target" in u["Install"]
    assert text.startswith("#")


def test_socket_unit_listens_inside_the_namespace():  # 20
    u = unit("switchboard-egress@.socket")
    assert u["Socket"] == [
        "ListenStream=127.0.0.1:3128",
        "NetworkNamespacePath=/run/netns/%i",
    ]
    assert "Requires=switchboard-netns@%i.service" in u["Unit"]
    assert "After=switchboard-netns@%i.service" in u["Unit"]
    assert u["Install"] == ["WantedBy=sockets.target"]
    assert str(runtime_egress.PROXY_PORT) == "3128"
    assert Path("/run/netns") == runtime_egress.NETNS_DIR


def test_proxy_unit_runs_unprivileged_from_the_deployed_venv():  # 21
    u = unit("switchboard-egress@.service")
    s = u["Service"]
    for line in (
        "User=sbproxy",
        "Group=sbproxy",
        "LoadCredential=hosts:/etc/switchboard/egress/%i.hosts",
        "Restart=on-failure",
        "RestartPreventExitStatus=64",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
    ):
        assert line in s, line
    (execstart,) = [ln for ln in s if ln.startswith("ExecStart=")]
    daemon = next(
        ln for ln in keys(DEPLOY / "switchboard.service") if ln.startswith("ExecStart=")
    )
    venv_bin = daemon.removeprefix("ExecStart=").split()[0]
    assert execstart == (
        f"ExecStart={venv_bin} egress proxy --ns %i --hosts %d/hosts --systemd-socket"
    )
    assert venv_bin == "/opt/switchboard/app/switchboard/.venv/bin/switchboard"
    assert "Requires=switchboard-egress@%i.socket" in u["Unit"]
    assert "After=switchboard-egress@%i.socket" in u["Unit"]
    # The proxy lives in the host namespace and holds no secret.
    joined = "\n".join(s)
    for word in ("NetworkNamespacePath", "PrivateNetwork", "Environment", "TOKEN",
                 "KEY", "root"):  # fmt: skip
        assert word not in joined, word
    assert str(runtime_egress.INSTALLED_DIR) == "/etc/switchboard/egress"


# --- sudoers, nft ----------------------------------------------------------------


def test_sudoers_launcher_rule_keeps_the_union_and_nothing_else():  # 22
    lines = keys(DEPLOY / "sudoers")
    assert f"switchboard ALL=(root) NOPASSWD: {NETNS_EXEC}" in lines
    assert [
        ln for ln in lines if NETNS_EXEC in ln and not ln.startswith("Defaults")
    ] == [f"switchboard ALL=(root) NOPASSWD: {NETNS_EXEC}"]
    kept = kept_by(NETNS_EXEC)
    assert len(kept) == len(set(kept))
    assert set(kept) == set(kept_by(WORKER)) | set(kept_by(CODEX_WORKER))
    for name in kept:
        # P1 Task 1: the run identity names are the only SB_ ones kept
        if name in IDENTITY_NAMES:
            continue
        # end P1 Task 1
        assert not name.startswith(("SB_", "SWITCHBOARD_")), name
        assert "PROXY" not in name.upper() and "*" not in name, name
    # The direct lines stay (--version, --sb-fingerprint, --sb-session-copy).
    assert f"switchboard ALL=(sbworker) NOPASSWD: {WORKER}" in lines
    assert f"switchboard ALL=(sbcodex) NOPASSWD: {CODEX_WORKER}" in lines


def test_sudoers_parses_with_visudo():  # 22
    visudo = shutil.which("visudo") or (
        "/usr/sbin/visudo" if os.path.exists("/usr/sbin/visudo") else None
    )
    if visudo is None:
        pytest.skip("visudo is not installed")
    proc = subprocess.run(
        [visudo, "-cf", str(DEPLOY / "sudoers")], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_nft_backstop_drops_worker_traffic_off_loopback():  # 24
    lines = keys(DEPLOY / "switchboard.nft")
    assert 'meta skuid { "sbworker", "sbcodex" } oif != "lo" drop' in lines
    # M4S final fix B, a deliberate change: the API-port rule covers sbcodex
    # too (was: `meta skuid "sbworker" tcp dport 8700 drop`).
    assert 'meta skuid { "sbworker", "sbcodex" } tcp dport 8700 drop' in lines
    assert not [ln for ln in lines if "reject" in ln]
    assert lines[:2] == ["table inet switchboard", "flush table inet switchboard"]


# M4S final fix B. Failure modes: 33. a worker process in the host namespace
# reaches loopback services (systemd-resolved's stub on 127.0.0.53:53 is a
# DNS channel out; a local database, a debug port), not only the proxy port;
# 34. the loopback rules drop by protocol only (UDP to the stub passes) or
# use an accept (order-dependent, another table could undo it); 35. the
# rules name one worker user only.
def test_nft_backstop_drops_loopback_except_the_proxy_port():  # 33-35
    lines = keys(DEPLOY / "switchboard.nft")
    users = '{ "sbworker", "sbcodex" }'
    assert f"meta skuid {users} meta l4proto != tcp drop" in lines
    assert f"meta skuid {users} tcp dport != {runtime_egress.PROXY_PORT} drop" in lines
    assert not [ln for ln in lines if ln.endswith("accept") and "skuid" in ln]
    rules = [ln for ln in lines if ln.startswith("meta skuid")]
    assert all(users in ln and ln.endswith(" drop") for ln in rules), rules


linux_root = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or shutil.which("nft") is None,
    reason="needs Linux, root and nft",
)


@linux_root
def test_nft_file_passes_the_kernel_check():  # 24 (live: L20)
    proc = subprocess.run(
        ["nft", "-c", "-f", str(DEPLOY / "switchboard.nft")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


# --- scripts: strictness, the probe ---------------------------------------------


@pytest.mark.parametrize("name", NEW_SCRIPTS)
def test_new_scripts_parse_and_are_strict(name):  # 7
    path = DEPLOY / name
    subprocess.run(["bash", "-n", str(path)], check=True)
    assert path.read_text().splitlines()[0] == "#!/bin/bash"
    assert "set -euo pipefail" in keys(path)
    assert os.access(path, os.X_OK), f"{name} must be executable"


@pytest.mark.parametrize("name", NEW_SCRIPTS)
def test_new_scripts_pass_shellcheck(name):
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    subprocess.run([shellcheck, str(DEPLOY / name)], check=True)


def probe_program() -> str:
    text = (DEPLOY / "egress-probe").read_text()
    start = text.index("exec /usr/bin/python3 -I -c '\n") + len(
        "exec /usr/bin/python3 -I -c '\n"
    )
    end = text.rindex("\n'")
    return text[start:end]


class FakeConn:
    def __init__(self, allowed: set[str]) -> None:
        self.allowed, self.sent = allowed, b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, n: int) -> bytes:
        host = self.sent.split(b" ")[1].rsplit(b":", 1)[0].decode()
        code = b"200 Connection established" if host in self.allowed else b"403 no"
        return (b"HTTP/1.1 " + code + b"\r\n\r\n")[:n]

    def close(self) -> None:
        pass


def fake_socket_module(*, proxy: bool, sealed: bool) -> types.ModuleType:
    m = types.ModuleType("socket")
    m.AF_INET, m.SOCK_DGRAM, m.gaierror = (
        socket.AF_INET,
        socket.SOCK_DGRAM,
        socket.gaierror,
    )
    # M4S final fix B: the D-Bus and systemd-resolved socket checks.
    m.AF_UNIX, m.SOCK_STREAM = socket.AF_UNIX, socket.SOCK_STREAM
    unix_seen: list[tuple[str, bytes]] = []
    m.unix_seen = unix_seen

    class Unix:
        def __init__(self):
            self.path, self.sent = "", b""

        def settimeout(self, t):
            pass

        def connect(self, path):
            if sealed:  # the launcher's empty tmpfs over /run
                raise FileNotFoundError(2, "No such file or directory")
            self.path = path

        def sendall(self, data):
            self.sent += data

        def recv(self, n):
            return b"x"

        def close(self):
            unix_seen.append((self.path, self.sent))

    # end M4S final fix B

    def create_connection(addr, timeout=None):
        if addr == ("127.0.0.1", 3128):
            if not proxy:
                raise ConnectionRefusedError(111, "refused")
            return FakeConn({"api.anthropic.com"})
        if sealed:
            raise OSError(101, "Network is unreachable")
        return FakeConn(set())

    class Udp:
        def settimeout(self, t):
            pass

        def sendto(self, data, addr):
            if sealed:
                raise OSError(101, "Network is unreachable")

        def recv(self, n):
            return b"x"

    def getaddrinfo(host, port):
        if sealed:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return [(socket.AF_INET, 1, 6, "", ("151.101.0.223", 443))]

    m.create_connection = create_connection
    # M4S final fix B: AF_UNIX gets the Unix fake (was: always Udp)
    m.socket = lambda family, kind: Unix() if family == socket.AF_UNIX else Udp()
    m.getaddrinfo = getaddrinfo
    return m


# M4S final fix B, a deliberate change: seven checks (was five), the D-Bus
# system socket and systemd-resolved's socket added.
SEALED = {"allowed_connect": "200", "denied_connect": "403", "direct_tcp": "blocked",
          "resolver": "blocked", "udp_dns": "blocked", "dbus_socket": "blocked",
          "resolved_socket": "blocked"}  # fmt: skip


@pytest.mark.parametrize(
    ("proxy_up", "sealed", "want"),
    [
        (True, True, SEALED),
        (
            False,
            False,
            {
                "allowed_connect": "ConnectionRefusedError",
                "denied_connect": "ConnectionRefusedError",
                "direct_tcp": "open",
                "resolver": "works",
                "udp_dns": "open",
                "dbus_socket": "open",
                "resolved_socket": "open",
            },
        ),
    ],
)
def test_probe_reports_every_check(monkeypatch, capsys, proxy_up, sealed, want):  # 25
    program = probe_program()
    fake = fake_socket_module(proxy=proxy_up, sealed=sealed)
    monkeypatch.setitem(sys.modules, "socket", fake)
    exec(compile(program, "egress-probe", "exec"), {"__name__": "__main__"})
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert json.loads(out) == want
    assert out == json.dumps(want, sort_keys=True) + "\n"
    # M4S final fix B: the two Unix sockets by their fixed paths; resolved
    # gets a real query (a varlink call, NUL-terminated) once connected.
    if not sealed:
        seen = dict(fake.unix_seen)
        assert set(seen) == {
            "/run/dbus/system_bus_socket",
            "/run/systemd/resolve/io.systemd.Resolve",
        }
        query = seen["/run/systemd/resolve/io.systemd.Resolve"]
        assert query.endswith(b"\0")
        assert json.loads(query[:-1])["method"] == (
            "io.systemd.Resolve.ResolveHostname"
        )


def test_probe_keys_are_what_doctor_expects():  # 25
    from switchboard import egress_cli

    assert egress_cli.PROBE_EXPECTED == SEALED
    assert set(egress_cli.PROBE_CHECKS) == set(SEALED)
    assert "D-Bus" in egress_cli.PROBE_CHECKS["dbus_socket"]
    assert "systemd-resolved" in egress_cli.PROBE_CHECKS["resolved_socket"]


def test_probe_reads_nothing_but_the_network():  # 25
    program = probe_program()
    for word in ("environ", "getenv", "open(", "argv", "/etc/", "hosts", "'"):
        assert word not in program, word
    assert '"api.anthropic.com"' in program and '"example.com"' in program
    assert "api.anthropic.com" in egress_hosts.DEFAULT_MODEL_HOSTS["claude"]
    lines = code_lines("egress-probe")
    assert lines[-1] == "'" and any(
        ln == "exec /usr/bin/python3 -I -c '" for ln in lines
    )
    proc = subprocess.run(
        ["bash", str(DEPLOY / "egress-probe"), "x"], capture_output=True, text=True
    )
    assert proc.returncode == 64
    assert proc.stderr == "egress-probe: takes no arguments\n"


# --- shared with Task 17's scenario 4 --------------------------------------------


def builder_config(tmp_path: Path):
    """A one-repo server config: `platform` with pypi.org (sb-b-platform)."""
    return make_config(
        tmp_path,
        server=True,
        repos=[
            RepoConfig(
                alias="platform",
                path=tmp_path / "platform",
                validation=checks(),
                egress=RepoEgress(hosts=["pypi.org"]),
            )
        ],
    )


def test_one_repo_world_installs_two_namespaces(tmp_path):  # 19
    w = setup_world(tmp_path, builder_config(tmp_path))
    proc = run_setup(w)
    assert proc.returncode == 0, proc.stderr
    assert sorted(p.name for p in w.egress.glob("*.hosts")) == [
        "sb-b-platform.hosts",
        "sb-ro.hosts",
    ]
    assert "pypi.org\n" in (w.egress / "sb-b-platform.hosts").read_text()
    assert "pypi.org" not in (w.egress / "sb-ro.hosts").read_text()
