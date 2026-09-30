"""Ponytail review gate for the Hermes-managed Sol merger session.

Operator correction c3f4aad5, hardened by Sol corrections a9cc6d5f and
743338e2: block only ``git commit`` and ``git push`` in the
Hermes-managed Sol session until the current candidate snapshot has
received @ponytail-review, with any change to the candidate invalidating
the prior review.

Mechanism (installed codex-cli 0.149.0-alpha.4.1; the ``hooks`` feature
is stable and enabled): the App Server accepts free-form ``config``
overrides on ``thread/start`` and ``thread/resume`` — the same
dotted-path overrides as ``codex -c`` — and the hook engine has a
first-class ``sessionFlags`` hook source scoped to the one session the
override was passed to. :func:`session_guard_config` builds the single
``hooks.PreToolUse`` override that :class:`~.codex_merger.CodexMerger`
attaches to the managed Sol thread and to nothing else: no global Git
hook, no shared ``~/.codex`` change, no effect on any other Codex
session.

The gate: a guarded command is blocked (exit code 2 with the reason on
stderr, the Claude-compatible blocking convention Codex hooks use)
unless the canonical candidate snapshot of the command's *effective*
repository matches the one recorded review marker — a single
session-local file inside that repository's git directory, overwritten
in place. Recording a review stores the hash; any change to the
candidate invalidates it by hash comparison; a candidate identical to
HEAD means nothing unreviewed and passes. Nothing accumulates: not a
receipt, manifest, or provenance subsystem.

Canonical snapshot (correction a9cc6d5f — ``git diff HEAD`` alone
omitted untracked files and the index): the SHA-256 over two tree ids,
each produced by ``git write-tree`` against a TEMPORARY index file
(``GIT_INDEX_FILE``), so the real index is never touched:

* the worktree tree — ``git read-tree HEAD`` into a scratch index, then
  ``git add -A``, then ``git write-tree`` — one tree covering tracked
  modifications, deletions, renames, and untracked files exactly as a
  later ``git add -A && git commit`` would capture them (ignored files
  excluded, as that commit would exclude them);
* the index tree — ``git write-tree`` over a copy of the real index —
  so staged state is captured independently of the worktree.

Command analysis (correction 743338e2 — the earlier parser classified
anything it could not match as unguarded and ALLOWED it; the default is
now inverted):

1. a cheap conservative TRIGGER fires whenever the input so much as
   mentions ``commit``, ``push`` or ``reviewer-fix`` (case-insensitive
   substring). It is a permissiveness fast path only — never a reason
   to block;
2. a triggered input must be POSITIVELY PROVEN safe by a strict
   recognizer: simple commands joined by ``&&``/``||``/``;`` (plain
   pipes are accepted only between segments proven free of guarded git
   invocations), the fully modeled transparent wrappers
   ``command``/``env``/``nohup``/``timeout``/``nice``/``exec`` and
   leading ``VAR=value`` assignments (the command they run is what is
   classified), ``export``/``unset`` of context-inert names, trackable
   ``cd``/``pushd``, ``sh``/``bash``-style ``-c`` scripts (recursed),
   and git invocations whose global options all come from an explicit
   modeled allowlist and whose subcommand is either guarded or on the
   safe-builtin allowlist. Everything else — subshells, background
   ``&``, unmodeled wrapper or git options, ``--exec-path``,
   ``--config-env``, context-changing ``-c`` keys, wrappers that run
   the verb ELSEWHERE such as ``sudo``/``xargs``/``find -exec``,
   unknown git subcommands (possible aliases), heredocs, and
   untokenizable text — BLOCKS with the reason named;
3. proven guarded invocations then go through effective-target
   resolution and snapshot comparison exactly as before.

Structure is not a verb (INFRA-463). Every block in (2) that cannot be
attributed to a command — an unmodeled operator, a pipeline, a
subshell, a background ``&``, a heredoc, untokenizable text — exists to
stop a GUARDED VERB the gate cannot attribute to a proven repository.
When the tokens name no guarded verb at all and the input reached the
recognizer only because a command position runs text the gate cannot
read (a shell, ``eval``, ``.``/``source``), the answer is that opaque
command's own answer: :data:`OPAQUE_COMMAND`, gated on the review of
this repository. So ``bash do.sh``, ``bash do.sh 2>&1``,
``bash -c 'pytest -q' 2>&1 | tail -20`` and ``(bash do.sh)`` all decide
identically — blocked only on a dirty unreviewed tree, with ``record``
as the clearing command — instead of the first passing and the rest
being refused for their punctuation with no way through.

Command POSITION, not word position (Reviewer correction 7aab5ce7
packet 3 — the strict proof used to reject any multi-line input, any
backquote and any ``$(`` as soon as the whole text merely contained the
word ``commit`` or ``push``, so a Reviewer could not even quote its own
verdict: ``submit-review ... --correction "$(cat corr.txt)"`` and a
read-only ``git log --format='%h commit %s' $(git merge-base …)..HEAD``
both blocked). The strict proof now runs per command position:

* the input is scanned quote-aware into logical lines (unquoted
  newlines separate them, a trailing ``\\`` joins them) with every
  command substitution and backquote replaced by one opaque mark and
  recursed into separately;
* each line is tokenized and split into simple commands exactly as
  before, and ``_classify_segment`` decides each segment from its
  COMMAND WORD. A segment whose command word is an ordinary program is
  safe no matter what its arguments contain — that is the whole fix;
* the structural blocks that cannot be attributed to a segment (an
  unmodeled operator such as a subshell or background ``&``, a
  heredoc whose body no per-line analysis can tell from a command, and
  untokenizable text) still block, but only when the text could reach
  git at all (``_reaches_git``: a ``git``, shell, ``cd`` or
  ``hermes-orchestrator`` word is present);
* a command substitution still blocks when the recursion finds a
  guarded invocation INSIDE it, and a substitution mark inside a
  guarded git invocation's own arguments still blocks — an unexpanded
  command name or ``-C``/``--git-dir`` value always blocks. Only a
  literal safe git subcommand (``log``, ``diff``, …) lets a
  substitution through in its arguments, because argv[1] is proven.

Beyond git (Reviewer correction 7aab5ce7 packet 2): ``reviewer_fix``
commits and pushes the Reviewer's OWN uncommitted worktree edits
(``git add --all``, a labeled ``git commit``, then an expected-head
``git push``), so ``hermes-orchestrator reviewer-fix`` is guarded
exactly like ``git commit`` — one matcher on the launcher basename plus
its subcommand. Nothing else is: ``gh pr merge`` operates on an
already-pushed PR head, never on the worktree snapshot. The gate sees
only what is typed into Bash; a subprocess spawned by a script file or
any non-Bash path is outside it by construction (an interpreter
one-liner typed into Bash that shells out to git is gated, INFRA-501).

Environment context (same correction — the guard used to scrub the
``GIT_*`` family for its own subprocesses while the executed command
still inherited it): every guard subprocess now REPLAYS the environment
the guarded command will actually run under, so resolution and
snapshotting describe the same effective repository the guarded command
will operate on, and the marker is required from THAT repository. When
the command line itself transforms the environment through the ``env``
wrapper, the guard models the transformation exactly as env applies it
— ``-i``/``-``/``--ignore-environment`` clears the inherited
environment down to the command-line assignments, ``-u``/``--unset``
of a context-inert name removes it, and assignments overlay — and every
guard subprocess for that invocation receives the transformed
environment, never ``os.environ``. Under a modeled clear no inherited
``GIT_DIR``/``GIT_WORK_TREE`` survives, so resolution binds the
repository the cleared command will actually operate on (typically the
working directory). Removal of a context-affecting ``GIT_*`` or
``GIT_CONFIG*`` name via ``env -u``/``--unset`` is rejected by name —
never accepted — matching the ``unset`` builtin rule. Inherited context-changing
``GIT_CONFIG_*`` entries that command-line configuration could not
model (``core.worktree``, ``core.bare``, includes, or an opaque
``GIT_CONFIG_PARAMETERS``) fail closed naming the variable. Inline
``export``/assignments of the ``GIT_*`` context family and
``GIT_CONFIG*`` names in the command itself are rejected rather than
modeled, as are ``--config-env`` and context-changing ``-c`` keys.
File-based configuration includes need no enumeration: replaying the
environment identically makes ``rev-parse`` resolve the same effective
target the command will see.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_aliases, command_names
from hermes_orchestrator.shell_words import BRACE_GROUP as _BRACE_GROUP
from hermes_orchestrator.shell_words import REDIRECTS as _REDIRECTS
from hermes_orchestrator.shell_words import SUBSTITUTION_MARK as _SUBSTITUTION_MARK
from hermes_orchestrator.shell_words import operator_token as _operator_token
from hermes_orchestrator.shell_words import scan as _scan
from hermes_orchestrator.shell_words import shell_tokens as _shell_tokens
from hermes_orchestrator.shell_words import strip_redirections as _strip_redirections

BLOCK_EXIT_CODE = 2
MARKER_NAME = "hermes-ponytail-review"

_GUARDED = frozenset({"commit", "push"})

#: The one non-git operation the gate guards (correction 7aab5ce7 packet
#: 2): ``reviewer_fix.ReviewerFix.apply`` stages the Reviewer's whole
#: uncommitted worktree (``git add --all``), commits it under
#: ``ACCEPT_WITH_REVIEWER_FIX`` and pushes it with an expected-head
#: ``--force-with-lease`` — the exact effect this gate exists for, done
#: through an in-process ``GitRunner`` no Bash hook can see.
REVIEWER_FIX_COMMAND = "reviewer-fix"
#: INFRA-582 slice 2: the same subcommand's noun-verb spelling
#: (``review fix``, including ``review -- fix``); ``reviewer-fix`` stays
#: an alias for one release, so the gate guards both and names the act
#: by the old word either way. Resolved by :func:`_prove_launcher`
#: through :func:`command_aliases.resolve_words` -- the one scanner
#: :mod:`command_aliases` already exposes for this -- rather than a
#: second hand-rolled noun/verb walk that could drift from it (INFRA-600
#: critique item 4).

#: The launcher whose ``reviewer-fix`` subcommand is guarded, matched by
#: basename so the stable-launcher path form is covered too. There is no
#: ``python -m hermes_orchestrator`` form to match: the package ships no
#: ``__main__``; ``pyproject.toml``'s console scripts for the CLI are
#: exactly these two names (INFRA-394 stage 3: ``harness`` and the
#: ``hermes-orchestrator`` alias), so BOTH are guarded identically --
#: ``harness reviewer-fix`` and ``hermes-orchestrator reviewer-fix`` are
#: the same act and get the same answer.
_LAUNCHERS = frozenset(command_names.LAUNCHER_BASENAMES)
#: The launcher's only two value-taking GLOBAL options, so the first
#: bare token after them is the subcommand.
_LAUNCHER_VALUE_OPTIONS = frozenset({"--repo-root", "--state-dir"})

#: INFRA-600 (critique item 5): the ONE fragment both :data:`_TRIGGER`
#: (the permissive fast path) and :data:`_REACHES_GIT` (the
#: untokenizable-text structural fallback) use for the noun-verb
#: spelling, so the two cannot drift the way they had before this fix --
#: ``_TRIGGER``'s ``review\s+fix`` and ``_REACHES_GIT``'s narrower
#: ``review[ \t]+fix`` each used a different whitespace class, and
#: NEITHER matched ``review -- fix`` (critique B1). Deliberately a
#: CONSERVATIVE SUPERSET -- any ``review`` word followed anywhere later
#: by ``fix`` -- rather than one more fixed-gap spelling to keep in sync
#: with argparse's own ``--`` grammar; a false match only sends ordinary
#: text through the strict recognizer, never a reason to block on its
#: own. The scoped ``(?s:.)`` makes just this ``.`` span a literal
#: newline (a backslash-continued shell line), without changing either
#: pattern's other, case-sensitive alternatives.
_REVIEW_FIX_GAP = r"\breview\b(?s:.)*\bfix\b"

# A permissiveness fast path only: an input whose TOKENS mention none of
# these cannot name a guarded operation, so it is never analyzed. It is
# never a reason to block -- the strict proof below decides that from
# the command POSITION (correction 7aab5ce7 packet 3).
#
# It is tested AFTER tokenization (critique F2): the raw text of
# ``git c'o'mmit -am x`` contains no ``commit``, while its tokens do, so
# a quote- or backslash-split verb is not a bypass. The raw text is
# unioned in, so the structural fail-closed cases -- untokenizable text,
# an unbalanced substitution -- keep deciding on exactly what they saw.
#
# INFRA-600 (pre-submission critique B1): the noun-verb alternative was
# ``review\s+fix`` -- whitespace-only adjacency -- so ``review -- fix``
# (argparse's own ``--`` separator, which every subparser accepts before
# its first positional) matched neither this fast path nor the
# whole-word check below it, and the strict prover
# (:func:`_prove_launcher`) was never reached: the input came back
# unguarded. It now shares :data:`_REVIEW_FIX_GAP` with
# :data:`_REACHES_GIT`; the named group lets :func:`_loose_verb` name the
# match without a second pattern to keep in sync with this one.
_TRIGGER = re.compile(
    rf"commit|push|reviewer-fix|(?P<reviewfix>{_REVIEW_FIX_GAP})",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: ``_SUBSTITUTION_MARK`` (the opaque stand-in for a removed command
#: substitution) is the shared ``hermes_orchestrator.shell_words.
#: SUBSTITUTION_MARK``, imported above under this same name.

# Shell operator tokens the recognizer accepts; every other punctuation
# run (subshells, background &, heredocs, |&, ...) is unmodeled. An
# unmodeled operator is a STRUCTURAL fail-closed refusal, which since
# INFRA-463 applies only to a line that actually carries a guarded verb
# (see :func:`_analyze_shell`): a line whose only guarded thing is an
# opaque command word is gated on the review instead.
_SAFE_SEPARATORS = frozenset({"&&", "||", ";"})
#: Redirection operators, whose OPERAND is a file name -- data, never a
#: command. ``>&``/``&>``/``<&`` were missing (INFRA-463), so the
#: ordinary `bash do.sh 2>&1` (which `shlex` splits as ``2``, ``>&``,
#: ``1``) fell into the unmodeled-operator refusal. ``_REDIRECTS`` is
#: now the shared ``hermes_orchestrator.shell_words.REDIRECTS`` (INFRA-558
#: correction 1b6bfb08 packet 2), imported above under this same name so
#: every use below is untouched.
#: A brace group's delimiters (INFRA-468): `{ CMDS; }` runs CMDS in the
#: CURRENT shell -- same directory, same environment, no subshell -- so
#: unlike `(...)` (an unmodeled operator that fails closed when it could
#: reach git) a bare `{`/`}` is exactly as inert as the `;` already
#: inside the group. They are segment punctuation, not a command word:
#: without this, `{` took the command position and the guarded verb
#: after it (`{ git commit -am x; }`) was never classified at all -- the
#: wrapper `{` itself became an ordinary program, `_SAFE`, before "git"
#: was ever read: a bypass, not a refusal. Matched as an EXACT token,
#: never added to :data:`_PUNCTUATION` itself: that set is tested
#: char-by-char over a whole token (:func:`_operator_token`), and
#: `xargs`'s own two-character replacement string `{}` -- a bare
#: argument, e.g. `sh -c '{}'` -- is not this syntax at all and must
#: keep reaching its existing `xargs`-refusal handling untouched.
#: ``_BRACE_GROUP``/``_operator_token`` are the shared
#: ``hermes_orchestrator.shell_words`` definitions, imported above under
#: these same names (INFRA-558 correction 1b6bfb08, critique S1).


_CHDIR_BUILTINS = frozenset({"cd", "pushd", "popd"})
#: The one list of shells in the module: :data:`_REACHES_GIT`, the
#: permissiveness fast path (:func:`_runs_unread_text`) and
#: :func:`_classify_segment` all read it, so a shell cannot be opaque to
#: one of them and transparent to another (INFRA-461).
#: ``ash`` is busybox's shell (INFRA-473: `busybox ash do.sh`); like
#: ``fish`` it is an ordinary English word, so it is kept out of the
#: prose pattern :data:`_REACHES_GIT` and counts only in a command
#: position.
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"})
#: The shells whose names are ordinary words, matched only in a command
#: position and never against raw prose.
_PROSE_WORD_SHELLS = frozenset({"fish", "ash"})
_SHELL_FLAG_LETTERS = frozenset("cileux")

#: ``exec``'s own options. ``-a NAME`` renames argv[0] (data, never a
#: command), ``-c`` empties the environment and ``-l`` makes it a login
#: shell; none of them changes WHICH program runs, so all three are
#: consumed and the program after them is classified (critique F1).
_EXEC_OPTION_LETTERS = frozenset("acl")

#: Command words that execute text which is NOT in the input at all: a
#: script file (``.``/``source``) or a string the shell re-splits after
#: expansion (``eval "$CMD"``). The fast path's premise -- "tokens that
#: name no guarded verb cannot name a guarded operation" -- is false for
#: exactly these, so their presence in a command position turns the fast
#: path off (critique F1: `. ./do.sh` reaches `git commit` with no
#: guarded word anywhere in the input).
_OPAQUE_COMMANDS = frozenset({".", "source", "eval"})

#: Shell reserved words that only INTRODUCE the command after them in
#: the same simple command (INFRA-501): `! git commit`, `if git commit`,
#: `then git push`, `do git commit`. They decide nothing themselves, so
#: -- exactly like a transparent wrapper -- they are stepped over and the
#: command after them is what is classified. Without this the keyword
#: held the command position as an "ordinary program" and the verb
#: behind it ran unseen on a dirty unreviewed tree. The closing words
#: (`fi`, `done`) and the headers whose words are data (`for NAME in
#: WORDS`, `select`, `function NAME`) need nothing: an ordinary word's
#: arguments are already data.
#:
#: A `cd` behind any of them may never run (`if false; then cd X; fi`),
#: so from the first keyword on a `cd` makes the directory unknown --
#: see :data:`_CONDITIONAL_BOUNDARIES`.
_KEYWORD_PREFIXES = frozenset(
    {"!", "if", "then", "elif", "else", "while", "until", "do", "coproc"}
)

#: A POSIX function definition's `()` (INFRA-501): `f() { git commit; }`
#: tokenizes as `f`, `()`, `{`, ... -- and `()` is a punctuation run, so
#: it fell into the unmodeled-operator refusal (a fail-closed state with
#: no clearing command). After a function NAME -- `f()` or `function
#: f()` -- it only opens the body, so it is a segment boundary exactly
#: like the brace group (INFRA-468) that follows it, and the body's
#: commands are classified where they are defined.
_FUNCTION_PARENS = "()"

#: Where a `cd` may not run, or runs somewhere else (INFRA-501 critique
#: B1, correction 6ccf73a8): inside an UNCLOSED `if`/`while`/`until`/
#: `for`/`select` (depth tracked through `fi`/`done`), inside a function
#: body (`f() { cd X; }` defines, never runs; closed by its `}`), after
#: `&&`/`||` within that and-or list, and in a pipeline segment (a
#: subshell). Such a `cd` would have the gate check X while git runs
#: HERE, so it makes the working directory unknown, exactly as an
#: untrackable `cd $DIR` does, and a guarded verb after it fails closed.
#: A plain brace group runs in this shell unconditionally, and a closed
#: construct no longer conditions anything after it.
#:
#: One exception keeps the ordinary chain working: when ONLY `&&`
#: separates the `cd` from a guarded verb (`git status && cd X && git
#: commit`), git runs only if the `cd` did, so it is tracked -- and the
#: directory becomes unknown once that and-or list ends or meets `||`.
_CONSTRUCT_OPENERS = frozenset({"if", "while", "until", "for", "select"})
_CONSTRUCT_CLOSERS = frozenset({"fi", "done"})
#: Words that may precede a construct opener in the same segment.
_CONSTRUCT_LEADERS = frozenset({"!", "then", "elif", "else", "do", "time"})

#: Interpreters that run program text (INFRA-501): a `python3 -c`,
#: `perl -e`, `node -e`, `ruby -e` one-liner, or code fed on stdin.
_INTERPRETER_NAME = re.compile(r"^(?:(?:python|pypy)[0-9.]*|perl|node|nodejs|ruby)$")
#: A guarded verb as program text spells it: `commit`/`push` AFTER
#: `git` in the same string or argv list (`git commit`, `'git','push'`,
#: `git -C . push`), never crossing a statement or call boundary -- so
#: `r.push("git")` and perl's `push @x` are not verbs -- or the
#: launcher's `reviewer-fix`.
#:
#: Only quotes, commas, brackets and blanks may separate `git`, its
#: global options (`-C DIR`, `--no-pager`) and the verb -- never `;`,
#: `|`, `&` or a call (correction 6ccf73a8 M4/M5) -- so the verb must be
#: git's SUBCOMMAND: `git log --grep push` and `git log | grep commit`
#: are not publishing.
_VERB_GAP = r"[\s'\",\[\]]+"
_GIT_VERB = re.compile(
    rf"\bgit\b(?:{_VERB_GAP}-[\w.:/=-]*(?:{_VERB_GAP}(?!-)[\w.:/~@=$-]+)?){{0,4}}"
    rf"{_VERB_GAP}(?:commit|push)\b|\breviewer-fix\b|\breview{_VERB_GAP}fix\b"
)
#: The primitives with which program text runs a program, in every
#: interpreter (correction 6ccf73a8 M5: `exec\w*` matched Python's
#: `cursor.execute`).
_SHELL_OUT = re.compile(
    r"\b(?:system|exec(?:[lv]p?e?|Sync|File(?:Sync)?)?|popen\w*|spawn\w*|"
    r"subprocess|child_process|Open3)\b"
)
#: Perl/Ruby-only command syntax: backticks, `qx`, `%x`, a piped
#: `open(`. In Python or JavaScript a backtick is a string delimiter or
#: Markdown in a string, and `open(` opens a file.
_PERL_RUBY_SHELL_OUT = re.compile(r"\bqx\b|%x|`|\bopen\s*\(")
_PERL_RUBY = re.compile(r"^(?:perl|ruby)")


def _program_text_reaches_git(text: str, interpreter: str) -> bool:
    """The one interpreter rule (INFRA-501): program text that names a
    guarded git verb AND shells out. Read-only git through a shell-out
    (`git rev-parse`) and a verb that is only data (`s/git push/x/`)
    both stay ordinary.

    It is a guard rail for ordinary use, not a parser: deliberate
    obfuscation (a verb built by concatenation or held in a variable)
    and other program runners (``osascript``, ``php``, ``awk
    system()``) are out of its scope."""

    if not _GIT_VERB.search(text):
        return False
    if _SHELL_OUT.search(text):
        return True
    return bool(
        _PERL_RUBY.match(interpreter.lower()) and _PERL_RUBY_SHELL_OUT.search(text)
    )


def _interpreter(word: str) -> str | None:
    """The interpreter's basename when ``word`` names one, else ``None``."""

    base = word.rsplit("/", 1)[-1]
    return base if _INTERPRETER_NAME.match(base.lower()) else None


