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
    # M4S Task 8: and the agent sockets and askpass programs.
    expected |= {"SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS", "GIT_ASKPASS",
                 "GPG_AGENT_INFO"}  # fmt: skip
    # end M4S Task 8
    # M4S Task 19 (deliberate change): and the model-provider credentials;
    # a worker's model login comes from its account dir only.
    expected |= {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                 "ANTHROPIC_FOUNDRY_API_KEY", "AWS_BEARER_TOKEN_BEDROCK",
                 "OPENAI_API_KEY", "CODEX_API_KEY", "AZURE_OPENAI_API_KEY",
                 "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY"}  # fmt: skip
    # end M4S Task 19
    # 081 (deliberate change): and the CircleCI token names
    expected |= {"CIRCLECI_TOKEN", "CIRCLE_TOKEN", "SWITCHBOARD_CIRCLECI_TOKEN"}
    # end 081
    # 088 T4 (deliberate change): and the Slack token names
    expected |= {"SLACK_USER_TOKEN", "SLACK_BOT_TOKEN", "E2E_EMAIL", "E2E_PASSWORD"}
    # end 088 T4
    assert scrubbed_overrides({}) == {name: "" for name in expected}
    # crew door keys: every crew door bearer, by prefix
    assert is_scrubbed("JO_CREW_TOKEN") and is_scrubbed("JO_CREW_TOKEN_REVIEWER_1")
    assert scrubbed_overrides({"JO_CREW_TOKEN_B2": "x"})["JO_CREW_TOKEN_B2"] == ""


# M4S Task 8: an inherited agent socket or askpass program never reaches a
# worker. Failure modes: the names missing from the scrub list, so the Claude
# CLI inherits them (the SDK merges os.environ); a Codex pass-through edit
# admitting them.
def test_agent_sockets_are_blanked_for_claude_and_dropped_for_codex(
    tmp_path: Path,
) -> None:
    agent = {
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "SSH_AGENT_PID": "1",
        "SSH_ASKPASS": "/a",
        "GIT_ASKPASS": "/a",
        "GPG_AGENT_INFO": "/g",
    }
    blanked = scrubbed_overrides({**agent, "PATH": "/b"})
    assert {name: blanked[name] for name in agent} == dict.fromkeys(agent, "")
    assert "PATH" not in blanked
    assert not set(agent) & set(codex_env(tmp_path, {**agent, "PATH": "/b"}))


# end M4S Task 8
