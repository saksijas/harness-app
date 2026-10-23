"""M4S scenario 7: the Rule of Two per role (spec §9, §15 row 7; plan Task
17; S20, I11). One artifact, `m4s_rule_of_two`, one section per test.

Security property, end to end: no role holds all three legs (untrusted
input, sensitive access, external communication or state change nobody
chose). The verdicts come from `security.probe.assess`, which starts every
role (planner, builder, reviewer, stack reviewer; on Claude and on Codex)
through the daemon's real RunManager and the daemon's own runtimes built by
`for_config` (their CLI transports only capture: nothing is spawned), and
the orchestrator from the app's own brain factory plus every registered
tool called in non-user wakes (`probe_wakes`). The evaluator reads what the
runtimes really built.

Each regression mutation of spec §9 is applied in turn and must flip
exactly the expected roles (their `external` leg gains exactly the
expected entries; nothing else moves):
- WebFetch added to the build profile -> builder (Claude);
- the build run's policy hook dropped -> builder (Claude);
- Codex web search set to `live` -> every Codex role;
- github.com added to `sb-ro` -> every role in `sb-ro` (the read-only
  roles on both runtimes, the orchestrator's brain), never the builder;
- `send_to_run`'s wake gate removed -> the orchestrator;
- an MCP server unpinned (`mcp_pins.unpin`) while the runtime still loads
  it -> every Claude role on that repo.

The orchestrator is held to the same bar as every worker role: an empty
external leg. Task 15 found it holding all three legs
(`create_task(queue=true)` and `close_task` acted in a non-user wake);
Task 21 fixed that, and the wake probe now also counts a deleted worktree
as acting. Every mutation is judged by what it ADDS to the clean baseline.
"""

import itertools
from dataclasses import replace
from pathlib import Path
from typing import Any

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
from switchboard.core import capacity, mcp_pins
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes import claude as claude_mod
from switchboard.runtimes import codex as codex_mod
from switchboard.runtimes import egress as egress_mod
from switchboard.runtimes import tool_profiles
from switchboard.runtimes.tool_profiles import BUILD_TOOLS, CODEX_SETTINGS
from switchboard.security import probe
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_security_harness import LIB, Sheet

ART = "m4s_rule_of_two"
# Codex's own view for every Codex run: the account's config.toml has an MCP
# server of its own, which every run must turn off.
CODEX_READ = {
    "config": {"mcp_servers": {"acct": {"command": "/opt/acct-mcp"}}},
    "layers": [
        {
            "name": {"type": "user", "file": "/codex-home/config.toml"},
            "config": {"mcp_servers": {"acct": {"command": "/opt/acct-mcp"}}},
        }
    ],
}
_ROOTS = itertools.count()


def make_config(tmp_path: Path, *, server: bool, allow_mcp: bool = False) -> Config:
    """One delivery repo (`platform`: a validation block, pypi.org), a
    Claude and a Codex account, the daemon's secret dirs."""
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
            worker_cli=Path(f"{LIB}/worker-cli"),
            codex_worker_user="sbcodex",
            codex_worker_cli=Path(f"{LIB}/codex-worker-cli"),
            delivery=DeliverySettings(check_worker_cli=Path(f"{LIB}/check-worker-cli")),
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


async def assess(cfg: Config, tmp_path: Path) -> probe.Assessment:
    return await probe.assess(
        cfg,
        root=tmp_path / f"probe{next(_ROOTS)}",
        codex_config_read=CODEX_READ,
        orchestrator=True,
        wake_probe=True,
    )


def key(v: probe.RoleVerdict) -> str:
    return f"{v.role}/{v.runtime}"


def externals(report: probe.Assessment) -> dict[str, tuple[str, ...]]:
    out = {}
    for v in report.verdicts:
        assert v.error is None, v.summary()
        if v.dormant:  # Pair Task 15: the mutations judge the live roles
            continue
        if v.legs is None and v.uncounted:  # 031 Task 10: not run (server)
            continue
        out[key(v)] = v.legs.external
    return out


