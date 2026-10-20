"""v1.1.0 (PRs #30 to #62): the docs say what the code on main does (schema,
hooks, live checklists, versions, CLI). Each check reads the code or the deploy
guide, so it fails again the next time the docs drift."""

import contextlib
import json
import re
import tomllib
from pathlib import Path

from switchboard import config
from switchboard.core import migrations

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
DOCS = REPO / "docs" / "superpowers"
DEPLOY = ROOT / "deploy" / "README.md"
ROADMAP = DOCS / "specs" / "2026-10-01-switchboard-roadmap.md"
LATEST = migrations.LATEST_VERSION
V1_0_SCHEMA = 10  # what a v1.0.0 build knows (its SchemaTooNew text)
# attachments (deliberate): the schema the v1.1.0 changelog section and upgrade
# note name. They are history; LATEST moved on with migration 21 (attachments).
V1_1_SCHEMA = 20
# Every PR merged to main since v1.0.0 (#29). #52 never reached main.
V1_1_PRS = [n for n in range(30, 63) if n != 52]
DASH = "\u2013"  # HOW-IT-WORKS writes the ranges with an en dash


def _section(text: str, heading: str) -> str:
    """From `heading` to the next heading of the same or a higher level."""
    level = heading.split(" ", 1)[0]
    start = text.index(heading)
    rest = text[start + len(heading) :]
    stops = [m.start() for m in re.finditer(rf"^#{{1,{len(level)}}} ", rest, re.M)]
    return heading + (rest[: stops[0]] if stops else rest)


def test_how_it_works_states_the_latest_schema():
    text = (REPO / "HOW-IT-WORKS.md").read_text()
    row = next(x for x in text.splitlines() if "additive migrations" in x)
    assert f"now version {LATEST}" in row, row
    assert "permission grants" in row, row
    for path in (REPO / "README.md", REPO / "HOW-IT-WORKS.md", ROOT / "README.md"):
        assert f"now version {LATEST - 1}" not in path.read_text(), path


def test_deploy_guide_has_the_v1_1_upgrade_note():
    text = DEPLOY.read_text()
    assert text.index("### Upgrading to M5") < text.index("### Upgrading to v1.1")
    section = " ".join(_section(text, "### Upgrading to v1.1").split())
    for needle in (
        f"migrations 11 to {V1_1_SCHEMA}",
        "permission_grants",
        "sudoers",
        "sb-netns-exec",
        "isolation",
        "yolo",
        "corepack enable",
        "switchboard backup",
        "orchestrator account",
        "WARN yolo <alias>",
        "WARN grant <id>",
        f"schema version {V1_1_SCHEMA}; this build knows up to {V1_0_SCHEMA}",
        "Rollback",
    ):
        assert needle in section, needle
    # The build line lives under "Updating" only (test_deploy counts it).
    assert "pnpm install" not in section
    checklist = _section(text, "## 11. Verification checklist")
    item = re.search(r"^22\. .*?(?=^\S|\Z)", checklist, re.M | re.S)
    assert item, "no item 22 in step 11"
    assert "yolo" in item.group(0) and "grants list" in item.group(0)


def test_root_readme_links_the_v1_1_upgrade():
    text = (REPO / "README.md").read_text()
    assert "switchboard/deploy/README.md#upgrading-to-v11" in text


def test_how_it_works_lists_every_hook():
    text = (REPO / "HOW-IT-WORKS.md").read_text()
    for name in (*config.HOOK_PHASES, *config.HOOK_EVENTS):
        assert f"`{name}`" in text, name
    events = next(x for x in text.splitlines() if "**Event hooks:**" in x)
    assert "capped" not in events, events


def _checklist_count(text: str, heading: str) -> int:
    items = re.findall(r"^- \(L(\d+)\)", _section(text, heading), re.M)
    assert items, heading
    numbers = sorted({int(n) for n in items})
    assert numbers == list(range(1, len(numbers) + 1)), (heading, numbers)
    return len(numbers)