def _simple_commands(tokens: list[str]) -> list[list[str]]:
    """``tokens`` split at every operator token."""

    commands: list[list[str]] = [[]]
    for token in tokens:
        if _operator_token(token) and token not in _REDIRECTS:
            commands.append([])
        else:
            commands[-1].append(token)
    return commands


def _stdin_reader(segment: list[str]) -> str | None:
    """The interpreter a segment runs when it reads its PROGRAM from
    stdin -- ``python3``, ``python3 -`` -- else ``None`` (correction
    6ccf73a8 M4). An interpreter given ``-c``/``-e``/``-m`` or a script
    reads its code from there; its arguments are read by the one-liner
    rule instead."""

    words = _strip_redirections(segment)
    for index, word in enumerate(words):
        if _ASSIGNMENT.match(word) or word in _KEYWORD_PREFIXES:
            continue
        reader = _interpreter(word)
        if reader is None or words[index + 1 :] not in ([], ["-"]):
            return None
        return reader
    return None


def _construct_closes(state: dict[str, str | None], kinds: str) -> None:
    """Pop the innermost open construct when it is one of ``kinds``."""

    stack = state.get("open") or ""
    if stack and stack[-1] in kinds:
        state["open"] = stack[:-1]


def _track_constructs(
    segment: list[str], joiner: str | None, state: dict[str, str | None]
) -> None:
    """Follow the shell constructs a `cd` may sit inside (correction
    6ccf73a8): ``state["open"]`` is a stack of ``k`` (an unclosed
    ``if``/``while``/``until``/``for``/``select``), ``f`` (a function
    body) and ``g`` (a plain brace group, which conditions nothing)."""

    if joiner in ("{f", "{g"):
        state["open"] = (state.get("open") or "") + joiner[1]
    elif joiner == "}":
        _construct_closes(state, "fg")
    for word in segment:
        if word in _CONSTRUCT_OPENERS:
            state["open"] = (state.get("open") or "") + "k"
        elif word in _CONSTRUCT_CLOSERS:
            _construct_closes(state, "k")
            return
        elif word not in _CONSTRUCT_LEADERS:
            return


#: The subcommand of an invocation that stands for "this command could
#: run a guarded operation and the gate cannot read which". It is
#: GATED, never blocked outright: the gate exists to stop UNREVIEWED
#: commits, and `source .venv/bin/activate` on a clean tree commits
#: nothing, so the answer is the review state of the effective
#: repository -- blocked while dirty and unreviewed, allowed on a clean
#: tree and after ``record``, exactly like `exec git commit`. Blocking
#: it unconditionally was a refusal that should have been a wait.
OPAQUE_COMMAND = "opaque-command"

#: Runners that execute an arbitrary command in a managed environment,
#: exactly as ``command`` does -- so they are CONSUMED and the command
#: they run is classified, never blocked wholesale (critique F10).
#: ``README.md`` documents ``uv run hermes-orchestrator`` as a supported
#: invocation, which made it a hole in the ``reviewer-fix`` matcher.
_UV_RUNNERS = frozenset({"uv", "uvx"})
#: ``uv``/``uvx`` options that take a SEPARATE value, so the token after
#: them is data and the command word is the one after that.
_UV_VALUE_OPTIONS = frozenset(
    {
        "--directory",
        "--project",
        "--python",
        "-p",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--extra",
        "--group",
        "--package",
        "--index",
        "--index-url",
        "--default-index",
        "--extra-index-url",
        "--find-links",
        "--cache-dir",
        "--config-file",
        "--color",
        "--resolution",
        "--prerelease",
        "--link-mode",
    }
)
#: ``uv``/``uvx`` options that take no value at all.
_UV_FLAG_OPTIONS = frozenset(
    {
        "--frozen",
        "--locked",
        "--no-sync",
        "--no-project",
        "--no-config",
        "--no-cache",
        "-n",
        "--isolated",
        "--offline",
        "--native-tls",
        "--preview",
        "--dev",
        "--no-dev",
        "--all-extras",
        "--all-packages",
        "--exact",
        "--refresh",
        "--reinstall",
        "--upgrade",
        "--quiet",
        "-q",
        "--verbose",
        "-v",
    }
)
#: ``uv run`` options after which what runs is a python module or a
#: script file, never a program name -- the same answer an ordinary
#: program gets: its arguments are data.
_UV_TARGET_OPTIONS = frozenset({"-m", "--module", "--script"})
# Programs that execute their arguments as a command SOMEWHERE ELSE --
# as another user, once per found path, over stdin -- so a guarded verb
# behind them cannot be attributed to this repository's snapshot at all.
# They block when triggered. ``find`` joins them for critique F1
# (`find . -exec git commit …` runs the verb once per path).
#
# Two neighbours are deliberately NOT here. ``exec`` REPLACES the shell
# with the very command that follows, in this directory, so that command
# is classified normally. ``eval``/``.``/``source`` run text the gate
# cannot read, but they run it HERE: they are :data:`OPAQUE_COMMANDS`,
# gated on the review rather than refused.
_EXEC_WRAPPERS = frozenset(
    {
        "sudo",
        "doas",
        "xargs",
        "find",
        "ssh",
        "strace",
    }
)

