"""INFRA-582 slice 2: the one-release alias layer for the noun-verb CLI.

``docs/cli-redesign.md`` (section 5.1, decisions Q7-Q9) moves the flat
top-level command list under a handful of nouns. For one release every
old spelling keeps working: :func:`rewrite` turns it into the new
spelling before argparse sees it, and the parser's leaf keeps the old
``args.command`` value (``set_defaults``), so dispatch is unchanged.

Four tables, one per disposition:

* :data:`MOVED` -- an old spelling and its new one. Typing the old one
  prints ONE ``deprecated:`` line on stderr (never stdout, so ``--json``
  output is byte-identical) and continues.
* :data:`HOOK_COMMANDS` -- names an installed hook, a launcher or a
  generated shell function types. They move under the hidden ``hook``
  noun but stay silent: a hook's stderr is shown to the agent.
* :data:`DELETED` -- the four names Q7 removes. They exit 2 naming the
  replacement; their handlers go in slice 8.
* :data:`PENDING` -- names whose new home needs a flag merge, a repair
  or a workflow slice. They stay top-level, silent and unchanged here.

:func:`legacy_command` is the reverse map for the matchers that read a
command line before (or without) argparse: it names the ``args.command``
value either spelling dispatches to.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType

#: The only options the root parser accepts before the subcommand.
_ROOT_VALUE_OPTIONS = frozenset({"--repo-root", "--state-dir"})

#: The nouns shown in ``--help``.
VISIBLE_NOUNS: tuple[str, ...] = (
    "issue",
    "seat",
    "review",
    "merge",
    "system",
    "packet",
    # INFRA-615: archive/unarchive a project.
    "project",
    # INFRA-618: show/write a role's operator memory.
    "memory",
)
#: Nouns that parse but are hidden from ``--help`` (decision Q8).
HIDDEN_NOUNS: tuple[str, ...] = ("hook", "tools", "graph")
#: Old top-level names that are also the final spelling.
KEPT_COMMANDS: tuple[str, ...] = (
    "env",
    "explain",
    "board",
    "stuck",
    "work",
    # INFRA-599: the one command a seat runs for any offer.
    "next",
    # INFRA-626: the one supported restart (``harness restart``).
    "restart",
)

#: Hook entry points: silent, moved under ``hook``. Each keeps its name,
#: so ``hook <name>`` dispatches exactly as ``<name>`` did.
HOOK_COMMANDS: frozenset[str] = frozenset(
    {
        "target-issue-ack",
        "subagent-gate",
        "review-gate",
        "checkout-guard",
        "resume-gate",
        "first-turn-gate",
        "harness-command",
        "hermes-command",
        "child-start",
        "child-stop",
        "mcp-keychain-exec",
        "stop-callback",
        "seat-session-start",
        "codex-seat-exec",
        "cmux-hook",
        "claude-launch",
        "claude-shell-init",
        "intake-poll",
        "intake-signal",
        "outcome-consume",
    }
)

#: Tool entry points that keep their names under the hidden ``tools``
#: noun (decision Q8).
TOOLS_KEPT: frozenset[str] = frozenset(
    {
        "scratch-worktree",
        "duo-check",
        "provider-probe",
        "credential-renewal",
        "seat-store",
        "jobs",
        "token-cost",
        "token-census",
        "project-decommission",
        "serve-console",
        "photon-gateway",
        "migration-env",
        "verify",
    }
)


def _moved() -> dict[tuple[str, ...], tuple[str, ...]]:
    moved: dict[tuple[str, ...], tuple[str, ...]] = {
        # issue
        ("work", "park"): ("issue", "park"),
        ("work", "unpark"): ("issue", "unpark"),
        ("target-issue",): ("issue", "claim"),
        ("issue-requeue",): ("issue", "requeue"),
        ("issue-release",): ("issue", "release"),
        ("settle",): ("issue", "complete"),
        ("candidate", "submit"): ("issue", "submit"),
        # seat (Q9: one noun for every seat kind)
        ("lead-instruct",): ("seat", "brief"),
        ("rotate-lead",): ("seat", "rotate"),
        ("builder-seat-retire",): ("seat", "retire"),
        # review
        ("submit-review",): ("review", "submit"),
        ("review-hold",): ("review", "hold"),
        ("review-resume",): ("review", "resume"),
        ("reviewer-fix",): ("review", "fix"),
        ("candidate-withdraw",): ("review", "withdraw"),
        # merge
        ("merge-settle",): ("merge", "settle"),
        ("aggregate-pr",): ("merge", "aggregate"),
        ("ci-repair-merged",): ("merge", "ci-repair", "merged"),
        ("ci-repair-begin",): ("merge", "ci-repair", "begin"),
        ("ci-repair-abandon",): ("merge", "ci-repair", "abandon"),
        ("ci-repair-escalate",): ("merge", "ci-repair", "escalate"),
        ("ci-failure-regroup",): ("merge", "ci-repair", "regroup"),
        # system
        ("status",): ("system", "status"),
        ("system-wind-down",): ("system", "off"),
        ("system-resume",): ("system", "on"),
        ("daemon",): ("system", "daemon"),
        # packet
        ("intake-fetch",): ("packet", "fetch"),
        ("intake-ack",): ("packet", "ack"),
        # hook (operator-typed, so these two do print the notice)
        ("hooks-install",): ("hook", "install"),
        ("hooks-verify",): ("hook", "verify"),
        # graph (hidden)
        ("work-graph",): ("graph",),
        # tools (hidden)
        ("baseline-manifest-check",): ("tools", "baseline", "manifest-check"),
        ("baseline-fingerprint",): ("tools", "baseline", "fingerprint"),
        ("baseline-fingerprint-import",): ("tools", "baseline", "fingerprint-import"),
        ("baseline-scorecard",): ("tools", "baseline", "scorecard"),
        ("baseline-trial",): ("tools", "baseline", "trial"),
        ("remote-auth-init",): ("tools", "deploy", "remote-auth-init"),
        ("deploy-render",): ("tools", "deploy", "render"),
        ("deploy-install",): ("tools", "deploy", "install"),
        ("deploy-uninstall",): ("tools", "deploy", "uninstall"),
        ("deploy-status",): ("tools", "deploy", "status"),
        ("deploy-serve-enable",): ("tools", "deploy", "serve-enable"),
    }
    for name in TOOLS_KEPT:
        moved[(name,)] = ("tools", name)
    return moved


#: Old spelling -> new spelling (each a token tuple).
MOVED: Mapping[tuple[str, ...], tuple[str, ...]] = MappingProxyType(_moved())

#: Q7 deletions -> the replacement named in the exit-2 message.
DELETED: Mapping[str, str] = MappingProxyType(
    {
        "queue-complete": "issue complete",
        "cmux-focus": "seat brief",
        "wake-legacy-requeue": "stuck",
        "decision-import": "hermes-command (intent apply_operator_decision)",
    }
)

#: Names left top-level and silent in slice 2, with the design's target.
#: Each needs a flag merge, a repair verb or a workflow the later slices
#: build; until then the old spelling is the only one.
PENDING: Mapping[str, str] = MappingProxyType(
    {
        "decision": "seat decision",
        "init": "system on",
        "queue-add": "issue add",
        "queue-list": "board --queue",
        "artifact-dir": "explain issue --artifact-dir",
        "completion-dispose": "issue complete --disposition",
        "system-status": "system status",
        "observe": "system status --watch",
        "reconcile": "system daemon --once / repair lane",
        "dashboard": "board --detail",
        "orchestrator-workspace": "seat start --role coordinator / repair seat",
        "candidate-ready": "issue submit",
        "merger-turn": "merge settle --turn",
        "review-reassess": "review resume --reassess",
        "review-hold-revision": "explain review",
        "advance-review": "review submit --advance",
        "advance-review-status": "explain review",
        "ci-settle": "merge settle --ci",
        "post-merge-ab-retry": "merge settle --ab-retry",
        "runtime-activate": "topology apply --runtime",
        "config-adopt": "topology apply --config",
        "runtime-exec": "system daemon --exec",
        "account-switch": "seat move-account / tools account",
        "tell": "seat brief --seat",
        "seat-state": "explain seat",
        "packet-fetch": "packet fetch",
        "review-context": "explain seat --session",
        "reviewer-seat": "seat start/rotate --role reviewer",
        "command-permit": "hook command-permit run / system status --permits",
        "work-context": "explain seat --session",
        "orientation": "explain seat --session --orientation",
        "stray-report": "system status --strays",
        "roles": "topology apply --plan / system status --roles",
        "host-pressure": "system status --host",
        "assignment-hold": "issue claim --hold",
        "assignment-supersede": "issue claim --supersede",
        "builder-seats": "board --seats",
        "verify-check": "tools verify --check",
        "verification": "tools verify --baseline",
        "start-lane": "seat start",
        "lane-intent": "seat start --intent",
        "request-rotation": "seat relaunch-fresh",
        "submit-handoff": "seat relaunch-fresh --submit-handoff",
        "worktree-cleanup": "repair worktree",
        "unwind-harness-followup": "repair assignment",
        "assignment-link-residual": "repair assignment",
        "merge-reconcile": "repair merge",
        "integration-reconcile": "repair merge",
        "rework-lease-reconcile": "repair merge",
        "verdict-skew-recover": "repair verdict",
        "verdict-recover": "repair verdict",
        "review-attest-administrative": "repair verdict",
        "merger-channel-reconcile": "repair channel",
        "worktree-relocate": "repair worktree",
        "worktree-restore": "repair worktree",
        "wake-pending-reconcile": "repair wake",
        "wake-stall-completed-turn": "repair wake",
        "wake-reconcile-terminal-turn": "repair wake",
        "wake-deliver-administrative": "repair wake --administrative",
        "channel-trust-capture": "repair channel",
        "channel-trust-confirm": "seat start / repair channel",
        "channel-trust-recover": "repair channel",
        "failed-launch-reseat": "repair seat",
        "failed-launch-residue-reconcile": "repair seat --residue",
        "restart-stalled-lead": "repair seat",
        "adopt-hooks": "repair seat --hooks",
        "rehome-lead": "repair seat --rehome",
        "restore-channel": "repair channel",
        "sol-task-reconcile": "repair task",
        "sol-task-retire": "repair task --retire",
        "project-decommission-recover": "repair project",
        # INFRA-586/587/578 jobs and seat-credential commands: the
        # launch wrapper and the scheduled jobs type these names, so they
        # stay put until the slice that moves their callers too.
        "grant": "seat grant",
        "credential": "tools credential",
        "seat-credential-exec": "hook seat-credential-exec",
        "usage-census": "tools usage-census",
        "stall-surface": "tools stall-surface",
    }
)


def _legacy_by_new() -> dict[tuple[str, ...], str]:
    reverse: dict[tuple[str, ...], str] = {}
    for old, new in MOVED.items():
        reverse[new] = old[0]
    for name in HOOK_COMMANDS:
        reverse[("hook", name)] = name
    return reverse


#: New spelling -> the ``args.command`` value its leaf dispatches as.
LEGACY_BY_NEW: Mapping[tuple[str, ...], str] = MappingProxyType(_legacy_by_new())


class RemovedCommand(Exception):
    """A Q7-deleted name was typed; the message is the exit-2 line."""


def _skip_separators(argv: Sequence[str], index: int) -> int:
    """The index of the next token at or after ``index`` that is neither
    a root value option (``--repo-root``/``--state-dir``, spaced or
    ``=``, with its value) nor a ``--`` separator.

    INFRA-600 (correction a34949b5, packet 1): argparse accepts both
    wherever a subcommand word is due -- before the noun, between the
    noun and its verb and between a verb and its sub-verb -- because
    every nested parser also takes the two root options
    (``cli._accept_path_flags_after_subcommand``) and ``--`` only marks
    the rest of that parser's line positional. So this ONE skipper is
    used before every command word, and every pre-argparse matcher that
    names a command (the review gate, the rotation classifier, offline
    replay, the provisional permit) resolves the same argv to the same
    command argparse dispatches. It skips a little more than argparse
    (options after a ``--``, repeated ``--``), which argparse refuses
    anyway; a gate reading them as the command errs to guarding.
    """

    while index < len(argv):
        token = argv[index]
        if token == "--":
            index += 1
        elif token in _ROOT_VALUE_OPTIONS:
            index += 2
        elif any(token.startswith(f"{option}=") for option in _ROOT_VALUE_OPTIONS):
            index += 1
        else:
            return index
    return index


def command_index(argv: Sequence[str]) -> int | None:
    """Index of the subcommand token: the first token after the root's
    ``--repo-root``/``--state-dir`` (spaced or ``=``) and any ``--``
    separators (argparse drops them; they never name the subcommand)
    that is not an option. None when there is none, or the first
    remaining token is another option."""

    index = _skip_separators(argv, 0)
    if index >= len(argv) or argv[index].startswith("-"):
        return None
    return index


def deprecation_notice(old: Sequence[str], new: Sequence[str]) -> str:
    return (
        f"deprecated: {' '.join(old)!r} is now {' '.join(new)!r} "
        "(alias removed in the next release)"
    )


def removed_notice(name: str) -> str:
    return f"removed: {name!r}; use {DELETED[name]!r}"


#: ee7c7fac's flat ``candidate`` parser's own value-taking flag: one
#: token to skip past when hunting for the bare ``submit`` action word
#: among ``candidate``'s legal flag placements, so a ``--correction``
#: value is never mistaken for the action (INFRA-600 critique item 2).
_CANDIDATE_VALUE_OPTIONS = frozenset({"--correction"})


def _candidate_submit_tail(tail: list[str]) -> list[str] | None:
    """``tail`` (the tokens after ``candidate``) with its one literal
    ``submit`` action word dropped, wherever ee7c7fac's flat parser
    tolerated it: ``action`` (``choices=("submit",)``) and ``issue_id``
    were plain positionals free to interleave with the ``--json``/
    ``--correction`` flags (``candidate --json submit ENG-1``), unlike
    a real subparser's verb, which must lead. None when no such word
    is present -- ``candidate ENG-1`` was never valid either, and stays
    that way, unrewritten, reaching argparse's own "invalid choice" the
    same way.
    """

    index = 0
    while index < len(tail):
        token = tail[index]
        if token == "submit":
            return [*tail[:index], *tail[index + 1 :]]
        if token in _CANDIDATE_VALUE_OPTIONS:
            index += 2
            continue
        if any(token.startswith(f"{option}=") for option in _CANDIDATE_VALUE_OPTIONS):
            index += 1
            continue
        index += 1
    return None


def rewrite(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Return ``argv`` in the new spelling, and the deprecation line to
    print (None for a new spelling, a kept name or a hook name).

    Raises :class:`RemovedCommand` for a Q7-deleted name.
    """

    tokens = list(argv)
    index = command_index(tokens)
    if index is None:
        return tokens, None
    name = tokens[index]
    if name in DELETED:
        raise RemovedCommand(removed_notice(name))
    if name in HOOK_COMMANDS:
        return [*tokens[:index], "hook", *tokens[index:]], None
    # The verb of a two-word old spelling (``work park``) may sit after
    # root options / ``--`` just as a new spelling's may; those tokens are
    # kept, after the new words, where every leaf still accepts them.
    verb = _skip_separators(tokens, index + 1)
    between = tokens[index + 1 : verb]
    if verb < len(tokens):
        new = MOVED.get((name, tokens[verb]))
        if new is not None:
            rewritten = [*tokens[:index], *new, *between, *tokens[verb + 1 :]]
            return rewritten, deprecation_notice((name, tokens[verb]), new)
    new = MOVED.get((name,))
    if new is not None:
        rewritten = [*tokens[:index], *new, *tokens[index + 1 :]]
        return rewritten, deprecation_notice((name,), new)
    if name == "candidate":
        tail = _candidate_submit_tail(tokens[index + 1 :])
        if tail is not None:
            new = MOVED[("candidate", "submit")]
            return [*tokens[:index], *new, *tail], deprecation_notice(
                ("candidate", "submit"), new
            )
    return tokens, None


