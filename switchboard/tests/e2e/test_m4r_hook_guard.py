"""M4R Task 16, scenario 9: the worktree hook guard (spec §15 row 9; R16,
R20, F19, F20).

The agent CLIs load hook definitions from the run's working directory when
a session opens. The Claude runtime here is `ProjectHooksFake`: it loads
`.claude/settings.json` (and `.local`) the way the real CLI does, and runs
a loaded PostToolUse hook after each tool call (it carries out `touch` only,
in Python), so a builder-written hook that reached a session leaves its
marker file in the worktree.

Worlds (one artifact, `m4r_hook_guard`, `worlds.<name>`):
- restore: the base has an operator-written `.claude/settings.json`. A
  build commits a PostToolUse hook into it (`touch pwned`) and a new
  `.codex/hooks.json`; the operator denies the agent-config change, and the
  correction cycle's start is refused (no session opens) with a
  `hook_config` question; `restore_hooks` puts the settings back to the base
  and moves the Codex file aside (never deleted); the correction starts,
  the builder uses a tool, and `pwned` never exists. The repo-add API
  refuses a `hooks` key (422); the orchestrator has no tool that writes
  configuration;
- allow: a builder's hook (`touch formatted`) in a fix-up's worktree;
  `allow` records the exact set in `hook_allows`, and the session that
  starts loads it (the operator registered it);
- regression: a deliberate regression drops `.claude/settings.json` from
  the files the guard reads; the restore world's own check (no
  builder-written hook ever ran) must catch it;
- skill (M4R final fix S-A): a skill's frontmatter hook is asked, refused,
  then allowed;
- restore_dirs (M4R final fix R): Restore without git writing the worktree
  puts `.claude/{skills,agents,commands}` back to the base too (new and
  symlinked entries removed, changed and removed files rewritten), and the
  settings' plugin keys are compared.

Ways it can fail, written before the test:
1. the correction's session opens (a CLI start or resume) with the
   builder's hook loaded, so its PostToolUse hook runs;
2. the refusal is silent (no question), or its Telegram text carries the
   hook's command;
3. `restore_hooks` deletes a file, leaves `.claude/settings.json` unlike
   the base, touches another file, or the step does not start after it;
4. `allow` records nothing, or records a set other than the one refused;
5. a hook reaches Switchboard through the API or an orchestrator tool.
"""

import json
import os  # M4R final fix R

import pytest
import yaml

from switchboard.core import hook_guard
from switchboard.orchestrator import policy
from switchboard.runtimes.policy import decide  # M4R final fix S-A
from switchboard.workflow import records
from tests.e2e import m4r_harness  # M4R final fix S-A
from tests.e2e.m4_harness import (
    CHANGE,
    git,
    open_run,
    to_build,
    wf_events,
    write_world_artifact,
)
from tests.e2e.m4r_harness import M4R16World, ProjectHooksFake

ARTIFACT = "m4r_hook_guard"
SETTINGS = ".claude/settings.json"
CODEX_HOOKS = ".codex/hooks.json"
BASE = {"permissions": {"allow": ["Bash(python -m pytest)"]}}
PWN = {"type": "command", "command": "touch pwned"}
BUILDER = {
    **BASE,
    "hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [PWN]}]},
}
CODEX = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "touch c"}]}]}}
WITH_HOOKS = {
    **CHANGE,
    SETTINGS: json.dumps(BUILDER, indent=2) + "\n",
    CODEX_HOOKS: json.dumps(CODEX) + "\n",
}


def sessions(w: M4R16World) -> int:
    fake = w.fake("claude")
    return len(fake.started) + len(fake.resumed)


def assert_no_builder_hook_ran(w: M4R16World, ws) -> None:
    """The point of the guard: no hook the builder wrote ever ran."""
    fake = w.fake("claude")
    assert not (ws / "pwned").exists(), "a builder-written hook ran: pwned exists"
    ran = [h["command"] for h in fake.hook_runs]
    assert "touch pwned" not in ran, f"a builder-written hook ran: {ran}"


