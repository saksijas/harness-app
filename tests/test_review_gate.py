"""The review gate decides from the command's argv, not from words in it.

Reviewer correction 7aab5ce7, packets 2 and 3.

Packet 3: the gate used to fire a whole-text ``commit|push`` trigger and
then reject any multi-line input, any backquote and any ``$(`` as
unprovable -- so a Reviewer could not quote its own verdict. On a CLEAN
tree ``submit-review ... --correction "$(cat corr.txt)"`` exited 2 with
"git commit is blocked: command substitution cannot be proven safe", the
same verdict split over two lines exited 2 with "git push is blocked:
multi-line shell input cannot be proven safe", and a read-only
``git log --format='%h commit %s' $(git merge-base HEAD main)..HEAD``
exited 2. The match is now on the command word of each simple command.

Packet 2: ``reviewer_fix.ReviewerFix.apply`` stages the Reviewer's whole
uncommitted worktree (``git add --all``), commits it under
``ACCEPT_WITH_REVIEWER_FIX`` and pushes it with an expected-head
``--force-with-lease`` -- the exact effect the gate exists for, done
through an in-process ``GitRunner`` no Bash hook can see. So
``hermes-orchestrator reviewer-fix`` is guarded like ``git commit``, and
the prompt/runbook sentences now claim exactly the three commands the
gate covers and no more. ``gh pr merge`` is deliberately NOT gated: it
merges an already-pushed pull request head, never the worktree snapshot.

Every case here drives the REAL entry point the installed hook runs --
``<launcher> --repo-root R --state-dir S review-gate`` through
``cli.main``, with the payload on ``sys.stdin`` and
``HARNESS_LANE_ROLE=review`` -- against a real ``git init`` repository,
never ``guarded_invocations`` alone.

Review contract (``docs/review-contract.md``) for this operation:

* **Entry point.** The ``review-gate`` CLI command, which is
  ``codex_ponytail_guard.main(["hook", "--review-lane-only"])`` ->
  :func:`~hermes_orchestrator.codex_ponytail_guard.handle_hook_payload`.
  It is a PreToolUse hook DECISION: exit 0 allows, exit 2 blocks with
  the reason on stderr.
* **State change and side effects.** None. The gate writes nothing at
  all -- no row, no event, no file, not even on a block; the only writer
  in the module is the separate ``record`` command, which overwrites one
  marker inside the repository's git dir. ``test_a_block_writes_nothing``
  pins that.
* **Identity check.** The canonical snapshot hash of the command's
  effective repository (worktree tree + index tree) against the hash
  recorded in that repository's marker -- never a timestamp, never "the
  last review". ``test_a_changed_snapshot_reblocks`` pins it.
* **Retry and recovery.** Replay of the identical payload is idempotent
  by construction (a pure read returning the same decision), and the
  block names its own clearing command (``record``), which is the
  supported recovery.
* **Refusal behavior.** Exit 2 with a typed reason naming the blocked
  command; zero writes.

Skipped contract cases, and why: *duplicate/replay* is covered as
idempotence of a pure read (there is no durable effect to deduplicate);
*interrupted external action* and *competing mutation* cannot occur --
the gate performs no external action and takes no lock, and a concurrent
worktree change simply produces a different snapshot hash on the next
call, which is the normal path already covered; *follow-on lifecycle
transition* does not exist for a hook decision. The marker's own
lifecycle (record, invalidate, re-record) is exercised in
``tests/test_codex_ponytail_guard.py``.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.codex_ponytail_guard import (
    BLOCK_EXIT_CODE,
    LANE_ROLE_ENV,
    MARKER_NAME,
    REVIEW_LANE_ROLE,
    record_command,
    record_review,
)

# The Reviewer's own verdict text, quoting the gate's messages -- the
# exact shape packet 3 is about.
VERDICT = (
    "ran the gate: 'git commit -m x' -> exit 2; 'git push origin HEAD' "
    "-> exit 2; 'gh pr merge 343 --squash' -> exit 0"
)

SUBMIT = (
    "hermes-orchestrator submit-review --project harness --issue INFRA-1 "
    "--candidate-sha abc --verdict corrections_required"
)

# Commands that must NEVER be blocked, clean tree or dirty: none of them
# is a guarded operation, whatever their arguments say.
UNGUARDED = (
    # A correction whose text arrives through command substitution.
    f'{SUBMIT} --correction "$(cat /tmp/corr.txt)" # amend the commit',
    # The same submit split over two lines (backslash continuation).
    f"{SUBMIT} \\\n --correction 'do not push the generated file'",
    # And on one line, which always worked.
    f"{SUBMIT} --correction 'do not push the generated file'",
    # A verdict quoting the gate's own block messages.
    f'{SUBMIT} --correction "{VERDICT}"',
    # A genuinely multi-line quoted correction.
    f'{SUBMIT} --correction "first line says git commit\nsecond says git push"',
    # Read-only git whose argument is a command substitution: argv[1] is
    # literally `log`, so the substitution is proven to be an argument.
    "git log --format='%h commit %s' $(git merge-base HEAD main)..HEAD",
    "git log --oneline | grep commit",
    # Merging an already-pushed PR head is not the worktree snapshot.
    "gh pr merge 343 --squash",
    # A python SCRIPT FILE is not Bash-visible git (stated in the
    # prompt); its one-liner form is gated since INFRA-501, below.
    "python3 tools/report.py --commit-range HEAD~3..HEAD",
    # Another launcher subcommand: no worktree publication.
    "hermes-orchestrator work-context --session s1",
    # INFRA-461 negative controls. A shell whose -c script the gate CAN
    # read is decided from that script, so a read-only one passes; a
    # guarded verb that is only ever DATA (a SQL string, an argument)
    # passes too, dirty or clean.
    'bash -c "git status"',
    "git status",
    "sqlite3 state.db \"select id from reviews where kind = 'commit'\"",
    # The boundary this issue draws (acceptance: no change to non-shell
    # commands): a script run by the kernel, with no shell in the
    # command, is an ordinary program exactly as `make release` is --
    # only a shell asks whether it was handed unread text.
    "./do.sh",
    # Critique F5: `fish` is an English word, so it must not widen
    # `_REACHES_GIT`, which is matched against raw prose. With it in,
    # these two became a hard fail-closed refusal that `record` cannot
    # clear -- a measured regression against main on a CLEAN tree.
    'echo "big fish" & echo "commit later"',
    '(echo "one fish"; echo "commit later")',
    'echo "big fish" & wait',
)

# INFRA-461: a shell RUNNING A SCRIPT is opaque whatever the script is
# called. Before the fix, `_OPAQUE_COMMANDS` held only `.`/`source`/
# `eval`, so a shell in a command position left the permissiveness fast
# path ON: `bash do.sh` names no guarded verb, returned before
# classification, and exited 0 on a dirty unreviewed tree. The merged
# INFRA-398 test passed only because its script was named
# `script-that-commits.sh` -- the trigger matched the FILE NAME, not the
# shell. Each form here carries a neutral name, and the last is that
# original case, kept.
SHELL_SCRIPT_FORMS = (
    ("bash do.sh", "bash"),
    ("sh do.sh", "sh"),
    ("zsh ./scripts/release.sh", "zsh"),
    ("/bin/bash do.sh", "bash"),
    # A -c string whose own command position runs a worktree file is the
    # same act as handing the shell that file.
    ('bash -c "./do.sh"', "bash"),
    ("bash -s < do.sh", "bash"),
    ("sh <<'EOF'\n./do.sh\nEOF", "sh"),
    ("bash script-that-commits.sh", "bash"),
    # A shell whose basename differs only in case still runs bash: the
    # default macOS filesystem is case-insensitive (critique F4).
    ("/bin/BASH do.sh", "bash"),
    ("/BIN/Bash do.sh", "bash"),
    # The most literal spelling of "text the gate cannot read": the
    # script arrives through a substitution or an unexpanded variable
    # (critique F1).
    ('bash -c "$(cat do.sh)"', "bash"),
    ("bash -c \"`cat do.sh`\"", "bash"),
    ('bash -c "$SCRIPT"', "bash"),
    ('bash -c "$HOME/x"', "bash"),
    # A transparent prefix in front of the script changes nothing
    # (critique F2): `exec ` re-spelled the acceptance form back to 0.
    ("bash -c 'exec ./do.sh'", "bash"),
    ("bash -c 'sudo ./do.sh'", "bash"),
    ("bash -c 'time ./do.sh'", "bash"),
    ("bash -c './do.sh; git status'", "bash"),
    ("fish do.sh", "fish"),
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(workspace, "init", "-q", "-b", "main")
    _git(workspace, "config", "user.email", "reviewer@example.invalid")
    _git(workspace, "config", "user.name", "Reviewer")
    _git(workspace, "config", "commit.gpgsign", "false")
    (workspace / "candidate.py").write_text("x = 1\n", encoding="utf-8")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-qm", "base")
    return workspace


@pytest.fixture
def gate(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """The installed hook's real entry point, on a review-lane seat."""

    monkeypatch.setenv(LANE_ROLE_ENV, REVIEW_LANE_ROLE)
    argv = [
        "--repo-root",
        str(tmp_path / "no-such-repo"),
        "--state-dir",
        str(tmp_path / "no-such-state"),
        "review-gate",
    ]

    def run(command: str, cwd: Path | None = None) -> tuple[int, str]:
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command, "description": "work"},
                "cwd": str(repo if cwd is None else cwd),
            }
        )
        capsys.readouterr()
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        code = cli.main(argv)
        return code, capsys.readouterr().err

    return run


