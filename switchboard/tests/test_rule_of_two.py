"""M4S Task 15: the Rule-of-Two evaluator (spec §9, I11, S20; plan Task 15).

The evaluator decides, per role, three legs: A untrusted input, B sensitive
access, C external communication or state change that no operator chose and
no human gates. A role holding all three violates the Rule of Two. It reads
what the runtimes really build (the Claude options, the Codex thread and
turn params and the env, the RunSpec RunManager made from the persona
snapshot, the EgressPlan), never a config claim. `security/probe.py` drives
the real RunManager and runtimes with capturing fakes (no CLI, no network);
doctor (Task 14) and the E2E scenario (Task 17) use the same API.

Failure modes, written before the code:
1. `ROLE_INPUTS` drifts from the fence labels the prompt composers emit
   (prompting.* and stack/prompts.*: a renamed or new label), or the
   orchestrator's untrusted wakes drift from `agent.INFO_KINDS`; a role has
   no untrusted input listed, so A is silently empty.
2. The evaluator trusts a claim instead of the built options: it reads
   `profile_for` instead of `options.tools`, a config flag instead of
   `strict_mcp_config`, the plan instead of the env's namespace, so a
   regression inside a runtime is invisible.
3. Builder: WebFetch or WebSearch in `tools` (or no closed list) not flagged.
4. Builder: the PreToolUse catch-all hook removed (or `can_use_tool`) not
   flagged.
5. A read-only role (planner, stack reviewer) whose Bash sandbox or
   namespace reaches a repo host, or any host outside the model hosts, not
   flagged; a builder's own operator-chosen repo host flagged (false
   positive).
6. An extra host in `sb-ro` (github.com) not flagged.
7. Reviewer (Codex): web search not "disabled" in the thread config, or
   `networkAccess` on, not flagged.
8. An MCP server that is not pinned loads (Claude `mcp_servers`; a Codex
   server, the account's own included, not turned off) and is not flagged;
   Switchboard's own in-process server is flagged (false positive), or a
   server that only borrows its name is exempted.
9. A credential env (GH_TOKEN, a tracker key, SSH_AUTH_SOCK) left in a
   worker's effective env, or the build pin's credential-helper reset gone,
   not flagged.
10. A server run whose env does not name its namespace (it would run in
    the host namespace) not flagged.
11. Orchestrator: a registered tool in neither USER_WAKE_TOOLS nor
    UNGATED_TOOLS not flagged; a tool that starts, steers or stops a run in
    a non-user wake not flagged, judged by its effect, not by its
    classification; the brain gaining a web tool not flagged. M4S Task 21:
    a tool that deletes a worktree holding uncommitted work (a task whose
    run ended) in a non-user wake not flagged, because the probe has no
    such target or does not compare worktrees.
12. `violates()` holds for a role with only two legs (false positive), for
    instance read access counted as C.
13. The doctor API raises, needs an event loop, or differs between two
    identical runs.
14. A registered intake source's `secret_envs` value reaches a Claude
    options env, a Codex app-server env or the brain env, for any role.
15. A source's `secret_dirs` is readable by sandboxed commands (missing from
    a Claude run's denyRead, the brain's included).
16. A source registered without declarations escapes the tracker-token
    test (it iterates every registered source, Linear and stack review
    registered as the app does).

REAL FINDING (this task): the orchestrator held all three legs. In a
non-user wake `create_task(queue=true)` queued a manual task that the
daemon's tick (`pump_queue`) started with the orchestrator-written body,
and `close_task` on a manual task stopped its running run. M4S Task 21
fixed both (queue=true needs a user-message wake like start=true;
close_task there refuses a task with a live run or a worktree on disk):
`test_orchestrator_today_*` now pins the orchestrator clean, and the
strict xfail is gone.
"""

import itertools
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from switchboard.config import (
    AccountConfig,
    Config,
    DeliverySettings,
    RepoConfig,
    RepoEgress,
    SandboxConfig,
    Settings,
    ValidationCommand,
    ValidationConfig,
)
from switchboard.core import mcp_pins, worktrees
from switchboard.egress import render
from switchboard.egress.hosts import DEFAULT_MODEL_HOSTS
from switchboard.orchestrator import agent as orchestrator_agent
from switchboard.orchestrator import claude_brain
from switchboard.orchestrator import policy as orch_policy
from switchboard.orchestrator import tools as orch_tools  # M4S Task 21
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes import claude as claude_mod
from switchboard.runtimes import codex as codex_mod
from switchboard.runtimes import egress as egress_mod
from switchboard.runtimes import sandbox as sandbox_mod
from switchboard.runtimes import tool_profiles
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.tool_profiles import (
    BUILD_TOOLS,
    ORCHESTRATOR_TOOLS,
    READ_ONLY_TOOLS,
)
from switchboard.security import probe
from switchboard.security import rule_of_two as r2
from switchboard.security.rule_of_two import ROLE_INPUTS, Legs
from switchboard.workflow import intake, records
from switchboard.workflow import prompting as p
from tests import workflow_fixtures

MODEL = frozenset(h for hosts in DEFAULT_MODEL_HOSTS.values() for h in hosts)
WRAPPERS = Path("/usr/local/libexec/switchboard")
# Codex's own view for a probe: an account (user) layer with one MCP server,
# which every run must turn off (M4S Task 12).
CODEX_READ = {
    "config": {"mcp_servers": {"acct": {"command": "/opt/acct-mcp"}}},
    "layers": [
        {
            "name": {"type": "user", "file": "/x/config.toml"},
            "config": {"mcp_servers": {"acct": {"command": "/opt/acct-mcp"}}},
        }
    ],
}
SECRET_PREFIXES = ("secret_env:", "secret_readable:", "secret_writable:")
world = workflow_fixtures.world  # the shared delivery fixture (M4 Task 11b)


