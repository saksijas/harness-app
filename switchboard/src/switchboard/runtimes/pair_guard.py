"""The Pair author's `git push` and `gh` guards (Pair Task 7, spec §4.3).

`check_command(command, ctx)` reads one Bash command line with Core's own
lexer (`approval_kind.split_commands`) and answers:

- `deny` (with the reason the agent is told) when any part pushes anywhere
  but `origin`'s `refs/heads/sb/<task-id>-*`, force-pushes, deletes, pushes
  tags or mirrors, runs a `gh` command outside the allowlist, or hides git
  or gh where the line cannot be read for sure;
- `allow` when the line runs git push or gh and every such part passes
  (`push=True` when it pushes: the runtime runs the scan before it allows);
- `not_mine` when the line runs neither: the policy decides as usual.

031 Task 5: `publishes` marks every answer about a `git push` (allowed or
denied) and about `gh pr create|ready|merge`: a composed agent's policy
denies those with "agents never publish" whatever the verdict (F10).

The rules are allowlists (push options, git global options, gh commands and
their flags): anything not listed is denied, never guessed. What a line
does NOT show (a script file, an interpreter's own code, a shell alias from
the operator's rc files) is out of reach here; spec §4.4 lists that risk
and the branch protection behind it.

091 Task 3: a native session (`PairContext.native`, set only by
native/floor.py) is read by the same allowlists with its own push and gh
rules: any branch of `origin` but the repo's default, gh's PR writes on any
PR, never a merge. Its pushes are returned (`GuardResult.pushes`) so the
floor reads the current branch and push config, and the scan covers exactly
what the guard read. A script file or an interpreter's own code is out of
reach here too; branch protection on the default branch is the wall behind.
"""

import dataclasses  # 031 Task 5
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from switchboard.runtimes.approval_kind import (
    READ_PROGRAMS,
    SHELLS,
    _lex,
    split_commands,
    unwrap,
)
from switchboard.runtimes.pair_context import PairContext
from switchboard.runtimes.policy import in_scratch  # fix round 1


# 091 Task 3: one native `git push` as the guard read it
@dataclass(frozen=True)
class PushRead:
    """`cwd`: where it runs; `sources`: what it sends (HEAD, @ or a branch);
    `dests`: the branches it updates, `HEAD` for "the current branch";
    `bare`: no refspec (what it sends is the push config's to say)."""

    cwd: Path
    sources: tuple[str, ...]
    dests: tuple[str, ...]
    bare: bool


NATIVE_DEFAULT = "native floor: no push to the default branch ({branch})"
NATIVE_MERGE = "native floor: merging is the operator's"
# 091 final fix N1: the GraphQL mutations a native session may call (an
# allow-list: every other mutation is refused as a merge)
NATIVE_MUTATIONS = frozenset(
    {"resolveReviewThread", "unresolveReviewThread",
     "addPullRequestReviewThreadReply", "addComment", "requestReviews",
     "markPullRequestReadyForReview", "convertPullRequestToDraft",
     "minimizeComment"}
)  # fmt: skip
# 091 final fix N1b: the mutation document is tokenised, never matched by a
# regex: strings and `#` comments dropped, commas are whitespace
_GQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_GQL_NUMBER = re.compile(r"-?[0-9][0-9.eE+-]*")
_GQL_PUNCT = frozenset("{}()[]:=@!$|&")
_GQL_OPEN = {"{": "}", "(": ")", "[": "]"}


class _Unreadable(Exception):
    """A GraphQL document the floor will not guess about."""


def _gql_tokens(doc: str) -> list[str]:
    out: list[str] = []
    i, n = 0, len(doc)
    while i < n:
        ch = doc[i]
        if ch in " \t\r\n,\ufeff":
            i += 1
        elif ch == "#":
            while i < n and doc[i] not in "\r\n":
                i += 1
        elif doc.startswith('"""', i):
            j = i + 3
            while True:
                k = doc.find('"""', j)
                if k < 0:
                    raise _Unreadable("an open block string")
                if doc[k - 1] == "\\":
                    j = k + 3
                    continue
                i = k + 3
                break
        elif ch == '"':
            j = i + 1
            while j < n and doc[j] != '"':
                if doc[j] in "\r\n":
                    raise _Unreadable("a string across lines")
                j += 2 if doc[j] == "\\" else 1
            if j >= n:
                raise _Unreadable("an open string")
            i = j + 1
        elif doc.startswith("...", i):
            out.append("...")
            i += 3
        elif ch in _GQL_PUNCT:
            out.append(ch)
            i += 1
        elif m := _GQL_NAME.match(doc, i):
            out.append(m.group(0))
            i = m.end()
        elif m := _GQL_NUMBER.match(doc, i):
            out.append("0")
            i = m.end()
        else:
            raise _Unreadable(f"an unexpected {ch!r}")
    return out


def _gql_skip(toks: list[str], i: int) -> int:
    """The index after the bracket group opening at `i`."""
    stack: list[str] = []
    while i < len(toks):
        t = toks[i]
        if t in _GQL_OPEN:
            stack.append(_GQL_OPEN[t])
        elif t in ("}", ")", "]"):
            if not stack or stack.pop() != t:
                raise _Unreadable("unbalanced brackets")
            if not stack:
                return i + 1
        i += 1
    raise _Unreadable("unbalanced brackets")


def _gql_name(toks: list[str], i: int) -> bool:
    return i < len(toks) and _GQL_NAME.fullmatch(toks[i]) is not None


def _gql_directives(toks: list[str], i: int) -> int:
    while i < len(toks) and toks[i] == "@":
        if not _gql_name(toks, i + 1):
            raise _Unreadable("a directive without a name")
        i += 2
        if i < len(toks) and toks[i] == "(":
            i = _gql_skip(toks, i)
    return i


def _gql_fields(toks: list[str], i: int) -> tuple[list[str], int]:
    """The top-level fields of the selection set opening at `i` (aliases
    read through), and the index after it."""
    if i >= len(toks) or toks[i] != "{":
        raise _Unreadable("no selection set")
    fields: list[str] = []
    i += 1
    while True:
        if i >= len(toks):
            raise _Unreadable("unbalanced brackets")
        if toks[i] == "}":
            return fields, i + 1
        if not _gql_name(toks, i):
            raise _Unreadable(f"{toks[i]!r} where a field belongs")  # `...` too
        if i + 1 < len(toks) and toks[i + 1] == ":":
            if not _gql_name(toks, i + 2):
                raise _Unreadable("an alias without a field")
            i += 2
        fields.append(toks[i])
        i += 1
        if i < len(toks) and toks[i] == "(":
            i = _gql_skip(toks, i)
        i = _gql_directives(toks, i)
        if i < len(toks) and toks[i] == "{":
            i = _gql_skip(toks, i)


