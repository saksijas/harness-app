"""M4S Task 4: hostname rules, per-repo egress hosts, model hosts, the
server-mode refusals, Core's secrets and the intake secret declarations
(M4S spec §5.4, §7.4, §12; S2, S10, S11, S17, S18; E2, E3).

Failure modes, written before the code (AGENTS.md):

Hostnames (`egress.hosts`, the only validator; E3):
1. a wildcard (`*.npmjs.org`, `*`, `npmjs.*`) is accepted or normalised
   instead of refused with the spec's message;
2. a leading dot, a port, a scheme, a path, userinfo, whitespace inside,
   an underscore, an empty label, a label over 63 characters, a name over
   253 characters, a single label (`pypi`) or an empty string passes;
3. an IP literal in any spelling passes: dotted, IPv6, bracketed, decimal
   (`2130706433`), hex (`0x7f000001`), octal (`0177.0.0.1`), short (`127.1`),
   or a name whose last label is numeric (a browser or resolver may read it
   as IPv4);
4. a non-ASCII name is casefolded into an allowed ASCII one (the Kelvin
   sign `K` folds to `k`, `ß` to `ss`), so a host nobody listed matches;
5. case and one trailing dot are not folded (`PyPI.org.` must be
   `pypi.org`), or a duplicate after folding passes; more than 32 pass;
6. a non-string entry (a YAML number or null) passes or crashes;
7. a blocked range is missed: tailnet 100.64/10, link-local metadata,
   loopback (also IPv4-mapped IPv6), Tailscale's IPv6 ULA; or a public
   address is blocked;
8. the default model hosts fail their own rule, contain an upload-capable
   host, or the upload-capable list misses GitHub, npm or PyPI uploads.

Configuration:
9. `repos.yaml` `egress.hosts: ["*.x.com"]` loads (or a hand edit picked
   up by `reload_repos` replaces the old list) instead of failing with the
   S2 message; a typo inside `egress:` is ignored;
10. per-repo hosts are not normalised in the loaded config;
11. `model_hosts` does not default to S10's lists, a one-runtime override
    drops the other runtime's defaults, a wildcard or an unknown runtime
    passes, or one Settings' list aliases the module default;
12. `staging_dir` may be relative (a daemon-cwd path);
13. server mode (worker_user) with `sandbox.enabled: false` or
    `egress.mode: off` loads; a laptop with either is refused;
14. `sandbox.network_allowed_domains` (added to every builder run) takes a
    wildcard, or still defaults to package hosts (S2: empty);
    the example config still lists package hosts.

Secrets:
15. `CORE_SECRETS` misses a scrub name (SECRET_ENVS, GITHUB_ENVS,
    LINEAR_ENVS), the gh dir, the Linear dir, the Telegram token file or an
    account dir; or lists an unset (None) path;
16. a source in `intake.SOURCES` (after the app registers Linear and the
    stack source) lacks `secret_envs`/`secret_dirs`, declares a name the
    worker env scrub does not cover, or a dir the sandbox does not deny;
    Linear does not declare its key, the stack source its GitHub token;
17. `register_source` accepts a source without the declarations (a future
    source would silently escape the tracker-token test).
"""

import ipaddress
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from switchboard.config import (
    CORE_SECRETS,
    DEFAULT_SANDBOX_DOMAINS,
    SECRET_ENVS,
    EgressSettings,
    RepoConfig,
    RepoEgress,
    SandboxConfig,
    Settings,
    load_config,
)
from switchboard.egress.hosts import (
    BLOCKED_NETS,
    DEFAULT_MODEL_HOSTS,
    HOST_RE,
    UPLOAD_CAPABLE,
    is_blocked_address,
    is_ip_literal,
    is_valid_host,
    normalise_host,
    validate_hosts,
)
from switchboard.runtimes.env import GITHUB_ENVS, LINEAR_ENVS, is_scrubbed