def dirty(repo: Path) -> None:
    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")


# Packet 3 required test: on a CLEAN tree the Reviewer's own verdict --
# multi-line, and through $( ) -- passes, and so does read-only git with
# a command substitution in its arguments.
def test_a_clean_tree_never_blocks_a_quoted_or_multi_line_verdict(gate) -> None:
    for command in UNGUARDED:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# The same commands on a DIRTY, unreviewed tree: the guard exists only
# for a literal git commit/push (and reviewer-fix) of an unreviewed
# snapshot, so nothing else blocks just because the tree is dirty.
def test_a_dirty_unreviewed_tree_blocks_only_the_guarded_commands(
    repo: Path, gate
) -> None:
    dirty(repo)
    for command in UNGUARDED:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# Negative controls: the guarded operations themselves, on the same
# dirty unreviewed tree, still block -- and each block names the command
# and its one clearing command.
def test_literal_git_commit_and_push_still_block(repo: Path, gate) -> None:
    dirty(repo)
    for command, named in (
        ("git commit -m x", "git commit"),
        ("git push origin HEAD", "git push"),
        (f"git -C {repo} commit -m x", "git commit"),
        ("git add -A && git commit -m x", "git commit"),
        ("git status\ngit push origin HEAD", "git push"),
        # Modeled indirections: a recursed `sh -c` script and a tracked
        # `cd` both resolve to this same unreviewed snapshot.
        ("sh -c 'git commit -m x'", "git commit"),
        ('bash -c "git commit -am x"', "git commit"),
        (f"cd {repo} && git push origin HEAD", "git push"),
    ):
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"{named} is blocked" in reason, command
        assert record_command() in reason, command


# INFRA-461 required test: every shell-runs-a-script form is refused on
# a dirty unreviewed tree, naming the shell and the repair; the same
# forms pass on a clean tree and after `record`, because an opaque
# command is GATED on the review, never refused outright.
def test_a_shell_running_a_script_is_opaque_whatever_the_script_is_called(
    repo: Path, gate
) -> None:
    # A clean tree: nothing unreviewed exists, so nothing is blocked.
    for command, _named in SHELL_SCRIPT_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command, named in SHELL_SCRIPT_FORMS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        # The shell is named as the command the gate cannot read...
        assert f"a command run through `{named}" in reason, command
        assert "runs text this gate cannot read" in reason, command
        # ...and both ways through are printed.
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "running the guarded git command directly" in reason, command
        # The internal substitution mark never reaches a human
        # (critique F1): the reason says "a command substitution".
        assert "@@" not in reason, command

    record_review(repo)
    for command, _named in SHELL_SCRIPT_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# Critique F5: `fish` belongs to the COMMAND-POSITION question only.
# `_REACHES_GIT` is matched against raw prose, and `fish` is the one
# shell whose name is an ordinary English word, so putting it there
# turned `echo "big fish" & echo "commit later"` into a hard fail-closed
# refusal `record` cannot clear -- on a CLEAN tree, where main exits 0.
def test_the_word_fish_in_prose_never_fails_closed(repo: Path, gate) -> None:
    prose = (
        'echo "big fish" & echo "commit later"',
        '(echo "one fish"; echo "commit later")',
        'echo "big fish" & wait',
        f'{SUBMIT} --correction "a big fish story: do not push that"',
    )
    for command in (*prose, "fish do.sh", "fish do.sh &"):
        assert gate(command)[0] == 0, command

    dirty(repo)
    for command in prose:
        assert gate(command)[0] == 0, command

    # ... while a fish in a COMMAND position is opaque like any shell,
    # with or without a structural operator after it. INFRA-463: the
    # `&` form is now pinned for the SHELL -- gated on the review, so
    # `record` clears it -- and not, as it was, for `\bsh\b` matching
    # the `.sh` in `do.sh`, which refused it outright.
    for command in ("fish do.sh", "fish do.sh &"):
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert "a command run through `fish" in reason, command
        assert record_command() in reason, command
        assert "cannot be proven safe" not in reason, command

    record_review(repo)
    for command in (*prose, "fish do.sh", "fish do.sh &"):
        assert gate(command)[0] == 0, command


