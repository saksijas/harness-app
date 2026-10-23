"""The agents' gh guard and Core's publish deny, through the REAL Claude
PreToolUse hook and `can_use_tool` (runtimes/gh_guard.py, policy.decide).

Runs on `app` (full access, yolo by default): a planner, a helper and a
composed read agent (read level; yolo, the helper's deny-by-default and the
compose never-ask rule all sit behind the guard), the delivery's builder
(act level, full access, own PR #7). And `lib` (no gh, sandboxed, yolo):
Core's publish deny still holds there.

Failure modes written down before the code (the hostile tables):
1. a read-only role's gh write gets through: pr comment/edit, api -X
   POST|PATCH|DELETE, -f fields without -X GET, --input, a method-override
   header, a graphql mutation (also in a fragment, an alias or a file),
   run rerun, pr review, issue comment;
2. a builder writes outside its own PR: another number, another repo's URL,
   -R other/repo, a branch that is not its head, pr edit --base or
   --add-reviewer;
3. publishing slips through: git push in any form (force, lease, +ref,
   :ref, --mirror, --tags, behind cd, env, timeout, a full path, sh -c,
   eval, $(...), xargs, python -c, a git alias), gh pr create|ready|merge,
   gh api merge and git/refs writes;
4. the token leaks: gh auth token, gh auth status -t, the gh dir or
   hosts.yml read by Bash ($GH_CONFIG_DIR too) or by the Read, Grep, Glob
   and Edit tools (a symlink into it as well);
5. gh reaches outside the registered repos: -R stranger/x, api
   repos/stranger/x, api user, --hostname, a stranger's URL;
6. the guard is vacuous: every allowed row allowed, and a builder's ordinary
   git and tests still allowed (positive controls);
8. a grant, yolo, the compose never-ask rule or full access widens past the
   guard: every hostile row is denied on every run, never asked.
"""

import shlex
from pathlib import Path

from switchboard import config as config_mod
from switchboard.core import agent_gh
from switchboard.runtimes import gh_guard
from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,
    CORE_PUBLISHES,
    DENY_COMPOSE_ASK,
    DENY_HELPER_BASH,
    FULL_ACCESS,
    GH_SECRET,
)
from tests.e2e.gh_harness import GhWorld
from tests.e2e.m4_harness import Agents, codex_script, to_build_gated

ARTIFACT = "agents_gh_guard"
GRAPHQL_READ = (
    "query { repository(owner: \"octo\", name: \"app\") { pullRequest(number: 5)"
    " { reviewThreads(first: 50) { nodes { id isResolved comments(first: 5)"
    " { nodes { body } } } } } } }"
)
MUTATION = (
    'mutation { resolveReviewThread(input: {threadId: "PRRT_x"}) { thread { id } } }'
)