EXAMPLE = Path(__file__).parent.parent / "config.example"
KELVIN = chr(0x212A)  # folds to "k" under casefold()
WILDCARD_MSG = "egress.hosts takes exact hostnames; `*.npmjs.org` is a wildcard (M4S)"


# --- hostnames ----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["*.npmjs.org", "*", "npmjs.*", "a.*.org"])
def test_wildcards_are_refused_with_the_spec_message(bad):  # (1)
    with pytest.raises(ValueError, match="is a wildcard \\(M4S\\)"):
        validate_hosts([bad], "egress.hosts")
    with pytest.raises(ValueError) as exc:
        validate_hosts(["*.npmjs.org"], "egress.hosts")
    assert str(exc.value) == WILDCARD_MSG


@pytest.mark.parametrize(
    "bad",
    [
        ".npmjs.org", "npmjs.org:443", "https://pypi.org", "pypi.org/simple",
        "user@pypi.org", "py pi.org", "py_pi.org", "pypi..org", "-pypi.org",
        "pypi-.org", "a" * 64 + ".org", ("a" * 62 + ".") * 4 + "org", "pypi",
        "", " ", "pypi.org..", "pypi.org\n.x", "pypi.org\x00",
    ],
)  # fmt: skip
def test_non_hostnames_are_refused(bad):  # (2)
    with pytest.raises(ValueError, match="is not a hostname"):
        validate_hosts([bad], "egress.hosts")
    assert not is_valid_host(normalise_host(bad))


@pytest.mark.parametrize(
    "bad",
    [
        "1.1.1.1", "[::1]", "::1", "2130706433", "0x7f000001", "0177.0.0.1",
        "127.1", "1.2.3.4.5", "example.123", "example.0x7f", "[fd7a:115c:a1e0::1]",
    ],
)  # fmt: skip
def test_ip_literals_and_numeric_last_labels_are_refused(bad):  # (3)
    with pytest.raises(ValueError, match="is not a hostname"):
        validate_hosts([bad], "egress.hosts")
    assert not is_valid_host(normalise_host(bad))


@pytest.mark.parametrize(
    "lit", ["1.1.1.1", "[::1]", "2130706433", "0x7f000001", "0177.0.0.1", "127.1"]
)
def test_is_ip_literal(lit):  # (3)
    assert is_ip_literal(lit)


def test_is_ip_literal_is_false_for_names():
    assert not is_ip_literal("pypi.org") and not is_ip_literal("0x7f.example")


@pytest.mark.parametrize("bad", [KELVIN + "ey.org", "stra\u00dfe.org", "p\u00fdpi.org"])
def test_non_ascii_is_never_folded_into_ascii(bad):  # (4)
    assert not normalise_host(bad).isascii()
    with pytest.raises(ValueError, match="is not a hostname"):
        validate_hosts([bad], "egress.hosts")
    assert normalise_host(KELVIN + "ey.org") != "key.org"


def test_case_and_trailing_dot_fold_and_duplicates_count_after():  # (5)
    assert validate_hosts(["PyPI.org."], "egress.hosts") == ["pypi.org"]
    assert normalise_host("  PyPI.ORG. ") == "pypi.org"
    with pytest.raises(ValueError, match="duplicate host"):
        validate_hosts(["pypi.org", "PYPI.org."], "egress.hosts")
    many = [f"h{i}.example.com" for i in range(33)]
    assert len(validate_hosts(many[:32], "egress.hosts")) == 32
    with pytest.raises(ValueError, match="at most 32 hosts"):
        validate_hosts(many, "egress.hosts")
    assert validate_hosts([], "egress.hosts") == []


@pytest.mark.parametrize("bad", [443, None, ["pypi.org"], b"pypi.org"])
def test_non_strings_are_refused(bad):  # (6)
    with pytest.raises(ValueError, match="hosts must be strings"):
        validate_hosts([bad], "egress.hosts")  # type: ignore[list-item]