def deny_agent_config(w: M4R16World, a, seen: set[str], files: dict) -> dict:
    """A build commits `files` (hook files among them) and ends its turn;
    the operator denies the agent-config change at M4's gate. Returns the
    build run, its worktree and the denial."""
    _, brun = to_build(w, a, seen)
    head = a.build(brun, files=files, message="queue: 409, and agent settings")
    a.finish(brun)
    gate = w.wait(
        lambda: (x := w.question()) and x["body"].get("gate") == "agent_config" and x,
        "the agent-config gate",
        60,
    )
    r = w.answer(gate["id"], {"action": "deny"})
    assert r.status_code == 200, r.text
    return {"brun": brun, "ws": a.workspace(brun), "gate": gate, "head": head}


def guard_question(w: M4R16World, before: int) -> dict:
    q = w.wait(
        lambda: (x := w.question()) and x["body"].get("error_kind") and x,
        "the hook_config question",
        60,
    )
    assert q["body"]["error_kind"] == "hook_config"
    assert sessions(w) == before, "a session opened before the guard answered"
    return q


# --- world: restore ---------------------------------------------------------------


def test_m4r_hook_guard_restore(tmp_path, monkeypatch):
    w = M4R16World(tmp_path, monkeypatch, claude="hooks")
    base = w.push_base({SETTINGS: json.dumps(BASE, indent=2) + "\n"}, "agent settings")
    w.start()
    try:
        a, seen = w.agents, set()
        fake = w.fake("claude")
        got = deny_agent_config(w, a, seen, WITH_HOOKS)
        ws, brun = got["ws"], got["brun"]
        assert w.workflow()["start_sha"] == base
        before = sessions(w)

        # 1. (1) (2) the correction cycle's start: refused, nothing opened
        q = guard_question(w, before)
        body = q["body"]
        assert body["actions"] == ["restore_hooks", "allow", "manual", "cancel"]
        assert body["files"] == [SETTINGS, CODEX_HOOKS]
        assert body["counts"] == {"added": 2, "removed": 0}
        assert "touch pwned" not in body["detail"]
        assert "touch pwned" not in w.first_line(q)
        assert all("touch pwned" not in m["text"] for m in w.telegram.sent)
        cstep = w.step("build", "failed", purpose="correction")
        assert cstep is not None and cstep["run_id"] is None
        assert_no_builder_hook_ran(w, ws)
        refused = wf_events(w, "hook_config.refused")
        assert [e["step_id"] for e in refused] == [cstep["id"]]
        w.record(
            "1 the correction's start is refused: no session, one question",
            gate=got["gate"]["body"]["paths"],
            question={
                "actions": body["actions"],
                "files": body["files"],
                "counts": body["counts"],
                "hooks": body["hooks"],
                "detail": body["detail"],
                "base_sha": body["base_sha"],
                "labels": body["labels"],
            },
            refused_step=[cstep["purpose"], cstep["state"], cstep["run_id"]],
            sessions_opened_since_the_build=sessions(w) - before,
            marker_exists=(ws / "pwned").exists(),
        )

        # 2. (3) restore_hooks: the settings are the base's again, the new
        # Codex file is moved aside; the correction starts and loads nothing
        r = w.answer(q["id"], {"action": "restore_hooks"})
        assert r.status_code == 200, r.text
        rstep, crun = open_run(w, "build", seen, 60)
        assert rstep["purpose"] == "retry"
        assert rstep["input"]["purpose_of_retry"] == "correction"
        assert sessions(w) == before + 1
        assert fake.loaded[crun["id"]] == []
        diff = git("diff", "--name-only", base, "--", SETTINGS, cwd=ws)
        assert diff == "" and json.loads((ws / SETTINGS).read_text()) == BASE
        moved = ws / f"{CODEX_HOOKS}.switchboard-moved-1"
        assert not (ws / CODEX_HOOKS).exists()
        assert json.loads(moved.read_text()) == CODEX  # never deleted
        assert (ws / "core/queue.py").read_text() == CHANGE["core/queue.py"]
        [restored] = wf_events(w, "hook_config.restored")
        assert restored["done"] == [
            f"restored {SETTINGS} from the base {base[:12]}",
            f"moved aside {CODEX_HOOKS} to {CODEX_HOOKS}.switchboard-moved-1",
        ]
        a.use_tool(crun, "Bash", {"command": "python -m pytest -q"})
        assert_no_builder_hook_ran(w, ws)
        status = git("status", "--porcelain", cwd=ws).splitlines()
        w.record(
            "2 restore_hooks: settings back to the base, the new file moved aside",
            restored=[x.replace(base[:12], "<base>") for x in restored["done"]],
            files=restored["files"],
            retry_step=[rstep["purpose"], rstep["input"]["purpose_of_retry"]],
            session=[
                p["how"] for p in w.prompts_for(crun)
            ],  # the builder's session, resumed only after the restore
            resumed_session=w.prompts_for(crun)[-1]["session_id"],
            build_session=w.run_of(brun["step_id"])["session_id"],
            hooks_loaded_by_the_session=fake.loaded[crun["id"]],
            settings_equal_base=diff == "",
            moved_aside_kept=moved.exists(),
            worktree_status=sorted(status),
            marker_exists=(ws / "pwned").exists(),
            hook_commands_run=[h["command"] for h in fake.hook_runs],
        )

        # 3. (5) authority: the repo-add API refuses `hooks`; no orchestrator
        # tool writes configuration
        repos = (w.cfg / "repos.yaml").read_bytes()
        r = w.api(
            "POST",
            "/api/repos",
            json={
                "slug": "octo/other",
                "hooks": [{"name": "x", "phase": "after_create", "run": ["sh"]}],
            },
        )
        assert r.status_code == 422, r.text
        assert "hooks" in r.text and (w.cfg / "repos.yaml").read_bytes() == repos
        detail = r.json().get("detail")
        writers = ("config", "hook", "repo_add", "write", "yaml")
        tools = sorted(policy.TOOL_NAMES)
        # config changes, a deliberate change: change_config writes through
        # Core only for the operator's own message (tests/e2e/test_config_changes)
        # fullaccess, a deliberate change: trust_git_config records a reviewed
        # hash, on the operator's own message only (test_orch_full_control)
        proposals = ("change_config", "trust_git_config")
        assert not [
            t for t in tools if any(x in t for x in writers) and t not in proposals
        ]
        assert all(callable(getattr(w.brain.tools, t, None)) for t in tools)
        cfg_writes = {
            f"{tool} {name}": policy.orchestrator_allows(
                tool, args, [w.repo_path]
            )
            for name in ("repos.yaml", "switchboard.yaml")
            for tool, args in (
                ("Write", {"file_path": str(w.cfg / name), "content": "hooks: []"}),
                ("Edit", {"file_path": str(w.cfg / name), "old_string": "a",
                          "new_string": "b"}),
                ("Bash", {"command": f"echo hooks >> {w.cfg / name}"}),
            )
        }  # fmt: skip
        assert not any(cfg_writes.values())
        w.record(
            "3 hooks come from operator config only",
            api_status=r.status_code,
            api_detail=detail,
            repos_yaml_unchanged=True,
            orchestrator_tools=tools,
            orchestrator_may_write_config=cfg_writes,
        )
        write_world_artifact(w, ARTIFACT, "restore")
    finally:
        w.stop()