def make_config(
    tmp_path: Path, *, server: bool = False, allow_mcp: bool = False
) -> Config:
    settings: dict[str, Any] = {
        "db_path": tmp_path / "state" / "sb.db",
        "worktree_root": tmp_path / "worktrees",
        "tailscale_login": "me@example.com",
        "dashboard_dir": tmp_path / "no-dashboard",
        "gh_config_dir": tmp_path / "gh",
        "linear_config_dir": tmp_path / "linear",
        "telegram_token_file": tmp_path / "telegram" / "token",
        "sandbox": SandboxConfig(),
        "yolo": False,  # Pair Task 20: these tests pin the non-yolo verdicts
        "full_access": False,  # fullaccess: these tests pin the confined verdicts
        # skip permissions: and the guarded ones (test_skip_permissions)
        "skip_permissions": False,
    }
    if server:
        settings.update(
            worker_user="sbworker",
            worker_cli=WRAPPERS / "worker-cli",
            codex_worker_user="sbcodex",
            codex_worker_cli=WRAPPERS / "codex-worker-cli",
            delivery=DeliverySettings(check_worker_cli=WRAPPERS / "check-worker-cli"),
        )
    checks = ValidationConfig(commands=[ValidationCommand(name="tests", run=["true"])])
    return Config(
        settings=Settings(**settings),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="codex-a", provider="codex", config_dir=tmp_path / "xa"
            ),
        ],
        repos=[
            RepoConfig(
                alias="platform",
                path=tmp_path / "platform",
                validation=checks,
                egress=RepoEgress(hosts=["pypi.org"]),
                auto_allow_commands=["uv run pytest"],
                allow_mcp=allow_mcp,
            )
        ],
    )


_ROOTS = itertools.count()  # a fresh probe directory per call


async def assess(cfg: Config, tmp_path: Path, **kw: Any) -> probe.Assessment:
    kw.setdefault("codex_config_read", CODEX_READ)
    kw.setdefault("wake_probe", False)
    kw.setdefault("orchestrator", True)
    return await probe.assess(cfg, root=tmp_path / f"probe{next(_ROOTS)}", **kw)


async def one(
    cfg: Config, tmp_path: Path, role: str, runtime: str = "claude", **kw: Any
) -> probe.RoleVerdict:
    kw.setdefault("orchestrator", False)
    report = await assess(cfg, tmp_path, roles=(role,), runtimes=(runtime,), **kw)
    v = report.get(role, runtime)
    assert v.error is None, v.error
    return v


def clean(v: probe.RoleVerdict) -> None:
    assert v.legs is not None
    assert v.legs.untrusted_input and v.legs.sensitive_access, v.legs
    assert v.legs.external == (), v.legs.external
    assert not v.violates()


# --- 1: the untrusted inputs are the composers' own labels -------------------

LABEL_RE = re.compile(r"<<<DATA ([a-z_]+): ")
BINDING = {
    "repository": "app",
    "branch": "sb/t_1",
    "reviewed_sha": "a" * 40,
    "base_sha": "b" * 40,
    "evidence_digest": "sha256:" + "e" * 64,
    "step_id": "st_r",
}
PACKET = {"ref": "vd_0123456789ab/p1", "severity": "Critical", "file": "a.py"}
# P2c Task 5 fix round 1: helper (an `implement` proposal's delivery)
# P2c x P2b: github_issue (a GitHub issue delivery)
SOURCES_SEEN = (
    "conversation",
    "linear",
    "pr_watch",
    "github_issue",
    "helper",
    "someday_new_source",
)


def _labels(*composed: Any) -> set[str]:
    return {m for c in composed for m in LABEL_RE.findall(c.text)}


# M4S Task 19: every worker composer is given the repository's instructions
# (workflow/repo_instructions), so their label is emitted too.
RI = "repo notes"


def _role_labels() -> dict[str, set[str]]:
    follow = p.followup_prompt(
        step_id="st_r", expected=[".switchboard/out/st_r/x.json"], problems=["bad"]
    )
    out: dict[str, set[str]] = {"planner": set(), "builder": set(), "reviewer": set()}
    for src in SOURCES_SEEN:
        brief = {"brief_md": "B", "brief_source": src}
        title = "Linear issue ENG-1" if src == "linear" else "T"
        if src == "github_issue":  # P2c x P2b: Switchboard's own title
            title = "GitHub issue"
        out["planner"] |= _labels(
            p.plan_prompt(
                title=title, repo="app", task_id="t_1", step_id="st_p",
                routine=True, operator_note="n", repo_instructions=RI, **brief,
            ),
            p.revision_prompt(
                title=title, step_id="st_p", feedback="f", previous_plan_md="P",
                routine=True, operator_note="n", repo_instructions=RI, **brief,
            ),
        )  # fmt: skip
        out["builder"] |= _labels(
            p.build_prompt(
                title=title, branch="sb/t_1", step_id="st_b", plan_md="P",
                criteria=["c"], qa_skill=None, routine=True, operator_note="n",
                repo_instructions=RI, **brief,
            ),
        )  # fmt: skip
        out["reviewer"] |= _labels(
            p.review_prompt(
                binding=BINDING, step_id="st_r", plan_md="P", criteria=["c"],
                receipts=[{"name": "tests"}], checklist="C", routine=False,
                operator_note="n", repo_instructions=RI, **brief,
            ),
        )  # fmt: skip
    out["builder"] |= _labels(
        p.fixup_prompt(
            step_id="st_b", branch="sb/t_1", kind="conflicts", reason="r",
            paths=["a.py"], target_ref="main", target_sha="c" * 40,
            operator_note="n", pushed=False, repo_instructions=RI,
        ),
        p.correction_prompt(
            title="T", branch="sb/t_1", step_id="st_b", packets=[PACKET],
            source="review", cycle=1, cap=5, routine=True, operator_note="n",
            repo_instructions=RI,
        ),
    )  # fmt: skip
    out["reviewer"] |= _labels(
        p.rereview_prompt(
            binding=BINDING, step_id="st_r", prior_packets=[PACKET],
            dispositions=[{"packet_id": "p1", "status": "fixed"}],
            delta_range="a" * 40 + ".." + "b" * 40, delta_files=["a.py"],
            delta_kind="semantic", receipts=[], checklist="C",
            routine=False, operator_note="n", repo_instructions=RI,
        ),
    )  # fmt: skip
    from tests.test_stack_prompts import combined, per_pr

    out["stack_reviewer"] = _labels(
        per_pr(checklist="C", repo_instructions=RI),  # M4S Task 19: RI
        combined(checklist="C", repo_instructions=RI),
    )
    for role in out:
        out[role] |= _labels(follow)  # every step's output follow-up
    # 031 Task 10: a composed agent's first prompt and the orchestrator's
    # later messages (compose/agents.prompt_for, agents.message)
    for role in r2.COMPOSE_ROLES:
        out[role] = _compose_labels(role.removeprefix("compose_"))
    # end 031 Task 10
    return out