@pytest.mark.parametrize(
    "ip",
    [
        "100.100.1.1", "100.64.0.1", "169.254.169.254", "127.0.0.1",
        "::ffff:127.0.0.1", "::ffff:100.100.1.1", "fd7a:115c:a1e0::1", "::1",
        "10.1.2.3", "172.16.0.1", "192.168.1.1", "0.0.0.0", "fe80::1",
        "224.0.0.1", "255.255.255.255", "64:ff9b::7f00:1",
    ],
)  # fmt: skip
def test_blocked_addresses(ip):  # (7)
    assert is_blocked_address(ip)


@pytest.mark.parametrize("ip", ["104.16.0.1", "1.1.1.1", "2606:4700::1111"])
def test_public_addresses_are_not_blocked(ip):  # (7)
    assert not is_blocked_address(ip)
    assert all(isinstance(n, ipaddress.IPv4Network | ipaddress.IPv6Network)
               for n in BLOCKED_NETS)  # fmt: skip


# M4S final fix B. Failure mode (7b): a rebinding answer reaches the
# metadata service or a private range through a block the list missed:
# 6to4 (2002::/16 embeds an IPv4 address: 2002:a9fe:a9fe:: is
# 169.254.169.254), Teredo (2001::/32 embeds one too), the deprecated
# site-local fec0::/10, the benchmarking range 198.18.0.0/15 and the IETF
# protocol block 192.0.0.0/24 (192.0.0.170/171: NAT64 discovery). And the
# new blocks must not swallow public neighbours (2001:4860::/32 is Google,
# 198.20.0.1 is past the /15).
@pytest.mark.parametrize(
    "ip",
    ["2002:a9fe:a9fe::1", "2002::1", "2001:0:a9fe:a9fe::1", "2001::1", "fec0::1",
     "feff::1", "198.18.0.1", "198.19.255.254", "192.0.0.170", "192.0.0.1"],
)  # fmt: skip
def test_tunnelled_and_special_ranges_are_blocked(ip):  # (7b)
    assert is_blocked_address(ip)


@pytest.mark.parametrize(
    "ip", ["2001:4860:4860::8888", "2001:200::1", "198.20.0.1", "192.0.1.1",
           "2003::1"],
)  # fmt: skip
def test_the_new_blocks_keep_their_public_neighbours(ip):  # (7b)
    assert not is_blocked_address(ip)


# end M4S final fix B


def test_default_model_hosts_and_upload_capable():  # (8)
    assert set(DEFAULT_MODEL_HOSTS) == {"claude", "codex"}
    assert DEFAULT_MODEL_HOSTS["claude"] == (
        "api.anthropic.com",
        "console.anthropic.com",
        "claude.ai",
    )
    assert DEFAULT_MODEL_HOSTS["codex"] == (
        "chatgpt.com",
        "auth.openai.com",
        "api.openai.com",
    )
    for hosts in DEFAULT_MODEL_HOSTS.values():
        assert validate_hosts(list(hosts), "model_hosts") == list(hosts)
        assert not set(hosts) & UPLOAD_CAPABLE
    assert {
        "github.com",
        "api.github.com",
        "uploads.github.com",
        "registry.npmjs.org",
        "upload.pypi.org",
    } <= UPLOAD_CAPABLE
    assert all(HOST_RE.fullmatch(h) for h in UPLOAD_CAPABLE)


# --- configuration --------------------------------------------------------------


def write(d: Path, name: str, text: str) -> None:
    (d / name).write_text(text)


BASE = "db_path: /x/sb.db\nworktree_root: /x/wt\ntailscale_login: me@x\n"


def _dir(tmp_path: Path, settings: str = "", repos: str = "repos: []\n") -> Path:
    write(tmp_path, "switchboard.yaml", BASE + settings)
    write(tmp_path, "accounts.yaml", "accounts: []\n")
    write(tmp_path, "repos.yaml", repos)
    return tmp_path