#: Wrappers that run the command after them HERE -- same directory, same
#: repository, same snapshot -- so the gate classifies that command and
#: the wrapper itself decides nothing (INFRA-463, critique F3 of
#: INFRA-461). ``timeout 10 bash do.sh`` is therefore `bash do.sh`
#: (gated on the review, cleared by ``record``) and ``timeout 10
#: ./do.sh`` is `./do.sh` (an ordinary program, allowed), instead of
#: both passing unseen because the wrapper held the command position.
#:
#: ``sudo``/``doas`` (another user), ``xargs`` (stdin), ``find -exec``
#: (once per path) and ``ssh`` (another host) stay in
#: :data:`_EXEC_WRAPPERS`: they run the verb somewhere this repository's
#: snapshot cannot answer for, so a guarded verb behind them is refused
#: rather than gated.
#:
#: INFRA-473 adds ``time`` (measures the command), ``setsid`` (a new
#: session, same directory), ``stdbuf`` (buffering set through the
#: environment) and ``busybox`` (runs the named applet): each runs the
#: command after it here, so `time bash do.sh` is `bash do.sh` -- gated,
#: cleared by ``record`` -- and `time git push` is `git push`, gated
#: rather than refused with no clearing command. The INFRA-461
#: critique's objection to widening them ("`time bash build.sh` becomes
#: a clean-tree refusal") predates INFRA-463, which made an opaque
#: command behind a transparent wrapper a gate, never a refusal.
#:
#: The INFRA-473 critique (01606115, I2) found the same shape behind
#: ``caffeinate`` (macOS: keep awake), ``ionice``/``chrt``/``taskset``
#: (I/O class, scheduling policy, CPU affinity), ``script`` (a pty
#: transcript to a FILE operand) and ``watch`` (reruns the command):
#: each runs the command here, so they join this list rather than
#: refusing a verb behind them with no clearing command while passing a
#: shell unseen. ``watch`` without ``-x`` and ``script -c STRING`` hand
#: their command to ``sh -c``, so :func:`_wrapped_shell_text` reads it
#: as shell text.
_TRANSPARENT_WRAPPERS = frozenset(
    {
        "env",
        "exec",
        "command",
        "nohup",
        "timeout",
        "nice",
        "time",
        "setsid",
        "stdbuf",
        "busybox",
        "caffeinate",
        "ionice",
        "chrt",
        "taskset",
        "script",
        "watch",
    }
)

#: Those wrappers' options that take a SEPARATE value, so the token
#: after one is data and not the command word.
_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    # INFRA-464: `-C`/`--chdir` (a directory operand) and
    # `-S`/`--split-string` (a whole command line env re-splits, the
    # shebang-line form) both take a SEPARATE value exactly like `-u`.
    # Without them here the fast-path walker (:func:`_skip_wrapper`)
    # mistook that value for the command word -- `env -C sub bash do.sh`
    # walked to `sub`, `env -S 'bash do.sh'` walked past the whole
    # string -- and the real command escaped analysis entirely on an
    # untriggered input (a dirty-tree bypass, not merely a refusal).
    "env": frozenset({"-u", "-C", "--chdir", "-S", "--split-string"}),
    "exec": frozenset({"-a"}),
    "command": frozenset(),
    "nohup": frozenset(),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "time": frozenset({"-o", "--output", "-f", "--format"}),
    "setsid": frozenset(),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "busybox": frozenset(),
    "caffeinate": frozenset({"-t", "-w"}),
    "ionice": frozenset(
        {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid",
         "-u", "--uid"}
    ),
    "chrt": frozenset(
        {"-T", "--sched-runtime", "-P", "--sched-period", "-D",
         "--sched-deadline"}
    ),
    "taskset": frozenset(),
    "script": frozenset(
        {"-c", "--command", "-E", "--echo", "-I", "--log-in", "-O",
         "--log-out", "-B", "--log-io", "-T", "--log-timing", "-m",
         "--logging-format", "-o", "--output-limit", "-t"}
    ),
    "watch": frozenset({"-n", "--interval", "-q", "--equexit"}),
}

#: ``xargs`` options that take a SEPARATE value. ``xargs`` stays in
#: :data:`_EXEC_WRAPPERS` -- the arguments it appends come from stdin --
#: but the command it runs is still a command position: `xargs bash`
#: runs a shell HERE on text the gate cannot read, exactly like `bash
#: do.sh`, so the walkers step over it to find that shell (INFRA-473).
_XARGS_VALUE_OPTIONS = frozenset(
    {
        "-a",
        "--arg-file",
        "-d",
        "--delimiter",
        "-E",
        "-I",
        "-L",
        "--max-lines",
        "-n",
        "--max-args",
        "-P",
        "--max-procs",
        "-s",
        "--max-chars",
        "--process-slot-var",
        # BSD/macOS: `-J replstr`, `-R replacements`, `-S replsize`. Read
        # as flags, their value was taken for the command xargs runs, so
        # `xargs -J % git commit` classified `%` (critique 01606115 B1).
        "-J",
        "-R",
        "-S",
    }
)

#: The `find` primaries whose operands, up to `;` or `{} +`, are a
#: command it runs once per found path (or batch of paths).
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})

#: The words :func:`_classify_words` consumes as a wrapper before the
#: command they run -- behind ``xargs``, one with nothing after it runs
#: the first word of stdin.
_WRAPPER_BASES = frozenset({*_TRANSPARENT_WRAPPERS, *_UV_RUNNERS})

#: Wrappers that take one bare OPERAND of their own before the command
#: word: ``timeout DURATION COMMAND``, ``chrt PRIORITY COMMAND``,
#: ``taskset MASK COMMAND``, ``script FILE COMMAND``.
_OPERAND_WRAPPERS = frozenset({"timeout", "chrt", "taskset", "script"})

#: Words that only DECORATE the command after them, so the command word
#: is the next one (critique F2). Used by :func:`_worktree_script` to
#: see `./do.sh` through `exec `, `sudo ` or `time `.
_COMMAND_PREFIXES = frozenset(
    {"exec", "command", *_TRANSPARENT_WRAPPERS, *_EXEC_WRAPPERS}
)

#: The non-shell words that make an input worth analyzing at all.
#:
#: INFRA-394 stage 3 deliberately does NOT put the bare word ``harness``
#: here, though it IS a launcher basename: "harness" is an ordinary
#: English word in this codebase (a test harness, the Harness system),
#: and the ``fish`` measurement recorded on ``_REACHES_GIT`` below is
#: exactly what happens when an
#: ordinary word becomes a trigger. The guarded invocation is reached
#: instead through its own subcommand -- every ``harness reviewer-fix``
#: contains ``reviewer-fix`` -- so the gate still fires on the act while
#: a sentence about a harness never does. ``harness status`` now skips
#: the analysis it would previously have passed as safe: the same
#: answer, sooner.
_TRIGGER_WORDS = frozenset(
    {"git", command_names.LEGACY_LAUNCHER, REVIEWER_FIX_COMMAND, *_CHDIR_BUILTINS}
)

# The one question the structural blocks ask before failing closed
# (correction 7aab5ce7 packet 3): could this text reach a guarded
# operation at all? A subshell, a background `&`, a heredoc or
# untokenizable text cannot be attributed to a command position, so the
# gate blocks it -- but only when a word that could BE the command is
# present. Prose in a quoted argument (a Reviewer's own verdict) is not.
#
# `fish` is deliberately left out of the alternation (critique F5): this
# pattern is matched against raw PROSE, and `fish` is the one shell whose
# name is an ordinary English word -- with it in, `echo "big fish" & echo
# "commit later"` became a hard fail-closed refusal that `record` cannot
# clear, a measured regression against main on a CLEAN tree. Only the
# command-position question (:func:`_runs_unread_text`) needs `fish`, and
# it reads `_SHELLS` whole: `fish do.sh` is still gated. `ash` (INFRA-473)
# is excluded for the same reason (:data:`_PROSE_WORD_SHELLS`).
#
# A shell name is matched with a `.` excluded from the left boundary
# (INFRA-463): `\bsh\b` matched the EXTENSION of every `do.sh`, so
# `fish do.sh &` was refused for the file name rather than for the
# shell, and `./release.sh &` -- which reaches no git at all -- was
# refused outright. `/bin/sh` still matches: only a dot is excluded.
_REACHES_GIT = re.compile(
    r"(?<!\.)\b(?:"
    + "|".join(sorted(_SHELLS - _PROSE_WORD_SHELLS, key=len, reverse=True))
    + r")\b|\b(?:"
    + "|".join(sorted(_TRIGGER_WORDS, key=len, reverse=True))
    + r")\b"
    # INFRA-582 slice 2: the noun-verb ``review fix``, as a PAIR -- the
    # bare word ``review`` is ordinary prose and must not be a trigger.
    # INFRA-600 (critique item 5): shares :data:`_REVIEW_FIX_GAP` with
    # :data:`_TRIGGER` rather than its own narrower ``[ \t]+``-adjacency
    # copy, which never matched ``review -- fix`` (critique B1).
    + rf"|{_REVIEW_FIX_GAP}"
)


def _reaches_git(text: str) -> bool:
    """Whether the text contains a word that could be a guarded command."""

    return bool(_REACHES_GIT.search(text))


def _runs_unread_text(word: str) -> bool:
    """Whether this command word may execute text the gate cannot read.

    ``.``/``source`` run a script file and ``eval`` re-splits a string
    after expansion; a SHELL runs whatever it is handed -- a script file
    (`bash do.sh`), stdin (`bash -s < do.sh`, a heredoc), an unmodeled
    option, or a ``-c`` string. Only that ``-c`` string is in the input,
    and only :func:`_shell_runner` can tell which form this is, so from
    the fast path's point of view the whole class is one case: the
    premise "tokens that name no guarded verb cannot name a guarded
    operation" is false for every one of them.

    INFRA-461: the shells were missing here, so `bash do.sh` on a dirty
    unreviewed tree returned early from the fast path and never reached
    :func:`_shell_runner` at all. The merged test passed only because its
    script was named ``script-that-commits.sh`` -- the TRIGGER matched
    the file name, not the shell. :data:`_SHELLS` is the one list both
    this and :data:`_REACHES_GIT` read, so the two cannot drift apart.

    The basename is lowered (critique F4): the default macOS filesystem
    is case-insensitive, so `/bin/BASH do.sh` really does run bash.
    """

    return word.rsplit("/", 1)[-1].lower() in _OPAQUE_COMMANDS | _SHELLS


# Environment overrides that relocate the repository a git command acts
# on. Inherited values are replayed identically; values introduced by
# the command line itself are rejected.
_CONTEXT_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
    }
)
# -c / GIT_CONFIG_* keys that redirect the effective repository or pull
# in unmodeled configuration.
_CONTEXT_CONFIG_KEYS = frozenset({"core.worktree", "core.bare", "include.path"})

# git global options proven inert for target resolution.
_INERT_GIT_OPTIONS = frozenset(
    {
        "-p",
        "--paginate",
        "-P",
        "--no-pager",
        "--no-optional-locks",
        "--no-replace-objects",
        "--literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
    }
)
_VALUE_SELECTORS = frozenset({"-C", "--git-dir", "--work-tree"})

# git subcommands positively known not to be commit or push (builtins
# cannot be shadowed by aliases). Anything not listed blocks when the
# input is triggered, because an alias could expand to a guarded verb.
_SAFE_GIT_SUBCOMMANDS = frozenset(
    {
        "add",
        "apply",
        "blame",
        "branch",
        "cat-file",
        "checkout",
        "cherry-pick",
        "clean",
        "clone",
        "describe",
        "diff",
        "fetch",
        "grep",
        "init",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge",
        "mv",
        "pull",
        "rebase",
        "reflog",
        "remote",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "shortlog",
        "show",
        "stash",
        "status",
        "switch",
        "tag",
    }
)

_SAFE = ("safe", None)


class GuardError(RuntimeError):
    """Raised when the review state of the workspace cannot be read."""


@dataclass(frozen=True, slots=True)
class GuardDecision:
    """One gate decision: allow the command, or block it with a reason."""

    allowed: bool
    reason: str


@dataclass(frozen=True, slots=True)
class GitInvocation:
    """One guarded git invocation and its effective-context selectors.

    ``context`` holds the ordered ``(option, value)`` pairs — simulated
    ``-C`` steps from ``cd`` builtins plus the invocation's own ``-C``,
    ``--git-dir``, and ``--work-tree`` — exactly as git would apply
    them. ``unresolvable`` names the reason the effective target cannot
    be proven, which fails the gate closed. ``env_ops`` holds the
    ordered environment operations the command line applies before the
    invocation runs — ``("clear",)``, ``("unset", name)``,
    ``("set", name, value)`` — exactly as ``env`` would; the gate
    replays them onto the inherited environment and resolves and
    snapshots under the result.
    """

    subcommand: str
    context: tuple[tuple[str, str], ...] = ()
    unresolvable: str | None = None
    env_ops: tuple[tuple[str, ...], ...] = ()
    #: For an :data:`OPAQUE_COMMAND` invocation, the command word that
    #: stands in for the operation the gate cannot read (``source``,
    #: ``eval``, a shell running a script instead of a ``-c`` string).
    #: It names the command in the block reason.
    via: str | None = None


def guarded_subcommand(command: object) -> str | None:
    """Return the guarded operation the command may invoke, or ``None``.

    ``commit``/``push`` for git, :data:`REVIEWER_FIX_COMMAND` for the
    launcher subcommand that commits and pushes the Reviewer's own
    worktree, and :data:`OPAQUE_COMMAND` for a command position running
    text the gate cannot read (which is gated on the review, not
    refused).

    Accepts the shell string or argv list found in a PreToolUse
    ``tool_input.command``. Input the recognizer cannot positively
    prove safe is reported as a guarded invocation whose
    ``unresolvable`` reason fails the gate closed.
    """

    invocations = guarded_invocations(command)
    return invocations[0].subcommand if invocations else None


def guarded_invocations(command: object) -> tuple[GitInvocation, ...]:
    """Every guarded git invocation in the command, with its context.

    The default is inverted from the original parser (correction
    743338e2): once the conservative trigger fires, anything that is
    not positively proven safe is returned as a guarded invocation
    carrying an ``unresolvable`` reason, so the gate blocks it.
    """

    if isinstance(command, list | tuple):
        return _analyze_argv([str(token) for token in command])
    return _analyze_shell(str(command))