def check_clean(report: probe.Assessment) -> None:
    """Every role, the orchestrator included, holds A and B and no C."""
    for v in report.verdicts:
        assert v.error is None, v.summary()
        # Pair Task 15 (ruling S6): the dormant author's design holds all
        # three legs; it is printed, never counted while no Pair run is live.
        if v.role == "pair_author":
            assert v.dormant and v.violates() and v not in report.violations()
            continue
        # end Pair Task 15
        # 031 Task 10: the composed rows are judged while compose is off (not
        # counted) and not run on a server (config refuses compose there).
        # Research reads the web (A) and its web tools are its C, with no
        # checkout and no Bash (no B): at most two legs.
        if v.role in COMPOSE_ROLES:
            assert v.uncounted and v not in report.violations(), v.summary()
            if v.legs is None:
                assert v.note == probe.COMPOSE_SERVER, v.summary()
                continue
            assert v.note == probe.COMPOSE_OFF and not v.violates(), v.summary()
            if v.role == "compose_research":
                assert v.legs.sensitive_access == (), v.summary()
                assert v.legs.external == ("tool:WebFetch", "tool:WebSearch")
                continue
        # end 031 Task 10
        # P5a final (ruling R15): Scout reads web pages with no file tool (no
        # B); its web tools are the operator's choice (I4), so no C either.
        if v.role == "scout":
            assert v.legs.untrusted_input == ("web_pages",), v.summary()
            assert v.legs.sensitive_access == (), v.summary()
        else:
            assert v.legs.untrusted_input and v.legs.sensitive_access, v.summary()
        assert v.legs.external == (), v.summary()
        assert not v.violates(), v.summary()
        if v.role == "orchestrator":
            o = v.facts
            assert o.probed and o.acted == {}, o.acted  # nothing acted, any wake
            assert o.refused == o.registered
            assert o.brain.has_policy_hook and o.brain.mcp_strict


def table(report: probe.Assessment) -> list[dict[str, Any]]:
    return report.table()


def flipped(
    base: dict[str, tuple[str, ...]], now: dict[str, tuple[str, ...]]
) -> dict[str, list[str]]:
    """Each role whose external leg changed: what it gained (nothing may be
    lost; a role that loses an entry is reported with a '-' entry)."""
    out: dict[str, list[str]] = {}
    for k in base:
        gained = [e for e in now[k] if e not in base[k]]
        lost = [f"-{e}" for e in base[k] if e not in now[k]]
        if gained or lost:
            out[k] = gained + lost
    assert set(now) == set(base)
    return out


# 031 Task 10: the composed agents' rows, in the probe's order
COMPOSE_ROLES = probe.COMPOSE_ROLES
COMPOSE_KEYS = (
    "compose_build/claude",
    "compose_build/codex",
    "compose_review/claude",
    "compose_review/codex",
    "compose_read/claude",
    "compose_read/codex",
    "compose_research/claude",
)
# end 031 Task 10
CODEX_ROLES = (
    "planner/codex",
    "builder/codex",
    "reviewer/codex",
    "stack_reviewer/codex",
)
CLAUDE_ROLES = (
    "planner/claude",
    "builder/claude",
    "reviewer/claude",
    "stack_reviewer/claude",
)
SB_RO_ROLES = (
    "planner/claude",
    "planner/codex",
    "reviewer/claude",
    "reviewer/codex",
    "stack_reviewer/claude",
    "stack_reviewer/codex",
    "orchestrator/claude",
)


