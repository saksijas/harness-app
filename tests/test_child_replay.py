"""Tests for the INFRA-557 slice 2 offline replay harness.

Every test here uses a fake :class:`~hermes_orchestrator.child_replay.Runner`
and, where a real repo is needed, a real temp git repo -- never the real
``claude`` binary and never a real ``--execute`` run against anything but
a throwaway temp repo. See child_replay.py's module docstring for why.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import child_replay as cr

# ---------------------------------------------------------------------
# Fixtures / helpers.
# ---------------------------------------------------------------------


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A real two-commit git repo: first commit has a.txt == "one" and a
    tests/test_a.py; second commit changes a.txt to "two"."""

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

    (repo / "a.txt").write_text("one\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("def test_ok():\n    assert True\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "first"], cwd=repo, check=True)
    first_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    (repo / "a.txt").write_text("two\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "second"], cwd=repo, check=True)
    second_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    return repo, first_sha, second_sha


class FakeRunner:
    """A :class:`~hermes_orchestrator.child_replay.Runner` that never
    shells out. Records every call it receives."""

    def __init__(
        self,
        *,
        result_text: str = "ok",
        input_tokens: int = 100,
        output_tokens: int = 50,
        turns: int = 2,
        raise_error: bool = False,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result_text = result_text
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._turns = turns
        self._raise_error = raise_error

    def run(self, *, model: str, prompt: str, cwd: Path) -> cr.RunnerResult:
        self.calls.append({"model": model, "prompt": prompt, "cwd": cwd})
        if self._raise_error:
            raise RuntimeError("boom")
        return cr.RunnerResult(
            result_text=self._result_text,
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            turns=self._turns,
        )


def _row(
    *,
    cls: str = "implementation",
    model_used: str = "claude-haiku-4-5",
    worktree: str | None = None,
    base_sha: str | None = None,
    prompt: str = "do the thing",
    weighted_cost: float = 1000.0,
) -> dict[str, Any]:
    return {
        "class": cls,
        "subagent_type": "implementer-sonnet",
        "model_used": model_used,
        "prompt": prompt,
        "parent_cwd": "/tmp/parent",
        "worktree": worktree,
        "branch": "feature/x" if worktree else None,
        "base_sha": base_sha,
        "result": "original result text",
        "metrics": {
            "weighted_cost": weighted_cost,
            "input_tokens": 500,
            "output_tokens": 100,
            "cache_tokens": 0,
            "turns": 3,
            "resumes": 0,
        },
    }


# ---------------------------------------------------------------------
# Corpus loading.
# ---------------------------------------------------------------------


def test_load_corpus_parses_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "corpus.jsonl"
    path.write_text(
        "\n".join(json.dumps(_row(cls=c)) for c in ["inspection", "implementation"])
        + "\n"
    )
    records = cr.load_corpus(path)
    assert [r.cls for r in records] == ["inspection", "implementation"]
    assert records[0].record_id != records[1].record_id


# ---------------------------------------------------------------------
# Plan mode: output + cost estimate.
# ---------------------------------------------------------------------


def test_plan_cost_estimate_scales_by_price_ratio() -> None:
    record = cr.parse_corpus_record(
        _row(model_used="claude-opus-5", weighted_cost=1000.0)
    )
    plans = cr.plan_replays([record], ["haiku", "sonnet", "opus"])
    by_model = {p.target_model: p for p in plans}

    assert by_model["opus"].estimated_weighted_cost == pytest.approx(1000.0)
    assert by_model["sonnet"].estimated_weighted_cost == pytest.approx(
        1000.0 * (2.00 / 5.00)
    )
    assert by_model["haiku"].estimated_weighted_cost == pytest.approx(
        1000.0 * (1.00 / 5.00)
    )

    text = cr.render_plan(plans)
    assert "opus" in text
    assert "haiku" in text
    assert "sonnet" in text
    assert "Grand total estimated weighted cost" in text


def test_plan_unrecognized_source_model_falls_back_to_ratio_one() -> None:
    record = cr.parse_corpus_record(
        _row(model_used="some-unknown-model", weighted_cost=200.0)
    )
    plans = cr.plan_replays([record], ["opus"])
    assert plans[0].estimated_weighted_cost == pytest.approx(200.0)


# ---------------------------------------------------------------------
# Caps: refuse before anything runs.
# ---------------------------------------------------------------------


def test_max_replays_cap_refuses_before_running(tmp_path: Path) -> None:
    record = cr.parse_corpus_record(_row(base_sha="deadbeef" * 5))
    plans = cr.plan_replays([record], ["haiku", "sonnet"])  # 2 plans
    runner = FakeRunner()
    with pytest.raises(cr.ReplayCapExceeded):
        cr.execute_replays(
            plans, runner=runner, out_path=tmp_path / "out.jsonl", max_replays=1
        )
    assert runner.calls == []


def test_budget_cap_refuses_before_running(tmp_path: Path) -> None:
    record = cr.parse_corpus_record(
        _row(base_sha="deadbeef" * 5, weighted_cost=1_000_000.0)
    )
    plans = cr.plan_replays([record], ["opus"])
    runner = FakeRunner()
    with pytest.raises(cr.ReplayBudgetExceeded):
        cr.execute_replays(
            plans, runner=runner, out_path=tmp_path / "out.jsonl", budget=10.0
        )
    assert runner.calls == []


# ---------------------------------------------------------------------
# Skip for missing base_sha / missing repo.
# ---------------------------------------------------------------------


def test_skip_missing_base_sha(tmp_path: Path) -> None:
    record = cr.parse_corpus_record(_row(base_sha=None, worktree=str(tmp_path)))
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner()
    rows = cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )
    assert runner.calls == []
    assert rows[0]["status"] == "skipped"
    assert "base_sha" in rows[0]["skip_reason"]


def test_skip_missing_repo_when_worktree_absent(tmp_path: Path) -> None:
    record = cr.parse_corpus_record(_row(base_sha="deadbeef" * 5, worktree=None))
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner()
    rows = cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )
    assert runner.calls == []
    assert rows[0]["status"] == "skipped"
    assert "missing repo" in rows[0]["skip_reason"]