# INFRA-463: every spelling of an ordinary shell invocation, through
# the real CLI, on all three tree states. An opaque command word with
# no guarded verb anywhere resolves to the review-gated path whatever
# punctuation surrounds it -- a redirection, a pipeline, a subshell, a
# background `&`, a process substitution -- so each of these is 0 on a
# clean tree, 2 with the review message on a dirty unreviewed tree, and
# 0 again after `record`. Before this change each exited 2 on EVERY
# tree, with "the shell operator `>&` cannot be proven safe" and no
# clearing command, on the seats that run every review.
GATED_SHELL_SPELLINGS = (
    ("bash do.sh 2>&1", "bash"),
    ("bash do.sh 2>&1 | tail -20", "bash"),
    ("bash do.sh > out.log 2>&1", "bash"),
    ("bash do.sh &> out.log", "bash"),
    ("bash do.sh >& out.log", "bash"),
    ("bash do.sh | tail -5", "bash"),
    ("(bash do.sh)", "bash"),
    ("bash do.sh &", "bash"),
    ("fish do.sh &", "fish"),
    ("cat do.sh | bash", "bash"),
    ("bash <(cat do.sh)", "bash"),
    ("sh -c './do.sh' &", "sh"),
    ("sh do.sh <& 3", "sh"),
    ("source do.sh | tee out.log", "source"),
    ("eval \"$CMD\" 2>&1", "eval"),
    # The wrapper family (INFRA-461 critique F3): the wrapped shell is
    # the shell, gated and cleared by `record`.
    ("timeout 10 bash do.sh", "bash"),
    ("env bash do.sh", "bash"),
    ("nice bash do.sh", "bash"),
    ("nohup bash do.sh", "bash"),
    ("exec bash do.sh", "bash"),
    ("env X=1 timeout 5 bash do.sh 2>&1 | tail", "bash"),
    ("bash -c 'env ./do.sh'", "bash"),
    ("bash -c 'timeout 10 ./do.sh'", "bash"),
)

# ...and the Reviewer's ordinary review turn, which must never block on
# any tree: a shell whose -c script the gate CAN read is decided from
# that script, redirections, pipe and wrappers included. The first is
# this issue's acceptance bullet.
ORDINARY_REVIEW_TURNS = (
    "bash -c 'PYTHONPATH=src python -m pytest -q tests/x.py' 2>&1 | tail -20",
    "bash -c 'pytest -q' 2>&1 | tail -20",
    "sh -c 'ls' 2>&1",
    "bash -c 'make > build/log'",
    "bash -c 'make 2> build/log'",
    "bash -c 'git status' 2>&1 | tail -5",
    "ls 2>&1 | head",
    "python -m pytest -q 2>&1 | tail",
    "timeout 10 ./do.sh",
    "X=1 ./do.sh",
    "env ./do.sh",
    "nice -n 5 ./do.sh",
    "./release.sh &",
    "./do.sh 2>&1 | tail",
)


def test_an_ordinary_shell_invocation_is_gated_never_refused(
    repo: Path, gate
) -> None:
    for command, _named in GATED_SHELL_SPELLINGS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command, named in GATED_SHELL_SPELLINGS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        # The review-gated message: it names the opaque command, the
        # review, and the clearing command...
        assert f"a command run through `{named}" in reason, command
        assert "runs text this gate cannot read" in reason, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        # ...and never a structural refusal with no way through.
        assert "cannot be proven safe" not in reason, command
        assert "fails closed" not in reason, command
        assert "a pipeline cannot carry" not in reason, command

    record_review(repo)
    for command, _named in GATED_SHELL_SPELLINGS:
        code, reason = gate(command)
        assert code == 0, (command, reason)


def test_an_ordinary_review_turn_never_blocks(repo: Path, gate) -> None:
    for command in ORDINARY_REVIEW_TURNS:
        assert gate(command)[0] == 0, command

    dirty(repo)
    for command in ORDINARY_REVIEW_TURNS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    record_review(repo)
    for command in ORDINARY_REVIEW_TURNS:
        assert gate(command)[0] == 0, command


# INFRA-463: `timeout`, `nice`, `nohup`, `env` and a leading
# `VAR=value` run the command after them HERE, so the guarded verb
# behind one is gated on this snapshot and cleared by `record` --
# `timeout 30 git push` used to be an unclearable refusal.
def test_a_verb_behind_a_transparent_wrapper_is_gated(
    repo: Path, gate
) -> None:
    dirty(repo)
    wrapped = (
        ("timeout 30 git push origin main", "git push"),
        ("timeout -k 5 30 git commit -am x", "git commit"),
        ("nice -n 5 git commit -am x", "git commit"),
        ("nohup git push origin main", "git push"),
        ("VAR=1 timeout 10 git commit -am x", "git commit"),
        (
            "timeout 60 hermes-orchestrator reviewer-fix --project harness "
            "--issue INFRA-1 --submitted abc --message m",
            "hermes-orchestrator reviewer-fix",
        ),
    )
    for command, named in wrapped:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"{named} is blocked" in reason, command
        assert record_command() in reason, command
        assert "not modeled by the gate" not in reason, command

    record_review(repo)
    for command, _named in wrapped:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# Shapes that cannot be attributed to a proven repository still fail
# closed, review or not: a chdir into another repository, a shell -c
# script, and a command NAME that is an unexpanded substitution or
# variable.
def test_unprovable_shapes_that_reach_git_still_fail_closed(
    repo: Path, tmp_path: Path, gate
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "config", "user.email", "reviewer@example.invalid")
    _git(other, "config", "user.name", "Reviewer")
    (other / "f.py").write_text("y = 1\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "base")
    (other / "f.py").write_text("y = 2\n", encoding="utf-8")
    dirty(repo)
    record_review(repo)  # the seat's own snapshot IS reviewed

    for command in (
        f"cd {other} && git push origin HEAD",
        "$(cat which-git.txt) commit -m x",
        "$CMD commit -m x",
        "(git commit -am x)",
        "sudo git commit -am x",
        # INFRA-463 keeps every structural refusal for a line that
        # really carries a guarded verb: only the opaque-word-only
        # lines above changed.
        "git commit -am x | cat",
        "git commit -am x &",
        "xargs git push < targets.txt",
        # INFRA-473 acceptance: xargs keeps its refusal for a guarded
        # verb, even inside a shell it runs -- only an OPAQUE shell
        # behind it is gated.
        "xargs git commit -am x",
        "xargs bash -c 'git commit -am x'",
        r"find . -exec git commit -am x \;",
        "echo $(git push origin main)",
    ):
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)


