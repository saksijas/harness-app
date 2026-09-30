"""Tests for :mod:`hermes_orchestrator.child_mix` (INFRA-557 slice 1).

Fixtures are schema-shaped after real transcripts read (read-only) from
``~/.claude-max-*/projects/**`` while building this module -- see that
module's docstring for the exact linkage this reproduces: an ``Agent``
tool_use in a parent transcript, its matching ``tool_result`` carrying
``toolUseResult.agentId``, the child's own transcript under
``<session>/subagents/agent-<agentId>.jsonl``, and a later
``<task-notification>`` delivering the child's result back into the
parent's context.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hermes_orchestrator import child_mix
from hermes_orchestrator.child_mix import (
    classify,
    collect_child_invocations,
    collect_send_message_calls,
    corpus_record,
    extract_result_text,
    extract_worktree_and_branch,
    find_result_delivery,
    follow_up_cost,
    measure_child,
    resolve_base_sha,
    run_child_mix,
    select_corpus,
    write_corpus,
)

NOW = datetime(2026, 9, 24, 12, 0, 0, tzinfo=UTC)
T0 = NOW - timedelta(hours=3)

PROJECT_REPO_NAMES = {"agent-orchestration": "hermes-orchestrator"}
CWD = "/Users/josystem/hermes-orchestrator-live"


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _usage(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
) -> dict:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write_5m + cache_write_1h,
        "cache_creation": {
            "ephemeral_5m_input_tokens": cache_write_5m,
            "ephemeral_1h_input_tokens": cache_write_1h,
        },
    }


def _assistant_text_line(
    *,
    request_id: str,
    at: datetime,
    model: str = "claude-sonnet-5",
    usage: dict,
    cwd: str | None = None,
) -> str:
    record = {
        "type": "assistant",
        "requestId": request_id,
        "timestamp": _iso(at),
        "message": {
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": usage,
        },
    }
    if cwd is not None:
        record["cwd"] = cwd
    return json.dumps(record)


def _agent_call_line(
    *,
    request_id: str,
    at: datetime,
    tool_use_id: str,
    description: str,
    prompt: str,
    subagent_type: str | None = None,
    model_override: str | None = None,
    cwd: str = CWD,
    usage: dict | None = None,
) -> str:
    tool_input: dict = {"description": description, "prompt": prompt}
    if subagent_type is not None:
        tool_input["subagent_type"] = subagent_type
    if model_override is not None:
        tool_input["model"] = model_override
    record = {
        "type": "assistant",
        "requestId": request_id,
        "timestamp": _iso(at),
        "cwd": cwd,
        "message": {
            "model": "claude-opus-5-5",
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "Agent",
                    "input": tool_input,
                }
            ],
            "usage": usage or _usage(input_tokens=5, output_tokens=1),
        },
    }
    return json.dumps(record)


def _send_message_line(
    *, request_id: str, at: datetime, tool_use_id: str, to: str, cwd: str = CWD
) -> str:
    record = {
        "type": "assistant",
        "requestId": request_id,
        "timestamp": _iso(at),
        "cwd": cwd,
        "message": {
            "model": "claude-opus-5-5",
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "SendMessage",
                    "input": {"to": to, "summary": "resume", "message": "continue"},
                }
            ],
            "usage": _usage(input_tokens=5, output_tokens=1),
        },
    }
    return json.dumps(record)


def _tool_result_line(
    *, tool_use_id: str, agent_id: str, at: datetime, description: str, prompt: str
) -> str:
    record = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "tool_use_id": tool_use_id,
                    "type": "tool_result",
                    "content": [
                        {"type": "text", "text": "Async agent launched successfully."}
                    ],
                }
            ],
        },
        "toolUseResult": {
            "isAsync": True,
            "status": "async_launched",
            "agentId": agent_id,
            "description": description,
            "resolvedModel": "claude-sonnet-5",
            "prompt": prompt,
        },
        "timestamp": _iso(at),
    }
    return json.dumps(record)


def _task_notification_line(
    *,
    agent_id: str,
    tool_use_id: str,
    at: datetime,
    status: str = "completed",
    result_text: str = "Done.",
) -> str:
    text = (
        "<task-notification>\n"
        f"<task-id>{agent_id}</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        f"<status>{status}</status>\n"
        f"<result>{result_text}</result>\n"
        "<usage><subagent_tokens>999</subagent_tokens><tool_uses>3</tool_uses>"
        "<duration_ms>1000</duration_ms></usage>\n"
        "</task-notification>"
    )
    record = {
        "type": "user",
        "message": {"role": "user", "content": text},
        "timestamp": _iso(at),
    }
    return json.dumps(record)


def _write(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


AGENT_ID_1 = "a1111111111111111"
AGENT_ID_2 = "b2222222222222222"


def _fixture(claude_home: Path) -> Path:
    """A parent transcript with two ``Agent`` calls (distinct agentIds),
    one ``SendMessage`` resume of the first child, and two linked child
    transcripts. Returns the parent transcript's path.

    Timeline (offsets from T0):
      0s    Agent call #1 (correction-flavored: "fix child" prompt)
      10s   child1 turn c1a
      40s   child1 turn c1b
      50s   task-notification: child1 completed
      55s   parent follow-up turn on child1 (before the next boundary)
      60s   Agent call #2 (Explore subagent_type)
      70s   child2 turn c2a
      80s   task-notification: child2 completed
      85s   parent follow-up turn on child2
      90s   SendMessage resuming child1 (the one resume)
    """

    profile = claude_home / ".claude-max-a"
    project_dir = profile / "projects" / "-Users-josystem-hermes-orchestrator"
    parent = project_dir / "d1b20230-parent-session.jsonl"

    prompt1 = (
        "You are the fix child for Linear issue INFRA-999. Work ONLY in "
        "the worktree /Users/josystem/hermes-orchestrator-issue-INFRA-999 "
        "(branch feature/infra-999-fix, HEAD deadbeef, clean)."
    )
    prompt2 = "Explore the admission path for INFRA-999 and report what you find."

    parent_lines = [
        _agent_call_line(
            request_id="p_agent1",
            at=T0,
            tool_use_id="toolu_AAA1",
            description="INFRA-999 critique fixes",
            prompt=prompt1,
            model_override="sonnet",
        ),
        _tool_result_line(
            tool_use_id="toolu_AAA1",
            agent_id=AGENT_ID_1,
            at=T0 + timedelta(seconds=1),
            description="INFRA-999 critique fixes",
            prompt=prompt1,
        ),
        _task_notification_line(
            agent_id=AGENT_ID_1,
            tool_use_id="toolu_AAA1",
            at=T0 + timedelta(seconds=50),
            result_text="Fixed the critique findings.",
        ),
        _assistant_text_line(
            request_id="p_follow1",
            at=T0 + timedelta(seconds=55),
            usage=_usage(input_tokens=10, output_tokens=5),
        ),
        _agent_call_line(
            request_id="p_agent2",
            at=T0 + timedelta(seconds=60),
            tool_use_id="toolu_BBB2",
            description="Map INFRA-999 admission path",
            prompt=prompt2,
            subagent_type="Explore",
        ),
        _tool_result_line(
            tool_use_id="toolu_BBB2",
            agent_id=AGENT_ID_2,
            at=T0 + timedelta(seconds=61),
            description="Map INFRA-999 admission path",
            prompt=prompt2,
        ),
        _task_notification_line(
            agent_id=AGENT_ID_2,
            tool_use_id="toolu_BBB2",
            at=T0 + timedelta(seconds=80),
            result_text="Admission path mapped.",
        ),
        _assistant_text_line(
            request_id="p_follow2",
            at=T0 + timedelta(seconds=85),
            usage=_usage(input_tokens=20, output_tokens=10),
        ),
        _send_message_line(
            request_id="p_sendmsg",
            at=T0 + timedelta(seconds=90),
            tool_use_id="toolu_CCC3",
            to=AGENT_ID_1,
        ),
    ]
    _write(parent, parent_lines)

    session_dir = parent.with_suffix("")
    child1 = session_dir / "subagents" / f"agent-{AGENT_ID_1}.jsonl"
    _write(
        child1,
        [
            _assistant_text_line(
                request_id="c1a",
                at=T0 + timedelta(seconds=10),
                usage=_usage(input_tokens=300, output_tokens=50, cache_write_5m=1000),
            ),
            _assistant_text_line(
                request_id="c1b",
                at=T0 + timedelta(seconds=40),
                usage=_usage(input_tokens=100, output_tokens=80, cache_read=900),
            ),
        ],
    )

    child2 = session_dir / "subagents" / f"agent-{AGENT_ID_2}.jsonl"
    _write(
        child2,
        [
            _assistant_text_line(
                request_id="c2a",
                at=T0 + timedelta(seconds=70),
                usage=_usage(input_tokens=200, output_tokens=40, cache_write_5m=500),
            ),
        ],
    )

    return parent


# --------------------------------------------------------------------
# Linkage
# --------------------------------------------------------------------


def test_collect_child_invocations_links_both_agent_calls(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    invocations = collect_child_invocations(
        parent, profile_alias="max-a", project_repo_names=PROJECT_REPO_NAMES
    )

    assert [inv.tool_use_id for inv in invocations] == ["toolu_AAA1", "toolu_BBB2"]
    assert [inv.agent_id for inv in invocations] == [AGENT_ID_1, AGENT_ID_2]
    assert invocations[0].subagent_type == "general-purpose"
    assert invocations[0].model_override == "sonnet"
    assert invocations[1].subagent_type == "Explore"
    assert invocations[1].model_override is None
    assert invocations[0].cwd == CWD
    assert invocations[0].project == "agent-orchestration"


def test_collect_child_invocations_unlinked_call_has_no_agent_id(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "home" / ".claude-max-a" / "projects" / "proj" / "s.jsonl"
    _write(
        parent,
        [
            _agent_call_line(
                request_id="p1",
                at=T0,
                tool_use_id="toolu_ORPHAN",
                description="never got a result",
                prompt="You are implementing a bounded fix.",
            )
        ],
    )
    invocations = collect_child_invocations(
        parent, profile_alias="max-a", project_repo_names={}
    )
    assert len(invocations) == 1
    assert invocations[0].agent_id is None


def test_child_transcript_path_matches_real_layout(tmp_path: Path) -> None:
    project = tmp_path / "home" / ".claude-max-a" / "projects" / "proj"
    parent = project / "s123.jsonl"
    expected = project / "s123" / "subagents" / "agent-abc.jsonl"
    assert child_mix.child_transcript_path(parent, "abc") == expected


def test_collect_send_message_calls_finds_the_resume(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    calls = collect_send_message_calls(parent)
    assert len(calls) == 1
    assert calls[0].to == AGENT_ID_1


# --------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------


def test_measure_child_sums_tokens_and_weighted_cost(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    child1 = child_mix.child_transcript_path(parent, AGENT_ID_1)

    metrics = measure_child(child1)
    assert metrics is not None
    assert metrics.model == "claude-sonnet-5"
    assert metrics.turns == 2
    assert metrics.in_tok == 400
    assert metrics.out_tok == 130
    assert metrics.cache_write == 1000
    assert metrics.cache_read == 900
    # c1a: 300*1 + 1000*1.25 + 50*5 = 1800; c1b: 100*1 + 900*0.1 + 80*5 = 590
    assert metrics.weighted_cost == 2390.0
    assert metrics.duration_seconds == 30.0


def test_measure_child_single_turn_has_zero_duration(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    child2 = child_mix.child_transcript_path(parent, AGENT_ID_2)

    metrics = measure_child(child2)
    assert metrics is not None
    assert metrics.turns == 1
    # 200*1 + 500*1.25 + 40*5 = 1025
    assert metrics.weighted_cost == 1025.0
    assert metrics.duration_seconds == 0.0


def test_measure_child_missing_transcript_is_none(tmp_path: Path) -> None:
    assert measure_child(tmp_path / "does-not-exist.jsonl") is None


# --------------------------------------------------------------------
# Result delivery / resume / follow-up cost
# --------------------------------------------------------------------


def test_find_result_delivery_finds_the_terminal_notification(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    delivery = find_result_delivery(parent, AGENT_ID_1)
    assert delivery is not None
    at, status = delivery
    assert status == "completed"
    assert at == (T0 + timedelta(seconds=50)).timestamp()


def test_extract_result_text_returns_the_childs_own_result(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    text = extract_result_text(parent, AGENT_ID_1)
    assert text == "Fixed the critique findings."


def test_find_result_delivery_missing_agent_is_none(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    assert find_result_delivery(parent, "never-launched") is None


def test_follow_up_cost_sums_only_the_window_between_result_and_next_boundary() -> None:
    turns = [
        _turn(at=0.0, in_tok=1),  # before the window
        _turn(at=5.0, in_tok=10, out=5),  # inside: 10*1 + 5*5 = 35
        _turn(at=15.0, in_tok=999),  # at/after the boundary: excluded
    ]
    cost = follow_up_cost(turns, boundary_ats=[0.0, 15.0], result_at=4.0)
    assert cost == 35.0


def test_follow_up_cost_open_ended_when_no_later_boundary() -> None:
    turns = [_turn(at=5.0, in_tok=10, out=5)]
    cost = follow_up_cost(turns, boundary_ats=[0.0], result_at=4.0)
    assert cost == 35.0


def _turn(*, at: float, in_tok: int = 0, out: int = 0):
    from hermes_orchestrator.token_census import Turn

    return Turn(
        session_key=("max-a", "s"),
        at=at,
        in_tok=in_tok,
        cw5=0,
        cw1h=0,
        cr=0,
        out=out,
        is_child=False,
        seat_role="other-session",
    )


# --------------------------------------------------------------------
# End-to-end record assembly (resume count + follow-up together)
# --------------------------------------------------------------------


def test_build_child_records_end_to_end(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    parent = _fixture(claude_home)

    records = child_mix.build_child_records(
        parent_transcripts=[("max-a", parent)],
        project_repo_names=PROJECT_REPO_NAMES,
        since_epoch=0.0,
    )
    assert len(records) == 2

    rec1, rec2 = records
    assert rec1.invocation.agent_id == AGENT_ID_1
    assert rec1.class_ == "correction"
    assert rec1.resume_count == 1
    assert rec1.metrics is not None and rec1.metrics.weighted_cost == 2390.0
    assert rec1.result_status == "completed"
    # follow-up window for child1: [T0+50s, T0+60s) -> the p_follow1 turn
    assert rec1.follow_up_cost == 10 * 1 + 5 * 5

    assert rec2.invocation.agent_id == AGENT_ID_2
    assert rec2.class_ == "inspection"
    assert rec2.resume_count == 0
    assert rec2.metrics is not None and rec2.metrics.weighted_cost == 1025.0
    # follow-up window for child2: [T0+80s, T0+90s) -> the p_follow2 turn
    assert rec2.follow_up_cost == 20 * 1 + 10 * 5


# --------------------------------------------------------------------
# Classifier -- one test per rule.
# --------------------------------------------------------------------


def test_classify_subagent_type_explore_is_inspection() -> None:
    assert classify("Explore", "Map something", "") == "inspection"


def test_classify_subagent_type_inspector_haiku_is_inspection() -> None:
    assert classify("inspector-haiku", "check status", "") == "inspection"


def test_classify_subagent_type_critic_opus_is_critique() -> None:
    assert classify("critic-opus", "review the diff", "") == "critique"


def test_classify_subagent_type_plan_and_planner_fable_are_planning() -> None:
    assert classify("Plan", "design the approach", "") == "planning"
    assert classify("planner-fable", "draft a plan", "") == "planning"


def test_classify_subagent_type_implementer_variants_are_implementation() -> None:
    assert classify("implementer-sonnet", "bounded change", "") == "implementation"
    assert classify("implementer-opus", "bounded change", "") == "implementation"


def test_classify_subagent_type_doc_and_statusline_are_other() -> None:
    assert classify("claude-code-guide", "how do hooks work", "") == "other"
    assert classify("statusline-setup", "configure statusline", "") == "other"


def test_classify_default_subagent_type_is_general_purpose() -> None:
    # empty/absent subagent_type defaults exactly like the harness's own
    # meta.json "agentType" default observed on real transcripts.
    assert classify("", "", "unrelated text with no keyword hits") == "other"


def test_classify_correction_beats_critique_for_fix_child_prompts() -> None:
    result = classify(
        "general-purpose",
        "INFRA-401 critique fixes",
        "You are the fix child for Linear issue INFRA-401.",
    )
    assert result == "correction"


def test_classify_correction_keywords_merge_conflict_and_reconcile() -> None:
    assert classify("general-purpose", "resolve the merge conflict", "") == "correction"
    assert classify("general-purpose", "reconcile the two branches", "") == "correction"
    assert classify("general-purpose", "INFRA-418 docs correction", "") == "correction"


def test_classify_critique_matches_readonly_pre_submission_reviewer() -> None:
    result = classify(
        "general-purpose",
        "INFRA-401 independent Fable critique",
        "You are an independent, bounded, READ-ONLY pre-submission critique "
        "reviewer for Linear issue INFRA-401.",
    )
    assert result == "critique"


def test_classify_planning_keyword_design_doc() -> None:
    assert (
        classify("general-purpose", "Slice G: INFRA-303 design doc", "propose a plan")
        == "planning"
    )


def test_classify_inspection_keyword_readonly_diagnosis() -> None:
    result = classify(
        "general-purpose",
        "380 diagnosis: trace Merger inbox delivery composition",
        "Read-only diagnosis for Linear issue INFRA-380.",
    )
    assert result == "inspection"


def test_classify_implementation_keyword_bounded_slice() -> None:
    result = classify(
        "general-purpose",
        "Slice D: reconnect dead-seat boundary",
        "You are implementing one bounded slice of Linear issue INFRA-303.",
    )
    assert result == "implementation"


def test_classify_fork_falls_through_to_keyword_rules() -> None:
    assert (
        classify("fork", "explore the codebase", "investigate this question")
        == "inspection"
    )


def test_classify_unmatched_is_other() -> None:
    assert classify("general-purpose", "", "nothing here matches any rule") == "other"


# --------------------------------------------------------------------
# Worktree/branch/sha extraction (replay corpus fields)
# --------------------------------------------------------------------


def test_extract_worktree_and_branch_from_a_real_shaped_prompt() -> None:
    prompt = (
        "You are the fix child for Linear issue INFRA-999. Work ONLY in "
        "the worktree /Users/josystem/hermes-orchestrator-issue-INFRA-999 "
        "(branch feature/infra-999-fix, HEAD deadbeef, clean)."
    )
    worktree, branch = extract_worktree_and_branch(prompt)
    assert worktree == "/Users/josystem/hermes-orchestrator-issue-INFRA-999"
    assert branch == "feature/infra-999-fix"


def test_extract_worktree_and_branch_absent_is_none() -> None:
    worktree, branch = extract_worktree_and_branch("Explore the codebase, read-only.")
    assert worktree is None
    assert branch is None


def test__looks_like_harness_repo_path_matches_substring() -> None:
    assert child_mix._looks_like_harness_repo_path(
        "/Users/josystem/hermes-orchestrator-issue-INFRA-999"
    )
    assert not child_mix._looks_like_harness_repo_path("/Users/josystem/jo-ai")
    assert not child_mix._looks_like_harness_repo_path(None)


def _git(args: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True, env=env
    )
    return result.stdout.strip()


def _commit_at(repo: Path, *, message: str, when: datetime) -> str:
    """A commit on ``repo``'s current branch, backdated (author AND
    committer date) to ``when``, so ``git rev-list --before=`` tests are
    deterministic instead of racing the wall clock."""

    iso = when.isoformat()
    env = {**os.environ, "GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso}
    marker = repo / f"{message.replace(' ', '_')}.txt"
    marker.write_text(f"{message}\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", message], repo, env=env)
    return _git(["rev-parse", "HEAD"], repo)


def test__origin_is_harness_repo_checks_remote_url(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(
        [
            "remote",
            "add",
            "origin",
            "git@github.com:Jo-Solutions-Engineering/harness.git",
        ],
        repo,
    )
    assert child_mix._origin_is_harness_repo(repo, timeout=5.0)


def test__origin_is_harness_repo_false_for_unrelated_remote(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["remote", "add", "origin", "https://example.com/unrelated/repo.git"], repo)
    assert not child_mix._origin_is_harness_repo(repo, timeout=5.0)


def test_resolve_base_sha_no_repo_root_is_none() -> None:
    base_sha, source = resolve_base_sha(
        cwd="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        worktree="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        branch="feature/x",
        at=0.0,
        repo_root=None,
    )
    assert (base_sha, source) == (None, "none")


def test_resolve_base_sha_repo_origin_not_harness_is_none(tmp_path: Path) -> None:
    # the path-text hint alone ("hermes-orchestrator" in the worktree
    # path) must never be trusted for git operations -- this repo's real
    # `origin` is an unrelated project.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    _git(["remote", "add", "origin", "https://example.com/unrelated/repo.git"], repo)
    _commit_at(repo, message="only", when=datetime(2026, 1, 1, tzinfo=UTC))

    base_sha, source = resolve_base_sha(
        cwd="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        worktree="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        branch=None,
        at=datetime(2026, 1, 2, tzinfo=UTC).timestamp(),
        repo_root=repo,
    )
    assert (base_sha, source) == (None, "none")


def _harness_bare_origin(tmp_path: Path) -> Path:
    """A bare 'origin' whose OWN path contains the harness origin hint
    (``Jo-Solutions-Engineering/harness``) -- a real local filesystem
    path, so ``git fetch``/``git clone``/``git rev-list`` against it
    actually work, while also satisfying ``_origin_is_harness_repo``'s
    substring check on a clone's ``origin`` remote URL."""

    bare = tmp_path / "Jo-Solutions-Engineering" / "harness"
    bare.parent.mkdir(parents=True)
    _git(["init", "-q", "--bare", str(bare)], tmp_path)
    return bare