def test_repo_wildcard_fails_to_load_with_the_s2_message(tmp_path):  # (9)
    d = _dir(
        tmp_path,
        repos="repos:\n  - {alias: app, path: /srv/app,"
        " egress: {hosts: ['*.npmjs.org']}}\n",
    )
    with pytest.raises(ValidationError) as exc:
        load_config(d)
    assert WILDCARD_MSG in str(exc.value)
    with pytest.raises(ValidationError, match="Extra inputs"):
        RepoConfig.model_validate(
            {"alias": "a", "path": "/a", "egress": {"host": ["pypi.org"]}}
        )


def test_reload_keeps_the_old_list_on_a_wildcard(tmp_path):  # (9)
    d = _dir(tmp_path, repos="repos:\n  - {alias: app, path: /srv/app}\n")
    config = load_config(d)
    write(
        d,
        "repos.yaml",
        "repos:\n  - {alias: app, path: /srv/app, egress: {hosts: ['*.x.com']}}\n",
    )
    assert config.reload_repos(force=True) is False
    assert config.repo("app").egress.hosts == []


def test_repo_hosts_load_normalised(tmp_path):  # (10)
    d = _dir(
        tmp_path,
        repos="repos:\n  - {alias: app, path: /srv/app,"
        " egress: {hosts: [PyPI.org., files.pythonhosted.org]}}\n"
        "  - {alias: web, path: /srv/web}\n",
    )
    config = load_config(d)
    assert config.repo("app").egress.hosts == ["pypi.org", "files.pythonhosted.org"]
    assert config.repo("web").egress == RepoEgress()
    assert config.repo("web").egress.hosts == []


def settings(**kw) -> Settings:
    return Settings(db_path=Path("/s/sb.db"), worktree_root=Path("/w"),
                    tailscale_login="me", **kw)  # fmt: skip


def test_model_hosts_default_override_and_validation():  # (11)
    s = settings()
    assert s.egress.mode == "auto" and s.egress.staging_dir is None
    assert s.egress.model_hosts == {k: list(v) for k, v in DEFAULT_MODEL_HOSTS.items()}
    s.egress.model_hosts["claude"].append("x.example.com")
    assert "x.example.com" not in settings().egress.model_hosts["claude"]
    assert "x.example.com" not in DEFAULT_MODEL_HOSTS["claude"]
    one = EgressSettings(model_hosts={"claude": ["API.anthropic.com."]})
    assert one.model_hosts == {
        "claude": ["api.anthropic.com"],
        "codex": list(DEFAULT_MODEL_HOSTS["codex"]),
    }
    with pytest.raises(ValidationError, match="is a wildcard"):
        EgressSettings(model_hosts={"codex": ["*.openai.com"]})
    with pytest.raises(ValidationError):
        EgressSettings(model_hosts={"gemini": ["x.example.com"]})
    with pytest.raises(ValidationError):
        EgressSettings(mode="strict")
    with pytest.raises(ValidationError, match="Extra inputs"):
        EgressSettings(hosts=["pypi.org"])


def test_model_hosts_from_yaml(tmp_path):  # (11)
    d = _dir(tmp_path, "egress:\n  model_hosts:\n    codex: [api.openai.com]\n")
    mh = load_config(d).settings.egress.model_hosts
    assert mh["codex"] == ["api.openai.com"]
    assert mh["claude"] == list(DEFAULT_MODEL_HOSTS["claude"])


def test_staging_dir_must_be_absolute():  # (12)
    assert EgressSettings(staging_dir="/srv/sb/egress").staging_dir == Path(
        "/srv/sb/egress"
    )
    with pytest.raises(ValidationError, match="absolute"):
        EgressSettings(staging_dir="egress-staging")


SERVER = "worker_user: sbworker\nworker_cli: /usr/local/bin/worker-cli\n"


@pytest.mark.parametrize(
    "extra",
    ["sandbox:\n  enabled: false\n", "egress:\n  mode: 'off'\n"],
    ids=["sandbox-off", "egress-off"],
)
def test_server_mode_refuses_sandbox_or_egress_off(tmp_path, extra):  # (13)
    with pytest.raises(ValidationError, match=r"required in server mode \(M4S\)"):
        load_config(_dir(tmp_path, SERVER + extra))