def _loose_verb(text: str) -> str:
    match = _TRIGGER.search(text)
    if match and match.group("reviewfix") is not None:
        return REVIEWER_FIX_COMMAND
    return match.group(0).lower() if match else "commit"


def _verb_label(subcommand: str, via: str | None = None) -> str:
    """How a blocked operation is named in the reason.

    ``git commit``/``git push`` keep their exact wording; the one
    non-git guarded operation names itself (packet 2); an opaque
    command names the word that hides the operation.
    """

    if subcommand == OPAQUE_COMMAND:
        return f"a command run through `{via or 'an unreadable command'}`"
    if subcommand == REVIEWER_FIX_COMMAND:
        return command_names.render(REVIEWER_FIX_COMMAND)
    return f"git {subcommand}"


def _context_env_name(name: str) -> bool:
    return name in _CONTEXT_ENV or name.startswith("GIT_CONFIG")


def _context_config_key(key: str) -> bool:
    return key in _CONTEXT_CONFIG_KEYS or key.startswith("includeif.")


def _unproven(value: str) -> bool:
    """Whether a token's value cannot be read literally by the gate.

    An unexpanded variable (``$X``), and a command substitution the scan
    replaced with :data:`_SUBSTITUTION_MARK`, are both values the gate
    cannot resolve, so wherever one decides a repository, a command name
    or a guarded invocation's arguments, it blocks.
    """

    return "$" in value or _SUBSTITUTION_MARK in value


# ``_shell_tokens`` is the shared ``hermes_orchestrator.shell_words.
# shell_tokens`` (INFRA-558 correction 1b6bfb08 packet 2), imported
# above under this same name -- every call below is unchanged, and it
# always tokenizes one already-line-split logical line.
#
# ``_scan`` (with its ``$(``/backquote/heredoc helpers) is the shared
# ``hermes_orchestrator.shell_words.scan``, moved there verbatim
# (INFRA-558 correction 1b6bfb08, critique S1-S3) and imported above
# under this same name, so every call below is unchanged and
# ``checkout_guard`` splits logical lines, substitutions and heredoc
# bodies exactly as this gate does.

# ``_strip_redirections`` is the shared ``hermes_orchestrator.
# shell_words.strip_redirections`` (INFRA-558 correction 1b6bfb08
# packet 2), imported above under this same name -- every call below
# (and its behavior against ``_REDIRECTS``, also shared) is unchanged.


#: ``xargs`` (GNU) options whose value is OPTIONAL and so only ever
#: attached: `-e[EOF]`, `-i[REPLACE]`, `-l[MAX-LINES]` take the rest of
#: their cluster, never the next word.
_XARGS_ATTACHED_OPTIONS = frozenset({"-e", "-i", "-l"})


def _short_cluster(
    token: str,
    values: frozenset[str],
    attached_only: frozenset[str] = frozenset(),
) -> tuple[str, str | None, str | None]:
    """Read one short-option word the way ``getopt`` does.

    `-dn 1` is `-d -n 1` and `-qc'git commit'` is `-q -c 'git commit'`:
    letters are flags until the first one that takes a value, and that
    value is the rest of the word or, when nothing is left, the NEXT
    word (INFRA-473 second fold: read as one flag, `watch -dn 1 git
    commit`, `ionice -tc 3 …`, `script -qc 'git commit' f` and `xargs
    -0n 1 git commit` all put a value where the command word is, and
    the command was allowed on a dirty unreviewed tree). The result is
    the flag letters before it, that option, and its attached value --
    ``None`` when the value is the next word; ``(flags, None, None)``
    when every letter is a flag. Long options are not clusters and
    are not passed here.
    """

    flags = ""
    for position in range(1, len(token)):
        option = "-" + token[position]
        rest = token[position + 1 :]
        if option in values:
            return flags, option, rest or None
        if option in attached_only:
            return flags, option, rest
        flags += token[position]
    return flags, None, None


def _takes_next(
    token: str,
    values: frozenset[str],
    attached_only: frozenset[str] = frozenset(),
) -> bool:
    """Whether an option word consumes the word after it as its value."""

    if token.startswith("--"):
        return token in values
    _, option, attached = _short_cluster(token, values, attached_only)
    return option in values and attached is None


def _skip_wrapper(tokens: list[str], index: int, base: str) -> int:
    """The index after one :data:`_TRANSPARENT_WRAPPERS` word and its own
    options and operand -- the position of the command it runs."""

    value_options = _WRAPPER_VALUE_OPTIONS.get(base, frozenset())
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if base == "env" and (token == "-" or _ASSIGNMENT.match(token)):
            index += 1
            continue
        if len(token) > 1 and token.startswith("-"):
            index += 2 if _takes_next(token, value_options) else 1
            continue
        break
    if base in _OPERAND_WRAPPERS and index < len(tokens):
        index += 1  # `timeout DURATION ...`
    return index


def _skip_xargs(tokens: list[str], index: int) -> tuple[int, frozenset[str]]:
    """The index after ``xargs`` and its own options -- the position of
    the command it runs once per batch of stdin arguments -- and the
    replacement strings (``-I``/``-J``/``-i``/``--replace``) xargs
    substitutes with stdin text in that command."""

    replacements: set[str] = set()
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1, frozenset(replacements)
        if len(token) < 2 or not token.startswith("-"):
            break
        if token.startswith("--"):
            if token == "--replace":
                replacements.add("{}")
            elif token.startswith("--replace="):
                replacements.add(token.split("=", 1)[1])
            index += 2 if token in _XARGS_VALUE_OPTIONS else 1
            continue
        _, option, attached = _short_cluster(
            token, _XARGS_VALUE_OPTIONS, _XARGS_ATTACHED_OPTIONS
        )
        index += 1
        if option in {"-I", "-J"}:
            if attached is None and index < len(tokens):
                replacements.add(tokens[index])
            elif attached is not None:
                replacements.add(attached)
        elif option == "-i":
            replacements.add(attached or "{}")
        if option in _XARGS_VALUE_OPTIONS and attached is None:
            index += 1
    return index, frozenset(replacements)


def _wrapped_shell_text(
    tokens: list[str], index: int, base: str
) -> tuple[int, str] | None:
    """The command text ``watch``/``script``/``env`` hand to another
    reader, if any.

    ``watch CMD ARGS`` joins its words with spaces and runs them through
    ``sh -c`` (unless ``-x``), so `watch 'bash do.sh'` is a shell running
    `bash do.sh` even though no word of it is `bash`; ``script -c STRING
    FILE`` (util-linux) does the same with its ``-c`` value, also inside
    a cluster (`script -qc STRING`). ``env -S STRING``/``--split-string``
    (INFRA-464) is different in kind -- no shell reads it, ``env`` itself
    word-splits ``STRING`` and runs the result directly, the shebang-line
    form (``#!/usr/bin/env -S prog arg``) -- but the same "text hides a
    command" shape, so it is modeled here too, on the strict condition
    that the split string is the LAST thing in this simple command: any
    argument after it (``env -S '...' EXTRA``) is not a form this models,
    so it is left unmodeled (returns ``None``, same as an unrecognized
    option) rather than silently dropping ``EXTRA``.

    The result is the index where the wrapped text ends (the next shell
    operator) and that text; ``None`` means the wrapper runs the words
    after it as argv, exactly like any other transparent wrapper.
    """

    end = index + 1
    while end < len(tokens) and not _operator_token(tokens[end]):
        end += 1
    values = _WRAPPER_VALUE_OPTIONS[base]
    position = index + 1
    command: str | None = None
    while position < end:
        token = tokens[position]
        if token == "--":
            position += 1
            break
        if not token.startswith("-") or len(token) == 1:
            break
        if token.startswith("--"):
            if base == "script" and token == "--command":
                if position + 1 >= end:
                    return None
                command, position = tokens[position + 1], position + 2
                continue
            if base == "script" and token.startswith("--command="):
                command, position = token.split("=", 1)[1], position + 1
                continue
            if base == "watch" and token == "--exec":
                return None
            if base == "env" and token == "--split-string":
                if position + 1 >= end or position + 2 != end:
                    return None  # missing value, or something trails it
                command, position = tokens[position + 1], position + 2
                continue
            if base == "env" and token.startswith("--split-string="):
                if position + 1 != end:
                    return None  # something trails the split string
                command, position = token.split("=", 1)[1], position + 1
                continue
            position += 2 if token in values else 1
            continue
        flags, option, attached = _short_cluster(token, values)
        if base == "watch" and "x" in flags:
            return None
        if base == "script" and option == "-c":
            # util-linux keeps the LAST -c, so every one is read.
            if attached is not None:
                command, position = attached, position + 1
                continue
            if position + 1 >= end:
                return None
            command, position = tokens[position + 1], position + 2
            continue
        if base == "env" and option == "-S":
            if attached is not None:
                if position + 1 != end:
                    return None  # something trails the split string
                command, position = attached, position + 1
                continue
            if position + 1 >= end or position + 2 != end:
                return None  # missing value, or something trails it
            command, position = tokens[position + 1], position + 2
            continue
        position += 2 if option is not None and attached is None else 1
    if command is not None:
        return end, command
    if base == "watch" and position < end:
        return end, " ".join(tokens[position:end])
    return None


def _command_words(
    tokens: list[str], *, past_prefixes: bool = False
) -> list[str]:
    """The words in a COMMAND position in this token line.

    A punctuation run (``;``, ``&&``, ``|``, ...) opens a new command
    position; everything after the first word of one is arguments. Only
    a command position counts, so `grep -rn source src/` is still just a
    grep and `ls bash` is still just an ls. Redirections are removed
    first, so a redirect target is never mistaken for a command.

    A transparent wrapper (:func:`_skip_wrapper`), a leading
    ``VAR=value`` and ``xargs``'s options are stepped over in BOTH modes,
    because the command they run is the one the classifier will decide
    on (INFRA-463: `timeout 10 bash do.sh` used to return the WRAPPER, so
    the shell behind it was never classified). The text ``watch`` and
    ``script -c`` hand to ``sh -c`` is re-tokenized in place
    (:func:`_wrapped_shell_text`), and the word after a ``find -exec``
    is a command position too. The walk is a loop, never a recursion,
    so a 1000-word wrapper chain costs nothing. ``past_prefixes`` additionally skips the
    words that only decorate a command without the gate modeling them --
    ``sudo``, ``xargs``, ``time`` and their options -- so the real
    command word is the one returned (critique F2: `exec ./do.sh` and
    `sudo ./do.sh` otherwise hid the script). Only
    :func:`_worktree_script` asks for that: an unmodeled wrapper around
    a shell is refused rather than gated, so the fast path must not
    treat it as transparent. A shell keyword that introduces a command
    (:data:`_KEYWORD_PREFIXES`, INFRA-501) is stepped over the same way.
    """

    words: list[str] = []
    tokens = _strip_redirections(tokens)
    at_command = True
    in_find = False
    index = 0
    rewraps = 0
    while index < len(tokens):
        token = tokens[index]
        if _operator_token(token):
            at_command = True
            in_find = False
            index += 1
            continue
        if not at_command:
            if in_find and token in _FIND_EXEC:
                # `find … -exec bash {} \;` -- the word after -exec is
                # a command find runs here (critique 01606115 I2).
                at_command = True
            index += 1
            continue
        if token in _FIND_EXEC:
            # A find expression continued past an escaped `\;`, which
            # the tokenizer cannot tell from a shell `;`.
            index += 1
            continue
        if _ASSIGNMENT.match(token) or token in _KEYWORD_PREFIXES:
            index += 1
            continue
        base = token.rsplit("/", 1)[-1].lower()
        if base in {"watch", "script", "env"}:
            wrapped = _wrapped_shell_text(tokens, index, base)
            if wrapped is not None:
                # `watch`/`script` hand the text to `sh -c`; `env -S`
                # word-splits it directly (INFRA-464). Either way its own
                # command positions replace the wrapper's words.
                end, text = wrapped
                # Each re-tokenization re-reads the tail, so an unbounded
                # `watch watch …` chain is quadratic and outlives the
                # hook's timeout; it counts as nesting.
                rewraps += 1
                if rewraps > _MAX_NESTING:
                    raise _NestingTooDeep
                inner = _shell_tokens(text) or []
                tokens = tokens[:index] + inner + tokens[end:]
                continue
        if base in _TRANSPARENT_WRAPPERS:
            index = _skip_wrapper(tokens, index, base)
            while index < len(tokens) and tokens[index] == "!":
                index += 1  # `time ! git commit` (INFRA-501)
            continue
        if base == "xargs":
            # `xargs bash` runs a shell here (INFRA-473): the command
            # after xargs's options is the one in command position.
            index = _skip_xargs(tokens, index)[0]
            continue
        if base == "find" or token.startswith("-"):
            in_find = True
        if past_prefixes and (token.startswith("-") or base in _COMMAND_PREFIXES):
            index += 1
            continue
        words.append(token)
        at_command = False
        index += 1
    return words


def _unread_command_word(tokens: list[str]) -> str | None:
    """The first COMMAND position in this line that runs text the gate
    cannot read -- ``.``/``source``/``eval`` or a shell
    (:func:`_runs_unread_text`) or a command substitution as the command
    word -- named as it is blocked, or ``None``."""

    for word in _command_words(tokens):
        if _SUBSTITUTION_MARK in word:
            # INFRA-501: `$(cat do.sh)` / `` `cat do.sh` `` in a command
            # position runs whatever the substitution prints -- text the
            # gate cannot read, exactly like `eval`.
            return "command substitution"
        if _runs_unread_text(word):
            return word.rsplit("/", 1)[-1].lower()
    return None


def _opaque_command_word(tokens: list[str]) -> bool:
    """Whether a COMMAND position in this line runs unread text."""

    return _unread_command_word(tokens) is not None


#: How many shells (`bash -c`) and substitutions (`$( )`) the gate
#: reads into, one inside another, before it stops (INFRA-473). Each
#: level is classified with the same :func:`_analyze_shell`; without a
#: bound, `echo $(echo $(… git commit …))` nested ~1000 deep -- an 8 KB
#: command -- raised RecursionError out of the hook, an exit that is
#: neither allow nor block.
_MAX_NESTING = 32
_NESTING: contextvars.ContextVar[int] = contextvars.ContextVar(
    "ponytail_gate_nesting", default=0
)


