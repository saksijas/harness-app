"""Agents get gh: who gets it, at which level, with which credential
(core/agent_gh.access_for, D1/D2/D3 of the plan).

One GhWorld: `app` is full access (the default on a macOS laptop) with
`github: octo/app`; `lib` says `full_access: false` (the positive control).
The operator's environment carries GH_TOKEN (`gho_fullaccess_test_token`).

Failure modes written down before the code:
1. a role on `app` gets no gh, or the wrong level: planner, reviewer,
   helper and composed read agent must be `read`; the delivery's builder
   `act`;
2. a run gets gh where it must not: a Pair author, `lib`, a server;
3. the credential is not the daemon's: GH_CONFIG_DIR missing, or an operator
   token (GH_TOKEN, GITHUB_TOKEN) still set, so gh would act as the
   operator; the sandbox cannot read the gh dir (no allowRead) or reach the
   API and log hosts (allowedDomains), or reaches an Azure wildcard;
4. `lib` changed: GH_CONFIG_DIR, allowRead or the GitHub hosts appear there;
5. the own PR is stale: read once and cached, so a builder that opens again
   after Core adopted a PR still has none (it must be read at every open);
6. no record that a run had gh (`run.runtime.gh_access`).
"""

import os
from pathlib import Path
from types import SimpleNamespace

from switchboard import config as config_mod
from switchboard.core import agent_gh
from switchboard.runtimes.egress import AGENT_GH_HOSTS
from tests.e2e.fa_harness import GH_TOKEN, effective_env
from tests.e2e.gh_harness import LIB_SLUG, GhWorld
from tests.e2e.m4_harness import SLUG, Agents, codex_script, to_build_gated
from tests.e2e.test_full_access import write_config

ARTIFACT = "agents_gh_access"


def gh_facts(w: GhWorld, run_id: str) -> dict:
    """What a Claude run's gh credential looks like, read off its options."""
    options = w.claude_client(run_id).options
    env = effective_env(options)
    sandbox = options.sandbox
    fs = (sandbox or {}).get("filesystem", {})
    domains = ((sandbox or {}).get("network") or {}).get("allowedDomains", [])
    gh_dir = str(w.gh_dir)
    return {
        "GH_CONFIG_DIR is gh_config_dir": env.get("GH_CONFIG_DIR") == gh_dir,
        "GH_TOKEN blank": env.get("GH_TOKEN") == "",
        "GITHUB_TOKEN blank": env.get("GITHUB_TOKEN") == "",
        "no prompts": env.get("GH_PROMPT_DISABLED") == "1",
        "sandboxed": sandbox is not None,
        "allowRead has the gh dir": gh_dir in fs.get("allowRead", []),
        "denyRead has the gh dir": gh_dir in fs.get("denyRead", []),
        "GitHub hosts": [h for h in AGENT_GH_HOSTS if h in domains],
        "no blob wildcard": not any("blob.core.windows.net" in d for d in domains),
    }