def _command_words(words: Sequence[str]) -> list[tuple[int, str]]:
    """Up to three leading command words of ``words`` with their
    indexes, skipping what :func:`_skip_separators` skips before each
    one and stopping at any other option."""

    found: list[tuple[int, str]] = []
    index = 0
    while len(found) < 3:
        index = _skip_separators(words, index)
        if index >= len(words) or words[index].startswith("-"):
            break
        found.append((index, words[index]))
        index += 1
    return found


def resolve_words(words: Sequence[str]) -> tuple[str, int] | None:
    """``(legacy name, words consumed)`` for the command words starting
    at the subcommand token: a new spelling consumes its noun and verb
    words (``["issue", "claim", "X"]`` -> ``("target-issue", 2)``); any
    other first word is its own name and consumes one word.

    A ``--`` separator or a root value option between the noun and its
    verb (``["review", "--", "fix"]``, ``["review", "--repo-root", "/r",
    "fix"]``, ``["issue", "--state-dir=/s", "claim"]``) is invisible to
    argparse's own subcommand resolution, so it is skipped here too
    (:func:`_skip_separators`) and counted in ``words consumed`` (the
    caller's index still lands past it)."""

    if not words:
        return None
    found = _command_words(words)
    if not found:
        return None
    filtered = tuple(word for _, word in found)
    for width in (3, 2, 1):
        if len(filtered) < width:
            continue
        legacy = LEGACY_BY_NEW.get(filtered[:width])
        if legacy is not None:
            return legacy, found[width - 1][0] + 1
    return words[0], 1


