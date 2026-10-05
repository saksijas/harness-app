"""The M4b docs say what an operator must do, with the names the code uses.

Failure modes: an operator pastes the PRs top first and believes the review
reorders them; expects Switchboard to comment on or approve the PRs; trusts a
review after a push without looking at freshness; reruns an un-restacked
stack and does not know the fix; expects `stack-review add` to start a
review or to contact GitHub; upgrades a host looking for sudoers or env
changes that do not exist; trusts the `gh pr view` shapes before the live
checklist ran. A documented setting, CLI flag or API route that drifted from
the code is a failure too, and so is a commented `stack_review:` example that
would not load (or would change a default) if uncommented.
"""

import argparse
import json
import re
from pathlib import Path

import yaml

from switchboard import stack_cli
from switchboard.config import StackReviewSettings

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
DEPLOY = ROOT / "deploy" / "README.md"
README = ROOT / "README.md"
EXAMPLE = ROOT / "config.example"
RECORD = DOCS / "plans" / "2026-10-04-switchboard-m4b-stack-review-execution.md"


def _section(text: str, heading: str, end: str = "\n## ") -> str:
    """From `heading` to the next `end`, whitespace collapsed (needles may
    wrap across lines)."""
    part = text[text.index(heading) :]
    return " ".join(part[: part.index(end, len(heading))].split())


def test_config_example_documents_every_stack_review_key() -> None:
    text = (EXAMPLE / "switchboard.yaml").read_text()
    assert "# stack_review:" in text
    for key in StackReviewSettings.model_fields:
        assert f"#   {key}:" in text, key


def test_the_commented_stack_review_block_loads_with_the_defaults() -> None:
    """Uncommenting the example's `stack_review:` block gives
    StackReviewSettings' own defaults, one comment line or more per key."""
    lines = (EXAMPLE / "switchboard.yaml").read_text().splitlines()
    start = lines.index("# stack_review:")
    block = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        block.append(line[1:])
    parsed = yaml.safe_load("\n".join(block))["stack_review"]
    assert StackReviewSettings.model_validate(parsed) == StackReviewSettings()
    assert set(parsed) == set(StackReviewSettings.model_fields)
    for i, line in enumerate(block[1:], start=1):
        if re.match(r"^   [a-z_]+:", line):
            assert block[i - 1].startswith("   # "), f"no comment above {line!r}"


def test_readme_documents_stack_reviews() -> None:
    readme = README.read_text()
    section = _section(readme, "## Stack review (M4b)")
    for needle in (
        "Stack reviews",
        "read-only on GitHub",
        "bottom first",
        "Review stack",
        "review this stack",
        "create_stack_review",
        "rerun_stack_review",
        "switchboard stack-review add",
        "switchboard stack-review list",
        "switchboard stack-review export",
        "draft",
        "Stack Reviewer",
        "refs/switchboard/stack/",
        "wrong_order",
        "not_restacked",
        "fork_below_top",
        "git rebase --update-refs",
        "Allow these changes",
        "Check now",
        "stale",
        "could not check",
        "Rerun",
        "History",
        "Export",
        "60 000",
        "Stack review ready",
        "max_prs",
        "freshness_cache_seconds",
        "check_min_seconds",
        "pr view",
    ):
        assert needle in section, needle
    assert "stack-review-m4b" in readme[: readme.index("## How it works")]
    assert "create_stack_review" in readme[: readme.index("## Runtimes")]


def test_every_stack_review_route_is_documented_and_served() -> None:
    section = _section(README.read_text(), "## Stack review (M4b)")
    paths = json.loads((ROOT / "web-ui" / "openapi.json").read_text())["paths"]
    served = {re.sub(r"\{[^}]+\}", "*", p) for p in paths}
    named = {
        re.sub(r"<[^>]+>", "*", route)
        for route in re.findall(r"`(?:GET|POST) (/api/[^`\s?]+)", section)
    }
    stack_named = {r for r in named if r.startswith("/api/stack-reviews")}
    stack_served = {p for p in served if p.startswith("/api/stack-reviews")}
    assert len(stack_served) >= 5
    assert stack_named == stack_served, (stack_named, stack_served)
    assert named <= served, named - served


def test_the_cli_flags_the_readme_names_exist() -> None:
    parser = argparse.ArgumentParser()
    stack_cli.add_parsers(parser.add_subparsers(dest="command"))
    group = parser._subparsers._group_actions[0].choices["stack-review"]
    commands = group._subparsers._group_actions[0].choices
    assert set(commands) == {"add", "list", "export"}
    readme = README.read_text()
    section = _section(readme, "## Stack review (M4b)")
    command_line = _section(readme, "## Command line")
    for name, sub in commands.items():
        flags = {o for a in sub._actions for o in a.option_strings} - {"-h", "--help"}
        flags.discard("--config")
        for flag in flags:
            assert flag in section, (name, flag)
            assert flag in command_line, (name, flag)
        assert f"switchboard stack-review {name}" in command_line, name


def test_deploy_readme_has_item_18_the_live_checklist_and_upgrade_steps() -> None:
    text = DEPLOY.read_text()
    assert text.count("18. Stack review (M4b)") == 1
    item = text[text.index("18. Stack review (M4b)") :]
    item = " ".join(item[: item.index("\n### ")].split())
    for needle in ("for-each-ref", "refs/switchboard/stack/", "not_restacked",
                   "stale: #b changed", "M4b live checklist"):  # fmt: skip
        assert needle in item, needle
    live = _section(text, "### M4b live checklist")
    for needle in ("- (a)", "- (b)", "- (c)", "- (d)", "- (e)", "- (f)",
                   "gh pr view", "refs/pull/<n>/head", "for-each-ref", "sbcodex",
                   "stack_verdict", "Telegram"):  # fmt: skip
        assert needle in live, needle
    from switchboard.workflow.stack.github_read import PR_FIELDS

    assert f"--json={PR_FIELDS}" in live
    assert text.count("### Upgrading to M4b") == 1
    upgrade = _section(text, "### Upgrading to M4b")
    for needle in ("sudoers", "env", "migration 6", "stack_review:", "18",
                   "M4b live checklist"):  # fmt: skip
        assert needle in upgrade, needle


def test_the_execution_record_index_and_roadmap() -> None:
    text = RECORD.read_text()
    for needle in (
        "## Method",
        "## What shipped",
        "## Rulings",
        "## Decisions as built and deviations",
        "## Tests changed on purpose",
        "## E2E artifacts",
        "## Production bugs the E2E caught",
        "## Live checklist",
        "## Open items",
        "## Final review and fix round",
        # controller filled the final review (deliberate change: it was a
        # PLACEHOLDER until then; now none may remain)
        "Final counts at",
        "no separate review; final review",
        "headRefOid",
        "## Final fix round",  # M4b final fix 17: the open items are fixed
        "**Fixed**",
    ):
        assert needle in text, needle
    assert "PLACEHOLDER" not in text
    for ruling in ("S1", "S2", "S3", "S4", "S5", "S6", "S7"):
        assert f"**{ruling}," in text, ruling
    for sha in ("630452e", "a510d87", "ca7b881", "abbfecd", "22b3843"):
        assert sha in text, sha
    artifacts = ROOT / "tests" / "e2e" / "artifacts"
    for artifact in sorted(artifacts.glob("m4b_*.e2e.json")):
        assert artifact.name in text, artifact.name
    index = (DOCS / "plans" / "README.md").read_text()
    assert RECORD.name in index
    assert "execution record is written by" not in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M4b)" in roadmap
    assert RECORD.name in roadmap
