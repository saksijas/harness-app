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

import pytest  # M5 Task 5: the strict xfail below (end M5 Task 5)
import yaml

from switchboard import doctor
from switchboard.config import AccountConfig, Settings

# M3c final review: doctor's own fixtures, to produce real check names.
from tests.test_doctor import (  # noqa: F401
    TOKEN,
    CrossRunner,
    FakeRunner,
    claude_homes,
    codex_homes,
    codex_host,
    host,
    m4s_security_world,  # M4S Task 14: doctor's security lines, sealed world
    python_stat,
    worker_uid,
)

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


# M3c final review ---------------------------------------------------------------
#
# More failure modes: step 7 installs the example repo list, so a placeholder
# `app` entry ends up live; a `fix:` line said to "run as written" although
# `switchboard` is not on root's PATH and must run as the daemon user; doctor
# said to catch GH_TOKEN in the unit, which it never reads; the `repos file`
# owner rule undocumented; Codex dirs named two ways; a documented doctor
# check name that doctor never produces; the execution record still calling
# merged fixes pending.

DEPLOY = ROOT / "deploy" / "README.md"
RECORD = DOCS / "plans" / "2026-10-02-switchboard-m3c-accounts-repos-execution.md"


def test_step_7_installs_an_empty_repo_list_with_a_commented_example(
    tmp_path,
) -> None:
    from switchboard.config import RepoConfig
    from switchboard.core.repo_registry import append_repo_yaml

    example = (ROOT / "config.example" / "repos.yaml").read_text()
    assert yaml.safe_load(example)["repos"] == []
    # The example entry stays, as a comment.
    assert "#   - alias: app" in example and "#     auto_allow_commands:" in example
    # `repo add` appends to the installed copy.
    copy = tmp_path / "repos.yaml"
    copy.write_text(example)
    append_repo_yaml(copy, RepoConfig(alias="x", path=Path("/srv/x")))
    assert [r["alias"] for r in yaml.safe_load(copy.read_text())["repos"]] == ["x"]
    # Step 7 copies the example: what it copies registers nothing.
    assert "config.example/repos.yaml /var/lib/switchboard/repos.yaml" in (
        DEPLOY.read_text()
    )


def test_fix_lines_are_not_claimed_to_run_as_written() -> None:
    deploy = DEPLOY.read_text()
    assert "runs as written" not in deploy
    assert "not on root's `PATH`" in deploy


def test_doctor_is_not_claimed_to_read_the_unit_environment() -> None:
    deploy = DEPLOY.read_text()
    example = (ROOT / "config.example" / "switchboard.yaml").read_text()
    readme = (ROOT / "README.md").read_text()
    for text in (deploy, example, readme):
        assert "--env-file" in text
    assert "systemctl show switchboard -p Environment" in deploy
    assert "or `GH_CONFIG_DIR`: doctor FAILs `github env`, and" not in deploy


def test_repos_file_owner_rule_and_account_db_exit_are_documented() -> None:
    deploy = DEPLOY.read_text()
    assert "not owned by the daemon user" in deploy
    row = next(ln for ln in deploy.splitlines() if "`switchboard account list" in ln)
    assert "database" in row
    assert "the database cannot be opened" in (ROOT / "README.md").read_text()


def test_codex_account_dirs_are_named_one_way() -> None:
    for path in (DEPLOY, ROOT / "README.md", ROOT / "config.example" / "accounts.yaml"):
        text = path.read_text()
        assert "accounts/codex-<alias>" not in text, path
        assert "codex-<...>" not in text, path
    assert "/srv/switchboard/accounts/<codex alias>" in DEPLOY.read_text()


DOCUMENTED_CHECKS = (
    "claude homes",
    "accounts dir",
    "codex homes",
    "github auth",
    "github env",
    "gh config dir",
    "gh config isolation",
    "sbcodex gh config isolation",
    "repos file",
    "repo permissions",
    "sandbox",
    "codex read isolation",
    "home read confinement",
    "home canary",
    "claude keychain",
    # M4R Task 14: the stall, cap and hook lines (M4R spec §13), produced in
    # server mode (codex_host; `config ownership` is server-only) and laptop
    # mode below. Task 17 documents them in deploy/README.md.
    *(
        M4R_DOCTOR_LINES := (
            "heartbeat settings",
            "process probe",
            "budget caps",
            "codex cost",
            "hooks config",
            "hook sandbox",
            "config ownership",
            "account hooks",
        )
    ),
    # end M4R Task 14
    # M4L Task 16: the Linear lines (M4L Task 9), produced with Linear on.
    "linear",
    "linear env",
    "linear key",
    "linear auth",
    "linear mapping",
    "linear config isolation",
    "sbcodex linear config isolation",
    # end M4L Task 16
    # M4S Task 14: the security lines (spec §13), produced in server mode
    # (codex_host) or laptop mode (darwin) below.
    *(
        M4S_DOCTOR_LINES := (
            "egress namespaces",
            "egress probe",
            "egress backstop",
            "egress",
            "upload-capable hosts",
            "sandbox domains",
            "validation network",
            "worker credentials",
            "git credential helper",
            "codex account mcp",
            "mcp pins",
            "git config guard",
            "rule of two",
        )
    ),
    # end M4S Task 14
    # M5 Task 5: the LangGraph lines (M5 spec §9.3), produced in both modes.
    # Task 17 documents them in deploy/README.md.
    *(
        M5_DOCTOR_LINES := (
            "langgraph",
            "langgraph tracing",
            "graph saves",
            "executor",
            "graph threads",
        )
    ),
    # end M5 Task 5
)
# M4S Task 14: Task 18 documents the M4S lines. Until then the loop below
# checks that doctor produces each of them, and the strict xfail at the end
# of this file fails as soon as they are documented, so Task 18 empties
# this set and drops the marker.
# M4S Task 18: documented (deploy/README.md "Doctor lines (M4S)", README
# "Security"); the set is empty and the marker is gone.
DOCS_PENDING_M4S_T18: frozenset[str] = frozenset()
# end M4S Task 18
# end M4S Task 14
# M5 Task 5: Task 17 documents the M5 lines. Until then the loop below
# checks that doctor produces each of them, and the strict xfail at the end
# of this file fails as soon as they are documented, so Task 17 empties
# this set and drops the marker.
DOCS_PENDING_M5_T17: frozenset[str] = frozenset(M5_DOCTOR_LINES)
# end M5 Task 5


