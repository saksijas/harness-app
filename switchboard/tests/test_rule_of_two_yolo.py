# switchboard/tests/test_rule_of_two_yolo.py
"""The Rule-of-Two evaluator accounts for yolo mode honestly.

Failure modes written down before the code:
1. the evaluator never learns a run is yolo (it reads the built options, and
   yolo lives in the policy closure), so the report claims the operator
   still answers every asked call;
2. a yolo builder keeps `operator_answers_asked_calls` as its human gate;
3. a yolo read-only role (planner, reviewer) is still described as unable
   to write its checkout, though any Bash command now runs unasked;
4. a yolo run whose Bash sandbox is not fail-closed (it could fall back to
   running unsandboxed) is not named as unasked commands outside the
   sandbox (C), or the violation is hidden;
5. the probe judges read-only roles only on the first repo, so a yolo repo
   that is not first is never assessed for them;
6. (reversed by Pair Task 20) a Codex run of a yolo repo is not reported
   as yolo (it runs with approvals off now), or it is said to leave its
   sandbox (approvals off means no command escapes);
7. a repo without yolo changes its verdict;
8. (Pair Task 20) a Pair role or the orchestrator is reported as yolo.
"""

from typing import Any

from switchboard.runtimes import sandbox as sandbox_mod
from switchboard.security import probe
from tests.test_rule_of_two import assess, clean, make_config, one


def yolo_config(tmp_path, **kw: Any):
    cfg = make_config(tmp_path, server=True, **kw)
    cfg.repos[0].yolo = True
    return cfg


async def test_yolo_builder_holds_two_legs_and_loses_the_ask_gate(tmp_path) -> None:
    v = await one(yolo_config(tmp_path), tmp_path, "builder")
    clean(v)
    assert v.facts.yolo is True
    assert "bash_unasked" in v.legs.sensitive_access
    assert "operator_answers_asked_calls" not in v.legs.human_gate
    assert "review_then_human_merge" in v.legs.human_gate


async def test_yolo_read_only_roles_can_write_their_checkout(tmp_path) -> None:
    for role in ("planner", "stack_reviewer"):
        v = await one(yolo_config(tmp_path), tmp_path, role)
        clean(v)
        assert v.facts.yolo is True
        assert {"bash_unasked", "writes_checkout"} <= set(v.legs.sensitive_access)


# Pair Task 20: mode 6 reversed (Codex workers run with approvals off).
async def test_codex_run_of_a_yolo_repo_is_yolo_without_an_unsandboxed_leg(
    tmp_path,
) -> None:
    v = await one(yolo_config(tmp_path), tmp_path, "builder", runtime="codex")
    assert v.facts.yolo is True and "bash_unasked" in v.legs.sensitive_access
    assert "yolo:bash_unasked_unsandboxed" not in v.legs.external
    assert "operator_answers_asked_calls" not in v.legs.human_gate
    off = await one(make_config(tmp_path, server=True), tmp_path, "builder",
                    runtime="codex")  # fmt: skip
    assert off.facts.yolo is False


async def test_codex_read_only_role_of_a_yolo_repo_writes_nothing(tmp_path) -> None:
    v = await one(yolo_config(tmp_path), tmp_path, "planner", runtime="codex")
    assert v.facts.yolo is True and "bash_unasked" in v.legs.sensitive_access
    assert "writes_checkout" not in v.legs.sensitive_access
    assert v.captured.turn_params["approvalPolicy"] == "on-request"


async def test_pair_roles_and_orchestrator_are_never_yolo(tmp_path) -> None:
    cfg = yolo_config(tmp_path)
    cfg.settings.yolo = True  # every repo, the global default too
    for role, runtime in (("pair_author", "claude"), ("pair_reviewer", "codex")):
        v = await one(cfg, tmp_path, role, runtime=runtime)
        assert v.facts.yolo is False, role
        assert "bash_unasked" not in v.legs.sensitive_access, role
    report = await assess(cfg, tmp_path, roles=(), orchestrator=True)
    o = report.get("orchestrator", "claude")
    assert o.error is None
    assert not any("yolo" in x or "unasked" in x for x in (
        *o.legs.sensitive_access, *o.legs.external))  # fmt: skip


# end Pair Task 20


async def test_yolo_without_a_fail_closed_sandbox_is_a_violation(
    tmp_path, monkeypatch
) -> None:
    real = sandbox_mod.sandbox_settings

    def leaky(*a: Any, **kw: Any):
        out = real(*a, **kw)
        return {**out, "failIfUnavailable": False} if out else out

    monkeypatch.setattr(sandbox_mod, "sandbox_settings", leaky)
    v = await one(yolo_config(tmp_path), tmp_path, "builder")
    assert v.violates()
    assert "yolo:bash_unasked_unsandboxed" in v.legs.external


async def test_read_only_roles_are_assessed_on_every_yolo_repo(tmp_path) -> None:
    cfg = make_config(tmp_path, server=True)
    second = cfg.repos[0].model_copy(
        update={"alias": "second", "path": tmp_path / "second", "yolo": True}
    )
    cfg.repos.append(second)
    report: probe.Assessment = await assess(
        cfg, tmp_path, roles=("planner",), runtimes=("claude",), orchestrator=False
    )
    got = {(v.repo, v.facts.yolo) for v in report.verdicts}
    assert got == {("platform", False), ("second", True)}
    assert not report.violations()


async def test_without_yolo_nothing_changes(tmp_path) -> None:
    v = await one(make_config(tmp_path, server=True), tmp_path, "builder")
    clean(v)
    assert v.facts.yolo is False
    assert "bash_unasked" not in v.legs.sensitive_access
    assert "operator_answers_asked_calls" in v.legs.human_gate


# Scout on a yolo repo (doctor FAIL on a laptop whose first repo is yolo).
# Failure modes: 8. yolo drops Scout's no-B exemption, so its web tools count
# as C and the doctor reports all three legs, though Scout has no Bash for
# yolo to unask; 9. yolo or a grant actually widens Scout (the exemption
# would then hide a real B): its deny must come before any grant.
async def test_yolo_scout_still_holds_no_sensitive_leg(tmp_path) -> None:
    v = await one(yolo_config(tmp_path), tmp_path, "scout")
    assert v.facts.yolo is True
    assert v.legs.sensitive_access == ()
    assert v.legs.external == () and not v.violates()


def test_no_grant_widens_scout(tmp_path) -> None:
    from switchboard.runtimes import policy
    from switchboard.runtimes.tool_profiles import SCOUT_TOOLS

    for tool, inp in (
        ("Bash", {"command": "cat README.md"}),
        ("Read", {"file_path": str(tmp_path / "README.md")}),
        ("Edit", {"file_path": str(tmp_path / "x"), "old_string": "a"}),
        ("mcp__repo__tool", {}),
    ):
        d = policy.decide(
            tool, inp, tmp_path, (), "read_only",
            granted=lambda kind: "gr_all",
            unsandboxed=frozenset(),
            allowed_tools=tuple(SCOUT_TOOLS),
        )  # fmt: skip
        assert d.kind == "deny", (tool, d)