@pytest.mark.parametrize(
    "extra", ["sandbox:\n  enabled: false\n", "egress:\n  mode: 'off'\n"]
)
def test_a_laptop_may_turn_either_off(tmp_path, extra):  # (13)
    config = load_config(_dir(tmp_path, extra))
    assert config.settings.worker_user is None


# M4S final fix B. Failure modes, written before the code:
# 13b. `egress: {mode: off}` written unquoted is YAML false: refused as "not
#      auto or off" on a laptop (where off is allowed) instead of loading
#      as off, and in server mode refused with a type error instead of the
#      M4S fix; `mode: true` (or `on`) loads as something;
# 14b. a wildcard left in an old `sandbox.network_allowed_domains` (M4S made
#      it an error) stops `serve` and `doctor` with a traceback instead of a
#      clean error that names the setting, the entry and the fix; doctor
#      cannot even report it.
def test_unquoted_off_loads_as_off(tmp_path):  # (13b)
    config = load_config(_dir(tmp_path, "egress:\n  mode: off\n"))
    assert config.settings.egress.mode == "off"
    assert EgressSettings(mode=False).mode == "off"
    for bad in (True, "on", "false", 0):
        with pytest.raises(ValidationError):
            EgressSettings(mode=bad)


def test_unquoted_off_in_server_mode_gets_the_m4s_fix(tmp_path):  # (13b)
    with pytest.raises(ValidationError, match=r"required in server mode \(M4S\)"):
        load_config(_dir(tmp_path, SERVER + "egress:\n  mode: off\n"))


OLD_WILDCARD = "sandbox:\n  network_allowed_domains: ['*.npmjs.org', pypi.org]\n"


def test_an_old_wildcard_domain_is_a_clean_config_error(tmp_path, capsys):  # (14b)
    from switchboard.cli import main

    d = _dir(tmp_path, OLD_WILDCARD)
    with pytest.raises(ValidationError, match="is a wildcard"):
        load_config(d)
    for argv, code in ((["serve"], 2), (["egress", "status"], 2)):
        assert main([*argv, "--config", str(d)]) == code
        out = capsys.readouterr()
        assert "Traceback" not in out.err + out.out
        assert out.err.startswith(f"switchboard: the configuration in {d} is invalid")
        assert "sandbox.network_allowed_domains" in out.err
        assert "`*.npmjs.org` is a wildcard" in out.err
        assert "fix: " in out.err and "egress.hosts" in out.err
        assert "input_value" not in out.err  # pydantic's echo of the value


def test_doctor_names_an_old_wildcard_domain(tmp_path, capsys):  # (14b)
    from switchboard.cli import main

    d = _dir(tmp_path, OLD_WILDCARD)
    assert main(["doctor", "--config", str(d)]) == 1
    out = capsys.readouterr()
    assert "Traceback" not in out.err + out.out
    (line,) = [ln for ln in out.out.splitlines() if ln.startswith("FAIL config")]
    assert "sandbox.network_allowed_domains" in line
    assert "`*.npmjs.org` is a wildcard" in line and "fix: " in line


# end M4S final fix B


def test_server_mode_with_defaults_loads(tmp_path):  # (13)
    config = load_config(_dir(tmp_path, SERVER))
    assert config.settings.egress.mode == "auto" and config.settings.sandbox.enabled


def test_sandbox_domains_are_empty_by_default_and_exact(tmp_path):  # (14)
    assert DEFAULT_SANDBOX_DOMAINS == ()
    assert SandboxConfig().network_allowed_domains == []
    assert SandboxConfig(
        network_allowed_domains=["PyPI.org."]
    ).network_allowed_domains == ["pypi.org"]
    with pytest.raises(ValidationError, match="is a wildcard"):
        SandboxConfig(network_allowed_domains=["*.npmjs.org"])
    example = load_config(EXAMPLE)
    assert example.settings.sandbox.network_allowed_domains == []