def test_documented_doctor_checks_are_ones_doctor_produces(
    codex_host,  # noqa: F811
    tmp_path,
) -> None:
    """Each name the docs give is a name a real `run_checks` produced (a
    server with Codex and GitHub, and a laptop with --canary on macOS), not
    just a string somewhere in doctor.py."""
    codex_host.settings.gh_config_dir = tmp_path / "gh"
    codex_host.settings.repos_file = tmp_path / "repos.yaml"
    # M4L Task 16: Linear on (a 0700 dir with a 0600 key); every run_checks
    # gets a fake linear_query, so nothing reaches the network.
    from switchboard.linear import auth as linear_auth
    from tests.test_doctor import GOOD_WS, LINEAR_KEY, LV

    linear_dir = tmp_path / "linear"
    linear_dir.mkdir(mode=0o700)
    linear_dir.chmod(0o700)
    linear_auth.write_key(linear_dir, LINEAR_KEY, stamp="t")
    codex_host.settings.linear_config_dir = linear_dir

    def linear_query(key):
        return LV, GOOD_WS

    # end M4L Task 16
    env = {**TOKEN, "GH_TOKEN": "x"}
    uids = {"sbworker": 1001, "sbcodex": 1002, "switchboard": 999}
    server = doctor.run_checks(
        codex_host,
        env,
        CrossRunner(),
        uid_of=uids.__getitem__,
        linear_query=linear_query,
    )
    names = {c.name for c in server}
    codex_host.settings.worker_user = None
    codex_host.settings.worker_cli = None
    codex_host.accounts[-1] = AccountConfig(
        alias="codex-a", provider="codex", config_dir=tmp_path / "cx"
    )
    canary = doctor.Check("home canary", True, "ran")
    laptop = doctor.run_checks(
        codex_host,
        {**TOKEN, "LINEAR_API_KEY": "x"},  # M4L Task 16: `linear env`
        FakeRunner(),
        platform="darwin",
        canary=canary,
        linear_query=linear_query,
    )
    names |= {c.name for c in laptop}
    deploy, readme = DEPLOY.read_text(), (ROOT / "README.md").read_text()
    # M5 Task 5: the M5 lines wait for Task 17's docs (as M4S's did for 18)
    for name in DOCUMENTED_CHECKS:
        if name not in DOCS_PENDING_M4S_T18 | DOCS_PENDING_M5_T17:
            assert f"`{name}`" in deploy + readme, f"{name} is not documented"
        assert name in names, f"doctor does not produce {name!r}"
    # end M5 Task 5


# M4R Task 14: the M4R lines' clean world (injected probes, no real /proc).
from tests.test_doctor import m4r_stall_world  # noqa: E402, F401


# M4R Task 17: the M4R doctor lines are documented (the pending set and its
# strict xfail from Task 14 are gone).
def test_the_m4r_doctor_lines_are_documented() -> None:
    text = DEPLOY.read_text() + (ROOT / "README.md").read_text()
    missing = [n for n in sorted(M4R_DOCTOR_LINES) if f"`{n}`" not in text]
    assert not missing, f"not documented: {missing}"


# end M4R Task 14


def test_the_execution_record_has_the_final_fixes_and_no_stale_pending() -> None:
    text = RECORD.read_text()
    assert "Final review: product fixes" in text
    for sha in ("13d3969", "70fb9fd", "44206e9"):
        assert sha in text, sha
    assert "Task 12 fixes (pending)" not in text
    assert "**pending**: `m3c-task12-fixes`" not in text


# M4S Task 14
# M4S Task 18: the strict xfail marker is removed (the lines are documented),
# and the test checks every M4S line, not the (now empty) pending set.
def test_the_m4s_doctor_lines_are_documented() -> None:
    text = DEPLOY.read_text() + (ROOT / "README.md").read_text()
    assert not DOCS_PENDING_M4S_T18
    missing = [n for n in sorted(M4S_DOCTOR_LINES) if f"`{n}`" not in text]
    assert not missing, f"not documented yet: {missing}"


# end M4S Task 18


# end M4S Task 14


# M5 Task 5: Task 17 documents the M5 lines, empties DOCS_PENDING_M5_T17
# and removes this marker (strict: it fails once they are documented).
@pytest.mark.xfail(strict=True, reason="M5 Task 17 documents the M5 doctor lines")
def test_the_m5_doctor_lines_are_documented() -> None:
    text = DEPLOY.read_text() + (ROOT / "README.md").read_text()
    assert not DOCS_PENDING_M5_T17
    missing = [n for n in sorted(M5_DOCTOR_LINES) if f"`{n}`" not in text]
    assert not missing, f"not documented yet: {missing}"


# end M5 Task 5