def legacy_command(words: Sequence[str]) -> str | None:
    """The ``args.command`` value the command words dispatch as.

    ``words`` start at the subcommand token (``["issue", "claim", ...]``
    or ``["target-issue", ...]``). An old spelling is its own answer; a
    new spelling resolves through :data:`LEGACY_BY_NEW`, longest match
    first. None when ``words`` is empty.
    """

    resolved = resolve_words(words)
    return None if resolved is None else resolved[0]


def legacy_command_of_argv(argv: Sequence[str]) -> str | None:
    """:func:`legacy_command` for a whole argv (root options first)."""

    index = command_index(argv)
    return None if index is None else legacy_command(list(argv)[index:])


def new_spelling(legacy: str) -> tuple[str, ...]:
    """The words a legacy top-level name is now spelled as (itself when
    it did not move).

    INFRA-600 (correction a34949b5, packet 2): a name that moved only
    together with its verb (``candidate submit`` -> ``issue submit``)
    has no single-name entry in :data:`MOVED`; it resolves through
    :data:`LEGACY_BY_NEW` -- the reverse of the table :func:`rewrite`
    applies -- when exactly one new spelling dispatches as it. ``work``
    stays itself: its ``add`` verb never moved, and ``park``/``unpark``
    are two spellings, not one."""

    if legacy in HOOK_COMMANDS:
        return ("hook", legacy)
    new = MOVED.get((legacy,))
    if new is not None:
        return new
    spellings = [words for words, name in LEGACY_BY_NEW.items() if name == legacy]
    return spellings[0] if len(spellings) == 1 else (legacy,)


def aliases() -> tuple[tuple[str, str], ...]:
    """Every old spelling that still parses for one release, with the
    spelling it now dispatches as, sorted by the old spelling (the CLI
    reference lists them so docs naming an old spelling stay valid)."""

    pairs = {" ".join(old): " ".join(new) for old, new in MOVED.items()}
    pairs.update({name: f"hook {name}" for name in HOOK_COMMANDS})
    return tuple(sorted(pairs.items()))