# Packet 2 required test: reviewer-fix publishes the Reviewer's own
# worktree, so it is guarded like git commit -- in the bare form, behind
# the stable launcher path, and behind the launcher's global options.
def test_reviewer_fix_is_guarded_like_git_commit(repo: Path, gate) -> None:
    dirty(repo)
    launcher = "/Users/x/.local/share/hermes-orchestrator/bin/hermes-orchestrator"
    forms = (
        "hermes-orchestrator reviewer-fix --project harness --issue INFRA-1 "
        "--submitted abc123 --message 'reviewer-fix: commit typo' --json",
        f"{launcher} reviewer-fix --project harness --issue INFRA-1 "
        "--submitted abc123 --message 'fix typo'",
        "hermes-orchestrator --repo-root /r --state-dir /s reviewer-fix "
        "--project harness --issue INFRA-1 --submitted abc123 --message m",
    )
    for command in forms:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert "hermes-orchestrator reviewer-fix is blocked" in reason, command
        assert record_command() in reason, command

    record_review(repo)

    for command in forms:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# The two sentences packet 2 found over-claiming now claim exactly what
# the gate does, in both places that state it.
def test_the_prompt_and_runbook_claim_exactly_the_gated_commands() -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = (root / "prompts" / "claude-merger.md").read_text(encoding="utf-8")
    runbook = (root / "docs" / "operations" / "reviewer-seat.md").read_text(
        encoding="utf-8"
    )
    for text in (prompt, runbook):
        flat = " ".join(text.split())
        # The old over-claim: the gate covering "your reviewer-fix edits"
        # while reviewer-fix itself was not matched at all.
        assert "gates YOUR reviewer-fix edits" not in flat
        assert "gates the Reviewer's *own* reviewer-fix edits" not in flat
        assert "`hermes-orchestrator reviewer-fix`" in flat or (
            "`hermes-orchestrator\nreviewer-fix`" in text
        )
        # Critique F9: the gated set, asserted positively -- every
        # command the gate blocks is named, and the one that looks like
        # it should be is named as NOT gated. A substring check plus
        # `"never" in flat` passed on any prose at all, including the two
        # false sentences F5 found.
        assert "`git commit`" in flat
        assert "`git push`" in flat
        gh_sentence = next(
            sentence
            for sentence in flat.split(". ")
            if "`gh pr merge`" in sentence
        )
        assert "Nothing else is gated" in gh_sentence
        assert "already-pushed pull request head" in gh_sentence
        # And the sentence F5 proved false is gone: a clean worktree is
        # unblocked only for a command the gate can attribute to an argv
        # or gate on the review.
        assert "A clean worktree is never blocked," not in flat
        assert "clean worktree is never blocked for a provable" in flat
        # A command the gate cannot READ (eval, source, a shell given a
        # script) is gated on the review, not refused on a clean tree.
        assert "gated on the review" in flat.lower()
        assert "`eval`" in flat and "`source`" in flat
    assert "outside the hook by construction" in " ".join(prompt.split())
    assert "outside the hook by construction" in " ".join(runbook.split())


# Review contract, identity check: the recorded hash is compared, so any
# change to the snapshot re-blocks -- including one made after the review.
def test_a_changed_snapshot_reblocks(repo: Path, gate) -> None:
    dirty(repo)
    record_review(repo)
    assert gate("git commit -m x")[0] == 0

    (repo / "smuggled.py").write_text("print('sneaky')\n", encoding="utf-8")

    code, reason = gate("git commit -m x")
    assert code == BLOCK_EXIT_CODE
    assert "has not received @ponytail-review" in reason


# Review contract, refusal behavior and replay: a block writes nothing,
# and the identical payload decides identically.
def test_a_block_writes_nothing_and_replays_identically(repo: Path, gate) -> None:
    dirty(repo)
    before = sorted(
        (path.relative_to(repo), path.read_bytes())
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.parts
    )

    first = gate("git commit -m x")
    second = gate("git commit -m x")

    assert first[0] == second[0] == BLOCK_EXIT_CODE
    assert first[1] == second[1]
    # No marker was created by the refusal, and no tracked or untracked
    # file changed: the gate is a decision, not a mutation.
    assert not (repo / ".git" / MARKER_NAME).exists()
    assert sorted(
        (path.relative_to(repo), path.read_bytes())
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.parts
    ) == before
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert status.splitlines() == [" M candidate.py"]


# INFRA-473: `time`, `setsid`, `stdbuf`, `busybox APPLET` and `xargs`
# held the command position, so the shell behind them was never seen:
# each of these exited 0 on a dirty unreviewed tree. They now answer
# exactly as the bare `bash do.sh` does -- 0 clean, 2 dirty naming the
# review and `record`, 0 recorded.
WRAPPED_SHELL_FORMS = (
    ("echo do.sh | xargs bash", "bash"),
    ("xargs bash", "bash"),
    ("xargs -n1 bash do.sh", "bash"),
    ("busybox sh do.sh", "sh"),
    ("busybox ash do.sh", "ash"),
    ("time bash do.sh", "bash"),
    ("time -p bash do.sh", "bash"),
    ("/usr/bin/time -o t.log bash do.sh", "bash"),
    ("setsid bash do.sh", "bash"),
    ("setsid -w bash do.sh", "bash"),
    ("stdbuf -o0 bash do.sh", "bash"),
    ("stdbuf -o 0 bash do.sh", "bash"),
    # Nested: wrappers inside wrappers, and inside a -c script.
    ("time setsid stdbuf -o0 bash do.sh", "bash"),
    ("bash -c 'time ash do.sh'", "ash"),
    # Critique of 01606115, I2: the same shape behind caffeinate,
    # script, watch, ionice, taskset, find -exec, and BSD `xargs -J`
    # (whose value was read as the command). `watch` hands its words to
    # `sh -c`, so a quoted `'bash do.sh'` is the same shell.
    ("caffeinate -i bash do.sh", "bash"),
    ("caffeinate -s bash do.sh", "bash"),
    ("script -q /dev/null bash do.sh", "bash"),
    ("watch bash do.sh", "bash"),
    ("watch -n 1 'bash do.sh'", "bash"),
    ("script -c 'bash do.sh' /dev/null", "bash"),
    ("ionice -c3 bash do.sh", "bash"),
    ("ionice -c 3 bash do.sh", "bash"),
    ("taskset -c 0-3 bash do.sh", "bash"),
    ("chrt -f 1 bash do.sh", "bash"),
    # Second fold (recritique of 454e9cde, items 2-4): every new wrapper
    # with its value options, and short options clustered the way
    # getopt reads them -- `-dn 1`, `-tc 3`, `-qc STRING`. Read as one
    # flag, the VALUE sat where the command word is, and the shell (or
    # verb) behind it was allowed on a dirty unreviewed tree.
    ("caffeinate -i -s -t 5 bash do.sh", "bash"),
    ("caffeinate -it 5 bash do.sh", "bash"),
    ("ionice -c 3 -n 7 bash do.sh", "bash"),
    ("ionice -t bash do.sh", "bash"),
    ("ionice -tc 3 bash do.sh", "bash"),
    ("chrt --rr 1 bash do.sh", "bash"),
    ("taskset -c 0 bash do.sh", "bash"),
    ("taskset 0x1 bash do.sh", "bash"),
    ("script -q -c 'bash do.sh' /dev/null", "bash"),
    ("script -qc 'bash do.sh' /dev/null", "bash"),
    ("watch -n 1 bash do.sh", "bash"),
    ("watch -x bash do.sh", "bash"),
    ("watch -- bash do.sh", "bash"),
    ("watch -dn 1 bash do.sh", "bash"),
    ("watch -xn 1 bash do.sh", "bash"),
    ("xargs -0n 1 bash", "bash"),
    (r"find . -name do.sh -exec bash {} \;", "bash"),
    ("find . -execdir bash {} +", "bash"),
    (r"find . -exec true \; -o -exec bash do.sh \;", "bash"),
    ("xargs -J % bash %", "bash"),
    # xargs substitutes stdin INTO a -c script that holds its
    # replacement string: `echo 'x; git commit -qam y' | xargs -I{}
    # bash -c 'echo {}'` commits (run in a throwaway repository). Read
    # as ordinary at 01606115; now the stdin-fed shell it is.
    ("xargs -I {} bash -c 'echo {}'", "bash"),
    ("xargs -I{} sh -c 'wc -l {}'", "sh"),
)


