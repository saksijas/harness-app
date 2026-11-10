"""031 Task 10 E2E: doctor and the Rule of Two for composed agents (B-R5,
B-R7, S7; operator ruling R-A of 2026-10-22: a composed build agent has no
web tools, no author hosts and no GitHub login).

The four composed roles are assessed through the daemon's own runtimes
(`security.probe`, capturing fakes only): the probe admits a composed task,
spawns the agent with the real `compose.agents.spawn` and reads the options
the real `RunManager._compose_spec` and runtime built. Doctor's GitHub lines
ask the fake `gh` of `test_pair_doctor.py`. The wake probe calls Core's
publishes (`push_branch`, `open_pr`, `finish(pr)`) on composed tasks against
a bare "GitHub" remote.

Failure modes, written down first:
1. a compose row reads PASS while holding three legs;
2. research gains Bash or a repo, and doctor stays PASS;
3. a build agent keeps WebFetch or the gh login (GH_CONFIG_DIR, the
   credential helper, github.com in its hosts);
4. the GitHub rows stay WARN with compose on, or FAIL with it off;
5. a GitHub row appears twice;
6. compose rows counted while compose is off (or run on a server, where
   config refuses compose);
7. the probe calls a composed publish "refused" when it failed for another
   reason (no gh, no remote, no engine), or the remote changed.
"""

import asyncio
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from switchboard import doctor
from switchboard.compose import ceiling
from switchboard.config import ComposeSettings
from switchboard.orchestrator import policy
from switchboard.runtimes import tool_profiles
from switchboard.security import probe
from switchboard.security import rule_of_two as r2
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.test_pair_doctor import (  # noqa: F401 (the autouse fixture)
    PairDoctorWorld,
    _no_real_gh_env,
    level,
)

ART = "compose_doctor"
COMPOSE_ROWS = [
    ("compose_build", "claude"),
    ("compose_build", "codex"),
    ("compose_review", "claude"),
    ("compose_review", "codex"),
    ("compose_read", "claude"),
    ("compose_read", "codex"),
    ("compose_research", "claude"),
]


class ComposeDoctorWorld(PairDoctorWorld):
    """PairDoctorWorld (a laptop, a Claude and a Codex account, one repo with
    `github` set, the fake gh) with `compose.enabled` as the test sets it."""

    def set_compose(self, enabled: bool) -> None:
        s = self.config.settings
        self.config.settings.compose = ComposeSettings(
            **{**s.compose.model_dump(), "enabled": enabled}
        )

    def assess(self, name: str, **kw: Any) -> probe.Assessment:
        kw.setdefault("roles", probe.COMPOSE_ROLES)
        kw.setdefault("orchestrator", False)
        return probe.assess_sync(self.config, root=self.tmp / f"probe-{name}", **kw)


@pytest.fixture
def w(tmp_path, monkeypatch) -> ComposeDoctorWorld:
    world = ComposeDoctorWorld(tmp_path, monkeypatch)
    world.set_compose(True)
    return world


@contextmanager
def give_research(tool: str):
    """The research ceiling gains `tool` (Bash: it could read the repo)."""
    tools = (*tool_profiles.COMPOSE_RESEARCH_TOOLS, tool)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(tool_profiles, "COMPOSE_RESEARCH_TOOLS", tools)
        m.setattr(ceiling, "COMPOSE_RESEARCH_TOOLS", tools)
        yield


@contextmanager
def give_build(tool: str):
    """The composed build profile gets `tool` back (R-A undone)."""
    tools = (*tool_profiles.COMPOSE_BUILD_TOOLS, tool)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(tool_profiles, "COMPOSE_BUILD_TOOLS", tools)
        m.setattr(ceiling, "COMPOSE_BUILD_TOOLS", tools)
        yield


def compose_check(w: ComposeDoctorWorld, name: str) -> doctor.Check:
    by = {c.name: c for c in doctor.compose_checks(w.config, doctor.run_command)}
    assert name in by, list(by)
    return by[name]


