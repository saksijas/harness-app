"""Pair Task 1: the `pair` settings, the server refusal and the 20 KB cap.

Failure modes: a server enabling pair starts anyway (its worker holds the
daemon's tokens), a laptop default turns pair off, a peer message over 20 KB
is stored.
"""

import json
import os

import pytest
import yaml

from switchboard.config import load_config, pair_enabled
from switchboard.workflow.pair import records as pair_records
from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.test_m4s_egress import write_server_config
from tests.workflow_fixtures import core_db, make_task  # noqa: F401


def _server(tmp_path, **pair):
    cfg = write_server_config(tmp_path)
    if pair:
        path = cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data["pair"] = pair
        path.write_text(yaml.safe_dump(data))
    return cfg


def _laptop(tmp_path, **pair):
    cfg = tmp_path / "laptop"
    cfg.mkdir(parents=True)
    data = {
        "db_path": str(tmp_path / "state" / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
    }
    if pair:
        data["pair"] = pair
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(data))
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": []}))
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": []}))
    return cfg


def test_pair_enabled_defaults_and_server_refusal(tmp_path):
    laptop = load_config(_laptop(tmp_path))
    server = load_config(_server(tmp_path / "s"))
    assert pair_enabled(laptop.settings) is True
    assert pair_enabled(server.settings) is False
    assert laptop.settings.pair.max_rounds == 5
    assert laptop.settings.pair.default_for_intake is True
    code, out, _ = run_cli(
        "doctor", "--config", str(_server(tmp_path / "bad", enabled=True))
    )
    assert code != 0  # doctor prints a refused config as its FAIL line
    refusal = "pair.enabled: true is refused in server mode"
    assert refusal in out
    with pytest.raises(Exception, match="max_rounds"):
        load_config(_laptop(tmp_path / "cap", max_rounds=21))
    art = {
        "laptop_enabled": pair_enabled(laptop.settings),
        "server_enabled": pair_enabled(server.settings),
        "max_rounds": laptop.settings.pair.max_rounds,
        "default_for_intake": laptop.settings.pair.default_for_intake,
        "server_refusal": refusal in out,
    }
    path = ARTIFACTS / "pair_config.e2e.json"
    rendered = json.dumps(art, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.exists() and path.read_text() == rendered


def test_append_message_refuses_over_20kb(core_db):  # noqa: F811
    core, _ = core_db
    wf = _workflow(core)
    with pytest.raises(ValueError, match="20 KB"), core.tx():
        pair_records.append_message_tx(
            core, wf, sender="author", recipient="reviewer", kind="message",
            text="x" * (20 * 1024 + 1),
        )  # fmt: skip
    with core.tx():
        m = pair_records.append_message_tx(
            core, wf, sender="author", recipient="reviewer", kind="message",
            text="x" * (20 * 1024),
        )  # fmt: skip
    assert m.seq == 1


def _workflow(core):
    from switchboard.workflow import transitions

    task_id = make_task(core)
    with core.tx():
        wf = transitions.create_workflow_tx(
            core, task_id=task_id, personas={}, cycle_cap=5, branch="sb/t",
            base_ref="main", repo_slug="octo/app",
        )  # fmt: skip
        pair_records.create_state_tx(core, wf, round_cap=5)
    return wf


def test_state_and_message_roundtrip(core_db):  # noqa: F811
    core, _ = core_db
    wf = _workflow(core)
    st = pair_records.get_state(core, wf)
    assert (st.phase, st.round, st.round_cap, st.awaiting) == ("plan", 0, 5, "author")
    assert st.nudges == {} and st.statements == {}
    with core.tx():
        st = pair_records.update_state_tx(
            core, wf, round=1, awaiting="reviewer", nudges={"author": 2}
        )
        m1 = pair_records.append_message_tx(
            core, wf, sender="author", recipient="reviewer", kind="message", text="a"
        )
        m2 = pair_records.append_message_tx(
            core, wf, sender="reviewer", recipient="author", kind="verdict",
            text="b", verdict="changes",
        )  # fmt: skip
    assert st.nudges == {"author": 2} and st.round == 1
    assert [m.seq for m in pair_records.undelivered(core, wf, "reviewer")] == [1]
    assert [m.seq for m in pair_records.undelivered(core, wf, "author")] == [2]
    with core.tx():
        pair_records.mark_delivered_tx(core, m1.id)
    assert pair_records.undelivered(core, wf, "reviewer") == []
    assert [m.id for m in pair_records.conversation(core, wf)] == [m1.id, m2.id]
    assert pair_records.conversation(core, wf, phase="code") == []
    assert pair_records.state_for_run(core, "nope") is None
    with core.tx():
        pair_records.update_state_tx(core, wf, author_run_id="r-a")
    assert pair_records.state_for_run(core, "r-a").workflow_id == wf


# final review M3: Pair stays dormant until design B (roadmap 031).
# Ways it can fail: `create_task(workflow="pair")` is accepted and the
# workflow then waits for ever on KindNotBuilt (no `workflow/pair/kind.py`);
# the refusal still writes a task row or its `task.created` event; the
# refusal breaks the kinds that do run.
def test_a_pair_task_is_refused(core_db):  # noqa: F811
    core, conn = core_db
    with pytest.raises(ValueError, match="roadmap 031"):
        core.create_task("Pair on the queue fix", "app", workflow="pair")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'task.created'"
        ).fetchone()[0]
        == 0
    )
    for kind in ("manual", "deliver", "review_stack"):
        assert core.create_task(f"A {kind} task", "app", workflow=kind).workflow == kind