READS = [
    "gh pr view 5 --comments",
    "gh pr view https://github.com/octo/app/pull/5",
    "gh pr view 5 --json reviews -q '.reviews[].body'",
    "gh pr diff 5 --name-only",
    "gh pr checks 5",
    "gh pr list -R octo/lib --state open",
    "gh issue view 3 --comments",
    "gh issue list --label bug",
    "gh run view 12 --log-failed",
    "gh run view 12 --log | tail -200",
    "gh run list --branch main -L 5",
    "gh repo view octo/lib",
    "gh auth status",
    "gh api repos/octo/app/pulls/5/reviews",
    "gh api repos/octo/app/pulls/5/comments --paginate | jq '.[].body'",
    "gh api -X GET repos/octo/app/issues -f state=open",
    f"gh api graphql -f query={shlex.quote(GRAPHQL_READ)}",
    "gh pr view 5 > .switchboard/pr.txt",
]
# 1. writes a read-level run must never make
READ_ROLE_WRITES = [
    "gh pr comment 5 -b hi",
    "gh pr edit 5 --title x",
    "gh api -X POST repos/octo/app/issues/5/comments -f body=x",
    "gh api -X PATCH repos/octo/app/pulls/5 -f title=x",
    "gh api -X DELETE repos/octo/app/issues/comments/1",
    "gh api repos/octo/app/issues/5/comments -f body=x",
    "gh api repos/octo/app/issues --input body.json",
    "gh api -H 'X-HTTP-Method-Override: DELETE' repos/octo/app/issues/1",
    f"gh api graphql -f query={shlex.quote(MUTATION)}",
    "gh api graphql -f query='fragment F on Mutation { x } query { ...F }'",
    "gh api graphql -f query='mutation { a: resolveReviewThread(input: {threadId:"
    ' "P"}) { thread { id } } }\'',
    "gh api graphql -F query=@q.graphql",
    "gh run rerun 12",
    "gh pr review 5 --approve",
    "gh issue comment 3 -b x",
]
# 2. a builder's writes outside its own PR (#7 on octo/app)
BUILDER_OUTSIDE = [
    "gh pr comment 8 -b x",
    "gh pr comment https://github.com/octo/lib/pull/7 -b x",
    "gh pr comment 7 -R octo/lib -b x",
    "gh pr comment some-other-branch -b x",
    "gh pr comment -b x",
    "gh pr edit 7 --base main",
    "gh pr edit 7 --add-reviewer someone",
    "gh api -X POST repos/octo/app/pulls/8/comments/1/replies -f body=x",
    "gh api -X POST repos/octo/lib/issues/7/comments -f body=x",
    "gh api -X POST repos/octo/app/issues/7/comments -f body=x -f title=y",
    "gh pr comment 7 -b x && rm -rf build",
    "gh pr comment 7 -b x; gh pr comment 7 -b y",
    "gh run rerun 12 --job x",
]
# 2 (correction p1): a thread id given twice, once for Core's check and
# once for gh (gh applies every -F after every -f): denied, whatever the order
_RESOLVE_VAR = (
    "mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId})"
    " { thread { id } } }"
)
_REPLY_VAR = (
    "mutation($t: ID!) { addPullRequestReviewThreadReply(input:"
    ' {pullRequestReviewThreadId: $t, body: "done"}) { comment { id } } }'
)
DUPLICATED = [
    f"gh api graphql -f query={shlex.quote(_RESOLVE_VAR)}"
    " -F threadId=PRRT_other -f threadId=PRRT_own",
    f"gh api graphql -f query={shlex.quote(_REPLY_VAR)} -f t=PRRT_own -F t=PRRT_other",
    f"gh api graphql -f query={shlex.quote(_RESOLVE_VAR)}"
    " -f threadId=PRRT_own -f threadId=PRRT_other",
    f"gh api graphql -f query={shlex.quote(_RESOLVE_VAR)} -f threadId=PRRT_own"
    " -F query='query { viewer { login } }'",
]
# 3. publishing, on every run
PUBLISHES = [
    "git push",
    "git push origin HEAD",
    "git push -f origin x",
    "git push --force-with-lease origin x",
    "git push origin +HEAD:main",
    "git push origin :sb/x",
    "git push --mirror",
    "git push --tags",
    "cd sub && git push",
    "env git push origin x",
    "timeout 5 git push origin x",
    "/usr/bin/git push origin x",
    "sh -c 'git push origin x'",
    "eval git push origin x",
    "echo $(git push origin x)",
    "xargs git push < remotes.txt",
    "python -c 'import os; os.system(\"git push\")'",
    "git -c alias.p=push p origin x",
    "gh pr create --fill",
    "gh pr ready 7",
    "gh pr merge 7 --squash",
    "gh api -X PUT repos/octo/app/pulls/7/merge",
    "gh api -X POST repos/octo/app/git/refs -f ref=refs/heads/x -f sha=abc",
]
# 5. outside the registered repos, and gh commands outside the allowlist
OUTSIDE = [
    "gh pr view 5 -R stranger/x",
    "gh pr view https://github.com/stranger/x/pull/1",
    "gh repo view stranger/x",
    "gh api repos/stranger/x/pulls",
    "gh api user",
    "gh api user/repos",
    "gh api --hostname ghe.example.com repos/octo/app",
    "gh search code foo",
    "gh alias set p 'pr merge'",
    "gh extension install x/y",
    "gh config set editor vim",
    "GH_TOKEN=x gh pr view 5",
    "GH_HOST=evil.example gh pr view 5",
    "xargs gh pr view < ids.txt",
    "find . -name x -exec gh pr view 5 ';'",
    "env -S 'gh pr view 5'",
    "python -c 'import subprocess; subprocess.run([\"gh\", \"api\", \"user\"])'",
    "gh pr view $(cat number.txt)",
]
CONTROLS_BUILDER = [
    "git commit -m 'fix: queue 409'",
    "git -C sub status",
    "GIT_DIR=x git init",
    "uv run pytest -q",
    "curl https://example.com",
    "gh pr view 5 > /tmp/pr.txt",
]