def test_a_shell_behind_time_setsid_stdbuf_busybox_or_xargs_is_gated(
    repo: Path, gate
) -> None:
    for command, _named in WRAPPED_SHELL_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command, named in WRAPPED_SHELL_FORMS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"a command run through `{named}" in reason, command
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command
        assert "not modeled by the gate" not in reason, command

    record_review(repo)
    for command, _named in WRAPPED_SHELL_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# The same wrappers in front of a guarded verb run it HERE, so it is
# gated and cleared by `record` -- `time git push` used to be refused on
# every tree with no clearing command. `busybox sh -c 'git commit'` used
# to PASS: busybox was an ordinary program whose arguments were data.
def test_a_verb_behind_time_setsid_stdbuf_or_busybox_is_gated(
    repo: Path, gate
) -> None:
    wrapped = (
        ("time git push origin main", "git push"),
        ("setsid git commit -am x", "git commit"),
        ("stdbuf -o0 git commit -am x", "git commit"),
        ("busybox sh -c 'git commit -am x'", "git commit"),
        # Critique of 01606115, I2: chrt/taskset held a LITERAL verb
        # unseen (allowed dirty); caffeinate/watch refused it with no
        # clearing command. All run it here.
        ("chrt -f 1 git commit -am x", "git commit"),
        ("taskset 1 git commit -am x", "git commit"),
        ("caffeinate -i git commit -am x", "git commit"),
        ("ionice -c3 git push origin main", "git push"),
        ("watch -n 1 'git commit -am x'", "git commit"),
        ("watch -x git commit -am x", "git commit"),
        ("script -q /dev/null git commit -am x", "git commit"),
        # Second fold: the forms the recritique of 454e9cde listed, and
        # the getopt clusters that put a value in the command position
        # (each allowed on a dirty unreviewed tree before this fold).
        ("caffeinate -i -s -t 5 git commit", "git commit"),
        ("caffeinate -it 5 git commit", "git commit"),
        ("ionice -c 3 -n 7 git commit", "git commit"),
        ("ionice -t git commit", "git commit"),
        ("ionice -tc 3 git commit", "git commit"),
        ("chrt -f 1 git commit", "git commit"),
        ("chrt --rr 1 git commit", "git commit"),
        ("taskset -c 0 git commit", "git commit"),
        ("taskset 0x1 git commit", "git commit"),
        ("script -q /dev/null git commit", "git commit"),
        ("script -q -c 'git commit' /dev/null", "git commit"),
        ("script -qc 'git commit' /dev/null", "git commit"),
        ("script -qec 'git commit' /dev/null", "git commit"),
        ("script -qc'git commit' /dev/null", "git commit"),
        ("script --command='git commit' /dev/null", "git commit"),
        ("watch -n 1 git commit", "git commit"),
        ("watch -x git commit", "git commit"),
        ("watch -- git commit", "git commit"),
        ("watch -dn 1 git commit", "git commit"),
        ("watch -xn 1 git commit", "git commit"),
        ("time -po out git commit", "git commit"),
        (
            "time bash -c \"setsid sh -c 'stdbuf -o0 git push origin main'\"",
            "git push",
        ),
    )
    for command, _named in wrapped:
        assert gate(command)[0] == 0, command

    dirty(repo)
    for command, named in wrapped:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"{named} is blocked" in reason, command
        assert record_command() in reason, command
        assert "not modeled by the gate" not in reason, command

    record_review(repo)
    for command, _named in wrapped:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# ...while an ordinary program behind them stays the ordinary program it
# is, and a wrapper merely QUOTED in echo or prose is never a command.
WRAPPED_ORDINARY = (
    "time make test",
    "stdbuf -o0 pytest -q",
    "time ./do.sh",
    "setsid ./do.sh",
    "busybox ls",
    "git ls-files | xargs grep -n commit",
    # Kept free by the B1 fix (critique of 01606115): xargs APPENDS, so
    # a literal read-only verb cannot become a guarded one.
    "git diff --name-only | xargs ruff check",
    "git diff --name-only | xargs -r ruff check",
    "ls | xargs git show",
    "xargs -n1 git show --stat",
    "ls | xargs git add",
    "xargs git diff",
    "echo git commit -am x | xargs",
    "ls | xargs -n1 sh -c 'echo $0'",
    "time git status",
    "time -p make test",
    "stdbuf -oL tail -f log",
    "caffeinate -i make test",
    "watch -n 5 git status",
    "script -q /dev/null make test",
    "taskset -c 0 pytest -q",
    "xargs ruff check",
    "xargs git show",
    "xargs git add",
    "echo 'commit: watch and script and caffeinate'",
    "echo time bash do.sh",
    "echo \"xargs bash -c 'git commit -am x'\"",
    'echo "an ash tree" & echo "commit later"',
)


def test_an_ordinary_program_behind_those_wrappers_is_never_gated(
    repo: Path, gate
) -> None:
    for tree in ("clean", "dirty", "recorded"):
        if tree == "dirty":
            dirty(repo)
        if tree == "recorded":
            record_review(repo)
        for command in WRAPPED_ORDINARY:
            code, reason = gate(command)
            assert code == 0, (tree, command, reason)


# The nested shells and substitutions are read with the same classifier
# up to a bound. Past it the hook still DECIDES -- it used to raise
# RecursionError at ~1000 levels (an 8 KB command), an exit that is
# neither allow nor block -- and the decision follows INFRA-463's rule:
# a guarded verb fails closed naming the direct route; an opaque command
# is gated and cleared by `record`.
def test_nesting_past_the_bound_still_decides(repo: Path, gate) -> None:
    verb = "git commit -am x"
    for _ in range(1000):
        verb = f"echo $({verb})"
    opaque = "./do.sh"
    for _ in range(40):
        opaque = f'bash -c "$({opaque})"'

    code, reason = gate(verb)
    assert code == BLOCK_EXIT_CODE, reason
    assert "nested more than 32 levels deep" in reason
    assert "run the guarded command directly" in reason

    assert gate(opaque)[0] == 0
    dirty(repo)
    code, reason = gate(opaque)
    assert code == BLOCK_EXIT_CODE, reason
    assert "nested more than 32 levels deep" in reason
    assert record_command() in reason
    record_review(repo)
    assert gate(opaque)[0] == 0