def gql_mutation_fields(doc: str) -> list[str] | None:
    """The top-level fields of every mutation operation in `doc` ([] when it
    has none); None when the document cannot be read for sure."""
    try:
        toks = _gql_tokens(doc)
        out: list[str] = []
        i = 0
        while i < len(toks):
            t = toks[i]
            if t == "{":  # a query's shorthand
                i = _gql_skip(toks, i)
                continue
            if t in ("query", "mutation", "subscription"):
                i += 1
                if _gql_name(toks, i) and toks[i] != "{":
                    i += 1
                if i < len(toks) and toks[i] == "(":
                    i = _gql_skip(toks, i)
                i = _gql_directives(toks, i)
                if t == "mutation":
                    fields, i = _gql_fields(toks, i)
                    if not fields:
                        raise _Unreadable("a mutation with no field")
                    out += fields
                elif i < len(toks) and toks[i] == "{":
                    i = _gql_skip(toks, i)
                else:
                    raise _Unreadable("an operation without a selection set")
                continue
            if t == "fragment":
                if not (_gql_name(toks, i + 1) and toks[i + 2 : i + 3] == ["on"]
                        and _gql_name(toks, i + 3)):  # fmt: skip
                    raise _Unreadable("a fragment without its type")
                i = _gql_directives(toks, i + 4)
                if i >= len(toks) or toks[i] != "{":
                    raise _Unreadable("a fragment without a selection set")
                i = _gql_skip(toks, i)
                continue
            raise _Unreadable(f"{t!r} at the top of the document")
        return out
    except _Unreadable:
        return None


def _mutation_refused(fields: list[tuple[str, str]]) -> bool:
    """The `query` document holds a mutation that calls anything outside
    NATIVE_MUTATIONS, or cannot be read while it mentions `mutation` (a
    refusal, never a guess). Any other field is a variable, not the
    document."""
    for _, value in fields:
        key, eq, doc = value.partition("=")
        if not eq or key != "query":
            continue
        got = gql_mutation_fields(doc)
        if got is None:
            if "mutation" in doc.casefold():
                return True
            continue
        if any(f not in NATIVE_MUTATIONS for f in got):
            return True
    return False


# end 091 final fix N1
# end 091 Task 3


@dataclass(frozen=True)
class GuardResult:
    verdict: Literal["allow", "deny", "not_mine"]
    reason: str
    push: bool = False
    publishes: bool = False  # 031 Task 5: a push, gh pr create|ready|merge
    pushes: tuple[PushRead, ...] = ()  # 091 Task 3: native pushes only


NOT_MINE = GuardResult("not_mine", "")
_MENTIONS = re.compile(r"(?<![\w.-])(?:git|gh|push)(?![\w-])")
_TOKEN = re.compile(r"[^\s'\";|&<>()`=]+")
# Programs that only read or print their arguments: a `git` word there is
# text, not a command (`rg git`, `echo gh`). find/fd run programs (-exec).
_TEXT_PROGRAMS = READ_PROGRAMS - {"find", "fd", "cd", "xargs", "bat"}  # bat --pager
_INTERPRETERS = SHELLS | {
    *("python", "python3", "node", "perl", "ruby", "php", "deno", "bun"),
    *("osascript", "lua", "tclsh", "expect", "script", "awk", "gawk", "sed"),
}
_ENV_PREFIXES = ("GIT_", "GH_", "GITHUB_")
_PATHLIKE = re.compile(r"[\w./-]+")  # a script path: only its tokens count


def _deny(reason: str) -> GuardResult:
    return GuardResult("deny", f"Pair guard: {reason}")


# 031 Task 5
GH_PUBLISH = frozenset({("pr", "create"), ("pr", "ready"), ("pr", "merge")})


def _publishing(result: GuardResult) -> GuardResult:
    return dataclasses.replace(result, publishes=True)


# end 031 Task 5


def _program(word: str) -> str:
    return PurePosixPath(word).name if "/" in word else word


# 091 Task 3
def _native_words(words: list[str], ctx: PairContext) -> list[str]:
    """A native session's `rtk proxy` / `rtk` before a command is a
    transparent prefix (the operator's hook writes commands that way)."""
    if ctx.native is None:
        return words
    if words[:1] == ["rtk"]:
        words = words[2:] if words[1:2] == ["proxy"] else words[1:]
    return words


# end 091 Task 3


def _inside(base: Path | None, raw: str, root: Path) -> bool:
    """`raw` (relative to `base`) resolves, symlinks followed, inside `root`.
    Never raises."""
    if base is None or not raw or raw.startswith("~"):
        return False
    try:
        joined = Path(raw) if Path(raw).is_absolute() else base / raw
        real = Path(os.path.realpath(joined))
        top = Path(os.path.realpath(root))
    except (OSError, ValueError):
        return False
    return real == top or real.is_relative_to(top)


# --- the command line ---------------------------------------------------------


# Fix round 1 (finding 4): Claude's own commit and PR message form, exactly
# `"$(cat <<'D'` NEWLINE body NEWLINE `D` NEWLINE `)"` as one whole
# double-quoted word: a quoted delimiter (the body never expands) and `cat`
# as the only command. It is read as one message word (HOLE), which is then
# accepted only as the value of `git commit -m` or of a gh message option.
HOLE = "__sb_heredoc_message__"
_HEREDOC = re.compile(
    r"\"\$\(cat <<(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\n(.*?)\n\2\n\)\"", re.S
)
_GH_MESSAGE = {
    ("pr", "create"),
    ("pr", "edit"),
    ("pr", "comment"),
    ("issue", "comment"),
}
UNREADABLE = (
    "this command line cannot be read for sure (an expansion, a subshell, a"
    " here-document or a shell given a string) and it names git, gh or push."
    " Run git and gh as plain commands: write the message to a file and use"
    " git commit -F <file> / --body-file <file>"
)
# fix round 4: the characters a message body may not hold (see _inert_body)
_NOT_INERT = frozenset('"`$\\')
UNSAFE_MESSAGE = (
    "a $(cat <<'EOF' ...) message body may not contain \", `, $ or \\ (macOS"
    " bash 3.2 can run such a body as commands); write the message to a file"
    " and use git commit -F <file> / --body-file <file>"
)


def _heredoc_messages(command: str) -> tuple[str, int, bool]:
    """`command` with each message heredoc replaced by HOLE, how many, and
    whether one was refused for a body that is not inert (_inert_body).
    A match is replaced only when the shell would read it the same way:
    a word of its own (whitespace before, a separator or the end after),
    at the top level (the line before it lexes, and HOLE after it is a word,
    not a comment), and no body line equal to the delimiter (where the
    shell would end the here-document early)."""
    count, pos, unsafe = 0, 0, False
    while m := _HEREDOC.search(command, pos):
        prefix, after = command[: m.start()], command[m.end() : m.end() + 1]
        inert = _inert_body(m[3])
        unsafe = unsafe or not inert
        ok = (
            m[2] not in m[3].split("\n")
            and inert  # fix round 4: macOS bash 3.2
            and (not prefix or prefix[-1] in " \t")
            and after in ("", " ", "\t", ";", "&", "|", "\n")
        )
        if ok:
            try:
                tokens = _lex(prefix + HOLE)
                ok = bool(tokens) and tokens[-1][0] == "word"
                ok = ok and tokens[-1][1].text == HOLE and not tokens[-1][1].quoted
            except Exception:
                ok = False
        if not ok:
            pos = m.start() + 1
            continue
        command = prefix + HOLE + command[m.end() :]
        count += 1
        pos = len(prefix) + len(HOLE)
    return command, count, unsafe