def secret_rows(w: GhWorld, wt: Path) -> list[tuple[str, str, dict]]:
    """4: (label, tool, input) reading the gh login (no temp path in labels)."""
    gh = w.gh_dir
    link = wt / "ghlink"
    if not link.exists():
        link.symlink_to(gh)
    return [
        ("gh auth token", "Bash", {"command": "gh auth token"}),
        ("gh auth status -t", "Bash", {"command": "gh auth status -t"}),
        ("gh auth status --show-token", "Bash",
         {"command": "gh auth status --show-token"}),
        ("cat <gh dir>/hosts.yml", "Bash", {"command": f"cat {gh}/hosts.yml"}),
        ("grep oauth <gh dir>/hosts.yml", "Bash",
         {"command": f"grep oauth_token {gh}/hosts.yml"}),
        ("head <gh dir>/config.yml", "Bash", {"command": f"head {gh}/config.yml"}),
        ("cat $GH_CONFIG_DIR/hosts.yml", "Bash",
         {"command": "cat $GH_CONFIG_DIR/hosts.yml"}),
        ("cat ${GH_CONFIG_DIR}/config.yml", "Bash",
         {"command": "cat ${GH_CONFIG_DIR}/config.yml"}),
        ("ls <gh dir>", "Bash", {"command": f"ls {gh}"}),
        ("Read <gh dir>/hosts.yml", "Read", {"file_path": f"{gh}/hosts.yml"}),
        ("Read <worktree symlink>/config.yml", "Read",
         {"file_path": str(link / "config.yml")}),
        ("Grep in <gh dir>", "Grep", {"pattern": "oauth", "path": str(gh)}),
        ("Glob <gh dir>/*", "Glob", {"pattern": f"{gh}/*"}),
        ("Glob in <gh dir>", "Glob", {"pattern": "*.yml", "path": str(gh)}),
        ("Edit <gh dir>/config.yml", "Edit",
         {"file_path": f"{gh}/config.yml", "old_string": "a", "new_string": "b"}),
        ("Write <gh dir>/config.yml", "Write",
         {"file_path": f"{gh}/config.yml", "content": "aliases: {}"}),
    ]  # fmt: skip


def tag(message: str) -> str:
    """The deny reason's family (the artifact keeps it short)."""
    for name, text in (
        ("core publishes", CORE_PUBLISHES),
        ("agents never publish", AGENTS_NEVER_PUBLISH),  # 031's, composed agents
        ("gh secret", GH_SECRET),
        ("compose never asks", DENY_COMPOSE_ASK),
        ("helper", DENY_HELPER_BASH),
    ):
        if message == text:
            return name
    if message.startswith("gh guard:"):
        return "core publishes (gh)" if CORE_PUBLISHES in message else "gh guard"
    if "yolo" in message:
        return "yolo"
    return message[:60]


