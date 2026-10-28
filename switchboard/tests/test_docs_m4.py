"""The M4 docs say what an operator must do, with the names the code uses.

Failure modes: an operator upgrades the daemon before the sudoers file, so an
M3 sudoers drops GIT_CONFIG_KEY_3..5, GIT_NO_REPLACE_OBJECTS and
GIT_GRAFT_FILE and `codex-worker` refuses every read-only Codex run; never
installs `check-worker` / `check-worker-cli`, so a repo with a `validation:`
block is refused at admission with no hint where the wrapper comes from; runs
git older than 2.38 (no `merge-tree --write-tree`); writes a `validation:`
command as a shell string instead of an argv list; turns
`delivery.codex_routine_tool` on before live check (c) passed; trusts the
macOS `sandbox-exec` profile like bubblewrap; expects a draft PR from an
approved delivery without `publish.draft`; or expects Telegram to report every
review round. A documented setting, doctor check or sudoers name that drifted
from the code is a failure too, and so is a commented repos.yaml example that
would not load if uncommented.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import yaml

from switchboard import doctor
from switchboard.config import DeliverySettings, RepoConfig

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
DEPLOY = ROOT / "deploy" / "README.md"
README = ROOT / "README.md"
EXAMPLE = ROOT / "config.example"
RECORD = DOCS / "plans" / "2026-10-04-switchboard-m4-delivery-execution.md"


def test_config_example_documents_every_delivery_key() -> None:
    text = (EXAMPLE / "switchboard.yaml").read_text()
    assert "# delivery:" in text
    for key in DeliverySettings.model_fields:
        assert f"#   {key}:" in text, key


def test_repos_example_shows_a_delivery_ready_repo() -> None:
    text = (EXAMPLE / "repos.yaml").read_text()
    keys = (
        "github:",
        "validation:",
        "commands:",
        "run:",
        "checklist:",
        "draft:",
        "macos_network:",
        "network:",
        "timeout_seconds:",
        "required:",
    )
    for key in keys:
        assert key in text, key
    assert {"github", "validation", "review", "publish"} <= set(RepoConfig.model_fields)


def test_the_commented_repo_example_loads_when_uncommented() -> None:
    """Uncommenting the example entry (dropping each line's first '#') gives
    a repo list RepoConfig accepts, delivery blocks included."""
    lines = (EXAMPLE / "repos.yaml").read_text().splitlines()
    start = lines.index("# repos:")
    block = "\n".join(line[1:] for line in lines[start:] if line.startswith("#"))
    repos = yaml.safe_load(block)["repos"]
    assert len(repos) == 1
    repo = RepoConfig.model_validate(repos[0])
    assert repo.github is not None and repo.validation is not None
    assert repo.validation.commands and all(c.run for c in repo.validation.commands)
    assert repo.review.checklist is not None


def test_deploy_readme_installs_the_check_worker_and_names_the_doctor_lines() -> None:
    text = DEPLOY.read_text()
    for needle in (
        "check-worker",
        "check-worker-cli",
        "install -m 0755 -o root -g root deploy/check-worker",
        "bubblewrap",
        "visudo -cf",
        "delivery sandbox",
        "git version",
        "sandbox-exec",
        "publish.draft",
        "PR opened",
        "GIT_CONFIG_KEY_4",
        "BEFORE upgrading",
        "macos_network",
        "codex_routine_tool",
        "remote.gitconfig",
        "git 2.38",
        "Upgrading to M4",
        "M4 live checklist",
    ):
        assert needle in text, needle


def test_deploy_readme_names_every_git_name_the_sudoers_keeps() -> None:
    sudoers = (ROOT / "deploy" / "sudoers").read_text()
    line = next(ln for ln in sudoers.splitlines() if "claude-worker env_keep" in ln)
    names = [n for n in line.split('"')[1].split() if n.startswith("GIT_")]
    # M4 final security review (I1): + GIT_CONFIG_KEY_6/VALUE_6 (commitGraph)
    assert len(names) == 24
    assert {"GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE", "GIT_CONFIG_VALUE_6"} <= set(
        names
    )
    text = DEPLOY.read_text()
    for name in names:
        assert f"`{name}`" in text, name
    assert "24 `GIT_*` names" in text or "24 names" in text


def test_upgrading_to_m4_puts_sudoers_before_the_daemon() -> None:
    text = DEPLOY.read_text()
    section = text[text.index("Upgrading to M4") :]
    section = section[: section.index("## Appendix")]
    sudoers = section.index("install -m 0440 deploy/sudoers")
    restart = section.index("systemctl restart switchboard")
    assert sudoers < restart
    assert "**Reinstall `deploy/sudoers` BEFORE upgrading the daemon.**" in section


def test_documented_delivery_doctor_checks_are_ones_doctor_produces() -> None:
    config = SimpleNamespace(
        settings=None, repos=[SimpleNamespace(alias="app", validation=None)]
    )
    names = {c.name for c in doctor.delivery_checks(config, runner=None)}
    assert names == {"git version", "delivery sandbox", "delivery app"}
    text = DEPLOY.read_text() + README.read_text()
    for name in ("git version", "delivery sandbox", "delivery <alias>"):
        assert f"`{name}`" in text, name
    assert doctor.MIN_GIT == (2, 38)


# 031 Task 14: Deliver is retired; the README says what replaced it and what
# of it remains, and names only routes the daemon still serves.
def test_readme_documents_the_m4_delivery() -> None:
    readme = README.read_text()
    section = readme[readme.index("## Deliveries (M4, retired)") :]
    section = section[: section.index("\n## ", 5)]
    for needle in (
        "open_task",
        "create_delivery",
        "amend_delivery",
        "docs/reference/deliver-prompts/",
        "deliver.retired",
        "/api/tasks/<id>/start-delivery",
        "max_correction_cycles",
        "codex_routine_tool",
        "auto_approve_plan",
    ):
        assert needle in section, needle
    prompts = ROOT.parent / "docs" / "reference" / "deliver-prompts"
    assert (prompts / "README.md").is_file()
    # Every API route the section names is one the daemon serves; the plan
    # edit route is gone.
    paths = json.loads((ROOT / "web-ui" / "openapi.json").read_text())["paths"]
    served = {re.sub(r"\{[^}]+\}", "*", p) for p in paths}
    named = re.findall(r"`(?:GET|PUT|POST) (/api/[^`\s]+)`", section)
    assert len(named) >= 5
    for route in named:
        assert re.sub(r"<[^>]+>", "*", route) in served, route
    assert "/api/workflows/*/plan" not in served


def test_the_execution_record_and_index_exist() -> None:
    text = RECORD.read_text()
    for needle in (
        "Method",
        "What shipped",
        "Rulings during execution",
        "Decisions as built",
        "Deviations from the plan",
        "Tests changed deliberately",
        "E2E artifacts",
        "Production bugs the E2E caught",
        "Live results",
        "Open items and unverified",
        "Open items for M4L, M4b and M5",
        "Final review and fix wave",
        "b559a67",
    ):
        assert needle in text, needle
    artifacts = ROOT / "tests" / "e2e" / "artifacts"
    for artifact in sorted(artifacts.glob("m4_*.e2e.json")):
        assert artifact.name in text, artifact.name
    index = (DOCS / "plans" / "README.md").read_text()
    assert RECORD.name in index
    assert "execution record to follow" not in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M4)" in roadmap
