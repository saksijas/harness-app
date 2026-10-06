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
    # M4R final: the controller filled the final review in (was: a
    # PLACEHOLDER was still expected); none may remain.
    assert "PLACEHOLDER" not in text
    assert "### Final counts" in text and "Full suite at `cf35f57`" in text
    assert "Post-implementation cleanup proposal" in text
    assert "migration 9" in text


def test_followup_006_is_shipped_and_001_notes_its_stall_half():
    followups = DOCS / "followups"
    f6 = (followups / "006-stall-recovery-m4r.md").read_text()
    assert f6.splitlines()[2].startswith("**Status:** shipped (M4R")
    assert "stall half" in (followups / "001-work-report.md").read_text()
    index = (followups / "README.md").read_text()
    assert "shipped (M4R" in index and "planned (M4R)" not in index


# M4R final fix P: docs that said what the code does not do. Ways it can fail,
# written down before the edits:
# 1. The rollback is described as safe without a backup ("the old package
#    ignores migration 9's tables"): an older build raises SchemaTooNew on a
#    schema-9 database (test_migration_9 pins it), so the upgrade has no step
#    0 backup and the rollback no restore.
# 2. The execution record's cleanup proposal lists `labelled` as UNUSED (it
#    serves five call sites in render.py); only `action_label` is.
# 3. The README says Continue on another account is a step question's button
#    (it is a manual run's; a step's Continue runs on the free account).
# 4. The hook docs do not say a hook fix needs a daemon restart (an open task
#    keeps its repo's old hooks), event hooks included.
# 5. Doctor's M4R lines are "eight" (two are conditional), and the
#    `/etc/switchboard/hooks` directory the README's example reads from has no
#    install line.
# 6. The open items the reviewers named are not in the execution record.
def _section(text: str, heading: str) -> str:
    """From `heading` to the next heading of the same or a higher level."""
    start = text.index(heading)
    marks = [text.find(m, start + len(heading)) for m in ("\n## ", "\n### ")]
    ends = [m for m in marks if m != -1]
    return text[start : min(ends) if ends else len(text)]


def test_the_m4r_upgrade_backs_up_the_database_first_and_rollback_needs_it():
    text = (ROOT / "deploy" / "README.md").read_text()
    section = _section(text, "### Upgrading to M4R")
    assert "0. **Back up the database before the restart**" in section
    assert "switchboard.db.pre-m4r" in section
    assert "s.backup(d)" in section  # SQLite's online backup, as M4S's step 0
    assert section.index("0. **Back up") < section.index("1. Get the code")
    assert "SchemaTooNew" in section
    assert "needs the step-0 backup" in section
    assert "ignores migration 9" not in section


def test_the_spec_upgrade_section_no_longer_claims_a_safe_rollback():
    spec = (
        DOCS / "specs" / "2026-10-05-switchboard-m4r-stall-recovery-design.md"
    ).read_text()
    section = spec[spec.index("## 14. Upgrade (server)") : spec.index("## 15.")]
    assert "ignores migration 9" not in section
    assert "SchemaTooNew" in section and "pre-m4r" in section


def test_the_cleanup_proposal_names_only_action_label_as_unused():
    text = RECORD.read_text()
    for line in text.splitlines():
        if "UNUSED" in line and "labelled" in line:
            raise AssertionError(line)
    proposal = text[text.index("## Post-implementation cleanup proposal") :]
    assert "`action_label`" in proposal
    assert "labelled" not in proposal.split("**Fences:**")[0]
    assert "`labelled` is live" in text  # the open item says why


def test_the_execution_record_lists_the_final_review_open_items():
    text = RECORD.read_text()
    items = text[text.index("## Open items and accepted risks") :]
    items = items[: items.index("## Wave review")]
    for needle in (
        "Scrap has no confirmation step",
        "Reset times are shown in UTC only",
        "(plan, N changed files)",
        "A manual run is capped again after Take over",
    ):
        assert needle in items, needle
    # fixed in fix group P: no longer listed as open
    assert "stopped making progress" not in items
    assert "still counts" not in items


def test_the_readme_says_where_continue_on_another_account_appears():
    text = (ROOT / "README.md").read_text()
    stalls = " ".join(
        text[text.index("**Second stall.**") : text.index("**Where to look.**")].split()
    )
    assert "manual run" in stalls
    sentence = stalls[stalls.index("For a `usage_limit`") :]
    # a delivery's Continue runs on the free account; only a manual run's
    # question has the extra button
    assert "a manual run's question adds **Continue on another account**" in sentence
    assert "Continue becomes **Continue on another account**" not in sentence
    assert "logged out" in stalls and "switchboard account login" in stalls


def test_the_readme_hook_docs_say_a_fix_needs_a_daemon_restart():
    text = (ROOT / "README.md").read_text()
    start = text.index("**Hooks.** Operator config only")
    hooks = " ".join(text[start : text.index("## Telegram")].split())
    assert "To fix it: edit repos.yaml, restart the daemon, then Retry." in hooks
    keeps = "an open task keeps its repo's hooks until the daemon restarts"
    assert keeps in hooks.lower()
    assert "event hook" in hooks and "edits also need a restart" in hooks


def test_the_deploy_readme_hook_and_doctor_details():
    text = (ROOT / "deploy" / "README.md").read_text()
    section = _section(text, "### Upgrading to M4R")
    assert "Up to eight new lines" in section
    assert "Eight new lines" not in section
    hook = text[text.index("**Writing an event hook.**") :]
    hook = hook[: hook.index("A workspace hook is different")]
    assert "install -d -o root -g root -m 0755 /etc/switchboard/hooks" in hook
    assert "restart the daemon" in hook and "event hook" in hook