def _init_pusher(tmp_path: Path) -> Path:
    pusher = tmp_path / "pusher"
    pusher.mkdir()
    _git(["init", "-q", "-b", "main"], pusher)
    _git(["config", "user.email", "t@example.com"], pusher)
    _git(["config", "user.name", "Test"], pusher)
    return pusher


def test_resolve_base_sha_branch_exists_uses_branch_commit_before_at(
    tmp_path: Path,
) -> None:
    bare = _harness_bare_origin(tmp_path)
    pusher = _init_pusher(tmp_path)
    _git(["remote", "add", "origin", str(bare)], pusher)

    t_main1 = datetime(2026, 1, 1, tzinfo=UTC)
    t_feature = datetime(2026, 1, 5, tzinfo=UTC)
    t_main2 = datetime(2026, 1, 10, tzinfo=UTC)

    _commit_at(pusher, message="main1", when=t_main1)
    _git(["push", "-q", "origin", "main"], pusher)

    # Clone BEFORE the feature branch exists on origin, so resolving
    # against it exercises resolve_base_sha's own best-effort
    # `origin/feature/*` fetch rather than something already local.
    repo_root = tmp_path / "local-checkout"
    _git(["clone", "-q", str(bare), str(repo_root)], tmp_path)

    _git(["checkout", "-q", "-b", "feature/infra-999-fix"], pusher)
    feature_sha = _commit_at(pusher, message="feature1", when=t_feature)
    _git(["push", "-q", "origin", "feature/infra-999-fix"], pusher)

    _git(["checkout", "-q", "main"], pusher)
    _commit_at(pusher, message="main2", when=t_main2)
    _git(["push", "-q", "origin", "main"], pusher)

    base_sha, source = resolve_base_sha(
        cwd="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        worktree="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        branch="feature/infra-999-fix",
        at=(t_feature + timedelta(hours=12)).timestamp(),
        repo_root=repo_root,
    )
    assert source == "branch"
    assert base_sha == feature_sha