# ---------------------------------------------------------------------
# Fallback repo root: replay when the record's own worktree dir is gone.
# ---------------------------------------------------------------------


def test_resolve_repo_root_falls_back_when_worktree_dir_missing(tmp_path: Path) -> None:
    repo, _first_sha, _second_sha = _init_repo(tmp_path)
    vanished = str(tmp_path / "vanished-worktree")  # never created on disk

    repo_root, error = cr._resolve_repo_root(vanished, fallback_repo_root=repo)
    assert error is None
    assert repo_root == repo.resolve()


def test_resolve_repo_root_no_fallback_still_errors(tmp_path: Path) -> None:
    vanished = str(tmp_path / "vanished-worktree")
    repo_root, error = cr._resolve_repo_root(vanished, fallback_repo_root=None)
    assert repo_root is None
    assert error is not None
    assert "missing repo" in error


def test_worktree_gone_falls_back_to_repo_root_and_rewrites_prompt(
    tmp_path: Path,
) -> None:
    """A record whose original worktree directory has been cleaned up
    (the normal state of the real corpus -- worktrees are torn down long
    before replay) must still replay, via a caller-supplied
    ``fallback_repo_root`` used as the ``git worktree add`` source, and
    the vanished path in the prompt must be rewritten to the fresh tmp
    worktree, not left dangling."""

    repo, first_sha, _second_sha = _init_repo(tmp_path)
    vanished_worktree = str(tmp_path / "vanished-worktree")  # never created
    prompt = f"Please edit {vanished_worktree}/a.txt and run the tests."
    record = cr.parse_corpus_record(
        _row(base_sha=first_sha, worktree=vanished_worktree, prompt=prompt)
    )
    plans = cr.plan_replays([record], ["sonnet"])

    captured: dict[str, Any] = {}

    class CapturingRunner:
        def run(self, *, model: str, prompt: str, cwd: Path) -> cr.RunnerResult:
            captured["cwd"] = Path(cwd)
            captured["a_txt"] = (Path(cwd) / "a.txt").read_text()
            captured["prompt"] = prompt
            return cr.RunnerResult(
                result_text="ok", input_tokens=1, output_tokens=1, turns=1
            )

    runner = CapturingRunner()
    rows = cr.execute_replays(
        plans,
        runner=runner,
        out_path=tmp_path / "results.jsonl",
        protected_roots=[],
        fallback_repo_root=repo,
    )

    assert rows[0]["status"] == "ran"
    assert captured["a_txt"] == "one\n"  # base_sha's content
    assert vanished_worktree not in captured["prompt"]  # old path rewritten out
    assert str(captured["cwd"]) in captured["prompt"]  # new tmp path rewritten in
    assert not captured["cwd"].exists()  # tmp worktree removed after the run

    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert listing.count("worktree ") == 1  # only the main worktree remains


