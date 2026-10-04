"""The M3c docs say what an operator must do, with the names the code uses.

Failure modes: an operator following the deploy README still logs a Codex
account in by hand because the README says `codex-worker` refuses login (it
accepts exactly `login --device-auth` since M3c); keeps repos.yaml in the
root-owned /etc/switchboard, so `repo add` cannot write it; never runs the two
`chattr +i` lines and wonders why no task starts; sets GH_TOKEN in the env
file; believes `account enable` clears a cooldown or a bad login; or trusts
laptop-mode home confinement to cover the Keychain. A documented key or
command that drifted from the code is a failure too.
"""

from pathlib import Path

from switchboard.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"

NEW_KEYS = (
    "claude_cli",
    "probe_timeout_seconds",
    "health_interval_minutes",
    "usage_skip_percent",
    "gh_cli",
    "gh_config_dir",
    "repos_root",
    "worker_group",
    "repos_file",
    "home_confinement",
    "home_read_allow",
    "session_copy_timeout_seconds",
)


def test_config_example_documents_every_m3c_key_and_each_is_a_real_setting() -> None:
    text = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in NEW_KEYS:
        assert key in text, f"config.example/switchboard.yaml does not mention {key}"
        assert key in Settings.model_fields, f"{key} is documented but is not a setting"
    repos = (ROOT / "config.example" / "repos.yaml").read_text()
    assert "switchboard repo add" in repos and "repos_file" in repos


def test_deploy_readme_documents_the_new_commands_and_wrapper_subcommands() -> None:
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in (
        "account login",
        "account check",
        "--accept-login",
        "--clear-cooldown",
        "login --device-auth",
        "repo add",
        "repos_file",
        "chattr +i",
        "--insecure-storage",
        "--sb-fingerprint",
        "--sb-session-copy",
        "GH_CONFIG_DIR",
        "doctor --canary",
        "retry on another account",
        "claude homes",
        "github auth",
        "gh config dir",
        "gh config isolation",
        "usage_skip_percent",
        "home_read_allow",
    ):
        assert needle in text, f"deploy/README.md does not mention {needle!r}"
    assert "GH_TOKEN" in text  # the "never set it in the unit or env file" warning
    # The pre-M3c sentence that sent Codex logins around the wrapper.
    assert "refuses `login` on purpose" not in text


def test_wrappers_and_docs_agree_on_the_accounts_root_and_codex_login() -> None:
    claude_worker = (ROOT / "deploy" / "claude-worker").read_text()
    codex_worker = (ROOT / "deploy" / "codex-worker").read_text()
    deploy = (ROOT / "deploy" / "README.md").read_text()
    assert "/srv/switchboard/accounts" in claude_worker
    assert "/srv/switchboard/accounts" in deploy
    assert "--sb-session-copy" in claude_worker and "--sb-fingerprint" in claude_worker
    assert '"$2" == --device-auth' in codex_worker


def test_readme_documents_the_m3c_commands() -> None:
    readme = (ROOT / "README.md").read_text()
    for needle in (
        "switchboard account login",
        "switchboard account list",
        "switchboard account check",
        "switchboard account disable",
        "switchboard account enable",
        "switchboard repo add",
        "switchboard repo list",
        "SWITCHBOARD_CONFIG",
        "home_confinement",
        "home_read_allow",
        "doctor --canary",
        "Retry on another account",
        "usage_skip_percent",
    ):
        assert needle in readme, needle


def test_the_execution_record_and_index_exist() -> None:
    record = DOCS / "plans" / "2026-10-02-switchboard-m3c-accounts-repos-execution.md"
    text = record.read_text()
    for needle in (
        "Rulings",
        "Decisions as built",
        "Deviations",
        "Live results",
        "Open items for M4",
        "Final review and fix wave",
    ):
        assert needle in text, needle
    index = (DOCS / "plans" / "README.md").read_text()
    assert record.name in index
    assert "2026-10-02-switchboard-m3c-accounts-repos.md" in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M3c)" in roadmap
