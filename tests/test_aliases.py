"""INFRA-582 slice 2: the one-release alias layer over the noun CLI.

Every top-level name the base commit (ee7c7fac) offered still parses; a
moved name prints one deprecation line on stderr and otherwise behaves
exactly as its new spelling; the four names Q7 deletes exit 2 naming a
replacement; hook names (typed by installed hooks) stay silent. The
pre-argparse matchers resolve both spellings to the same legacy name.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_orchestrator import claude, codex_ponytail_guard, command_aliases
from hermes_orchestrator.cli import _parser
from tests.test_cli import base_arguments, invoke

#: Every top-level command name of the base commit's parser (148).
BASE_COMMANDS = [
    "account-switch",
    "adopt-hooks",
    "advance-review",
    "advance-review-status",
    "aggregate-pr",
    "artifact-dir",
    "assignment-hold",
    "assignment-link-residual",
    "assignment-supersede",
    "baseline-fingerprint",
    "baseline-fingerprint-import",
    "baseline-manifest-check",
    "baseline-scorecard",
    "baseline-trial",
    "board",
    "builder-seat-retire",
    "builder-seats",
    "candidate",
    "candidate-ready",
    "candidate-withdraw",
    "channel-trust-capture",
    "channel-trust-confirm",
    "channel-trust-recover",
    "checkout-guard",
    "child-start",
    "child-stop",
    "ci-failure-regroup",
    "ci-repair-abandon",
    "ci-repair-begin",
    "ci-repair-escalate",
    "ci-repair-merged",
    "ci-settle",
    "claude-launch",
    "claude-shell-init",
    "cmux-focus",
    "cmux-hook",
    "command-permit",
    "completion-dispose",
    "config-adopt",
    "credential-renewal",
    "daemon",
    "dashboard",
    "decision-import",
    "deploy-install",
    "deploy-render",
    "deploy-serve-enable",
    "deploy-status",
    "deploy-uninstall",
    "duo-check",
    "env",
    "explain",
    "failed-launch-reseat",
    "failed-launch-residue-reconcile",
    "first-turn-gate",
    "harness-command",
    "hermes-command",
    "hooks-install",
    "hooks-verify",
    "host-pressure",
    "init",
    "intake-ack",
    "intake-fetch",
    "intake-poll",
    "intake-signal",
    "integration-reconcile",
    "issue-requeue",
    "jobs",
    "lane-intent",
    "lead-instruct",
    "mcp-keychain-exec",
    "merge-reconcile",
    "merge-settle",
    "merger-channel-reconcile",
    "merger-turn",
    "migration-env",
    "observe",
    "orchestrator-workspace",
    "orientation",
    "outcome-consume",
    "packet-fetch",
    "photon-gateway",
    "post-merge-ab-retry",
    "project-decommission",
    "project-decommission-recover",
    "provider-probe",
    "queue-add",
    "queue-complete",
    "queue-list",
    "reconcile",
    "rehome-lead",
    "remote-auth-init",
    "request-rotation",
    "restart-stalled-lead",
    "restore-channel",
    "resume-gate",
    "review-attest-administrative",
    "review-context",
    "review-gate",
    "review-hold",
    "review-hold-revision",
    "review-reassess",
    "review-resume",
    "reviewer-fix",
    "reviewer-seat",
    "rework-lease-reconcile",
    "roles",
    "rotate-lead",
    "runtime-activate",
    "runtime-exec",
    "scratch-worktree",
    "seat-state",
    "seat-store",
    "serve-console",
    "settle",
    "sol-task-reconcile",
    "sol-task-retire",
    "start-lane",
    "status",
    "stop-callback",
    "stray-report",
    "stuck",
    "subagent-gate",
    "submit-handoff",
    "submit-review",
    "system-resume",
    "system-status",
    "system-wind-down",
    "target-issue",
    "target-issue-ack",
    "tell",
    "token-census",
    "token-cost",
    "unwind-harness-followup",
    "verdict-recover",
    "verdict-skew-recover",
    "verification",
    "verify",
    "verify-check",
    "wake-deliver-administrative",
    "wake-legacy-requeue",
    "wake-pending-reconcile",
    "wake-reconcile-terminal-turn",
    "wake-stall-completed-turn",
    "work",
    "work-context",
    "work-graph",
    "worktree-cleanup",
    "worktree-relocate",
]

#: The base commit's second-level verbs, each of which must still parse.
BASE_VERBS = {
    "aggregate-pr": [
        "designate",
        "exclude",
        "finalize",
        "integrate",
        "land",
        "open",
        "prepare",
        "reconcile",
        "redesignate",
        "release",
        "stack",
    ],
    "baseline-trial": ["pairs", "record", "summary"],
    "candidate": ["submit"],
    "command-permit": ["holder", "report", "run"],
    "jobs": ["migrate-launchd"],
    "reviewer-seat": ["bind", "register", "rotate"],
    "roles": ["status", "validate"],
    "scratch-worktree": ["add", "remove"],
    "verification": ["baseline"],
    "work": ["add", "park", "unpark"],
    "work-graph": [
        "bind",
        "drift",
        "import",
        "inspect",
        "linear-reconcile",
        "linear-sync",
        "reconcile",
        "remove-edge",
        "repair-worktree-identities",
        "return-scope",
        "set-state",
        "show",
        "upsert-edge",
        "upsert-node",
    ],
}

CLAIM = ["--project", "d", "--cell", "c", "--session", "s", "--instruction", "i"]

DELETED = ("cmux-focus", "decision-import", "queue-complete", "wake-legacy-requeue")


def _help_exit(argv: list[str], capsys: pytest.CaptureFixture[str]) -> int:
    with pytest.raises(SystemExit) as raised:
        _parser().parse_args(argv)
    capsys.readouterr()
    return int(raised.value.code or 0)


def test_the_base_commit_offered_148_top_level_names() -> None:
    assert len(BASE_COMMANDS) == len(set(BASE_COMMANDS)) == 148


@pytest.mark.parametrize("name", [n for n in BASE_COMMANDS if n not in DELETED])
def test_every_base_top_level_name_still_parses(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for verb in BASE_VERBS.get(name, [None]):
        argv = [name, "--help"] if verb is None else [name, verb, "--help"]
        assert _help_exit(argv, capsys) == 0, argv


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (["status"], ["system", "status"]),
        (["system-resume", "--reason", "r"], ["system", "on", "--reason", "r"]),
        (
            ["system-wind-down", "--reason", "r"],
            ["system", "off", "--reason", "r"],
        ),
        (
            ["work", "park", "ENG-1", "--reason", "r"],
            ["issue", "park", "ENG-1", "--reason", "r"],
        ),
        (
            ["target-issue", "ENG-1", *CLAIM],
            ["issue", "claim", "ENG-1", *CLAIM],
        ),
        (["work-graph", "show", "--project", "d"], ["graph", "show", "--project", "d"]),
        (["token-cost"], ["tools", "token-cost"]),
        (["hooks-verify", "--profile", "p"], ["hook", "verify", "--profile", "p"]),
        (["review-gate"], ["hook", "review-gate"]),
    ],
)
def test_an_alias_parses_to_the_same_namespace_as_its_new_spelling(
    old: list[str], new: list[str]
) -> None:
    assert vars(_parser().parse_args(old)) == vars(_parser().parse_args(new))


def test_an_alias_notes_its_new_name_on_stderr_and_leaves_stdout_identical(
    configured_repo: tuple[Path, Path],
) -> None:
    arguments = base_arguments(configured_repo)
    assert invoke([*arguments, "init"]).exit_code == 0

    old = invoke([*arguments, "status", "--json"])
    new = invoke([*arguments, "system", "status", "--json"])

    assert (old.exit_code, new.exit_code) == (0, 0)
    assert old.stdout == new.stdout
    json.loads(old.stdout)
    assert new.stderr == ""
    assert old.stderr == (
        "deprecated: 'status' is now 'system status' (alias removed in the next "
        "release)\n"
    )


def test_path_flags_after_the_command_still_find_the_alias(
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, state_dir = configured_repo
    assert invoke([*base_arguments(configured_repo), "init"]).exit_code == 0

    result = invoke(
        [
            "work-graph",
            "show",
            "--project",
            "demo",
            "--json",
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
        ]
    )

    assert result.exit_code == 0, result.stderr
    assert result.stderr.startswith("deprecated: 'work-graph' is now 'graph'")


def test_candidate_keeps_only_its_two_word_alias() -> None:
    """INFRA-600 (critique item 2): ``candidate`` alone is dropped from
    MOVED (it never named a real command on its own -- ee7c7fac's flat
    parser required the ``submit`` action word), leaving only
    ``candidate submit``. ee7c7fac's own flags (``--json``) could
    legally sit before that word; the alias still finds it there."""

    args = _parser().parse_args(["candidate", "--json", "submit", "INFRA-1"])
    assert (args.issue_id, args.json) == ("INFRA-1", True)

    with pytest.raises(SystemExit) as raised:
        _parser().parse_args(["candidate", "INFRA-1"])
    assert raised.value.code == 2


def test_repo_root_abbreviation_no_longer_parses(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-600 (critique item 1): ``allow_abbrev=False`` on the root
    parser closes off ``--repo`` as an unambiguous abbreviation of
    ``--repo-root`` -- a scanner recognizing only the full spelling
    could otherwise miss the subcommand it shifts past
    (``--repo /r review fix``). The full spelling still parses."""

    fix_args = [
        "review",
        "fix",
        "--project",
        "d",
        "--issue",
        "i",
        "--submitted",
        "s",
        "--message",
        "m",
        "--verify",
        "v",
    ]

    with pytest.raises(SystemExit) as raised:
        _parser().parse_args(["--repo", "/r", *fix_args])
    capsys.readouterr()
    assert raised.value.code == 2

    args = _parser().parse_args(["--repo-root", "/r", *fix_args])
    assert str(args.repo_root) == "/r"