# Critique of 01606115, B1: xargs APPENDS stdin to the command it runs,
# so the gate reads only a prefix of it. At 01606115 every one of these
# exited 0 on a dirty unreviewed tree (four were run to a real commit in
# a throwaway repository): the verb, the subcommand, or the whole
# command arrived on stdin, or BSD's `-J`/`-R`/`-S` value was read as
# the command. Each is refused on every tree, naming the direct route.
XARGS_FROM_STDIN = (
    "echo commit -am x | xargs git",
    "echo commit | xargs git",
    "printf 'push\\n' | xargs git",
    "echo push origin main | xargs git",
    "echo commit | xargs git -C .",
    "echo commit | xargs -t git",
    "echo commit | xargs /usr/bin/git",
    "echo commit | xargs command git",
    "echo commit | xargs env git",
    "echo commit | xargs time git",
    "echo commit | xargs xargs git",
    "echo git commit -am x | xargs env",
    "echo git commit -am x | xargs time",
    "echo git commit -am x | xargs nice",
    "echo git commit -am x | xargs command",
    "echo git commit -am x | xargs nohup",
    "echo git commit -am x | xargs setsid",
    "echo git commit -am x | xargs stdbuf -o0",
    "echo git commit -am x | xargs busybox",
    "echo git commit -am x | xargs timeout 10",
    "echo 'git commit -am x' | xargs -I{} sh -c '{}'",
    "echo 'git commit -am x' | xargs -I% bash -c %",
    "xargs -J % git commit -am x",
    "echo x | xargs -J % git commit -am %",
    "xargs -R 1 git commit -am x",
    "xargs -S 255 git commit -am x",
    # Second fold: `-0n` is `-0 -n`, so `1` is n's value, not the
    # command (read as one flag, `1` was an ordinary program: allowed).
    "xargs -0n 1 git commit -am x",
    "xargs -tn 1 git push",
    "echo reviewer-fix | xargs hermes-orchestrator",
)


def test_a_command_xargs_takes_from_stdin_is_refused(repo: Path, gate) -> None:
    for tree in ("clean", "dirty", "recorded"):
        if tree == "dirty":
            dirty(repo)
        if tree == "recorded":
            record_review(repo)
        for command in XARGS_FROM_STDIN:
            code, reason = gate(command)
            assert code == BLOCK_EXIT_CODE, (tree, command, reason)
            assert "`xargs` executes its arguments" in reason, command
            assert "run the git command directly" in reason, command


# Critique of 01606115, B2: the xargs branch recursed once per `xargs`,
# so ~1000 of them (a 6 KB command) raised RecursionError; the hook
# exited 1, which does NOT block a PreToolUse call, and the `git commit`
# before the chain ran. The walk is now a loop, so each of these DECIDES
# -- by the ordinary rules, on every tree.
def test_a_long_xargs_chain_decides_without_recursion(repo: Path, gate) -> None:
    crash = "git commit -qam crash; false && " + "xargs " * 1000 + "bash do.sh"
    assert len(crash) > 6000
    gated = (
        crash,
        "xargs -I{} " * 1000 + "bash",
        "xargs env " * 3000 + "bash",
        "busybox xargs " * 3000 + "bash",
        "git commit -am x; " + "xargs " * 2000 + "ls",
    )
    refused = "xargs " * 1000 + "git commit -am x"
    for command in gated:
        assert gate(command)[0] == 0, command[:60]
    assert gate(refused)[0] == BLOCK_EXIT_CODE

    dirty(repo)
    for command in (*gated, refused):
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command[:60], reason)
        assert "RecursionError" not in reason
        assert "could not classify" not in reason

    record_review(repo)
    for command in gated:
        assert gate(command)[0] == 0, command[:60]


