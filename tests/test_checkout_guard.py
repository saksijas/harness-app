"""Verify the checkout guard (INFRA-558): a PreToolUse:Bash hook that
refuses a hand-run ``git worktree add``, ``git clone``, or ``mkdir``
whose target lands outside the harness-managed roots, naming the CLI
command to use instead.

Unlike the Ponytail review gate (``codex_ponytail_guard``, the OTHER
PreToolUse:Bash hook installed alongside this one) this guard is not
lane-scoped and is deliberately fail-OPEN: a command it cannot parse,
or any internal error while classifying one, is ALLOWED, never
blocked. See the module docstring in ``checkout_guard`` for why.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from hermes_orchestrator.checkout_guard import (
    BLOCK_EXIT_CODE,
    evaluate_command,
    handle_hook_payload,
    main,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_stray_report import _admit_and_lease


@pytest.fixture(autouse=True)
def _fake_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Every allow/deny case below is judged against ``~/Work/harness``
    under a FAKE home, never the real one on this host."""

    home = tmp_path / "home"
    home.mkdir()
    (home / "Work" / "harness").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TMPDIR", raising=False)
    return home


def _hook_exit(
    command: object,
    *,
    cwd: Path,
    repo_root: Path | None = None,
    state_dir: Path | None = None,
) -> tuple[int, str]:
    """Run the guard exactly as the installed PreToolUse hook does --
    ``repo_root``/``state_dir`` mirror the ``--repo-root``/``--state-dir``
    the CLI dispatch passes through so config/projects.yaml is loaded
    the same way a real installed hook loads it."""

    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "cwd": str(cwd),
        "tool_input": {"command": command},
    }
    stderr = io.StringIO()
    original = sys.stderr
    sys.stderr = stderr
    try:
        code = main(
            [], stdin=json.dumps(payload), repo_root=repo_root, state_dir=state_dir
        )
    finally:
        sys.stderr = original
    return code, stderr.getvalue()


# -- git worktree add ------------------------------------------------------


def test_worktree_add_inside_managed_root_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = _fake_home / "Work/harness/worktrees/demo/wt1"
    code, _ = _hook_exit(f"git worktree add {target} main", cwd=tmp_path)
    assert code == 0