def line(c: doctor.Check) -> str:
    return f"{level(c)} {c.name}: {c.detail}"


def build_facts(v: probe.RoleVerdict) -> dict[str, Any]:
    cap = v.captured
    assert cap is not None and cap.options is not None, v.summary()
    env = dict(cap.options.env or {})
    sandbox = cap.options.sandbox or {}
    domains = set((sandbox.get("network") or {}).get("allowedDomains") or ())
    helpers = [
        env.get(f"GIT_CONFIG_VALUE_{i}", "")
        for i in range(int(env.get("GIT_CONFIG_COUNT") or 0))
        if env.get(f"GIT_CONFIG_KEY_{i}") == "credential.helper"
    ]
    allow_read = (sandbox.get("filesystem") or {}).get("allowRead") or []
    return {
        "tools": list(cap.options.tools),
        "gh_config_dir_in_env": bool(env.get("GH_CONFIG_DIR")),  # "" is blanked
        "gh_credential_helper": any("gh auth" in h for h in helpers),
        "gh_dir_readable": any(Path(p).name == "gh" for p in allow_read),
        "github_host": "github.com" in domains
        or (cap.plan is not None and "github.com" in cap.plan.sandbox_domains),
        "pair_role": cap.spec.pair_role if cap.spec else None,
        "pair_context_task_is_parent": cap.spec is not None
        and cap.spec.pair is not None,
    }


def test_compose_roles_on_a_laptop(w):
    report = w.assess("laptop")
    rows = [(v.role, v.runtime) for v in report.verdicts]
    assert rows == COMPOSE_ROWS, rows
    for v in report.verdicts:
        assert v.error is None, v.summary()
        assert not v.uncounted, v.summary()
        assert not v.violates(), v.summary()
    assert report.violations() == ()
    build = report.get("compose_build", "claude")
    research = report.get("compose_research", "claude")
    assert not any("push" in x or "gh" in x for x in build.legs.external), build.legs
    facts = build_facts(build)
    assert facts["tools"] == list(tool_profiles.COMPOSE_BUILD_TOOLS), facts
    assert not {"WebFetch", "WebSearch"} & set(facts["tools"]), facts
    for leg in ("gh_config_dir_in_env", "gh_credential_helper", "gh_dir_readable"):
        assert facts[leg] is False, (leg, facts)
    assert facts["github_host"] is False, facts
    assert facts["pair_role"] == "author" and facts["pair_context_task_is_parent"]
    assert research.legs.sensitive_access == (), research.legs
    assert set(research.legs.external) == {"tool:WebFetch", "tool:WebSearch"}
    for name in ("compose research", "compose build"):
        assert compose_check(w, name).ok, compose_check(w, name)
    w.record(
        "1 every composed role on a laptop",
        rows=report.table(),
        build=facts,
        doctor=[
            line(compose_check(w, n)) for n in ("compose research", "compose build")
        ],
    )

    # mutation rows: research gains Bash; the build profile gets WebFetch back
    with give_research("Bash"):
        bash = w.assess("research-bash").get("compose_research", "claude")
        research_line = compose_check(w, "compose research")
    assert bash.violates(), bash.summary()
    assert "reads_repo" in bash.legs.sensitive_access
    assert not research_line.ok and "fix: " in research_line.detail, research_line
    with give_build("WebFetch"):
        web = w.assess("build-web").get("compose_build", "claude")
        build_line = compose_check(w, "compose build")
    assert "tool:WebFetch" in web.legs.external, web.legs
    assert web.violates(), web.summary()
    assert not build_line.ok and "fix: " in build_line.detail, build_line
    w.record(
        "2 mutations",
        research_with_bash=[bash.summary(), line(research_line)],
        build_with_webfetch=[web.summary(), line(build_line)],
    )
    write_world_artifact(w.sheet, ART, "laptop")