def test_resolve_base_sha_branch_absent_falls_back_to_main_at_time(
    tmp_path: Path,
) -> None:
    bare = _harness_bare_origin(tmp_path)
    pusher = _init_pusher(tmp_path)
    _git(["remote", "add", "origin", str(bare)], pusher)

    t_main1 = datetime(2026, 1, 1, tzinfo=UTC)
    t_main2 = datetime(2026, 1, 10, tzinfo=UTC)
    _commit_at(pusher, message="main1", when=t_main1)
    _git(["push", "-q", "origin", "main"], pusher)
    main2_sha = _commit_at(pusher, message="main2", when=t_main2)
    _git(["push", "-q", "origin", "main"], pusher)

    repo_root = tmp_path / "local-checkout"
    _git(["clone", "-q", str(bare), str(repo_root)], tmp_path)

    # branch parsed from the prompt but never pushed to origin
    base_sha, source = resolve_base_sha(
        cwd="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        worktree="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        branch="feature/never-existed",
        at=(t_main2 + timedelta(hours=1)).timestamp(),
        repo_root=repo_root,
    )
    assert source == "main_at_time"
    assert base_sha == main2_sha

    # no branch parsed at all (e.g. an inspection-class prompt) takes the
    # same main_at_time path
    base_sha2, source2 = resolve_base_sha(
        cwd="/Users/josystem/hermes-orchestrator-issue-INFRA-999",
        worktree=None,
        branch=None,
        at=(t_main2 + timedelta(hours=1)).timestamp(),
        repo_root=repo_root,
    )
    assert source2 == "main_at_time"
    assert base_sha2 == main2_sha


