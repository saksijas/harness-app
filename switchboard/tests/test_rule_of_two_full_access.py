"""The Rule-of-Two evaluator and doctor say plainly what full access is.

A full-access build run and a full-access repo's validation are confined by
nothing (no sandbox, full network, the operator's environment): there is no
leg to measure, so the probe reports them "not confined (full access)"
instead of judging captured options, and doctor never FAILs on them (the
operator accepted the risk; doctor's `full_access <alias>` WARN names it).

Failure modes written down before the code:
1. a full-access builder judged as if sandboxed (its verdict claims a
   confinement that is not there);
2. a full-access builder or validation counted as a violation, so doctor
   FAILs on a laptop's default;
3. the not-confined roles not named in doctor's line;
4. a read-only role, or a repo with `full_access: false`, reported as not
   confined (it is still judged as before).
"""

from types import SimpleNamespace

from switchboard import doctor
from switchboard.security import probe
from tests.test_rule_of_two import assess, make_config


def full_access_config(tmp_path):
    cfg = make_config(tmp_path)
    cfg.settings.full_access = True
    return cfg


async def test_full_access_builder_and_validation_are_not_confined(tmp_path) -> None:
    cfg = full_access_config(tmp_path)
    report = await assess(
        cfg, tmp_path, roles=("builder", "planner", "validation"),
        runtimes=("claude",), orchestrator=False,
    )  # fmt: skip
    builder = report.get("builder", "claude")
    validation = report.get("validation", "check")
    planner = report.get("planner", "claude")
    for v in (builder, validation):
        assert v.unconfined and v.error is None and v.legs is None, v
        assert v.note == probe.NOT_CONFINED
    assert not planner.unconfined and planner.legs is not None
    assert builder not in report.violations() and validation not in report.violations()


async def test_a_repo_with_full_access_off_is_judged_as_before(tmp_path) -> None:
    cfg = full_access_config(tmp_path)
    cfg.repos[0].full_access = False
    report = await assess(
        cfg, tmp_path, roles=("builder", "validation"), runtimes=("claude",),
        orchestrator=False,
    )  # fmt: skip
    assert not any(v.unconfined for v in report.verdicts)
    assert report.get("builder", "claude").legs is not None


async def test_doctor_names_them_and_does_not_fail(tmp_path) -> None:
    cfg = full_access_config(tmp_path)
    report = await assess(
        cfg, tmp_path, roles=("builder", "validation"), runtimes=("claude",),
        orchestrator=False,
    )  # fmt: skip
    security = SimpleNamespace(assess=lambda *a, **k: report)
    check = doctor._rule_of_two(cfg, security, None, {})
    alias = cfg.repos[0].alias
    assert check.ok, check.detail
    assert f"not confined (full access): builder/claude on {alias}" in check.detail
    assert f"validation/check on {alias}" in check.detail