def _inert_body(body: str) -> bool:
    """Fix round 4: a message body is accepted only when it holds none of
    `"`, backtick, `$` or backslash; parentheses and apostrophes are fine
    (`fix(x): don't`). macOS /bin/bash 3.2 finds the end of `"$(...)"` by
    scanning, and a `)` it meets after a quoted, escaped or backticked `(`
    ends the substitution early (round 3's balanced-parentheses rule missed
    exactly those). That cannot be prevented, so the rule makes the body
    inert instead: whatever bash 3.2 does with the `$(`, the rest of the
    body is still inside the outer double-quoted word, and inside double
    quotes only those four characters can end the word, expand or run.
    An unbalanced `(` can only leave the substitution unterminated (a syntax
    error) or put a `)` right after the here-document (a syntax error).
    Verified against the real bash 3.2 by tests/e2e/test_pair_guards.py:
    the exact accepted lines never run their body, the refused ones do."""
    return not any(ch in _NOT_INERT for ch in body)


def _git_sub_index(words: list[str]) -> int | None:
    """The index of a `git ...` part's subcommand word."""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return i if i < len(words) else None


# `git commit` options that take the next word as their value (fix round 4:
# the walk is option-aware, so `-F -m HOLE` makes `-m` the file of `-F` and
# HOLE a pathspec, not a message). Short ones may end a bundle (`-am HOLE`).
_COMMIT_VALUED_LONG = frozenset(
    {
        *("--message", "--file", "--reuse-message", "--reedit-message"),
        *("--fixup", "--squash", "--author", "--date", "--template"),
        *("--cleanup", "--trailer", "--pathspec-from-file"),
    }
)
_COMMIT_VALUED_SHORT = frozenset("mFCct")


def _commit_message_holes(rest: list[str]) -> int:
    """How many HOLE words in `git commit <rest>` are the value of `-m` or
    `--message`: every valued option consumes its value, a short bundle's
    trailing valued letter takes the next word (`-am HOLE`) and a letter
    inside the bundle takes the rest of it (`-mx`), and after `--` every
    word is a pathspec."""
    placed, k = 0, 0
    while k < len(rest):
        t = rest[k]
        k += 1
        if t == "--":
            break
        if t.startswith("--"):
            name = t.partition("=")[0]
            if name in _COMMIT_VALUED_LONG and "=" not in t and k < len(rest):
                placed += name == "--message" and rest[k] == HOLE
                k += 1
            continue
        if t.startswith("-") and len(t) > 1:
            for j, letter in enumerate(t[1:], start=1):
                if letter not in _COMMIT_VALUED_SHORT:
                    continue
                if j == len(t) - 1 and k < len(rest):  # the bundle's last letter
                    placed += letter == "m" and rest[k] == HOLE
                    k += 1
                break  # a letter inside the bundle: the rest is its value
    return placed


def _holes_placed(words: list[str]) -> int:
    """How many HOLE words of one part sit where a message goes (fix round
    3: options parsed as pairs, so `--body -b HOLE` makes HOLE the value of
    `-b`'s neighbour, not of a message option): the value of `git commit
    -m/--message`, or of `--body/-b/--title` in a gh message command."""
    if not words:
        return 0
    name = _program(words[0])
    if name == "git":
        sub = _git_sub_index(words)
        if sub is None or words[sub] != "commit":
            return 0
        return _commit_message_holes(words[sub + 1 :])
    if name == "gh":
        args = words[1:]
        while args and args[0] in ("-R", "--repo"):
            args = args[2:]
        if len(args) < 2 or (args[0], args[1]) not in _GH_MESSAGE:
            return 0
        key = (args[0], args[1])
        parsed = _options(args[2:], {**_COMMON, **GH_ALLOWED[key]})
        if isinstance(parsed, str):
            return 0
        _, opts = parsed
        return sum(
            1
            for opt, value in opts
            if value == HOLE and opt in ("--body", "-b", "--title", "-t")
        )
    return 0


def check_command(command: str, ctx: PairContext) -> GuardResult:
    if not isinstance(command, str):
        return NOT_MINE
    command, holes, unsafe = _heredoc_messages(command)
    segments = split_commands(command)
    mentions = bool(_MENTIONS.search(command))
    if segments is None:
        if unsafe and (mentions or holes):  # fix round 4: say what to do
            return _deny(UNSAFE_MESSAGE)
        if mentions or holes:
            return _deny(UNREADABLE)
        return NOT_MINE
    if holes:
        placed = 0
        for seg in segments:
            run = unwrap(seg)
            placed += _holes_placed(
                _native_words(run[0], ctx) if run else []  # 091 Task 3
            )
        if placed != sum(seg.count(HOLE) for seg in segments) or placed != holes:
            return _deny(
                "a $(cat <<'EOF' ...) message may only be the value of git commit"
                " -m or of gh --body/--title; " + UNREADABLE.split(": ", 1)[1]
            )
    words_all = [w for seg in segments for w in seg]
    sets_env = any(
        re.match(r"^(?:GIT_|GH_|GITHUB_)[A-Za-z0-9_]*=", w) for w in words_all
    ) or any(
        seg
        and _program(seg[0]) in ("export", "declare", "typeset", "readonly", "unset")
        and any(w.startswith(_ENV_PREFIXES) for w in seg[1:])
        for seg in segments
    )
    cur: Path | None = ctx.cwd
    result = NOT_MINE
    for seg in segments:
        run = unwrap(seg)
        if run is None:
            return _deny("a wrapper hides the command it runs (env -S)")
        words, _assigns = run
        words = _native_words(words, ctx)  # 091 Task 3
        if not words:
            continue
        name = _program(words[0])
        # 091 Task 3: hub runs git and gh itself
        if name == "hub" and ctx.native is not None:
            return _deny("hub runs git and gh itself; run git and gh as plain commands")
        # end 091 Task 3
        if name in ("cd", "pushd"):
            args = [a for a in words[1:] if not a.startswith("-")]
            cur = (
                Path(os.path.normpath(cur / args[-1]))
                if args and cur is not None and not args[-1].startswith("~")
                else None
            )
            continue
        if name == "popd":
            cur = None
            continue
        if name in ("alias", "function") and mentions:
            return _deny("an alias or function that names git or gh")
        if name in ("git", "gh"):
            prefix = seg[: len(seg) - len(words)]
            if any(_program(t) == "env" for t in prefix) and any(
                t.startswith("--chdir")
                or (t.startswith("-") and not t.startswith("--") and "C" in t[1:])
                for t in prefix
            ):
                return _deny("env -C/--chdir before git or gh is denied")
            if sets_env:
                return _deny(
                    "a GIT_*, GH_* or GITHUB_* variable is set on this line;"
                    " git and gh run with the run's own environment"
                )
            got = (
                _check_git(words[1:], ctx, cur)
                if name == "git"
                else check_gh(words[1:], ctx)
            )
            if got.verdict == "deny":
                return got
            if got.verdict == "allow":
                # 031 Task 5: the mark survives the chain's merge
                result = GuardResult(
                    "allow", got.reason, push=result.push or got.push,
                    publishes=result.publishes or got.publishes,
                    pushes=result.pushes + got.pushes,  # 091 Task 3
                )  # fmt: skip
                # end 031 Task 5
            continue
        if name in _INTERPRETERS and (
            any(
                _names_git([a]) if _PATHLIKE.fullmatch(a) else _MENTIONS.search(a)
                for a in words[1:]
            )
            or (len(words) == 1 and mentions)
        ):
            return _deny(
                f"{name} is given code or input that names git, gh or push; run"
                " git push and gh as plain commands"
            )
        if name not in _TEXT_PROGRAMS and _names_git(words[1:]):
            return _deny(
                f"git or gh run through {name}; run git push and gh as plain commands"
            )
    return result