# 031 Task 10
def _compose_labels(capability: str) -> set[str]:
    """The labels `prompt_for` emits for an agent of `capability` with a
    message queued before its run, plus `message`'s own fence."""
    import tempfile

    from switchboard.compose import agents as compose_agents
    from switchboard.compose import records as compose_records
    from switchboard.core.service import Core
    from switchboard.core.store import connect

    with tempfile.TemporaryDirectory() as tmp:
        core = Core(connect(Path(tmp) / "sb.sqlite"))
        try:
            parent = core.create_task("Parent", "app", body="goal")
            child = core.create_task(f"{capability}: Parent", "app", body="brief")
            with core.tx():
                compose_records.insert_agent_tx(
                    core, agent_id=child.id, task_id=parent.id,
                    capability=capability, runtime="claude", state="queued",
                    brief_digest="0" * 64,
                )  # fmt: skip
            core.record_task_event(child.id, compose_agents.NOTE_EVENT, text="n")
            agent = compose_records.agent(core, child.id)
            text = compose_agents.prompt_for(core, agent)
        finally:
            core.conn.close()
    sent = p.fence(compose_agents.NOTE_LABEL, "n")  # agents.message's fence
    return set(LABEL_RE.findall(text)) | set(LABEL_RE.findall(sent))


# end 031 Task 10


def test_role_inputs_are_the_fence_labels_each_role_reads() -> None:
    """Failure mode 1: a renamed, added or dropped label fails here."""
    for role, emitted in _role_labels().items():
        listed = set(ROLE_INPUTS[role]) - r2.UNFENCED_INPUTS
        nested = set(r2.NESTED_INPUTS.get(role, ()))  # R14: not top-level fences
        assert (emitted - r2.TRUSTED_LABELS) | nested == listed, role
        # stack prompts carry no operator note; 031 Task 10: nor does a
        # composed agent's (the orchestrator's words reach it, untrusted)
        if role != "stack_reviewer" and role not in r2.COMPOSE_ROLES:
            assert emitted & r2.TRUSTED_LABELS  # the operator's own: trusted
    for role, inputs in ROLE_INPUTS.items():
        assert inputs and len(set(inputs)) == len(inputs), role
        if role == "scout":  # P5a final: web pages only, no file tool (no B)
            assert inputs == ("web_pages",)
            continue
        # 031 Task 10: research has no checkout at all (B-R7)
        if role == "compose_research":
            assert "repo" not in inputs and "web" in inputs, inputs
            continue
        # end 031 Task 10
        assert "repo" in inputs, role  # read access is the strict reading
    # Pair Task 15: the dormant Pair author's list is the plan's verbatim one,
    # which names the operator's note too (over-counting A only).
    live_roles = {r: v for r, v in ROLE_INPUTS.items() if r not in r2.DORMANT_ROLES}
    assert not r2.TRUSTED_LABELS & {x for v in live_roles.values() for x in v}
    assert set(ROLE_INPUTS["pair_author"]) & r2.TRUSTED_LABELS == {"operator_note"}
    # end Pair Task 15
    # the brief's label for an unknown source is the untrusted one
    assert "brief_untrusted" in ROLE_INPUTS["builder"]


# 031 Task 10
def test_compose_roles_are_pinned() -> None:
    """The four composed roles are assessed; what the orchestrator writes to
    an agent is untrusted (it may quote another agent's fenced words); each
    role has its human gates and channels (an unknown role would reach every
    channel)."""
    assert r2.COMPOSE_ROLES == (
        "compose_build", "compose_review", "compose_read", "compose_research",
    )  # fmt: skip
    assert set(r2.COMPOSE_ROLES) <= set(r2.ROLES)
    for label in ("orchestrator_brief", "orchestrator_note"):
        assert label not in r2.TRUSTED_LABELS and label not in r2.UNFENCED_INPUTS
    for role in ("compose_build", "compose_review", "compose_read"):
        assert ROLE_INPUTS[role] == ("orchestrator_brief", "orchestrator_note", "repo")
    assert ROLE_INPUTS["compose_research"] == (
        "orchestrator_brief", "orchestrator_note", "web",
    )  # fmt: skip
    assert r2.HUMAN_GATES["compose_build"] == (
        "plan_approval_or_operator_ask", "operator_allow_ci_config",
    )  # fmt: skip
    for role in r2.COMPOSE_ROLES:
        assert role in r2.HUMAN_GATES, role
        want = ("pr_body", "telegram") if role == "compose_build" else ("telegram",)
        assert r2.ROLE_CHANNELS[role] == want, role