class _NestingTooDeep(Exception):
    """Raised past :data:`_MAX_NESTING`; answered at the outermost level."""


def _analyze_shell(
    text: str,
    context: tuple[tuple[str, str], ...] = (),
    problem: str | None = None,
    env_ops: tuple[tuple[str, ...], ...] = (),
) -> tuple[GitInvocation, ...]:
    """Classify shell text, reading nested shells and substitutions with
    this same function up to :data:`_MAX_NESTING` levels deep.

    Past the bound the whole command gets the answer of the one rule
    INFRA-463 set for text the gate cannot read: a guarded verb present
    anywhere fails closed (run it directly, on its own line); otherwise
    the command is gated on the review and cleared by ``record``.
    """

    depth = _NESTING.get()
    if depth >= _MAX_NESTING:
        raise _NestingTooDeep
    token = _NESTING.set(depth + 1)
    try:
        return _analyze_shell_level(text, context, problem, env_ops)
    except _NestingTooDeep:
        if depth:
            raise
        nested = (
            f"shells or substitutions nested more than {_MAX_NESTING} "
            "levels deep"
        )
        if _TRIGGER.search(text):
            reason = (
                f"it is reached through {nested}; run the guarded command "
                "directly, on its own line"
            )
            return (GitInvocation(_loose_verb(text), unresolvable=reason),)
        return (
            GitInvocation(OPAQUE_COMMAND, context, problem, env_ops, via=nested),
        )
    finally:
        _NESTING.reset(token)


def _analyze_shell_level(
    text: str,
    context: tuple[tuple[str, str], ...],
    problem: str | None,
    env_ops: tuple[tuple[str, ...], ...],
) -> tuple[GitInvocation, ...]:
    lines, substitutions, heredocs, scan_problem = _scan(text)
    if scan_problem is not None:
        # Nothing was tokenized, so the raw text is all there is to
        # decide on -- exactly as before.
        if not _TRIGGER.search(text) or not _reaches_git(text):
            return ()
        return (GitInvocation(_loose_verb(text), unresolvable=scan_problem),)

    tokenized: list[list[str]] = []
    untokenizable = False
    for line in lines:
        tokens = _shell_tokens(line)
        if tokens is None:
            untokenizable = untokenizable or _reaches_git(line)
            tokens = []
        tokenized.append(tokens)

    # The permissiveness fast path, decided from the TOKENS (critique
    # F2): `git c'o'mmit -am x` reassembles to `git commit -am x` here,
    # so quote- and backslash-splitting the verb is not a bypass. The
    # raw text and the heredoc bodies are unioned in so nothing that
    # used to be analyzed stops being analyzed -- a heredoc body that
    # names a guarded verb still triggers, and the structural blocks
    # below still see it.
    trigger_text = "\n".join(
        [
            text,
            *(" ".join(tokens) for tokens in tokenized),
            *(body for _, body in heredocs),
        ]
    )
    triggered = bool(_TRIGGER.search(trigger_text))
    opaque_via = next(
        (
            word
            for word in (_unread_command_word(tokens) for tokens in tokenized)
            if word is not None
        ),
        None,
    )
    # Every substitution is read once, here, before the fast path
    # (INFRA-501): `echo $(bash do.sh)` names no guarded verb and its
    # command word is `echo`, yet the substitution RUNS a shell on text
    # the gate cannot read -- so what the substitution reaches turns the
    # fast path off exactly as a command word would.
    # An UNQUOTED heredoc body is expanded before it is handed over, so
    # its substitutions run too and join the same early pass (critique
    # I3: `cat <<EOF` around `$(bash do.sh)` passed unread).
    reads = list(substitutions)
    body_problems: list[tuple[str, str]] = []
    for quoted, body in heredocs:
        if quoted:
            continue
        _, body_substitutions, _, body_problem = _scan(body)
        if body_problem is not None:
            body_problems.append((body, body_problem))
            continue
        reads.extend(
            (f"{kind} in an unquoted heredoc body", inner)
            for kind, inner in body_substitutions
        )
    nested = [
        (kind, _analyze_shell(inner, context, problem, env_ops))
        for kind, inner in reads
    ]
    # An interpreter reading program text from a heredoc (`python3 - <<EOF`)
    # is the stdin form of the one-liner rule (critique M2).
    # Only a reader given no program of its own counts (correction
    # 6ccf73a8 M4): `cat <<EOF … EOF` then `python3 -m pytest` is not
    # python reading the heredoc. (The scan removes the `<<` operator,
    # so the reader is any bare interpreter on a line with such a body.)
    stdin_reader = next(
        (
            reader
            for tokens in tokenized
            for segment in _simple_commands(tokens)
            for reader in (_stdin_reader(segment),)
            if reader is not None
            and any(_program_text_reaches_git(body, reader) for _, body in heredocs)
        ),
        None,
    )
    if opaque_via is None and any(found for _, found in nested):
        opaque_via = "command substitution"
    if not triggered and opaque_via is None:
        return ()
    verb = _loose_verb(trigger_text)

    def block(reason: str) -> tuple[GitInvocation, ...]:
        """Fail this input closed -- or gate it, when nothing is guarded.

        INFRA-463, the one rule this issue adds: a STRUCTURAL refusal
        (an unmodeled operator, a pipeline, a subshell, a background
        ``&``, a heredoc the gate cannot delimit, untokenizable text, a
        wrapper that is not modeled) exists to stop a guarded verb the
        gate cannot attribute to a proven repository. When no guarded
        verb is present at all, there is nothing to attribute: the line
        reached classification only because an opaque command word
        turned the permissiveness fast path off, and the honest answer
        to "this shell may run anything" is the review state of this
        repository -- blocked while dirty and unreviewed, allowed on a
        clean tree and after ``record`` -- exactly as `bash do.sh`
        already answers. Refusing the same command for carrying `2>&1`
        or `| tail` was a fail-closed state with no clearing command,
        on the seats that run every review.
        """

        if triggered:
            return (GitInvocation(verb, unresolvable=reason),)
        return (
            GitInvocation(
                OPAQUE_COMMAND,
                tuple(context),
                problem,
                env_ops,
                via=opaque_via,
            ),
        )

    if untokenizable:
        return block("the shell text could not be tokenized")

    # A guarded operation reached THROUGH a substitution blocks: its
    # surrounding directory and environment cannot be attributed. A
    # substitution that reaches nothing guarded is just an argument.
    for kind, reached in nested:
        if reached:
            return block(f"{kind} cannot be proven safe")

    # A heredoc body is data (critique F5) -- but an UNQUOTED delimiter
    # means the shell expands that data before handing it over, so a
    # substitution inside it really does run and is analyzed like any
    # other. A quoted delimiter (`<<'EOF'`) makes the body literal.
    for body, body_problem in body_problems:
        if _reaches_git(body):
            return block(f"an unquoted heredoc body in which {body_problem}")

    chdirs = list(context)
    state = {"problem": problem}
    found: list[GitInvocation] = []
    for line, tokens in zip(lines, tokenized, strict=True):
        outcome = _analyze_line(line, tokens, chdirs, state, env_ops)
        if isinstance(outcome, str):
            return block(outcome)
        found.extend(outcome)
    if stdin_reader is not None:
        found.append(
            GitInvocation(
                OPAQUE_COMMAND,
                tuple(chdirs),
                state["problem"],
                env_ops,
                via=f"{stdin_reader} reading a heredoc",
            )
        )
    if not triggered:
        # The same rule as `block`, for the reason an invocation CARRIES
        # rather than the one that stopped the line (INFRA-463): an
        # untrackable `cd`/`popd` earlier in the line made even a gated
        # opaque command unresolvable, so `cd $DIR && bash do.sh` was
        # refused with no clearing command. With no guarded verb
        # present, every invocation here is an OPAQUE_COMMAND -- only a
        # guarded verb produces any other kind -- and the honest answer
        # for a command the gate cannot read is the review state of the
        # repository it CAN see, exactly as `bash do.sh` answers when
        # the script's own `cd` is equally invisible.
        found = [
            invocation
            if invocation.unresolvable is None
            else replace(invocation, unresolvable=None)
            for invocation in found
        ]
    return tuple(found)


def _analyze_line(
    line: str,
    tokens: list[str],
    chdirs: list[tuple[str, str]],
    state: dict[str, str | None],
    env_ops: tuple[tuple[str, ...], ...],
) -> tuple[GitInvocation, ...] | str:
    """One logical line: its guarded invocations, or a block reason."""

    segments: list[list[str]] = [[]]
    # The operator that opened each segment (`None` for the first); a
    # `{` is recorded as `{f` for a function body and `{g` for a plain
    # brace group, which only the former conditions a `cd`.
    joiners: list[str | None] = [None]
    has_pipe = False
    previous: str | None = None
    for token in tokens:
        if _operator_token(token):
            joiner = token
            if token == "{":
                body = previous == _FUNCTION_PARENS or (
                    len(segments[-1]) == 2 and segments[-1][0] == "function"
                )
                joiner = "{f" if body else "{g"
            previous = token
            if (
                token in _SAFE_SEPARATORS
                or token in _BRACE_GROUP
                or (
                    token == _FUNCTION_PARENS
                    and segments[-1][-1:] != []
                    and _NAME.match(segments[-1][-1]) is not None
                    and segments[-1][:-1] in ([], ["function"])
                )
            ):
                # `{`/`}` (INFRA-468) just open a fresh segment, exactly
                # like `;` -- a brace group is not a control-flow
                # combinator (there is nothing to attribute a guarded
                # verb ACROSS, unlike `&&`/`||`), so it never reaches the
                # `_reaches_git` fail-closed branch below at all.
                segments.append([])
                joiners.append(joiner)
            elif token == "|":
                has_pipe = True
                segments.append([])
                joiners.append(joiner)
            elif token in _REDIRECTS:
                segments[-1].append(token)
            elif _reaches_git(line):
                return f"the shell operator `{token}` cannot be proven safe"
            else:
                # An unmodeled operator in a line that cannot reach a
                # guarded command: whatever it separates is not one.
                segments.append([])
                joiners.append(joiner)
        else:
            previous = token
            segments[-1].append(token)

    found: list[GitInvocation] = []
    and_or: list[str] = []  # the `&&`/`||` joiners of the current list
    for position, segment in enumerate(segments):
        joiner = joiners[position]
        if joiner in ("&&", "||"):
            and_or.append(joiner)
        else:
            and_or = []
        if state.get("pending") and joiner != "&&":
            # The and-or list that held a `cd` behind `&&` ended (or met
            # `||`): past it, that `cd` may not have run.
            state["problem"] = state["problem"] or state["pending"]
            state["pending"] = None
        _track_constructs(segment, joiner, state)
        in_pipeline = joiner == "|" or joiners[position + 1 : position + 2] == ["|"]
        if "k" in (state.get("open") or "") or "f" in (state.get("open") or ""):
            state["conditional"] = "an unclosed shell construct or function body"
        elif in_pipeline:
            state["conditional"] = "a pipeline"
        elif "||" in and_or:
            state["conditional"] = "a `||`"
        else:
            state["conditional"] = None
        state["after_and"] = "a `&&`" if and_or else None
        kind, value = _classify_segment(segment, chdirs, state, env_ops)
        if kind == "blocked":
            return str(value)
        if kind == "guarded":
            found.extend(value)  # type: ignore[arg-type]
    if state.get("pending"):
        state["problem"] = state["problem"] or state["pending"]
        state["pending"] = None
    state["conditional"] = state["after_and"] = None
    if has_pipe:
        # `echo CODE | python3 -` is the pipe form of the one-liner rule
        # (critique M2): the line is the only text the reader can get.
        # Only a reader given no program of its own counts (correction
        # 6ccf73a8 M4): `grep x | python3 -c CODE` reads its code, not
        # the pipe.
        reader = next(
            (
                r
                for index, segment in enumerate(segments)
                if joiners[index] == "|"
                for r in (_stdin_reader(segment),)
                if r is not None
            ),
            None,
        )
        if reader is not None and _program_text_reaches_git(line, reader):
            found.append(
                GitInvocation(
                    OPAQUE_COMMAND,
                    tuple(chdirs),
                    state["problem"],
                    env_ops,
                    via=f"{reader} reading a pipe",
                )
            )
    if has_pipe and any(
        invocation.subcommand != OPAQUE_COMMAND for invocation in found
    ):
        # A pipeline's segments run concurrently in subshells, so a
        # guarded verb in one cannot be attributed. An OPAQUE command in
        # a pipeline is not a guarded verb (INFRA-463): it is a shell
        # the gate cannot read, whose answer is the review state of this
        # repository whether or not its output is piped to `tail`.
        return (
            "a pipeline cannot carry git commit or push; "
            "run the guarded git command on its own"
        )
    return tuple(found)


def _analyze_argv(argv: list[str]) -> tuple[GitInvocation, ...]:
    text = " ".join(argv)
    triggered = bool(_TRIGGER.search(text))
    opaque_via = _unread_command_word(argv) if argv else None
    if not argv or (not triggered and opaque_via is None):
        return ()
    verb = _loose_verb(text)
    # Basenames are lowered wherever a shell is recognized (critique F4).
    program = argv[0].rsplit("/", 1)[-1].lower()
    if program in _SHELLS:
        kind, value = _shell_runner(argv[1:], (), None, program=program)
    else:
        kind, value = _classify_segment(list(argv), [], {"problem": None})
    if kind == "blocked":
        # The same rule as `_analyze_shell.block` (INFRA-463): with no
        # guarded verb present there is nothing to fail closed about,
        # so the opaque command is gated on the review instead.
        if not triggered and opaque_via is not None:
            return (GitInvocation(OPAQUE_COMMAND, via=opaque_via),)
        return (GitInvocation(verb, unresolvable=str(value)),)
    if kind == "guarded":
        return tuple(value)  # type: ignore[arg-type]
    return ()


