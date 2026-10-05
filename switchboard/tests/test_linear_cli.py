"""End-to-end: `switchboard linear login|status|logout` (M4L Task 3, spec
§3.2-§3.3; Review Focus 2).

What is real: the CLI (`cli.main`, argparse to exit code), the key file and
its directory on disk, the switchboard.yaml append (text-preserving, backed
up, reloaded with load_config). What is fake, only at the external
boundary: Linear (`linear_cli._verify` / `linear_cli._workspace`, the two
calls that would reach api.linear.app), the hidden prompt
(`linear_cli._getpass`) and stdin, and in the server-mode part the OS user
(`github_setup.current_user`) and the server default dir
(`linear.auth.SERVER_DIR`, a temp dir: tests cannot create /srv).

Failure modes, written down before the code:
1. The key reaches the terminal (an echo of the input, a "malformed key"
   message that quotes it, an exception text from the verifier), argv
   (a `--key` option), switchboard.yaml, or an environment variable is used
   as the key (LINEAR_API_KEY in the operator's shell).
2. The key is prompted with echo, or without a terminal the prompt falls
   back to an echoing read; no terminal hangs.
3. A key Linear rejects, a malformed key or Ctrl-C at the prompt writes a
   key file or touches switchboard.yaml.
4. The key lands in a directory or file that is group/world readable, a
   loose existing directory is used as it is, or a second login overwrites
   the first key (never-delete rule).
5. The config append loses bytes, keeps no backup, appends twice on a second
   login, or is attempted on a read-only (root-owned) config.
6. On a server it runs as root or another user (the key file then belongs
   to the wrong user): refused before any prompt, with the exact
   `sudo -u <daemon user>` line and the `install -d` line when the
   directory is missing.
7. `status` says signed in without asking Linear, exits 0 when not signed
   in, or hides a loose mode; `logout` runs without --yes or deletes the
   key file.

The ordered transcript is compared with
tests/e2e/artifacts/m4l_linear_login.e2e.json; set
SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it after an intended change.
"""

import asyncio
import io
import json
import os
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from switchboard import linear_cli
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.core import github_setup
from switchboard.linear import auth
from switchboard.linear.models import Viewer
from tests.e2e.test_m1_flow import Transcript

ARTIFACT = Path(__file__).parent / "e2e" / "artifacts" / "m4l_linear_login.e2e.json"
KEY = "lin_api_" + "Ab3" * 12
KEY2 = "lin_api_" + "Zy9" * 12
SHELL_KEY = "lin_api_" + "Sh3ll" * 6  # in the operator's env: never used
VIEWER = Viewer("u-me", "Mustafa", "m@example.com", "acme", "Acme")
WORKSPACE = SimpleNamespace(
    teams={"ENG": ("Todo", "In Progress", "In Review", "Done")},
    labels=("switchboard",),
)

SETTINGS_TEXT = """\
# Switchboard settings (laptop). Hand edits are fine.
db_path: {state}/sb.db
worktree_root: {wt}
tailscale_login: me@example.com   # who may open the dashboard
dashboard_dir: {tmp}/no-dashboard
"""
REPOS_TEXT = """\
repos:
  - alias: app
    path: {tmp}/app
    linear_team: ENG
  - alias: ops
    path: {tmp}/ops
    linear_team: OPS
"""


class LinearAuthError(Exception):
    """Stands in for linear.client.LinearAuthError (Task 2): the CLI names
    the class, never the message."""


class Linear:
    """The two Linear calls the CLI makes. Keys it saw are kept for the
    assertions only (never written to the artifact)."""

    def __init__(self) -> None:
        self.accepted = {KEY, KEY2}
        self.seen: list[str] = []
        self.workspace_fails = False

    async def verify(self, key: str) -> Viewer:
        self.seen.append(key)
        if key not in self.accepted:
            raise LinearAuthError(f"Linear says no to {key}")  # never printed
        return VIEWER

    async def workspace(self, key: str, label: str = "switchboard") -> Any:
        if self.workspace_fails:
            raise RuntimeError(f"boom {key}")
        return WORKSPACE


class Prompt:
    def __init__(self) -> None:
        self.answers: list[str | type[BaseException]] = []
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, type):
            raise answer()
        return answer