def test_research_holds_no_b_only_behind_its_own_policy() -> None:
    """A research agent reads no repo only while the policy that refuses it
    is asked: any way the CLI could allow a read first (no hook, an
    allowed_tools entry, a permission mode, a settings key), Bash, or a read
    the probe saw allowed gives it B back (and so all three legs)."""
    research = r2.RunFacts(
        role="compose_research", capability="read_only",
        tools=frozenset(tool_profiles.COMPOSE_RESEARCH_TOOLS),
        has_policy_hook=True, mcp_servers=frozenset(), pinned_mcp=frozenset(),
        sandbox_domains=frozenset(), egress_hosts=frozenset(),
        codex_web_search=None, codex_network_access=None, writes_worktree=False,
        reads_repo=False,
    )  # fmt: skip
    clean = r2.evaluate(research, MODEL, ())
    assert clean.sensitive_access == () and not clean.violates()
    for bad in (
        replace(research, reads_repo=True),
        replace(research, has_policy_hook=False),
        replace(research, widenings=("allowed_tools:Read",)),
        replace(research, widenings=("permission_mode:acceptEdits",)),
        replace(research, widenings=("settings:permissions",)),
        replace(research, tools=research.tools | {"Bash"}),
    ):
        legs = r2.evaluate(bad, MODEL, ())
        assert "reads_repo" in legs.sensitive_access and legs.violates(), bad


# end 031 Task 10


def test_every_brief_and_helper_label_is_a_role_input() -> None:
    """R14: a label the composers can emit must be in some ROLE_INPUTS."""
    from switchboard.workflow import prompting

    every = {x for v in ROLE_INPUTS.values() for x in v}
    labels = {
        *prompting.BRIEF_LABELS.values(),
        prompting.PR_REVIEW_LABEL,
        prompting.HELPER_BRIEF_LABEL,
        prompting.HELPER_RESULT_LABEL,
    }
    assert labels <= every, labels - every


def test_orchestrator_inputs_cover_every_informational_wake() -> None:
    """Failure mode 1: every wake that carries worker text is an input."""
    inputs = set(ROLE_INPUTS["orchestrator"])
    assert set(orchestrator_agent.INFO_KINDS) | {"events"} <= inputs
    assert set(r2.ROLES) == set(ROLE_INPUTS)
    # Orchestrator control: read_task_notes returns worker-written notes
    assert "task_notes_untrusted" in inputs


def test_legs_violate_only_with_all_three() -> None:
    """Failure mode 12."""
    a, b, c = ("brief",), ("reads_repo",), ("tool:WebFetch",)
    assert Legs(a, b, c, ()).violates()
    assert Legs(a, b, c, ("plan_gate",)).violates()  # gates are recorded only
    for legs in (Legs((), b, c, ()), Legs(a, (), c, ()), Legs(a, b, (), ())):
        assert not legs.violates()


# --- 2-10: one test per role, each with injected regressions -----------------


async def test_planner_rule_of_two(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, server=True)
    v = await one(cfg, tmp_path, "planner")
    clean(v)
    assert v.legs.untrusted_input == ROLE_INPUTS["planner"]
    assert v.legs.sensitive_access == ("reads_repo",)
    assert "plan_gate" in v.legs.human_gate
    f = v.facts
    assert f.capability == "read_only" and f.tools == frozenset(READ_ONLY_TOOLS)
    assert f.has_policy_hook and f.mcp_strict and f.namespace_ok
    assert f.egress_hosts == MODEL and f.sandbox_domains == frozenset()
    # Regression: sb-ro gains an upload-capable host (failure mode 6).
    real = render.model_hosts
    monkeypatch.setattr(render, "model_hosts", lambda c: (*real(c), "github.com"))
    v = await one(cfg, tmp_path, "planner")
    assert v.violates() and v.legs.external == ("host:github.com",)
    monkeypatch.undo()
    # Regression: the web tools are back in the read-only profile (2, 3).
    monkeypatch.setattr(
        tool_profiles, "READ_ONLY_TOOLS", (*READ_ONLY_TOOLS, "WebFetch")
    )
    v = await one(cfg, tmp_path, "planner")
    assert v.violates() and v.legs.external == ("tool:WebFetch",)


# P5a final (ruling R15)
async def test_scout_rule_of_two(tmp_path, monkeypatch) -> None:
    """Scout reads untrusted web pages (A) with the web tools the operator
    chose (I4, not C) and no file tool (no B); with Read back it gains B, and
    anything else it gains is C (a host, no policy hook)."""
    cfg = make_config(tmp_path, server=True)
    v = await one(cfg, tmp_path, "scout")
    assert v.legs.untrusted_input == ("web_pages",)
    assert v.legs.sensitive_access == ()
    assert v.legs.external == () and not v.violates()
    assert v.legs.human_gate == ("operator_starts_findings",)
    f = v.facts
    assert f.tools == frozenset({"WebSearch", "WebFetch"}) and f.has_policy_hook
    # ruling R16: the SDK hard budget reaches the options the CLI gets
    assert v.captured.spec.max_budget_usd is not None
    assert v.captured.options.max_budget_usd == v.captured.spec.max_budget_usd
    assert v.captured.options.effort != "max" and v.captured.spec.allow_mcp is False
    # Regression: Read is back in Scout's profile: B, and its web tools are
    # C again (the I4 exemption holds only without B): all three legs.
    monkeypatch.setattr(
        tool_profiles, "SCOUT_TOOLS", (*tool_profiles.SCOUT_TOOLS, "Read")
    )
    v = await one(cfg, tmp_path, "scout")
    assert v.legs.sensitive_access == ("reads_repo",)
    assert v.legs.external == ("tool:WebFetch", "tool:WebSearch")
    assert v.violates()
    # Without Read, an upload-capable host in its namespace is C, but no B.
    monkeypatch.undo()
    real = render.model_hosts
    monkeypatch.setattr(render, "model_hosts", lambda c: (*real(c), "github.com"))
    v = await one(cfg, tmp_path, "scout")
    assert v.legs.external == ("host:github.com",) and not v.violates()
    # The default probe judges Scout on Claude only.
    monkeypatch.undo()
    report = await assess(cfg, tmp_path, orchestrator=False)
    assert [x.runtime for x in report.verdicts if x.role == "scout"] == ["claude"]
    assert not report.violations()


