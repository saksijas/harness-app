"""Verify the session-scoped Ponytail review gate (correction c3f4aad5,
hardened by Sol correction a9cc6d5f).

The guard blocks exactly ``git commit`` and ``git push`` in a managed Sol
session until the current candidate snapshot — a canonical hash covering
tracked modifications, index state, deletions, renames, and untracked
files — has a recorded @ponytail-review for the command's *effective*
repository (``-C``/``cd``/``--git-dir``/``--work-tree`` resolved; unprovable
contexts fail closed). A changed candidate invalidates the prior review by
hash comparison; the state is one marker file overwritten in place — no
receipt or manifest subsystem; and sessions without the hook binding are
untouched (no global git hook is ever installed).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator.codex_ponytail_guard import (
    BLOCK_EXIT_CODE,
    MARKER_NAME,
    OPAQUE_COMMAND,
    evaluate_command,
    guarded_invocations,
    guarded_subcommand,
    handle_hook_payload,
    main,
    marker_path,
    record_command,
    record_review,
    reviewed_hash,
    snapshot_hash,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True
    )


def _make_repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "sol@example.test")
    _git(path, "config", "user.name", "Sol")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "module.py").write_text("print('hello')\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "workspace")


def dirty(repo: Path) -> None:
    (repo / "module.py").write_text("print('changed')\n", encoding="utf-8")


def sol_hook_exit(repo: Path, command: object) -> tuple[int, str]:
    """Run the guard exactly as the managed Sol session's hook does."""

    payload = {
        "session_id": "thr_sol",
        "cwd": str(repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    import io
    import sys

    stderr = io.StringIO()
    original = sys.stderr
    sys.stderr = stderr
    try:
        code = main(["hook"], stdin=json.dumps(payload))
    finally:
        sys.stderr = original
    return code, stderr.getvalue()


# Required test 1: no commit before @ponytail-review of the current diff.
def test_managed_sol_session_cannot_commit_before_ponytail_review(
    repo: Path,
) -> None:
    dirty(repo)

    code, reason = sol_hook_exit(repo, ["bash", "-lc", "git commit -am 'x'"])

    assert code == BLOCK_EXIT_CODE
    assert "@ponytail-review" in reason
    assert record_command() in reason  # the block is self-recovering
    assert evaluate_command("git commit -m 'x'", repo).allowed is False


# Required test 2: no push before @ponytail-review of the current diff.
def test_managed_sol_session_cannot_push_before_ponytail_review(
    repo: Path,
) -> None:
    dirty(repo)

    code, reason = sol_hook_exit(repo, "git push origin main")

    assert code == BLOCK_EXIT_CODE
    assert "git push is blocked" in reason


# Required test 3: after review of the current diff the same session
# commits and pushes through its authorized workflow.
def test_reviewed_diff_commits_and_pushes_through_the_workflow(
    repo: Path, tmp_path: Path
) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", str(origin)], check=True, capture_output=True
    )
    _git(repo, "remote", "add", "origin", str(origin))
    dirty(repo)

    record_review(repo)  # what Sol's explicit record step runs

    code, _ = sol_hook_exit(repo, ["bash", "-lc", "git commit -am 'reviewed'"])
    assert code == 0
    _git(repo, "commit", "-am", "reviewed")
    # After the guarded commit the tree matches HEAD: nothing unreviewed
    # remains, so the push of the just-gated commit proceeds.
    code, _ = sol_hook_exit(repo, "git push origin main")
    assert code == 0
    _git(repo, "push", "origin", "main")


# Required test 4: a changed diff invalidates the prior review — via
# hash comparison over one marker file, not a receipt subsystem.
def test_changed_diff_invalidates_the_prior_review_without_receipts(
    repo: Path,
) -> None:
    dirty(repo)
    first = record_review(repo)
    (repo / "module.py").write_text("print('changed again')\n", encoding="utf-8")

    assert evaluate_command("git commit -am 'x'", repo).allowed is False

    second = record_review(repo)
    assert second != first
    assert evaluate_command("git commit -am 'x'", repo).allowed is True
    # One marker, overwritten in place: nothing accumulates.
    marker = marker_path(repo)
    assert reviewed_hash(repo) == second
    assert list(repo.rglob(f"*{MARKER_NAME}*")) == [marker]


# Required test 5: non-Sol and unmanaged Codex sessions are untouched.
def test_unmanaged_sessions_are_not_subject_to_the_guard(repo: Path) -> None:
    dirty(repo)

    # The guard never installs a git hook, so any session without the
    # managed-Sol thread binding commits freely with no review recorded.
    hooks_dir = repo / ".git" / "hooks"
    installed = {
        entry.name
        for entry in hooks_dir.iterdir()
        if not entry.name.endswith(".sample")
    }
    assert evaluate_command("git commit -am 'x'", repo).allowed is False
    _git(repo, "commit", "-am", "unguarded session")  # succeeds unreviewed
    assert {
        entry.name
        for entry in hooks_dir.iterdir()
        if not entry.name.endswith(".sample")
    } == installed


def test_non_shell_and_non_git_payloads_pass_untouched(repo: Path) -> None:
    dirty(repo)
    assert handle_hook_payload({"tool_name": "Read", "cwd": str(repo)}).allowed
    assert handle_hook_payload(
        {"hook_event_name": "PostToolUse", "tool_input": {"command": "git push"}}
    ).allowed
    for command in (
        "git status",
        "git diff HEAD",
        "git stash push",  # push is a stash verb here, not the remote push
        "echo git commit",
        ["python", "-m", "pytest"],
        "uv run pytest -q && git log --oneline",
    ):
        assert evaluate_command(command, repo).allowed, command
    assert main(["hook"], stdin="not json") == 0
    assert main(["hook"], stdin='"just a string"') == 0


def test_guarded_command_shapes_are_recognized(repo: Path) -> None:
    for command in (
        "git commit -m 'x'",
        "git push origin main",
        ["git", "push", "--force-with-lease"],
        ["bash", "-lc", "cd /work && git commit -am 'y'"],
        "git -C /work -c user.email=x commit",
        "VAR=1 env git push",
        "git fetch && git commit -m 'chained'",
        "/usr/bin/git push",
    ):
        assert guarded_subcommand(command) in {"commit", "push"}, command
    # Unparseable shell text naming a guarded operation fails closed.
    assert guarded_subcommand("git commit -m 'unterminated") == "commit"
    dirty(repo)
    assert evaluate_command("git commit -m 'unterminated", repo).allowed is False


def test_empty_diff_carries_nothing_unreviewed(repo: Path) -> None:
    decision = evaluate_command("git push origin main", repo)
    assert decision.allowed is True
    assert "nothing unreviewed" in decision.reason


def test_record_cli_writes_the_marker_for_the_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    dirty(repo)
    monkeypatch.chdir(repo)

    assert main(["record"]) == 0

    printed = capsys.readouterr().out.strip()
    assert reviewed_hash(repo) == printed
    assert evaluate_command("git commit -am 'x'", repo).allowed is True


# Sol correction a9cc6d5f test 1: an untracked file added after review
# invalidates the marker and blocks `git add -A && git commit`.
def test_untracked_file_added_after_review_invalidates_the_marker(
    repo: Path,
) -> None:
    dirty(repo)
    reviewed = record_review(repo)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    (repo / "smuggled.py").write_text("print('sneaky')\n", encoding="utf-8")

    code, reason = sol_hook_exit(repo, "git add -A && git commit -m 'x'")
    assert code == BLOCK_EXIT_CODE
    assert "@ponytail-review" in reason
    # Reviewing the complete candidate — untracked file included — differs
    # from the tracked-only review and re-opens the gate.
    assert record_review(repo) != reviewed
    assert evaluate_command("git add -A && git commit -m 'x'", repo).allowed


# Sol correction a9cc6d5f test 2: a reviewed parent repository cannot
# authorize `git -C nested commit` in an unreviewed nested repository.
def test_reviewed_parent_cannot_authorize_nested_repository_commit(
    repo: Path,
) -> None:
    nested = _make_repo(repo / "nested")
    dirty(repo)
    record_review(repo)
    assert evaluate_command("git commit -am 'parent'", repo).allowed is True

    (nested / "module.py").write_text("print('nested')\n", encoding="utf-8")

    for command in (
        "git -C nested commit -am 'x'",
        ["bash", "-lc", "cd nested && git commit -am 'x'"],
    ):
        assert evaluate_command(command, repo).allowed is False, command
    # The parent's review still stands for the parent itself.
    assert evaluate_command("git commit -am 'parent'", repo).allowed is True
    # Reviewing the nested repository itself opens its own gate.
    record_review(nested)
    assert evaluate_command("git -C nested commit -am 'x'", repo).allowed


# Sol correction a9cc6d5f test 3: --git-dir/--work-tree forms validate the
# effective target they select, or fail closed when it cannot be proven.
def test_git_dir_and_work_tree_forms_validate_the_effective_target(
    repo: Path,
) -> None:
    nested = _make_repo(repo / "nested")
    (nested / "module.py").write_text("print('nested')\n", encoding="utf-8")
    git_dir = nested / ".git"

    equivalent = (
        f"git --git-dir={git_dir} --work-tree={nested} commit -am 'x'",
        f"git --git-dir {git_dir} --work-tree {nested} commit -am 'x'",
        "git -C nested commit -am 'x'",
    )
    for command in equivalent:
        assert evaluate_command(command, repo).allowed is False, command
    record_review(nested)
    for command in equivalent:
        assert evaluate_command(command, repo).allowed is True, command

    # Context the guard cannot prove fails closed, naming the reason.
    for command in (
        "GIT_DIR=nested/.git git commit -am 'x'",
        "git -c core.worktree=nested commit -am 'x'",
        "git --namespace=other push origin main",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "fails closed" in decision.reason, command

    # A nested git dir crossed with the parent's work tree matches
    # neither repository's review, so it stays blocked.
    dirty(repo)
    record_review(repo)
    crossed = f"git --git-dir={git_dir} commit -am 'x'"
    assert evaluate_command(crossed, repo).allowed is False


# Sol correction a9cc6d5f test 4: staged, unstaged, deleted, renamed, and
# newly added files all affect the reviewed snapshot.
def test_every_change_class_affects_the_reviewed_snapshot(repo: Path) -> None:
    seen = [snapshot_hash(repo)]

    def changed() -> None:
        current = snapshot_hash(repo)
        assert current not in seen
        seen.append(current)

    (repo / "module.py").write_text("print('edit')\n", encoding="utf-8")
    changed()  # unstaged modification
    _git(repo, "add", "module.py")
    changed()  # staged modification (index state alone)
    (repo / "brand-new.py").write_text("print('new')\n", encoding="utf-8")
    changed()  # newly added untracked file
    _git(repo, "add", "brand-new.py")
    changed()  # staged addition
    _git(repo, "mv", "brand-new.py", "renamed.py")
    changed()  # rename
    (repo / "module.py").unlink()
    changed()  # deletion


# Sol correction 743338e2 packet 1: `command` wrapper forms are consumed
# correctly — gated when unreviewed, allowed once reviewed, and unmodeled
# options fail closed even with a review on record.
def test_command_wrapper_forms_are_gated(repo: Path) -> None:
    dirty(repo)

    for command in (
        "command -- git commit -am 'x'",
        "command -- git push origin main",
        "command -p git commit -am 'x'",
        "command git push origin main",
    ):
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
    # `command -v git` prints a path and executes nothing.
    assert evaluate_command("command -v git commit", repo).allowed is True

    record_review(repo)
    assert evaluate_command("command -- git commit -am 'x'", repo).allowed
    # An unmodeled `command` option is never proven safe, review or not.
    decision = evaluate_command("command -Q git commit -am 'x'", repo)
    assert decision.allowed is False
    assert "fails closed" in decision.reason


# Sol correction 743338e2 packet 1: env wrapper options are fully
# consumed; `env -i ... git commit` cannot slip past the gate.
def test_env_wrapper_options_are_gated(repo: Path) -> None:
    dirty(repo)

    for command in (
        "env -i PATH=/usr/bin:/bin git commit -am 'x'",
        "env -u SOME_VAR git push origin main",
        "env - git commit -am 'x'",
        "env -- git push origin main",
    ):
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    record_review(repo)
    assert evaluate_command(
        "env -i PATH=/usr/bin:/bin git commit -am 'x'", repo
    ).allowed
    # Context-changing env assignments and unmodeled env options fail
    # closed even with a review on record.
    for command, named in (
        ("env GIT_DIR=elsewhere/.git git commit -am 'x'", "GIT_DIR"),
        ("env -S 'git commit -am x' true", "-S"),
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert named in decision.reason, command


# INFRA-464: the fast-path env walker (:func:`_skip_wrapper`) only knew
# `env -u`, so an unmodeled `-C`/`-S` value was mistaken for the command
# word (`env -C sub bash do.sh` walked to `sub`) or swallowed the whole
# wrapped command (`env -S 'bash do.sh'`). On an UNTRIGGERED input --
# no literal `commit`/`push`/`reviewer-fix` -- that made the fast path
# return early with nothing to analyze: a dirty-tree BYPASS, not merely
# a refusal. `-C` is modeled like a `cd` builtin (chained into the
# effective-directory selectors); `-S` is modeled by splitting its
# string and reclassifying the result, exactly like `bash do.sh` behind
# any other transparent wrapper.
def test_env_dash_c_resolves_the_directory_it_chdirs_into(repo: Path) -> None:
    nested = _make_repo(repo / "sub")
    dirty(repo)  # the PARENT is dirty; `sub` starts clean

    command = "env -C sub bash do.sh"
    invocations = guarded_invocations(command)
    assert [found.subcommand for found in invocations] == [OPAQUE_COMMAND]
    assert invocations[0].unresolvable is None
    assert invocations[0].context == (("-C", "sub"),)
    # `sub` is clean, so the wrapped shell is allowed despite the dirty
    # parent -- proof the effective directory really did move.
    assert evaluate_command(command, repo).allowed is True

    (nested / "module.py").write_text("print('nested changed')\n", encoding="utf-8")
    for form in ("env -C sub bash do.sh", "env --chdir sub bash do.sh"):
        code, reason = sol_hook_exit(repo, form)
        assert code == BLOCK_EXIT_CODE, form
        assert "@ponytail-review" in reason, form
        assert record_command() in reason, form

    record_review(nested)
    for form in ("env -C sub bash do.sh", "env --chdir sub bash do.sh"):
        assert evaluate_command(form, repo).allowed is True, form

    # The literally-triggered form goes through the same `-C` model
    # instead of failing closed with no clearing command.
    dirty(nested)
    triggered = "env -C sub git commit -am 'x'"
    invocations = guarded_invocations(triggered)
    assert [found.subcommand for found in invocations] == ["commit"]
    assert invocations[0].unresolvable is None
    assert evaluate_command(triggered, repo).allowed is False
    record_review(nested)
    assert evaluate_command(triggered, repo).allowed is True


def test_env_dash_s_is_gated_on_the_command_it_splits_out(repo: Path) -> None:
    dirty(repo)

    for command in ("env -S 'bash do.sh'", "env --split-string='bash do.sh'"):
        invocations = guarded_invocations(command)
        assert [found.subcommand for found in invocations] == [OPAQUE_COMMAND]
        assert invocations[0].unresolvable is None, command
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command

    record_review(repo)
    for command in ("env -S 'bash do.sh'", "env --split-string='bash do.sh'"):
        assert evaluate_command(command, repo).allowed is True, command

    # A literally-triggered split string is review-gated too, not
    # hard-refused: `git commit` is what `-S` hides, and `record` clears
    # it exactly like any other spelling of the same command. A new,
    # distinct edit -- `dirty` alone reproduces the snapshot already
    # reviewed above and would trivially pass.
    (repo / "module.py").write_text("print('changed again')\n", encoding="utf-8")
    triggered = "env -S 'git commit -am x'"
    invocations = guarded_invocations(triggered)
    assert [found.subcommand for found in invocations] == ["commit"]
    assert invocations[0].unresolvable is None
    assert evaluate_command(triggered, repo).allowed is False
    record_review(repo)
    assert evaluate_command(triggered, repo).allowed is True

    # Trailing text after the split string is NOT this form (critique
    # regression guard): it stays the pre-existing unmodeled refusal,
    # never silently dropped or reinterpreted.
    still_unmodeled = evaluate_command("env -S 'git commit -am x' true", repo)
    assert still_unmodeled.allowed is False
    assert "-S" in still_unmodeled.reason


# Negative: `env -C`/`env -S` around an ORDINARY program stay exactly as
# untouched as the program itself -- the fix widens what the gate can
# SEE through these wrappers, never what it blocks.
def test_env_chdir_and_split_string_leave_ordinary_commands_untouched(
    repo: Path,
) -> None:
    _make_repo(repo / "sub")
    dirty(repo)

    for command in (
        "env -C sub ls -la",
        "env -S 'ls -la'",
        "env --chdir sub echo hello",
        "env --split-string='echo hello'",
    ):
        assert guarded_invocations(command) == (), command
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-502: `-C .` (the CURRENT directory, the shape a reviewer's own
# `env -C . <cmd>` habit uses) is not special-cased anywhere in the `-C`
# model, but it is exactly the case the bug report named -- the `.`
# directory argument must never be mistaken for the wrapped command
# word. Pinned on both a clean and a dirty tree: `ls` names no guarded
# verb, so `guarded_invocations` is empty and the decision is allowed
# regardless of tree state.
def test_env_dash_c_dot_is_not_mistaken_for_the_wrapped_command(
    repo: Path,
) -> None:
    forms = ("env -C . ls", "env -C. ls", "env --chdir=. ls", "env --chdir . ls")
    for command in forms:
        assert guarded_invocations(command) == (), command
        assert evaluate_command(command, repo).allowed is True, command

    dirty(repo)
    for command in forms:
        assert guarded_invocations(command) == (), command
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-502: the glued short form (`-CDIR`, no space) and `--chdir=DIR`
# fell through `_consume_env_wrapper`'s equality checks to "the env
# option is not modeled" -- a hard, always-blocked refusal that gated on
# the unmodeled OPTION rather than on the `git commit` it wraps, even
# though the fast-path walker (:func:`_skip_wrapper`) already read the
# very same glued form to find the command word. Every accepted `-C`
# spelling must reach the same place: gated on the review, cleared by
# `record`, same as the space-separated form already covered by
# `test_env_dash_c_resolves_the_directory_it_chdirs_into`.
def test_env_dash_c_glued_and_chdir_equals_spellings_gate_on_the_verb(
    repo: Path,
) -> None:
    dirty(repo)

    for command in (
        "env -C. git commit -am 'x'",
        "env --chdir=. git commit -am 'x'",
        "env --chdir . git commit -am 'x'",
    ):
        invocations = guarded_invocations(command)
        assert [found.subcommand for found in invocations] == ["commit"], command
        assert invocations[0].unresolvable is None, command
        assert invocations[0].context == (("-C", "."),), command
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
        assert "not modeled" not in reason, command

    record_review(repo)
    for command in (
        "env -C. git commit -am 'x'",
        "env --chdir=. git commit -am 'x'",
        "env --chdir . git commit -am 'x'",
    ):
        assert evaluate_command(command, repo).allowed is True, command


# Sol correction 743338e2 packet 1: --exec-path retargets which git
# programs run, so both forms are rejected outright.
def test_exec_path_forms_are_rejected(repo: Path) -> None:
    dirty(repo)
    record_review(repo)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    for command in (
        "git --exec-path=/tmp/fake-git-libexec commit -am 'x'",
        "git --exec-path /tmp/fake-git-libexec commit -am 'x'",
        "git --exec-path=/tmp/fake-git-libexec push origin main",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "--exec-path" in decision.reason, command


# Sol correction 743338e2 packet 1: shell syntax that could hide a
# guarded verb is never classified unguarded. No-space separators are
# now parsed correctly (gated, not invisible); subshells, substitution,
# pipelines, and background execution fail closed even when reviewed.
def test_shell_syntax_that_could_hide_guarded_verbs_fails_closed(
    repo: Path,
) -> None:
    dirty(repo)

    # No-space separators, logical operators and separate LINES all reach
    # the gate. Reviewer correction 7aab5ce7 packet 3: a multi-line input
    # is no longer blocked as unprovable -- each logical line is analyzed,
    # so the guarded verb on its own line is gated on the review itself.
    for command in (
        "true;git commit -am 'x'",
        "false||git push origin main",
        "git add -A;git commit -m 'x'",
        "true&&git push origin main",
        "git status\ngit push origin main",
        "git add -A \\\n && git commit -m 'continued'",
    ):
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    record_review(repo)
    assert evaluate_command("true;git commit -am 'x'", repo).allowed is True
    assert evaluate_command("git status\ngit push origin main", repo).allowed

    # Syntax the recognizer cannot prove blocks despite the review.
    for command in (
        "(git commit -am 'x')",
        "echo $(git push origin main)",
        "echo `git push origin main`",
        "git commit -am 'x' | cat",
        "echo ok && git commit -am $(date)",
        "git commit -am 'x' &",
        "sudo git commit -am 'x'",
        "xargs git push < targets.txt",
        # `timeout 30 git push` used to be here. INFRA-463 made it a
        # transparent wrapper -- it runs the verb HERE, on this
        # snapshot -- so it is gated on the review instead:
        # `test_transparent_wrappers_are_gated_on_the_command_they_run`.
        # An unknown subcommand could be an alias expanding to commit.
        "git commit-tree HEAD -m 'raw'",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "fails closed" in decision.reason, command


# INFRA-468: unlike `(...)`, a subshell just above -- `{ CMDS; }` runs
# CMDS in the CURRENT shell, no subshell, same directory and
# environment, so it carries none of the "cannot attribute this to a
# proven repository" problem a subshell has. `_PUNCTUATION` did not
# contain `{`/`}`, so `{` took the command position and the guarded verb
# after it was never classified at all: `{ git commit -am x; }` exited 0
# on a dirty unreviewed tree on main `b7793b58` (INFRA-463 merged) and
# on every earlier head back to INFRA-398 -- a bypass, not an
# over-block, and the opposite direction from every case just above.
def test_a_brace_group_does_not_hide_the_guarded_verb_inside_it(
    repo: Path,
) -> None:
    dirty(repo)

    guarded_forms = (
        "{ git commit -am x; }",
        "{ git push origin main; }",
        # One line, tight spacing around the semicolon and no trailing
        # space before `}` -- bash requires the whitespace around `{`
        # and before `}`, but the semicolon itself needs none.
        "{ git commit -am x;}",
        # A brace group nested inside `&&`/`;` is still just a segment.
        "true && { git commit -am x; }",
    )
    for command in guarded_forms:
        invocations = guarded_invocations(command)
        assert invocations, command
        assert invocations[-1].unresolvable is None, command
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "fails closed" not in reason, command

    record_review(repo)
    for command in guarded_forms:
        assert evaluate_command(command, repo).allowed is True, command

    # `{ ls; }`/`{ git status; }` stay allowed on every tree: neither
    # names a guarded verb, so the brace group has nothing to hide.
    dirty(repo)
    for command in ("{ ls; }", "{ git status; }", "{ echo hi; }"):
        assert guarded_invocations(command) == (), command
        assert evaluate_command(command, repo).allowed is True, command


# Sol correction 743338e2 packet 1 (positive pin): ordinary non-guarded
# commands stay allowed on a dirty, unreviewed workspace.
def test_ordinary_commands_remain_allowed_unreviewed(repo: Path) -> None:
    dirty(repo)

    for command in (
        "git status",
        "git diff HEAD",
        "git log --oneline",
        "git add -A",
        "git stash push",
        "git fetch origin",
        "git checkout -b feature/guard-pilot",
        "git rev-parse HEAD",
        "git log --oneline | grep commit",
        "echo git commit",
        "grep -rn 'git push' .",
        "uv run pytest tests/test_commit_flow.py -q",
        "command -v git",
        ["python", "-m", "pytest", "tests/test_push_flow.py"],
        "ls -la && echo done",
    ):
        assert evaluate_command(command, repo).allowed is True, command


# Sol correction 743338e2 packet 2: inherited GIT_DIR/GIT_WORK_TREE are
# replayed identically, so another repository's marker cannot authorize
# the effective repository the command will actually operate on.
def test_inherited_git_context_cannot_borrow_another_repos_marker(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _make_repo(tmp_path / "other")
    dirty(repo)
    record_review(repo)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    (other / "module.py").write_text("print('other')\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    # The effective repository is `other`, which has no review; the
    # marker recorded for `repo` cannot authorize it.
    assert evaluate_command("git commit -am 'x'", repo).allowed is False
    assert evaluate_command("git push origin main", repo).allowed is False

    # Reviewing the resulting effective repository opens its gate.
    record_review(other)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True


# Sol correction 743338e2 packet 2: exported and command-level context
# overrides in the command itself are rejected naming the variable.
def test_exported_and_inline_git_context_fails_closed(repo: Path) -> None:
    dirty(repo)
    record_review(repo)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    for command, named in (
        ("export GIT_DIR=/elsewhere/.git; git commit -am 'x'", "GIT_DIR"),
        (
            "export GIT_WORK_TREE=/elsewhere && git push origin main",
            "GIT_WORK_TREE",
        ),
        ("GIT_WORK_TREE=/elsewhere git commit -am 'x'", "GIT_WORK_TREE"),
        ("GIT_INDEX_FILE=/tmp/alt-index git commit -am 'x'", "GIT_INDEX_FILE"),
        ("unset GIT_DIR; git push origin main", "GIT_DIR"),
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert named in decision.reason, command
    # Context-inert exports stay usable.
    assert evaluate_command(
        "export GIT_EDITOR=true; git commit -am 'x'", repo
    ).allowed


# Sol correction 743338e2 packet 2: GIT_CONFIG_* fails closed unless
# modeled identically — context-changing keys are rejected by name
# whether inherited or written into the command line.
def test_git_config_environment_family_fails_closed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dirty(repo)
    record_review(repo)

    command_level = (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.worktree "
        "GIT_CONFIG_VALUE_0=/elsewhere git commit -am 'x'"
    )
    decision = evaluate_command(command_level, repo)
    assert decision.allowed is False
    assert "GIT_CONFIG" in decision.reason

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/elsewhere")
    decision = evaluate_command("git commit -am 'x'", repo)
    assert decision.allowed is False
    assert "GIT_CONFIG_KEY_0" in decision.reason

    # Context-inert inherited configuration is replayed, not rejected.
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Sol")
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    monkeypatch.delenv("GIT_CONFIG_COUNT")
    monkeypatch.delenv("GIT_CONFIG_KEY_0")
    monkeypatch.delenv("GIT_CONFIG_VALUE_0")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.worktree=/elsewhere'")
    decision = evaluate_command("git push origin main", repo)
    assert decision.allowed is False
    assert "GIT_CONFIG_PARAMETERS" in decision.reason


# Sol correction 743338e2 packet 2: --config-env injects configuration
# from the environment and fails closed in both forms.
def test_config_env_option_fails_closed(repo: Path) -> None:
    dirty(repo)
    record_review(repo)

    for command in (
        "git --config-env=user.email=EMAIL_VAR commit -am 'x'",
        "git --config-env user.email=EMAIL_VAR push origin main",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "--config-env" in decision.reason, command


# Sol correction 743338e2 packet 2: context-changing configuration
# includes fail closed on the command line, and file-based includes are
# resolved identically so they cannot smuggle a different worktree past
# the recorded review.
def test_context_changing_config_includes_fail_closed(
    repo: Path, tmp_path: Path
) -> None:
    dirty(repo)
    record_review(repo)
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    for command in (
        f"git -c include.path={tmp_path}/ctx.cfg commit -am 'x'",
        "git -c includeIf.gitdir:/x.path=/tmp/ctx.cfg commit -am 'x'",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "changes the git context" in decision.reason, command

    # Context-changing configuration in the effective config file is
    # applied identically during resolution and snapshotting (the guard
    # replays the same environment and reads the same config git will):
    # the effective candidate differs from the reviewed one, so the gate
    # closes until the resulting target itself is reviewed.
    other = tmp_path / "other-worktree"
    other.mkdir()
    (other / "smuggled.py").write_text("print('sneaky')\n", encoding="utf-8")
    _git(repo, "config", "core.worktree", str(other))

    assert evaluate_command("git commit -am 'x'", repo).allowed is False
    record_review(repo)  # now reviews the effective (redirected) candidate
    assert evaluate_command("git commit -am 'x'", repo).allowed is True


# Sol 165f5ee6 packet 1 test 1: with inherited GIT_DIR/GIT_WORK_TREE
# selecting reviewed repo B and dirty repo A as cwd, `env -i git commit`
# and push validate A (the repository the cleared command actually
# operates on) — B's review cannot authorize them.
def test_env_clear_validates_the_cwd_repo_not_the_inherited_context(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed_b = _make_repo(tmp_path / "reviewed-b")
    (reviewed_b / "module.py").write_text("print('b')\n", encoding="utf-8")
    record_review(reviewed_b)
    dirty(repo)  # repo A: dirty, unreviewed

    monkeypatch.setenv("GIT_DIR", str(reviewed_b / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(reviewed_b))

    # Sanity: without env clearing the effective repository is B, whose
    # review stands.
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    # env -i strips the inherited context: the executed command runs
    # against A, so the guard validates A — dirty and unreviewed.
    for command in (
        "env -i PATH=/usr/bin:/bin git commit -am 'x'",
        "env -i PATH=/usr/bin:/bin git push origin main",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "@ponytail-review" in decision.reason, command

    # Reviewing A itself (not B) is what opens the gate for the cleared
    # form: the guard bound the transformed environment to A.
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    record_review(repo)
    monkeypatch.setenv("GIT_DIR", str(reviewed_b / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(reviewed_b))
    assert evaluate_command(
        "env -i PATH=/usr/bin:/bin git commit -am 'x'", repo
    ).allowed


# Sol 165f5ee6 packet 1 test 2: `env -` and `env --ignore-environment`
# cannot authorize against the inherited context either.
def test_env_dash_forms_cannot_authorize_against_inherited_context(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed_b = _make_repo(tmp_path / "reviewed-b")
    (reviewed_b / "module.py").write_text("print('b')\n", encoding="utf-8")
    record_review(reviewed_b)
    dirty(repo)

    monkeypatch.setenv("GIT_DIR", str(reviewed_b / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(reviewed_b))
    assert evaluate_command("git commit -am 'x'", repo).allowed is True

    for command in (
        "env - git commit -am 'x'",
        "env --ignore-environment git commit -am 'x'",
        "env - git push origin main",
        "env --ignore-environment git push origin main",
    ):
        assert evaluate_command(command, repo).allowed is False, command


# Sol 165f5ee6 packet 1 test 3: env -u / --unset of a context-affecting
# name is rejected by name — it cannot authorize against context the
# guard would otherwise retain, review or no review.
def test_env_unset_of_git_context_fails_closed_by_name(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed_b = _make_repo(tmp_path / "reviewed-b")
    (reviewed_b / "module.py").write_text("print('b')\n", encoding="utf-8")
    record_review(reviewed_b)
    dirty(repo)
    record_review(repo)  # even with both repositories reviewed
    monkeypatch.setenv("GIT_DIR", str(reviewed_b / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(reviewed_b))

    for command, named in (
        ("env -u GIT_DIR git commit -am 'x'", "GIT_DIR"),
        ("env --unset=GIT_WORK_TREE git push origin main", "GIT_WORK_TREE"),
        ("env -u GIT_WORK_TREE -u GIT_DIR git commit -am 'x'", "GIT_WORK_TREE"),
        ("env --unset=GIT_CONFIG_COUNT git commit -am 'x'", "GIT_CONFIG_COUNT"),
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert named in decision.reason, command
        assert "fails closed" in decision.reason, command


# Sol 165f5ee6 packet 1 test 4: context-inert env assignments and unsets
# stay accepted — gated before review, allowed once reviewed.
def test_context_inert_env_transformations_stay_accepted(repo: Path) -> None:
    dirty(repo)

    inert = (
        "env FOO=bar git commit -am 'x'",
        "env -u SOME_VAR git commit -am 'x'",
        "env --unset=SOME_VAR FOO=bar git push origin main",
        "env -u SOME_VAR FOO=bar env BAR=baz git commit -am 'x'",
    )
    for command in inert:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    record_review(repo)
    for command in inert:
        assert evaluate_command(command, repo).allowed is True, command


def test_outside_a_repository_the_gate_fails_closed(tmp_path: Path) -> None:
    bare = tmp_path / "not-a-repo"
    bare.mkdir()

    decision = evaluate_command("git push origin main", bare)

    assert decision.allowed is False
    assert "cannot verify the candidate snapshot" in decision.reason


# Critique F1 (of correction 7aab5ce7): the shell forms that reach a
# guarded verb with no wrapper the gate models. `exec` is CONSUMED --- it
# replaces the shell with that very command, so it is gated on the
# review, not blocked --- while `eval`, `.`/`source` and `find -exec`
# execute text the gate cannot attribute and block.
def test_exec_is_gated_on_the_review_like_the_command_it_replaces(
    repo: Path,
) -> None:
    dirty(repo)

    consumed = (
        "exec git commit -am 'x'",
        "exec git push origin main",
        "exec -l git commit -am 'x'",
        "exec -a other-name git commit -am 'x'",
        "exec -cl -a other-name git push origin main",
        "exec -- git commit -am 'x'",
    )
    for command in consumed:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    # Not a guarded verb: allowed on the same unreviewed worktree.
    for command in ("exec git status", "exec -a nm git log --oneline -3"):
        assert evaluate_command(command, repo).allowed is True, command

    record_review(repo)
    for command in consumed:
        assert evaluate_command(command, repo).allowed is True, command


def test_a_command_the_gate_cannot_read_is_gated_on_the_review(
    repo: Path,
) -> None:
    """``eval``, ``.``/``source`` and a shell running a script instead of
    a readable ``-c`` string all reach `git commit` on THIS repository,
    and none of them hands the gate an argv it can attribute. They are
    GATED, not refused: the gate exists to stop unreviewed commits, and
    `source .venv/bin/activate` on a clean tree commits nothing, so an
    unconditional block would be a refusal that should have been a wait.

    `. ./do.sh` names no guarded verb at all, so the permissiveness fast
    path must not return first for it either (critique F1)."""

    opaque = (
        ("eval \"git commit -am 'x'\"", "eval"),
        ("eval 'git push origin main'", "eval"),
        ('eval "$COMMIT_COMMAND"', "eval"),
        (". ./do.sh", "`.`"),
        ("source do.sh", "source"),
        ("sh <<EOF\ngit commit -am x\nEOF", "sh"),
        ("bash -s <<EOF\ngit push origin main\nEOF", "bash"),
        ("bash script-that-commits.sh", "bash"),
        # INFRA-461: the same shells handed a NEUTRALLY named script.
        ("bash do.sh", "bash"),
        ("sh do.sh", "sh"),
        ("zsh ./scripts/release.sh", "zsh"),
        ("/bin/bash do.sh", "bash"),
        ('bash -c "./do.sh"', "bash"),
        ("bash -s < do.sh", "bash"),
    )

    # A CLEAN tree: nothing unreviewed exists, so nothing is blocked.
    for command, _named in opaque:
        assert evaluate_command(command, repo).allowed is True, command

    dirty(repo)
    for command, named in opaque:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert named in reason, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        # The repair names the opaque command and the other way through.
        assert "runs text this gate cannot read" in reason, command
        assert "running the guarded git command directly" in reason, command

    record_review(repo)
    for command, _named in opaque:
        assert evaluate_command(command, repo).allowed is True, command

    # A command position only: `source` as an ARGUMENT is just a word.
    for command in ("grep -rn source src/", "ls source"):
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-461: the permissiveness fast path must be OFF for a SHELL in a
# command position, exactly as it is for `.`/`source`/`eval`. Before the
# fix, `_OPAQUE_COMMANDS` omitted the shells, so `bash do.sh` returned
# from the fast path before `_shell_runner` ever classified it; the
# merged test passed only because its script was named
# `script-that-commits.sh`, so the TRIGGER matched the file name.
def test_a_shell_running_a_script_is_classified_without_a_guarded_word() -> None:
    forms = (
        ("bash do.sh", "bash without a -c script"),
        ("sh do.sh", "sh without a -c script"),
        ("zsh ./scripts/release.sh", "zsh without a -c script"),
        ("/bin/bash do.sh", "bash without a -c script"),
        ("bash -x do.sh", "bash without a -c script"),
        ("bash < do.sh", "bash without a -c script"),
        ("bash -s < do.sh", "bash with the unmodeled option -s"),
        ("sh <<'EOF'\n./do.sh\nEOF", "sh without a -c script"),
        ("fish do.sh", "fish without a -c script"),
        # A -c string whose own command position runs a worktree file is
        # the same act as handing the shell that file.
        ('bash -c "./do.sh"', "bash running the unread script ./do.sh"),
        ("bash -lc './do.sh'", "bash running the unread script ./do.sh"),
        ('bash -c "cd sub && ./do.sh"', "bash running the unread script"),
        (["bash", "do.sh"], "bash without a -c script"),
        # Critique F4: a case-insensitive filesystem runs `/bin/BASH`.
        ("/bin/BASH do.sh", "bash without a -c script"),
        (["/BIN/Bash", "do.sh"], "bash without a -c script"),
        # Critique F1: the script arrives through a substitution or an
        # unexpanded variable -- the most literal "text the gate cannot
        # read" there is. The reason never shows the internal mark.
        ('bash -c "$(cat do.sh)"', "bash running a command substitution"),
        ("bash -c \"`cat do.sh`\"", "bash running a command substitution"),
        ('bash -c "$SCRIPT"', "bash running the unread script $SCRIPT"),
        ('bash -c "$HOME/x"', "bash running the unread script $HOME/x"),
        # Critique F2: a transparent prefix must not hide the script.
        ("bash -c 'exec ./do.sh'", "bash running the unread script ./do.sh"),
        ("bash -c 'sudo ./do.sh'", "bash running the unread script ./do.sh"),
        ("bash -c 'time ./do.sh'", "bash running the unread script ./do.sh"),
    )
    for command, via in forms:
        text = command if isinstance(command, str) else " ".join(command)
        # The whole point: not one guarded word anywhere in the input.
        assert "commit" not in text and "push" not in text, text
        invocations = guarded_invocations(command)
        assert len(invocations) == 1, text
        assert invocations[0].subcommand == OPAQUE_COMMAND, text
        assert invocations[0].unresolvable is None, text
        assert (invocations[0].via or "").startswith(via), (
            text,
            invocations[0].via,
        )
        assert "@@" not in (invocations[0].via or ""), text


# ... and nothing else becomes opaque with it: a shell whose -c script
# the gate CAN read is decided from that script, a shell word outside a
# command position is just a word, and a script run without a shell is
# an ordinary program (the boundary this issue draws).
def test_readable_shell_scripts_and_non_shell_commands_are_unchanged() -> None:
    for command in (
        'bash -c "git status"',
        "bash -c 'git log --oneline'",
        ["bash", "-c", "git status"],
        "sh -c 'echo hi'",
        "grep -rn bash src/",
        "ls bash",
        "echo bash do.sh",
        "./do.sh",
        "make release",
        "/usr/local/bin/tool --flag",
        'bash -c "ls src/foo"',
        'bash -c "git log --format=%h/%s"',
        'bash -c "do.sh"',
        "fish -c 'ls'",
        # Critique F5: `fish` is an English word, so it stays out of
        # `_REACHES_GIT`, which is matched against raw prose. These were
        # a hard fail-closed refusal -- on a CLEAN tree too, where
        # `record` cannot clear it -- until it was taken back out.
        'echo "big fish" & echo "commit later"',
        '(echo "one fish"; echo "commit later")',
        'echo "big fish" & wait',
    ):
        assert guarded_invocations(command) == (), command

    # A readable -c script carrying a guarded verb is still that verb,
    # named as `git commit` rather than as an opaque command.
    inner = guarded_invocations("bash -c \"git commit -am x\"")
    assert [found.subcommand for found in inner] == ["commit"]
    assert inner[0].via is None


def test_wrappers_that_run_the_verb_elsewhere_still_fail_closed(
    repo: Path,
) -> None:
    """``sudo`` (another user), ``xargs`` (stdin) and ``find -exec`` (once
    per found path) put the guarded verb somewhere this repository's
    snapshot cannot answer for, so they stay refused even when the
    snapshot IS reviewed -- unlike the opaque commands above, which run
    here and are gated on it."""

    dirty(repo)
    record_review(repo)

    for command, named in (
        (r"find . -exec git commit -am 'x' \;", "find"),
        ("sudo git commit -am 'x'", "sudo"),
        ("xargs git push < targets.txt", "xargs"),
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert named in decision.reason, command
        assert "fails closed" in decision.reason, command

    # The boundary this draws: `sudo` in front of an OPAQUE command is
    # outside the gate exactly as it was (another user; out of scope).
    # `time`/`setsid` moved to the transparent wrappers in INFRA-473,
    # so `time bash do.sh` is now gated -- see tests/test_review_gate.py
    # test_a_shell_behind_time_setsid_stdbuf_busybox_or_xargs_is_gated.
    assert guarded_invocations("sudo bash do.sh") == ()


# INFRA-463: `env`, a leading `VAR=value`, `timeout N`, `nice` and
# `nohup` run the command after them HERE -- this directory, this
# repository, this snapshot -- so the gate classifies that command and
# the wrapper decides nothing. Both halves matter: the verb behind the
# wrapper is gated (and cleared by `record`), and a wrapped ordinary
# program stays the ordinary program it is.
def test_transparent_wrappers_are_gated_on_the_command_they_run(
    repo: Path,
) -> None:
    dirty(repo)

    wrapped_verbs = (
        "timeout 30 git push origin main",
        "timeout -k 5 30 git commit -am 'x'",
        "timeout --preserve-status 10 git push origin main",
        "nice git commit -am 'x'",
        "nice -n 5 git commit -am 'x'",
        "nice -5 git push origin main",
        "nohup git push origin main",
        "env FOO=bar timeout 10 git commit -am 'x'",
        "VAR=1 timeout 10 git push origin main",
        "timeout 10 hermes-orchestrator reviewer-fix --project p --issue I",
    )
    for command in wrapped_verbs:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        # Gated on the review, with its clearing command -- never the
        # unclearable "executes its arguments" refusal.
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "not modeled by the gate" not in reason, command

    # A wrapped SHELL is the shell: opaque, named as the shell.
    wrapped_shells = (
        "timeout 10 bash do.sh",
        "env bash do.sh",
        "env -i bash do.sh",
        "env X=1 bash do.sh",
        "nice bash do.sh",
        "nice -n 5 bash do.sh",
        "nohup bash do.sh",
        "exec bash do.sh",
        "command bash do.sh",
        "env X=1 timeout 5 bash do.sh",
        "bash -c 'env ./do.sh'",
        "bash -c 'timeout 10 ./do.sh'",
        "bash -c 'X=1 ./do.sh'",
    )
    for command in wrapped_shells:
        invocations = guarded_invocations(command)
        assert [found.subcommand for found in invocations] == [
            OPAQUE_COMMAND
        ], command
        assert invocations[0].unresolvable is None, command
        assert (invocations[0].via or "").startswith("bash"), command
        assert evaluate_command(command, repo).allowed is False, command

    # A wrapped ORDINARY program is that program: INFRA-461's operator
    # decision (N1) is that `./do.sh` alone is not gated, so neither is
    # any transparent spelling of it.
    for command in (
        "./do.sh",
        "timeout 10 ./do.sh",
        "X=1 ./do.sh",
        "env ./do.sh",
        "env FOO=bar ./do.sh",
        "nice -n 5 ./do.sh",
        "nohup ./do.sh",
        "timeout 10 make release",
    ):
        assert guarded_invocations(command) == (), command

    record_review(repo)
    for command in (*wrapped_verbs, *wrapped_shells):
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-463: a redirection names a FILE. Its operator and its operand
# (and the file descriptor in front of it) are removed before any
# command word is read, so `bash -c 'make > build/log'` classifies on
# `make` instead of being refused as "running the unread script
# build/log", and `>&`/`&>`/`<&` are redirections like the rest.
def test_redirect_targets_are_never_command_words(repo: Path) -> None:
    dirty(repo)

    for command in (
        "bash -c 'make > build/log'",
        "bash -c 'make >> build/log'",
        "bash -c 'make 2> build/log'",
        "bash -c 'make &> build/log'",
        "bash -c 'make > build/log 2>&1'",
        "bash -c 'pytest -q 2>&1'",
        "bash -c 'cat < config/in.txt'",
    ):
        assert guarded_invocations(command) == (), command

    # ...while the command word itself is still read: a redirection
    # neither hides an unread script nor clears a guarded verb.
    for command, subcommand in (
        ("bash -c './do.sh > build/log'", OPAQUE_COMMAND),
        ("bash -c 'git commit -am x > out.log'", "commit"),
        ("git push origin main 2>&1", "push"),
        ("git commit -am x &> out.log", "commit"),
    ):
        invocations = guarded_invocations(command)
        assert [found.subcommand for found in invocations] == [
            subcommand
        ], command
        assert invocations[0].unresolvable is None, command
        assert evaluate_command(command, repo).allowed is False, command


# INFRA-464: `timeout N git push`, `nice ... git commit` and
# `git commit ... 2>&1` moved from hard refusal to review-gated under
# INFRA-463 (a transparent wrapper's or a redirection's command is
# classified, not blocked outright); that widening is the intended
# shape under the operator's no-hard-refusal rule and is pinned here so
# a future change cannot silently make any of the three unresolvable
# (blocked forever, on every tree, per `evaluate_command`) again.
def test_timeout_nice_and_redirect_spellings_stay_review_gated_not_refused(
    repo: Path,
) -> None:
    dirty(repo)

    named_spellings = (
        "timeout 30 git push origin main",
        "nice -n 5 git commit -am 'x'",
        "git commit -am 'x' 2>&1",
        "git push origin main 2>&1",
    )
    for command in named_spellings:
        invocations = guarded_invocations(command)
        # Never `unresolvable`: that is the hard-refused shape, which
        # `evaluate_command` blocks unconditionally, review or not.
        assert invocations[0].unresolvable is None, command
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "not modeled by the gate" not in reason, command
        assert "fails closed" not in reason, command

    record_review(repo)
    for command in named_spellings:
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-463, the rule this issue is: a structural shape the recognizer
# cannot attribute -- an unmodeled operator, a pipeline, a subshell, a
# background `&`, a process substitution -- is a fail-closed REFUSAL
# only when a guarded verb is actually present. With no guarded verb
# anywhere, the line reached classification solely because a command
# position runs text the gate cannot read, so it gets that command's
# own answer: gated on the review, cleared by `record`.
def test_a_structural_shape_without_a_guarded_verb_is_gated_not_refused(
    repo: Path,
) -> None:
    # A shell whose -c script the gate CAN read is decided from that
    # script, redirections and pipe included: the Reviewer's own review
    # turn is this shape, and it is allowed on every tree.
    for command in (
        "bash -c 'pytest -q' 2>&1 | tail -20",
        "bash -c 'PYTHONPATH=src python -m pytest -q tests/x.py' 2>&1 "
        "| tail -20",
        "sh -c 'ls' 2>&1",
        "bash -c 'make > build/log'",
    ):
        assert guarded_invocations(command) == (), command

    shapes = (
        ("bash do.sh 2>&1", "bash"),
        ("bash do.sh | tail -5", "bash"),
        ("(bash do.sh)", "bash"),
        ("bash do.sh &", "bash"),
        ("fish do.sh &", "fish"),
        ("cat do.sh | bash", "bash"),
        ("bash <(cat do.sh)", "bash"),
        ("sh -c './do.sh' &", "sh"),
        ("source do.sh | tee log", "source"),
        ("eval \"$CMD\" 2>&1", "eval"),
        # The reason an invocation CARRIES, not only the one that stops
        # the line: an untrackable `cd` made even the gated opaque
        # command unresolvable.
        ("cd $DIR && bash do.sh", "bash"),
        ("popd && bash do.sh", "bash"),
    )
    # A clean tree: nothing unreviewed exists, so nothing is blocked.
    for command, _named in shapes:
        assert evaluate_command(command, repo).allowed is True, command

    dirty(repo)
    for command, named in shapes:
        invocations = guarded_invocations(command)
        assert [found.subcommand for found in invocations] == [
            OPAQUE_COMMAND
        ], command
        # Never `unresolvable`: that is the whole defect.
        assert invocations[0].unresolvable is None, command
        assert named in (invocations[0].via or ""), command
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "cannot be proven safe" not in reason, command
        assert "fails closed" not in reason, command

    record_review(repo)
    for command, _named in shapes:
        assert evaluate_command(command, repo).allowed is True, command

    # The same shapes carrying a guarded verb keep failing closed, with
    # the review on record: that is what the structural refusals are
    # for, and they are all this issue leaves them.
    for command in (
        "(git commit -am 'x')",
        "git commit -am 'x' | cat",
        "git commit -am 'x' &",
        "echo $(git push origin main)",
        "bash -c 'git commit -am x' | tail",
        "cat > note.md <<$DELIM\ngit commit\nEOF",
    ):
        decision = evaluate_command(command, repo)
        assert decision.allowed is False, command
        assert "fails closed" in decision.reason, command


# INFRA-463: `\bsh\b` matched the EXTENSION of every `.sh` file, so the
# structural question "could this text reach git at all" answered yes
# for a script name alone. `fish do.sh &` was then refused for the file
# name rather than for the shell, and a plain `./release.sh &` -- which
# reaches no git anywhere -- was refused outright.
def test_a_script_name_ending_in_sh_does_not_reach_git(repo: Path) -> None:
    dirty(repo)

    for command in (
        "./release.sh &",
        "(./release.sh)",
        "./do.sh 2>&1 | tail",
        "echo 'ran do.sh' & echo 'commit later'",
    ):
        assert guarded_invocations(command) == (), command
        assert evaluate_command(command, repo).allowed is True, command

    # `/bin/sh` still reaches git: only a dot is excluded from the
    # left boundary, not a path separator.
    assert guarded_invocations("/bin/sh do.sh &")[0].subcommand == (
        OPAQUE_COMMAND
    )


# Critique F2: the fast path is tested against the TOKENS, so a verb
# split by quotes or a backslash --- which `shlex` reassembles one line
# later --- is not a bypass.
def test_a_quote_split_guarded_verb_is_still_gated(repo: Path) -> None:
    dirty(repo)

    split = (
        "git c'o'mmit -am 'x'",
        'git "commit" -am x',
        "git p'u'sh origin main",
        "git pus\\h origin main",
        "hermes-orchestrator reviewer-'fix' --project p --issue I",
        "git commi''t -am x",
    )
    for command in split:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    record_review(repo)
    for command in split:
        assert evaluate_command(command, repo).allowed is True, command


# Critique F5: a heredoc BODY is data --- the delimiter token that ends it
# is right there in the input --- so writing prose that mentions a commit
# passes on a dirty tree and on a clean one. The commands around it are
# still commands.
def test_a_heredoc_body_is_data_and_never_blocks(repo: Path) -> None:
    for command in (
        "cat > note.md <<'EOF'\nrun git commit yourself\nEOF",
        'cat > note.md <<"EOF"\nthen git push origin main\nEOF',
        "cat > note.md <<EOF\nask the builder to git commit\nEOF",
        "cat > note.md <<-EOF\n\tgit push is blocked here\n\tEOF",
        "cat > a <<'A'\ngit commit\nA\ncat > b <<'B'\ngit push\nB",
        "cat > note.md <<'EOF'\nprose\nEOF\ngit status",
    ):
        # Clean tree.
        assert evaluate_command(command, repo).allowed is True, command
        dirty(repo)
        # Dirty, unreviewed tree: data is still not a command.
        assert evaluate_command(command, repo).allowed is True, command
        marker_path(repo).unlink(missing_ok=True)
        (repo / "module.py").write_text("print('hello')\n", encoding="utf-8")

    dirty(repo)
    # A real guarded command after the body is gated, not hidden by it.
    decision = evaluate_command(
        "cat > note.md <<'EOF'\nprose\nEOF\ngit commit -am x", repo
    )
    assert decision.allowed is False
    assert "@ponytail-review" in decision.reason
    # An UNQUOTED body is expanded before the command sees it, so a
    # substitution inside it really does run.
    hidden = evaluate_command(
        "cat > note.md <<EOF\n$(git push origin main)\nEOF", repo
    )
    assert hidden.allowed is False
    assert "heredoc body" in hidden.reason
    # A delimiter the gate cannot read literally keeps failing closed.
    unprovable = evaluate_command("cat > note.md <<$DELIM\ngit commit\nEOF", repo)
    assert unprovable.allowed is False


# Critique F10: `uv run` is the invocation README documents, so the
# command it runs is classified instead of the runner.
def test_uv_run_is_consumed_so_the_command_it_runs_is_gated(
    repo: Path,
) -> None:
    dirty(repo)

    consumed = (
        "uv run hermes-orchestrator reviewer-fix --project p --issue I",
        "uv run --directory . hermes-orchestrator reviewer-fix --issue I",
        "uv run --frozen -- hermes-orchestrator reviewer-fix --issue I",
        "uvx hermes-orchestrator reviewer-fix --issue I",
        "uv run git commit -am x",
    )
    for command in consumed:
        code, reason = sol_hook_exit(repo, command)
        assert code == BLOCK_EXIT_CODE, command
        assert "@ponytail-review" in reason, command

    for command in (
        "uv run hermes-orchestrator submit-review --issue I --correction "
        "'do not push the generated file'",
        "uv run pytest tests/test_x.py -k commit",
        "uv pip list | grep commit",
        "uv run -m pytest -k push",
    ):
        assert evaluate_command(command, repo).allowed is True, command

    record_review(repo)
    for command in consumed:
        assert evaluate_command(command, repo).allowed is True, command


# INFRA-600 (correction a34949b5, packet 1): every nested parser also
# takes the root ``--repo-root``/``--state-dir``, so argparse resolves a
# root option BETWEEN the noun and its verb to ``reviewer-fix`` too. The
# hook entry point gates each such argv exactly like adjacent
# ``review fix`` -- blocked before the review, admitted after it.
@pytest.mark.parametrize(
    "spelling",
    [
        "review fix",
        "review --repo-root /r fix",
        "review --state-dir=/s fix",
        "review --state-dir /s --repo-root /r fix",
        "review --repo-root=/r -- fix",
        "--repo-root /r review --state-dir /s fix",
    ],
)
def test_a_root_option_between_review_and_fix_is_gated_like_review_fix(
    repo: Path, spelling: str
) -> None:
    dirty(repo)
    command = f"hermes-orchestrator {spelling} --project p --issue I"

    code, reason = sol_hook_exit(repo, command)

    assert code == BLOCK_EXIT_CODE, command
    assert "@ponytail-review" in reason, command
    assert record_command() in reason, command
    record_review(repo)
    assert evaluate_command(command, repo).allowed is True, command