def lines(text: str) -> list[str]:
    return [x.rstrip() for x in text.splitlines() if x.strip()]


def stamped(value: Any) -> Any:
    if isinstance(value, list):
        return [stamped(v) for v in value]
    if not isinstance(value, str):
        return value
    value = re.sub(r"(\.bak|replaced|disabled)-\d{8}T\d{6}Z", r"\1-<stamp>", value)
    return value.replace(f"uid {os.geteuid()},", "uid <me>,")


def mode(path: Path) -> str:
    return oct(stat.S_IMODE(os.lstat(path).st_mode))


def test_m4l_linear_login_flow(tmp_path: Path, monkeypatch, capfd) -> None:
    tr = Transcript(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    linear = Linear()
    prompt = Prompt()
    monkeypatch.setattr(linear_cli, "_verify", linear.verify)
    monkeypatch.setattr(linear_cli, "_workspace", linear.workspace)
    monkeypatch.setattr(linear_cli, "_getpass", prompt)
    monkeypatch.setenv("LINEAR_API_KEY", SHELL_KEY)
    monkeypatch.setenv("SWITCHBOARD_LINEAR_API_KEY", SHELL_KEY)
    tty = {"on": True}

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    settings_text = SETTINGS_TEXT.format(state=state, wt=tmp_path / "wt", tmp=tmp_path)
    (cfg / "switchboard.yaml").write_text(settings_text)
    (cfg / "accounts.yaml").write_text("accounts: []\n")
    (cfg / "repos.yaml").write_text(REPOS_TEXT.format(tmp=tmp_path))
    hint = str(cfg)
    kdir = state / "linear"
    every_output: list[str] = []

    def cli(*argv: str, stdin: str | None = None) -> tuple[int, Any]:
        fake_in = io.StringIO(stdin or "")
        fake_in.isatty = lambda: tty["on"]  # type: ignore[method-assign]
        monkeypatch.setattr(sys, "stdin", fake_in)
        capfd.readouterr()
        code = main([*argv, "--config", str(cfg)])
        out = capfd.readouterr()
        every_output.extend([out.out, out.err])
        return code, out

    # ---------------- 1. before any login ----------------
    code, out = cli("linear", "status")
    tr.add("1 status before login: off, names the login", exit_code=code,
           out=lines(out.out))  # fmt: skip
    assert code == 1
    assert f"switchboard linear login --config {hint}" in out.out
    assert not kdir.exists() and linear.seen == []  # status creates nothing

    # ---------------- 2. refusals that write nothing ----------------
    tty["on"] = False
    no_tty, no_tty_out = cli("linear", "login")
    tty["on"] = True
    prompt.answers = [KeyboardInterrupt]
    ctrl_c, ctrl_c_out = cli("linear", "login")
    prompt.answers = ["hello " + KEY[:12]]
    malformed, malformed_out = cli("linear", "login")
    verify_calls_after_malformed = len(linear.seen)
    rejected_key = "lin_api_" + "Rj7" * 12
    prompt.answers = [rejected_key]
    rejected, rejected_out = cli("linear", "login")
    try:
        main(["linear", "login", "--key", KEY, "--config", str(cfg)])
        key_option = "accepted"
    except SystemExit as exc:
        key_option = f"refused (exit {exc.code})"
    capfd.readouterr()  # argparse's own usage error; not ours to keep
    tr.add(
        "2 no terminal, Ctrl-C, a malformed key, a rejected key: nothing written",
        exit_codes={
            "no terminal": no_tty,
            "ctrl-c": ctrl_c,
            "malformed": malformed,
            "rejected": rejected,
        },
        no_terminal=lines(no_tty_out.err),
        ctrl_c=lines(ctrl_c_out.err),
        malformed=lines(malformed_out.err),
        rejected=lines(rejected_out.err),
        key_option=key_option,
        prompts=prompt.prompts,
        key_files=sorted(p.name for p in kdir.iterdir()) if kdir.exists() else [],
        config_unchanged=(cfg / "switchboard.yaml").read_text() == settings_text,
    )
    assert (no_tty, ctrl_c, malformed, rejected) == (2, 130, 2, 1)
    assert len(prompt.prompts) == 3  # no prompt without a terminal
    assert all("hidden" in p for p in prompt.prompts)
    assert verify_calls_after_malformed == 0  # malformed: Linear never asked
    assert linear.seen == [rejected_key]
    assert "Traceback" not in ctrl_c_out.err
    assert not (kdir / auth.KEY_FILE).exists()
    assert (cfg / "switchboard.yaml").read_text() == settings_text
    assert not list(cfg.glob("switchboard.yaml.bak-*"))
    assert key_option.startswith("refused")

    # ---------------- 3. the login (laptop default dir) ----------------
    prompt.answers = [KEY]
    code, out = cli("linear", "login")
    new_text = (cfg / "switchboard.yaml").read_text()
    backups = sorted(cfg.glob("switchboard.yaml.bak-*"))
    reloaded = load_config(cfg)
    tr.add(
        "3 login: hidden prompt, verified, 0600 key in a 0700 dir, config appended",
        exit_code=code,
        out=stamped(lines(out.out)),
        err=lines(out.err),
        dir_mode=mode(kdir),
        key_mode=mode(kdir / auth.KEY_FILE),
        key_files=sorted(p.name for p in kdir.iterdir()),
        appended=new_text[len(settings_text) :],
        backups=len(backups),
        reloaded_linear_config_dir=str(reloaded.settings.linear_config_dir),
    )
    assert code == 0
    assert "signed in to Linear as Mustafa (Acme)" in out.out
    assert "restart the daemon" in out.out
    assert mode(kdir) == "0o700" and mode(kdir / auth.KEY_FILE) == "0o600"
    assert (kdir / auth.KEY_FILE).read_text() == KEY + "\n"
    assert new_text.startswith(settings_text)
    assert len(backups) == 1 and backups[0].read_text() == settings_text
    assert reloaded.settings.linear_config_dir == kdir
    assert auth.read_key(reloaded).key == KEY

    # ---------------- 4. status ----------------
    code, out = cli("linear", "status")
    linear.workspace_fails = True
    code_nomap, out_nomap = cli("linear", "status")
    linear.workspace_fails = False
    tr.add(
        "4 status: signed in, the mapping per repo",
        exit_code=code,
        out=lines(out.out),
        mapping_failure=[x for x in lines(out_nomap.out) if "mapping" in x],
    )
    assert code == 0 and code_nomap == 0
    assert "signed in to Linear as Mustafa (Acme)" in out.out
    assert "app: team ENG found" in out.out and "ops: team OPS not found" in out.out
    assert "mapping: not checked (RuntimeError)" in out_nomap.out

    # ---------------- 5. a second login from stdin, a loose dir ----------------
    os.chmod(kdir, 0o755)
    tty["on"] = False
    code, out = cli("linear", "login", "--key-stdin", stdin=KEY2 + "\n")
    tty["on"] = True
    tr.add(
        "5 second login (--key-stdin): loose dir tightened, old key moved aside",
        exit_code=code,
        out=stamped(lines(out.out)),
        dir_mode=mode(kdir),
        key_files=stamped(sorted(p.name for p in kdir.iterdir())),
        config_unchanged=(cfg / "switchboard.yaml").read_text() == new_text,
        backups=len(list(cfg.glob("switchboard.yaml.bak-*"))),
    )
    assert code == 0 and mode(kdir) == "0o700"
    assert (kdir / auth.KEY_FILE).read_text() == KEY2 + "\n"
    replaced = list(kdir.glob("api_key.replaced-*"))
    assert len(replaced) == 1 and replaced[0].read_text() == KEY + "\n"
    assert mode(replaced[0]) == "0o600"
    assert "restart the daemon" not in out.out  # the key is read per poll
    assert (cfg / "switchboard.yaml").read_text() == new_text
    assert len(list(cfg.glob("switchboard.yaml.bak-*"))) == 1

    # ---------------- 6. a bad key file, then logout ----------------
    os.chmod(kdir / auth.KEY_FILE, 0o644)
    bad, bad_out = cli("linear", "status")
    os.chmod(kdir / auth.KEY_FILE, 0o600)
    before = sorted(p.name for p in kdir.iterdir())
    no_yes, no_yes_out = cli("linear", "logout")
    unchanged = sorted(p.name for p in kdir.iterdir()) == before
    code, out = cli("linear", "logout", "--yes")
    after_files = sorted(p.name for p in kdir.iterdir())
    again, again_out = cli("linear", "logout", "--yes")
    status_after, status_after_out = cli("linear", "status")
    tr.add(
        "6 a 0644 key is refused; logout needs --yes and moves the key aside",
        exit_codes={
            "status with a 0644 key": bad,
            "logout without --yes": no_yes,
            "logout": code,
            "logout again": again,
            "status after": status_after,
        },
        bad_key=lines(bad_out.out),
        without_yes=lines(no_yes_out.err),
        logout=stamped(lines(out.out)),
        logout_again=lines(again_out.out),
        key_files=stamped(after_files),
        status_after=lines(status_after_out.out),
    )
    assert bad == 1 and f"chmod 600 {kdir / auth.KEY_FILE}" in bad_out.out
    assert no_yes == 2 and unchanged
    assert code == 0 and again == 0 and status_after == 1
    assert "api_key" not in after_files and len(after_files) == len(before)
    assert [n for n in after_files if n.startswith("api_key.disabled-")]
    assert "Personal API keys" in out.out

    # ---------------- 7. server mode ----------------
    srv = tmp_path / "srv"
    srv.mkdir()
    monkeypatch.setattr(auth, "SERVER_DIR", srv / "linear")
    scfg = tmp_path / "etc-switchboard"
    scfg.mkdir()
    server_text = (
        f"db_path: {tmp_path}/var/sb.db\nworktree_root: {tmp_path}/wt\n"
        "tailscale_login: me@example.com\nworker_user: sbworker\n"
        "worker_cli: /usr/local/libexec/switchboard/worker-cli\n"
    )
    (scfg / "switchboard.yaml").write_text(server_text)
    (scfg / "accounts.yaml").write_text("accounts: []\n")
    (scfg / "repos.yaml").write_text("repos: []\n")
    (scfg / "switchboard.yaml").chmod(0o444)
    scfg.chmod(0o555)  # root owns /etc/switchboard

    def server_cli(user: tuple[str, int], *argv: str) -> tuple[int, Any]:
        monkeypatch.setattr(github_setup, "current_user", lambda: user)
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        sys.stdin.isatty = lambda: True  # type: ignore[method-assign]
        capfd.readouterr()
        code = main([*argv, "--config", str(scfg)])
        out = capfd.readouterr()
        every_output.extend([out.out, out.err])
        return code, out

    me = os.geteuid()
    try:
        prompts_before = len(prompt.prompts)
        srv.chmod(0o555)  # root owns /srv/switchboard: the daemon cannot mkdir
        as_root, root_out = server_cli(("root", 0), "linear", "login")
        as_other, other_out = server_cli(("sbworker", 4242), "linear", "login")
        prompt.answers = [KEY]
        missing, missing_out = server_cli(("switchboard", me), "linear", "login")
        prompted_while_refused = len(prompt.prompts) - prompts_before
        srv.chmod(0o755)
        prompt.answers = [KEY]
        ok, ok_out = server_cli(("switchboard", me), "linear", "login")
        server_unchanged = (scfg / "switchboard.yaml").read_text() == server_text
        root_logout, root_logout_out = server_cli(
            ("root", 0), "linear", "logout", "--yes"
        )
    finally:
        scfg.chmod(0o755)
        srv.chmod(0o755)
    tr.add(
        "7 server: refused as root or another user before any prompt; a "
        "read-only config gets the line",
        exit_codes={
            "as root": as_root,
            "as sbworker": as_other,
            "dir missing": missing,
            "as the daemon user": ok,
            "logout as root": root_logout,
        },
        as_root=lines(root_out.err),
        as_sbworker=lines(other_out.err),
        dir_missing=lines(missing_out.err),
        prompted_while_refused=prompted_while_refused,
        as_daemon_user=stamped(lines(ok_out.out)),
        config_unchanged=server_unchanged,
        logout_as_root=lines(root_logout_out.err),
    )
    assert (as_root, as_other, missing, ok, root_logout) == (2, 2, 2, 0, 2)
    assert prompted_while_refused == 0
    assert f"sudo -u switchboard switchboard linear login --config {scfg}" in (
        root_out.err
    )
    assert f"install -d -o switchboard -g switchboard -m 0700 {srv / 'linear'}" in (
        root_out.err
    )
    assert server_unchanged
    assert f'linear_config_dir: "{srv / "linear"}"' in ok_out.out
    assert mode(srv / "linear" / auth.KEY_FILE) == "0o600"

    # ---------------- 8. the key never left its file ----------------
    leaked = [
        i for i, text in enumerate(every_output)
        if "lin_api_" in text or "Ab3Ab3" in text or "Zy9Zy9" in text
    ]  # fmt: skip
    tr.add("8 no output carries a key", outputs=len(every_output), with_key=leaked,
           shell_key_used=SHELL_KEY in linear.seen)  # fmt: skip
    assert leaked == []
    assert SHELL_KEY not in linear.seen
    for f in (cfg / "switchboard.yaml", scfg / "switchboard.yaml"):
        assert "lin_api_" not in f.read_text()

    rendered = json.dumps({"steps": tr.steps}, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not ARTIFACT.exists():
        ARTIFACT.write_text(rendered)
    assert json.loads(ARTIFACT.read_text()) == json.loads(rendered), (
        "artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )
    assert yaml.safe_load(rendered)["steps"][0]["step"].startswith("1 ")


@pytest.mark.parametrize("cmd", ["login", "status", "logout"])
def test_linear_help_lists_exit_codes(cmd, capsys) -> None:
    with pytest.raises(SystemExit):
        main(["linear", cmd, "--help"])
    out = capsys.readouterr().out
    assert "exit codes" in out and "--config" in out


# M4L wave-1 fixes (minor): login tightens a loose key dir through a
# descriptor opened without following links (fchmod), never chmod by path
# (a swap to a symlink between the check and the chmod would follow it).
def test_prepare_dir_tightens_through_the_descriptor(tmp_path, monkeypatch, capsys):
    from switchboard.config import Config, Settings

    d = tmp_path / "linear"
    d.mkdir()
    os.chmod(d, 0o755)
    s = Settings(
        db_path=tmp_path / "state" / "s.db",
        worktree_root=tmp_path / "w",
        tailscale_login="op@example.com",
        linear_config_dir=d,
    )
    config = Config(settings=s, accounts=[], repos=[])

    def no_path_chmod(*_a, **_kw):
        raise AssertionError("chmod by path")

    monkeypatch.setattr(os, "chmod", no_path_chmod)
    name = os.environ.get("USER") or "me"
    assert linear_cli._prepare_dir(config, d, name, "") is None
    assert mode(d) == "0o700"
    created = tmp_path / "fresh"
    assert linear_cli._prepare_dir(config, created, name, "") is None
    assert mode(created) == "0o700"


# M4L wave-1 fixes (coordinator): `linear status` checks the configured
# label, not the default "switchboard".
def test_workspace_uses_the_configured_label(monkeypatch):
    from switchboard.linear import client as lc
    from tests.fakes.fake_linear import FakeLinear

    fake = FakeLinear()
    fake.add_user("me", "Mustafa", me=True)
    fake.add_team("ENG")
    fake.label("Ship-It")
    real = lc.LinearClient

    def with_fake(key, **_kw):
        return real(key, transport=fake.transport(key=key))

    monkeypatch.setattr(lc, "LinearClient", with_fake)
    ws = asyncio.run(linear_cli._workspace(KEY, "ship-it"))
    assert ws.labels == ("Ship-It",)


def test_status_passes_the_configured_label(tmp_path):
    from switchboard.config import Config, LinearSettings, Settings
    from switchboard.linear import auth

    d = tmp_path / "linear"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    auth.write_key(d, KEY, stamp="20261004T000000Z")
    s = Settings(
        db_path=tmp_path / "state" / "s.db",
        worktree_root=tmp_path / "w",
        tailscale_login="op@example.com",
        linear_config_dir=d,
        linear=LinearSettings(label="ship-it"),
    )
    config = Config(settings=s, accounts=[], repos=[])
    seen = []

    async def verify(key):
        return VIEWER

    async def workspace(key, label):
        seen.append(label)
        return SimpleNamespace(teams={}, labels=("Ship-It",))

    args = SimpleNamespace(daemon_user=os.environ.get("USER") or "me")
    linear_cli._status(args, config, "", verify, workspace)
    assert seen == ["ship-it"]


# end M4L wave-1 fixes