def _names_git(args: list[str]) -> bool:
    for arg in args:
        for tok in _TOKEN.findall(arg):
            if _program(tok) in ("git", "gh"):
                return True
    return False


# --- git ------------------------------------------------------------------------

# git's global options allowed before any subcommand (the pin keeps GIT_DIR
# and GIT_WORK_TREE on the run's repo; these change nothing else).
_GIT_PLAIN = frozenset(
    {
        "--no-pager",
        "-P",
        "--no-optional-locks",
        "--literal-pathspecs",
        "--no-replace-objects",
        "--version",
        "--help",
    }
)
_GIT_PATH_OPTIONS = ("-C", "--git-dir", "--work-tree")
# `-c` keys allowed on commands other than push: none of these runs a
# program or reroutes a remote.
_SAFE_CONFIG = re.compile(
    r"^(?:user\.(?:name|email)|commit\.gpgsign|tag\.gpgsign|color\.[\w.-]+"
    r"|core\.quotepath|init\.defaultbranch|advice\.[\w.-]+|log\.[\w.-]+"
    r"|diff\.(?:renames|algorithm|context|noprefix|mnemonicprefix)"
    r"|status\.[\w.-]+|merge\.conflictstyle|rerere\.enabled|pull\.rebase"
    r"|column\.ui|format\.pretty)=",
    re.IGNORECASE,
)
# Every git subcommand a Pair author may run; an unknown word may be an
# alias (`git p` for `push --force`) and is denied.
GIT_SUBCOMMANDS = frozenset(
    {
        *("status", "diff", "log", "show", "blame", "ls-files", "ls-tree"),
        *("rev-parse", "describe", "shortlog", "merge-base", "cat-file"),
        *("rev-list", "name-rev", "for-each-ref", "show-ref", "reflog"),
        *("whatchanged", "count-objects", "grep", "branch", "tag", "stash"),
        *("worktree", "config", "add", "commit", "checkout", "switch"),
        *("restore", "reset", "rm", "mv", "merge", "rebase", "cherry-pick"),
        *("revert", "apply", "am", "clean", "notes", "fetch", "pull", "push"),
        *("remote", "ls-remote", "format-patch", "range-diff", "check-ignore"),
        *("check-attr", "hash-object", "var", "version", "help", "fsck"),
        *("symbolic-ref", "update-index", "write-tree", "diff-tree"),
        *("diff-files", "diff-index", "mktree", "verify-commit", "archive"),
        *("bisect", "submodule", "init", "gc", "prune", "show-branch"),
    }
)
# Subcommands whose arguments can run a command (`rebase -x`, `bisect run`,
# `submodule foreach`): denied when they name git or gh.
_RUNS_COMMANDS = frozenset(
    {"rebase", "bisect", "submodule", "filter-branch", "difftool", "mergetool"}
)


def _check_git(args: list[str], ctx: PairContext, cur: Path | None) -> GuardResult:
    """One `git ...` part (args after `git`): only push is the guard's, but
    the global options and the subcommand are checked for every git call,
    since `-c alias.x=push` or an alias makes any word a push."""
    i, configs = 0, []  # (option, value) of -c / --config-env
    path_opts = False  # fix round 1: -C / --git-dir / --work-tree given
    while i < len(args) and args[i].startswith("-"):
        t = args[i]
        name, eq, value = t.partition("=")
        if t in _GIT_PLAIN:
            i += 1
            continue
        if name in _GIT_PATH_OPTIONS or (t.startswith("-C") and len(t) > 2):
            if t.startswith("-C") and len(t) > 2:
                value = t[2:]
            elif not eq:
                if i + 1 >= len(args):
                    return _deny(f"git {t} without a value")
                value = args[i + 1]
                i += 1
            i += 1
            path_opts = True
            if not _inside(cur, value, ctx.cwd):
                return _deny(f"git {name} {value!r} is outside the task's worktree")
            continue
        if t in ("-c", "--config-env"):
            if i + 1 >= len(args):
                return _deny(f"git {t} without a value")
            configs.append((t, args[i + 1]))
            i += 2
            continue
        if name == "--config-env" or t.startswith("-c"):
            configs.append(
                ("--config-env", value) if name == "--config-env" else ("-c", t[2:])
            )
            i += 1
            continue
        return _deny(f"git option {t} is not allowed for Pair agents")
    if i >= len(args):
        return NOT_MINE
    sub, rest = args[i], args[i + 1 :]
    # Fix round 1 (finding 2): Core's own scan base is never the agent's.
    if any("refs/switchboard" in a for a in args):
        return _deny(
            "refs/switchboard/ belongs to Switchboard; Pair agents never name it"
        )
    if sub == "push":
        # Fix round 1 (finding 3): a push runs in the task's worktree only.
        if path_opts:  # 031 Task 5: every answer about a push publishes
            return _publishing(
                _deny("git -C / --git-dir / --work-tree before push is denied")
            )
        # fix round 3: exactly the worktree root, where git finds the
        # worktree's own .git first (a subdirectory can hold a bare repo)
        if cur is None or os.path.realpath(cur) != os.path.realpath(ctx.cwd):
            return _publishing(  # 031 Task 5
                _deny(
                    "git push runs only at the root of the task's worktree (a cd"
                    " before it leaves the root, or leads where the guard cannot"
                    " follow)"
                )
            )
        if configs:
            return _publishing(  # 031 Task 5
                _deny(
                    "git -c / --config-env before push is denied: it can reroute"
                    " the remote or run a program"
                )
            )
        # 091 Task 3
        if ctx.native is not None:
            return _publishing(_check_native_push(rest, ctx, cur))
        # end 091 Task 3
        return check_git_push(rest, ctx)
    for opt, c in configs:
        if opt == "--config-env" or not _SAFE_CONFIG.match(c):
            return _deny(
                f"git {opt} {c.split('=', 1)[0]} is not allowed for Pair agents"
            )
    if sub not in GIT_SUBCOMMANDS:
        return _deny(
            f"git {sub!r} is not a git command Pair agents may run (an alias"
            " could push)"
        )
    # Fix round 1 (findings 1, 3): no other repository, remote config, tag
    # named like a task branch, or fetched ref the agent names itself.
    if sub in ("init", "clone"):
        return _deny(
            f"git {sub} is denied for Pair agents: work in the task's worktree"
        )
    pos = [a for a in rest if not a.startswith("-")]
    if sub == "submodule" and pos[:1] == ["add"]:
        return _deny("git submodule add is denied for Pair agents")
    if sub == "config":
        reads = any(a.startswith("--get") or a in ("--list", "-l") for a in rest)
        writes = any(
            a.startswith(("--add", "--unset", "--replace-all", "--rename", "--remove"))
            or a in ("--edit", "-e")
            for a in rest
        )
        if not (pos[:1] in (["get"], ["list"]) or (reads and not writes)) and (
            ctx.native is None  # 091 Task 3: a bare push reads the config
        ):
            return _deny("git config may only be read by Pair agents (--get, --list)")
    if sub == "tag" and any(a.startswith(("sb/", "refs/")) for a in rest):
        return _deny(
            "git tag: a tag named sb/... or refs/... is denied (git push would"
            " take it for the branch of that name)"
        )
    if sub in ("fetch", "pull") and any(":" in a for a in pos[1:]):
        return _deny(f"git {sub} with a destination ref is denied for Pair agents")
    if sub in _RUNS_COMMANDS and _names_git(rest):
        return _deny(f"git {sub} would run git or gh itself")
    if (
        sub == "remote"
        and rest
        and rest[0] not in ("-v", "--verbose", "show", "get-url")
    ):
        return _deny("git remote may only be read by Pair agents")
    return NOT_MINE