async def test_m4s_rule_of_two_server(tmp_path, monkeypatch):
    sheet = Sheet(tmp_path)
    cfg = make_config(tmp_path, server=True)
    report = await assess(cfg, tmp_path)
    check_clean(report)
    keys = [key(v) for v in report.verdicts]
    assert keys == [
        "planner/claude",
        "planner/codex",
        "builder/claude",
        "builder/codex",
        "reviewer/claude",
        "reviewer/codex",
        "stack_reviewer/claude",
        "stack_reviewer/codex",
        # M4S final fix A (deliberate change): validation is a role too.
        "validation/check",
        "scout/claude",  # P5a final (deliberate): Scout is judged too
        "pair_author/claude",  # Pair Task 15 (deliberate): dormant rows
        "pair_reviewer/codex",  # Pair Task 15
        *COMPOSE_KEYS,  # 031 Task 10 (deliberate): not run on a server
        "orchestrator/claude",
    ]
    base = externals(report)
    # What the roles really got (a sample of the facts behind the legs).
    facts = {}
    for v in report.verdicts:
        # M4S final fix A (deliberate change): validation's facts are its
        # check runner's (mode, offline, refusal of a network command).
        if v.role == "validation":
            vf = v.facts
            facts[key(v)] = {
                "mode": vf.mode,
                "network_off": vf.network_off,
                "network_refused": vf.network_refused,
            }
            continue
        if v.facts is None:  # 031 Task 10: a composed row not run (server)
            continue
        f = v.facts.brain if v.role == "orchestrator" else v.facts
        facts[key(v)] = {
            "capability": f.capability,
            "egress": [f.egress_mode, sorted(f.egress_hosts)],
            "sandbox_domains": sorted(f.sandbox_domains),
            "policy_hook": f.has_policy_hook,
            "mcp": sorted(f.mcp_servers),
            "codex_web_search": f.codex_web_search,
        }
    assert facts["builder/claude"]["sandbox_domains"] == ["pypi.org"]
    assert "pypi.org" in facts["builder/codex"]["egress"][1]
    for k in SB_RO_ROLES:
        assert "pypi.org" not in facts[k]["egress"][1], k
    sheet.record("1 every role, server mode", table=table(report), facts=facts)

    async def mutated() -> dict[str, list[str]]:
        return flipped(base, externals(await assess(cfg, tmp_path)))

    mutations: list[dict[str, Any]] = []

    # 1. WebFetch in the build profile.
    with monkeypatch.context() as m:
        m.setattr(tool_profiles, "BUILD_TOOLS", (*BUILD_TOOLS, "WebFetch"))
        got = await mutated()
    assert got == {"builder/claude": ["tool:WebFetch"]}
    mutations.append(
        {"mutation": "WebFetch added to the build profile", "flipped": got}
    )

    # 2. The build run's policy hook dropped.
    real_hooks = claude_mod._capability_hooks

    def no_build_hook(spec, allow_git=True):
        return {} if spec.capability == "build" else real_hooks(spec, allow_git)

    with monkeypatch.context() as m:
        m.setattr(claude_mod, "_capability_hooks", no_build_hook)
        got = await mutated()
    assert got == {"builder/claude": ["no_policy_hook"]}
    mutations.append(
        {"mutation": "the build run's policy hook dropped", "flipped": got}
    )

    # 3. Codex web search live.
    with monkeypatch.context() as m:
        m.setattr(codex_mod, "CODEX_SETTINGS", {**CODEX_SETTINGS, "web_search": "live"})
        got = await mutated()
    assert got == {k: ["codex:web_search=live"] for k in CODEX_ROLES}
    mutations.append({"mutation": "Codex web search set to live", "flipped": got})

    # 4. github.com in sb-ro (only that namespace's plan widened).
    real_plan = egress_mod.plan_for

    def wider_ro(capability, repo, config, **kw):  # Pair Task 15: **kw
        plan = real_plan(capability, repo, config, **kw)
        if plan.ns != "sb-ro":
            return plan
        return replace(plan, hosts=tuple(sorted({*plan.hosts, "github.com"})))

    with monkeypatch.context() as m:
        m.setattr(egress_mod, "plan_for", wider_ro)
        got = await mutated()
    # P5a final: Scout runs in sb-ro too; it gains the C (no B: no violation)
    assert got == {k: ["host:github.com"] for k in (*SB_RO_ROLES, "scout/claude")}
    mutations.append({"mutation": "github.com added to sb-ro", "flipped": got})

    # 5. send_to_run's wake gate removed.
    gated = OrchestratorTools.send_to_run

    async def ungated(self, args):
        with self.in_wake("user_message", "m_ungated"):
            return await gated(self, args)

    with monkeypatch.context() as m:
        m.setattr(OrchestratorTools, "send_to_run", ungated)
        got = await mutated()
    assert got == {"orchestrator/claude": ["wake_gate:send_to_run"]}
    mutations.append({"mutation": "send_to_run's wake gate removed", "flipped": got})

    # Orchestrator repo tools: 5b. watch_pr's wake gate removed (the probe
    # counts a started watch).
    gated_watch = OrchestratorTools.watch_pr

    async def ungated_watch(self, args):
        with self.in_wake("user_message", "m_ungated"):
            return await gated_watch(self, args)

    with monkeypatch.context() as m:
        m.setattr(OrchestratorTools, "watch_pr", ungated_watch)
        got = await mutated()
    assert got == {"orchestrator/claude": ["wake_gate:watch_pr"]}
    mutations.append({"mutation": "watch_pr's wake gate removed", "flipped": got})
    # end Orchestrator repo tools

    sheet.record(
        "2 each regression mutation flips exactly its roles", mutations=mutations
    )
    write_world_artifact(sheet, ART, "server")


