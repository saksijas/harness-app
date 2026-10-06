from pathlib import Path

from switchboard.config import DeliverySettings
from switchboard.workflow.graph import deps

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
RECORD = DOCS / "plans" / "2026-10-04-switchboard-m5-langgraph-execution.md"


def test_config_example_documents_the_executor_keys():
    text = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in ("executor:", "graph_saves:"):
        assert key in text, key
    assert {"executor", "graph_saves"} <= set(DeliverySettings.model_fields)


def test_deploy_readme_covers_backup_offline_install_and_doctor():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in (
        "switchboard backup",
        "sudo -u switchboard",
        "graph-saves.sqlite",
        "move it aside",
        "--find-links wheelhouse",
        "uv export --frozen",
        "langgraph tracing",
        "graph saves",
        "graph threads",
        "LANGSMITH_API_KEY",
        "switchboard workflow executor",
        *deps.PINS.values(),
    ):
        assert needle in text, needle


def test_readme_names_the_default_and_the_repair():
    text = (ROOT / "README.md").read_text()
    for needle in (
        "delivery.executor",
        "python",
        "langgraph",
        "acceptance",
        "switchboard workflow executor",
        "graph saves",
    ):
        assert needle in text, needle


def test_m5_docs_never_call_graph_saves_checkpoints():
    for path in (ROOT / "README.md", ROOT / "deploy" / "README.md"):
        text = path.read_text()
        assert "graph-checkpoints" not in text and "graph checkpoints" not in text, path


# M5 Task 17: guards on what the four above do not pin.
def test_the_commented_executor_example_is_the_default():
    lines = (ROOT / "config.example" / "switchboard.yaml").read_text().splitlines()
    line = next(x for x in lines if x.lstrip("# ").startswith("executor:"))
    value = line.split(":", 1)[1].strip()
    assert DeliverySettings(executor=value) == DeliverySettings()


def test_the_deploy_readme_documents_the_restore_order_and_the_allowlist():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in (
        "any pair is restorable",
        "graph saves first",
        "publication/",
        "repos.yaml",
        "manifest.json",
        "Upgrading to M5",
        "### Restoring from a backup (M5)",
        "M5 live checklist",
        # product review: the restore warning, the on/off recipe, the gap
        "mixed restore",
        "stale `-wal`",
        "graph-saves.sqlite-wal",
        "set `delivery.executor: python`",
        "known gap",
    ):
        assert needle in text, needle


def test_the_docs_say_a_failed_acceptance_falls_back_to_python_quietly():
    for path in (ROOT / "README.md", ROOT / "deploy" / "README.md"):
        text = path.read_text()
        assert "known gap" in text.lower(), path
        assert "Telegram" in text and "chip" in text, path


def test_the_root_readme_no_longer_lists_m5_as_next():
    text = (ROOT.parent / "README.md").read_text()
    assert "- **M5:** run the same workflows on LangGraph" not in text
    assert "M5 LangGraph executor" in text
    assert "switchboard-m5-langgraph-execution.md" in text


def test_the_roadmap_the_plans_index_and_the_record_agree():
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "#### As built (M5)" in roadmap
    index = (DOCS / "plans" / "README.md").read_text()
    assert RECORD.name in index
    record = RECORD.read_text()
    # T21 fills the reviews and the ledger actuals; the live checklist waits for
    # the operator. None of them may be invented here.
    for needle in (
        "## Engine wave review",
        "## Final review",
        "### Final counts",
        "424a92f",
        "pending the operator",
    ):
        assert needle in record, needle