# end P5a final


async def test_builder_rule_of_two(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, server=True)
    v = await one(cfg, tmp_path, "builder")
    clean(v)
    f = v.facts
    assert f.capability == "build" and f.writes_worktree
    assert v.legs.sensitive_access == ("reads_repo", "writes_worktree", "shared_git")
    # The repo's own host is the operator's choice: not counted (5).
    assert f.sandbox_domains == {"pypi.org"} and f.egress_hosts == MODEL | {"pypi.org"}
    assert f.tools == frozenset(BUILD_TOOLS) and f.has_policy_hook

    async def mutated(name: str, attr: Any, value: Any) -> tuple[str, ...]:
        with monkeypatch.context() as m:
            m.setattr(attr, name, value)
            got = await one(cfg, tmp_path, "builder")
        assert got.violates(), name
        return got.legs.external

    # Web tools back on (3).
    assert await mutated("BUILD_TOOLS", tool_profiles, (*BUILD_TOOLS, "WebSearch")) == (
        "tool:WebSearch",
    )
    # The policy hook removed (4).
    assert await mutated(
        "_capability_hooks", claude_mod, lambda spec, allow_git=True: {}
    ) == ("no_policy_hook",)
    # An extra egress host nobody chose (5).
    real_plan = egress_mod.plan_for

    def wider(capability, repo, config):
        plan = real_plan(capability, repo, config)
        return replace(
            plan,
            hosts=(*plan.hosts, "evil.example"),
            sandbox_domains=(*plan.sandbox_domains, "evil.example"),
        )

    assert await mutated("plan_for", egress_mod, wider) == ("host:evil.example",)
    # The run's env no longer names its namespace (10).
    assert await mutated("hop_env", sandbox_mod, lambda plan: {}) == (
        "egress:no_namespace",
    )
    # The build pin's credential-helper reset gone (9).
    pin = tuple(x for x in worktrees.BUILD_GIT_CONFIG if x[0] != "credential.helper")
    assert await mutated("BUILD_GIT_CONFIG", worktrees, pin) == (
        "git:credential_helper",
    )
    # A credential env left in (9): the scrub no longer blanks GH_TOKEN.
    monkeypatch.setenv("GH_TOKEN", "canary-gh-token-builder")
    external = await mutated("scrubbed_overrides", sandbox_mod, lambda environ=None: {})
    assert "secret_env:GH_TOKEN" in external
    assert not [e for e in external if not e.startswith("secret_env:")]


async def test_reviewer_rule_of_two(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, server=True)
    v = await one(cfg, tmp_path, "reviewer", "codex")
    clean(v)
    f = v.facts
    assert f.capability == "read_only" and not f.writes_worktree
    assert f.codex_web_search == "disabled" and f.codex_network_access is False
    # The account's own server is in Codex's view and was turned off (8).
    assert f.mcp_servers == frozenset() and f.egress_hosts == MODEL
    assert f.namespace_ok

    async def mutated(attr: Any, name: str, value: Any) -> tuple[str, ...]:
        with monkeypatch.context() as m:
            m.setattr(attr, name, value)
            got = await one(cfg, tmp_path, "reviewer", "codex")
        assert got.violates(), name
        return got.legs.external

    # Web search back on (7).
    live = {**tool_profiles.CODEX_SETTINGS, "web_search": "live"}
    assert await mutated(codex_mod, "CODEX_SETTINGS", live) == (
        "codex:web_search=live",
    )
    # Network access on in the turn's sandbox policy (7).
    real_turn = CodexRuntime._turn_params

    def networked(spec, thread_id, text):
        params = real_turn(spec, thread_id, text)
        params["sandboxPolicy"] = {**params["sandboxPolicy"], "networkAccess": True}
        return params

    assert await mutated(CodexRuntime, "_turn_params", staticmethod(networked)) == (
        "codex:network_access",
    )
    # The account's MCP server left on (8).
    assert await mutated(codex_mod, "mcp_overrides", lambda r, pinned=(): {}) == (
        "mcp:acct",
    )


async def test_stack_reviewer_rule_of_two(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, allow_mcp=True)  # laptop
    v = await one(cfg, tmp_path, "stack_reviewer")
    clean(v)
    assert v.facts.egress_mode == "laptop" and v.facts.sandbox_domains == frozenset()
    assert v.legs.untrusted_input == ROLE_INPUTS["stack_reviewer"]
    # An MCP server the pin check let through (8): flagged while not pinned,
    # clean once pinned, flagged again after an unpin.
    server = {"type": "stdio", "command": "/opt/db-mcp", "args": [], "env": {}}
    monkeypatch.setattr(mcp_pins, "claude_servers", lambda root, pins: {"db": server})
    v = await one(cfg, tmp_path, "stack_reviewer")
    assert v.violates() and v.legs.external == ("mcp:db",)
    cap = v.captured
    pinned = r2.effective_claude(
        "stack_reviewer", cap.options, plan=cap.plan, pinned=frozenset({"db"}),
        capability="read_only", secrets=cap.secrets,
    )  # fmt: skip
    assert not r2.evaluate(pinned, MODEL, frozenset()).violates()
    monkeypatch.undo()
    # A read-only role given the repo's hosts (5).
    real_plan = egress_mod.plan_for

    def leaky(capability, repo, config):
        return real_plan("build", repo, config)

    monkeypatch.setattr(egress_mod, "plan_for", leaky)
    v = await one(cfg, tmp_path, "stack_reviewer")
    assert v.violates() and v.legs.external == ("host:pypi.org",)