def test_worktree_add_outside_managed_root_is_blocked(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere" / "wt1"
    code, reason = _hook_exit(f"git worktree add {target} main", cwd=tmp_path)
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason


def test_worktree_add_relative_path_resolved_against_cwd(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside_cwd = tmp_path / "elsewhere"
    outside_cwd.mkdir()
    code, reason = _hook_exit("git worktree add ./wt1 main", cwd=outside_cwd)
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason

    inside_cwd = _fake_home / "Work/harness/worktrees/demo"
    inside_cwd.mkdir(parents=True)
    code, _ = _hook_exit("git worktree add ./wt1 main", cwd=inside_cwd)
    assert code == 0


def test_worktree_add_with_dash_b_option_still_finds_the_target(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere" / "wt1"
    code, reason = _hook_exit(
        f"git worktree add -b feature/x {outside} main", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason


# -- git clone ---------------------------------------------------------


def test_clone_inside_managed_root_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = _fake_home / "Work/harness/scratch/demo/wt2"
    code, _ = _hook_exit(
        f"git clone git@example.com:org/repo.git {target}", cwd=tmp_path
    )
    assert code == 0


def test_clone_outside_managed_root_is_blocked(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere" / "repo"
    code, reason = _hook_exit(
        f"git clone git@example.com:org/repo.git {target}", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "target-issue" in reason


def test_bare_clone_with_no_destination_resolves_the_implied_target(
    _fake_home: Path, tmp_path: Path
) -> None:
    """INFRA-558 correction 1b6bfb08 packet 4: with no destination
    argument, git itself derives one from the source's basename,
    landing the clone at ``cwd/<basename>`` -- the most common clone
    form. The guard now resolves that implied target too, instead of
    leaving it unclassified."""

    code, reason = _hook_exit(
        "git clone git@example.com:org/repo.git", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "target-issue" in reason

    inside_cwd = _fake_home / "Work/harness/scratch/demo"
    inside_cwd.mkdir(parents=True)
    code, _ = _hook_exit(
        "git clone git@example.com:org/repo.git", cwd=inside_cwd
    )
    assert code == 0


# -- mkdir ---------------------------------------------------------------


def test_mkdir_inside_managed_root_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = _fake_home / "Work/harness/artifacts/demo/INFRA-558"
    code, _ = _hook_exit(f"mkdir -p {target}", cwd=tmp_path)
    assert code == 0


def test_mkdir_outside_managed_root_is_blocked(
    _fake_home: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere" / "scratch-dir"
    code, reason = _hook_exit(f"mkdir -p {target}", cwd=tmp_path)
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def test_mkdir_relative_path_resolved_against_cwd(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside_cwd = tmp_path / "elsewhere"
    outside_cwd.mkdir()
    code, reason = _hook_exit("mkdir newdir", cwd=outside_cwd)
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


# -- configured project repo/lead checkouts (INFRA-558 correction) --------
#
# Part 5 (relocating every existing managed lead checkout under
# ~/Work/harness/) has not happened: the coordinator flagged that, as
# shipped, the guard would block a plain ``mkdir -p tests/fixtures`` run
# from an existing lead checkout (e.g. /Users/josystem/hermes-orchestrator-
# live) the moment the hook installs. The guard now also allows any
# ``repo_path``/``lead_cwd`` it finds by loading config/projects.yaml
# itself (fail-open on any load error), so those checkouts stay writable
# wherever they currently live.


def _configured_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A minimal ``config/projects.yaml`` naming one project whose
    ``repo_path`` sits OUTSIDE the fake ``~/Work/harness`` -- exactly
    the still-unrelocated shape the coordinator described. Returns
    ``(repo_root, state_dir, project_repo_path)``."""

    repo_root = tmp_path / "config-root"
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True)
    project_repo = tmp_path / "elsewhere" / "hermes-orchestrator-live"
    project_repo.mkdir(parents=True)
    (config_dir / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {project_repo}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
        encoding="utf-8",
    )
    (config_dir / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    state_dir = tmp_path / "state"
    return repo_root, state_dir, project_repo


def test_relative_mkdir_inside_a_configured_repo_path_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    repo_root, state_dir, project_repo = _configured_repo(tmp_path)
    code, _ = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=project_repo,
        repo_root=repo_root,
        state_dir=state_dir,
    )
    assert code == 0


def test_same_relative_mkdir_in_an_unconfigured_directory_is_refused(
    _fake_home: Path, tmp_path: Path
) -> None:
    repo_root, state_dir, _project_repo = _configured_repo(tmp_path)
    unconfigured = tmp_path / "home" / "random"
    unconfigured.mkdir(parents=True)
    code, reason = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=unconfigured,
        repo_root=repo_root,
        state_dir=state_dir,
    )
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def _lease(state_dir: Path, *, project_key: str, repo: Path, path: Path) -> None:
    """One live ``worktree_leases`` row holding ``path``, written
    through the REAL migrations and lease registry into a disposable
    ``state_dir/state.db``."""

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        _admit_and_lease(
            database,
            WorktreeLeases(database, events),
            QueueService(
                database=database,
                events=events,
                registered_projects={project_key},
            ),
            issue_id="INFRA-9",
            slug="infra-9",
            repo_path=repo,
            path=path,
            project_key=project_key,
        )
    finally:
        database.close()


def test_mkdir_inside_an_issue_worktree_outside_harness_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    """INFRA-558 correction 1b6bfb08 packet 1: with a ``projects.yaml``
    whose issue worktrees sit OUTSIDE ``~/Work/harness`` (every project
    with no configured ``worktree_root``), ``mkdir`` inside a LEASED
    issue worktree -- a sibling of ``repo_path``, not only
    ``repo_path`` itself -- is allowed, and ``mkdir`` outside every
    managed root is still refused. Critique M1: the lane is in layout
    because a live lease holds it, never because it sits beside
    ``repo_path`` -- an unleased sibling of the same shape is refused.
    Driven through :func:`checkout_guard.main`, exactly like the
    installed PreToolUse hook."""

    repo_root, state_dir, project_repo = _configured_repo(tmp_path)
    issue_worktree = project_repo.parent / "hermes-orchestrator-issue-INFRA-9"
    issue_worktree.mkdir(parents=True)
    _lease(
        state_dir,
        project_key="agent-orchestration",
        repo=project_repo,
        path=issue_worktree,
    )

    code, _ = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=issue_worktree,
        repo_root=repo_root,
        state_dir=state_dir,
    )
    assert code == 0

    unleased = project_repo.parent / "hermes-orchestrator-issue-INFRA-10"
    unleased.mkdir()
    code, reason = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=unleased,
        repo_root=repo_root,
        state_dir=state_dir,
    )
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason

    unmanaged = tmp_path / "nowhere-the-harness-manages"
    unmanaged.mkdir()
    code, reason = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=unmanaged,
        repo_root=repo_root,
        state_dir=state_dir,
    )
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def _production_config(home: Path, tmp_path: Path) -> tuple[Path, Path]:
    """The live host's shape (critique M1): ``repo_path`` directly under
    ``~`` with its lead checkout beside it and a shared
    ``worktree_root``, plus a second project whose ``repo_path`` sits
    directly under ``~/Work`` with none. Returns ``(repo_root,
    state_dir)``."""

    repo_root = tmp_path / "config-root"
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True)
    for checkout in (
        home / "hermes-orchestrator",
        home / "hermes-orchestrator-live",
        home / "Work" / "jo-loans",
    ):
        checkout.mkdir(parents=True)
    (config_dir / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'hermes-orchestrator'}\n"
        f"    lead_worktree: {home / 'hermes-orchestrator-live'}\n"
        f"    worktree_root: {home / 'Work' / 'harness' / 'worktrees'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  pr2-reboot:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'Work' / 'jo-loans'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/jo-loans\n",
        encoding="utf-8",
    )
    (config_dir / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    return repo_root, tmp_path / "state"


def test_production_shaped_home_is_never_a_managed_root(
    _fake_home: Path, tmp_path: Path
) -> None:
    """Critique M1: ``repo_path.parent`` is ``~`` (and ``~/Work``) on a
    production-shaped host, so it must never count as a managed root.
    Hand-made directories, new legacy-shaped lanes and a bare clone
    from ``~`` are all refused; the lead checkout, a configured
    ``repo_path`` and a LEASED legacy lane stay writable."""

    home = _fake_home
    repo_root, state_dir = _production_config(home, tmp_path)
    leased = home / "hermes-orchestrator-issue-INFRA-9"
    leased.mkdir()
    _lease(
        state_dir,
        project_key="agent-orchestration",
        repo=home / "hermes-orchestrator",
        path=leased,
    )

    def run(command: str, cwd: Path) -> tuple[int, str]:
        return _hook_exit(command, cwd=cwd, repo_root=repo_root, state_dir=state_dir)

    code, reason = run("mkdir -p ~/Work/golden-corpus2", home)
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason
    code, reason = run(
        "git worktree add ~/hermes-orchestrator-issue-INFRA-999 main",
        home / "hermes-orchestrator",
    )
    assert code == BLOCK_EXIT_CODE
    assert "target-issue" in reason
    code, reason = run(
        "git worktree add ../jo-loans-issue-1ALL-9999 main",
        home / "Work" / "jo-loans",
    )
    assert code == BLOCK_EXIT_CODE
    code, reason = run("git clone https://example.com/owner/thing.git", home)
    assert code == BLOCK_EXIT_CODE
    assert "target-issue" in reason
    code, reason = run(
        "git clone --bare https://example.com/owner/thing.git", home
    )
    assert code == BLOCK_EXIT_CODE

    for cwd in (
        home / "hermes-orchestrator-live",
        home / "hermes-orchestrator",
        home / "Work" / "jo-loans",
        leased,
    ):
        code, _ = run("mkdir -p tests/fixtures", cwd)
        assert code == 0, cwd


# -- one splitter for both guards (critique S1-S3) ------------------------


@pytest.mark.parametrize(
    "template",
    [
        "echo a\n\nmkdir {out}",
        "echo a;\nmkdir {out}",
        "true &&\nmkdir {out}",
        "true |\nmkdir {out}",
        "true | mkdir {out}",
        "(mkdir {out})",
        "true & mkdir {out}",
        "{{ mkdir {out}; }}",
        "echo $(mkdir {out})",
    ],
)
def test_every_operator_and_line_shape_is_split(
    _fake_home: Path, tmp_path: Path, template: str
) -> None:
    """Critique S1+S3: the guard walks the Ponytail gate's own splitter
    (``shell_words.command_segments``), so glued separator runs,
    pipes, background ``&``, subshell parens, brace groups and
    ``$(...)`` bodies all expose the out-of-layout ``mkdir``."""

    out = tmp_path / "out-of-layout" / "evil"
    code, reason = _hook_exit(template.format(out=out), cwd=tmp_path)
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def test_heredoc_body_is_data_not_a_command(
    _fake_home: Path, tmp_path: Path
) -> None:
    """Critique S2: writing a script that CONTAINS a mkdir is not
    running one -- the heredoc body is skipped, exactly as the Ponytail
    gate's ``scan`` skips it -- while a command after the terminator is
    still classified."""

    worktree = _fake_home / "Work/harness/worktrees/demo/demo-issue-1"
    worktree.mkdir(parents=True)
    code, _ = _hook_exit(
        "cat > notes.sh <<EOF\nmkdir /opt/y\nEOF", cwd=worktree
    )
    assert code == 0
    code, _ = _hook_exit(
        "cat > notes.sh <<'EOF'\nmkdir /opt/y\nEOF\n", cwd=worktree
    )
    assert code == 0

    out = tmp_path / "out-of-layout"
    code, reason = _hook_exit(
        f"cat > notes.sh <<EOF\nmkdir /opt/y\nEOF\nmkdir {out}", cwd=worktree
    )
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def test_a_config_load_failure_allows_the_command(
    _fake_home: Path, tmp_path: Path
) -> None:
    """Critique S7: an unreadable ``projects.yaml`` must not shrink the
    roots to the built-ins -- that would refuse ``mkdir`` in every
    lead checkout. The guard fails OPEN: the command is allowed."""

    repo_root = tmp_path / "config-root"
    (repo_root / "config").mkdir(parents=True)
    (repo_root / "config" / "projects.yaml").write_text(
        "projects: [not, a, mapping\n", encoding="utf-8"
    )
    lead = _fake_home / "hermes-orchestrator-live"
    lead.mkdir()

    code, _ = _hook_exit(
        "mkdir -p tests/fixtures",
        cwd=lead,
        repo_root=repo_root,
        state_dir=tmp_path / "state",
    )
    assert code == 0
    code, _ = _hook_exit(
        f"mkdir {tmp_path / 'anywhere'}",
        cwd=lead,
        repo_root=tmp_path / "no-such-root",
        state_dir=tmp_path / "state",
    )
    assert code == 0


# -- -C and cd forms -------------------------------------------------------


def test_dash_c_global_flag_moves_the_effective_cwd(
    _fake_home: Path, tmp_path: Path
) -> None:
    inside = _fake_home / "Work/harness/worktrees/demo"
    inside.mkdir(parents=True)
    code, _ = _hook_exit(f"git -C {inside} worktree add wt1 main", cwd=tmp_path)
    assert code == 0

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    code, reason = _hook_exit(
        f"git -C {outside} worktree add wt1 main", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason


def test_glued_dash_c_flag_also_moves_the_effective_cwd(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    code, reason = _hook_exit(f"git -C{outside} worktree add wt1 main", cwd=tmp_path)
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason


def test_cd_and_chain_moves_the_effective_cwd_for_later_segments(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    code, reason = _hook_exit(
        f"cd {outside} && git worktree add wt1 main", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason

    inside = _fake_home / "Work/harness/worktrees/demo"
    inside.mkdir(parents=True)
    code, _ = _hook_exit(f"cd {inside} && git worktree add wt1 main", cwd=tmp_path)
    assert code == 0


def test_semicolon_and_pipe_or_chain_separators_are_each_scanned(
    _fake_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    code_semi, reason_semi = _hook_exit(
        f"echo hi; git worktree add {outside} main", cwd=tmp_path
    )
    assert code_semi == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason_semi

    code_or, reason_or = _hook_exit(
        f"true || git worktree add {outside} main", cwd=tmp_path
    )
    assert code_or == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason_or


# -- redirections, newlines, --orphan (INFRA-558 correction, packet 2) -----


def test_mkdir_with_trailing_redirections_in_layout_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    """A redirection operand names a FILE, never a command's positional
    path -- ``mkdir -p out 2>/dev/null`` must not be refused because
    ``/dev/null`` (or its constituent tokens) is misread as the mkdir
    target."""

    target = _fake_home / "Work/harness/artifacts/demo/out"
    code, _ = _hook_exit(f"mkdir -p {target} 2>/dev/null", cwd=tmp_path)
    assert code == 0

    code, _ = _hook_exit(f"mkdir {target} > /dev/null 2>&1", cwd=tmp_path)
    assert code == 0


def test_multiline_command_with_an_out_of_layout_second_line_is_refused(
    _fake_home: Path, tmp_path: Path
) -> None:
    """A bare newline is a command separator, same as ``&&``/``;``/
    ``||`` -- agents send multi-line Bash routinely, and a dangerous
    second line must not be missed just because only the first line's
    verb was ever classified before."""

    outside = tmp_path / "elsewhere"
    code, reason = _hook_exit(
        f"echo hi\ngit worktree add {outside} main", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason

    code, reason = _hook_exit(f"cd /tmp\nmkdir {outside}", cwd=tmp_path)
    assert code == BLOCK_EXIT_CODE
    assert "artifact-dir" in reason


def test_worktree_add_orphan_flag_still_finds_the_target(
    _fake_home: Path, tmp_path: Path
) -> None:
    """``--orphan`` takes a value (the new branch name), same as
    ``-b``/``-B`` -- without it in the value-flags set, the branch name
    is misread as the target and the real, out-of-layout target is
    never checked."""

    outside = tmp_path / "out" / "of" / "layout"
    code, reason = _hook_exit(
        f"git worktree add --orphan x {outside}", cwd=tmp_path
    )
    assert code == BLOCK_EXIT_CODE
    assert "scratch-worktree add" in reason
    assert "target-issue" in reason


# -- scratchpad / TMPDIR allowance -----------------------------------------


def test_tmpdir_env_root_is_allowed(
    monkeypatch: pytest.MonkeyPatch, _fake_home: Path, tmp_path: Path
) -> None:
    scratch = tmp_path / "scratchdir"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    target = scratch / "wt1"
    code, _ = _hook_exit(f"git worktree add {target} main", cwd=tmp_path)
    assert code == 0


def test_claude_session_scratchpad_pattern_is_allowed(
    _fake_home: Path, tmp_path: Path
) -> None:
    scratchpad = Path(
        "/private/tmp/claude-501/-Users-demo-project/session-id/scratchpad"
    )
    code, _ = _hook_exit(
        f"mkdir -p {scratchpad}/artifacts", cwd=tmp_path
    )
    assert code == 0


# -- allow-by-default: reads, unrelated commands, unparseable input --------


def test_a_plain_read_command_is_never_blocked(
    _fake_home: Path, tmp_path: Path
) -> None:
    code, _ = _hook_exit("cat README.md", cwd=tmp_path)
    assert code == 0


def test_git_status_is_never_blocked(_fake_home: Path, tmp_path: Path) -> None:
    code, _ = _hook_exit("git status", cwd=tmp_path)
    assert code == 0


def test_ls_of_the_forbidden_root_is_never_blocked(
    _fake_home: Path, tmp_path: Path
) -> None:
    code, _ = _hook_exit(f"ls {tmp_path / 'elsewhere'}", cwd=tmp_path)
    assert code == 0


def test_unparseable_command_is_allowed(_fake_home: Path, tmp_path: Path) -> None:
    code, _ = _hook_exit("git worktree add 'unterminated", cwd=tmp_path)
    assert code == 0


def test_dynamic_target_is_not_confidently_classified(
    _fake_home: Path, tmp_path: Path
) -> None:
    code, _ = _hook_exit("git worktree add $TARGET main", cwd=tmp_path)
    assert code == 0


def test_non_bash_tool_is_allowed(_fake_home: Path, tmp_path: Path) -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "cwd": str(tmp_path),
        "tool_input": {"file_path": "README.md"},
    }
    assert main([], stdin=json.dumps(payload)) == 0


def test_non_pretooluse_event_is_allowed(_fake_home: Path, tmp_path: Path) -> None:
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "cwd": str(tmp_path),
        "tool_input": {"command": f"mkdir {tmp_path / 'elsewhere'}"},
    }
    assert main([], stdin=json.dumps(payload)) == 0


def test_invalid_json_stdin_is_allowed() -> None:
    assert main([], stdin="not json") == 0
    assert main([], stdin='"just a string"') == 0


def test_empty_command_is_allowed(_fake_home: Path, tmp_path: Path) -> None:
    code, _ = _hook_exit("", cwd=tmp_path)
    assert code == 0


# -- direct unit-level coverage of evaluate_command/handle_hook_payload ----


def test_evaluate_command_directly(_fake_home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere" / "wt1"
    decision = evaluate_command(f"git worktree add {outside} main", tmp_path)
    assert decision.allowed is False
    assert "scratch-worktree add" in decision.reason

    inside = _fake_home / "Work/harness/worktrees/demo"
    decision = evaluate_command(f"git worktree add {inside} main", tmp_path)
    assert decision.allowed is True


def test_handle_hook_payload_directly(_fake_home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "cwd": str(tmp_path),
        "tool_input": {"command": f"mkdir {outside}"},
    }
    decision = handle_hook_payload(payload)
    assert decision.allowed is False
    assert "artifact-dir" in decision.reason
