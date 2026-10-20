# switchboard/tests/test_doctor_yolo.py
"""doctor's `yolo <alias>` lines and the Rule-of-Two line under yolo.

Failure modes written down before the code:
1. no line at all, so a yolo repo is invisible in doctor;
2. a FAIL (yolo is the operator's choice: doctor must not exit non-zero
   for it) or a plain PASS (it must be read: WARN);
3. the line hides what runs unasked, what still protects the operator, the
   Codex exception or (laptop) that commands run as the operator;
4. a line for a repo without yolo, or one line for all repos;
5. the `rule of two` line does not say which repos run in yolo.
"""

from switchboard import doctor
from switchboard.config import SandboxConfig
from tests.test_doctor import (  # noqa: F401
    TOKEN,
    FakeRunner,
    by_name,
    claude_homes,
    host,
    m4r_stall_world,
    m4s_security_world,
    m5_known_graphs,
    python_stat,
    worker_uid,
)


def test_yolo_line_per_repo_with_yolo_on(config) -> None:
    second = config.repos[0].model_copy(update={"alias": "web", "yolo": True})
    config.repos.append(second)
    # app is off: no line for it
    assert [c.name for c in doctor._yolo_checks(config)] == ["yolo web"]
    config.repos[0].yolo = True
    checks = doctor._yolo_checks(config)
    assert [c.name for c in checks] == ["yolo app", "yolo web"]
    for c in checks:
        assert c.ok and c.warn
        d = c.detail
        assert "every Bash command" in d and "without asking" in d
        for still in ("sandbox", "egress", "web tools", "outside the worktree",
                      "Codex", "orchestrator", "Core alone publishes"):  # fmt: skip
            assert still in d, still
        # laptop (no worker_user): commands run as the operator
        assert "run as you" in d
        assert doctor._status(c) == "WARN"


def test_yolo_line_on_a_server_names_the_worker_user(config) -> None:
    config.repos[0].yolo = True
    config.settings.worker_user = "sbworker"
    [c] = doctor._yolo_checks(config)
    assert "sbworker" in c.detail and "run as you" not in c.detail


def test_yolo_line_says_when_the_sandbox_is_off(config) -> None:
    config.repos[0].yolo = True
    config.settings.sandbox = SandboxConfig(enabled=False)
    [c] = doctor._yolo_checks(config)
    assert c.ok and c.warn and "sandbox is off" in c.detail


def test_doctor_reports_yolo_and_the_rule_of_two_names_it(host) -> None:  # noqa: F811
    host.repos[0].yolo = True
    checks = by_name(doctor.run_checks(host, TOKEN, FakeRunner()))
    alias = host.repos[0].alias
    assert checks[f"yolo {alias}"].warn
    rot = checks["rule of two"]
    assert rot.ok, rot.detail
    assert f"yolo: {alias}" in rot.detail


def test_a_warn_line_per_stored_grant_in_force(config) -> None:
    from datetime import timedelta

    from switchboard.core import grants
    from switchboard.core.service import Core
    from switchboard.core.store import connect

    core = Core(connect(config.settings.db_path))
    g = grants.create(core, repo="app", roles=["planner"], kinds=["bash"], by="t")
    gone = grants.create(core, repo="*", roles="*", kinds="*", by="t")
    grants.revoke(core, gone.id, by="t")
    soon = grants.create(core, repo="*", roles="*", kinds=["read"], by="t",
                         expires_at=core.clock() + timedelta(hours=1))  # fmt: skip
    core.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    core.conn.close()
    checks = doctor._yolo_checks(config)
    assert [c.name for c in checks] == [f"grant {g.id}", f"grant {soon.id}"]
    first, second = checks
    assert first.ok and first.warn
    assert "Bash for Planner runs on app run without asking (no expiry)" in first.detail
    assert f"switchboard grants revoke {g.id}" in first.detail
    assert "until" in second.detail


# Pair Task 20: yolo is on by default. Failure modes: 6. doctor is silent
# about an inherited yolo (or does not say where it comes from); 7. the line
# still says the remaining calls ask, or that Codex still asks; 8. the fix
# names only repos.yaml though the default lives in switchboard.yaml.
def test_inherited_yolo_line_names_its_source(config) -> None:
    config.settings.yolo = True
    config.repos[0].yolo = None
    [c] = doctor._yolo_checks(config)
    assert c.name == "yolo app" and c.ok and c.warn
    assert "from switchboard.yaml" in c.detail
    assert "set yolo: false on app in repos.yaml" in c.detail
    assert "or yolo: false in switchboard.yaml" in c.detail
    config.repos[0].yolo = True
    [c] = doctor._yolo_checks(config)
    assert "set in repos.yaml" in c.detail and "from switchboard.yaml" not in c.detail
    config.repos[0].yolo = False
    assert doctor._yolo_checks(config) == []


def test_yolo_line_says_denied_never_asked_and_codex_never(config) -> None:
    config.repos[0].yolo = True
    [c] = doctor._yolo_checks(config)
    assert (
        "edits outside the worktree, a changed-skill Skill call and excluded "
        "commands are denied with a reason to the agent, never asked"
    ) in c.detail
    assert (
        "Codex runs with approvals off (approvalPolicy never), inside its sandbox"
    ) in c.detail
    assert "still ask" not in c.detail and "Codex still asks" not in c.detail


# end Pair Task 20