def _driver_refusal(driver: str, detail: str | None = None) -> tuple[str, str]:
    """The refusal for a guarded verb, or an unattributable command,
    that ``xargs``/``find`` would run. ``detail`` says why it cannot be
    read; the clearing route is always the same: run it directly."""

    why = f" ({detail})" if detail else ""
    return (
        "blocked",
        f"`{driver}` executes its arguments and is not modeled by the "
        f"gate{why}; run the git command directly",
    )


def _shell_script_argument(arguments: list[str]) -> str | None:
    """The ``-c`` script of a shell's argv, as :func:`_shell_runner`
    would read it, or ``None``."""

    saw_script_flag = False
    for token in arguments:
        if token.startswith("-") and len(token) > 1:
            saw_script_flag = saw_script_flag or "c" in token
            continue
        return token if saw_script_flag else None
    return None


def _command_names_subcommand(rest: list[str], value_options: frozenset[str]) -> bool:
    """Whether a git/launcher argv names its subcommand literally --
    a bare word after its global options and their values."""

    index = 0
    while index < len(rest):
        token = rest[index]
        if token in value_options:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return True
    return False


def _classify_segment(
    tokens: list[str],
    chdirs: list[tuple[str, str]],
    state: dict[str, str | None],
    env_ops: tuple[tuple[str, ...], ...] = (),
) -> tuple[str, object]:
    """Prove one simple command safe, guarded, or blocked.

    ``chdirs`` and ``state`` persist across segments: ``cd`` steps in
    earlier segments select the directory later git invocations run in.
    ``env_ops`` seeds the environment transformation an enclosing
    wrapper already applies (e.g. ``env -i bash -c ...``); prefix
    assignments and ``env`` wrappers in this segment extend it, and the
    resulting operations travel with any guarded invocation found.

    ``xargs`` sets the driver state in :func:`_classify_words`, in the
    one loop, when it meets it: a guarded verb behind it is refused,
    never gated, because xargs appends stdin to it. ``find`` is not
    read clause by clause -- it stays in :data:`_EXEC_WRAPPERS`, so a
    line that reaches a guarded verb through it is refused (INFRA-473
    recritique of 454e9cde: a clause parser reads only literal text,
    and `! -exec`, `$E`, `{-exec,git}`, `gi{}` and an expanded `;`
    all committed past one).
    """

    ops: list[tuple[str, ...]] = list(env_ops)
    if tokens and tokens[-1] in _REDIRECTS:
        return "blocked", "a redirection is missing its target"
    core = _strip_redirections(tokens)

    index = 0
    while index < len(core) and core[index] in _KEYWORD_PREFIXES:
        index += 1  # `! CMD`, `if CMD`, `then CMD`, `do CMD` (INFRA-501)
    while index < len(core) and _ASSIGNMENT.match(core[index]):
        name, value = core[index].split("=", 1)
        if _context_env_name(name):
            return (
                "blocked",
                f"the {name} environment override changes the git context",
            )
        ops.append(("set", name, value))
        index += 1

    drive: dict[str, Any] = {
        "driver": None,
        "placeholders": frozenset(),
        "appends": False,
    }
    kind, value = _classify_words(core, index, chdirs, state, ops, drive)
    if (
        drive["driver"] is not None
        and kind == "guarded"
        and any(
            invocation.subcommand != OPAQUE_COMMAND
            for invocation in value  # type: ignore[attr-defined]
        )
    ):
        return _driver_refusal(drive["driver"])
    return kind, value


def _classify_words(
    core: list[str],
    index: int,
    chdirs: list[tuple[str, str]],
    state: dict[str, str | None],
    ops: list[tuple[str, ...]],
    drive: dict[str, Any],
) -> tuple[str, object]:
    """The command-position loop of :func:`_classify_segment`.

    Every wrapper -- transparent ones, and ``xargs`` (INFRA-473) -- is
    consumed by this one loop, never by recursion: the critique of
    01606115 (B2) built `xargs xargs … bash` 1000 deep, and the
    recursive xargs branch raised RecursionError, which exits the hook
    1 -- a PreToolUse answer that does NOT block.

    Behind ``xargs`` (``drive["appends"]``) the command runs with stdin
    APPENDED, so what the gate reads is only a prefix of it (critique
    01606115 B1). The prefix must name the program AND, for git or the
    launcher, the subcommand; a wrapper with nothing after it (`xargs
    env`, `xargs time`) or the replacement string itself as the program
    takes its command from stdin, and a ``-c`` script containing the
    replacement string is stdin text run as shell. Each is refused.
    """

    awaiting = False  # a wrapper behind xargs whose command is not yet seen
    while index < len(core):
        program = core[index]
        if _unproven(program):
            return (
                "blocked",
                "the command name contains an unexpanded substitution "
                "or variable",
            )
        base = program.rsplit("/", 1)[-1].lower()
        driver = drive["driver"]
        if driver is not None and program in drive["placeholders"] | {"{}", "%"}:
            return _driver_refusal(
                driver, f"the command word {program} is replaced by its input"
            )
        if base == "xargs":
            index, replacements = _skip_xargs(core, index)
            drive["driver"] = "xargs"
            drive["appends"] = True
            drive["placeholders"] = drive["placeholders"] | replacements
            awaiting = False  # bare `xargs` runs echo
            continue
        if base in _WRAPPER_BASES:
            awaiting = drive["appends"]
        if base == "command":
            outcome = _consume_command_wrapper(core, index)
            if isinstance(outcome, tuple):
                return outcome
            if outcome < 0:
                return _SAFE  # `command -v/-V`: prints, executes nothing
            index = outcome
            continue
        if base == "exec":
            # `exec git commit` IS `git commit`: the shell is replaced
            # by it, in this very directory and environment, so it is
            # classified and gated on the review rather than blocked
            # (critique F1).
            outcome = _consume_exec_wrapper(core, index)
            if isinstance(outcome, tuple):
                return outcome
            index = outcome
            continue
        if base in _UV_RUNNERS:
            outcome = _consume_uv_wrapper(core, index)
            if isinstance(outcome, tuple):
                return outcome
            if outcome < 0:
                return _SAFE  # runs a module or script, not a program
            index = outcome
            continue
        if base == "env":
            # `env -S STRING` (INFRA-464): STRING is word-split and run
            # directly, no shell involved, so it is spliced into `core`
            # in place -- like `watch`/`script`'s `sh -c` text, but
            # reprocessed by this same loop rather than recursed into
            # `_shell_runner` -- and the loop continues at the same
            # `index`, now the split command's own first word.
            wrapped = _wrapped_shell_text(core, index, "env")
            if wrapped is not None:
                end, text = wrapped
                drive["env_splices"] = drive.get("env_splices", 0) + 1
                if drive["env_splices"] > _MAX_NESTING:
                    return (
                        "blocked",
                        "env -S expansions are nested too deep to prove "
                        "safe; run the guarded command directly",
                    )
                core[index:end] = _shell_tokens(text) or []
                continue
            outcome = _consume_env_wrapper(core, index, ops, chdirs)
            if isinstance(outcome, tuple):
                return outcome
            index = outcome
            continue
        if base == "nohup":
            index += 1
            if index < len(core) and core[index].startswith("-"):
                return (
                    "blocked",
                    f"the nohup option {core[index]} is not modeled",
                )
            continue
        if base in {"watch", "script"}:
            wrapped = _wrapped_shell_text(core, index, base)
            if wrapped is not None:
                if driver is not None:
                    return _driver_refusal(
                        driver, f"`{base}` joins its input into shell text"
                    )
                return _shell_runner(
                    ["-c", wrapped[1]],
                    tuple(chdirs),
                    state["problem"],
                    tuple(ops),
                    program=base,
                )
        if base in _TRANSPARENT_WRAPPERS:
            # `timeout N CMD` / `nice [-n N] CMD` -- the wrappers of
            # that family the branches above do not already model with
            # their own environment or query semantics. They run CMD
            # here, in this
            # directory, under this repository's snapshot -- so CMD is
            # what the gate classifies (INFRA-463). They used to sit in
            # `_EXEC_WRAPPERS`, where `timeout 30 git push` was refused
            # with no clearing command and `timeout 10 bash do.sh` was
            # never even classified.
            index = _skip_wrapper(core, index, base)
            while index < len(core) and core[index] == "!":
                # `time [-p] ! git commit` -- bash negates the pipeline
                # AFTER `time` (INFRA-501 correction 6ccf73a8).
                index += 1
            continue
        if program == "export":
            return _classify_export(core[index + 1 :])
        if program == "unset":
            for token in core[index + 1 :]:
                if _context_env_name(token):
                    return (
                        "blocked",
                        f"unsetting {token} desynchronizes the git context "
                        "the gate verifies",
                    )
            return _SAFE
        if program in _CHDIR_BUILTINS:
            arguments = core[index + 1 :]
            behind = state.get("conditional")
            if behind:
                # Critique B1: inside an unclosed construct or body,
                # behind `||` or in a pipeline the `cd` may not run
                # here; fail closed like `cd $DIR`.
                state["problem"] = (
                    f"the working directory cannot be tracked across a "
                    f"`{program}` inside {behind}"
                )
                return _SAFE
            if state.get("after_and"):
                # Behind `&&` only: tracked for the rest of this and-or
                # list, unknown once it ends (correction 6ccf73a8).
                state["pending"] = (
                    f"the working directory cannot be tracked across a "
                    f"`{program}` behind {state['after_and']}"
                )
            if (
                program != "popd"
                and len(arguments) == 1
                and not arguments[0].startswith("-")
                and not _unproven(arguments[0])
            ):
                chdirs.append(("-C", arguments[0]))
            else:
                state["problem"] = (
                    f"the working directory cannot be tracked across "
                    f"`{program}`"
                )
            return _SAFE
        awaiting = False
        if program == "git" or program.endswith("/git"):
            if drive["appends"] and not _command_names_subcommand(
                core[index + 1 :], _VALUE_SELECTORS | {"-c"}
            ):
                return _driver_refusal(
                    "xargs", "the git subcommand would arrive on stdin"
                )
            return _prove_git(
                core[index + 1 :], tuple(chdirs), state["problem"], tuple(ops)
            )
        if base in _LAUNCHERS:
            if drive["appends"] and not _command_names_subcommand(
                core[index + 1 :], _LAUNCHER_VALUE_OPTIONS
            ):
                return _driver_refusal(
                    "xargs", "the subcommand would arrive on stdin"
                )
            return _prove_launcher(
                core[index + 1 :], tuple(chdirs), state["problem"], tuple(ops)
            )
        if base in _SHELLS:
            script = _shell_script_argument(core[index + 1 :])
            if (
                driver is not None
                and script is not None
                and any(mark in script for mark in drive["placeholders"])
            ):
                return _driver_refusal(
                    driver, "its input is substituted into the -c script"
                )
            return _shell_runner(
                core[index + 1 :],
                tuple(chdirs),
                state["problem"],
                tuple(ops),
                program=base,
            )
        if base in _OPAQUE_COMMANDS:
            # Runs text the gate cannot read, in THIS directory: gated
            # on the review, never refused outright.
            return "guarded", (
                GitInvocation(
                    OPAQUE_COMMAND,
                    tuple(chdirs),
                    state["problem"],
                    tuple(ops),
                    via=base,
                ),
            )
        interpreter = _interpreter(program)
        if interpreter is not None and _program_text_reaches_git(
            " ".join(core[index + 1 :]), interpreter
        ):
            # INFRA-501: `python3 -c "os.system('git commit …')"` runs
            # git from program text the gate does not parse. Its WHOLE
            # argument text is read -- no option parser to fool, and a
            # verb passed as an argument (`perl -e 'system(@ARGV)' git
            # commit`) counts -- and it is gated on the review like
            # `bash do.sh`, never refused.
            return "guarded", (
                GitInvocation(
                    OPAQUE_COMMAND,
                    tuple(chdirs),
                    state["problem"],
                    tuple(ops),
                    via=interpreter,
                ),
            )
        if base in _EXEC_WRAPPERS:
            return (
                "blocked",
                f"`{base}` executes its arguments and is not modeled by the "
                "gate; run the git command directly",
            )
        # An ordinary program: its remaining tokens are arguments (data),
        # not an executable path to git.
        return _SAFE
    if awaiting:
        # `xargs env`, `xargs time`, `xargs timeout 10`: the wrapper's
        # command is the first word xargs reads from stdin.
        return _driver_refusal("xargs", "the command it runs arrives on stdin")
    return _SAFE


def _consume_command_wrapper(
    core: list[str], index: int
) -> int | tuple[str, str]:
    """Consume ``command`` and its options; -1 means a safe query form."""

    index += 1
    query = False
    while index < len(core):
        token = core[index]
        if token == "--":
            index += 1
            break
        if (
            token.startswith("-")
            and len(token) > 1
            and all(char in "pvV" for char in token[1:])
        ):
            if "v" in token or "V" in token:
                query = True
            index += 1
            continue
        if token.startswith("-"):
            return "blocked", f"the `command` option {token} is not modeled"
        break
    return -1 if query else index


def _consume_exec_wrapper(core: list[str], index: int) -> int | tuple[str, str]:
    """Consume ``exec`` and its options; the rest is an ordinary command.

    ``exec`` runs no program of its own: it replaces the shell with the
    command that follows, in the same directory and environment, so
    that command is exactly what the gate must classify (critique F1).
    Its three options change argv[0] (``-a NAME``), the environment
    (``-c``) or the login flag (``-l``) -- never which program runs --
    so they are consumed; anything else is unmodeled and blocks.
    """

    index += 1
    while index < len(core):
        token = core[index]
        if token == "--":
            index += 1
            break
        if not token.startswith("-") or len(token) == 1:
            break
        letters = token[1:]
        if not all(char in _EXEC_OPTION_LETTERS for char in letters):
            return "blocked", f"the `exec` option {token} is not modeled"
        index += 1
        if "a" in letters:
            if index >= len(core):
                return "blocked", "exec -a is missing its argument"
            index += 1  # the replacement argv[0] is data, not a command
    return index