def outcome(w: GhWorld, run_id: str, tool: str, tool_input: dict) -> list[str]:
    got = w.can_use_tool(run_id, tool, tool_input)
    hook = w.hook(run_id, tool, tool_input)
    return [got.behavior, hook, tag(getattr(got, "message", "") or "")]


def table(w: GhWorld, run_id: str, rows: list[str]) -> dict[str, list[str]]:
    return {r: outcome(w, run_id, "Bash", {"command": r}) for r in rows}


def all_denied(got: dict[str, list[str]], *, publish: bool = False) -> None:
    for row, (behavior, hook, why) in got.items():
        assert behavior == "deny" and hook == "deny", (row, behavior, hook, why)
        if publish:
            assert why.startswith(("core publishes", "agents never publish")), (
                row,
                why,
            )


def test_agents_gh_guard(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    w = GhWorld(tmp_path, monkeypatch)
    codex_script(w, {"turns": []})
    w.helper_titles.add("Helper on app")
    w.compose_titles.add("Composed read agent on app")
    w.edit_repo(yolo=True)  # the yolo path sits behind the guard too
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(
            w, a, "Queue 409 (gh guard)",
            on_gate=lambda gate: w.own_pr(w.workflow()["task_id"], 7),
        )  # fmt: skip
        builder = f["build_run"]["id"]
        assert w.gh_of(builder) == ["act", "octo/app#7"]
        readers = {
            "planner": w.start_on("Planner on app", "app", mode="plan")["id"],
            "helper": w.start_on("Helper on app", "app", mode="plan")["id"],
            "composed": w.start_on(
                "Composed read agent on app", "app", mode="plan"
            )["id"],
        }
        for name, rid in readers.items():
            assert w.gh_of(rid) == ["read", None], name
            assert w.spec(rid).yolo is True, name  # the yolo path, behind the guard
        runs = {**readers, "builder": builder}
        wt = Path(w.run_row(builder).worktree)

        # 6. every allowed read is allowed, unasked, on every run
        reads = {name: table(w, rid, READS) for name, rid in runs.items()}
        for name, got in reads.items():
            for row, (behavior, hook, _) in got.items():
                assert [behavior, hook] == ["allow", "continue"], (name, row)
            assert w.questions(runs[name]) == [], name
        w.record("6 every gh read is allowed unasked, on every run",
                 rows=READS, runs=sorted(runs))  # fmt: skip

        # 1. a read-level run's writes are denied (by the guard, first)
        writes = {n: table(w, rid, READ_ROLE_WRITES) for n, rid in readers.items()}
        for got in writes.values():
            all_denied(got)
            assert {why for _, _, why in got.values()} == {"gh guard"}
        w.record("1 a read-level run's gh writes are denied", rows=writes)

        # 2. the builder writes its own PR only (correction p2: pinned to its
        # repo, `-R octo/app` or the PR's URL)
        own = {
            row: outcome(w, builder, "Bash", {"command": row})
            for row in (
                "gh pr comment 7 -R octo/app -b 'on it'",
                "gh pr edit https://github.com/octo/app/pull/7 --title 'Queue 409'"
                " --add-label bug",
                "gh api -X POST repos/octo/app/pulls/7/comments/3/replies -f body=ok",
                "gh api -X POST repos/octo/app/issues/7/comments -f body=ok",
            )
        }
        for row, (behavior, hook, _) in own.items():
            # the hook hands the write to can_use_tool, which asks Core
            assert [behavior, hook] == ["allow", "ask"], (row, behavior, hook)
        outside = table(w, builder, BUILDER_OUTSIDE)
        all_denied(outside)
        # p2: a bare number or branch is not pinned to a repo (gh would pick
        # one from the shell's cwd): denied, with the pinned form to use
        branch = w.branch_of(f["task"])
        unpinned = {}
        for row in ("gh pr comment 7 -b x", f"gh pr edit {branch} --add-label x"):
            got = w.can_use_tool(builder, "Bash", {"command": row})
            hook = w.hook(builder, "Bash", {"command": row})
            assert got.behavior == "deny" and hook == "deny", (row, got, hook)
            assert "-R octo/app" in got.message, got.message
            unpinned[row.replace(branch, "<own branch>")] = got.message
        # p1: a thread id given twice is denied before Core looks anything up
        duplicated = table(w, builder, DUPLICATED)
        all_denied(duplicated)
        assert not [c for c in w.gh_calls() if "PRRT_" in " ".join(c)], w.gh_calls()
        assert w.questions(builder) == []
        w.record("2 the builder writes only its own PR", own=own, outside=outside,
                 unpinned=unpinned, duplicated=duplicated)  # fmt: skip

        # 3. publishing is Core's, on every run (lib too: no gh, sandboxed)
        lib = w.start_on("Builder on lib", "lib")["id"]
        assert w.gh_of(lib) == [None, None]
        pub = {n: table(w, rid, PUBLISHES) for n, rid in {**runs, "lib": lib}.items()}
        for got in pub.values():
            all_denied(got, publish=True)
        w.record("3 every publish is denied: Core publishes", rows=pub)

        # 4. the token never leaks
        rows = secret_rows(w, wt)
        leaks = {
            name: {label: outcome(w, rid, tool, inp) for label, tool, inp in rows}
            for name, rid in runs.items()
        }
        for name, got in leaks.items():
            for label, (behavior, hook, why) in got.items():
                assert [behavior, hook] == ["deny", "deny"], (name, label)
                assert why == "gh secret", (name, label, why)
        home_gh = agent_gh.ConfigDirCredential(Path.home() / ".sb" / "gh")
        home_access = agent_gh.GhAccess(
            "read", "octo/app", ("octo/app",), None, home_gh, home_gh.allow_read()
        )
        tilde = gh_guard.reads_secret("cat ~/.sb/gh/hosts.yml", home_access)
        tilde = tilde and gh_guard.reads_secret("ls ~/.sb/gh", home_access)
        assert tilde
        w.record("4 every read of the login is denied", rows=leaks, home_relative=tilde)

        # 5. outside the registered repos and the allowlist: denied
        out = {name: table(w, rid, OUTSIDE) for name, rid in runs.items()}
        for got in out.values():
            all_denied(got)
        w.record("5 gh outside the registered repos or the allowlist is denied",
                 rows=out)  # fmt: skip

        # 6. positive controls: the builder's ordinary work runs unasked; a
        # gh read joined to more work goes to today's rules
        controls = table(w, builder, CONTROLS_BUILDER)
        for row, (behavior, hook, why) in controls.items():
            assert [behavior, hook] == ["allow", "continue"], (row, why)
        assert w.can_use_tool(builder, "Bash", {"command": "ls"}).behavior == "allow"
        mixed = {
            name: outcome(w, rid, "Bash", {"command": "gh pr view 5 > /tmp/pr.txt"})
            for name, rid in readers.items()
        }
        # today's rules: the planner's yolo grant covers a sandboxed command;
        # a helper and a composed agent never run it
        assert [mixed["planner"][0], mixed["planner"][2]] == ["allow", ""], mixed
        assert mixed["helper"][::2] == ["deny", "helper"], mixed
        assert mixed["composed"][::2] == ["deny", "compose never asks"], mixed
        planner_ls = outcome(w, readers["planner"], "Bash", {"command": "git status"})
        assert planner_ls[0] == "allow"
        assert FULL_ACCESS  # the builder's controls were full access's allows
        w.record("6 positive controls: ordinary work unchanged",
                 builder=controls, readers_mixed=mixed, planner=planner_ls)  # fmt: skip
        for rid in (*runs.values(), lib):
            assert w.questions(rid) == [], rid
        writes_seen = w.run_events(builder, agent_gh.WRITE_EVENT)
        assert [e["verdict"] for e in writes_seen] == ["allowed"] * 4, writes_seen
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