@pytest.mark.parametrize("name", DELETED)
def test_a_deleted_name_exits_2_naming_its_replacement(
    name: str, configured_repo: tuple[Path, Path]
) -> None:
    result = invoke([*base_arguments(configured_repo), name])

    assert result.exit_code == 2
    assert result.stdout == ""
    replacement = command_aliases.DELETED[name]
    assert f"removed: '{name}'" in result.stderr
    assert replacement in result.stderr


@pytest.mark.parametrize("name", command_aliases.HOOK_COMMANDS)
def test_hook_names_are_silent_and_keep_their_command(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    rewritten, notice = command_aliases.rewrite([name, "--flag"])
    assert rewritten == ["hook", name, "--flag"]
    assert notice is None
    assert _help_exit([name, "--help"], capsys) == 0


def test_the_hidden_nouns_are_absent_from_the_root_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _help_exit(["--help"], capsys) == 0
    _parser().print_help()
    choices = capsys.readouterr().out.split("{", 1)[1].split("}", 1)[0].split(",")
    assert choices[: len(command_aliases.VISIBLE_NOUNS)] == list(
        command_aliases.VISIBLE_NOUNS
    )
    for noun in command_aliases.HIDDEN_NOUNS:
        assert noun not in choices


@pytest.mark.parametrize(
    "command",
    [
        "hermes-orchestrator reviewer-fix submit --project demo",
        "hermes-orchestrator review fix submit --project demo",
        "hermes-orchestrator --repo-root /r review fix submit",
        ["hermes-orchestrator", "review", "fix", "submit"],
        # INFRA-600 (critique B1): argparse's own ``--`` separator is
        # legal between a noun and its verb and is invisible to
        # argparse's subcommand resolution, so it must be invisible to
        # the gate too -- as a shell string, as an argv list, behind
        # the ``harness`` launcher basename, with extra whitespace, and
        # across a shell line continuation.
        "hermes-orchestrator review -- fix submit --project demo",
        ["hermes-orchestrator", "review", "--", "fix", "submit"],
        "harness review -- fix submit --project demo",
        "hermes-orchestrator   review    --   fix   submit  --project   demo",
        "hermes-orchestrator review --\\\nfix submit --project demo",
    ],
)
def test_the_review_gate_guards_both_reviewer_fix_spellings(
    command: object,
) -> None:
    assert (
        codex_ponytail_guard.guarded_subcommand(command)
        == codex_ponytail_guard.REVIEWER_FIX_COMMAND
    )


@pytest.mark.parametrize(
    "command",
    [
        "hermes-orchestrator review submit --project demo",
        "hermes-orchestrator review hold ENG-1",
        # INFRA-600 (critique B1): the ``--`` separator must not turn an
        # unrelated verb into a false trigger either -- the conservative
        # superset is "review ... fix", not "review ... anything".
        "hermes-orchestrator review -- submit --project demo",
        "hermes-orchestrator review -- hold ENG-1",
    ],
)
def test_the_review_gate_ignores_other_review_verbs(command: str) -> None:
    assert codex_ponytail_guard.guarded_subcommand(command) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("target-issue ENG-1", "issue claim ENG-1"),
        ("candidate submit ENG-1", "issue submit ENG-1"),
        # INFRA-600 (critique B1): the ``--`` separator between the noun
        # and its verb resolves to the same legacy name here too.
        ("target-issue ENG-1", "issue -- claim ENG-1"),
    ],
)
def test_the_mutation_classifier_accepts_both_spellings(old: str, new: str) -> None:
    classified = claude.classify_bash_mutation(f"hermes-orchestrator {old}")
    assert classified is not None
    assert claude.classify_bash_mutation(f"hermes-orchestrator {new}") == classified


