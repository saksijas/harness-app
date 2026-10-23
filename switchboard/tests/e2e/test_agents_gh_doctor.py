"""`switchboard doctor`'s `agents gh` line (D8).

Failure modes written down before the code:
1. doctor is silent about the login agents use, or names the wrong one;
2. a broken setup reads as fine: gh_config_dir unset, gh not signed in, no
   full-access repo (each must WARN, with its fix);
3. the C0 fallback (full-access Codex builders have no gh) is not stated;
4. the accepted risk (agents' sandboxes can read the gh login file, until
   036) is not listed;
5. doctor prints a token gh showed it (`gh auth status` can print one);
6. a server gets a line about agents' gh at all (it never gives them gh).
"""

from switchboard import config as config_mod
from switchboard import doctor
from switchboard.config import AccountConfig
from switchboard.doctor import CommandResult
from tests.e2e.gh_harness import SECRET_TOKEN, write_steps_artifact
from tests.e2e.test_full_access import write_config

ARTIFACT = "agents_gh_doctor"
STATUS = (
    "github.com\n"
    "  ✓ Logged in to github.com account sb-bot (keyring)\n"
    "  - Active account: true\n"
    "  - Git operations protocol: https\n"
    f"  - Token: {SECRET_TOKEN}\n"
    "  - Token scopes: 'repo', 'workflow'\n"
)


class Runner:
    def __init__(self, result: CommandResult) -> None:
        self.result, self.calls = result, []

    def __call__(self, argv: list[str]) -> CommandResult:
        self.calls.append(argv)
        return self.result


def line(cfg, runner) -> list:
    got = doctor.agents_gh_checks(cfg, runner)
    return [[c.name, "WARN" if c.warn else ("ok" if c.ok else "FAIL"), c.detail]
            for c in got]  # fmt: skip


def test_agents_gh_doctor(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    gh_dir = tmp_path / "gh"
    repos = [
        {"alias": "app", "github": "octo/app"},
        {"alias": "lib", "github": "octo/lib", "full_access": False},
        {"alias": "web", "github": "octo/web"},
    ]
    signed_in = Runner(CommandResult(0, STATUS, ""))
    steps = []

    # 1, 3, 4, 5: PASS with the login, the full-access repos, the risk
    cfg = write_config(tmp_path / "ok", {"gh_config_dir": str(gh_dir)}, repos)
    [[name, verdict, detail]] = got = line(cfg, signed_in)
    assert (name, verdict) == ("agents gh", "ok")
    assert detail.startswith(
        f"agents use gh as sb-bot (gh_config_dir {gh_dir}) on full-access repos:"
        " app, web; everyone reads, builders act on their own PR; push, PR create"
        " and merge stay with Core"
    ), detail
    assert doctor.AGENTS_GH_RISK in detail and "until 036" in detail
    assert SECRET_TOKEN not in detail and "gho_" not in detail
    assert "codex" not in detail  # no Codex account: no fallback to state
    [argv] = signed_in.calls
    assert argv[-5:] == ["gh", "auth", "status", "--hostname", "github.com"]
    assert f"GH_CONFIG_DIR={gh_dir}" in argv and "GH_TOKEN" in argv  # `-u GH_TOKEN`
    steps.append({"step": "1 PASS: the login, the repos, the risk; no token",
                  "line": scrub(got, tmp_path)})  # fmt: skip

    # 3: a Codex account: the C0 fallback is stated
    cfg.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    [[_, verdict, detail]] = got = line(cfg, signed_in)
    assert verdict == "ok"
    assert "codex full-access builders: no gh (codex hooks unavailable)" in detail
    steps.append({"step": "3 the C0 fallback is stated", "line": scrub(got, tmp_path)})

    # 2: the WARN variants
    unset = write_config(tmp_path / "unset", {}, repos)
    out = Runner(CommandResult(1, "", "You are not logged into any GitHub hosts."))
    signed_out = write_config(tmp_path / "out", {"gh_config_dir": str(gh_dir)}, repos)
    none = write_config(
        tmp_path / "none", {"gh_config_dir": str(gh_dir), "full_access": False},
        [{**r, "full_access": False} for r in repos],
    )  # fmt: skip
    warns = {
        "unset": line(unset, signed_in),
        "signed out": line(signed_out, out),
        "no full-access repo": line(none, signed_in),
    }
    for name, rows in warns.items():
        [[_, verdict, _]] = rows
        assert verdict == "WARN", (name, rows)
    assert warns["unset"][0][2] == "agents have no gh; fix: switchboard github login"
    assert "gh is not signed in for agents" in warns["signed out"][0][2]
    assert "github login" in warns["signed out"][0][2]
    assert warns["no full-access repo"][0][2] == "off: no full-access repo"
    steps.append({"step": "2 the WARN variants",
                  "warns": {k: scrub(v, tmp_path) for k, v in warns.items()}})

    # 5: gh printing a token on a failed status is never echoed either
    leaky = Runner(CommandResult(1, f"token {SECRET_TOKEN}", f"err {SECRET_TOKEN}"))
    assert SECRET_TOKEN not in str(line(signed_out, leaky))

    # 6: a server: no line (agents never get gh there)
    server = write_config(
        tmp_path / "server",
        {"worker_user": "sbworker", "worker_cli": "/usr/local/bin/sb-worker",
         "gh_config_dir": str(gh_dir)},
        repos,
    )  # fmt: skip
    assert line(server, signed_in) == []
    steps.append({"step": "6 a server: no agents gh line", "line": []})

    # the line sits in run_checks right after the github block
    names = [c.name for c in doctor.run_checks(cfg, {}, signed_in)]
    at = names.index("agents gh")
    assert names[at - 2 : at] == ["github auth", "gh config dir"], names
    steps.append({"step": "7 in doctor, after the github block",
                  "after": names[at - 2 : at]})  # fmt: skip
    write_steps_artifact(ARTIFACT, steps)


def scrub(rows: list, tmp_path) -> list:
    return [[n, v, d.replace(str(tmp_path), "<tmp>")] for n, v, d in rows]