# --- secrets ----------------------------------------------------------------------


def test_core_secrets_lists_every_env_and_secret_path(config, tmp_path):  # (15)
    envs, paths = CORE_SECRETS(config)
    assert set(SECRET_ENVS) | set(GITHUB_ENVS) | set(LINEAR_ENVS) <= set(envs)
    assert len(envs) == len(set(envs)) and all(is_scrubbed(n) for n in envs)
    assert all(p is not None for p in paths)
    assert {a.config_dir for a in config.accounts} <= set(paths)
    bare = set(paths)
    s = config.settings.model_copy(
        update={
            "gh_config_dir": tmp_path / "gh",
            "linear_config_dir": tmp_path / "linear",
            "telegram_token_file": tmp_path / "tg" / "token",
        }
    )
    full = config.model_copy(update={"settings": s})
    _, paths = CORE_SECRETS(full)
    assert set(paths) - bare == {tmp_path / "gh", tmp_path / "linear",
                                 tmp_path / "tg" / "token"}  # fmt: skip
    assert len(paths) == len(set(paths))


def _assert_declares(source, config):
    name = getattr(source, "name", type(source).__name__)
    assert isinstance(getattr(source, "secret_envs", None), tuple), name
    assert all(isinstance(n, str) and is_scrubbed(n) for n in source.secret_envs), name
    dirs = source.secret_dirs(config)
    assert isinstance(dirs, tuple) and all(isinstance(p, Path) for p in dirs), name
    deny = set(config.sandbox_deny_read())
    assert set(dirs) <= deny, name
    return source.secret_envs, dirs


def test_every_registered_source_declares_its_secrets(config, tmp_path):  # (16)
    from switchboard.app import build
    from switchboard.linear import auth
    from switchboard.runtimes.fake import FakeRuntime
    from switchboard.workflow import intake

    lin = tmp_path / "linear"
    lin.mkdir(mode=0o700)
    lin.chmod(0o700)
    auth.write_key(lin, "lin_api_" + "k" * 40, stamp="t0")
    gh = tmp_path / "gh"
    gh.mkdir(mode=0o700)
    config.settings = config.settings.model_copy(
        update={"linear_config_dir": lin, "gh_config_dir": gh}
    )
    app, _ = build(
        config, runtimes={"claude": FakeRuntime()}, environ={}, linear_autopoll=False
    )
    with TestClient(app):
        sources = dict(intake.SOURCES)
    assert {"conversation", "form", "linear", "stack_review"} <= set(sources)
    got = {name: _assert_declares(src, config) for name, src in sources.items()}
    assert got["conversation"] == ((), ())
    assert got["form"] == ((), ())
    assert got["linear"] == (LINEAR_ENVS, (lin,))
    assert got["stack_review"] == (GITHUB_ENVS, (gh,))


def test_sources_declare_nothing_unset(config):  # (16)
    from switchboard.linear.intake import LinearSource
    from switchboard.workflow.stack.intake import StackSource

    assert LinearSource(lambda: None).secret_dirs(config) == ()
    assert StackSource().secret_dirs(config) == ()
    assert LinearSource(lambda: None).secret_envs == LINEAR_ENVS
    assert StackSource().secret_envs == GITHUB_ENVS


def test_register_source_refuses_a_source_without_declarations(monkeypatch):  # (17)
    from switchboard.workflow import intake

    monkeypatch.setattr(intake, "SOURCES", dict(intake.SOURCES))

    class Undeclared:
        name = "issues"

        def capture(self, *a, **k):
            raise NotImplementedError

        async def on_delivered(self, task, receipt):
            return None

    with pytest.raises(TypeError, match=r"Undeclared.*secret_envs"):
        intake.register_source(Undeclared())
    assert "issues" not in intake.SOURCES

    class Declared(Undeclared):
        secret_envs = ("GITHUB_TOKEN",)

        def secret_dirs(self, config):
            return ()

    intake.register_source(Declared())
    assert "issues" in intake.SOURCES