def test_resolve_base_sha_non_harness_path_is_none(tmp_path: Path) -> None:
    bare = _harness_bare_origin(tmp_path)
    pusher = _init_pusher(tmp_path)
    _git(["remote", "add", "origin", str(bare)], pusher)
    _commit_at(pusher, message="main1", when=datetime(2026, 1, 1, tzinfo=UTC))
    _git(["push", "-q", "origin", "main"], pusher)

    repo_root = tmp_path / "local-checkout"
    _git(["clone", "-q", str(bare), str(repo_root)], tmp_path)

    base_sha, source = resolve_base_sha(
        cwd="/Users/josystem/some-other-repo",
        worktree=None,
        branch=None,
        at=datetime(2026, 1, 2, tzinfo=UTC).timestamp(),
        repo_root=repo_root,
    )
    assert (base_sha, source) == (None, "none")


# --------------------------------------------------------------------
# Replay corpus
# --------------------------------------------------------------------


def test_select_corpus_only_takes_completed_measured_children(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    records = child_mix.build_child_records(
        parent_transcripts=[("max-a", parent)],
        project_repo_names=PROJECT_REPO_NAMES,
        since_epoch=0.0,
    )
    selected = select_corpus(records, per_class=20)
    assert len(selected) == 2
    assert {r.class_ for r in selected} == {"correction", "inspection"}


def test_corpus_record_shape(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    records = child_mix.build_child_records(
        parent_transcripts=[("max-a", parent)],
        project_repo_names=PROJECT_REPO_NAMES,
        since_epoch=0.0,
    )
    correction = next(r for r in records if r.class_ == "correction")
    payload = corpus_record(correction, project_repo_names=PROJECT_REPO_NAMES)

    assert payload["class"] == "correction"
    assert payload["subagent_type"] == "general-purpose"
    # the requested override was "sonnet" (see _agent_call_line's
    # model_override="sonnet" in _fixture) -- model_used must carry the
    # child's own MEASURED model from its transcript, never that
    # override (INFRA-557 defect 2).
    assert correction.invocation.model_override == "sonnet"
    assert payload["model_used"] == "claude-sonnet-5"
    assert payload["model_used"] != correction.invocation.model_override
    assert "fix child for Linear issue INFRA-999" in payload["prompt"]
    assert payload["parent_cwd"] == CWD
    assert payload["worktree"] == "/Users/josystem/hermes-orchestrator-issue-INFRA-999"
    assert payload["branch"] == "feature/infra-999-fix"
    # no repo_root supplied (the default) -> base_sha resolution is
    # skipped entirely, never a live git/network call from a unit test.
    assert payload["base_sha"] is None
    assert payload["base_sha_source"] == "none"
    assert payload["result"] == "Fixed the critique findings."
    assert payload["metrics"]["weighted_cost"] == 2390.0
    assert payload["metrics"]["resume_count"] == 1


def test_write_corpus_writes_one_json_line_per_selected_record(tmp_path: Path) -> None:
    parent = _fixture(tmp_path / "home")
    records = child_mix.build_child_records(
        parent_transcripts=[("max-a", parent)],
        project_repo_names=PROJECT_REPO_NAMES,
        since_epoch=0.0,
    )
    out_path = tmp_path / "corpus" / "corpus.jsonl"
    count = write_corpus(
        records, out_path, project_repo_names=PROJECT_REPO_NAMES, per_class=20
    )
    assert count == 2
    lines = out_path.read_text().splitlines()
    assert len(lines) == 2
    for line in lines:
        payload = json.loads(line)
        assert set(payload) == {
            "class",
            "subagent_type",
            "model_used",
            "prompt",
            "parent_cwd",
            "worktree",
            "branch",
            "base_sha",
            "base_sha_source",
            "result",
            "metrics",
        }


# --------------------------------------------------------------------
# CLI end to end
# --------------------------------------------------------------------


def test_cli_end_to_end_on_a_tmp_claude_home(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    _fixture(claude_home)

    out_path = tmp_path / "usage" / "child-mix-latest.md"
    corpus_path = tmp_path / "corpus" / "infra557-corpus.jsonl"
    config_dir = tmp_path / "repo" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "projects.yaml").write_text(
        "projects:\n  agent-orchestration:\n    repo_path: .\n"
    )

    exit_code = child_mix.main(
        [
            "--days",
            "14",
            "--out",
            str(out_path),
            "--corpus-out",
            str(corpus_path),
            "--claude-home",
            str(claude_home),
            "--projects-config",
            str(config_dir / "projects.yaml"),
        ]
    )

    assert exit_code == 0
    assert out_path.exists()
    markdown = out_path.read_text()
    assert "# Child-task mix" in markdown
    assert "correction" in markdown
    assert "inspection" in markdown

    assert corpus_path.exists()
    corpus_lines = corpus_path.read_text().splitlines()
    assert len(corpus_lines) == 2


def test_run_child_mix_returns_the_same_result_used_to_render(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    _fixture(claude_home)
    out_path = tmp_path / "usage" / "child-mix-latest.md"

    result = run_child_mix(
        claude_home=claude_home,
        out_path=out_path,
        corpus_path=None,
        projects_config=tmp_path / "missing-config.yaml",
        window_days=14.0,
        now=NOW,
    )

    assert out_path.read_text() == child_mix.render_markdown(result)
    assert len(result.records) == 2
    assert result.other_count() == 0
