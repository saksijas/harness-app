"""Agents gh for REAL composed agents (correction p3): spawned with the
orchestrator's own `spawn_agent` tool on the compose harness, their specs
built by RunManager._compose_spec, their Claude options by the real
ClaudeRuntime, their Codex escapes by the real CodexRuntime.

`app` is full access (explicit, so the world's laptop default does not
matter) with `github: octo/app`; `lib` is a second clone with
`full_access: false`, the positive control.

Failure modes written down before the code:
1. a composed read or research agent gets no gh, the wrong level, an own
   PR, no credential (GH_CONFIG_DIR, operator tokens blanked), no allowRead
   of the gh dir or no GitHub hosts in its sandbox;
2. a composed build agent (the Pair author, R-A) gets the daemon's login;
3. a composed agent on `lib` gets gh;
4. the first prompt of a composed agent misses the gh line (or `lib`'s
   has one);
5. a composed Codex read agent keeps approvals `never` (its gh escapes
   never arrive), or anything but a whole-line gh read is accepted, or the
   operator is asked;
6. the real hook of a composed Claude read agent lets a gh write or a
   publish through.
"""

import yaml

from switchboard.compose import admit
from switchboard.core import agent_gh
from switchboard.runtimes import codex as codex_rt
from switchboard.runtimes.egress import AGENT_GH_HOSTS
from switchboard.runtimes.policy import AGENTS_NEVER_PUBLISH, DENY_COMPOSE_ASK
from switchboard.workflow import prompting
from tests.e2e.compose_harness import ComposeWorld, codex_probe
from tests.e2e.m4_harness import SLUG, git

ARTIFACT = "agents_gh_compose"
READ_LINE = prompting.GH_READ_LINE.format(slug=SLUG)


def first_prompt(w: ComposeWorld, agent_id: str) -> str:
    ag = w.agent(agent_id)
    return next(p for s, p in w.fake(ag.runtime).started if s.run_id == ag.run_id)


def claude_facts(w: ComposeWorld, agent_id: str) -> dict:
    options = w.agents._options(agent_id)
    env = options.env or {}
    fs = (options.sandbox or {}).get("filesystem", {})
    domains = ((options.sandbox or {}).get("network") or {}).get("allowedDomains", [])
    return {
        "GH_CONFIG_DIR is gh_config_dir": env.get("GH_CONFIG_DIR") == str(w.gh_dir),
        "GH_TOKEN blank": env.get("GH_TOKEN") == "",
        "allowRead has the gh dir": str(w.gh_dir) in fs.get("allowRead", []),
        "GitHub hosts": [h for h in AGENT_GH_HOSTS if h in domains],
    }


def gh_of(spec) -> list:
    if spec.gh is None:
        return [None, None]
    return [spec.gh.level, spec.gh.own_pr]