def test_every_moved_spelling_resolves_back_to_its_legacy_name() -> None:
    for old, new in command_aliases.MOVED.items():
        if old == ("candidate",):
            continue
        assert command_aliases.legacy_command([*new, "--json"]) == old[0], new


def _root_choices() -> set[str]:
    import argparse

    commands = next(
        action
        for action in _parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return set(commands.choices)


def test_every_root_name_has_exactly_one_disposition() -> None:
    """INFRA-600 (correction a34949b5, packet 3): the root parser's
    choices are exactly the union of the tables that leave a name at the
    root -- the nouns, the kept names and the pending names -- and those
    tables never overlap, so a new command cannot land without one. The
    tables that take a name OFF the root (moved, hook, deleted) never
    name a root choice, except a kept name whose verb alone moved
    (``work park``)."""

    tables = {
        "nouns": {*command_aliases.VISIBLE_NOUNS, *command_aliases.HIDDEN_NOUNS},
        "kept": set(command_aliases.KEPT_COMMANDS),
        "pending": set(command_aliases.PENDING),
    }
    names = [name for table in tables.values() for name in table]
    assert len(names) == len(set(names)), "a name sits in two root tables"
    assert _root_choices() == set(names)

    kept = tables["kept"]
    moved_off = {old[0] for old in command_aliases.MOVED} - kept
    for table in (
        moved_off,
        command_aliases.HOOK_COMMANDS,
        set(command_aliases.DELETED),
    ):
        assert not (table & _root_choices())


ISSUE_RELEASE = ["--project", "demo", "--issue", "ENG-1", "--reason", "idle", "--json"]


@pytest.mark.parametrize(
    "argv",
    [
        ["issue-release", *ISSUE_RELEASE],
        ["issue", "release", *ISSUE_RELEASE],
        ["issue", "--repo-root", "/r", "release", *ISSUE_RELEASE],
    ],
)
def test_issue_release_parses_to_main_s_namespace(argv: list[str]) -> None:
    """``issue-release`` (INFRA-594) keeps origin/main's namespace under
    both spellings: the same ``command`` its dispatch matches, and the
    same fields."""

    args = vars(_parser().parse_args(argv))
    args.pop("repo_root")
    assert args == {
        "command": "issue-release",
        "project": "demo",
        "issue_id": "ENG-1",
        "reason": "idle",
        "json": True,
        "state_dir": None,
    }
    assert command_aliases.legacy_command_of_argv(argv) == "issue-release"


FIX = [
    "--project", "p", "--issue", "I", "--submitted", "s", "--message", "m",
    "--verify", "true",
]  # fmt: skip
MERGED = [
    "--project", "p", "--merge-sha", "a", "--corrective-merge-sha", "b",
    "--corrective-head", "c", "--pr", "1", "--branch", "x",
]  # fmt: skip


@pytest.mark.parametrize(
    "argv",
    [
        ["review", "--repo-root", "/r", "fix", *FIX],
        ["review", "--state-dir=/s", "fix", *FIX],
        ["review", "--state-dir", "/s", "--repo-root", "/r", "fix", *FIX],
        ["review", "--repo-root=/r", "--", "fix", *FIX],
        ["--", "review", "--", "fix", *FIX],
        ["--repo-root", "/r", "review", "--state-dir", "/s", "fix", *FIX],
        ["issue", "--repo-root", "/r", "claim", "ENG-1", *CLAIM],
        ["issue", "--state-dir=/s", "--", "claim", "ENG-1", *CLAIM],
        [
            "merge",
            "--state-dir",
            "/s",
            "ci-repair",
            "--repo-root=/r",
            "merged",
            *MERGED,
        ],
        ["merge", "--", "ci-repair", "--", "merged", *MERGED],
        ["reviewer-fix", "--repo-root", "/r", *FIX],
    ],
)
def test_the_resolver_agrees_with_argparse_on_interleaved_root_options(
    argv: list[str],
) -> None:
    """INFRA-600 (correction a34949b5, packet 1): the one pre-argparse
    resolver names the command argparse itself dispatches, wherever a
    root option or ``--`` sits between the command words."""

    parsed, extra = _parser().parse_known_args(argv)
    assert extra == []
    assert command_aliases.legacy_command_of_argv(argv) == parsed.command