def _consume_uv_wrapper(core: list[str], index: int) -> int | tuple[str, str]:
    """Consume ``uv run``/``uvx``; -1 means it runs a module or a script.

    ``uv run CMD`` executes ``CMD`` in a managed environment against
    this very worktree, so the gate classifies ``CMD`` (critique F10).
    Only ``uv run`` executes an arbitrary command; ``uv pip``,
    ``uv sync`` and friends are ordinary programs whose arguments are
    data, and so is ``uv run -m``/``--script``, which runs python.
    """

    runner = core[index].rsplit("/", 1)[-1]
    index += 1
    if runner == "uv":
        while index < len(core) and core[index].startswith("-"):
            outcome = _consume_uv_option(core, index)
            if isinstance(outcome, tuple):
                return outcome
            if outcome < 0:
                return -1
            index = outcome
        if index >= len(core) or core[index] != "run":
            return -1  # not `uv run`: an ordinary program
        index += 1
    while index < len(core):
        token = core[index]
        if token == "--":
            index += 1
            break
        if not token.startswith("-"):
            break
        outcome = _consume_uv_option(core, index)
        if isinstance(outcome, tuple):
            return outcome
        if outcome < 0:
            return -1
        index = outcome
    return index


def _consume_uv_option(core: list[str], index: int) -> int | tuple[str, str]:
    """One ``uv`` option: the index after it, -1 for a module/script."""

    token = core[index]
    if token in _UV_TARGET_OPTIONS:
        return -1
    if token in _UV_VALUE_OPTIONS:
        if index + 1 >= len(core):
            return "blocked", f"the `uv` option {token} is missing its value"
        return index + 2
    if token in _UV_FLAG_OPTIONS or (token.startswith("--") and "=" in token):
        # `--option=value` is one token, so the command word is still
        # the next bare one whatever the option means.
        return index + 1
    return "blocked", f"the `uv` option {token} is not modeled"


def _consume_env_wrapper(
    core: list[str],
    index: int,
    ops: list[tuple[str, ...]],
    chdirs: list[tuple[str, str]],
) -> int | tuple[str, str]:
    """Consume ``env``, recording its transformation into ``ops``.

    Every accepted form is appended to ``ops`` exactly as env applies
    it, so the gate later replays the identical child environment.
    Removal of a context-affecting name is rejected by name — guard
    subprocesses must never retain context the executed command loses
    (nor the reverse); exotic env options stay blocked unmodeled.

    ``-C``/``--chdir`` (INFRA-464) relocates the directory the command
    that follows runs in, exactly like a ``cd`` builtin, so its value is
    appended to ``chdirs`` — a guarded invocation behind it resolves
    against that directory, chained with any selector already in effect,
    instead of being blocked unmodeled (or, worse, resolved against the
    caller's own directory).
    """

    index += 1
    while index < len(core):
        token = core[index]
        if token == "--":
            index += 1
            break
        if token in {"-i", "-", "--ignore-environment"}:
            ops.append(("clear",))
            index += 1
            continue
        if token == "-u" or token.startswith("--unset="):
            if token == "-u":
                if index + 1 >= len(core):
                    return "blocked", "env -u is missing its argument"
                name = core[index + 1]
                index += 2
            else:
                name = token.split("=", 1)[1]
                index += 1
            if _context_env_name(name):
                return (
                    "blocked",
                    f"env-unsetting {name} desynchronizes the git context "
                    "the gate verifies",
                )
            ops.append(("unset", name))
            continue
        if (
            token == "-C"
            or token == "--chdir"
            or token.startswith("--chdir=")
            or (token.startswith("-C") and len(token) > 2)
        ):
            if token.startswith("--chdir="):
                value = token.split("=", 1)[1]
                index += 1
            elif token.startswith("-C") and len(token) > 2:
                # `-CDIR` (glued, no space): :func:`_skip_wrapper` already
                # reads this form via `_short_cluster`; without it here
                # the directory fell through to "the env option is not
                # modeled" and blocked the guarded verb outright instead
                # of gating it on the review (INFRA-502).
                value = token[2:]
                index += 1
            else:
                if index + 1 >= len(core):
                    return "blocked", f"{token} is missing its directory argument"
                value = core[index + 1]
                index += 2
            if _unproven(value):
                return (
                    "blocked",
                    "the env -C directory contains an unexpanded "
                    "substitution or variable",
                )
            chdirs.append(("-C", value))
            continue
        if token.startswith("-"):
            return "blocked", f"the env option {token} is not modeled"
        if _ASSIGNMENT.match(token):
            name, value = token.split("=", 1)
            if _context_env_name(name):
                return (
                    "blocked",
                    f"the {name} environment override changes the git "
                    "context",
                )
            ops.append(("set", name, value))
            index += 1
            continue
        break
    return index


def _classify_export(arguments: list[str]) -> tuple[str, object]:
    for token in arguments:
        name = token.split("=", 1)[0]
        if not _NAME.match(name):
            return "blocked", "the export statement cannot be proven safe"
        if _context_env_name(name):
            return (
                "blocked",
                f"exporting {name} changes the git context for later "
                "commands",
            )
    return _SAFE


def _shell_runner(
    arguments: list[str],
    context: tuple[tuple[str, str], ...],
    problem: str | None,
    env_ops: tuple[tuple[str, ...], ...] = (),
    program: str = "sh",
) -> tuple[str, object]:
    """Prove a ``bash -c``-style invocation by recursing into the script.

    A shell whose commands the gate cannot read -- a script FILE
    (`bash do.sh`), stdin (`bash -s <<EOF`, `bash -s < do.sh`), an
    unmodeled option, or a ``-c`` string whose own command position runs
    a worktree file (`bash -c './do.sh'`) -- is an
    :data:`OPAQUE_COMMAND` running in this very directory, so it is
    gated on the review exactly like `exec git commit` instead of being
    refused on a clean tree where nothing unreviewed exists.

    Reaching here at all is the INFRA-461 fix: a shell in a command
    position turns the permissiveness fast path off
    (:func:`_runs_unread_text`), so the script forms no longer depend on
    a guarded word appearing in the file's NAME.
    """

    def opaque(detail: str) -> tuple[str, object]:
        return "guarded", (
            GitInvocation(
                OPAQUE_COMMAND,
                context,
                problem,
                env_ops,
                via=f"{program} {detail}",
            ),
        )

    script: str | None = None
    saw_script_flag = False
    for token in arguments:
        if token.startswith("-") and len(token) > 1:
            if not all(char in _SHELL_FLAG_LETTERS for char in token[1:]):
                return opaque(f"with the unmodeled option {token}")
            if "c" in token:
                saw_script_flag = True
            continue
        script = token
        break
    if not saw_script_flag or script is None:
        return opaque("without a -c script the gate can read")
    inner = _analyze_shell(script, context, problem, env_ops)
    unread = _worktree_script(script)
    if unread is not None and inner and all(
        invocation.subcommand == OPAQUE_COMMAND for invocation in inner
    ):
        # `bash -c "$(cat do.sh)"`: the script's own command position is
        # now opaque too (INFRA-501); the shell stays the word named.
        return "guarded", tuple(
            replace(invocation, via=f"{program} running {unread}")
            for invocation in inner
        )
    if inner:
        return "guarded", inner
    if unread is not None:
        return opaque(f"running {unread}")
    return _SAFE


def _worktree_script(text: str) -> str | None:
    """How a ``-c`` script runs text the gate cannot read, or ``None``.

    A shell handed a worktree file runs text the gate has not read,
    whichever spelling it arrives in: `bash do.sh` and
    `bash -c './do.sh'` are the same act, so they get the same answer
    (INFRA-461 acceptance). Two things make a command position unread:

    * a RELATIVE path -- `./do.sh`, `scripts/release.sh` name a file
      inside the very worktree under review -- while a bare program name
      (`make`, `pytest`) or an absolute path is an installed program
      whose arguments are data, which is the rule
      :func:`_classify_segment` keeps for every ordinary command and
      which this does not change: only a shell asks this question, so a
      `./do.sh` typed on its own is unaffected;
    * an UNPROVEN command word (critique F1) -- `bash -c "$(cat do.sh)"`,
      ``bash -c "`cat do.sh`"``, `bash -c "$SCRIPT"`. That is the most
      literal spelling of "a shell running text the gate cannot read",
      and excluding it defeated this candidate's own acceptance form.
      The block reason says "a command substitution" rather than the
      internal substitution mark.

    Transparent prefixes are skipped first (critique F2), so `exec `,
    `sudo ` or `time ` in front of the script changes nothing.
    """

    tokens = _shell_tokens(text)
    if tokens is None:
        return None
    for word in _command_words(tokens, past_prefixes=True):
        if _SUBSTITUTION_MARK in word:
            return "a command substitution"
        if _unproven(word):
            return f"the unread script {word}"
        if "/" in word and not word.startswith("/"):
            return f"the unread script {word}"
    return None


def _prove_launcher(
    rest: list[str],
    context: tuple[tuple[str, str], ...],
    problem: str | None,
    env_ops: tuple[tuple[str, ...], ...] = (),
) -> tuple[str, object]:
    """Prove one launcher invocation, under either of its names (packet 2).

    Exactly one of its subcommands commits and pushes the Reviewer's own
    uncommitted worktree, so exactly one is guarded; every other
    subcommand is an ordinary program call whose arguments are data.
    ``rest`` is everything after the launcher word -- exactly the shape
    :func:`command_aliases.legacy_command_of_argv` resolves (its own
    ``command_index`` already skips the launcher's two value-taking
    global options and argparse's ``--`` separator before finding the
    subcommand) -- so this is the same scanner
    ``claude.hermes_subcommand`` uses, not a second hand-rolled walk that
    could drift from it (INFRA-600 critique item 4): both the old
    ``reviewer-fix`` spelling and the new ``review fix``, with or without
    a ``--`` between them, resolve to the same answer here.
    """

    if command_aliases.legacy_command_of_argv(rest) == REVIEWER_FIX_COMMAND:
        return "guarded", (
            GitInvocation(REVIEWER_FIX_COMMAND, tuple(context), problem, env_ops),
        )
    return _SAFE  # any other (or no) subcommand touches no worktree snapshot


def _prove_git(
    rest: list[str],
    context: tuple[tuple[str, str], ...],
    problem: str | None,
    env_ops: tuple[tuple[str, ...], ...] = (),
) -> tuple[str, object]:
    """Prove one git invocation: every global option must be modeled."""

    selectors = list(context)
    subcommand: str | None = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in _VALUE_SELECTORS:
            if index + 1 >= len(rest):
                return _SAFE  # git dies on the missing value; nothing runs
            value = rest[index + 1]
            if _unproven(value):
                return (
                    "blocked",
                    f"the {token} value contains an unexpanded substitution "
                    "or variable",
                )
            selectors.append((token, value))
            index += 2
            continue
        if token.startswith(("--git-dir=", "--work-tree=")):
            option, value = token.split("=", 1)
            if _unproven(value):
                return (
                    "blocked",
                    f"the {option} value contains an unexpanded substitution "
                    "or variable",
                )
            selectors.append((option, value))
            index += 1
            continue
        if token == "-c":
            if index + 1 >= len(rest):
                return _SAFE  # git dies on the missing value; nothing runs
            key = rest[index + 1].split("=", 1)[0].strip().lower()
            if _unproven(key):
                return (
                    "blocked",
                    "the -c configuration key contains an unexpanded "
                    "substitution or variable",
                )
            if _context_config_key(key):
                return "blocked", f"-c {key} changes the git context"
            index += 2
            continue
        if token == "--config-env" or token.startswith("--config-env="):
            return (
                "blocked",
                "--config-env supplies configuration from the environment "
                "that the gate does not model",
            )
        if token == "--namespace" or token.startswith("--namespace="):
            return "blocked", "--namespace changes the git context"
        if token == "--bare":
            return "blocked", "--bare changes the git context"
        if token == "--exec-path" or token.startswith("--exec-path="):
            return "blocked", "--exec-path changes which git programs run"
        if token in _INERT_GIT_OPTIONS:
            index += 1
            continue
        if token.startswith("-"):
            return (
                "blocked",
                f"the git option {token} is not modeled; only proven-safe "
                "forms pass",
            )
        subcommand = token
        break
    if subcommand is None:
        return _SAFE  # bare `git` (or options only) prints usage
    if _unproven(subcommand):
        return (
            "blocked",
            "the git subcommand contains an unexpanded substitution or "
            "variable",
        )
    if subcommand in _GUARDED:
        for token in rest[index + 1 :]:
            if _SUBSTITUTION_MARK in token:
                return (
                    "blocked",
                    "a command substitution in the arguments of a guarded "
                    "git invocation cannot be proven safe",
                )
        return "guarded", (
            GitInvocation(subcommand, tuple(selectors), problem, env_ops),
        )
    if subcommand in _SAFE_GIT_SUBCOMMANDS:
        return _SAFE
    return (
        "blocked",
        f"`git {subcommand}` cannot be proven free of commit or push "
        "(aliases and unknown subcommands are not modeled)",
    )


def _transformed_env(
    ops: tuple[tuple[str, ...], ...],
) -> dict[str, str] | None:
    """The exact child environment ``env`` would hand the command.

    ``None`` when no transformation applies — subprocesses then inherit
    the process environment unchanged, as before. Otherwise the ops are
    replayed in order onto a copy of the inherited environment: a clear
    keeps only later assignments, an unset removes a name, a set
    overlays one — exactly env's own semantics.
    """

    if not ops:
        return None
    env = dict(os.environ)
    for op in ops:
        if op[0] == "clear":
            env = {}
        elif op[0] == "unset":
            env.pop(op[1], None)
        else:
            env[op[1]] = op[2]
    return env


def _inherited_config_problem(env: Mapping[str, str]) -> str | None:
    """Context-changing GIT_CONFIG_* the invocation's environment carries.

    ``env`` is the environment the guarded invocation will actually run
    under (the transformed child environment when the command line
    transforms it). The rest of the ``GIT_*`` family is replayed
    identically into every guard subprocess, so resolution and
    snapshotting already describe the repository the command will
    operate on. Command-line-equivalent configuration entries that
    would change the context are rejected by name instead, matching the
    ``-c`` rules.
    """

    if env.get("GIT_CONFIG_PARAMETERS"):
        return (
            "the inherited GIT_CONFIG_PARAMETERS configuration cannot be "
            "modeled"
        )
    count = env.get("GIT_CONFIG_COUNT")
    if count:
        try:
            entries = int(count)
        except ValueError:
            return "the inherited GIT_CONFIG_COUNT value is not an integer"
        for position in range(entries):
            key = env.get(f"GIT_CONFIG_KEY_{position}", "").strip().lower()
            if _context_config_key(key):
                return (
                    f"the inherited GIT_CONFIG_KEY_{position}={key} "
                    "configuration changes the git context"
                )
    return None


