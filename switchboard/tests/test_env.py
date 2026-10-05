from pathlib import Path

from switchboard.config import SECRET_ENVS, TELEGRAM_TOKEN_ENV
from switchboard.runtimes import env as env_module
from switchboard.runtimes.env import codex_env, is_scrubbed, scrubbed_overrides


def test_codex_env_is_an_allowlist_plus_codex_home(tmp_path: Path) -> None:
    source = {
        "PATH": "/usr/bin",
        "HOME": "/home/w",
        "LANG": "C.UTF-8",
        TELEGRAM_TOKEN_ENV: "tok",
        "OPENAI_API_KEY": "sk-x",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "GH_TOKEN": "gh",
    }
    out = codex_env(tmp_path / "acct", source)
    assert out == {
        "PATH": "/usr/bin",
        "HOME": "/home/w",
        "LANG": "C.UTF-8",
        "CODEX_HOME": str(tmp_path / "acct"),
    }
    assert TELEGRAM_TOKEN_ENV in source  # the caller's mapping is untouched


def test_every_daemon_secret_is_scrubbed_even_if_allowlisted(
    tmp_path: Path, monkeypatch
) -> None:
    for name in SECRET_ENVS:
        assert is_scrubbed(name)
    monkeypatch.setattr(env_module, "SCRUB_ENVS", (*SECRET_ENVS, "TERM"))
    assert "TERM" not in codex_env(tmp_path, {"TERM": "xterm", "PATH": "/b"})


def test_scrub_list_is_extensible_by_prefix(monkeypatch) -> None:
    monkeypatch.setattr(env_module, "SCRUB_PREFIXES", ("GH_", "GITHUB_"))
    # M3c Task 8: SCRUB_ENVS now lists GitHub names too; pin it to the daemon
    # secrets so this test still checks the prefix mechanism alone.
    monkeypatch.setattr(env_module, "SCRUB_ENVS", SECRET_ENVS)
    source = {"GH_TOKEN": "t", "GITHUB_TOKEN": "t", "GH_CONFIG_DIR": "/g", "PATH": "/b"}
    assert scrubbed_overrides(source) == {
        **{name: "" for name in SECRET_ENVS},
        "GH_TOKEN": "",
        "GITHUB_TOKEN": "",
        "GH_CONFIG_DIR": "",
    }
    assert is_scrubbed("GH_ANYTHING") and not is_scrubbed("PATH")


def test_scrubbed_overrides_default_is_exactly_the_secrets_and_github_names() -> None:
    expected = {*SECRET_ENVS, "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                "GITHUB_ENTERPRISE_TOKEN", "GH_CONFIG_DIR"}  # fmt: skip
    # M4L Task 1: and the Linear names (spec §3.2).
    expected |= {"LINEAR_API_KEY", "SWITCHBOARD_LINEAR_API_KEY"}
    # end M4L Task 1
    assert scrubbed_overrides({}) == {name: "" for name in expected}
