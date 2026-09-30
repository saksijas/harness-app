"""Checkout guard: a PreToolUse:Bash hook refusing hand-run checkouts.

INFRA-558: checkouts and working directories for managed work must be
created only through the CLI -- ``target-issue``, ``scratch-worktree
add``, and ``artifact-dir``. This hook is the enforcement side: it
refuses a Bash tool call whose command is (or contains, via any
operator, newline, subshell or ``$(...)``) a ``git worktree add``,
``git clone``, or ``mkdir`` whose target directory would land outside
the harness-managed roots, and names the CLI command to use instead.

INFRA-612: the same hook also refuses a hand-run TypeScript check
(``tsc``, ``npx tsc``, ``npm run typecheck``, ...) that is not already
under ``command-permit run --class typecheck``, naming that permitted
form. The matcher and its limits live in
:mod:`hermes_orchestrator.typecheck_guard`; it is asked first, before
any config load, and fails open the same way.

Unlike the Ponytail guard (the review gate this module is installed
alongside, on the same ``PreToolUse:Bash`` event) this guard is NOT
lane-scoped -- it runs for every seat, always -- and it is
deliberately fail-OPEN rather than fail-closed: a command it cannot
parse, or any internal error while classifying one, is ALLOWED. The
two guards protect different things.
Ponytail blocks an unreviewed commit/push from ever landing, so an
unparseable command must fail closed (the omission itself is the
risk). This guard only steers *where new directories get created* away
from a narrow forbidden shape; a false positive here would block
ordinary developer work (reads, edits, unrelated shell commands) for
no reason, so the default runs the other way.

Allowed roots:

* ``~/Work/harness/`` (or its symlink-resolved target) -- everything
  the CLI itself creates lives under here;
* the session scratchpad, ``$TMPDIR`` (or, when unset, the literal
  ``/private/tmp/claude-*/.../scratchpad`` pattern macOS Claude Code
  sessions use -- ``/tmp`` is itself a symlink to ``/private/tmp`` on
  macOS, so paths are resolved with symlinks followed);
* every harness-managed root :func:`hermes_orchestrator.managed_roots.
  managed_layout_roots` derives from ``config/projects.yaml``, loaded
  fresh per invocation via the same
  :func:`hermes_orchestrator.config.load_settings` every other command
  uses -- each project's ``repo_path``, ``lead_cwd``, issue/scratch/
  review/artifact roots, and ``settings.state_dir`` (correction
  1b6bfb08 packet 1: an issue worktree, scratch checkout, review lane
  or artifact directory the CLI itself created must stay writable for
  ordinary work in it, not just ``repo_path``/``lead_cwd``). This is
  the SAME shared helper the stray report uses, so the two can never
  disagree about what "in layout" means. INFRA-558 part 5 (relocating
  every existing managed lead checkout under ``~/Work/harness/``) has
  not happened yet, so a sanctioned checkout that still lives elsewhere
  (e.g. a lead's original clone) must stay writable too. Loading config
  also fails OPEN: any error (missing or malformed ``projects.yaml``,
  an unreadable state db, ...) ALLOWS the command outright rather than
  judging it against the built-in roots alone (critique S7).
* the checkout of every live ``worktree_leases`` row -- a legacy
  ``<repo>-issue-<ID>`` lane beside ``repo_path`` is in layout only
  while a lease holds it; ``repo_path.parent`` (``~`` here) is never a
  root (critique M1).

Parsing is conservative in the "allow it" direction: text the shared
splitter (:func:`hermes_orchestrator.shell_words.command_segments`)
cannot read, and any command whose guarded verb's target cannot be
confidently extracted, are allowed. Only a target directory positively
resolved to fall outside every allowed root is blocked.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.shell_words import SUBSTITUTION_MARK, command_segments

#: The Claude-compatible PreToolUse hook blocking convention: exit code
#: 2 with the reason on stderr blocks the tool call; exit 0 allows it.
BLOCK_EXIT_CODE = 2

#: The session scratchpad pattern this environment's Claude Code
#: sessions use, matched independently of ``$TMPDIR`` so the guard
#: still recognizes it if the env var is absent or points elsewhere.
_SCRATCHPAD_RE = re.compile(r"^/private/tmp/claude-[^/]+/.*/scratchpad(/.*)?$")

#: ``git`` global options that take a value, so the token right after
#: one is never misread as a subcommand or positional path.
_GIT_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--exec-path",
    }
)

#: ``git worktree add`` options that take a value.
_WORKTREE_ADD_VALUE_FLAGS = frozenset({"-b", "-B", "--orphan", "--reason"})

#: ``git clone`` options that take a value (the common ones; anything
#: else unrecognized just means the target is not confidently found,
#: which allows the command rather than blocking it).
_CLONE_VALUE_FLAGS = frozenset(
    {
        "-b",
        "--branch",
        "-o",
        "--origin",
        "--depth",
        "--config",
        "-c",
        "--template",
        "--reference",
        "--reference-if-able",
        "--separate-git-dir",
        "--shallow-since",
        "--shallow-exclude",
        "--jobs",
        "-j",
        "--bundle-uri",
    }
)

#: ``mkdir`` options that take a value.
_MKDIR_VALUE_FLAGS = frozenset({"-m", "--mode", "-Z", "--context"})


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""


def _managed_root() -> Path:
    return Path(os.path.expanduser("~/Work/harness")).resolve(strict=False)


def _scratch_roots() -> list[Path]:
    roots = []
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir:
        roots.append(Path(tmpdir).resolve(strict=False))
    return roots


def _configured_roots(
    repo_root: Path | None, state_dir: Path | None
) -> list[Path] | None:
    """Every harness-managed root ``config/projects.yaml`` under
    ``repo_root`` implies -- :func:`hermes_orchestrator.managed_roots.
    managed_layout_roots`, the SAME shared definition the stray report
    uses, so the two can never disagree about what "in layout" means
    (INFRA-558 correction 1b6bfb08 packet 1). This includes each
    project's ``repo_path``/``lead_cwd`` (see the module docstring for
    why those must stay allowed alongside ``~/Work/harness/`` until
    INFRA-558 part 5 relocates them), plus its issue/scratch/review/
    artifact roots, ``settings.state_dir``, and every checkout a live
    ``worktree_leases`` row holds (read ``mode=ro`` -- how a leased
    legacy ``<repo>-issue-<ID>`` lane beside ``repo_path`` stays
    writable while an unleased one does not, critique M1).

    ``[]`` when there is no ``repo_root`` to read (nothing configured
    beyond the built-in roots). ``None`` when loading the config or
    reading the leases FAILS -- the caller then allows the command
    outright (critique S7): with no roots at all it would refuse
    ``mkdir`` in every configured lead checkout, the opposite of
    fail-open."""

    if repo_root is None:
        return []
    try:
        from hermes_orchestrator.config import load_settings
        from hermes_orchestrator.managed_roots import (
            managed_layout_roots,
            read_live_lease_paths,
        )

        settings = load_settings(repo_root, state_dir)
        leased = read_live_lease_paths(settings.state_dir)
        return list(managed_layout_roots(settings, leased_paths=leased))
    except Exception:
        return None


def _is_allowed(path: Path, *, extra_roots: Sequence[Path] = ()) -> bool:
    text = str(path)
    if _SCRATCHPAD_RE.match(text):
        return True
    if _is_relative_to(path, _managed_root()):
        return True
    if any(_is_relative_to(path, root) for root in _scratch_roots()):
        return True
    return any(_is_relative_to(path, root) for root in extra_roots)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _resolve(raw: str, *, cwd: Path) -> Path:
    expanded = os.path.expanduser(raw)
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    return candidate.resolve(strict=False)


def _clone_implied_basename(source: str) -> str | None:
    """The directory name ``git clone <source>`` derives when given no
    explicit destination -- the last path segment of ``source``, minus
    a trailing ``.git`` suffix (git's own rule). Handles a local path,
    an ``https://``/``ssh://`` URL, and scp-like ``user@host:path``
    (whose last segment sits after a ``:`` rather than a ``/`` when the
    remote path has no subdirectory). ``None`` when no confident
    basename can be derived (an empty or all-slash source, or one
    ending in ``..``/``.``), left unclassified by the caller."""

    trimmed = source.rstrip("/")
    if not trimmed:
        return None
    name = trimmed.rsplit("/", 1)[-1]
    if "/" not in trimmed and ":" in name:
        # scp-like `user@host:repo.git` (no subdirectory): the segment
        # sits after the LAST colon, not the whole `host:repo` string.
        name = name.rsplit(":", 1)[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    if not name or name in {".", ".."}:
        return None
    return name


def _looks_dynamic(token: str) -> bool:
    """A token whose real value depends on shell expansion we do not
    perform (``$VAR``, command substitution, globs). Conservative: such
    a token is never confidently classified as in- or out-of-bounds, so
    callers treat it the same as "target not found" -- allow."""

    return "$" in token or "`" in token or SUBSTITUTION_MARK in token


def _positional_args(tokens: list[str], value_flags: frozenset[str]) -> list[str]:
    """Split ``tokens`` (a command's arguments, verb already removed)
    into positionals, skipping recognized flags and the value that
    follows a value-taking one. An unrecognized ``--foo=bar`` glued
    form is left as-is (never split), same as an unrecognized bare
    flag: it is simply not treated as a positional path.
    """

    positionals: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token in value_flags:
            skip_next = True
            continue
        if token.startswith("-") and token != "-":
            continue
        positionals.append(token)
    return positionals


def _message(cli_command: str) -> str:
    return (
        "checkout-guard (INFRA-558): checkouts and working directories for "
        "managed work are created only through the CLI. Use "
        f"'{cli_command}' instead of running this directly."
    )


_WORKTREE_MESSAGE = _message(
    "hermes-orchestrator target-issue <issue> --project <project> (or "
    "'hermes-orchestrator scratch-worktree add --project <project> "
    "--name <name> --branch <branch>' for a throwaway checkout)"
)
_CLONE_MESSAGE = _message(
    "hermes-orchestrator target-issue <issue> --project <project> "
    "(or 'hermes-orchestrator scratch-worktree add' for a throwaway checkout)"
)
_MKDIR_MESSAGE = _message(
    "hermes-orchestrator artifact-dir <issue-or-project> --project <project>"
)


def _check_git(
    rest: list[str], *, cwd: Path, extra_roots: Sequence[Path] = ()
) -> GuardDecision | None:
    """``rest`` is the tokens after ``git``. Returns ``None`` when this
    is not a guarded git invocation (or its target is not confidently
    found), else the decision."""

    tokens = list(rest)
    while tokens:
        head = tokens[0]
        if head in _GIT_GLOBAL_VALUE_FLAGS:
            if len(tokens) < 2:
                return None
            if head == "-C":
                if _looks_dynamic(tokens[1]):
                    return None
                cwd = _resolve(tokens[1], cwd=cwd)
            tokens = tokens[2:]
            continue
        if head.startswith("-C") and head != "-C":
            # glued form: -C<dir>
            value = head[2:]
            if not _looks_dynamic(value):
                cwd = _resolve(value, cwd=cwd)
            tokens = tokens[1:]
            continue
        if head.startswith("-"):
            tokens = tokens[1:]
            continue
        break
    if not tokens:
        return None
    verb = tokens[0]
    if verb == "clone":
        positionals = _positional_args(tokens[1:], _CLONE_VALUE_FLAGS)
        if not positionals:
            return None
        # ``git clone <src> [dest]``: the destination, when given, is
        # the last positional. With only one positional git derives the
        # destination itself from the source's basename, landing it at
        # ``cwd/<basename>`` -- the most common clone form (INFRA-558
        # correction 1b6bfb08 packet 4), so that implied target is
        # resolved and checked too rather than left unclassified.
        if len(positionals) < 2:
            source = positionals[0]
            if _looks_dynamic(source):
                return None
            basename = _clone_implied_basename(source)
            if basename is None:
                return None
            target = basename
        else:
            target = positionals[-1]
        if _looks_dynamic(target):
            return None
        resolved = _resolve(target, cwd=cwd)
        if _is_allowed(resolved, extra_roots=extra_roots):
            return None
        return GuardDecision(allowed=False, reason=_CLONE_MESSAGE)
    if verb == "worktree":
        if len(tokens) < 2 or tokens[1] != "add":
            return None
        positionals = _positional_args(tokens[2:], _WORKTREE_ADD_VALUE_FLAGS)
        if not positionals:
            return None
        target = positionals[0]
        if _looks_dynamic(target):
            return None
        resolved = _resolve(target, cwd=cwd)
        if _is_allowed(resolved, extra_roots=extra_roots):
            return None
        return GuardDecision(allowed=False, reason=_WORKTREE_MESSAGE)
    return None


def _check_mkdir(
    rest: list[str], *, cwd: Path, extra_roots: Sequence[Path] = ()
) -> GuardDecision | None:
    positionals = _positional_args(rest, _MKDIR_VALUE_FLAGS)
    for target in positionals:
        if _looks_dynamic(target):
            continue
        resolved = _resolve(target, cwd=cwd)
        if not _is_allowed(resolved, extra_roots=extra_roots):
            return GuardDecision(allowed=False, reason=_MKDIR_MESSAGE)
    return None


def evaluate_command(
    command: str, cwd: Path, *, extra_roots: Sequence[Path] = ()
) -> GuardDecision:
    # The simple commands come from the ONE splitter both PreToolUse
    # guards share (``shell_words.command_segments``, built on the
    # Ponytail gate's own ``scan``/``operator_token``): logical lines
    # (so ``;\n``/``&&\n``/blank lines all split), every punctuation
    # run as a boundary (pipes, subshell parens, ``&``), redirection
    # operands dropped as data, heredoc bodies dropped as data, and
    # ``$(...)`` bodies classified as commands of their own
    # (INFRA-558 correction 1b6bfb08 critique S1-S3).
    segments = command_segments(command)
    if segments is None:
        return GuardDecision(allowed=True, reason="unparseable command: allowed")
    if not segments:
        return GuardDecision(allowed=True, reason="empty command")

    current_cwd = cwd
    for segment in segments:
        verb = segment[0]
        if verb == "cd" and len(segment) >= 2 and not _looks_dynamic(segment[1]):
            current_cwd = _resolve(segment[1], cwd=current_cwd)
            continue
        if verb == "git":
            decision = _check_git(segment[1:], cwd=current_cwd, extra_roots=extra_roots)
            if decision is not None:
                return decision
            continue
        if verb == "mkdir":
            decision = _check_mkdir(
                segment[1:], cwd=current_cwd, extra_roots=extra_roots
            )
            if decision is not None:
                return decision
            continue
    return GuardDecision(allowed=True, reason="no guarded checkout/mkdir target found")


def handle_hook_payload(
    payload: dict, *, extra_roots: Sequence[Path] = ()
) -> GuardDecision:
    """Decide one PreToolUse payload; anything without a Bash command
    passes."""

    event = payload.get("hook_event_name")
    if event is not None and event != "PreToolUse":
        return GuardDecision(allowed=True, reason=f"not a PreToolUse event: {event}")
    tool_name = payload.get("tool_name")
    if tool_name is not None and tool_name != "Bash":
        return GuardDecision(allowed=True, reason=f"not a Bash tool call: {tool_name}")
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return GuardDecision(allowed=True, reason="no command in tool input")
    cwd = None
    if isinstance(tool_input, dict):
        cwd = tool_input.get("workdir") or tool_input.get("cwd")
    cwd = cwd or payload.get("cwd") or os.getcwd()
    return evaluate_command(command, Path(str(cwd)), extra_roots=extra_roots)


def main(
    argv: list[str] | None = None,
    *,
    stdin: str | None = None,
    repo_root: Path | None = None,
    state_dir: Path | None = None,
) -> int:
    _ = sys.argv[1:] if argv is None else argv
    text = sys.stdin.read() if stdin is None else stdin
    try:
        payload = json.loads(text)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    # INFRA-612: the same PreToolUse:Bash hook also routes a hand-run
    # TypeScript check through the existing typecheck permit (see
    # ``typecheck_guard``). Asked first, and before any config load, so a
    # config problem never exempts a typecheck. Fails open like the rest.
    try:
        from hermes_orchestrator.typecheck_guard import typecheck_refusal

        refusal = typecheck_refusal(payload)
    except Exception:
        refusal = None
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return BLOCK_EXIT_CODE
    try:
        extra_roots = _configured_roots(repo_root, state_dir)
        if extra_roots is None:
            return 0  # config/lease read failed: fail OPEN (critique S7)
        decision = handle_hook_payload(payload, extra_roots=extra_roots)
    except Exception:
        # Parse conservatively: allow whatever this guard fails to
        # classify (see module docstring for why this fails OPEN,
        # unlike the Ponytail review gate it runs alongside).
        return 0
    if decision.allowed:
        return 0
    print(decision.reason, file=sys.stderr)
    return BLOCK_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