# ---------------------------------------------------------------------
# Worktree creation at base_sha + guaranteed cleanup.
# ---------------------------------------------------------------------


def test_worktree_created_at_base_sha_and_cleaned_up(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(_row(base_sha=first_sha, worktree=str(repo)))
    plans = cr.plan_replays([record], ["sonnet"])

    captured: dict[str, Any] = {}

    class CapturingRunner:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def run(self, *, model: str, prompt: str, cwd: Path) -> cr.RunnerResult:
            captured["cwd"] = Path(cwd)
            captured["a_txt"] = (Path(cwd) / "a.txt").read_text()
            self.calls.append({"model": model, "prompt": prompt, "cwd": cwd})
            return cr.RunnerResult(
                result_text="ok", input_tokens=1, output_tokens=1, turns=1
            )

    runner = CapturingRunner()
    rows = cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )

    assert captured["a_txt"] == "one\n"  # base_sha's content, not HEAD's "two\n"
    assert not captured["cwd"].exists()  # tmp worktree removed after the run
    assert rows[0]["status"] == "ran"

    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert listing.count("worktree ") == 1  # only the main worktree remains


def test_worktree_cleanup_when_runner_raises(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(_row(base_sha=first_sha, worktree=str(repo)))
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner(raise_error=True)

    with pytest.raises(RuntimeError, match="boom"):
        cr.execute_replays(
            plans,
            runner=runner,
            out_path=tmp_path / "results.jsonl",
            protected_roots=[],
        )

    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert (
        listing.count("worktree ") == 1
    )  # only the main worktree remains -- cleaned up despite the raise


# ---------------------------------------------------------------------
# Prompt path rewriting.
# ---------------------------------------------------------------------


def test_rewrite_prompt_worktree_path() -> None:
    prompt = "Fix /Users/x/worktree/app.py under /Users/x/worktree please."
    rewritten = cr.rewrite_prompt_worktree(
        prompt, original_worktree="/Users/x/worktree", tmp_worktree=Path("/tmp/abc123")
    )
    assert rewritten == "Fix /tmp/abc123/app.py under /tmp/abc123 please."


def test_rewrite_prompt_worktree_path_noop_when_no_original() -> None:
    prompt = "Do the thing."
    assert (
        cr.rewrite_prompt_worktree(
            prompt, original_worktree=None, tmp_worktree=Path("/tmp/x")
        )
        == prompt
    )


def test_prompt_worktree_path_rewritten_in_real_run(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    original_worktree = str(repo)
    prompt = f"Please edit {original_worktree}/a.txt and run the tests."
    record = cr.parse_corpus_record(
        _row(base_sha=first_sha, worktree=original_worktree, prompt=prompt)
    )
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner()
    cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )

    sent_prompt = runner.calls[0]["prompt"]
    assert original_worktree not in sent_prompt
    assert sent_prompt != prompt


# ---------------------------------------------------------------------
# Resume: skip already-done (record, model) pairs.
# ---------------------------------------------------------------------


def test_resume_skips_done_pairs(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(_row(base_sha=first_sha, worktree=str(repo)))
    plans = cr.plan_replays([record], ["sonnet"])
    out = tmp_path / "results.jsonl"

    runner1 = FakeRunner()
    rows1 = cr.execute_replays(plans, runner=runner1, out_path=out, protected_roots=[])
    assert len(runner1.calls) == 1
    assert len(rows1) == 1

    runner2 = FakeRunner()
    rows2 = cr.execute_replays(plans, runner=runner2, out_path=out, protected_roots=[])
    assert runner2.calls == []
    assert rows2 == []
    assert len(out.read_text().splitlines()) == 1


# ---------------------------------------------------------------------
# Judge-prompt generation (inspection / critique / planning).
# ---------------------------------------------------------------------


def test_judge_prompt_generated_for_inspection_class(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(
        _row(cls="inspection", base_sha=first_sha, worktree=str(repo))
    )
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner(result_text="replay answer")
    rows = cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )

    row = rows[0]
    assert row["status"] == "needs_judge"
    assert row["success"] is None
    assert "replay answer" in row["judge_prompt"]
    assert "original result text" in row["judge_prompt"]


def test_judge_runner_invoked_when_provided(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(
        _row(cls="critique", base_sha=first_sha, worktree=str(repo))
    )
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner(result_text="replay answer")
    judge = FakeRunner(result_text="B - the replay is more thorough")

    rows = cr.execute_replays(
        plans,
        runner=runner,
        out_path=tmp_path / "results.jsonl",
        judge_runner=judge,
        protected_roots=[],
    )

    row = rows[0]
    assert row["status"] == "judged"
    assert row["success"] is True
    assert judge.calls[0]["model"] == cr.MODEL_CATALOG["opus"].model_id


def test_other_class_needs_no_judge(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(
        _row(cls="other", base_sha=first_sha, worktree=str(repo))
    )
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner()
    rows = cr.execute_replays(
        plans, runner=runner, out_path=tmp_path / "results.jsonl", protected_roots=[]
    )
    assert rows[0]["status"] == "ran"
    assert rows[0]["success"] is None


def test_extract_focused_test_files() -> None:
    prompt = "Please make tests/test_child_replay.py and src/foo_test.py pass."
    files = cr.extract_focused_test_files(prompt)
    assert "tests/test_child_replay.py" in files
    assert "src/foo_test.py" in files


# ---------------------------------------------------------------------
# Report aggregation, including the n >= 15 rule.
# ---------------------------------------------------------------------


def _judged_row(
    cls: str, model: str, success: bool, weighted_cost: float
) -> dict[str, Any]:
    return {
        "class": cls,
        "model": model,
        "status": "judged",
        "success": success,
        "weighted_cost": weighted_cost,
        "input_tokens": 100,
        "output_tokens": 50,
        "turns": 2,
    }


def _find_row_line(markdown: str, cls: str, model: str) -> str:
    prefix = f"| {cls} | {model} |"
    for line in markdown.splitlines():
        if line.startswith(prefix):
            return line
    raise AssertionError(f"no report row for {cls}/{model} in:\n{markdown}")


def test_report_n_threshold_gates_cheaper_model_proven() -> None:
    rows = [_judged_row("implementation", "opus", True, 1000.0) for _ in range(15)]
    rows += [
        _judged_row("implementation", "sonnet", True, 400.0) for _ in range(14)
    ]  # n=14

    markdown = cr.render_report(cr.aggregate_results(rows))
    sonnet_line = _find_row_line(markdown, "implementation", "sonnet")
    assert sonnet_line.rstrip("|").rstrip().endswith("n too small")

    rows.append(_judged_row("implementation", "sonnet", True, 400.0))  # n=15 now
    markdown2 = cr.render_report(cr.aggregate_results(rows))
    sonnet_line2 = _find_row_line(markdown2, "implementation", "sonnet")
    assert sonnet_line2.rstrip("|").rstrip().endswith("yes")


def test_report_marks_not_proven_when_success_far_below_opus() -> None:
    rows = [_judged_row("planning", "opus", True, 1000.0) for _ in range(15)]
    rows += [_judged_row("planning", "haiku", False, 100.0) for _ in range(15)]

    markdown = cr.render_report(cr.aggregate_results(rows))
    haiku_line = _find_row_line(markdown, "planning", "haiku")
    assert haiku_line.rstrip("|").rstrip().endswith("no")


def test_report_skips_skipped_rows() -> None:
    rows = [
        {
            "class": "implementation",
            "model": "sonnet",
            "status": "skipped",
            "skip_reason": "no base_sha",
        }
    ]
    aggregates = cr.aggregate_results(rows)
    assert aggregates == []


# ---------------------------------------------------------------------
# Refusal to target ~/.claude* or the repo's own main worktree.
# ---------------------------------------------------------------------


def test_guard_refuses_claude_home_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    claude_dir = home / ".claude-max-c" / "projects" / "foo"
    claude_dir.mkdir(parents=True)
    reason = cr.guard_target_path(claude_dir, home=home, protected_roots=[])
    assert reason is not None
    assert ".claude" in reason


def test_guard_allows_ordinary_path_outside_home_and_protected_roots(
    tmp_path: Path,
) -> None:
    ordinary = tmp_path / "somewhere" / "repo"
    ordinary.mkdir(parents=True)
    reason = cr.guard_target_path(
        ordinary, home=tmp_path / "unused-home", protected_roots=[]
    )
    assert reason is None


def test_guard_refuses_protected_repo_root(tmp_path: Path) -> None:
    repo, _first_sha, _second_sha = _init_repo(tmp_path)
    reason = cr.guard_target_path(
        repo, home=tmp_path / "unused-home", protected_roots=[repo]
    )
    assert reason is not None
    assert "protected repo root" in reason


def test_execute_replays_refuses_protected_repo(tmp_path: Path) -> None:
    repo, first_sha, _second_sha = _init_repo(tmp_path)
    record = cr.parse_corpus_record(_row(base_sha=first_sha, worktree=str(repo)))
    plans = cr.plan_replays([record], ["sonnet"])
    runner = FakeRunner()

    with pytest.raises(cr.ReplayTargetRefused):
        cr.execute_replays(
            plans,
            runner=runner,
            out_path=tmp_path / "results.jsonl",
            protected_roots=[repo],
            home=tmp_path / "unused-home",
        )
    assert runner.calls == []


# ---------------------------------------------------------------------
# JSON output parsing (production Runner's parsing path -- exercised
# only against a canned string, never a real `claude` invocation).
# ---------------------------------------------------------------------


def test_parse_claude_json_output() -> None:
    raw = json.dumps(
        {
            "result": "the answer",
            "num_turns": 3,
            "is_error": False,
            "usage": {
                "input_tokens": 111,
                "output_tokens": 222,
                "cache_read_input_tokens": 10,
                "cache_creation_input_tokens": 15,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 12,
                    "ephemeral_1h_input_tokens": 3,
                },
            },
        }
    )
    result = cr.parse_claude_json_output(raw)
    assert result.result_text == "the answer"
    assert result.turns == 3
    assert result.input_tokens == 111
    assert result.output_tokens == 222
    assert result.cache_read_tokens == 10
    assert result.cache_write_5m_tokens == 12
    assert result.cache_write_1h_tokens == 3
    assert result.is_error is False


# ---------------------------------------------------------------------
# CLI wiring smoke test (plan mode; never --execute).
# ---------------------------------------------------------------------


def test_cli_plan_mode_prints_estimate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        json.dumps(_row(model_used="claude-sonnet-5", weighted_cost=500.0)) + "\n"
    )

    exit_code = cr.main(["--corpus", str(corpus), "--models", "haiku,opus"])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "haiku" in out
    assert "opus" in out
    assert "Grand total estimated weighted cost" in out


# ---------------------------------------------------------------------
# Offline isolation: scrubbed env, disallowed tools, no-push clone,
# side-effecting briefs skipped at plan time.
# ---------------------------------------------------------------------


def test_claude_cli_runner_invocation_is_isolated(tmp_path: Path) -> None:
    real_home = tmp_path / "operator-home"
    base_env = {
        "PATH": f"/usr/bin:{real_home}/.local/share/hermes-orchestrator/bin:/bin",
        "LANG": "en_US.UTF-8",
        "TERM": "xterm",
        "TMPDIR": "/tmp/op",
        "HOME": str(real_home),
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth-for-replay",
        "GH_TOKEN": "gh-secret",
        "GITHUB_TOKEN": "gh-secret-2",
        "LINEAR_API_KEY": "lin-secret",
        "HERMES_HOME": str(real_home / ".hermes"),
        "HERMES_ORCH_SEAT": "lead",
        "HARNESS_LANE_ROLE": "builder",
        "ANTHROPIC_API_KEY": "sk-secret",
        "ANTHROPIC_BASE_URL": "https://proxy.invalid",
        "CLAUDE_CONFIG_DIR": str(real_home / ".claude-max-c"),
        "XDG_DATA_HOME": str(real_home / ".local/share"),
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
    }
    state_dir = tmp_path / "state"
    argv, env = cr.ClaudeCliRunner(base_env=base_env).build_invocation(
        model="claude-haiku-4-5", state_dir=state_dir
    )

    assert argv[:2] == ["claude", "-p"]
    assert "--strict-mcp-config" in argv
    launcher = ".local/share/hermes-orchestrator/bin/hermes-orchestrator"
    assert launcher == cr.HARNESS_LAUNCHER_RELPATH
    disallowed = argv[argv.index("--disallowedTools") + 1 :]
    for rule in (
        "Bash(git push:*)",
        "Bash(gh:*)",
        "Bash(linear:*)",
        "Bash(hermes-orchestrator:*)",
        "Bash(uv run hermes-orchestrator:*)",
        f"Bash({real_home / cr.HARNESS_LAUNCHER_RELPATH}:*)",
    ):
        assert rule in disallowed

    for leaked in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "LINEAR_API_KEY",
        "HERMES_ORCH_SEAT",
        "HARNESS_LANE_ROLE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "SSH_AUTH_SOCK",
    ):
        assert leaked not in env
    assert not any(str(real_home) in value for value in env.values())
    for key in (
        "HOME",
        "HERMES_HOME",
        "CLAUDE_CONFIG_DIR",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
    ):
        assert Path(env[key]).is_relative_to(state_dir)
        assert Path(env[key]).is_dir()
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-for-replay"
    assert env["LANG"] == "en_US.UTF-8"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"


def _git_out(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def test_replay_checkout_cannot_push_and_leaves_no_worktree(tmp_path: Path) -> None:
    repo, first_sha, second_sha = _init_repo(tmp_path)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True
    )
    subprocess.run(
        ["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=repo, check=True
    )
    record = cr.parse_corpus_record(_row(base_sha=first_sha, worktree=str(repo)))
    plans = cr.plan_replays([record], ["sonnet"])

    captured: dict[str, Any] = {}

    class PushingRunner:
        def run(self, *, model: str, prompt: str, cwd: Path) -> cr.RunnerResult:
            cwd = Path(cwd)
            captured["cwd"] = cwd
            captured["worktree_list_during"] = _git_out(
                repo, "worktree", "list", "--porcelain"
            ).stdout
            remotes = _git_out(cwd, "remote").stdout.split()
            captured["push_urls"] = {
                r: _git_out(cwd, "remote", "get-url", "--push", r).stdout.strip()
                for r in remotes
            }
            (cwd / "a.txt").write_text("replayed\n")
            _git_out(
                cwd, "-c", "user.name=T", "-c", "user.email=t@x", "commit", "-qam", "r"
            )
            captured["push"] = [
                _git_out(cwd, "push", r, "HEAD:refs/heads/pwned").returncode
                for r in remotes
            ]
            return cr.RunnerResult(result_text="ok")

    rows = cr.execute_replays(
        plans,
        runner=PushingRunner(),
        out_path=tmp_path / "results.jsonl",
        protected_roots=[],
    )

    assert rows[0]["status"] == "ran"
    assert captured["push_urls"]  # the clone does carry a remote ...
    assert set(captured["push_urls"].values()) == {cr.NO_PUSH_URL}  # ... unpushable
    assert captured["push"] and all(code != 0 for code in captured["push"])
    for target in (repo, origin):
        assert _git_out(target, "rev-parse", "--verify", "-q", "pwned").returncode
    assert _git_out(repo, "rev-parse", "HEAD").stdout.strip() == second_sha
    # Never registered as a worktree of repo_root, during or after.
    assert captured["worktree_list_during"].count("worktree ") == 1
    listing = _git_out(repo, "worktree", "list", "--porcelain").stdout
    assert listing.count("worktree ") == 1
    assert not captured["cwd"].exists()


@pytest.mark.parametrize(
    "prompt",
    [
        "Commit, then `git push -u origin feature/x`.",
        "When green run hermes-orchestrator candidate submit INFRA-1 --json.",
        "Run ~/.local/share/hermes-orchestrator/bin/hermes-orchestrator "
        "reviewer-fix submit ...",
        "Open it with gh pr create --fill.",
        "Update the ticket with linear issue update INFRA-1.",
        "uv run hermes-orchestrator --repo-root /x reviewer-fix submit ISSUE",
        # INFRA-600 (critique B1): argparse's own ``--`` separator
        # between the noun and its verb must not hide the act from
        # offline replay either.
        "Run hermes-orchestrator review -- fix submit --project demo.",
        # INFRA-600 (correction a34949b5, packet 1): a root option
        # between the noun and its verb, resolved by the same resolver
        # as the review gate.
        "hermes-orchestrator review --state-dir /s fix --x",
        "Run `hermes-orchestrator issue --repo-root=/r submit INFRA-1`.",
        "Then hermes-orchestrator packet --state-dir /s ack P-1.",
    ],
)
def test_side_effecting_brief_planned_as_skipped(tmp_path: Path, prompt: str) -> None:
    record = cr.parse_corpus_record(
        _row(base_sha="deadbeef" * 5, worktree=str(tmp_path), prompt=prompt)
    )
    plans = cr.plan_replays([record], ["haiku", "opus"])
    assert [p.skip_reason for p in plans] == [cr.SIDE_EFFECTING_BRIEF] * 2

    text = cr.render_plan(plans)
    assert f"skipped:{cr.SIDE_EFFECTING_BRIEF}" in text
    assert "Planned pairs: 0; skipped pairs: 2" in text

    runner = FakeRunner()
    rows = cr.execute_replays(
        plans,
        runner=runner,
        out_path=tmp_path / "results.jsonl",
        max_replays=0,
        protected_roots=[],
    )
    assert runner.calls == []
    assert [r["skip_reason"] for r in rows] == [cr.SIDE_EFFECTING_BRIEF] * 2


def test_read_only_commands_are_not_side_effecting() -> None:
    for prompt in (
        "Inspect with gh pr view 12 and git log.",
        "Check hermes-orchestrator status for the lane.",
        "Read git diff and gh api repos/x/y/pulls.",
        "Read it: `linear issue view INFRA-1 --json --no-pager`.",
        "never run hermes-orchestrator against live state. Read "
        "docs/infra-444-candidate-notes.md.",
        "Check hermes-orchestrator review --state-dir /s hold ENG-1.",
    ):
        assert cr.side_effecting_reason(prompt) is None


def test_side_effecting_reason_for_a_root_option_between_review_and_fix() -> None:
    assert (
        cr.side_effecting_reason("hermes-orchestrator review --state-dir /s fix --x")
        == cr.SIDE_EFFECTING_BRIEF
    )
