from pathlib import Path

import yaml

from switchboard.config import (
    HOOK_PHASES,
    BudgetSettings,
    HeartbeatSettings,
    HooksSettings,
    RepoConfig,
    WorkspaceHook,
)

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
RECORD = DOCS / "plans" / "2026-10-05-switchboard-m4r-stall-recovery-execution.md"


def test_config_examples_document_m4r():
    s = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in list(HeartbeatSettings.model_fields) + list(BudgetSettings.model_fields):
        assert key in s, key
    assert "hooks:" in s and "events:" in s
    r = (ROOT / "config.example" / "repos.yaml").read_text()
    assert "hooks:" in r and "after_create" in r and "after_run" in r


def test_readme_states_the_hook_policy():
    text = (ROOT / "README.md").read_text()
    for needle in (
        "fatal",
        "non-fatal",
        "after_create",
        "before_publish",
        "agents cannot register hooks",
        "Continue",
        "Take over",
        "Scrap",
        "Extend",
    ):
        assert needle in text, needle


def test_deploy_readme_covers_the_upgrade():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in (
        "check-worker",
        "hook mode",
        "migration 9",
        "hidepid",
        "event hook",
        "stdin",
    ):
        assert needle in text, needle


# M4R Task 17: guards on what the three above do not pin.
def _uncomment(lines: list[str], starts: tuple[str, ...]) -> str:
    """The commented blocks that open with one of `starts`, uncommented."""
    out: list[str] = []
    keep = False
    for line in lines:
        if line.startswith(starts):
            keep = True
        elif keep and not line.startswith("#  "):
            keep = False
        if keep:
            out.append(line[2:])
    return "\n".join(out)


def test_the_commented_examples_load_with_the_documented_defaults():
    text = (ROOT / "config.example" / "switchboard.yaml").read_text()
    section = text[text.index("# --- Stalls, caps and hooks (M4R)") :].splitlines()
    data = yaml.safe_load(
        _uncomment(section, ("# heartbeat:", "# budget:", "# hooks:"))
    )
    # What the example says is what the code defaults to, so a copy is a no-op.
    assert HeartbeatSettings.model_validate(data["heartbeat"]) == HeartbeatSettings()
    assert BudgetSettings.model_validate(data["budget"]) == BudgetSettings()
    events = HooksSettings.model_validate(data["hooks"]).events
    assert events and all(e.command.is_absolute() for e in events)

    repos = (ROOT / "config.example" / "repos.yaml").read_text().splitlines()
    entry = yaml.safe_load("repos:\n" + _uncomment(repos, ("#   - alias:",)))
    hooks = RepoConfig.model_validate(entry["repos"][0]).hooks
    assert {h.phase for h in hooks} == {"after_create", "after_run"}
    assert all(isinstance(h, WorkspaceHook) for h in hooks)
    fatal = {h.phase: h.is_fatal for h in hooks}
    assert fatal == {"after_create": True, "after_run": False}


def test_the_readme_names_every_workspace_hook_phase():
    text = (ROOT / "README.md").read_text()
    for phase in HOOK_PHASES:
        assert f"`{phase}`" in text, phase


def test_the_deploy_readme_lists_every_live_item():
    text = (ROOT / "deploy" / "README.md").read_text()
    for item in range(1, 13):
        assert f"(L{item})" in text, item
    live = (ROOT / "tests" / "live" / "test_m4r_live.py").read_text()
    for item in range(1, 13):
        assert f"L{item}" in live, item


def test_the_execution_record_states_what_is_pending():
    text = RECORD.read_text()
    assert "pending the operator" in text
    for item in range(1, 13):
        assert f"L{item}" in text, item
    assert "PLACEHOLDER" in text
    assert "Post-implementation cleanup proposal" in text
    assert "migration 9" in text


def test_followup_006_is_shipped_and_001_notes_its_stall_half():
    followups = DOCS / "followups"
    f6 = (followups / "006-stall-recovery-m4r.md").read_text()
    assert f6.splitlines()[2].startswith("**Status:** shipped (M4R")
    assert "stall half" in (followups / "001-work-report.md").read_text()
    index = (followups / "README.md").read_text()
    assert "shipped (M4R" in index and "planned (M4R)" not in index
