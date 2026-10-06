"""M4S Task 10: `switchboard egress render|status|proxy` (spec §5.4, §13).

Failure modes, written before the code:
1. `render` on a laptop writes staging files (or fails) instead of saying
   that egress namespaces are for server mode and exiting 0;
2. `render` writes somewhere other than `--out`, else
   `egress.staging_dir`, else /srv/switchboard/egress-staging (the dir
   egress-setup reads), or writes anything but `render(config)`; its next
   step omits `--staging` for a non-default dir;
3. `render` prints a traceback (and writes half a staging dir) for a
   delivery repo whose alias cannot name a namespace, or for a staging dir
   it cannot create, instead of one line with the fix;
4. `status` says ready when a namespace is missing, its hosts file is
   missing, its installed sha is stale or unreadable, or its socket is not
   active; it hides a namespace that is no longer wanted; its exit code is
   0 then;
5. `egress proxy` loads the config (sbproxy cannot read it, and the unit
   passes none), or the unit's ExecStart does not parse as the CLI;
6. the probe verdict (doctor, Task 14) passes a namespace whose probe
   output is missing, garbled or shows any of the five checks open;
7. the CLI's constants drift from the deploy files (staging dir, launcher
   path, probe host).
"""

import argparse
import json
from pathlib import Path

import pytest
import yaml

from switchboard import egress_cli
from switchboard.cli import main
from switchboard.config import RepoConfig, RepoEgress
from switchboard.egress import proxy
from switchboard.egress.render import content_sha256, namespaces_for, render
from switchboard.runtimes import egress as runtime_egress
from tests.test_deploy import DEPLOY, keys
from tests.test_runtime_egress import checks, make_config

W = "/usr/local/libexec/switchboard"


def write_config(tmp_path: Path, *, server: bool, staging: Path | None = None,
                 repos: list[dict] | None = None) -> Path:  # fmt: skip
    d = tmp_path / "cfg"
    d.mkdir()
    settings: dict = {
        "db_path": str(tmp_path / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
    }
    if server:
        settings.update(
            worker_user="sbworker",
            worker_cli=f"{W}/worker-cli",
            codex_worker_user="sbcodex",
            codex_worker_cli=f"{W}/codex-worker-cli",
            delivery={"check_worker_cli": f"{W}/check-worker-cli"},
        )
    if staging is not None:
        settings["egress"] = {"staging_dir": str(staging)}
    (d / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    (d / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [
        {"alias": "claude-a", "provider": "claude",
         "config_dir": str(tmp_path / "ca")}]}))  # fmt: skip
    if repos is None:
        repos = [
            {"alias": "platform", "path": str(tmp_path / "platform"),
             "validation": {"commands": [{"name": "tests", "run": ["true"]}]},
             "egress": {"hosts": ["pypi.org"]}},
            {"alias": "docs", "path": str(tmp_path / "docs")},
        ]  # fmt: skip
    (d / "repos.yaml").write_text(yaml.safe_dump({"repos": repos}))
    return d


def test_render_on_a_laptop_says_server_only(tmp_path, capsys):  # 1
    cfg = write_config(tmp_path, server=False)
    out = tmp_path / "staging"
    assert main(["egress", "render", "--config", str(cfg), "--out", str(out)]) == 0
    printed = capsys.readouterr()
    assert "egress namespaces are for server mode" in printed.out
    assert printed.err == ""
    assert not out.exists()


def test_render_writes_the_staging_dir_and_names_the_setup_step(tmp_path, capsys):  # 2
    staging = tmp_path / "custom-staging"
    cfg_dir = write_config(tmp_path, server=True, staging=staging)
    assert main(["egress", "render", "--config", str(cfg_dir)]) == 0
    from switchboard.config import load_config

    files = render(load_config(cfg_dir))
    assert sorted(p.name for p in staging.iterdir()) == sorted(files)
    for name, text in files.items():
        assert (staging / name).read_text() == text
    out = capsys.readouterr().out
    for ns, hosts in namespaces_for(load_config(cfg_dir)).items():
        line = next(ln for ln in out.splitlines() if ln.strip().startswith(ns + " "))
        assert f"{len(hosts)} hosts" in line
        assert content_sha256(hosts)[:12] in line
    assert out.rstrip().endswith(
        f"next, as root: sudo {W}/egress-setup --staging {staging}"
    )