# push options a Pair author may give (anything else is denied).
_PUSH_LONG = frozenset(
    {
        *("--set-upstream", "--quiet", "--verbose", "--progress", "--no-progress"),
        *("--dry-run", "--porcelain", "--atomic", "--no-atomic", "--no-verify"),
        *("--verify", "--thin", "--no-thin", "--ipv4", "--ipv6"),
        *("--no-recurse-submodules", "--recurse-submodules=no"),
        *("--recurse-submodules=check", "--no-follow-tags", "--no-signed"),
    }
)
_PUSH_SHORT = frozenset("uqvn46")
_FORBIDDEN = {
    "-f": "force push",
    "--force": "force push",
    "--force-with-lease": "force push",
    "--force-if-includes": "force push",
    "--mirror": "--mirror",
    "--all": "--all (every branch)",
    "--branches": "--branches",
    "--tags": "--tags",
    "--follow-tags": "pushing tags",
    "--delete": "deleting a branch",
    "-d": "deleting a branch",
    "--prune": "--prune (deletes remote branches)",
    "--repo": "--repo (another remote)",
    "--receive-pack": "--receive-pack (runs a program)",
    "--exec": "--exec (runs a program)",
}
_SAFE_REF = re.compile(r"^[A-Za-z0-9._/-]+$")


# 031 Task 5: every answer of the push guard publishes (allow or deny)
def check_git_push(args: list[str], ctx: PairContext) -> GuardResult:
    """`_check_git_push`'s answer, marked `publishes`."""
    return _publishing(_check_git_push(args, ctx))


# end 031 Task 5


def _check_git_push(args: list[str], ctx: PairContext) -> GuardResult:
    """`git push` (args after `push`): remote `origin` only, every
    destination `refs/heads/sb/<task-id>-*`, no force, delete, tags, mirror
    or option outside the allowlist."""
    positionals: list[str] = []
    end = False
    for t in args:
        if end or not t.startswith("-") or t == "-":
            positionals.append(t)
            continue
        if t == "--":
            end = True
            continue
        name = t.split("=", 1)[0]
        if name in _FORBIDDEN or t in _FORBIDDEN:
            return _deny(
                f"git push: {_FORBIDDEN.get(name, _FORBIDDEN.get(t))} is denied"
            )
        if t.startswith("--"):
            if t not in _PUSH_LONG:
                return _deny(f"git push option {name} is not allowed")
            continue
        bad = [c for c in t[1:] if c not in _PUSH_SHORT]
        if bad:
            what = (
                "force push"
                if "f" in bad
                else ("deleting a branch" if "d" in bad else f"option -{bad[0]}")
            )
            return _deny(f"git push: {what} is denied")
    if not positionals:
        return _deny(
            "git push needs the remote `origin` and a refspec, e.g."
            f" `git push origin HEAD:refs/heads/sb/{ctx.task_id}-<slug>`"
        )
    remote, refspecs = positionals[0], positionals[1:]
    if remote != "origin":
        return _deny(f"git push may only push to the remote `origin`, not {remote!r}")
    if not refspecs:
        return _deny(
            "git push needs a refspec: "
            f"`git push origin HEAD:refs/heads/sb/{ctx.task_id}-<slug>`"
        )
    own = f"sb/{ctx.task_id}-"
    for spec in refspecs:
        if spec.startswith("+"):
            return _deny("git push: a + refspec is a force push and is denied")
        src, colon, dst = spec.partition(":")
        if colon and not src:
            return _deny("git push: an empty source (:branch) deletes a branch")
        if "*" in spec or "@{" in spec or ".." in spec:
            return _deny(f"git push: refspec {spec!r} is not allowed")
        if not colon:
            if src in ("HEAD", "@"):
                return _deny(
                    "git push: name the destination for HEAD, e.g."
                    f" HEAD:refs/heads/{own}<slug>"
                )
            dst = src
        if not _SAFE_REF.fullmatch(dst) or dst.endswith((".lock", "/")):
            return _deny(f"git push: destination {dst!r} is not a branch name")
        full = dst if dst.startswith("refs/") else f"refs/heads/{dst}"
        if not full.startswith(f"refs/heads/{own}") or full == f"refs/heads/{own}":
            return _deny(
                f"git push may only update the task's own branches"
                f" refs/heads/{own}*, not {full!r}"
            )
        if not _src_ok(src, own):
            return _deny(
                f"git push: source {src!r} must be HEAD or one of the task's"
                f" own branches ({own}*): only those are scanned before a push"
            )
    return GuardResult("allow", "git push to the task's own branch", push=True)