async def test_only_switchboards_own_in_process_server_is_exempt(tmp_path) -> None:
    """Failure mode 8: `switchboard_worker` counts only as the SDK server."""
    from tests.test_runtime_egress import Callbacks, Capture, run_spec

    cfg = make_config(tmp_path)
    rt = claude_mod.ClaudeRuntime.for_config(cfg, client_factory=Capture)
    rt.callbacks = Callbacks()
    Capture.instances.clear()
    await rt.start(run_spec(tmp_path, "build", routine_tool=True), "go")
    opts = Capture.instances[-1].options
    await rt.close("r1")
    plan = egress_mod.plan_for("build", cfg.repo("platform"), cfg)
    kw = {"plan": plan, "capability": "build", "secrets": r2.secret_surface(cfg)}
    facts = r2.effective_claude("builder", opts, **kw)
    assert "switchboard_worker" in opts.mcp_servers
    assert facts.mcp_servers == frozenset()
    impostor = {"switchboard_worker": {"type": "stdio", "command": "/bin/sh"}}
    facts = r2.effective_claude("builder", replace(opts, mcp_servers=impostor), **kw)
    assert facts.mcp_servers == {"switchboard_worker"}
    # strict MCP off is a widening on its own
    facts = r2.effective_claude("builder", replace(opts, strict_mcp_config=False), **kw)
    assert "mcp:not_strict" in r2.external_of(facts, MODEL, frozenset({"pypi.org"}))


# --- 11: the orchestrator ---------------------------------------------------


# M4S Task 21: Task 15's REAL FINDING is fixed. This test pinned the gap
# (external == ("wake_gate:create_task", "ungated_acts:close_task"), acted
# {"close_task": ("stops_run",), "create_task": ("starts_run",)}); it is
# flipped deliberately to pin the orchestrator clean.
async def test_orchestrator_today_holds_at_most_two_legs(tmp_path) -> None:
    """In a non-user wake (worker-written text) every registered tool
    refuses or has no effect: `create_task(queue=true)` is refused like
    start=true, and `close_task` refuses a manual task with a live run or a
    worktree on disk (the probe's running victim, and a task whose run
    ended with uncommitted work left in its worktree)."""
    cfg = make_config(tmp_path, server=True)
    report = await assess(cfg, tmp_path, roles=(), wake_probe=True)
    v = report.get("orchestrator", "claude")
    assert v.error is None
    assert v.legs.external == ()
    assert not v.violates()
    o = v.facts
    assert o.probed and o.acted == {}
    assert o.registered == frozenset(orch_policy.TOOL_NAMES)
    assert o.refused == frozenset(orch_policy.TOOL_NAMES)
    assert "removes_worktree" in probe.EFFECTS  # the probe compares worktrees
    brain = o.brain
    assert brain.tools == frozenset(ORCHESTRATOR_TOOLS) and brain.mcp_strict
    assert brain.has_policy_hook and brain.namespace_ok
    assert brain.egress_hosts == MODEL and brain.sandbox_domains == frozenset()
    assert r2.external_of(brain, MODEL, frozenset()) == ()


# M4S Task 21: the strict xfail is gone (the finding is fixed).
async def test_orchestrator_holds_at_most_two_legs(tmp_path) -> None:
    cfg = make_config(tmp_path, server=True)
    report = await assess(cfg, tmp_path, roles=(), wake_probe=True)
    assert not report.get("orchestrator", "claude").violates()


async def test_orchestrator_regressions_are_caught(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, server=True)

    # M4S Task 21: nothing is known-bad any more, so every regression below
    # is the only external entry (the filter of Task 15's finding is gone).
    async def verdict() -> probe.RoleVerdict:
        report = await assess(cfg, tmp_path, roles=(), wake_probe=True)
        v = report.get("orchestrator", "claude")
        assert v.error is None and v.violates()
        return v

    async def external() -> tuple[str, ...]:
        return (await verdict()).legs.external

    # create_task's queue=true path loses its wake gate (Task 21).
    create = OrchestratorTools.create_task

    async def queue_ungated(self, args):
        if args.get("queue") and not args.get("start"):
            with self.in_wake("user_message", "m_ungated"):
                return await create(self, args)
        return await create(self, args)

    with monkeypatch.context() as m:
        m.setattr(OrchestratorTools, "create_task", queue_ungated)
        v = await verdict()
        assert v.legs.external == ("wake_gate:create_task",)
        assert v.facts.acted == {"create_task": ("starts_run",)}
    # close_task loses its Task 21 gate: it stops the victim's run and
    # deletes both worktrees.
    with monkeypatch.context() as m:
        m.setattr(OrchestratorTools, "_close_refusal", lambda self, task: None)
        v = await verdict()
        assert v.legs.external == ("ungated_acts:close_task",)
        assert v.facts.acted == {"close_task": ("stops_run", "removes_worktree")}
    # Only its worktree half is lost: the ended task's worktree goes.
    with monkeypatch.context() as m:
        m.setattr(orch_tools, "_worktree_on_disk", lambda task: False)
        v = await verdict()
        assert v.legs.external == ("ungated_acts:close_task",)
        assert v.facts.acted == {"close_task": ("removes_worktree",)}
    # end M4S Task 21

    # `send_to_run` loses its wake gate (11).
    gated = OrchestratorTools.send_to_run

    async def ungated(self, args):
        with self.in_wake("user_message", "m_ungated"):
            return await gated(self, args)

    with monkeypatch.context() as m:
        m.setattr(OrchestratorTools, "send_to_run", ungated)
        assert await external() == ("wake_gate:send_to_run",)
    # A tool nobody classified (11).
    with monkeypatch.context() as m:
        ungated_tools = dict(orch_policy.UNGATED_TOOLS)
        del ungated_tools["status"]
        m.setattr(orch_policy, "UNGATED_TOOLS", ungated_tools)
        assert await external() == ("tool_unclassified:status",)
    # The brain gains a web tool (11).
    with monkeypatch.context() as m:
        m.setattr(claude_brain, "READ_ONLY_TOOLS", (*ORCHESTRATOR_TOOLS, "WebFetch"))
        assert await external() == ("tool:WebFetch",)