# ...and whatever else the classifier ever fails on, the hook refuses
# (exit 2, the only PreToolUse answer that blocks) and names the route.
def test_an_unexpected_classifier_error_fails_closed(
    repo: Path, gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator import codex_ponytail_guard

    def explode(command: object) -> tuple[()]:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(codex_ponytail_guard, "guarded_invocations", explode)
    code, reason = gate("git status")
    assert code == BLOCK_EXIT_CODE
    assert "could not classify this command (RecursionError)" in reason
    assert "run the guarded command directly, on its own line" in reason


# `find` is not read clause by clause (INFRA-473 recritique of 454e9cde,
# operator decision): a line that reaches a guarded verb through `find`
# is refused on every tree, exactly as on main. The fold's clause parser
# read only literal text, and each of these shapes exited 0 at 454e9cde
# on a dirty unreviewed tree -- the first five ran to a real commit in a
# throwaway repository under bash and zsh; `,` and the expanded `;` are
# GNU find's reading.
FIND_REACHING_A_VERB = (
    r"find . -exec true \; -exec git commit -am x \;",
    r"find . -exec true \; -o -exec git commit -am x \;",
    "find . -exec true {} + -exec git commit -am x {} +",
    r"find . -exec sh -c 'git commit -am x' \;",
    r"find . -exec sh -c 'echo {}; git commit -am x' \;",
    r"find t -exec true \; ! -exec git commit -qam x \;",
    r"find t -exec true \; \! -exec git commit -qam x \;",
    r"find t -exec true \; '!' -exec git commit -qam x \;",
    r"E=-exec; find t $E git commit -qam x \;",
    r"find t $(echo -exec) git commit -qam x \;",
    r"find t {-exec,git} commit -qam x \;",
    r"find t -exec gi{} commit -qam x \;",
    r"find t -exec true \; , -exec git commit -qam x \;",
    "find t -exec true $'\\x3b' -exec git commit -qam x {} +",
    "find t -exec true $(printf ';') -exec git commit -qam x {} +",
    "S=';'; find t -exec true $S -exec git commit -qam x {} +",
)


def test_find_reaching_a_guarded_verb_is_refused_on_every_tree(
    repo: Path, gate
) -> None:
    for tree in ("clean", "dirty", "recorded"):
        if tree == "dirty":
            dirty(repo)
        if tree == "recorded":
            record_review(repo)
        for command in FIND_REACHING_A_VERB:
            code, reason = gate(command)
            assert code == BLOCK_EXIT_CODE, (tree, command, reason)


# The accepted over-refusal of that decision: a read-only find whose
# arguments merely NAME a guarded verb is refused too, as it was on
# main. Run the grep without `find -exec` (`git grep`, `rg`) instead.
def test_find_naming_a_verb_is_refused_as_on_main(repo: Path, gate) -> None:
    command = "find . -name '*.py' -exec grep -n commit {} +"
    for tree in ("clean", "dirty"):
        if tree == "dirty":
            dirty(repo)
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (tree, reason)
        assert "`find` executes its arguments" in reason


def test_a_long_watch_chain_and_a_second_script_c_are_decided(
    repo: Path, gate
) -> None:
    import time

    # A `watch` chain re-reads its tail per word; unbounded it outlived
    # the hook's 30 s timeout, which blocks nothing.
    started = time.monotonic()
    assert gate("watch " * 2000 + "git push")[0] == BLOCK_EXIT_CODE
    assert gate("watch " * 2000 + "bash x.sh")[0] == 0
    assert time.monotonic() - started < 5
    dirty(repo)
    assert gate("watch " * 2000 + "bash x.sh")[0] == BLOCK_EXIT_CODE
    # util-linux `script` runs the LAST -c.
    code, _ = gate("script -c ls -c 'git commit -am x' out")
    assert code == BLOCK_EXIT_CODE
    assert gate("script -c ls -c 'bash x.sh' out")[0] == BLOCK_EXIT_CODE


# INFRA-501: four bypass classes from the INFRA-473 critiques, each of
# which exited 0 on a dirty unreviewed tree on main. A shell keyword
# (`!`, `if`/`then`, `while`/`do`, `for`/`do`) or a function definition
# held the command position as an "ordinary program" (or, for `f() {`,
# the `()` was an unmodeled operator refused on every tree); a command
# substitution in a command position -- or one that runs a shell --
# was never read by the fast path; and an interpreter one-liner was an
# ordinary program whose code was data. Each now answers exactly as
# the bare command does: 0 clean, 2 dirty naming the review and
# `record`, 0 once recorded.
KEYWORD_AND_FUNCTION_FORMS = (
    ("! git commit -am x", "git commit"),
    ("if true; then git commit -am x; fi", "git commit"),
    ("if git commit -am x; then echo ok; fi", "git commit"),
    ("if false; then :; elif true; then git push origin main; fi", "git push"),
    ("if false; then :; else git push origin main; fi", "git push"),
    ("while true; do git push origin main; break; done", "git push"),
    ("until false; do git commit -am x; break; done", "git commit"),
    ("for i in 1; do git commit -am x; done", "git commit"),
    ("for i in 1\ndo\n  git push origin main\ndone", "git push"),
    ("function f { git commit -am x; }; f", "git commit"),
    ("function f() { git commit -am x; }; f", "git commit"),
    ("f() { git commit -am x; }; f", "git commit"),
    ("f () { git push origin main; }; f", "git push"),
    # Critique I4: `coproc` is stepped over like the other keywords.
    ("coproc git push origin main", "git push"),
    # Correction 6ccf73a8: bash negates the pipeline AFTER `time`.
    ("time ! git commit -am x", "git commit"),
    ("time -p ! git push origin main", "git push"),
)

OPAQUE_BYPASS_FORMS = (
    ("$(cat do.sh)", "command substitution"),
    ("`cat do.sh`", "command substitution"),
    ("echo $(bash do.sh)", "command substitution"),
    ("echo `bash do.sh`", "command substitution"),
    ("if true; then bash do.sh; fi", "bash"),
    ("! bash do.sh", "bash"),
    (
        "python3 -c \"import os; os.system('git commit -am x')\"",
        "python3",
    ),
    (
        'python3 -c \'import subprocess; subprocess.run(["git","commit","-am","x"])\'',
        "python3",
    ),
    ("python3 -Ic \"import os; os.system('git push origin main')\"", "python3"),
    ("perl -e 'system(\"git commit -am x\")'", "perl"),
    ("perl -e 'exec qw(git push origin main)'", "perl"),
    ("node -e 'require(\"child_process\").execSync(\"git push\")'", "node"),
    ("node --eval='require(\"child_process\").execSync(\"git push\")'", "node"),
    ("ruby -e '`git commit -am x`'", "ruby"),
    ("ruby -e 'system(\"git\", \"push\")'", "ruby"),
    # Critique I1/I2: one check on the whole argument text -- no option
    # parser to step around (`-pe`, `--require X -e`, a valued flag).
    (
        "python3 -c 'import os,sys; os.system(sys.argv[1])' 'git commit -am x'",
        "python3",
    ),
    ("perl -e 'system(@ARGV)' git commit -am x", "perl"),
    ("node -pe 'require(\"child_process\").execSync(\"git push o main\")'", "node"),
    (
        "node --require ./x.js -e "
        "'require(\"child_process\").execSync(\"git push origin main\")'",
        "node",
    ),
    (
        "python3 --check-hash-based-pycs never -c "
        "\"import os; os.system('git commit -am x')\"",
        "python3",
    ),
    ("perl -d:Trace -e 'system(\"git push origin main\")'", "perl"),
    # Critique B2: pypy is an interpreter like python.
    ("pypy3 -c \"import os; os.system('git commit -am x')\"", "pypy3"),
    # Critique I3: an UNQUOTED heredoc body is expanded, so its
    # substitution runs a shell the gate cannot read.
    ("cat <<EOF\n$(bash do.sh)\nEOF", "command substitution"),
    # Critique M2: the stdin forms of the one-liner rule.
    (
        "python3 - <<'EOF'\nimport os\nos.system('git commit -am x')\nEOF",
        "python3 reading a heredoc",
    ),
    (
        "echo \"import os; os.system('git push origin main')\" | python3 -",
        "python3 reading a pipe",
    ),
    (
        "echo \"require('child_process').execSync('git push origin main')\" | node",
        "node reading a pipe",
    ),
)

# Ordinary uses of the same syntax that reach no git: they stay allowed
# on a dirty unreviewed tree (the interpreter rule needs code that could
# reach git AND names a guarded verb or shells out).
INFRA_501_NEGATIVES = (
    "python3 -c 'print(1)'",
    "python3 -c \"import json,sys; print(json.load(sys.stdin)['commit'])\"",
    "python3 -c \"import subprocess; subprocess.run(['ls'])\"",
    "python3 -m pytest -q -k commit",
    "python3 script.py -c 'git commit -am x'",
    "perl -lne 'print if /commit/' log.txt",
    "node -e 'console.log(\"push notification\")'",
    "ruby -e 'puts 1'",
    "if true; then echo commit; fi",
    "if [ -f x ]; then ./do.sh; fi",
    "for c in commit push; do echo $c; done",
    "while read l; do echo $l; done < notes.txt",
    "! grep -q commit notes.txt",
    "f() { echo commit; }; f",
    "echo $(git rev-parse HEAD)",
    "x=$(python3 -c 'print(1)'); echo $x",
    "echo `date`",
    # Critique B2: pypy runs ordinary code and tests like python.
    "pypy3 -c 'print(1)'",
    "pypy3 -m pytest",
    # Critique I1/I2: no git, or no code at all.
    "python3 script.py",
    "python3 -m pytest -k commit",
    # Critique I5: a verb counts only AFTER `git` in the same string or
    # argv, and read-only git through a shell-out is not guarded.
    "node -e 'r.push(\"git\")'",
    "perl -e 'push @x, 1; print \"git\"'",
    "perl -pe 's/git push/deploy/' notes.txt",
    "python3 -c \"import subprocess; "
    "print(subprocess.check_output(['git','rev-parse','HEAD']))\"",
    # Critique I3 / M2: a quoted heredoc is literal; stdin code that
    # names no git verb is ordinary.
    "cat <<'EOF'\n$(bash do.sh)\nEOF",
    "python3 - <<'EOF'\nprint('commit')\nEOF",
    "echo 'print(1)' | python3 -",
    # Correction 6ccf73a8 M4/M5: an interpreter that reads its own code
    # is not a stdin reader; backticks and `open(` are Perl/Ruby only;
    # `execute` is not `exec`; the verb must be git's subcommand.
    "cat <<EOF > notes.md\nuse subprocess to git push\nEOF\npython3 -m pytest -q",
    "git log --oneline | grep commit | "
    "python3 -c 'import subprocess, sys; print(len(sys.stdin.read()))'",
    "python3 - <<'EOF'\nimport pathlib\np = pathlib.Path('notes.md')\n"
    "p.write_text(p.read_text().replace('`git commit`', '`git commit -m`'))\nEOF",
    "python3 -c \"import sqlite3; c = sqlite3.connect('x.db'); "
    "c.execute('insert into t values (?)', ('git push',))\"",
    "python3 -c \"import subprocess; "
    "print(subprocess.check_output(['git','log','--grep','push']))\"",
)


def test_keyword_and_function_forms_gate_the_verb_like_the_bare_command(
    repo: Path, gate
) -> None:
    for command, _named in KEYWORD_AND_FUNCTION_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command, named in KEYWORD_AND_FUNCTION_FORMS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"{named} is blocked because" in reason, (command, reason)
        assert record_command() in reason, command

    record_review(repo)
    for command, _named in KEYWORD_AND_FUNCTION_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)