def test_agents_gh_composed_agents(tmp_path, monkeypatch) -> None:
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(full_access=True)
    w.config_capacity(
        max_concurrent_runs=16,
        accounts={"claude": [("c1", 4), ("c2", 4)], "codex": [("x1", 8)]},
    )
    lib = tmp_path / "repos" / "lib"
    git("clone", "-q", str(w.bare), str(lib), cwd=tmp_path)
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    data["repos"].append(
        {"alias": "lib", "path": str(lib), "github": "octo/lib", "full_access": False}
    )
    path.write_text(yaml.safe_dump(data))
    w.start()
    try:
        assert w.config.settings.gh_config_dir == w.gh_dir
        t = w.open_composed("Add login", "login, tested")
        agents = {
            "read/claude": w.spawn(t, "read", "claude"),
            "research/claude": w.spawn(t, "research", "claude"),
            "build/claude": w.spawn(t, "build", "claude"),
            "read/codex": w.spawn(t, "read", "codex"),
        }
        specs = {k: w.agents.agent_spec(a) for k, a in agents.items()}
        for k, spec in specs.items():
            assert spec.compose_child and spec.compose is not None, k

        # 1, 2: read and research agents read; the build agent (Pair author)
        # never gets the daemon's login
        levels = {k: gh_of(s) for k, s in specs.items()}
        assert levels == {
            "read/claude": ["read", None], "research/claude": ["read", None],
            "build/claude": [None, None], "read/codex": ["read", None],
        }, levels  # fmt: skip
        facts = {
            k: claude_facts(w, agents[k])
            for k in ("read/claude", "research/claude", "build/claude")
        }
        for k in ("read/claude", "research/claude"):
            assert facts[k] == {
                "GH_CONFIG_DIR is gh_config_dir": True, "GH_TOKEN blank": True,
                "allowRead has the gh dir": True, "GitHub hosts": list(AGENT_GH_HOSTS),
            }, (k, facts[k])  # fmt: skip
        build = facts["build/claude"]
        assert not build["GH_CONFIG_DIR is gh_config_dir"]
        assert not build["allowRead has the gh dir"] and build["GitHub hosts"] == []
        events = {
            k: w.call(w.core.events_for, "run", w.agent(a).run_id)
            for k, a in agents.items()
        }
        access = {
            k: [{x: e[x] for x in ("level", "own_pr")} for e in ev
                if e["kind"] == agent_gh.ACCESS_EVENT]
            for k, ev in events.items()
        }  # fmt: skip
        assert access["build/claude"] == [], access
        assert all(access[k] for k in ("read/claude", "research/claude", "read/codex"))
        w.record("1-2 real composed agents: read and research read; build has none",
                 levels=levels, claude=facts, access=access)  # fmt: skip

        # 4: their first prompts (compose.agents.prompt_for, joined at start)
        prompts = {k: first_prompt(w, a) for k, a in agents.items()}
        note = prompting.GH_CODEX_NOTE
        lines = {k: [READ_LINE in p, note in p] for k, p in prompts.items()}
        assert lines == {
            "read/claude": [True, False], "research/claude": [True, False],
            "build/claude": [False, False], "read/codex": [True, True],
        }, lines  # fmt: skip
        w.record("4 the gh line in the composed agents' first prompts", lines=lines)

        # 6: the real hook and can_use_tool of the composed Claude read agent
        reader = agents["read/claude"]
        rows = {
            row: w.agents.try_push(reader, row)
            for row in ("gh pr view 5 --comments", "gh pr comment 5 -b x",
                        "git push origin x")
        }  # fmt: skip
        assert rows == {"gh pr view 5 --comments": "allow",
                        "gh pr comment 5 -b x": "deny",
                        "git push origin x": "deny"}, rows  # fmt: skip
        assert w.agents.last_denial(reader) == AGENTS_NEVER_PUBLISH
        w.record("6 a composed Claude read agent's real hook", rows=rows)

        # 5: the composed Codex read agent: on-request, gh reads accepted,
        # anything else the compose refusal (never asked)
        cspec = specs["read/codex"]
        assert codex_rt.approval_for(cspec) == "on-request"
        probe = codex_probe(w, agents["read/codex"], [
            {"request": "item/commandExecution/requestApproval", "name": "view",
             "params": {"itemId": "c1", "command": "gh pr view 5 --comments",
                        "cwd": "$cwd"}},
            {"request": "item/commandExecution/requestApproval", "name": "make",
             "params": {"itemId": "c2", "command": "make x", "cwd": "$cwd"}},
        ])  # fmt: skip
        replies = {k: v["result"]["decision"] for k, v in probe.replies.items()}
        assert replies == {"view": "accept", "make": "decline"}, replies
        assert probe.questions == []
        assert probe.turn["approvalPolicy"] == "on-request"
        thread_env = probe.start["config"]["shell_environment_policy"]["set"]
        assert thread_env.get("GH_CONFIG_DIR") == str(w.gh_dir)
        # the compose refusal (F11), never Core's question
        assert f"[switchboard] {DENY_COMPOSE_ASK}" in probe.messages, probe.messages
        w.record("5 a composed Codex read agent: on-request, gh read accepted",
                 replies=replies, approval=probe.turn["approvalPolicy"],
                 asked=len(probe.questions))  # fmt: skip

        # 3: the same agents on lib (full_access: false): no gh, no line
        got = w.call(
            admit.admit_composed, w.core, w.config, title="Add login on lib",
            repo="lib", goal="login on lib", started_by="operator",
            origin="dashboard",
        )  # fmt: skip
        assert got.error is None and got.task is not None, got.error
        lt = got.task.id
        w.add_ref("tasks", lt)
        on_lib = {
            "read/claude": w.spawn(lt, "read", "claude"),
            "read/codex": w.spawn(lt, "read", "codex"),
        }
        lib_facts = {}
        for k, a in on_lib.items():
            spec = w.agents.agent_spec(a)
            assert spec.repo_alias == "lib" and spec.gh is None, k
            if k == "read/codex":  # no gh: approvals stay never (031)
                assert codex_rt.approval_for(spec) == "never"
            lib_facts[k] = [gh_of(spec), READ_LINE in first_prompt(w, a)]
        assert claude_facts(w, on_lib["read/claude"])["GitHub hosts"] == []
        assert lib_facts == {"read/claude": [[None, None], False],
                             "read/codex": [[None, None], False]}, lib_facts
        w.record("3 composed agents on lib: no gh", lib=lib_facts)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