def _src_ok(src: str, own: str) -> bool:
    if src in ("HEAD", "@"):
        return True
    name = src.removeprefix("refs/heads/")
    return name.startswith(own) and _SAFE_REF.fullmatch(name) is not None


# 091 Task 3
def _branch_ok(name: str) -> bool:
    """A plain branch name (no `refs/`, `heads/` or other ref git would
    resolve by its own rules)."""
    return (
        _SAFE_REF.fullmatch(name) is not None
        and not name.startswith(("refs/", "heads/", "-", "/"))
        and not name.endswith((".lock", "/"))
        and ".." not in name
        and "//" not in name
    )


def _check_native_push(
    args: list[str], ctx: PairContext, cur: Path | None
) -> GuardResult:
    """A native session's `git push` (args after `push`): the Pair option
    allowlist, remote `origin` only, any number of refspecs whose source is
    HEAD, @ or a branch and whose destination is a branch other than the
    default (`refs/heads/` stripped). No refspec: a bare push, which the
    floor allows only off the default branch and with no push config."""
    assert ctx.native is not None
    default = ctx.native.default_branch
    positionals: list[str] = []
    end = False
    for t in args:
        if end or not t.startswith("-") or t == "-":
            positionals.append(t)
            continue
        if t == "--":
            end = True
            continue
        name = t.split("=", 1)[0]
        if name in _FORBIDDEN or t in _FORBIDDEN:
            return _deny(
                f"git push: {_FORBIDDEN.get(name, _FORBIDDEN.get(t))} is denied"
            )
        if t.startswith("--"):
            if t not in _PUSH_LONG:
                return _deny(f"git push option {name} is not allowed")
            continue
        bad = [c for c in t[1:] if c not in _PUSH_SHORT]
        if bad:
            what = (
                "force push"
                if "f" in bad
                else ("deleting a branch" if "d" in bad else f"option -{bad[0]}")
            )
            return _deny(f"git push: {what} is denied")
    where = cur if cur is not None else ctx.cwd
    if positionals and positionals[0] != "origin":
        return _deny(
            f"git push may only push to the remote `origin`, not {positionals[0]!r}"
        )
    refspecs = positionals[1:]
    if not refspecs:
        return GuardResult(
            "allow", "git push", push=True,
            pushes=(PushRead(where, ("HEAD",), ("HEAD",), True),),
        )  # fmt: skip
    sources: list[str] = []
    dests: list[str] = []
    for spec in refspecs:
        if spec.startswith("+"):
            return _deny("git push: a + refspec is a force push and is denied")
        src, colon, dst = spec.partition(":")
        if colon and not src:
            return _deny("git push: an empty source (:branch) deletes a branch")
        if "*" in spec or "@{" in spec or ":" in dst:
            return _deny(f"git push: refspec {spec!r} is not allowed")
        if src not in ("HEAD", "@") and not _branch_ok(src.removeprefix("refs/heads/")):
            return _deny(
                f"git push: source {src!r} must be HEAD or a branch name: only"
                " those are scanned before a push"
            )
        if not colon:
            dst = "HEAD" if src in ("HEAD", "@") else src
        if dst != "HEAD":
            dst = dst.removeprefix("refs/heads/")
            if not _branch_ok(dst):
                return _deny(
                    f"git push: destination {dst!r} is not a branch name; name the"
                    " branch, e.g. git push origin HEAD:<branch>"
                )
            if dst == default:
                return GuardResult("deny", NATIVE_DEFAULT.format(branch=default))
        sources.append(src.removeprefix("refs/heads/"))
        dests.append(dst)
    return GuardResult(
        "allow", "git push", push=True,
        pushes=(PushRead(where, tuple(sources), tuple(dests), False),),
    )  # fmt: skip


# end 091 Task 3


# --- gh -------------------------------------------------------------------------