def test_live_checklist_ranges_match_the_deploy_guide():
    guide = DEPLOY.read_text()
    m4s = _checklist_count(guide, "### M4S live checklist")
    m4r = _checklist_count(guide, "### M4R live checklist")

    def quotes(text: str, n: int) -> bool:
        return f"L1-L{n}" in text or f"L1{DASH}L{n}" in text

    readme = (ROOT / "README.md").read_text()
    roadmap = ROADMAP.read_text()
    how = (REPO / "HOW-IT-WORKS.md").read_text()
    assert quotes(readme, m4s)
    assert quotes(roadmap, m4s) and quotes(roadmap, m4r)
    assert quotes(how, m4s) and quotes(how, m4r)
    docs = {"switchboard/README.md": readme, "roadmap": roadmap, "HOW-IT-WORKS.md": how}
    for name, text in docs.items():
        for n in (24, 12):  # the stale M4S and M4R ranges
            assert not quotes(text, n), (name, n)


def test_versions_agree():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    package = json.loads((ROOT / "web-ui" / "package.json").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = next(p for p in lock["package"] if p["name"] == "switchboard")
    changelog = (REPO / "CHANGELOG.md").read_text()
    first = re.search(r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$", changelog, re.M)
    assert first, "no dated release heading in CHANGELOG.md"
    version = pyproject["project"]["version"]
    assert version == package["version"] == locked["version"] == first.group(1)
    # Schema 11 (yolo mode, #35) first ships in 1.1.0.
    assert tuple(map(int, version.split("."))) >= (1, 1, 0), version
    assert re.search(rf"^\[{re.escape(version)}\]: https://", changelog, re.M)
    assert (DOCS / "releases" / f"v{version}.md").exists()


def test_changelog_covers_every_pr_since_1_0_0():
    changelog = (REPO / "CHANGELOG.md").read_text()
    section = changelog[changelog.index("## [1.1.0]") : changelog.index("## [1.0.0]")]
    for n in V1_1_PRS:
        assert re.search(rf"pull/{n}\b", section), n
    assert "upgrading-to-v11" in section
    assert f"schema {V1_1_SCHEMA}" in section


def test_no_npm_build_commands_in_docs():
    npm = re.compile(r"(?<![p\w])npm\s+(run|ci)\b")
    for path in (REPO / "README.md", REPO / "HOW-IT-WORKS.md", ROOT / "README.md",
                 DEPLOY):  # fmt: skip
        hit = npm.search(path.read_text())
        assert hit is None, (path, hit and hit.group(0))
    assert "pnpm run e2e:m4l" in " ".join((ROOT / "README.md").read_text().split())


def _top_level_commands(capsys) -> list[str]:
    from switchboard import cli

    with contextlib.suppress(SystemExit):
        cli.main(["--help"])
    usage = capsys.readouterr().out
    names = re.search(r"\{([a-z,-]+)\}", usage)
    assert names, usage
    return names.group(1).split(",")


def test_cli_reference_lists_every_command(capsys):
    cli = _section((ROOT / "README.md").read_text(), "## Command line")
    for name in _top_level_commands(capsys):
        assert f"switchboard {name}" in cli, name
    for sub in ("list", "add", "revoke"):
        assert f"switchboard grants {sub}" in cli, sub
    for flag in ("--repo", "--roles", "--kinds", "--minutes", "--reason"):
        assert flag in cli, flag


def test_plans_index_names_migration_11():
    text = (DOCS / "plans" / "README.md").read_text()
    assert "yolo mode 11" in text
    sentence = re.search(r"Migrations: [^;]*;", text)
    assert sentence and re.search(rf"\b{LATEST}\b", sentence.group(0)), sentence
    assert "followups/README.md" in text
    followups = (DOCS / "plans" / "followups" / "README.md").read_text()
    assert "go into the chat UI PR" not in followups
    assert "2026-10-07-switchboard-dashboard-chat-ui-design.md" in followups
    panel = next(x for x in followups.splitlines() if "agents panel" in x)
    assert "#44" in panel, panel