def test_agents_gh_access(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    w = GhWorld(tmp_path, monkeypatch)
    codex_script(w, {"turns": []})
    w.helper_titles.add("Helper on app")
    w.compose_titles.add("Composed read agent on app")
    w.start()
    try:
        assert os.environ["GH_TOKEN"] == GH_TOKEN  # the operator's, in the env
        # 1. the delivery on app: the planner reads, the builder acts
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (agents gh)")
        plan_step = next(s for s in w.steps() if s["kind"] == "plan")
        planner = w.run_of(plan_step)["id"]
        builder = f["build_run"]["id"]
        planner_facts = gh_facts(w, planner)
        assert w.gh_of(planner) == ["read", None]
        assert planner_facts == {
            "GH_CONFIG_DIR is gh_config_dir": True, "GH_TOKEN blank": True,
            "GITHUB_TOKEN blank": True, "no prompts": True, "sandboxed": True,
            "allowRead has the gh dir": True, "denyRead has the gh dir": True,
            "GitHub hosts": list(AGENT_GH_HOSTS), "no blob wildcard": True,
        }, planner_facts  # fmt: skip
        builder_facts = gh_facts(w, builder)
        assert w.gh_of(builder) == ["act", None]  # no PR yet
        assert builder_facts["GH_CONFIG_DIR is gh_config_dir"]
        assert builder_facts["GH_TOKEN blank"] and builder_facts["GITHUB_TOKEN blank"]
        assert not builder_facts["sandboxed"]  # full access: no sandbox at all
        spec = w.spec(builder)
        assert spec.gh.registered_slugs == (SLUG, LIB_SLUG)
        assert spec.gh.credential.describe() == "gh_config_dir"
        w.record(
            "1 app's delivery: the planner reads, the builder acts (no PR yet);"
            " the daemon's login, operator tokens blanked",
            planner=w.gh_of(planner), planner_env=planner_facts,
            builder=w.gh_of(builder),
            builder_env={k: builder_facts[k] for k in (
                "GH_CONFIG_DIR is gh_config_dir", "GH_TOKEN blank",
                "GITHUB_TOKEN blank", "sandboxed")},
            registered=list(spec.gh.registered_slugs),
        )  # fmt: skip

        # 2. the own PR is read at every open: Core adopts PR #7, the
        # builder's next spec has it
        w.own_pr(f["task"], 7)
        assert w.gh_of(builder) == ["act", f"{SLUG}#7"]
        assert w.spec(builder).gh.own_pr.head_ref == w.branch_of(f["task"])
        events = w.run_events(builder, agent_gh.ACCESS_EVENT)
        assert events == [
            {"level": "act", "login_source": "gh_config_dir", "own_pr": None}
        ], events
        assert w.run_events(planner, agent_gh.ACCESS_EVENT) == [
            {"level": "read", "login_source": "gh_config_dir", "own_pr": None}
        ]
        w.record(
            "2 the own PR is read at every open; the access is on the timeline",
            builder=w.gh_of(builder), events=events,
        )  # fmt: skip

        # 3. a helper and a composed read agent on app (Claude, read-only
        # mode), and a Codex reviewer: read
        rows = {}
        for title, mode in (
            ("Helper on app", "plan"),
            ("Composed read agent on app", "plan"),
        ):
            run = w.start_on(title, "app", mode=mode)
            spec = w.spec(run["id"])
            facts = gh_facts(w, run["id"])
            assert w.gh_of(run["id"]) == ["read", None], title
            assert facts["GH_CONFIG_DIR is gh_config_dir"] and facts["GH_TOKEN blank"]
            assert facts["allowRead has the gh dir"], title
            assert facts["GitHub hosts"] == list(AGENT_GH_HOSTS), title
            rows[title] = {
                "gh": w.gh_of(run["id"]), "helper": spec.helper,
                "compose_child": spec.compose_child, "env": facts,
            }  # fmt: skip
            w.call(w.manager.stop, run["id"])  # its account back
        assert rows["Helper on app"]["helper"] is True
        assert rows["Composed read agent on app"]["compose_child"] is True
        rv = w.start_on("Codex reviewer on app", "app", runtime="codex", mode="review")
        w.wait(lambda: w.codex_envs, "the reviewer's app-server")
        cenv = w.codex_env(rv["id"])
        rows["Codex reviewer on app"] = {
            "gh": w.gh_of(rv["id"]),
            # the credential goes through the thread, never the process env
            "process env": {
                "GH_CONFIG_DIR": "GH_CONFIG_DIR" in cenv,
                "GH_TOKEN": "GH_TOKEN" in cenv,
            },
        }
        assert rows["Codex reviewer on app"] == {
            "gh": ["read", None],
            "process env": {"GH_CONFIG_DIR": False, "GH_TOKEN": False},
        }
        w.call(w.manager.stop, rv["id"])
        w.record("3 helper, composed read agent and Codex reviewer: read", roles=rows)

        # 4. a helper whose mode is code still only reads (RunSpec narrows)
        w.helper_titles.add("Code helper on app")
        run = w.start_on("Code helper on app", "app", mode="code")
        assert w.spec(run["id"]).capability == "build"
        assert w.gh_of(run["id"]) == ["read", None]
        w.record("4 a code-mode helper: read only", gh=w.gh_of(run["id"]))
        w.call(w.manager.stop, run["id"])

        # 5. a Pair author on app: no gh of ours (its own Pair login)
        author = w.start_pair_author("Pair author on app")
        assert w.gh_of(author["id"]) == [None, None]
        assert w.run_events(author["id"], agent_gh.ACCESS_EVENT) == []
        w.record("5 a Pair author: no agents gh", gh=w.gh_of(author["id"]))
        w.call(w.manager.stop, author["id"])

        # 6. lib (full_access: false): no gh, its env and sandbox unchanged
        lb = w.start_on("Builder on lib", "lib")
        lr = w.start_on("Planner on lib", "lib", mode="plan")
        lib = {}
        for name, run in (("builder", lb), ("planner", lr)):
            facts = gh_facts(w, run["id"])
            assert w.gh_of(run["id"]) == [None, None], name
            assert facts["GH_CONFIG_DIR is gh_config_dir"] is False
            assert facts["allowRead has the gh dir"] is False
            assert facts["denyRead has the gh dir"] is True
            assert facts["GitHub hosts"] == [], name
            assert w.run_events(run["id"], agent_gh.ACCESS_EVENT) == []
            lib[name] = facts
        w.record("6 lib: no gh, today's env and sandbox", lib=lib)
    finally:
        w.stop()

    # 7. a server and an unset gh_config_dir: nobody gets gh
    repos = [{"alias": "app", "github": SLUG, "full_access": True}]
    server = write_config(
        tmp_path / "server",
        {"worker_user": "sbworker", "worker_cli": "/usr/local/bin/sb-worker",
         "gh_config_dir": str(tmp_path / "gh")},
        repos,
    )  # fmt: skip
    laptop_no_gh = write_config(tmp_path / "nogh", {}, repos)
    task = SimpleNamespace(id="t_x", repo="app", parent_id=None)
    got = {
        name: agent_gh.access_for(None, cfg, task, capability=cap)
        for name, cfg, cap in (
            ("server build", server, "build"),
            ("server read", server, "read_only"),
            ("no gh_config_dir", laptop_no_gh, "build"),
        )
    }
    assert got == dict.fromkeys(got), got
    w.record("7 a server, or no gh_config_dir: no gh", access=list(got))
    w.write_artifact(ARTIFACT)


def test_the_credential_is_the_036_seam(tmp_path) -> None:
    """D2: every credential name a runtime uses comes from GhCredential."""
    gh = tmp_path / "gh"
    gh.mkdir()
    cred = agent_gh.ConfigDirCredential(gh)
    assert cred.env() == {
        "GH_CONFIG_DIR": str(gh), "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1", "GH_TOKEN": "", "GITHUB_TOKEN": "",
        "GH_ENTERPRISE_TOKEN": "", "GITHUB_ENTERPRISE_TOKEN": "",
    }  # fmt: skip
    assert cred.allow_read() == tuple(dict.fromkeys((gh, gh.resolve())))
    link = tmp_path / "link"
    link.symlink_to(gh)
    assert agent_gh.ConfigDirCredential(link).allow_read() == (link, gh.resolve())
    assert Path(cred.describe()).name == "gh_config_dir"