def test_render_out_wins_and_the_default_is_egress_setups(tmp_path, capsys):  # 2
    cfg = make_config(tmp_path, server=True)
    assert cfg.settings.egress.staging_dir is None
    assert egress_cli.staging_dir(cfg) == egress_cli.DEFAULT_STAGING
    assert Path("/srv/switchboard/egress-staging") == egress_cli.DEFAULT_STAGING
    assert egress_cli.setup_command(cfg) == f"sudo {W}/egress-setup"
    out = tmp_path / "out"
    args = argparse.Namespace(egress_command="render", out=out)
    assert egress_cli.run(args, cfg) == 0
    assert (out / "namespaces").read_text() == "sb-b-app\nsb-b-platform\nsb-ro\n"
    # --out names a dir egress-setup does not read by default.
    assert (
        capsys.readouterr()
        .out.rstrip()
        .endswith(f"next, as root: sudo {W}/egress-setup --staging {out}")
    )
    # The literal egress-setup reads.
    assert "STAGING=/srv/switchboard/egress-staging" in keys(DEPLOY / "egress-setup")


def test_render_refuses_an_alias_that_cannot_name_a_namespace(tmp_path, capsys):  # 3
    repos = [
        {"alias": "Bad_Alias", "path": str(tmp_path / "bad"),
         "validation": {"commands": [{"name": "tests", "run": ["true"]}]}},
    ]  # fmt: skip
    cfg = write_config(tmp_path, server=True, repos=repos)
    out = tmp_path / "staging"
    assert main(["egress", "render", "--config", str(cfg), "--out", str(out)]) == 1
    printed = capsys.readouterr()
    assert "Bad_Alias" in printed.err and "repos.yaml" in printed.err
    assert "Traceback" not in printed.err
    assert not out.exists()


def test_render_into_a_dir_it_cannot_make(tmp_path, capsys):  # 3
    cfg = make_config(tmp_path, server=True)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    args = argparse.Namespace(egress_command="render", out=blocker / "staging")
    assert egress_cli.run(args, cfg) == 1
    err = capsys.readouterr().err
    assert (
        f"install -d -o switchboard -g switchboard -m 0750 {blocker / 'staging'}" in err
    )
    assert "Traceback" not in err


def install(root: Path, cfg, ns: str, *, sha: str | None = None,
            netns: bool = True, hosts_file: bool = True) -> None:  # fmt: skip
    """What egress-setup and switchboard-netns@ leave for one namespace (one
    the config no longer wants gets a hosts file of its own)."""
    hosts = namespaces_for(cfg).get(ns, ("old.example.com",))
    text = f"# sha256 {content_sha256(hosts)}\n" + "".join(f"{h}\n" for h in hosts)
    (root / "egress").mkdir(exist_ok=True)
    (root / "netns").mkdir(exist_ok=True)
    if hosts_file:
        (root / "egress" / f"{ns}.hosts").write_text(text)
    (root / "egress" / f"{ns}.sha256").write_text(f"{sha or content_sha256(hosts)}\n")
    if netns:
        (root / "netns" / ns).touch()