def _git(args: list[str], env: dict[str, str] | None = None) -> bytes:
    # env=None inherits the process environment unchanged; otherwise
    # the guard replays the exact (possibly transformed) environment
    # the guarded command will run under.
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True, check=False, env=env
        )
    except OSError as error:
        raise GuardError(f"git {' '.join(args)} failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise GuardError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def _resolve_target(
    context_args: list[str], env: dict[str, str] | None = None
) -> tuple[Path, Path]:
    """The (top level, absolute git dir) a git context operates on."""

    toplevel = (
        _git([*context_args, "rev-parse", "--show-toplevel"], env=env)
        .decode()
        .strip()
    )
    git_dir = (
        _git([*context_args, "rev-parse", "--absolute-git-dir"], env=env)
        .decode()
        .strip()
    )
    return Path(toplevel), Path(git_dir)


def _invocation_context(base: Path, invocation: GitInvocation) -> list[str]:
    args = ["-C", str(base)]
    for option, value in invocation.context:
        args.extend([option, value])
    return args


def _snapshot(
    toplevel: Path, git_dir: Path, env: dict[str, str] | None = None
) -> tuple[str, bool]:
    """(canonical snapshot hash, whether the candidate matches HEAD).

    Both tree ids come from ``git write-tree`` against temporary index
    files, so the real index is never modified; ``git add -A`` into the
    scratch index writes only loose objects, which git prunes. The
    invocation's environment — inherited, or the modeled child
    environment when the command line transforms it — is replayed
    identically, with only ``GIT_INDEX_FILE`` overridden to the scratch
    index.
    """

    base_env = dict(os.environ) if env is None else env
    ctx = ["-C", str(toplevel), "--git-dir", str(git_dir)]
    head_tree = _git([*ctx, "rev-parse", "HEAD^{tree}"], env=env).decode().strip()
    index_path = Path(
        _git([*ctx, "rev-parse", "--git-path", "index"], env=env)
        .decode()
        .strip()
    )
    if not index_path.is_absolute():
        index_path = toplevel / index_path
    with tempfile.TemporaryDirectory() as scratch:
        worktree_env = dict(base_env)
        worktree_env["GIT_INDEX_FILE"] = str(Path(scratch) / "worktree-index")
        _git([*ctx, "read-tree", "HEAD"], env=worktree_env)
        _git([*ctx, "add", "-A"], env=worktree_env)
        worktree_tree = (
            _git([*ctx, "write-tree"], env=worktree_env).decode().strip()
        )
        index_copy = Path(scratch) / "index-copy"
        if index_path.exists():
            shutil.copy2(index_path, index_copy)
        index_env = dict(base_env)
        index_env["GIT_INDEX_FILE"] = str(index_copy)
        index_tree = _git([*ctx, "write-tree"], env=index_env).decode().strip()
    digest = hashlib.sha256(
        f"worktree-tree {worktree_tree}\nindex-tree {index_tree}\n".encode()
    ).hexdigest()
    return digest, worktree_tree == index_tree == head_tree


def snapshot_hash(repo: Path) -> str:
    """Canonical candidate-snapshot hash of the repository at ``repo``."""

    toplevel, git_dir = _resolve_target(["-C", str(repo)])
    digest, _ = _snapshot(toplevel, git_dir)
    return digest


def marker_path(repo: Path) -> Path:
    """The one review marker file, inside this workspace's git directory."""

    _, git_dir = _resolve_target(["-C", str(repo)])
    return git_dir / MARKER_NAME


def record_review(repo: Path) -> str:
    """Mark the current candidate snapshot Ponytail-reviewed; return its hash.

    Computes the same canonical snapshot the gate compares, for the same
    effective repository. Overwrites the single marker in place — no
    history accumulates.
    """

    toplevel, git_dir = _resolve_target(["-C", str(repo)])
    digest, _ = _snapshot(toplevel, git_dir)
    (git_dir / MARKER_NAME).write_text(digest + "\n", encoding="utf-8")
    return digest


def reviewed_hash(repo: Path) -> str | None:
    """The recorded reviewed-snapshot hash, or None when none is recorded."""

    try:
        return marker_path(repo).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _marker_value(git_dir: Path) -> str | None:
    try:
        text = (git_dir / MARKER_NAME).read_text(encoding="utf-8")
    except OSError:
        return None
    return text.strip() or None


def evaluate_command(command: object, repo: Path) -> GuardDecision:
    """Gate one shell command against the recorded Ponytail review.

    Every guarded invocation in the command is resolved to its effective
    repository and compared against that repository's own marker.
    """

    invocations = guarded_invocations(command)
    if not invocations:
        return GuardDecision(allowed=True, reason="not a guarded git command")
    all_clean = True
    for invocation in invocations:
        if invocation.unresolvable is not None:
            return GuardDecision(
                allowed=False,
                reason=(
                    f"ponytail-review gate: "
                    f"{_verb_label(invocation.subcommand, invocation.via)} "
                    f"is blocked: {invocation.unresolvable}; the reviewed "
                    "target cannot be proven, so the gate fails closed."
                ),
            )
        env = _transformed_env(invocation.env_ops)
        config_problem = _inherited_config_problem(
            os.environ if env is None else env
        )
        if config_problem is not None:
            return GuardDecision(
                allowed=False,
                reason=(
                    f"ponytail-review gate: "
                    f"{_verb_label(invocation.subcommand, invocation.via)} "
                    f"is blocked: {config_problem}; the reviewed target "
                    "cannot be proven, so the gate fails closed."
                ),
            )
        try:
            toplevel, git_dir = _resolve_target(
                _invocation_context(Path(repo), invocation), env
            )
            digest, clean = _snapshot(toplevel, git_dir, env)
        except GuardError as error:
            return GuardDecision(
                allowed=False,
                reason=(
                    "ponytail-review gate: cannot verify the candidate "
                    f"snapshot: {error}"
                ),
            )
        if clean:
            continue
        all_clean = False
        if digest != _marker_value(git_dir):
            return GuardDecision(
                allowed=False,
                reason=_block_reason(invocation.subcommand, invocation.via),
            )
    if all_clean:
        return GuardDecision(
            allowed=True,
            reason="working tree matches HEAD; nothing unreviewed",
        )
    return GuardDecision(
        allowed=True,
        reason="the candidate snapshot has a matching ponytail review",
    )


def _block_reason(subcommand: str, via: str | None = None) -> str:
    opaque = (
        ""
        if subcommand != OPAQUE_COMMAND
        else (
            f" `{via}` runs text this gate cannot read, so it is gated on the "
            "review exactly like a commit; running the guarded git command "
            "directly is the other way through."
        )
    )
    return (
        f"ponytail-review gate: {_verb_label(subcommand, via)} is blocked "
        "because the current candidate snapshot has not received "
        "@ponytail-review. Run @ponytail-review on the current changes, apply "
        "only the safe simplifications it returns (behavioral or "
        "judgment-bearing findings go back as structured corrections), then "
        f"run `{record_command()}` from that repository and retry.{opaque}"
    )


def handle_hook_payload(payload: dict[str, Any]) -> GuardDecision:
    """Decide one PreToolUse payload; anything without a command passes."""

    event = payload.get("hook_event_name")
    if event is not None and event != "PreToolUse":
        return GuardDecision(allowed=True, reason=f"not a PreToolUse event: {event}")
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if command is None:
        return GuardDecision(allowed=True, reason="no command in tool input")
    cwd = None
    if isinstance(tool_input, dict):
        cwd = tool_input.get("workdir") or tool_input.get("cwd")
    cwd = cwd or payload.get("cwd") or os.getcwd()
    return evaluate_command(command, Path(str(cwd)))


def hook_command(python: str | None = None) -> str:
    """The guard hook's shell command line, pinned to this interpreter."""

    interpreter = python if python is not None else sys.executable
    return (
        f"{shlex.quote(interpreter)} -m "
        "hermes_orchestrator.codex_ponytail_guard hook"
    )


#: INFRA-398: the one variable a managed launch exports to say which
#: ROLE the seat it is launching plays -- composed in
#: ``cmux_surfaces._managed_launch_env``, the single place a managed
#: launch environment is built, and exported by hand for an
#: operator-launched Reviewer (see
#: ``docs/operations/reviewer-seat.md``). Named in the existing
#: ``HARNESS_*`` managed-env style.
#:
#: This is the SAME discrimination rule ``cli.MANAGED_HOOKS_ENV`` /
#: ``cli._managed_launch_active`` already settled for this installer:
#: one settings.json serves every launch mode of a profile, so an env
#: check -- never the settings file itself -- is what tells them apart
#: at run time.
LANE_ROLE_ENV = "HARNESS_LANE_ROLE"

#: ``cells.REVIEW_LANE``'s value. Spelled here, in the leaf module the
#: hook actually runs, because ``cells`` imports ``cmux_surfaces``
#: (which reads this) and the reverse import would be a cycle.
#: ``tests/test_ponytail_seat_hook.py`` asserts the two stay equal.
REVIEW_LANE_ROLE = "review"

#: The exact argv suffix the Claude-side binding adds to ``hook``: the
#: run-time lane check, applied in-process, so a payload that reaches
#: this module from a NON-review seat is allowed without reading
#: stdin, importing git, or touching a repository at all. The bare
#: ``hook`` mode (Codex's ``session_guard_config``, which binds the
#: guard per THREAD and therefore already knows it is the review
#: thread) keeps gating unconditionally, exactly as before.
REVIEW_LANE_ONLY_FLAG = "--review-lane-only"


def review_lane_active(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this process's environment says it is a review-lane seat."""

    source = os.environ if environ is None else environ
    return source.get(LANE_ROLE_ENV) == REVIEW_LANE_ROLE


def review_lane_hook_command(gate_command: str | None = None) -> str:
    """The exact PreToolUse command a managed profile installs, wrapping
    ``gate_command`` (default: this interpreter's own ``hook`` mode).

    Two layers, and both are deliberate:

    * a POSIX shell test on :data:`LANE_ROLE_ENV` that ``exit 0``s
      before anything else runs. A Builder issues many Bash tool calls
      and every one of them fires this hook; the non-review path must
      therefore cost one ``/bin/sh`` fork (single-digit milliseconds),
      never a Python interpreter start plus this module's import.
      Writing a shell expression into a hook command is the pattern
      the installer already uses (``_CMUX_HOOK_BIN_EXPR``'s
      ``"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}"``).
    * :data:`REVIEW_LANE_ONLY_FLAG` on the default command, so the SAME
      decision is made again inside the process. The shell test is
      the cost bound for every non-review seat; the in-process check
      is the rule, and a payload that arrives here any other way is
      still allowed unless the environment says review.

    ``gate_command`` exists because the installed binding must NOT
    embed this interpreter's path: the daemon runs from a rotating
    runtime artifact, and ``hooks-install`` binds every hook to the
    stable launcher instead (a managed ``HookInstaller`` passes
    ``<launcher> ... review-gate``, which runs exactly this module).
    """

    if gate_command is None:
        gate_command = f"{hook_command()} {REVIEW_LANE_ONLY_FLAG}"
    return (
        f'[ "${{{LANE_ROLE_ENV}:-}}" = {REVIEW_LANE_ROLE} ] || exit 0; '
        f"exec {gate_command}"
    )


def record_command(python: str | None = None) -> str:
    """The explicit command Sol runs to mark the current candidate reviewed."""

    interpreter = python if python is not None else sys.executable
    return (
        f"{shlex.quote(interpreter)} -m "
        "hermes_orchestrator.codex_ponytail_guard record"
    )


def session_guard_config(python: str | None = None) -> dict[str, Any]:
    """The thread-scoped Codex config override binding the guard.

    Passed as the ``config`` parameter of ``thread/start`` and
    ``thread/resume`` for the managed Sol thread only: a dotted-path
    override (the ``codex -c`` convention the App Server documents for
    session config) registering one PreToolUse command hook from the
    session-scoped ``sessionFlags`` hook source. No matcher is set so
    the hook cannot silently miss a differently named shell tool; the
    guard script itself ignores everything but guarded git commands.
    """

    return {
        "hooks.PreToolUse": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": hook_command(python),
                        "async": False,
                        "timeoutSec": 30,
                        "statusMessage": "Ponytail review gate",
                    }
                ]
            }
        ]
    }


def main(argv: list[str] | None = None, *, stdin: str | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["hook", REVIEW_LANE_ONLY_FLAG] and not review_lane_active():
        # The whole non-review path: allow, before stdin is read and
        # before any repository is touched.
        return 0
    if args in (["hook"], ["hook", REVIEW_LANE_ONLY_FLAG]):
        text = sys.stdin.read() if stdin is None else stdin
        try:
            payload = json.loads(text)
        except ValueError:
            return 0
        if not isinstance(payload, dict):
            return 0
        try:
            decision = handle_hook_payload(payload)
        except Exception as error:
            # A PreToolUse hook that exits with anything but 2 does NOT
            # block: the critique of INFRA-473 at 01606115 (B2) turned a
            # RecursionError into exit 1 and the `git commit` before it
            # ran. Whatever the classifier fails on, the answer is the
            # one that is never an allow.
            print(
                "ponytail-review gate: the gate could not classify this "
                f"command ({type(error).__name__}), so it fails closed; run "
                "the guarded command directly, on its own line.",
                file=sys.stderr,
            )
            return BLOCK_EXIT_CODE
        if decision.allowed:
            return 0
        print(decision.reason, file=sys.stderr)
        return BLOCK_EXIT_CODE
    if args == ["record"]:
        print(record_review(Path.cwd()))
        return 0
    print(
        "usage: codex_ponytail_guard "
        f"{{hook [{REVIEW_LANE_ONLY_FLAG}]|record}}",
        file=sys.stderr,
    )
    return 64


if __name__ == "__main__":
    raise SystemExit(main())