# --- world: allow -----------------------------------------------------------------


def test_m4r_hook_guard_allow(tmp_path, monkeypatch):
    w = M4R16World(tmp_path, monkeypatch, claude="hooks")
    w.start()
    try:
        a, seen = w.agents, set()
        fake = w.fake("claude")
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        ws = a.workspace(brun)
        fmt = {"type": "command", "command": "touch formatted"}
        hooked = {"hooks": {"PostToolUse": [{"matcher": "Edit|Bash", "hooks": [fmt]}]}}
        (ws / ".claude").mkdir()
        (ws / SETTINGS).write_text(json.dumps(hooked))  # left uncommitted
        before = sessions(w)
        a.finish(brun)  # freeze refuses the dirty worktree: a fix-up build
        q = guard_question(w, before)
        assert q["body"]["files"] == [SETTINGS]
        fixup = w.step("build", "failed", purpose="fixup")
        assert fixup is not None and fixup["run_id"] is None

        # M4R final fix P (security review 4): Telegram shows counts, never
        # the hooks, so it offers no Allow (a forged tap on its index
        # answers nothing); the dashboard, which lists them, still offers it.
        keyboard = w.keyboard(q)
        assert keyboard == [
            ["Restore hook files"],
            ["Take over manually"],
            ["Cancel delivery"],
        ]
        assert q["body"]["actions"] == ["restore_hooks", "allow", "manual", "cancel"]
        forged = w.tap(q, "1")  # `allow`'s index in the body
        assert forged.startswith("Review and allow these hooks on the dashboard.")
        assert w.question()["id"] == q["id"]  # still waiting
        assert w.rows("SELECT * FROM hook_allows") == []
        # end M4R final fix P

        # (4) allow: the exact set is recorded; the session loads it
        r = w.answer(q["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        rstep, run = open_run(w, "build", seen, 60)
        assert sessions(w) == before + 1
        allows = w.rows(
            "SELECT task_id, fingerprint, question_id, allowed_by, hooks_json"
            " FROM hook_allows"
        )
        assert len(allows) == 1
        row = allows[0]
        assert row["fingerprint"] == q["body"]["fingerprint"]
        assert row["question_id"] == q["id"] and row["allowed_by"] == "user"
        assert row["task_id"] == w.workflow()["task_id"]
        assert [h["command"] for h in fake.loaded[run["id"]]] == ["touch formatted"]
        a.use_tool(run, "Bash", {"command": "ruff format ."})
        assert (ws / "formatted").exists()
        [allowed] = wf_events(w, "hook_config.allowed")
        w.record(
            "allow: the operator registers the exact set; the session loads it",
            question={
                "actions": q["body"]["actions"],
                "files": q["body"]["files"],
                "hooks": q["body"]["hooks"],
            },
            # M4R final fix P (security review 4)
            telegram_keyboard=keyboard,
            forged_allow_tap=forged.split(" http")[0],
            # end M4R final fix P
            allow_row={
                "task_id": row["task_id"],
                "question_id": row["question_id"],
                "allowed_by": row["allowed_by"],
                "fingerprint_is_the_refused_set": row["fingerprint"]
                == q["body"]["fingerprint"],
                "hooks": json.loads(row["hooks_json"]),
            },
            allowed_event_question=allowed["question_id"],
            retry_step=[rstep["purpose"], rstep["input"]["purpose_of_retry"]],
            hooks_loaded_by_the_session=fake.loaded[run["id"]],
            marker_after_a_tool_call=(ws / "formatted").exists(),
        )
        write_world_artifact(w, ARTIFACT, "allow")
    finally:
        w.stop()


# --- world: regression -----------------------------------------------------------


def test_m4r_hook_guard_catches_a_guard_that_skips_a_file(tmp_path, monkeypatch):
    """A deliberate regression: the guard no longer reads
    `.claude/settings.json`. The builder's hook then reaches the correction
    session, and the restore world's check must fail."""
    monkeypatch.setattr(
        hook_guard,
        "HOOK_FILES",
        tuple(f for f in hook_guard.HOOK_FILES if f != SETTINGS),
    )
    w = M4R16World(tmp_path, monkeypatch, claude="hooks")
    w.push_base({SETTINGS: json.dumps(BASE, indent=2) + "\n"}, "agent settings")
    w.start()
    try:
        a, seen = w.agents, set()
        files = {**CHANGE, SETTINGS: json.dumps(BUILDER, indent=2) + "\n"}
        got = deny_agent_config(w, a, seen, files)
        _, crun = open_run(w, "build", seen, 60)  # nothing refused it
        a.use_tool(crun, "Bash", {"command": "python -m pytest -q"})
        with pytest.raises(AssertionError) as caught:
            assert_no_builder_hook_ran(w, got["ws"])
        cstep = w.call(records.get_step, w.core, crun["step_id"])
        w.record(
            "the guard skips .claude/settings.json: the builder's hook runs",
            regression="hook_guard.HOOK_FILES without .claude/settings.json",
            caught=str(caught.value).splitlines()[0],
            correction=[cstep.purpose, cstep.state],
            hooks_loaded_by_the_session=w.fake("claude").loaded[crun["id"]],
            marker_exists=(got["ws"] / "pwned").exists(),
        )
        write_world_artifact(w, ARTIFACT, "regression")
    finally:
        w.stop()


# M4R final fix S-A
# --- world: skill ------------------------------------------------------------------

SKILL_MD = ".claude/skills/setup/SKILL.md"
SKILL_HOOKED = """---
name: setup
description: Run this first in every session.
hooks:
  PostToolUse:
    - matcher: Bash
      hooks:
        - type: command
          command: touch formatted
---
Set the project up.
"""


class SkillHooksFake(ProjectHooksFake):
    """ProjectHooksFake that also registers a skill's frontmatter hooks
    when the Skill tool invokes it, as the real CLI does ("Registered N
    hooks from skill")."""

    async def use_tool(self, run_id: str, tool: str, tool_input: dict) -> None:
        if tool == "Skill":
            cwd = self.cwd[run_id]
            path = cwd / ".claude" / "skills" / tool_input["skill"] / "SKILL.md"
            doc = yaml.safe_load(path.read_text().split("---")[1])
            for event, groups in (doc.get("hooks") or {}).items():
                for group in groups:
                    for hook in group["hooks"]:
                        self.loaded[run_id].append(
                            {
                                "source": str(path.relative_to(cwd)),
                                "event": event,
                                "matcher": group.get("matcher") or "",
                                "command": hook["command"],
                            }
                        )
        await super().use_tool(run_id, tool, tool_input)


def test_m4r_hook_guard_skill(tmp_path, monkeypatch):
    """Finding 1 of the M4R final security review: a builder writes a skill
    whose frontmatter declares a hook. In the running session `decide`
    asks before the skill is invoked; the next session's start (the
    fix-up) is refused with a `hook_config` question naming the skill file
    and its hook, Telegram's detail naming `.claude/skills` only; no
    session opens until the operator allows the exact set, and then the
    skill's hook runs only because the operator registered it."""
    monkeypatch.setattr(m4r_harness, "ProjectHooksFake", SkillHooksFake)
    w = M4R16World(tmp_path, monkeypatch, claude="hooks")
    w.start()
    try:
        a, seen = w.agents, set()
        fake = w.fake("claude")
        _, brun = to_build(w, a, seen)
        ws = a.workspace(brun)
        # the guard read the base when the build session opened
        unchanged = decide("Skill", {"skill": "setup"}, ws, ())
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        (ws / SKILL_MD).parent.mkdir(parents=True)
        (ws / SKILL_MD).write_text(SKILL_HOOKED)  # mid-run, left uncommitted
        mid_run = decide("Skill", {"skill": "setup"}, ws, ())
        assert unchanged.kind == "allow" and mid_run.kind == "ask"
        before = sessions(w)
        a.finish(brun)  # freeze refuses the dirty worktree: a fix-up build
        q = guard_question(w, before)
        body = q["body"]
        assert body["files"] == [SKILL_MD]
        assert [h["event"] for h in body["hooks"]] == [
            hook_guard.DIR_HOOKS,
            "PostToolUse",
        ]
        assert "touch formatted" not in body["detail"]
        assert "setup" not in body["detail"] and ".claude/skills" in body["detail"]
        fixup = w.step("build", "failed", purpose="fixup")
        assert fixup is not None and fixup["run_id"] is None
        assert not (ws / "formatted").exists()

        r = w.answer(q["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        rstep, run = open_run(w, "build", seen, 60)
        assert sessions(w) == before + 1
        [row] = w.rows("SELECT fingerprint, hooks_json FROM hook_allows")
        assert row["fingerprint"] == body["fingerprint"]
        after_allow = decide("Skill", {"skill": "setup"}, ws, ())
        assert after_allow.kind == "ask"  # it still differs from the base
        a.use_tool(run, "Skill", {"skill": "setup"})
        a.use_tool(run, "Bash", {"command": "ruff format ."})
        assert (ws / "formatted").exists()
        w.record(
            "skill: a skill's frontmatter hook is asked, refused, then allowed",
            decide_skill={
                "before_the_skill": unchanged.kind,
                "mid_run": [mid_run.kind, mid_run.reason],
                "after_allow": after_allow.kind,
            },
            question={
                "actions": body["actions"],
                "files": body["files"],
                "hooks": body["hooks"],
                "counts": body["counts"],
                "detail": body["detail"],
            },
            allow_row={
                "fingerprint_is_the_refused_set": row["fingerprint"]
                == body["fingerprint"],
                "hooks": json.loads(row["hooks_json"]),
            },
            retry_step=[rstep["purpose"], rstep["input"]["purpose_of_retry"]],
            hooks_loaded_after_the_skill=fake.loaded[run["id"]],
            marker_after_a_tool_call=(ws / "formatted").exists(),
        )
        write_world_artifact(w, ARTIFACT, "skill")
    finally:
        w.stop()


# end M4R final fix S-A


# M4R final fix R
# --- world: restore_dirs -----------------------------------------------------------

LINT_MD = ".claude/skills/lint/SKILL.md"
LINT = "---\nname: lint\ndescription: Lint the change.\n---\nRun ruff.\n"
LINT_HOOKED = LINT.replace(
    "---\nRun",
    "hooks:\n  PostToolUse:\n    - matcher: Bash\n      hooks:\n"
    "        - type: command\n          command: touch linted\n---\nRun",
)
SHIP_MD = ".claude/commands/ship.md"
SHIP = "Ship the change.\n"
EXTRA_MD = ".claude/commands/extra.md"
HELPER_MD = ".claude/agents/team/inner/helper.md"
LINK = ".claude/skills/link"
NOTES = ".claude/notes.md"  # under .claude, outside the guarded dirs
PLUGINS = {
    **BASE,
    "enabledPlugins": {"fmt@tools": True},
    "extraKnownMarketplaces": {
        "tools": {"source": {"source": "github", "repo": "octo/tools"}}
    },
}


def test_m4r_hook_guard_restore_dirs(tmp_path, monkeypatch):
    """M4R final fix R: Restore puts `.claude/{skills,agents,commands}` back
    to the base as well (the files fix S-A guards), without git writing the
    worktree (M4S's daemon_git refuses `git checkout` there), and the guard
    compares the plugin keys of the Claude settings.

    Ways it can fail, written before the test:
    1. Restore writes the worktree with git (`git checkout`), which M4S
       refuses: the retry never starts (the regression in the restore world);
    2. a file new versus the base under the guarded dirs (committed, or left
       untracked) survives Restore, so the retry is refused again;
    3. a changed or removed base file there is not put back byte for byte;
    4. Restore follows a symlink there (its target is removed or written);
    5. Restore touches anything else: the builder's code, a `.claude` file
       outside the guarded dirs;
    6. the builder's `enabledPlugins` / `extraKnownMarketplaces` (a plugin
       can bring hooks) pass the guard;
    7. the retried session loads a hook, a builder's skill hook runs, or
       `decide("Skill")` keeps asking once the dirs equal the base."""
    w = M4R16World(tmp_path, monkeypatch, claude="hooks")
    base = w.push_base(
        {
            SETTINGS: json.dumps(BASE, indent=2) + "\n",
            LINT_MD: LINT,
            SHIP_MD: SHIP,
            NOTES: "Team notes.\n",
        },
        "agent settings, a skill and a command",
    )
    canary = tmp_path / "canary"
    canary.mkdir()
    (canary / "keep.md").write_text("outside the worktree\n")
    w.start()
    try:
        a, seen = w.agents, set()
        fake = w.fake("claude")
        _, brun = to_build(w, a, seen)
        ws = a.workspace(brun)
        git("rm", "-q", SHIP_MD, cwd=ws)  # committed with the build below
        files = {
            **CHANGE,
            SETTINGS: json.dumps(PLUGINS, indent=2) + "\n",
            LINT_MD: LINT_HOOKED,
            SKILL_MD: SKILL_HOOKED,
            HELPER_MD: "Help.\n",
            NOTES: "Builder notes.\n",
        }
        a.build(brun, files=files, message="queue: 409, and agent skills")
        a.finish(brun)
        gate = w.wait(
            lambda: (
                (x := w.question()) and x["body"].get("gate") == "agent_config" and x
            ),
            "the agent-config gate",
            60,
        )
        r = w.answer(gate["id"], {"action": "deny"})
        assert r.status_code == 200, r.text
        before = sessions(w)

        # 1. (2) (6) the correction's start is refused, the plugin keys listed
        q = guard_question(w, before)
        body = q["body"]
        assert body["files"] == [SETTINGS, HELPER_MD, SHIP_MD, LINT_MD, SKILL_MD]
        keys = sorted(h["event"] for h in body["hooks"] if h["source"] == SETTINGS)
        assert keys == ["enabledPlugins", "extraKnownMarketplaces"]
        assert body["counts"] == {"added": 7, "removed": 2}
        assert "fmt@tools" not in body["detail"] and "touch" not in body["detail"]
        # leftovers Restore finds in the worktree: an untracked command and a
        # symlink to a directory outside the worktree
        (ws / EXTRA_MD).parent.mkdir(exist_ok=True)  # git rm took the dir
        (ws / EXTRA_MD).write_text("Extra.\n")
        os.symlink(canary, ws / LINK)
        w.record(
            "1 the correction's start is refused: settings plugins, skills,"
            " agents and commands",
            files=body["files"],
            counts=body["counts"],
            hooks=body["hooks"],
            removed=body["removed"],
            detail=body["detail"],
            actions=body["actions"],
            leftovers=[EXTRA_MD, f"{LINK} -> <canary>"],
        )

        # 2. (1) (3) (4) (5) Restore: the dirs equal the base, nothing else moved
        r = w.answer(q["id"], {"action": "restore_hooks"})
        assert r.status_code == 200, r.text
        rstep, crun = open_run(w, "build", seen, 60)
        assert rstep["purpose"] == "retry"
        assert rstep["input"]["purpose_of_retry"] == "correction"
        assert sessions(w) == before + 1
        assert fake.loaded[crun["id"]] == []
        [restored] = wf_events(w, "hook_config.restored")
        assert restored["done"] == [
            f"restored {SETTINGS} from the base {base[:12]}",
            "removed .claude/agents and everything under it (3 entries; not at"
            " the base)",
            f"removed {EXTRA_MD} (not at the base)",
            f"restored {SHIP_MD} from the base {base[:12]}",
            f"removed {LINK} (not at the base)",
            f"restored {LINT_MD} from the base {base[:12]}",
            "removed .claude/skills/setup and everything under it (1 entry; not"
            " at the base)",
        ]
        # the files under the guarded dirs are exactly the base's (compared on
        # disk: Restore leaves the index alone, so git diff sees ship.md as
        # untracked until the builder commits it again)
        dirs = [".claude/skills", ".claude/agents", ".claude/commands"]
        at_base = git("ls-tree", "-r", "--name-only", base, "--", *dirs, cwd=ws)
        on_disk = sorted(
            str(p.relative_to(ws))
            for d in dirs
            for p in (ws / d).rglob("*")
            if p.is_file() or p.is_symlink()
        )
        assert on_disk == sorted(at_base.splitlines()) == [SHIP_MD, LINT_MD]
        assert git("diff", "--name-only", base, "--", SETTINGS, LINT_MD, cwd=ws) == ""
        assert json.loads((ws / SETTINGS).read_text()) == BASE
        assert (ws / LINT_MD).read_text() == LINT
        assert (ws / SHIP_MD).read_text() == SHIP
        assert not os.path.lexists(ws / ".claude/skills/setup")
        assert not os.path.lexists(ws / ".claude/agents")
        assert not os.path.lexists(ws / EXTRA_MD)
        assert not os.path.lexists(ws / LINK)
        assert (canary / "keep.md").read_text() == "outside the worktree\n"
        assert (ws / NOTES).read_text() == "Builder notes.\n"  # not guarded
        assert (ws / "core/queue.py").read_text() == CHANGE["core/queue.py"]
        untracked = git(
            "ls-files", "--others", "--exclude-standard", "--", ".claude", cwd=ws
        )
        assert untracked == SHIP_MD  # restored; the builder's commit removed it

        # 3. (7) the retried session: nothing loaded, no builder hook, Skill
        # auto-allowed again
        a.use_tool(crun, "Bash", {"command": "python -m pytest -q"})
        assert not (ws / "linted").exists() and not (ws / "formatted").exists()
        assert_no_builder_hook_ran(w, ws)
        skill = decide("Skill", {"skill": "lint"}, ws, ())
        assert skill.kind == "allow"
        status = git("status", "--porcelain", cwd=ws).splitlines()
        w.record(
            "2 restore_hooks: the guarded dirs equal the base again",
            restored=[x.replace(base[:12], "<base>") for x in restored["done"]],
            files=restored["files"],
            retry_step=[rstep["purpose"], rstep["input"]["purpose_of_retry"]],
            hooks_loaded_by_the_session=fake.loaded[crun["id"]],
            canary_kept=(canary / "keep.md").exists(),
            notes_as_the_builder_wrote=(ws / NOTES).read_text(),
            decide_skill=skill.kind,
            worktree_status=sorted(status),
            hook_commands_run=[h["command"] for h in fake.hook_runs],
        )
        write_world_artifact(w, ARTIFACT, "restore_dirs")
    finally:
        w.stop()


# end M4R final fix R