def test_status_reports_each_namespace(tmp_path):  # 4
    cfg = make_config(tmp_path, server=True)
    root = tmp_path / "host"
    root.mkdir()
    install(root, cfg, "sb-ro")
    install(root, cfg, "sb-b-platform", sha="0" * 64)  # stale
    install(root, cfg, "sb-b-app", netns=False)  # namespace missing
    install(root, cfg, "sb-b-old")  # not in the config any more
    sockets = {"sb-ro": "active", "sb-b-platform": "active", "sb-b-app": "inactive"}
    asked: list[str] = []

    def is_active(unit: str) -> str:
        asked.append(unit)
        return sockets[unit.removeprefix("switchboard-egress@").removesuffix(".socket")]

    rows = egress_cli.namespace_status(
        cfg, installed_dir=root / "egress", netns_dir=root / "netns",
        is_active=is_active,
    )  # fmt: skip
    assert [r.ns for r in rows] == ["sb-b-app", "sb-b-platform", "sb-ro"]
    by = {r.ns: r for r in rows}
    assert by["sb-ro"].ok and by["sb-ro"].problem is None
    assert by["sb-ro"].sha256 == content_sha256(namespaces_for(cfg)["sb-ro"])
    assert not by["sb-b-platform"].ok
    assert "egress hosts changed for sb-b-platform" in by["sb-b-platform"].problem
    assert not by["sb-b-app"].ok and "not installed" in by["sb-b-app"].problem
    assert by["sb-b-app"].socket == "inactive"
    assert asked == [f"switchboard-egress@{ns}.socket" for ns in by]
    assert egress_cli.unwanted(cfg, root / "egress") == ["sb-b-old"]
    # A socket that is not active is a problem even with the files right.
    sockets["sb-ro"] = "failed"
    rows = egress_cli.namespace_status(
        cfg, installed_dir=root / "egress", netns_dir=root / "netns",
        is_active=is_active,
    )  # fmt: skip
    assert not next(r for r in rows if r.ns == "sb-ro").ok


def test_status_command_output_and_exit(tmp_path, capsys, monkeypatch):  # 4
    cfg = make_config(tmp_path, server=True)
    root = tmp_path / "host"
    root.mkdir()
    for ns in namespaces_for(cfg):
        install(root, cfg, ns)
    monkeypatch.setattr(egress_cli, "INSTALLED_DIR", root / "egress")
    monkeypatch.setattr(egress_cli, "NETNS_DIR", root / "netns")
    monkeypatch.setattr(egress_cli, "socket_state", lambda unit: "active")
    args = argparse.Namespace(egress_command="status")
    assert egress_cli.run(args, cfg) == 0
    out = capsys.readouterr().out
    assert out.count("ready") == 3 and "socket active" in out
    install(root, cfg, "sb-b-old")
    (root / "egress" / "sb-ro.sha256").write_text("garbled\n")
    assert egress_cli.run(args, cfg) == 1
    out = capsys.readouterr().out
    assert "sb-ro" in out and "NOT READY" in out
    assert "no longer wanted: sb-b-old (left in place)" in out
    assert f"sudo {W}/egress-setup" in out