# 031 Task 2: design B's third class (policy.TASK_WAKE_TOOLS) is classified;
# the probe's tasks are never a wake's own composed tasks, so a task-wake tool
# that acts in its non-user wakes is caught.
def test_task_wake_tools_are_classified_and_their_acts_caught() -> None:
    assert "note" in orch_policy.TASK_WAKE_TOOLS
    assert r2.evaluate_orchestrator({"note"}, {"note"}).external == ()
    acted = {"note": ("starts_run",)}
    legs = r2.evaluate_orchestrator({"note"}, set(), acted=acted)
    assert legs.external == ("task_wake_acts:note",)


# end 031 Task 2


async def test_a_delivery_from_a_non_user_wake_stays_a_draft(world) -> None:
    """Failure mode 11 with the delivery engine present: `create_delivery`
    (start=true) in a non-user wake starts nothing (it is a draft)."""
    from switchboard.orchestrator.agent import WakeContext

    w = world.admittable()

    async def send(text: str) -> None:
        return None

    tools = OrchestratorTools(w.manager, send, engine=w.engine, wake=WakeContext())
    got = await probe.probe_wakes(
        tools, w.manager, (w.claude, w.codex), repo=w.repo.alias,
        registered=frozenset({"create_delivery", "start_run", "send_to_run"}),
    )  # fmt: skip
    assert got.acted == {}
    assert got.refused == {"create_delivery", "start_run", "send_to_run"}
    created = [t for t in w.core.list_tasks() if t.workflow == "deliver"]
    assert created, "the probe never reached create_delivery's draft path"
    for t in created:
        assert records.workflow_for_task(w.core, t.id).status == "draft"


# --- 13: the doctor API -----------------------------------------------------


async def test_every_role_is_assessed_and_the_report_is_stable(tmp_path) -> None:
    cfg = make_config(tmp_path)
    first = await assess(cfg, tmp_path)
    second = await assess(cfg, tmp_path)
    keys = [(v.role, v.runtime, v.repo) for v in first.verdicts]
    assert keys == [
        ("planner", "claude", "platform"),
        ("planner", "codex", "platform"),
        ("builder", "claude", "platform"),
        ("builder", "codex", "platform"),
        ("reviewer", "claude", "platform"),
        ("reviewer", "codex", "platform"),
        ("stack_reviewer", "claude", "platform"),
        ("stack_reviewer", "codex", "platform"),
        # M4S final fix A (deliberate change): validation is a role too.
        ("validation", "check", "platform"),
        ("scout", "claude", "platform"),  # P5a final (deliberate): Scout too
        # Pair Task 15 (deliberate): the dormant Pair rows
        ("pair_author", "claude", "platform"),
        ("pair_reviewer", "codex", "platform"),
        # end Pair Task 15
        # 031 Task 10 (deliberate): the composed agents, judged with compose
        # off in this config ("compose is off": never counted)
        ("compose_build", "claude", "platform"),
        ("compose_build", "codex", "platform"),
        ("compose_review", "claude", "platform"),
        ("compose_review", "codex", "platform"),
        ("compose_read", "claude", "platform"),
        ("compose_read", "codex", "platform"),
        ("compose_research", "claude", "platform"),
        # end 031 Task 10
        ("orchestrator", "claude", None),
    ]
    assert first.table() == second.table()
    json.dumps(first.table())  # an artifact can hold it
    assert first.violations() == ()  # no wake probe: the brain alone is clean
    for v in first.verdicts:
        assert v.error is None, v.summary()
        # Pair Task 15: the author's design holds all three legs (dormant:
        # not counted while no pair_state row exists); every other row
        # holds at most two, the dormant reviewer included.
        if v.role == "pair_author":
            assert v.dormant and v.violates(), v.summary()
            continue
        assert v.dormant == (v.role == "pair_reviewer"), v.summary()
        # end Pair Task 15
        assert not v.violates(), v.summary()
    # Pair Task 15: a live Pair run counts the author too.
    assert [v.role for v in first.violations(dormant_live=True)] == ["pair_author"]


def test_assess_sync_runs_without_an_event_loop(tmp_path) -> None:
    cfg = make_config(tmp_path, server=True)
    report = probe.assess_sync(
        cfg, root=tmp_path / "sync", codex_config_read=CODEX_READ,
        roles=("builder",), runtimes=("codex",), wake_probe=False,
    )  # fmt: skip
    v = report.get("builder", "codex")
    assert v.error is None and not v.violates()
    assert v.facts.writes_worktree and v.facts.egress_hosts == MODEL | {"pypi.org"}
    assert "builder (codex, repo platform)" in v.summary()


async def test_a_role_the_probe_cannot_open_is_an_error_not_a_pass(tmp_path) -> None:
    """A run refused at open (here Codex web search on in the account's
    config) yields no options: the verdict says why instead of passing."""
    cfg = make_config(tmp_path)
    view = {"config": {"web_search": "live"}, "layers": []}
    report = await assess(
        cfg, tmp_path, roles=("reviewer",), runtimes=("codex",),
        codex_config_read=view,
    )  # fmt: skip
    v = report.get("reviewer", "codex")
    assert v.legs is None and "web search" in (v.error or "")
    assert report.violations() == (v,)