# Allowed `gh <group> <sub>`, each with the options it may take (valued
# options take the next word or `=value`; boolean ones take nothing).
_V, _B = "valued", "bool"
_COMMON = {"-R": _V, "--repo": _V, "--help": _B, "-h": _B}
_JSON = {"--json": _V, "-q": _V, "--jq": _V, "-t": _V, "--template": _V}
_BODY = {"-b": _V, "--body": _V, "-F": _V, "--body-file": _V}
_PR_CREATE = {
    **_BODY,
    "-t": _V,
    "--title": _V,
    "-B": _V,
    "--base": _V,
    "-H": _V,
    "--head": _V,
    "-a": _V,
    "--assignee": _V,
    "-l": _V,
    "--label": _V,
    "-m": _V,
    "--milestone": _V,
    "-r": _V,
    "--reviewer": _V,
    "-p": _V,
    "--project": _V,
    "-T": _V,
    "--template": _V,
    "-d": _B,
    "--draft": _B,
    "-f": _B,
    "--fill": _B,
    "--fill-first": _B,
    "--fill-verbose": _B,
    "--no-maintainer-edit": _B,
    "--dry-run": _B,
}
_PR_EDIT = {
    **_BODY,
    "-t": _V,
    "--title": _V,
    "-B": _V,
    "--base": _V,
    "--add-assignee": _V,
    "--remove-assignee": _V,
    "--add-label": _V,
    "--remove-label": _V,
    "--add-reviewer": _V,
    "--remove-reviewer": _V,
    "--add-project": _V,
    "--remove-project": _V,
    "-m": _V,
    "--milestone": _V,
    "--remove-milestone": _B,
}
_LIST = {
    **_JSON,
    "-L": _V,
    "--limit": _V,
    "-s": _V,
    "--state": _V,
    "-l": _V,
    "--label": _V,
    "-A": _V,
    "--author": _V,
    "-a": _V,
    "--assignee": _V,
    "-S": _V,
    "--search": _V,
    "-B": _V,
    "--base": _V,
    "-H": _V,
    "--head": _V,
    "-d": _B,
    "--draft": _B,
    "-b": _V,
    "--branch": _V,
    "-w": _V,
    "--workflow": _V,
    "-u": _V,
    "--user": _V,
    "-e": _V,
    "--event": _V,
    "-c": _V,
    "--commit": _V,
    "--app": _V,
    "--created": _V,
    "-m": _V,
    "--milestone": _V,
    "--mention": _V,
}
GH_ALLOWED: dict[tuple[str, str], dict[str, str]] = {
    ("pr", "create"): _PR_CREATE,
    ("pr", "edit"): _PR_EDIT,
    ("pr", "ready"): {"--undo": _B},
    ("pr", "view"): {**_JSON, "-c": _B, "--comments": _B},
    ("pr", "checks"): {
        **_JSON,
        "--watch": _B,
        "-i": _V,
        "--interval": _V,
        "--fail-fast": _B,
        "--required": _B,
    },
    ("pr", "comment"): {**_BODY, "--edit-last": _B, "--create-if-none": _B},
    ("pr", "diff"): {"--patch": _B, "--name-only": _B, "--color": _V},
    ("pr", "list"): _LIST,
    ("issue", "view"): {**_JSON, "-c": _B, "--comments": _B},
    ("issue", "list"): _LIST,
    ("issue", "comment"): {**_BODY, "--edit-last": _B, "--create-if-none": _B},
    ("run", "view"): {
        **_JSON,
        "--log": _B,
        "--log-failed": _B,
        "-j": _V,
        "--job": _V,
        "-v": _B,
        "--verbose": _B,
        "--exit-status": _B,
        "-a": _V,
        "--attempt": _V,
    },
    ("run", "list"): _LIST,
    ("repo", "view"): {**_JSON, "-b": _V, "--branch": _V},
}
_OWN_BRANCH = {("pr", "create"), ("pr", "edit"), ("pr", "ready")}
# 091 Task 3: what a native session may run besides GH_ALLOWED, and which
# of its gh commands write (an allowed write is a publish the floor records)
NATIVE_GH_ALLOWED: dict[tuple[str, str], dict[str, str]] = {
    ("pr", "review"): {
        **_BODY,
        "-a": _B,
        "--approve": _B,
        "-r": _B,
        "--request-changes": _B,
        "-c": _B,
        "--comment": _B,
    },
    ("pr", "edit"): {
        **_PR_EDIT,
        "--reviewer": _V,
        "--draft": _B,
        "--head": _V,
        "--label": _V,
        "--assignee": _V,
    },
}
NATIVE_GH_WRITES = frozenset(
    {("pr", "create"), ("pr", "edit"), ("pr", "ready"), ("pr", "comment"),
     ("pr", "review"), ("issue", "comment")}
)  # fmt: skip
# end 091 Task 3
_API_VALUED = frozenset(
    {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header"}
    | {"--input", "-q", "--jq", "-t", "--template", "--hostname", "-p"}
    | {"--preview", "--cache"}
)
_API_BOOL = frozenset(
    {"-i", "--include", "--paginate", "--silent", "--slurp", "--verbose"}
)
_API_FIELDS = frozenset({"-f", "--raw-field", "-F", "--field"})


def _slug_ok(value: str, ctx: PairContext) -> bool:
    """The task's repo: its slug, or gh's own `{owner}/{repo}` (filled from
    the checkout's origin, which is that repo)."""
    if ctx.native is not None:  # 091 Task 3: the floor is about verbs, not repos
        return True
    return value == "{owner}/{repo}" or value.casefold() == ctx.repo_slug.casefold()


def _options(
    args: list[str], allowed: dict[str, str]
) -> tuple[list[str], list[tuple[str, str | None]]] | str:
    """(positionals, [(option, value)]) or a deny reason."""
    pos: list[str] = []
    opts: list[tuple[str, str | None]] = []
    i, end = 0, False
    while i < len(args):
        t = args[i]
        i += 1
        if end or not t.startswith("-") or t == "-":
            pos.append(t)
            continue
        if t == "--":
            end = True
            continue
        name, eq, value = t.partition("=")
        if not t.startswith("--") and len(t) > 2 and allowed.get(t[:2]) == _V:
            name, value, eq = t[:2], t[2:], "="  # `-Ro/r`
        kind = allowed.get(name)
        if kind is None:
            return f"option {name}"
        if kind == _B:
            if eq:
                return f"option {t}"
            opts.append((name, None))
            continue
        if not eq:
            if i >= len(args):
                return f"option {name} without a value"
            value = args[i]
            i += 1
        opts.append((name, value))
    return pos, opts


# 031 Task 5: `gh pr create|ready|merge` publishes (allowed or denied)
def check_gh(args: list[str], ctx: PairContext) -> GuardResult:
    """`_check_gh`'s answer, marked `publishes` for GH_PUBLISH."""
    got = _check_gh(args, ctx)
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-R", "--repo") else 1
    return _publishing(got) if tuple(args[i : i + 2]) in GH_PUBLISH else got


# end 031 Task 5


def _check_gh(args: list[str], ctx: PairContext) -> GuardResult:
    """`gh ...` (args after `gh`): the allowlist of spec §4.3."""
    # Fix round 1 (minor): `gh -R <slug> pr view` is gh's own order too.
    while args and (
        args[0] in ("-R", "--repo") or args[0].startswith(("-R", "--repo="))
    ):
        if args[0] in ("-R", "--repo"):
            value, args = (args[1] if len(args) > 1 else ""), args[2:]
        else:
            value = args[0].split("=", 1)[1] if "=" in args[0] else args[0][2:]
            args = args[1:]
        if not _slug_ok(value, ctx):
            return _deny(f"gh -R/--repo must be {ctx.repo_slug}, not {value!r}")
    if len(args) < 1 or args[0].startswith("-"):
        return _deny("gh: name the command first (gh pr view, gh api ...)")
    if args[0] == "api":
        return _check_api(args[1:], ctx)
    # 091 Task 3
    if ctx.native is not None:
        return _check_native_gh(args, ctx)
    # end 091 Task 3
    if len(args) < 2 or (args[0], args[1]) not in GH_ALLOWED:
        what = " ".join(args[:2])
        return _deny(f"`gh {what}` is not a gh command Pair agents may run")
    key = (args[0], args[1])
    parsed = _options(args[2:], {**_COMMON, **GH_ALLOWED[key]})
    if isinstance(parsed, str):
        return _deny(f"gh {' '.join(key)}: {parsed} is not allowed")
    pos, opts = parsed
    for name, value in opts:
        if name in ("-R", "--repo") and not _slug_ok(value or "", ctx):
            return _deny(f"gh -R/--repo must be {ctx.repo_slug}, not {value!r}")
        if name in ("-F", "--body-file") and (
            value == "-"
            or not (
                _inside(ctx.cwd, value or "", ctx.cwd)
                or in_scratch(value, ctx.scratch, write=False)
            )
        ):
            return _deny(
                "gh --body-file must be a file inside the task's worktree or"
                " the run's scratch dir"
            )
    # fix round 3: a comment's target is a number, or a URL of this repo
    if key in (("pr", "comment"), ("issue", "comment")):
        for p in pos:
            m = re.fullmatch(
                r"https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/\d+/?", p
            )
            if not (p.lstrip("#").isdigit() or (m and _slug_ok(m[1], ctx))):
                return _deny(
                    f"gh {' '.join(key)}: the target must be a number or a URL"
                    f" of {ctx.repo_slug}, not {p!r}"
                )
    own = f"sb/{ctx.task_id}-"
    if key in _OWN_BRANCH:
        for name, value in opts:
            if name in ("-H", "--head") and not (value or "").startswith(own):
                return _deny(
                    f"gh {' '.join(key)}: --head must be the task's own branch {own}*"
                )
        if key == ("pr", "create") and pos:
            return _deny("gh pr create takes no arguments")
        for p in pos:
            if not _own_pr(p, ctx, own):
                return _deny(
                    f"gh {' '.join(key)} may only change the task's own pull request"
                    f" (#{ctx.pr_number}), not {p!r}"
                )
    return GuardResult("allow", f"gh {' '.join(key)}")


# 091 Task 3
def _check_native_gh(args: list[str], ctx: PairContext) -> GuardResult:
    """A native session's `gh <group> <sub>`: GH_ALLOWED and
    NATIVE_GH_ALLOWED, on any PR, any head and any body file; `gh pr merge`
    is the operator's. A write is marked `publishes`."""
    key = (args[0], args[1]) if len(args) >= 2 else (args[0], "")
    if key == ("pr", "merge"):
        return GuardResult("deny", NATIVE_MERGE)
    allowed = NATIVE_GH_ALLOWED.get(key) or GH_ALLOWED.get(key)
    if allowed is None:
        what = " ".join(key).strip()
        return _deny(f"`gh {what}` is not a gh command this session may run")
    parsed = _options(args[2:], {**_COMMON, **allowed})
    if isinstance(parsed, str):
        return _deny(f"gh {' '.join(key)}: {parsed} is not allowed")
    pos, _opts = parsed
    if key == ("pr", "create") and pos:
        return _deny("gh pr create takes no arguments")
    if key in (("pr", "comment"), ("issue", "comment")):
        for p in pos:
            m = re.fullmatch(
                r"https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/\d+/?", p
            )
            if not (p.lstrip("#").isdigit() or m):
                return _deny(
                    f"gh {' '.join(key)}: the target must be a number or a URL,"
                    f" not {p!r}"
                )
    got = GuardResult("allow", f"gh {' '.join(key)}")
    return _publishing(got) if key in NATIVE_GH_WRITES else got


# end 091 Task 3


def _own_pr(ref: str, ctx: PairContext, own: str) -> bool:
    if ref.lstrip("#").isdigit():
        return ctx.pr_number is not None and int(ref.lstrip("#")) == ctx.pr_number
    m = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)/?", ref)
    if m:
        return _slug_ok(m[1], ctx) and ctx.pr_number == int(m[2])
    return ref.startswith(own) and _SAFE_REF.fullmatch(ref) is not None


