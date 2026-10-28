"""The M4L docs say what an operator must do, with the names the code uses.

Failure modes: an operator puts the Linear key in LINEAR_API_KEY in the env
file (workers have it scrubbed, but the daemon never reads it and doctor
FAILs); runs `linear login` as root on a server, or passes the key on the
command line; never creates the 0700 Linear dir; sets `linear_config_dir`
and expects it to apply without a restart; never maps a repo with
`linear_team`, so every labelled issue is unroutable; believes a teammate's
label starts planning, or that Switchboard writes to Linear at pickup or per
review round; rotates the key without revoking the old one; trusts the
GraphQL shapes before the live checklist ran. A documented setting, doctor
line or API route that drifted from the code is a failure too, and so is a
commented repos.yaml example that would not load if uncommented.
"""

import json
import re
from pathlib import Path

import yaml

from switchboard.config import LinearSettings, RepoConfig

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
DEPLOY = ROOT / "deploy" / "README.md"
README = ROOT / "README.md"
EXAMPLE = ROOT / "config.example"
RECORD = DOCS / "plans" / "2026-10-04-switchboard-m4l-linear-intake-execution.md"


def test_config_example_documents_every_linear_key() -> None:
    text = (EXAMPLE / "switchboard.yaml").read_text()
    assert "# linear_config_dir: /srv/switchboard/linear" in text
    assert "# linear:" in text
    for key in LinearSettings.model_fields:
        assert f"#   {key}:" in text, key


def test_the_commented_linear_block_loads_with_the_defaults() -> None:
    """Uncommenting the example's `linear:` block gives LinearSettings'
    own defaults: the example never documents a value the code does not use."""
    lines = (EXAMPLE / "switchboard.yaml").read_text().splitlines()
    start = lines.index("# linear:")
    block = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        block.append(line[1:])
    parsed = yaml.safe_load("\n".join(block))["linear"]
    assert LinearSettings.model_validate(parsed) == LinearSettings()
    assert set(parsed) == set(LinearSettings.model_fields)


def test_repos_example_maps_a_team() -> None:
    text = (EXAMPLE / "repos.yaml").read_text()
    assert "linear_team:" in text and "linear_project:" in text
    assert {"linear_team", "linear_project"} <= set(RepoConfig.model_fields)
    lines = text.splitlines()
    start = lines.index("# repos:")
    block = "\n".join(line[1:] for line in lines[start:] if line.startswith("#"))
    [repo] = yaml.safe_load(block)["repos"]
    repo = RepoConfig.model_validate(repo)
    assert repo.linear_team == "ENG" and repo.linear_project


def test_deploy_readme_covers_the_linear_key_like_gh() -> None:
    text = DEPLOY.read_text()
    for needle in (
        "/srv/switchboard/linear",
        "linear login",
        "--key-stdin",
        "0700",
        "linear mapping",
        "linear config isolation",
        "revoke",
        "## 6c. Linear (M4L, optional)",
        "install -d -m 0700 -o switchboard -g switchboard /srv/switchboard/linear",
        "sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard "
        "linear login --config /etc/switchboard",
        "api_key.replaced-",
        "linear logout --yes",
        "Comments are authored by the key's user",
        "three mutations",
        "A laptop Codex worker can read the Linear dir",
        "restart the\ndaemon once",
        "linear_team: ENG",
    ):
        assert needle in text, needle


def test_deploy_readme_has_the_m4l_live_checklist_and_upgrade_steps() -> None:
    text = DEPLOY.read_text()
    live = text[text.index("### M4L live checklist") :]
    live = live[: live.index("\n## ")]
    for item in ("- (a)", "Sort direction", "- (b)", "(b1)", "(b2)", "- (c)", "(c1)",
                 "- (d)", "- (e)", "- (f)", "- (g)"):  # fmt: skip
        assert item in live, item
    upgrade = text[text.index("### Upgrading to M4L") :]
    upgrade = upgrade[: upgrade.index("\n## ")]
    for needle in ("check-worker", "/srv/switchboard/linear", "migration 5",
                   "linear_team", "17", "M4L live checklist"):  # fmt: skip
        assert needle in upgrade, needle
    # Item 17 is extended in place, not duplicated.
    assert text.count("17. Linear (M4L)") == 1
    assert text.count("### Upgrading to M4L") == 1


def test_readme_documents_linear_intake() -> None:
    readme = README.read_text()
    section = readme[readme.index("## Linear intake (M4L)") :]
    section = section[: section.index("\n## ", 5)]
    for needle in (
        "switchboard linear login",
        "switchboard linear status",
        "switchboard linear logout --yes",
        "--key-stdin",
        "assigned to the key's user",
        "`switchboard`",
        "require_own_label",
        "max_open",
        "Start",
        "open_task",  # 031 Task 14: deliver_linear_issue went with Deliver
        "brief_linear_issue_untrusted",
        "Linear issue ENG-123",
        "plan approved",
        "PR opened",
        "stopped",
        "started_state",
        "review_state",
        "write_back",
        "Retry",
        "brief source linear ENG-123",
        "Linear rejected the API key",
    ):
        assert needle in section, needle
    # Every API route the section names is one the daemon serves.
    paths = json.loads((ROOT / "web-ui" / "openapi.json").read_text())["paths"]
    served = {re.sub(r"\{[^}]+\}", "*", p) for p in paths}
    named = re.findall(r"`(?:GET|PUT|POST) (/api/[^`\s]+)`", section)
    assert len(named) >= 6
    for route in named:
        assert re.sub(r"<[^>]+>", "*", route) in served, route
    # ...and every Linear route the daemon serves is named there.
    linear_routes = {p for p in served if p.startswith("/api/linear")}
    assert linear_routes <= {re.sub(r"<[^>]+>", "*", r) for r in named}
    assert "deliver_linear_issue" in readme[: readme.index("## Runtimes")]


def test_the_execution_record_index_and_roadmap() -> None:
    text = RECORD.read_text()
    for needle in (
        "## Method",
        "## What shipped",
        "## Rulings during execution",
        "D1",
        "D5",
        "Wave-1 security review",
        "Controller rulings to Tasks 7 and 8",
        "## Decisions as built",
        "## Deviations from the plan",
        "## Tests changed deliberately",
        "## E2E artifacts",
        "## Production bugs the E2E caught",
        "## Live checklist",
        "## Open items",
        "## Final review and fix round",
        "## Post-implementation cleanup proposal",
    ):
        assert needle in text, needle
    for finding in ("I1", "I2", "I3", "I4", "I5", "I6", "7a"):
        assert f"**{finding}," in text, finding
    for sha in ("fd6e487", "b215f0c", "630452e"):
        assert sha in text, sha
    artifacts = ROOT / "tests" / "e2e" / "artifacts"
    for artifact in sorted(artifacts.glob("m4l_*.e2e.json")):
        assert artifact.name in text, artifact.name
    index = (DOCS / "plans" / "README.md").read_text()
    assert RECORD.name in index
    assert "written by the plan's Task 16" not in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M4L)" in roadmap
    assert RECORD.name in roadmap