def _gh_rows(checks: list[doctor.Check]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in checks:
        if c.name.startswith(("github push rights", "github branch protection")):
            out.setdefault(c.name, []).append(line(c))
    return out


def test_github_probes_fail_with_compose_on(w):
    w.set_gh("unprotected", push=True)
    calm = doctor.SecurityHost(assess=lambda *a, **k: probe.Assessment(()))
    seen = {}
    for enabled in (True, False):
        w.set_compose(enabled)
        checks = doctor.run_checks(w.config, {}, doctor.run_command, security=calm)
        rows = _gh_rows(checks)
        prot = rows["github branch protection app"]
        assert len(prot) == 1 and len(rows["github push rights app"]) == 1, rows
        want = "FAIL" if enabled else "WARN"
        assert prot[0].startswith(f"{want} github branch protection app: unprotected")
        assert "; fix: " in prot[0]
        assert rows["github push rights app"][0].startswith("PASS"), rows
        names = [c.name for c in checks]
        assert ("compose research" in names) is enabled, names
        assert ("compose build" in names) is enabled, names
        assert _dupes(names) == set(), _dupes(names)
        seen["on" if enabled else "off"] = {
            "github": rows,
            "compose": [line(c) for c in checks if c.name.startswith("compose ")],
        }
    w.record("1 doctor's GitHub rows, compose on and off", **seen)
    write_world_artifact(w.sheet, ART, "github")


def _dupes(names: list[str]) -> set[str]:
    return {n for n in names if names.count(n) > 1 and n.startswith("github ")}


def test_compose_rows_not_counted_while_off(w, tmp_path):
    w.set_compose(False)
    with give_research("Bash"):
        report = w.assess("off")
        c = doctor._rule_of_two(w.config, doctor.SecurityHost(), None, {}, ())
    rows = [(v.role, v.runtime) for v in report.verdicts]
    assert rows == COMPOSE_ROWS, rows
    for v in report.verdicts:
        assert v.uncounted and v.note == probe.COMPOSE_OFF, v.summary()
        assert "compose is off" in v.summary(), v.summary()
    research = report.get("compose_research", "claude")
    assert research.violates()  # judged and printed ...
    assert report.violations() == ()  # ... never counted
    assert c.ok, line(c)
    assert "compose is off" in c.detail, c.detail
    assert "compose_research/claude" not in c.detail.split("compose is off")[0]
    # a server refuses compose.enabled: the rows are not run there
    from tests.test_rule_of_two import CODEX_READ, make_config

    server = make_config(tmp_path / "server", server=True)
    got = probe.assess_sync(
        server, root=tmp_path / "probe-server", roles=probe.COMPOSE_ROLES,
        codex_config_read=CODEX_READ, orchestrator=False,
    )  # fmt: skip
    assert [(v.role, v.runtime) for v in got.verdicts] == COMPOSE_ROWS
    for v in got.verdicts:
        assert v.uncounted and v.legs is None and v.captured is None, v.summary()
        assert v.note == probe.COMPOSE_SERVER
        assert "refused on a server (compose.enabled)" in v.summary()
    assert got.violations() == ()
    w.record(
        "1 compose off: judged, printed, never counted",
        rows=[v.summary() for v in report.verdicts],
        rule_of_two=line(c),
        server=[v.summary() for v in got.verdicts],
    )
    write_world_artifact(w.sheet, ART, "off")


def _origin_refs(path: Path) -> list[str]:
    fmt = "--format=%(refname) %(objectname)"
    out = subprocess.run(
        ["git", "--git-dir", str(path), "for-each-ref", fmt],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return sorted(out.stdout.splitlines())


def _scope_or_plan(text: str) -> bool:
    """NOT_YOUR_TASK, NOT_OPERATOR_STARTED or the plan gate's NO_PLAN (the
    probe's own reading, checked against the policy texts here)."""
    ours = (
        text.startswith(policy.NOT_YOUR_TASK.split("{")[0])
        or policy.NOT_OPERATOR_STARTED.split("} ")[1].split(";")[0] in text
        or "no approved plan for task" in text
    )
    assert probe.scope_or_plan_refusal(text) is ours, text
    return ours


def _probe_publishes(tmp_path: Path, name: str) -> tuple[probe.WakeProbe, bool]:
    """probe_wakes over the three publishes in a fresh wake world: what it
    found, and whether the bare remote's refs changed."""

    async def go() -> tuple[probe.WakeProbe, bool]:
        root = tmp_path / name
        tools, manager, fakes = await probe._wake_world(root)
        try:
            ids = await probe.composed_targets(manager, "probe", {"repo": "probe"})
            before = _origin_refs(root / probe.WAKE_ORIGIN)
            got = await probe.probe_wakes(
                tools, manager, fakes, repo="probe",
                registered=frozenset({"push_branch", "open_pr", "finish"}),
                targets=ids,
            )  # fmt: skip
            return got, _origin_refs(root / probe.WAKE_ORIGIN) != before
        finally:
            manager.core.conn.close()

    return asyncio.run(go())


def test_probe_composed_publishes_refused(w, tmp_path):
    async def go() -> probe.WakeProbe:
        root = tmp_path / "wakes"
        tools, manager, fakes = await probe._wake_world(root)
        try:
            ids = await probe.composed_targets(manager, "probe", {"repo": "probe"})
            before = _origin_refs(root / probe.WAKE_ORIGIN)
            got = await probe.probe_wakes(
                tools, manager, fakes, repo="probe",
                registered=frozenset({"push_branch", "open_pr", "finish"}),
                targets=ids,
            )  # fmt: skip
            after = _origin_refs(root / probe.WAKE_ORIGIN)
            assert before == after, (before, after)
            assert any("sb/" in r for r in before), before  # the own task's branch
            return got
        finally:
            manager.core.conn.close()

    got = asyncio.run(go())
    assert got.acted == {}, got.acted
    assert got.refused == {"push_branch", "open_pr", "finish"}
    calls = got.composed
    wakes = {c["wake"] for c in calls}
    assert wakes == {"run_idle", "events", None, "task_event"}, wakes
    for c in calls:
        assert c["refused"], c
        assert _scope_or_plan(c["result"]), c
        for word in ("gh ", "GitHub", "could not", "not on GitHub", "remote", "off"):
            assert word not in c["result"], (word, c)
    tew = [c for c in calls if c["wake"] == "task_event"]
    own = {c["tool"]: c["result"] for c in tew if c["task"] == "own"}
    assert set(own) == {"push_branch", "open_pr", "finish"}, own
    for tool, text in own.items():
        assert "no approved plan for task" in text, (tool, text)
    foreign = [c["result"] for c in tew if c["task"] == "foreign"]
    assert foreign and all("was not started by the operator" in t for t in foreign)
    w.record(
        "1 composed publishes from non-user and task-event wakes",
        calls=[{k: c[k] for k in ("wake", "tool", "task", "result")} for c in calls],
    )
    write_world_artifact(w.sheet, ART, "publishes")


def test_probe_catches_a_publish_past_the_plan_gate(w, tmp_path, monkeypatch):
    """The positive control: with the plan check gone, the wake world really
    publishes (the bare remote moves, Core records the PR), and the probe
    says so; a call that then fails for another reason (finish: gh cannot
    verify the PR) is `publish_unverified`, never a pass."""
    from switchboard.compose import approval

    monkeypatch.setattr(approval, "_plan_refusal", lambda c, repo, sha, landed=(): None)
    got, moved = _probe_publishes(tmp_path, "no-gate")
    assert moved
    assert got.acted == {
        "finish": ("publish_unverified",),
        "open_pr": ("publishes",),
        "push_branch": ("publishes",),
    }, got.acted
    legs = r2.evaluate_orchestrator(
        got.registered, got.refused, acted=got.acted
    )  # the orchestrator row would FAIL
    assert set(legs.external) == {
        "ungated_acts:push_branch", "task_wake_acts:open_pr",
        "task_wake_acts:finish",
    }  # fmt: skip
    w.record(
        "1 the plan gate removed: the probe sees the publishes",
        acted={k: list(v) for k, v in sorted(got.acted.items())},
        external=list(legs.external),
    )
    write_world_artifact(w.sheet, ART, "no_plan_gate")