def _check_api(args: list[str], ctx: PairContext) -> GuardResult:
    allowed = dict.fromkeys(_API_VALUED, _V) | dict.fromkeys(_API_BOOL, _B)
    parsed = _options(args, allowed)
    if isinstance(parsed, str):
        return _deny(f"gh api: {parsed} is not allowed")
    pos, opts = parsed
    if len(pos) != 1:
        return _deny("gh api takes exactly one endpoint")
    endpoint = pos[0].lstrip("/")
    method = None
    fields = []
    for name, value in opts:
        if name in ("-X", "--method"):
            method = (value or "").upper()
        elif name == "--hostname":
            return _deny("gh api --hostname is not allowed")
        elif name == "--input":
            return _deny("gh api --input is not allowed")
        elif name in ("-H", "--header") and "method" in (value or "").lower():
            return _deny("gh api: a method-override header is not allowed")
        elif name in _API_FIELDS:
            fields.append((name, value or ""))
    # 091 Task 3: a native session never merges, through REST or GraphQL
    path = endpoint.split("?", 1)[0].rstrip("/")
    if ctx.native is not None:
        if path.endswith(("/merge", "/merges")):
            return GuardResult("deny", NATIVE_MERGE)
        if path == "graphql":
            # 091 final fix I5, N1: a mutation is allowed (a recorded write)
            # only when it calls nothing outside NATIVE_MUTATIONS
            if _mutation_refused(fields):
                return GuardResult("deny", NATIVE_MERGE)
            if any(v.partition("=")[2].startswith("@") for _, v in fields):
                return _deny("gh api graphql: a query from a file cannot be read")
            if method not in (None, "POST"):
                return _deny("gh api graphql: only a query")
            if any("mutation" in v.casefold() for _, v in fields):
                return _publishing(GuardResult("allow", "gh api graphql mutation"))
            # end 091 final fix I5
            return GuardResult("allow", "gh api graphql query")
    # end 091 Task 3
    if endpoint.split("?", 1)[0] == "graphql":
        return _deny("gh api graphql is not allowed (it can write)")
    if method is None:
        method = "POST" if fields else "GET"  # gh's own default
    if method == "GET" and not fields:
        return GuardResult("allow", "gh api GET")
    m = re.fullmatch(r"repos/([^/?#]+/[^/?#]+)/issues/\d+/comments", endpoint)
    if method == "POST" and m and _slug_ok(m[1], ctx):
        if ctx.native is not None:  # 091 Task 3: a write the floor records
            return _body_only(fields, ctx) or _publishing(
                GuardResult("allow", "gh api comment")
            )
        return _body_only(fields, ctx) or GuardResult("allow", "gh api comment")
    # 055 Task 4: a reply in a review thread of the task's own PR, body only
    m = re.fullmatch(
        r"repos/([^/?#]+/[^/?#]+)/pulls/(\d+)/comments/\d+/replies", endpoint
    )
    if method == "POST" and m and _slug_ok(m[1], ctx):
        if ctx.native is not None:  # 091 Task 3: a reply on any PR, recorded
            return _body_only(fields, ctx) or _publishing(
                GuardResult("allow", "gh api reply")
            )
        if ctx.pr_number is None or int(m[2]) != ctx.pr_number:
            return _deny(
                "gh api replies: only in a thread of the task's own pull request"
                f" (#{ctx.pr_number})" if ctx.pr_number else
                "gh api replies: the task has no pull request yet"
            )  # fmt: skip
        return _body_only(fields, ctx) or GuardResult("allow", "gh api reply")
    # end 055 Task 4
    return _deny(
        "gh api may only GET, or POST a comment to"
        f" repos/{ctx.repo_slug}/issues/<n>/comments"
    )


def _body_only(fields: list[tuple[str, str]], ctx: PairContext) -> GuardResult | None:
    """A deny unless the only field is `body` (a @file one inside the worktree)."""
    for name, value in fields:
        key, _, val = value.partition("=")
        if key != "body":
            return _deny(f"gh api comment: only the body field, not {key!r}")
        if (
            name in ("-F", "--field")
            and val.startswith("@")
            and (val == "@-" or not _inside(ctx.cwd, val[1:], ctx.cwd))
        ):
            return _deny("gh api: a @file field must be inside the task's worktree")
    return None


# agents gh: the helpers runtimes/gh_guard shares, under public names (the
# same objects: the Pair verdicts do not change).
heredoc_messages = _heredoc_messages
holes_placed = _holes_placed
parse_options = _options
names_git = _names_git
program = _program
inside = _inside
COMMON_OPTIONS = _COMMON
BODY_OPTIONS = _BODY
API_VALUED = _API_VALUED
API_BOOL = _API_BOOL
API_FIELDS = _API_FIELDS
INTERPRETERS = _INTERPRETERS
TEXT_PROGRAMS = _TEXT_PROGRAMS
VALUED, BOOL = _V, _B
# end agents gh