def test_status_on_a_laptop(tmp_path, capsys):  # 4
    cfg = write_config(tmp_path, server=False)
    assert main(["egress", "status", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "laptop" in out and "best effort" in out


def test_socket_state_without_systemctl(monkeypatch):  # 4
    monkeypatch.setenv("PATH", "/nonexistent")
    assert egress_cli.socket_state("switchboard-egress@sb-ro.socket") == "unknown"


def test_proxy_runs_without_a_config(tmp_path, monkeypatch, capsys):  # 5
    def no_config(*a, **k):
        raise AssertionError("egress proxy must not load the config")

    monkeypatch.setattr("switchboard.cli.load_config", no_config)
    monkeypatch.delenv("SWITCHBOARD_CONFIG", raising=False)
    hosts = tmp_path / "hosts"
    hosts.write_text("api.anthropic.com\n")
    bad = ["egress", "proxy", "--ns", "evil", "--hosts", str(hosts),
           "--listen", "127.0.0.1:0"]  # fmt: skip
    assert main(bad) == 64
    assert "--ns must be" in capsys.readouterr().err
    served: list[str] = []

    async def serve(self, sock):
        served.append(self.ns)
        sock.close()

    monkeypatch.setattr(proxy.ProxyServer, "serve", serve)
    good = ["egress", "proxy", "--ns", "sb-ro", "--hosts", str(hosts),
            "--listen", "127.0.0.1:0"]  # fmt: skip
    assert main(good) == 0
    assert served == ["sb-ro"]


def test_the_units_execstart_parses_as_the_cli(tmp_path, monkeypatch):  # 5
    line = next(
        ln
        for ln in keys(DEPLOY / "switchboard-egress@.service")
        if ln.startswith("ExecStart=")
    )
    argv = line.removeprefix("ExecStart=").split()[1:]
    creds = tmp_path / "creds"
    argv = [a.replace("%i", "sb-b-platform").replace("%d", str(creds)) for a in argv]
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(proxy, "run", lambda args: seen.append(args) or 0)
    monkeypatch.setattr(
        "switchboard.cli.load_config",
        lambda *a: (_ for _ in ()).throw(AssertionError("config loaded")),
    )
    assert main(argv) == 0
    (args,) = seen
    assert (args.ns, args.hosts, args.systemd_socket) == (
        "sb-b-platform",
        creds / "hosts",
        True,
    )


# M4S final fix B, a deliberate change: the D-Bus and systemd-resolved
# socket checks added (was five keys).
SEALED = {"allowed_connect": "200", "denied_connect": "403", "direct_tcp": "blocked",
          "resolver": "blocked", "udp_dns": "blocked", "dbus_socket": "blocked",
          "resolved_socket": "blocked"}  # fmt: skip


def test_probe_verdict(tmp_path):  # 6, 7
    assert egress_cli.PROBE_EXPECTED == SEALED
    assert egress_cli.probe_problems(json.dumps(SEALED) + "\n") == []
    # M4S final fix B: a probe installed before the fix prints no socket
    # checks; doctor names both instead of passing.
    old = {k: v for k, v in SEALED.items() if not k.endswith("_socket")}
    found = egress_cli.probe_problems(json.dumps(old))
    assert len(found) == 2
    assert egress_cli.PROBE_CHECKS["dbus_socket"] in found[0] + found[1]
    assert egress_cli.PROBE_CHECKS["resolved_socket"] in found[0] + found[1]
    for key in SEALED:
        bad = {**SEALED, key: "open" if key != "allowed_connect" else "403"}
        problems = egress_cli.probe_problems(json.dumps(bad))
        assert len(problems) == 1 and egress_cli.PROBE_CHECKS[key] in problems[0]
    for garbled in ("", "not json", "[]", json.dumps({"allowed_connect": "200"})):
        assert egress_cli.probe_problems(garbled), garbled
    long = {**SEALED, "direct_tcp": "x" * 500}
    assert len(egress_cli.probe_problems(json.dumps(long))[0]) < 200
    assert egress_cli.probe_argv("sb-ro") == [
        f"{W}/sb-netns-exec",
        "sb-ro",
        "probe",
        "--",
    ]
    with pytest.raises(ValueError):
        egress_cli.probe_argv("sb-x")
    assert f"{W}/sb-netns-exec" == egress_cli.LAUNCHER
    assert f"switchboard ALL=(root) NOPASSWD: {egress_cli.LAUNCHER}" in keys(
        DEPLOY / "sudoers"
    )


def test_status_and_render_share_the_daemons_namespaces(tmp_path):  # 4, 7
    cfg = make_config(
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
    rows = egress_cli.namespace_status(
        cfg, installed_dir=tmp_path / "none", netns_dir=tmp_path / "none",
        is_active=lambda unit: "inactive",
    )  # fmt: skip
    plans = {
        runtime_egress.plan_for("build", cfg.repos[0], cfg).ns,
        runtime_egress.plan_for("read_only", cfg.repos[0], cfg).ns,
    }
    assert {r.ns for r in rows} == plans == {"sb-b-platform", "sb-ro"}
    for r in rows:
        assert r.sha256 == content_sha256(namespaces_for(cfg)[r.ns])