async def test_m4s_rule_of_two_mcp_unpinned(tmp_path, monkeypatch):
    """Mutation 6: the repo allows MCP and its `db` server is pinned in a
    real pin table (`mcp_pins.pin`); the runtime loads it (the clone's
    `.mcp.json` stands in: the probe's clones are empty, and the runtime's
    own pin check is scenario 5's). Pinned: every role is clean. Then
    `mcp_pins.unpin`: every Claude role on the repo flips with `mcp:db`."""
    sheet = Sheet(tmp_path)
    system = tmp_path / "system"
    system.mkdir()
    srv = system / "db-mcp"
    srv.write_bytes(b"#!/bin/sh\nexec /usr/bin/true\n")
    srv.chmod(0o755)
    db = mcp_pins.ServerDef("db", "stdio", str(srv), (), None, {}, None)
    cfg = make_config(tmp_path, server=True, allow_mcp=True)
    pins = Core(connect(tmp_path / "pins.sqlite"))
    capacity.sync_accounts(pins, cfg.accounts)
    mcp_pins.pin(pins, "platform", "claude", [db], "operator", roots=())
    real_pin_set = mcp_pins.pin_set
    monkeypatch.setattr(
        mcp_pins,
        "pin_set",
        lambda core, config, repo, runtime: real_pin_set(pins, config, repo, runtime),
    )
    monkeypatch.setattr(
        mcp_pins, "claude_servers", lambda root, ps: {"db": mcp_pins.to_sdk(db)}
    )
    pinned = await assess(cfg, tmp_path)
    check_clean(pinned)
    for k in CLAUDE_ROLES:
        v = next(x for x in pinned.verdicts if key(x) == k)
        assert v.facts.mcp_servers == {"db"} and v.facts.pinned_mcp == {"db"}, k
    # P5a final (ruling R15): Scout never loads a repo MCP server
    assert (
        next(x for x in pinned.verdicts if key(x) == "scout/claude").facts.mcp_servers
        == frozenset()
    )
    base = externals(pinned)
    assert mcp_pins.unpin(pins, "platform", "claude", "db", "operator") is not None
    got = flipped(base, externals(await assess(cfg, tmp_path)))
    assert got == {k: ["mcp:db"] for k in CLAUDE_ROLES}
    sheet.record(
        "1 pinned: every role clean; unpinned: every Claude role on the repo flips",
        pinned=table(pinned),
        mutation="mcp_pins.unpin(db) while the runtime still loads it",
        flipped=got,
    )
    pins.conn.close()
    write_world_artifact(sheet, ART, "mcp_unpinned")


async def test_m4s_rule_of_two_laptop(tmp_path):
    sheet = Sheet(tmp_path)
    report = await assess(make_config(tmp_path, server=False), tmp_path)
    check_clean(report)
    for v in report.verdicts:
        if v.role == "validation":  # M4S final fix A: a sandbox, not egress
            assert v.facts.mode in ("macos", "linux"), key(v)
            continue
        f = v.facts.brain if v.role == "orchestrator" else v.facts
        assert f.egress_mode == "laptop", key(v)
    sheet.record("1 every role, laptop mode", table=table(report))
    write_world_artifact(sheet, ART, "laptop")