def test_substitution_and_interpreter_forms_are_gated_on_the_review(
    repo: Path, gate
) -> None:
    for command, _named in OPAQUE_BYPASS_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command, named in OPAQUE_BYPASS_FORMS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert f"a command run through `{named}" in reason, (command, reason)
        assert "@ponytail-review" in reason, command
        assert record_command() in reason, command

    record_review(repo)
    for command, _named in OPAQUE_BYPASS_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)


def test_ordinary_keywords_substitutions_and_interpreters_stay_allowed(
    repo: Path, gate
) -> None:
    dirty(repo)
    for command in INFRA_501_NEGATIVES:
        code, reason = gate(command)
        assert code == 0, (command, reason)


# A pipeline and a subshell keep their INFRA-463 refusal of a literal
# verb: stepping over a keyword does not widen what a structural block
# lets through, and `f() ( ... )` -- a subshell body -- stays refused.
def test_a_keyword_does_not_launder_a_structural_refusal(repo: Path, gate) -> None:
    dirty(repo)
    record_review(repo)
    for command in (
        "if true; then git commit -am x | cat; fi",
        "! git commit -am x &",
        "f() ( git commit -am x ); f",
        "if true; then $(cat which-git.txt) commit -m x; fi",
    ):
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)


# Critique B1: a `cd` that may not run -- behind a shell keyword, a
# `&&`/`||`, or inside a brace group or function body that is only
# defined -- must not move the gate to a CLEAN repository while git
# runs in the dirty one. The working directory is unknown from there
# on, so the guarded verb fails closed on every tree, exactly as after
# an untrackable `cd $DIR`.
def test_a_cd_that_may_not_run_makes_the_directory_unknown(
    repo: Path, tmp_path: Path, gate
) -> None:
    clean = tmp_path / "clean"
    clean.mkdir()
    _git(clean, "init", "-q", "-b", "main")
    _git(clean, "config", "user.email", "reviewer@example.invalid")
    _git(clean, "config", "user.name", "Reviewer")
    (clean / "f.py").write_text("y = 1\n", encoding="utf-8")
    _git(clean, "add", "-A")
    _git(clean, "commit", "-qm", "base")
    forms = [
        f"if false; then cd {clean}; fi; git commit -am x",
        f"while false; do cd {clean}; done; git push origin main",
        f"until true; do cd {clean}; done; git commit -am x",
        f"if true; then :; else cd {clean}; fi; git commit -am x",
        f"for i in; do cd {clean}; done; git commit -am x",
        f"if false; then pushd {clean}; fi; git commit -am x",
        f"f() {{ cd {clean}; }}; git commit -am x",
        f"false && cd {clean}; git commit -am x",
        f"true || cd {clean}; git commit -am x",
        f"{{ false && cd {clean}; }}; git commit -am x",
        f"function f {{ cd {clean}; }}; git commit -am x",
        f"if false; then cd {clean}; fi\ngit commit -am x",
        f"false && cd {clean} || git commit -am x",
        f"cd {clean} | cat; git commit -am x",
        f"f() {{\n  cd {clean}\n}}\ngit commit -am x",
    ]
    for state in ("clean", "dirty", "recorded"):
        if state == "dirty":
            dirty(repo)
        elif state == "recorded":
            record_review(repo)
        for command in forms:
            code, reason = gate(command)
            assert code == BLOCK_EXIT_CODE, (state, command, reason)
            # A pipeline line is refused by the pipeline rule first.
            assert (
                "working directory cannot be tracked" in reason
                or "a pipeline cannot carry" in reason
            ), (command, reason)

    # An unconditional `cd` is still tracked: the clean target allows.
    code, reason = gate(f"cd {clean} && git commit -am x")
    assert code == 0, reason


# Correction 6ccf73a8: a `cd` that surely runs -- after a CLOSED
# construct or function definition, inside or after a plain brace
# group, or where only `&&` separates it from the verb -- is tracked, so
# a clean tree is never blocked for a provable command.
SURELY_RUN_CD_FORMS = (
    "for f in a b; do echo $f; done; cd . && git commit -am x",
    "if git diff --quiet; then echo clean; fi; cd . ; git commit -am x",
    "if git diff --quiet\nthen\n  echo clean\nfi\ncd .\ngit commit -am x",
    "f() { echo hi; }; cd . ; git commit -am x",
    "{ echo a; }; cd .; git commit -am x",
    "{ cd .; }; git commit -am x",
    "git status && cd . && git commit -am x",
    "cd . && cd . && git commit -am x",
)


def test_a_cd_that_surely_runs_is_still_tracked(repo: Path, gate) -> None:
    for command in SURELY_RUN_CD_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)

    dirty(repo)
    for command in SURELY_RUN_CD_FORMS:
        code, reason = gate(command)
        assert code == BLOCK_EXIT_CODE, (command, reason)
        assert "git commit is blocked because" in reason, (command, reason)

    record_review(repo)
    for command in SURELY_RUN_CD_FORMS:
        code, reason = gate(command)
        assert code == 0, (command, reason)