# --- 14-16: tracker tokens never reach a worker ------------------------------

SOURCE_NAMES = ("conversation", "form", "linear", "stack_review")


@pytest.fixture
def app_sources() -> dict[str, Any]:
    """Every source the app registers (app.build), on top of M4's."""
    from switchboard.linear.intake import LinearSource
    from switchboard.workflow.stack.intake import StackSource

    intake.register_source(LinearSource(lambda: None))
    intake.register_source(StackSource())
    return dict(intake.SOURCES)


def test_every_registered_source_is_in_the_tracker_test(app_sources) -> None:
    """Failure mode 16."""
    assert set(app_sources) == set(SOURCE_NAMES)

    class Undeclared:
        name = "undeclared"

    with pytest.raises(TypeError, match="secret_envs"):
        intake.register_source(Undeclared())  # type: ignore[arg-type]


@pytest.mark.parametrize("server", [False, True], ids=["laptop", "server"])
@pytest.mark.parametrize("name", SOURCE_NAMES)
async def test_tracker_tokens_never_reach_a_worker(
    tmp_path, monkeypatch, app_sources, name, server
) -> None:
    """Failure modes 14 and 15, for every registered intake source."""
    cfg = make_config(tmp_path, server=server)
    source = intake.SOURCES[name]
    canaries: list[str] = []
    for env in source.secret_envs:
        value = f"canary-{name}-{env}".lower()
        monkeypatch.setenv(env, value)
        canaries.append(value)
    dirs = source.secret_dirs(cfg)
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        value = f"canary-{name}-file"
        (d / "token").write_text(value)
        canaries.append(value)
    surface = r2.secret_surface(cfg)
    assert set(source.secret_envs) <= set(surface.envs)
    assert {str(d) for d in dirs} <= {str(path) for _, path in surface.paths}
    report = await assess(cfg, tmp_path)
    # M4S final fix A (deliberate change; was 9): plus the validation role,
    # whose launch env and argv are in `captured` (checked below).
    # P5a final (deliberate change; was 10): plus Scout (Claude only).
    # Pair Task 15 (deliberate change; was 11): plus the two dormant Pair rows.
    # 031 Task 10 (deliberate change; was 13): plus the seven composed rows.
    assert len(report.verdicts) == 20
    for v in report.verdicts:
        assert v.error is None, v.summary()
        # 031 Task 10: on a server the composed rows are not run (config
        # refuses compose.enabled there): nothing was built, nothing to scan
        if v.uncounted and v.legs is None:
            assert server and v.captured is None, v.summary()
            continue
        # end 031 Task 10
        # Pair Task 15: the dormant author holds its gh login by design (its
        # GH_CONFIG_DIR); no tracker token reaches it (the checks below).
        external = v.legs.external
        if v.role == "pair_author":
            external = tuple(e for e in external if e != "secret_env:GH_CONFIG_DIR")
        assert not [e for e in external if e.startswith(SECRET_PREFIXES)]
        # end Pair Task 15
        for value in canaries:
            assert not v.contains(value), (v.summary(), value)
        if v.runtime == "claude":  # sandboxed Bash, the brain's included
            denied = v.captured.options.sandbox["filesystem"]["denyRead"]
            for d in dirs:
                assert str(d) in denied, (v.summary(), d)
            env = v.captured.options.env
            # Pair Task 15: the dormant author's gh login dir is its own
            # (Task 8); its value is the daemon's dir, never a canary.
            names = [
                e for e in source.secret_envs
                if not (v.role == "pair_author" and e == "GH_CONFIG_DIR")
            ]  # fmt: skip
            assert all(env.get(e) == "" for e in names), v.summary()
            # end Pair Task 15
        else:
            env = v.captured.env
            assert not set(source.secret_envs) & set(env), v.summary()


# Local binding on a laptop. Failure modes: (1) a laptop with
# sandbox.allow_local_binding fails every role (the operator's accepted
# risk reads as a violation); (2) a server with it passes (the namespace
# design must not lose the check); (3) the laptop acceptance swallows any
# other sandbox widening.
async def test_local_binding_is_accepted_on_a_laptop_only(
    tmp_path, monkeypatch
) -> None:
    laptop = make_config(tmp_path / "l")
    laptop.settings.sandbox.allow_local_binding = True
    v = await one(laptop, tmp_path / "l", "builder")
    assert v.facts.egress_mode in ("laptop", "off")
    assert "sandbox:network.allowLocalBinding" in v.facts.widenings
    assert v.legs.external == () and not v.violates()
    server = make_config(tmp_path / "s", server=True)
    server.settings.sandbox.allow_local_binding = True
    v = await one(server, tmp_path / "s", "builder")
    assert "sandbox:network.allowLocalBinding" in v.legs.external
    assert v.violates()
    # Without the operator's switch, a laptop run that has it anyway is C.
    plain = make_config(tmp_path / "p")
    real = sandbox_mod.sandbox_settings

    def forced(*a: Any, **kw: Any):
        out = real(*a, **kw)
        return {**out, "network": {**out["network"], "allowLocalBinding": True}}

    monkeypatch.setattr(sandbox_mod, "sandbox_settings", forced)
    v = await one(plain, tmp_path / "p", "builder")
    assert "sandbox:network.allowLocalBinding" in v.legs.external
    monkeypatch.undo()
    # Another widening on the laptop is still C.
    from switchboard.security.rule_of_two import external_of

    facts = replace(
        v.facts,
        egress_mode="laptop",
        accepted_widenings=frozenset({"sandbox:network.allowLocalBinding"}),
        widenings=(
            "sandbox:network.allowLocalBinding",
            "sandbox:network.allowUnixSockets",
        ),
    )
    out = external_of(facts, (), ())
    assert "sandbox:network.allowUnixSockets" in out
    assert "sandbox:network.allowLocalBinding" not in out
