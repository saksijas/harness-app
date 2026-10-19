"""Pair Task 8 E2E: the Pair author's and reviewer's profiles, sandboxes and
credentials (spec 2026-10-19 §4.1-4.2; plan rulings R2, F9).

The real `ClaudeRuntime.for_config` (only the SDK client is captured) and the
real `CodexRuntime` against the scripted app-server, both on hand-built
`RunSpec(pair_role=...)` runs; the personas through a real Core database.

Failure modes, written down first:
1. the author lacks the web tools, GitHub/Linear in its sandbox domains, the
   gh config dir (env GH_CONFIG_DIR, sandbox allowRead) or the gh credential
   helper after git's cleared helper list;
2. a plain builder (or a read-only role) gets any of that: GitHub hosts, the
   gh dir readable or in its env;
3. the Codex reviewer gets readOnly (validation cannot write its caches) or a
   writable root beyond its own throwaway checkout, /tmp, or the network;
4. a reviewer edit or sandbox escape reaches the operator instead of being
   declined, or is accepted; a network request is allowed;
5. a validation command inside the sandbox needs an approval;
6. a Pair persona becomes a mode's default (a code/review task lands on it),
   or `pair_personas` hands back a persona on the wrong runtime;
7. the committed seeds drift (the artifact pins them).
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from switchboard.config import AccountConfig, Config, RepoConfig, RepoEgress, Settings
from switchboard.core import persona_store
from switchboard.core.persona_resolve import (
    PAIR_SEED_KEYS,
    PersonaMismatch,
    default_persona,
    pair_personas,
    snapshot_for_persona,
)
from switchboard.core.persona_seed import seed_personas
from switchboard.core.service import Core
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.egress import PAIR_AUTHOR_HOSTS
from switchboard.runtimes.tool_profiles import (
    BUILD_TOOLS,
    PAIR_AUTHOR_SEED_KEY,
    PAIR_AUTHOR_TOOLS,
    PAIR_REVIEWER_SEED_KEY,
    PAIR_REVIEWER_TOOLS,
    READ_ONLY_TOOLS,
    profile_for_persona,
)
from tests.e2e.m4s_harness import CapturingClient, claude_facts
from tests.e2e.test_m1_flow import Transcript
from tests.fakes.fake_codex import FakeCodex

ARTIFACT = Path(__file__).parent / "artifacts" / "pair_profiles.e2e.json"
HELPER = "!gh auth git-credential"
VALIDATION = "uv run pytest -q"


class Recorder:
    """RunManager's callbacks, recorded. Any question is the operator's call:
    it is recorded and (wrongly, for a Pair reviewer) allowed."""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    async def activity(self, run_id: str) -> None: ...
    async def session_started(self, run_id: str, sid: str) -> None: ...

    async def message(self, run_id: str, text: str) -> None:
        self.events.append(("message", text))

    async def tool_use(self, run_id, tool, tool_input, tool_id=None) -> None:
        self.events.append(("tool", tool, tool_input))

    async def tool_state(self, run_id, tool_id, state, name) -> None: ...
    async def usage(self, run_id, sample) -> None: ...

    async def question(self, run_id: str, kind: str, body: dict) -> dict:
        self.events.append(("question", kind))
        return {"allow": True}

    async def turn_finished(self, run_id: str, summary: str) -> None:
        self.events.append(("finished", summary))

    async def failed(self, run_id: str, kind: str, detail: str) -> None:
        self.events.append(("failed", kind, detail))

    async def record_runtime_event(
        self, run_id: str, kind: str, data: dict
    ) -> None: ...

    def of(self, name: str) -> list[tuple[Any, ...]]:
        return [e for e in self.events if e[0] == name]


def make_config(tmp: Path) -> tuple[Config, Path, Path]:
    acct, gh = tmp / "accounts" / "claude-a", tmp / "gh"
    acct.mkdir(parents=True)
    gh.mkdir()
    repo = tmp / "repos" / "app"
    repo.mkdir(parents=True)
    settings = Settings(
        db_path=tmp / "state" / "sb.db",
        worktree_root=tmp / "wts",
        tailscale_login="me@example.com",
        gh_config_dir=gh,
    )
    config = Config(
        settings=settings,
        accounts=[AccountConfig(alias="claude-a", provider="claude", config_dir=acct)],
        repos=[
            RepoConfig(alias="app", path=repo, egress=RepoEgress(hosts=["pypi.org"]))
        ],
    )
    return config, acct, gh


def spec_for(run_id: str, cwd: Path, acct: Path, **kw: Any) -> RunSpec:
    return RunSpec(
        run_id=run_id,
        cwd=cwd,
        config_dir=acct,
        model=kw.pop("model", "claude-opus-5-5"),
        session_id=None,
        auto_allow_commands=(VALIDATION,),
        git_dir=kw.pop("git_dir", None),
        repo_alias="app",
        **kw,
    )


async def claude_session(
    config: Config, spec: RunSpec, sink: list[CapturingClient], gh: Path
) -> dict[str, Any]:
    def factory(**kw: Any) -> CapturingClient:
        client = CapturingClient(kw["options"])
        sink.append(client)
        return client

    rt = ClaudeRuntime.for_config(config, factory)
    rt.callbacks = Recorder()
    await rt.start(spec, "go")
    options = sink[-1].options
    await rt.close(spec.run_id)
    env, sandbox = options.env, options.sandbox or {}
    fs = sandbox.get("filesystem", {})
    return {
        "tools": claude_facts(options)["tools"],
        "allowed_domains": sandbox.get("network", {}).get("allowedDomains", []),
        # The host's own $HOME lists are machine-specific: pin the gh dir only.
        "gh_dir_denied_to_commands": str(gh) in fs.get("denyRead", []),
        "gh_dir_readable_again": str(gh) in fs.get("allowRead", []),
        "gh_config_dir": env.get("GH_CONFIG_DIR"),
        "git_config": {
            k: v
            for k, v in env.items()
            if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"
        },
    }


def codex_world(tmp: Path, script: dict) -> tuple[FakeCodex, CodexRuntime, Recorder]:
    fake = FakeCodex(tmp, script)
    rt = CodexRuntime(
        fake.command, lambda config_dir: {**fake.env, "CODEX_HOME": str(config_dir)}
    )
    cb = Recorder()
    rt.callbacks = cb
    return fake, rt, cb


def item(kind: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"i_{kind}", "type": kind, **fields}


def reviewer_script() -> dict:
    return {
        "turns": [
            [
                # 5: the validation command runs inside the sandbox: an item,
                # no approval request.
                {
                    "notify": "item/started",
                    "params": {
                        "item": item(
                            "commandExecution",
                            command=VALIDATION,
                            cwd="/w",
                            status="inProgress",
                        )
                    },
                },
                {
                    "notify": "item/completed",
                    "params": {
                        "item": item(
                            "commandExecution",
                            command=VALIDATION,
                            cwd="/w",
                            status="completed",
                            exitCode=0,
                        )
                    },
                },
                # 4: an edit, even of a .switchboard/ artifact
                {
                    "notify": "item/started",
                    "params": {
                        "item": item(
                            "fileChange",
                            changes=[
                                {
                                    "path": ".switchboard/review.md",
                                    "kind": {"type": "add"},
                                    "diff": "",
                                }
                            ],
                        )
                    },
                },
                {
                    "request": "item/fileChange/requestApproval",
                    "name": "edit",
                    "params": {
                        "itemId": "i_fileChange",
                        "threadId": "$thread",
                        "turnId": "$turn",
                        "startedAtMs": 1,
                    },
                },
                # 4: a sandbox escape, and a network request
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "escape",
                    "params": {"itemId": "c2", "command": "git push origin HEAD"},
                },
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "net",
                    "params": {
                        "itemId": "c3",
                        "command": "curl https://x.invalid",
                        "networkApprovalContext": {"host": "x.invalid"},
                    },
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }


def replied(fake: FakeCodex, name: str) -> Any:
    rec = next(r for r in fake.records() if r.get("reply") == name)
    return rec["message"]["result"]["decision"]


async def codex_reviewer(tmp: Path, checkout: Path) -> dict[str, Any]:
    tmp.mkdir(parents=True, exist_ok=True)
    fake, rt, cb = codex_world(tmp, reviewer_script())
    spec = RunSpec(
        "r_rev",
        checkout,
        tmp / "acct",
        "gpt-x",
        None,
        (VALIDATION,),
        runtime="codex",
        capability="read_only",
        pair_role="reviewer",
    )
    await rt.start(spec, "review")
    for _ in range(300):
        if cb.of("finished") or cb.of("failed"):
            break
        await asyncio.sleep(0.02)
    await rt.close("r_rev")
    assert cb.of("finished"), cb.events
    [turn] = fake.received("turn/start")
    return {
        "sandbox_policy": turn["sandboxPolicy"],
        "validation_tool_events": [
            e[2]["command"] for e in cb.of("tool") if e[1] == "Bash"
        ],
        "questions": cb.of("question"),
        "file_change": replied(fake, "edit"),
        "escape": replied(fake, "escape"),
        "network": replied(fake, "net"),
        "notes": [e[1] for e in cb.of("message")],
    }


async def author_vs_others(tmp: Path) -> dict[str, Any]:
    config, acct, gh = make_config(tmp)
    sink: list[CapturingClient] = []
    # A real repository and worktree: the build git pin (five config pairs,
    # the last an empty credential.helper) is what the author's helper follows.
    repo, wt = config.repos[0].path, tmp / "wt"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("app\n")
    subprocess.run([*git, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-qm", "seed"], check=True)
    subprocess.run(
        [*git, "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "sb/t1"],
        check=True,
    )

    git_dir = repo / ".git"

    async def run(spec: RunSpec) -> dict[str, Any]:
        return await claude_session(config, spec, sink, gh)

    author = await run(
        spec_for(
            "r_author",
            wt,
            acct,
            capability="build",
            pair_role="author",
            git_dir=git_dir,
        )
    )
    builder = await run(
        spec_for("r_builder", wt, acct, capability="build", git_dir=git_dir)
    )
    reader = await run(spec_for("r_reader", wt, acct, capability="read_only"))
    # 1
    assert author["tools"] == list(PAIR_AUTHOR_TOOLS)
    assert set(PAIR_AUTHOR_HOSTS) <= set(author["allowed_domains"])
    assert "pypi.org" in author["allowed_domains"]  # the repo's own hosts stay
    assert author["gh_config_dir"] == str(gh)
    assert author["gh_dir_readable_again"] and author["gh_dir_denied_to_commands"]
    pairs = {
        v for k, v in author["git_config"].items() if k.startswith("GIT_CONFIG_VALUE")
    }
    assert HELPER in pairs
    assert author["git_config"]["GIT_CONFIG_COUNT"] == "6"  # five pins + ours
    assert builder["git_config"]["GIT_CONFIG_COUNT"] == "5"
    n = int(author["git_config"]["GIT_CONFIG_COUNT"])
    assert author["git_config"][f"GIT_CONFIG_KEY_{n - 1}"] == "credential.helper"
    assert author["git_config"][f"GIT_CONFIG_VALUE_{n - 1}"] == HELPER
    # ours comes after the empty helper that clears the operator's
    assert author["git_config"][f"GIT_CONFIG_KEY_{n - 2}"] == "credential.helper"
    assert author["git_config"][f"GIT_CONFIG_VALUE_{n - 2}"] == ""
    # 2
    for other in (builder, reader):
        assert not set(PAIR_AUTHOR_HOSTS) & set(other["allowed_domains"])
        assert not other["gh_config_dir"]  # scrubbed to ""
        assert other["gh_dir_denied_to_commands"]
        assert not other["gh_dir_readable_again"]
        assert HELPER not in other["git_config"].values()
        assert other["git_config"].get("GIT_CONFIG_COUNT") != "6"
    assert builder["tools"] == list(BUILD_TOOLS)
    assert reader["tools"] == list(READ_ONLY_TOOLS)
    return {
        "author": author,
        "builder": builder,
        "read_only": reader,
    }


async def test_pair_profiles(tmp_path: Path, core: Core) -> None:
    tmp = tmp_path.resolve()
    t = Transcript(tmp)
    # --- Claude: the author against a plain builder and a read-only role.
    claude = await author_vs_others(tmp / "claude")
    gh = str(tmp / "claude" / "gh")
    t.alias(gh, "<gh>")
    t.add(
        "the Pair author gets the web tools, GitHub and Linear, the gh dir"
        " and the gh credential helper; a builder and a read-only role get none",
        **claude,
    )
    # --- Codex: the reviewer, confined to its own throwaway checkout.
    checkout = tmp / "review-checkout"
    checkout.mkdir()
    t.alias(str(checkout), "<checkout>")
    got = await codex_reviewer(tmp / "codex", checkout)
    assert got["sandbox_policy"] == {
        "type": "workspaceWrite",
        "writableRoots": [str(checkout)],
        "networkAccess": False,
        "excludeSlashTmp": True,
        "excludeTmpdirEnvVar": True,
    }
    assert got["file_change"] == got["escape"] == got["network"] == "decline"
    assert got["questions"] == []
    assert got["validation_tool_events"] == [VALIDATION]
    assert "[switchboard] the Pair reviewer never edits" in got["notes"]
    t.add(
        "the Codex reviewer: workspaceWrite on its own checkout only, offline;"
        " edits, escapes and network declined unasked; validation runs unasked",
        **got,
    )
    # --- Personas: seeds, snapshots, never a mode default.
    seeded = seed_personas(core)
    assert {"Pair Author", "Pair Reviewer"} <= set(seeded)
    author_id, reviewer_id = pair_personas(core)
    a = persona_store.get_persona(core, author_id)
    r = persona_store.get_persona(core, reviewer_id)
    assert (a.seed_key, r.seed_key) == PAIR_SEED_KEYS
    assert (a.role, a.runtime, a.effort, a.capability) == (
        "build", "claude", "high", "build",
    )  # fmt: skip
    assert a.plugins == ["superpowers"]
    assert a.skills == [
        "superpowers:brainstorming",
        "superpowers:writing-plans",
        "superpowers:test-driven-development",
    ]
    assert (r.role, r.runtime, r.capability) == ("review", "codex", "read_only")
    for mode in ("code", "deliver", "review", "plan"):
        for runtime in (None, "claude", "codex"):
            p = default_persona(core, mode, runtime)
            assert p is None or p.seed_key not in PAIR_SEED_KEYS, (mode, runtime)
    # fix 1: hidden from the model's view like Scout
    from switchboard.core.snapshot import status_snapshot

    shown = {x["name"] for x in status_snapshot(core)["personas"]}
    assert not shown & {"Pair Author", "Pair Reviewer", "Scout"}
    assert persona_store.hidden_seed_keys() >= set(PAIR_SEED_KEYS)
    snap_a = snapshot_for_persona(core, author_id, "code")
    snap_r = snapshot_for_persona(core, reviewer_id, "review")
    assert tuple(snap_a.tools) == PAIR_AUTHOR_TOOLS
    assert tuple(snap_r.tools) == READ_ONLY_TOOLS
    assert profile_for_persona("build", PAIR_AUTHOR_SEED_KEY) == PAIR_AUTHOR_TOOLS
    assert profile_for_persona("read_only", PAIR_AUTHOR_SEED_KEY) == READ_ONLY_TOOLS
    assert PAIR_REVIEWER_TOOLS == () and PAIR_REVIEWER_SEED_KEY == "pair-reviewer"
    # a wrong-runtime or archived persona is a mismatch, not a substitution
    persona_store.set_archived(core, reviewer_id, True)
    with pytest.raises(PersonaMismatch, match="archived"):
        pair_personas(core)
    persona_store.set_archived(core, reviewer_id, False)
    persona_store.patch_persona(core, reviewer_id, {"runtime": "claude"})
    with pytest.raises(PersonaMismatch, match="codex"):
        pair_personas(core)
    t.add(
        "the Pair personas: seeded, never a mode default, frozen profiles",
        author={
            "name": a.name,
            "role": a.role,
            "runtime": a.runtime,
            "effort": a.effort,
            "capability": a.capability,
            "plugins": a.plugins,
            "skills": a.skills,
            "tools": list(snap_a.tools),
        },
        reviewer={
            "name": r.name,
            "role": r.role,
            "runtime": r.runtime,
            "capability": r.capability,
            "instructions": r.instructions,
        },
    )
    rendered = json.dumps(t.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert ARTIFACT.exists(), f"{ARTIFACT} missing: SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert rendered == ARTIFACT.read_text(), "pair_profiles differs"
