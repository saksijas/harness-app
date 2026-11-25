import dataclasses  # Pair Task 7 fix round 1
import os
import re
import shlex
import stat
import string
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from switchboard.gateway.registry import is_line as is_sb_tool_line  # 012
from switchboard.runtimes import connectors as connector_rules  # Connectors T5
from switchboard.runtimes.pair_context import PairContext  # Pair Task 1
from switchboard.runtimes.tool_profiles import WEB_TOOLS  # M4S Task 5

# M4 Task 13a: spelled out here (runtimes/worker_tools.TOOL_ID, checked by
# tests/test_routine.py) so the policy never imports the Claude SDK.
WORKER_TOOL_ID = "mcp__switchboard_worker__ask_orchestrator"
# end M4 Task 13a
# P2c Task 2: runtimes/worker_tools.HELPER_TOOL_ID, spelled out the same way.
HELPER_TOOL_ID = "mcp__switchboard_worker__request_agent"
# end P2c Task 2
# Pair Task 6: runtimes/worker_tools.PAIR_TOOL_IDS, spelled out the same way
# (checked by tests/e2e/test_pair_tools.py).
PAIR_TOOL_IDS = frozenset(
    f"mcp__switchboard_worker__{t}"
    for t in ("send_to_peer", "verdict", "done", "linear_read", "linear_comment")
)
# end Pair Task 6
# 091 Task 4: runtimes/worker_tools.PARK_TOOL_ID, spelled out the same way
# (checked by tests/e2e/test_native_park.py).
PARK_TOOL_ID = "mcp__switchboard_worker__park"
# end 091 Task 4
READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite"}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
PATTERN_TOOLS = {"Glob", "Grep"}
PROTECTED_DIRS = {".claude", ".git", ".codex", ".agents"}  # compared casefolded (APFS)
PATTERN_KEYS = ("pattern", "glob")
SHELL_META = set(";&|`$<>\n\\")


def is_path_inside(cwd: Path, raw: str) -> bool:
    """True if raw stays in the worktree and avoids .claude/ and .git."""
    if raw.startswith("~"):  # the CLI tools expand ~ to the home directory
        return False
    root = cwd.resolve()
    joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
    target = joined.resolve()
    if not target.is_relative_to(root):
        return False
    # Check both the resolved path and the lexical one, so a symlink named
    # something else cannot hide a protected directory (and vice versa).
    lexical = Path(os.path.normpath(joined))
    for candidate, base in ((target, root), (lexical, cwd)):
        if candidate.is_relative_to(base) and (
            PROTECTED_DIRS & {x.casefold() for x in candidate.relative_to(base).parts}
        ):
            return False
    return True


def is_pattern_ok(value: Any) -> bool:
    """Glob/Grep patterns are not normalised: anything path-like that could leave
    the worktree or touch a protected dir is rejected outright."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    if value.startswith("~") or Path(value).is_absolute() or ".." in value:
        return False
    return not PROTECTED_DIRS & {part.casefold() for part in value.split("/")}


# Pair Task 7 (noise fix 4)
def _trusted_root(root: Path) -> Path | None:
    """`root` resolved, or None when a symlink on its way was not made by
    the system (owned by uid 0: macOS /tmp, /var) or the root itself is a
    symlink: a run could plant one to point its scratch dir anywhere."""
    try:
        if root.is_symlink() or not root.is_absolute():
            return None
        probe = Path(root.anchor)
        for part in root.parts[1:]:
            probe = probe / part
            st = os.lstat(probe) if os.path.lexists(probe) else None
            if st is not None and stat.S_ISLNK(st.st_mode) and st.st_uid != 0:
                return None
        return root.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def in_scratch(raw: Any, scratch: tuple[Path, ...], *, write: bool) -> bool:
    """True for an absolute path strictly inside one of the run's scratch
    dirs (core/workspace_env.scratch_dirs) once symlinks are resolved, and
    not in a protected dir under it. An existing file must be a plain file
    with one link (a directory too, for a read): a hard link planted there
    could share the inode of a file anywhere. Never raises."""
    if not scratch or not isinstance(raw, str) or not raw or raw.startswith("~"):
        return False
    try:
        joined = Path(raw)
        if not joined.is_absolute():
            return False
        target = joined.resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    for root in scratch:
        top = _trusted_root(root)
        if top is None or target == top or not target.is_relative_to(top):
            continue
        if PROTECTED_DIRS & {x.casefold() for x in target.relative_to(top).parts}:
            continue
        ok = True
        for path in (joined, target):
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                ok = False
                break
            plain = stat.S_ISREG(st.st_mode) and st.st_nlink == 1
            if not (plain or (not write and stat.S_ISDIR(st.st_mode))):
                ok = False
                break
        if ok:
            return True
    return False


# end Pair Task 7


def is_auto_allowed(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    commands: tuple[str, ...],
    *,
    scratch: tuple[Path, ...] = (),  # Pair Task 1; Pair Task 7: in_scratch
) -> bool:
    if tool_name in READ_TOOLS | EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
        if tool_name in EDIT_TOOLS and not paths:
            return False  # fail closed: nothing to contain
        if any(
            k in tool_input and not isinstance(tool_input[k], str) for k in PATH_KEYS
        ):
            return False  # fail closed on malformed path values
        if tool_name in PATTERN_TOOLS and not all(
            is_pattern_ok(tool_input.get(k)) for k in PATTERN_KEYS
        ):
            return False
        try:
            # Pair Task 7 (noise fix 4): or inside one of the run's scratch dirs
            write = tool_name in EDIT_TOOLS
            return all(
                is_path_inside(cwd, p) or in_scratch(p, scratch, write=write)
                for p in paths
            )
            # end Pair Task 7
        except (OSError, ValueError):  # e.g. a NUL byte: ask the operator
            return False
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if "~" in command or any(ch in SHELL_META for ch in command):
            return False
        return any(command == c or command.startswith(c + " ") for c in commands)
    return False


# --- role capabilities (M3b) ----------------------------------------------
#
# `build` is exactly the M2 policy above. `read_only` (plan/review roles) may
# write only under <worktree>/.switchboard/ (the artifacts dir, which also
# holds the run's private tmp); every other edit is denied (not asked: it is
# not the operator's to grant from a phone), and Bash is auto-allowed only for
# a short list of commands that cannot write. Anything else is asked.

ARTIFACTS_DIR = ".switchboard"
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


@dataclass(frozen=True)
class _Options:
    """The options one read-only command may take; any other token starting
    with `-` (an unknown option, a bundle with one unknown letter, an
    abbreviated long option) makes the command not auto-allowed."""

    flags: str = ""  # single letters without a value, bundlable (`-la`)
    long: frozenset[str] = frozenset()  # exact long options without a value
    numeric: frozenset[str] = frozenset()  # `-n 5`, `-n5`, `--lines=5`
    words: frozenset[str] = frozenset()  # a plain word value: `-t py`
    dash_number: bool = False  # `-5` (head, tail, git log)


def _opts(
    flags: str = "",
    *names: str,
    numeric: frozenset[str] = frozenset(),
    words: frozenset[str] = frozenset(),
    dash_number: bool = False,
) -> _Options:
    return _Options(flags, frozenset(names), numeric, words, dash_number)


_N = frozenset
_DIFF_LONG = (
    *("--stat", "--shortstat", "--numstat", "--name-only", "--name-status"),
    *("--no-color", "--no-ext-diff", "--no-textconv", "--summary"),
)
# Per command (M3b review C1/M1/M2): an ALLOWED list, never a banned one. Not
# here on purpose: `git grep` (`-O` runs a pager, `rg` covers it), `rg --pre`,
# `--hostname-bin`, `-z` (run programs), `rg -L` / `grep -R` (follow symlinks
# out of the worktree), `--ignore-file` / `-f` (read files by path), `file -C`
# (writes a compiled magic file), `tail -f`, `--output`, `--ext-diff`,
# `--textconv`, `--no-index`.
_ALLOWED_OPTIONS: dict[str, _Options] = {
    "git status": _opts("sb", "--short", "--branch", "--long", "--porcelain"),
    "git diff": _opts(
        "w",
        *_DIFF_LONG,
        *("--cached", "--staged", "--ignore-all-space"),
        numeric=_N({"-U", "--unified"}),
    ),
    "git log": _opts(
        "p",
        *_DIFF_LONG,
        *("--oneline", "--graph", "--decorate", "--all", "--patch"),
        *("--no-merges", "--first-parent", "--reverse", "--follow"),
        numeric=_N({"-n", "--max-count", "--skip"}),
        dash_number=True,
    ),
    "git show": _opts("s", *_DIFF_LONG, "--oneline", "--no-patch"),
    "git blame": _opts("ws", numeric=_N({"-L"})),
    "git ls-files": _opts(
        "cdmostz",
        *("--cached", "--deleted", "--modified", "--others", "--stage"),
        "--exclude-standard",
    ),
    "git rev-parse": _opts(
        "",
        *("--show-toplevel", "--abbrev-ref", "--short", "--verify", "--git-dir"),
        *("--is-inside-work-tree", "--show-prefix", "--show-cdup"),
        "--symbolic-full-name",
    ),
    "git merge-base": _opts("", "--is-ancestor", "--all"),
    "ls": _opts("1aAdFGhilpRrSt"),
    "pwd": _opts("LP"),
    "cat": _opts("AbeEnstTuv"),
    "head": _opts(numeric=_N({"-n", "-c", "--lines", "--bytes"}), dash_number=True),
    "tail": _opts(numeric=_N({"-n", "-c", "--lines", "--bytes"}), dash_number=True),
    "wc": _opts("cLlmw", "--lines", "--words", "--bytes", "--chars"),
    "rg": _opts(
        "cFHilNnosSvwx",
        *("--line-number", "--no-line-number", "--ignore-case", "--smart-case"),
        *("--case-sensitive", "--word-regexp", "--files-with-matches"),
        *("--files-without-match", "--count", "--invert-match"),
        *("--fixed-strings", "--no-heading", "--heading", "--with-filename"),
        *("--no-filename", "--only-matching", "--files", "--column"),
        numeric=_N(
            {"-A", "-B", "-C", "-m", "--after-context", "--before-context"}
            | {"--context", "--max-count", "--max-depth"}
        ),
        words=_N({"-t", "-T", "--type", "--type-not"}),
    ),
    # No `-r`/`-R`/`--recursive` (M3b re-review A3): recursion walks hidden
    # dirs (.git, .claude, ...); `rg`, which skips them, is the recursive one.
    "grep": _opts(
        "cEFHhIilnoqsvwx",
        *("--line-number", "--ignore-case", "--count", "--files-with-matches"),
        *("--invert-match", "--word-regexp", "--fixed-strings"),
        *("--extended-regexp", "--only-matching"),
        numeric=_N(
            {"-A", "-B", "-C", "-m", "--after-context", "--before-context"}
            | {"--context", "--max-count"}
        ),
    ),
    "file": _opts("bhi", "--brief", "--mime", "--mime-type"),
    "stat": _opts(),
}
READONLY_BASH = tuple(_ALLOWED_OPTIONS)
_NUMBER = re.compile(r"^[0-9]+(,\+?[0-9]+)?$")  # `5`, `10,20` / `10,+5` (blame -L)
_WORD = re.compile(r"^[A-Za-z0-9_+][A-Za-z0-9_+-]*$")
# Options that write a file or run a program (`rg --pre`, `git grep -O`,
# `file -C` compiles a magic file next to its input). Kept as a second line
# behind _ALLOWED_OPTIONS, which already lists none of them.
_BAD_OPTIONS = ("--output", "--pre", "--exec", "-O", "--open-files-in-pager")
_BAD_OPTIONS_FOR = {"file": ("-C", "--compile")}
_GLOB = set("*?[{")  # unquoted, these can expand to `..` (`cat .*/x`)
# Outside quotes, only these (zsh: `=(cmd)`, `(e:'cmd':)` qualifiers, `#`, `^`
# globbing all need a character not listed). Inside quotes anything printable
# but what can still expand or end up in a subshell/qualifier.
_PLAIN = set(string.ascii_letters + string.digits + "._/:@%+,=- ")
_UNSAFE_QUOTED = set("$`()!\\")
DENY_WEB = "web tools are off for Switchboard workers (M4S)"  # M4S Task 5
DENY_SCOUT = "Scout may only search the web and open pages (P5a)"  # P5a final
# 032 Task 3: a Research Scout study run (RunSpec.study)
DENY_STUDY = "a study may only read its own sandbox or open pages (032)"
# P2c Task 3 fix round 1 (ruling R5)
DENY_HELPER_EDIT = "this is a helper agent: it writes no files; answer in your message"
DENY_HELPER_BASH = (
    "this is a helper agent: only read-only commands run; this one may write"
)
DENY_HELPER_TOOL = (
    "this is a helper agent: it may only read; this tool is not available to it"
)
# end P2c Task 3
DENY_EDIT = (
    "this is a read-only role: it may only write files under "
    f"{ARTIFACTS_DIR}/ in the worktree"
)


# Pair Task 7
DENY_PAIR_OUTSIDE = (
    "outside the worktree and the run's scratch dir: denied for Pair agents"
)
DENY_PAIR_ASK = "Pair agents never ask the operator: send_to_peer, or verdict(escalate)"
DENY_PAIR_UNSANDBOXED = (
    "this command would run outside the Bash sandbox: denied for Pair agents"
)
PAIR_PUSH = "pair:push"  # Decision.reason of an allowed push: scan it first
# end Pair Task 7
# 031 Task 6 (F11)
DENY_COMPOSE_ASK = (
    "agents never ask the operator: ask the orchestrator through send_to_peer"
)
DENY_COMPOSE_TOOL = (
    "{tool} is not in this agent's capability; report through send_to_peer"
)
# end 031 Task 6
# 031 Task 5: a composed task's agent never publishes (B-R5, F10)
AGENTS_NEVER_PUBLISH = (
    "agents never publish: report to the orchestrator; it calls push_branch"
)
# end 031 Task 5
# agents push: Decision.reason of a composed build agent's own-branch push:
# the runtime hands it to Core (RuntimeCallbacks.agent_push), never runs it
AGENT_PUSH = "agent:push"
# end agents push
# 012: Decision.reason of an `sb-tool` line of a run with RunSpec.sb_tool:
# the runtime hands it to Core (RuntimeCallbacks.sb_tool), never runs it
SB_TOOL = "gateway:sb_tool"
# end 012
# fullaccess: the reason of every allow a full-access build run gets
FULL_ACCESS = "full_access"
# end fullaccess
# skip permissions: the reason of every allow a skip-permissions run gets
SKIP_PERMISSIONS = "skip_permissions"
PARK_NOT_SERVED = "park is served to a native task's session only"  # 091 Task 4
# 042 Task 3: the code graph's fence (addendum A6)
GRAPH_PREFIX = "mcp__code_graph__"
GRAPH_READ = "code_graph: the run's own worktree"
DENY_GRAPH_TOOL = (
    "code_graph: only the graph tools run here (query_graph, get_node, "
    "get_neighbors, get_community, god_nodes, graph_stats, shortest_path)"
)
DENY_GRAPH_PATH = 'code_graph: pass project_path "{path}" (this checkout) on every call'
# end 042 Task 3
# end skip permissions
# 088 crew lane fix: a crew loop's own push or gh write (allowed, recorded)
CREW_LANE_WRITE = "crew lane: the loop publishes itself (recorded)"
# 091 Task 3: a native session's own publish within the thin floor
NATIVE_LANE_WRITE = "native lane: the session publishes itself (recorded)"
# end 091 Task 3
# agents gh: every non-Pair run's publish is Core's (core/agent_gh.py); the
# gh guard's answers (runtimes/gh_guard) and the token-read deny
CORE_PUBLISHES = (
    "Core publishes: it pushes this task's branch and opens or merges its PR, "
    "with its secret scan and fast-forward rules. Commit your work and finish; "
    "do not push, force-push, create or merge PRs yourself. (A line that only "
    "looks like one is refused too: run git without GIT_*/GH_* variables, -c "
    "options or a shell string.)"
)
GH_SECRET = (
    "The GitHub login is Core's: use gh commands; never read its config or token."
)
GH_READ = "gh:read"  # Decision.reason of an allowed whole-line gh read
GH_WRITE = "gh:write"  # of an allowed gh write: Core confirms it first
# end agents gh


@dataclass(frozen=True)
class Decision:
    kind: Literal["allow", "ask", "deny"]
    reason: str = ""


def is_path_in_artifacts(cwd: Path, raw: Any) -> bool:
    """True only for a path strictly inside <cwd>/.switchboard, after resolving
    symlinks, when .switchboard itself is not a symlink, and not inside a
    protected dir under it. Never raises."""
    if not isinstance(raw, str) or not raw or raw.startswith("~"):
        return False
    try:
        root = cwd.resolve()
        artifacts = root / ARTIFACTS_DIR
        # Absent is fine (the Write tool creates it); a symlink or a file is not.
        if artifacts.is_symlink() or (artifacts.exists() and not artifacts.is_dir()):
            return False
        joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
        target = joined.resolve()  # follows .switchboard/up -> ..
    except (OSError, ValueError, RuntimeError):
        return False
    if target == artifacts or not target.is_relative_to(artifacts):
        return False
    parts = target.relative_to(artifacts).parts
    if PROTECTED_DIRS & {x.casefold() for x in parts}:
        return False
    # An existing target must be a plain file with one link: writing through a
    # hard link planted by a build run (`.switchboard/plan.md` sharing the
    # inode of `src/x.py`) would change source; a symlink, dir or FIFO is
    # never an artifact either. Both the path as given and the resolved one.
    for path in (joined, target):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return False
    return True


def _has_unquoted_glob(command: str) -> bool:
    quote = ""
    for ch in command:  # backslashes never get here (SHELL_META)
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch in _GLOB:
            return True
    return False


def _is_plain_shell(command: str) -> bool:
    """No character any shell (zsh included) could expand or run: see _PLAIN."""
    quote = ""
    for ch in command:
        if quote:
            if ch == quote:
                quote = ""
            elif ch in _UNSAFE_QUOTED or not (ch.isascii() and ch.isprintable()):
                return False
        elif ch in "'\"":
            quote = ch
        elif ch not in _PLAIN:
            return False
    return not quote


def _value_ok(name: str, value: str, opts: _Options) -> bool:
    if name in opts.numeric:
        return _NUMBER.fullmatch(value) is not None
    return _WORD.fullmatch(value) is not None


def _positionals(args: list[str], opts: _Options) -> list[str] | None:
    """The non-option arguments, or None if any option is not allowed."""
    out: list[str] = []
    valued = opts.numeric | opts.words
    i, end = 0, False
    while i < len(args):
        token = args[i]
        i += 1
        if end or token == "-" or not token.startswith("-"):
            out.append(token)
        elif token == "--":
            end = True
        elif token.startswith("--"):
            name, eq, value = token.partition("=")
            if not eq and name in opts.long:
                continue
            if name not in valued:
                return None
            if not eq:
                if i >= len(args):
                    return None
                value, i = args[i], i + 1
            if not _value_ok(name, value, opts):
                return None
        elif opts.dash_number and token[1:].isdigit():
            continue
        else:
            body = token[1:]
            for j, letter in enumerate(body):
                if letter in opts.flags:
                    continue
                name = "-" + letter
                if name not in valued:
                    return None
                value = body[j + 1 :]
                if not value:
                    if i >= len(args):
                        return None
                    value, i = args[i], i + 1
                if not _value_ok(name, value, opts):
                    return None
                break
    return out


def _readonly_bash(command: str, cwd: Path, *, allow_git: bool = True) -> bool:
    if "~" in command or any(ch in SHELL_META for ch in command):
        return False
    if _has_unquoted_glob(command) or not _is_plain_shell(command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens or any(t.startswith("=") for t in tokens):
        return False  # zsh `=cmd` expands to a path, `=(cmd)` runs cmd
    if tokens[0] == "git" and not allow_git:
        return False
    name = " ".join(tokens[:2]) if tokens[0] == "git" else tokens[0]
    if name not in READONLY_BASH:
        return False
    args = tokens[1 if tokens[0] != "git" else 2 :]
    bad = _BAD_OPTIONS + _BAD_OPTIONS_FOR.get(tokens[0], ())
    for token in args:
        # An option may carry a path (`--file=/etc/x`, `-f/etc/x`): no paths
        # in options at all, so none can leave the worktree.
        if (
            token.startswith("-")
            and token != "--"
            and (token.startswith(bad) or "/" in token or ".." in token)
        ):
            return False
    positionals = _positionals(args, _ALLOWED_OPTIONS[name])
    if positionals is None:
        return False
    for token in positionals:
        try:
            if not is_path_inside(cwd, token):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return True


# M4R final fix S-A
ASK_SKILL_CHANGED = (
    "the build worktree's skills, agents or commands differ from the"
    " delivery's base, and a skill can register hooks that run outside these"
    " checks"
)


def _skills_changed(cwd: Path) -> bool:
    """hook_guard.dirs_differ, compared live with the base the guard read
    for this worktree; per worktree, not per skill, because the CLI resolves
    a Skill name by a command's name, its frontmatter name or an alias, so
    any changed file can answer to an unchanged skill's name. A cwd the
    guard never read (plan and review checkouts) keeps the old rule."""
    from switchboard.core import hook_guard  # core imports runtimes

    return hook_guard.dirs_differ(cwd) is True


# end M4R final fix S-A


# yolo mode
# Permission grants (core/grants.py; `repos.yaml` `yolo: true` is the
# config-level grant (repo, *, *)). A grant turns exactly one answer around:
# an `ask` whose request kind it covers becomes an allow, with no question.
# Never a deny (web tools, a read-only role's edit) and never these asks,
# which no grant covers (`request_kind` is None): a Skill call (the changed-
# skill hook-guard check), AskUserQuestion, Switchboard's worker tool, an edit
# outside the worktree or into a protected dir, a read outside the worktree,
# and a Bash command that would run outside the Claude Bash sandbox (an
# excluded command, `dangerouslyDisableSandbox`, any command while the
# sandbox is off, and, read-only with unpinned git, any git command). Codex
# never consults this (an approval there runs outside its sandbox), nor does
# the orchestrator (orchestrator/policy.py).
REQUEST_KINDS = ("bash", "edit_in_worktree", "read", "other_tool", "bash_read")
GRANT_ALLOWED = "grant:"  # Decision.reason prefix of a grant's allow
BASH_TOOLS = frozenset({"Bash", "BashOutput", "KillShell"})
NEVER_GRANTED = frozenset(
    {"Skill", "AskUserQuestion", WORKER_TOOL_ID, HELPER_TOOL_ID, *WEB_TOOLS}  # P2c T2
)
ASK_UNSANDBOXED = (
    "no permission grant covers this command: it would run outside the Claude"
    " Bash sandbox (sandbox off, an excluded command, or an escape flag)"
)
_WORDS = re.compile(r"[A-Za-z0-9_.+-]+")
_QUOTES = re.compile(r"[\\'\"]")
Granted = Callable[[str], "str | None"]  # request kind -> grant id or None


def excluded_programs(patterns: Any) -> frozenset[str]:
    """The program names of `sandbox.excluded_commands` entries (`docker`,
    `docker:*`, `/usr/bin/docker compose` -> docker), as doctor reads them."""
    out: set[str] = set()
    for pattern in patterns or ():
        words = str(pattern).split()
        if words:
            name = Path(words[0].removesuffix(":*").rstrip("*")).name
            if name:
                out.add(name)
    return frozenset(out)


def _bash_in_sandbox(
    tool_input: dict[str, Any], unsandboxed: frozenset[str] | None, allow_git: bool
) -> bool:
    command = tool_input.get("command")
    if unsandboxed is None or not isinstance(command, str) or not command.strip():
        return False
    if tool_input.get("dangerouslyDisableSandbox"):
        return False
    # Every word of the command, quotes and escapes dropped, paths split:
    # `d"ocker"`, `/usr/bin/docker` and `x && docker` all name docker.
    words = set(_WORDS.findall(_QUOTES.sub("", command).replace("/", " ")))
    if words & unsandboxed:
        return False
    return allow_git or "git" not in words


def _in_worktree(cwd: Path, raw: Any) -> bool:
    """Inside the worktree after resolving symlinks; protected dirs allowed
    (reads only). Never raises."""
    if not isinstance(raw, str) or raw.startswith("~"):
        return False
    try:
        joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
        return joined.resolve().is_relative_to(cwd.resolve())
    except (OSError, ValueError, RuntimeError):
        return False


def request_kind(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    *,
    unsandboxed: frozenset[str] | None,
    allow_git: bool = True,
) -> str | None:
    """The grant kind of one asked call, or None when no grant may cover it."""
    if tool_name in NEVER_GRANTED or not isinstance(tool_input, dict):
        return None
    # Connectors Task 5: a connector write is the operator's, every time.
    if connector_rules.is_connector_tool(tool_name):
        return None
    # end Connectors Task 5
    if tool_name in BASH_TOOLS:
        if tool_name != "Bash":
            return "bash"  # its own background shell's output / stop
        ok = _bash_in_sandbox(tool_input, unsandboxed, allow_git)
        return "bash" if ok else None
    if tool_name in EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
        try:
            ok = bool(paths) and all(
                isinstance(p, str) and is_path_inside(cwd, p) for p in paths
            )
        except (OSError, ValueError, RuntimeError):
            ok = False
        return "edit_in_worktree" if ok else None
    if tool_name in READ_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
        if not all(_in_worktree(cwd, p) for p in paths):
            return None
        for key in PATTERN_KEYS:
            value = tool_input.get(key)
            if value is not None and (
                not isinstance(value, str)
                or value.startswith("~")
                or Path(value).is_absolute()
                or ".." in value
            ):
                return None
        return "read"
    return "other_tool"


# end yolo mode


# Pair Task 20: a yolo run (RunSpec.yolo) is never asked: what no grant
# covers is denied, with a reason the agent can act on.
DENY_YOLO_OUTSIDE = (
    "outside the worktree: denied (yolo: nobody is asked); work inside the worktree"
)
DENY_YOLO_SKILL = (
    "this skill changed since it was checked: denied (yolo: nobody is asked)"
)
DENY_YOLO_UNSANDBOXED = (
    "this command would run outside the Bash sandbox: denied (yolo: nobody is asked);"
    " drop the escape flag or the excluded program"
)
DENY_YOLO_ASK = (
    "denied (yolo: nobody is asked); find another way, or report the blocker in"
    " your result"
)


def yolo_deny_reason(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    *,
    unsandboxed: frozenset[str] | None,
) -> str:
    """The reason a yolo run's would-be ask is denied with. Never raises."""
    if tool_name == "Skill":
        return DENY_YOLO_SKILL
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        if not _bash_in_sandbox(inp, unsandboxed, True):
            return DENY_YOLO_UNSANDBOXED
        return DENY_YOLO_ASK
    if tool_name in EDIT_TOOLS | READ_TOOLS:
        paths = [inp[k] for k in PATH_KEYS if k in inp]
        try:
            inside = all(
                isinstance(p, str)
                and (
                    is_path_inside(cwd, p)
                    if tool_name in EDIT_TOOLS
                    else _in_worktree(cwd, p)
                )
                for p in paths
            )
        except (OSError, ValueError, RuntimeError):
            inside = False
        patterns_ok = tool_name not in PATTERN_TOOLS or all(
            is_pattern_ok(inp.get(k)) for k in PATTERN_KEYS
        )
        if not inside or not patterns_ok:
            return DENY_YOLO_OUTSIDE
    return DENY_YOLO_ASK


# end Pair Task 20


# Connectors Task 5
ASK_CONNECTOR_WRITE = (
    "a write to a connected workspace (a subscription connector): the "
    "operator allows or denies each one"
)
DENY_CONNECTOR = (
    "this connector is not enabled for Switchboard runs (switchboard.yaml "
    "connectors); use the ones listed"
)
DENY_MCP_SERVER = (
    "this MCP server was not given to this run by Switchboard: denied"
)


def connector_rule(
    tool_name: str,
    connectors: tuple[str, ...],
    read_tools: tuple[str, ...],
    runtime: str = "claude",
) -> Decision | None:
    """For a run given `connectors` (RunSpec.connectors): allow a read of
    one of them, ask about any other tool of one of them; None for every
    other tool (decide's other rules). The ask returns before the grants and
    yolo: no grant covers it and yolo never turns it into a deny."""
    got = connector_rules.classify(tool_name, runtime, connectors, read_tools)
    if got is None:
        return None
    if got[0] == "read":
        return Decision("allow")
    return Decision("ask", ASK_CONNECTOR_WRITE)


def _connector_wall(
    tool_name: str,
    connectors: tuple[str, ...],
    read_tools: tuple[str, ...],
    own_servers: frozenset[str],
) -> Decision | None:
    """A connector run's MCP rules (decide): `connector_rule`, then a deny
    for a switched-off connector or a server Switchboard did not pass; None
    for every other tool and on a run with no connectors."""
    if not connectors:
        return None
    rule = connector_rule(tool_name, connectors, read_tools)
    if rule is not None:
        return rule
    if connector_rules.is_connector_tool(tool_name):
        return Decision("deny", DENY_CONNECTOR)
    parts = connector_rules.split(tool_name)
    if parts is not None and parts[0] not in own_servers:
        return Decision("deny", DENY_MCP_SERVER)
    return None


# end Connectors Task 5


# chat approvals
def request_kinds(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    *,
    unsandboxed: frozenset[str] | None,
    allow_git: bool = True,
) -> tuple[str, ...]:
    """Every grant kind that may cover one asked call, narrowest first; ()
    when none may. A sandboxed Bash command Core's classifier calls a read
    (runtimes/approval_kind.py: every part a read-only program, no write,
    no expansion, every path inside the worktree) is also `bash_read`, the
    kind an approval card's "Always allow reading code" grants."""
    from switchboard.runtimes.approval_kind import classify_command

    kind = request_kind(
        tool_name, tool_input, cwd, unsandboxed=unsandboxed, allow_git=allow_git
    )
    if kind is None:
        return ()
    if (
        kind == "bash"
        and tool_name == "Bash"
        and classify_command(tool_input.get("command"), cwd) == "read"
    ):
        return ("bash_read", "bash")
    return (kind,)


# end chat approvals


def decide(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    commands: tuple[str, ...],
    capability: str = "build",
    *,
    allow_git: bool = True,
    worker_tool: bool = False,  # M4 Task 13a
    helper_tool: bool = False,  # P2c Task 2
    helper: bool = False,  # P2c Task 3 fix round 1 (ruling R5)
    granted: Granted | None = None,  # yolo mode
    unsandboxed: frozenset[str] | None = None,  # yolo mode: None = no sandbox
    allowed_tools: tuple[str, ...] = (),  # P5a Task 5: the run's frozen profile
    # Pair Task 1: inert until Task 6
    pair_tools: frozenset[str] = frozenset(),
    pair: PairContext | None = None,
    scratch: tuple[Path, ...] = (),
    # end Pair Task 1
    yolo: bool = False,  # Pair Task 20: RunSpec.yolo
    # Connectors Task 5: RunSpec.connectors / connector_read_tools, and the
    # MCP servers Switchboard passed the run (its own and the pinned ones)
    connectors: tuple[str, ...] = (),
    connector_read_tools: tuple[str, ...] = (),
    own_servers: frozenset[str] = frozenset(),
    compose_child: bool = False,  # 031 Task 5: RunSpec.compose_child
    full_access: bool = False,  # fullaccess: RunSpec.full_access
    skip_permissions: bool = False,  # skip permissions: RunSpec.skip_permissions
    gh: Any = None,  # agents gh: RunSpec.gh (core/agent_gh.GhAccess)
    pair_role: str | None = None,  # agents gh: RunSpec.pair_role
    # 049 Task 9: the tool ids of installed MCP servers the probe saw as
    # read-only (RunSpec.installed_mcp): they run without asking (D11)
    installed_read: frozenset[str] = frozenset(),
    code_graph: Path | None = None,  # 042 Task 3: RunSpec.code_graph
    agents_push: bool = False,  # agents push: RunSpec.agents_push
    study: bool = False,  # 032 Task 3: RunSpec.study
    sb_tool: bool = False,  # 012: RunSpec.sb_tool
    crew_lane: bool = False,  # 088 crew lane fix: RunSpec.crew_lane
    native_lane: bool = False,  # 091 Task 1: RunSpec.native_lane (Task 3 reads it)
    native_default_branch: str = "",  # 091 Task 3: the repo's ("" refuses publishes)
) -> Decision:
    """allow / ask / deny for one tool call under a role capability.

    Any capability other than `build` is treated as `read_only` (fail closed).
    `allow_git=False` (read-only only): the runtime could not pin git to the
    repo's real config (see core.worktrees.readonly_git_env), so no `git`
    command is auto-allowed. `worker_tool=True`: the run was given
    Switchboard's own `ask_orchestrator` server (RunSpec.routine_tool).
    `helper_tool=True` (P2c Task 2): it was given `request_agent` on that
    server (RunSpec.helper_tool). `helper=True` (P2c Task 3, ruling R5):
    the run is a helper child (RunSpec.helper): every edit and every command
    `_readonly_bash` does not allow is denied, never asked.
    `granted` (yolo mode): the run's permission grants, asked with the
    request kind of an `ask` (`request_kind`); a grant id turns it into an
    allow with reason GRANT_ALLOWED + id. `unsandboxed`: the sandbox's
    excluded programs; None: the sandbox is off.
    `yolo` (Pair Task 20): last, after the grants, an `ask` becomes a deny
    with `yolo_deny_reason` (nobody is asked). It never changes an allow or
    a deny; AskUserQuestion is allowed before (a decision, not a policy ask)
    and a Pair run's answer is final before it.
    `connectors` (Connectors Task 5): the run's subscription connectors: a
    read of one is allowed, any other of its tools is asked
    (ASK_CONNECTOR_WRITE) before the grants and yolo are consulted. Such a
    run loads MCP without strict mode, so any other MCP tool is denied
    unless its server is one of `own_servers` (switched-off or late servers
    never reach the operator's Allow or a grant).
    `full_access` (fullaccess): after 031's publish deny, the Pair guard and
    the connector rule, every tool of a build run is allowed with reason
    FULL_ACCESS: nothing is asked (AskUserQuestion is still an allow the
    runtime routes to the operator; a connector write is still asked). Never
    for a read-only role, a helper or a Pair run (their rules below).
    `skip_permissions` (skip permissions): right after the publish denies,
    the token-read deny and the gh guard (agents gh, operator ruling
    2026-10-23: never widened), before every other rule, any role: every
    call is allowed with reason SKIP_PERMISSIONS, except
    AskUserQuestion (today's rules: an allow the runtime routes to the
    operator, or the no-one-to-ask deny of Pair, helper, composed and Scout
    runs) and a connector run's MCP tools (connector_rule: a write is still
    asked; a switched-off connector or a server Switchboard did not pass is
    still denied, the connectors' own wall).
    `gh` (agents gh): the run's GhAccess. Right after 031's publish deny and
    before every rule that could allow (full access, the compose never-ask
    rule, grants, yolo): every non-Pair run's publish is denied
    (CORE_PUBLISHES); with `gh`, a read of the gh login is denied
    (GH_SECRET) and the gh guard answers its lines (GH_READ, GH_WRITE: the
    runtime asks Core to confirm the write, RuntimeCallbacks.gh_write_check).
    """
    # 032 Task 3: a study run, first: before skip permissions, full access,
    # grants and yolo, so nothing widens it, and nothing is ever asked
    if study:
        return _study_rule(tool_name, tool_input, cwd, allowed_tools)
    # end 032 Task 3
    # 012: an `sb-tool` line is Core's to answer, whatever else it holds (it
    # never runs: the runtime asks Core and denies the shell command)
    if (
        sb_tool
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
        and is_sb_tool_line(tool_input.get("command"))
    ):
        return Decision("allow", SB_TOOL)
    # end 012
    # agents push: with the repo's agents_push, a composed build agent's
    # plain push of HEAD is Core's to perform (the runtime asks Core, which
    # runs push_composed's checks and scan); every other push stays denied
    if (
        compose_child
        and agents_push
        and capability == "build"
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
        and agent_push_target(tool_input.get("command")) is not None
    ):
        return Decision("allow", AGENT_PUSH)
    # end agents push
    # 088 crew lane fix: a crew loop publishes itself (088 §7: Core's push
    # and gh pr denials do not apply in the crew lane). Allowed with its own
    # reason, so the runtime records it (`crew.loop.wrote`). Never a composed
    # agent or a Pair run.
    if (
        crew_lane
        and not compose_child
        and pair is None
        and pair_role is None
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
        and publishes(tool_input.get("command"), cwd, scratch=scratch)
    ):
        return Decision("allow", CREW_LANE_WRITE)
    # end 088 crew lane fix
    native_free = False  # 091 Task 3 fix round 3: the floor said not a publish
    # 091 Task 3: a native session publishes itself under the thin floor
    # (native/floor.py; spec 2026-11-25-091 §5.4): a refusal names the rule,
    # an allowed publish is recorded (`native.wrote`) and a push is scanned
    # first (the runtime, RunManager.native_push_scan); a line that does not
    # publish goes on as it would have. Never a composed agent or a Pair run.
    if (
        native_lane
        and not compose_child
        and pair is None
        and pair_role is None
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
    ):
        from switchboard.native import floor

        got = floor.check(
            tool_input.get("command"), cwd, default_branch=native_default_branch
        )
        if got.verdict == "deny":
            return Decision("deny", got.reason)
        if got.verdict == "allow":
            return Decision("allow", NATIVE_LANE_WRITE)
        native_free = True  # not_publish: Core's publish rules are not the lane's
    # end 091 Task 3
    # 031 Task 5: a composed agent's publish (any git push, gh pr create|
    # ready|merge) is denied first, whatever the guard would say (F10).
    if (
        compose_child
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
        and publishes(tool_input.get("command"), cwd, pair=pair, scratch=scratch)
    ):
        return Decision("deny", AGENTS_NEVER_PUBLISH)
    # end 031 Task 5
    # agents gh: Core publishes for every run but a Pair author (its own
    # guard) and a composed agent (031's deny above)
    if (
        pair is None
        and pair_role is None
        and not native_free  # 091 Task 3 fix round 3
        and tool_name == "Bash"
        and isinstance(tool_input, dict)
        and publishes(tool_input.get("command"), cwd, scratch=scratch)
    ):
        return Decision("deny", CORE_PUBLISHES)
    if (
        gh is not None
        and pair is None
        and not native_free  # 091 Task 3 fix round 3
        and isinstance(tool_input, dict)
    ):
        from switchboard.runtimes import gh_guard

        command = tool_input.get("command") if tool_name == "Bash" else None
        if gh_guard.tool_reads_secret(tool_name, tool_input, gh, cwd) or (
            tool_name == "Bash" and gh_guard.reads_secret(command, gh)
        ):
            return Decision("deny", GH_SECRET)
        if tool_name == "Bash":
            got = gh_guard.check(command, gh, cwd, scratch)
            if got.verdict == "deny":
                return Decision("deny", got.reason)
            if got.verdict == "allow":
                return Decision("allow", GH_WRITE if got.write else GH_READ)
    # end agents gh
    # 042 Task 3: the graph server runs outside the sandbox as the worker:
    # only its graph tools, only on this run's worktree, before every allow
    if code_graph is not None and tool_name.startswith(GRAPH_PREFIX):
        return _graph_rule(tool_name, tool_input, code_graph)
    # end 042 Task 3
    # 091 Task 4: `park` only asks Core to record a wait: allowed in the native
    # lane, which alone is served it; denied anywhere else (a repo's own MCP
    # server could use the name), before skip permissions can allow it
    if tool_name == PARK_TOOL_ID:
        if native_lane:
            return Decision("allow")
        return Decision("deny", PARK_NOT_SERVED)
    # end 091 Task 4
    # skip permissions; agents gh (operator ruling, 2026-10-23): after 031's
    # publish deny, Core's publish deny, the token-read deny and the gh guard
    # above, which skip_permissions never widens
    # skip permissions
    if skip_permissions and tool_name != "AskUserQuestion":
        rule = _connector_wall(tool_name, connectors, connector_read_tools, own_servers)
        return rule or Decision("allow", SKIP_PERMISSIONS)
    # end skip permissions
    # 031 Task 6 (F11): a composed agent with no Pair context (read, review
    # and research on Claude) never asks the operator either; a build agent
    # has `pair` and keeps the Pair outcome below.
    compose_ask = compose_child and pair is None
    if compose_ask and tool_name == "AskUserQuestion":
        return Decision("deny", DENY_COMPOSE_ASK)
    # end 031 Task 6
    # Pair Task 7: a Pair agent never asks the operator, and its git push
    # and gh commands pass the guard (runtimes/pair_guard) before any rule
    # that could allow them.
    guard = None
    if pair is not None:
        scratch = (*scratch, *pair.scratch)
        if tool_name == "AskUserQuestion":
            return Decision("deny", DENY_PAIR_ASK)
        if tool_name == "Bash" and isinstance(tool_input, dict):
            from switchboard.runtimes import pair_guard

            # fix round 1: the guard sees every scratch dir (gh --body-file)
            ctx = dataclasses.replace(pair, scratch=scratch)
            guard = pair_guard.check_command(tool_input.get("command"), ctx)
            if guard.verdict == "deny":
                return Decision("deny", guard.reason)
    # end Pair Task 7
    # Pair Task 6: a pair tool only asks Core (which decides); allowed only
    # when Switchboard served it (`pair_tools`), never a repo server's tool of
    # the same name. It sits after Task 7's guard, whose denials (Bash,
    # AskUserQuestion) never match a served `mcp__switchboard_worker__` id.
    if tool_name in pair_tools and tool_name in PAIR_TOOL_IDS:
        return Decision("allow")
    # end Pair Task 6
    # Connectors Task 5: after the Pair guard, before every other rule
    rule = _connector_wall(tool_name, connectors, connector_read_tools, own_servers)
    if rule is not None:
        return rule
    # end Connectors Task 5
    # 049 Task 9: an installed server's read-only tool (the operator saw the
    # list on the approve card); its other tools take the paths below (a
    # helper's, a jam's, are denied; a builder's are asked).
    if tool_name in installed_read:
        return Decision("allow")
    # end 049 Task 9
    # fullaccess: like the operator's own Claude in yolo mode. No per-call
    # audit (noise): the run's `run.runtime.full_access` event is the record.
    if full_access and capability == "build" and not helper and pair is None:
        return Decision("allow", FULL_ACCESS)
    # end fullaccess
    # yolo mode
    d = _decide(
        tool_name, tool_input, cwd, commands, capability,
        allow_git=allow_git, worker_tool=worker_tool,
        allowed_tools=allowed_tools,
        helper_tool=helper_tool,  # P2c Task 2
        helper=helper,  # P2c Task 3 fix round 1
    )  # fmt: skip
    # Pair Task 7 (noise fix 4): a read (any capability) or an edit (build)
    # inside the run's scratch dirs is allowed without asking.
    if (
        d.kind == "ask"
        and scratch
        and isinstance(tool_input, dict)
        and (
            tool_name in READ_TOOLS
            or (capability == "build" and tool_name in EDIT_TOOLS)
        )
        and is_auto_allowed(tool_name, tool_input, cwd, (), scratch=scratch)
    ):
        d = Decision("allow")
    if pair is not None:
        return _pair_outcome(d, tool_name, tool_input, guard, unsandboxed)
    # end Pair Task 7
    # 031 Task 6: before the grants and yolo, so no grant widens an agent
    # beyond its ceiling: what would ask is denied, nobody is asked.
    if compose_ask:
        if d.kind == "deny" and d.reason == DENY_SCOUT:  # a research agent's
            return Decision("deny", DENY_COMPOSE_TOOL.format(tool=tool_name))
        return Decision("deny", DENY_COMPOSE_ASK) if d.kind == "ask" else d
    # end 031 Task 6
    if granted is not None and d.kind == "ask":  # Pair Task 20: was a return
        # chat approvals: every kind that may cover it, narrowest first
        kinds = request_kinds(
            tool_name, tool_input, cwd, unsandboxed=unsandboxed, allow_git=allow_git
        )
        grant = next((g for g in map(granted, kinds) if g), None)
        # end chat approvals
        if grant:
            return Decision("allow", GRANT_ALLOWED + grant)
        if tool_name == "Bash" and not kinds:
            d = Decision("ask", d.reason or ASK_UNSANDBOXED)
    # Pair Task 20: a yolo run is never asked
    if yolo and d.kind == "ask":
        return Decision(
            "deny",
            yolo_deny_reason(tool_name, tool_input, cwd, unsandboxed=unsandboxed),
        )
    # end Pair Task 20
    return d


# 031 Task 5
def publishes(
    command: Any,
    cwd: Path,
    *,
    pair: PairContext | None = None,
    scratch: tuple[Path, ...] = (),
) -> bool:
    """`command` pushes with git or runs gh pr create|ready|merge (pair_guard's
    `publishes`), or (agents gh) writes a merge or a ref through gh api
    (gh_guard.api_publishes), read with the run's pair context or one of its
    cwd. A line
    the guard denies for another reason (a GIT_* variable, a shell string,
    another program running git, an option it cannot read) counts too when
    it names git or gh and a publishing word: hidden, it is still a publish."""
    from switchboard.runtimes import pair_guard

    ctx = pair or PairContext("", "", "", None, cwd, ())
    ctx = dataclasses.replace(ctx, scratch=(*scratch, *ctx.scratch))
    got = pair_guard.check_command(command, ctx)
    if got.publishes:
        return True
    # agents gh: a merge or a ref written through gh api publishes too
    from switchboard.runtimes import gh_guard

    if gh_guard.api_publishes(command):
        return True
    if got.verdict != "deny" or not isinstance(command, str):
        return False
    # commit heredoc: a commit message fed through a heredoc is text
    scan = _without_commit_messages(command)
    # end commit heredoc
    return bool(
        # 066 quote context: the word counts only in the same quoting
        # context as git/gh (`git grep "x.(create|…)"` is a pattern;
        # `bash -c "git push"` still publishes)
        _same_context(scan, _GIT_OR_GH, _PUBLISH_WORD)
        # end 066
        # 059 agents unblock: `merge` publishes through gh only (gh pr
        # merge); a git merge writes local refs (Codex's `zsh -lc '...'`)
        or (_GH.search(scan) and _MERGE_WORD.search(scan))
        # end 059 agents unblock
    )


# commit heredoc
# `<<EOF`, `<<'EOF'`, `<<"EOF"`, `<<-EOF`: the rest of that line, the body,
# then the delimiter alone on its line (tabs allowed before it for `<<-`)
_HEREDOC = re.compile(
    r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2([^\n]*)\n"
    r"(.*?)\n[ \t]*\3[ \t]*(?=\n|$)",
    re.S,
)
# the command that reads the heredoc: git (with -C <dir>) commit, taking the
# message from stdin with -F - / -F- / --file - / --file=-
_COMMIT_STDIN = re.compile(
    r"(?:^|[;&|(]\s*)git(?:\s+-C\s+\S+)?\s+commit\b[^;&|<\n]*?"
    r"\s(?:-F\s*-|--file(?:=|\s+)-)(?=\s|$)[^;&|<\n]*$"
)


def _without_commit_messages(command: str) -> str:
    """`command` with the body of each heredoc that `git commit -F -` reads
    as its message blanked. Only the body: the rest of the `<<` line and every
    line after the delimiter are still read, and a heredoc read by any other
    command (a shell, `cat | sh`, `git commit -m`) is kept whole."""

    def blank(m: re.Match[str]) -> str:
        line_start = command.rfind("\n", 0, m.start()) + 1
        reader = command[line_start : m.start()]
        if m.group(4).strip() or not _COMMIT_STDIN.search(reader):
            return m.group(0)  # more on the `<<` line, or not a commit message
        head = m.group(0)[: m.start(5) - m.start()]
        tail = m.group(0)[m.end(5) - m.start() :]
        return head + "\n" * m.group(5).count("\n") + tail

    return _HEREDOC.sub(blank, command)


# end commit heredoc


# agents push
_PUSH_FLAGS = frozenset({"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose"})
_PUSH_SHELL = re.compile(r"[;&|`$<>()\\\n'\"*?\[\]{}~=]")
_PUSH_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_PUSH_NEVER = frozenset({"main", "master", "HEAD"})


def agent_push_target(command: Any) -> str | None:
    """The target of a plain own-branch push of HEAD (`git push`, `git push
    origin`, `git push origin HEAD`, `git push origin HEAD:<branch>`, with
    -u/-q/-v only): "" for Core's default (the task's branch), else the
    branch. None for anything else: a force (-f, --force*, `+`), tags, a
    delete, --no-verify or any other option, another remote, more than one
    refspec, main/master, a ref outside refs/heads/, a shell line, a
    variable or a git option before `push`. Core still checks the target
    (the task's branch or sb/<task>-<name>) when it pushes."""
    if not isinstance(command, str) or _PUSH_SHELL.search(command):
        return None
    words = command.split()
    if words[:2] != ["git", "push"]:
        return None
    rest = words[2:]
    if any(w.startswith("-") and w not in _PUSH_FLAGS for w in rest):
        return None
    pos = [w for w in rest if not w.startswith("-")]
    if len(pos) > 2 or (pos and pos[0] != "origin"):
        return None
    if len(pos) < 2 or pos[1] == "HEAD":
        return ""
    src, colon, dst = pos[1].partition(":")
    if src != "HEAD" or not colon:
        return None
    dst = dst.removeprefix("refs/heads/")
    if (
        not _PUSH_BRANCH.match(dst)
        or dst.startswith("refs/")
        or dst in _PUSH_NEVER
        or ".." in dst
        or dst.endswith((".lock", "/"))
    ):
        return None
    return dst


# end agents push


_GIT_OR_GH = re.compile(r"(?<![\w.-])(?:git|gh)(?![\w-])")
# 061 publish words in paths: `refs/switchboard/push/...` or `.../create/...`
# is a path segment, not a git or gh verb
_PUBLISH_WORD = re.compile(
    r"(?<![\w./-])(?:push|send-pack|create|ready)(?![\w/-])"
)
# end 061
# 066 quote context
def _contexts(command: str) -> list[int]:
    """Per character, the quoting context it sits in: 0 outside quotes,
    else the id of its quoted span. Spans joined with no space between them
    (`'git '"push"`) share one id: the shell reads them as one word."""
    out: list[int] = []
    quote = ""
    span = 0
    last_close = -2
    current = 0
    for i, ch in enumerate(command):
        if quote:
            if ch == quote and not (quote == '"' and i and command[i - 1] == "\\"):
                quote = ""
                last_close = i
                out.append(current)
                current = 0
                continue
            out.append(current)
            continue
        if ch in "'\"":
            quote = ch
            if last_close == i - 1 and span:
                current = span  # adjacent: the same word
            else:
                span += 1
                current = span
            out.append(current)
            continue
        out.append(0)
    return out


def _same_context(
    command: str, first: re.Pattern[str], second: re.Pattern[str]
) -> bool:
    """A `first` match and a `second` match in one quoting context."""
    ctx = _contexts(command)
    a = {ctx[m.start()] for m in first.finditer(command)}
    return any(ctx[m.start()] in a for m in second.finditer(command))


# end 066


# 059 agents unblock
_GH = re.compile(r"(?<![\w.-])gh(?![\w-])")
_MERGE_WORD = re.compile(r"(?<![\w.-])merge(?![\w-])")
# end 059 agents unblock


# end 031 Task 5


# Pair Task 7
def _pair_outcome(
    d: Decision,
    tool_name: str,
    tool_input: Any,
    guard: Any,
    unsandboxed: frozenset[str] | None,
) -> Decision:
    """A Pair agent's answer: never `ask` (spec §4.3). Bash runs when the
    guard did not deny it and it stays in the sandbox; an allowed push
    carries PAIR_PUSH so the runtime scans it first; anything else that
    would have asked is denied."""
    push = guard is not None and guard.push
    if tool_name == "Bash":
        if d.kind == "deny":
            return d
        # a repo's auto-allowed command too: only the sandbox runs Pair Bash
        if not _bash_in_sandbox(
            tool_input if isinstance(tool_input, dict) else {}, unsandboxed, True
        ):
            return Decision("deny", DENY_PAIR_UNSANDBOXED)
        return Decision("allow", PAIR_PUSH) if push else Decision("allow")
    if d.kind != "ask":
        return d
    if tool_name in BASH_TOOLS:
        return Decision("allow")  # its own background shell's output / stop
    if tool_name in READ_TOOLS | EDIT_TOOLS:
        return Decision("deny", DENY_PAIR_OUTSIDE)
    return Decision("deny", DENY_PAIR_ASK)


# end Pair Task 7


# 032 Task 3
_STUDY_PATHS = {"Read": ("file_path",), "Glob": ("path",), "Grep": ("path",)}


def _inside(value: Any, root: Path) -> bool:
    """`value` (a path, relative to `root` or absolute) resolves, symlinks
    followed, inside `root`."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    if value.startswith("~"):
        return False
    path = Path(value) if os.path.isabs(value) else root / value
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _study_rule(
    tool_name: str, tool_input: Any, cwd: Path, allowed_tools: tuple[str, ...]
) -> Decision:
    """A study run (spec 2026-11-10-032 §5.3): only its profile's tools;
    a file tool's every path inside the sandbox (`cwd`); never an ask."""
    if tool_name not in allowed_tools:
        return Decision("deny", DENY_STUDY)
    if tool_name in WEB_TOOLS:
        return Decision("allow")
    keys = _STUDY_PATHS.get(tool_name)
    if keys is None or not isinstance(tool_input, dict):
        return Decision("deny", DENY_STUDY)
    if tool_name == "Read" and "file_path" not in tool_input:
        return Decision("deny", DENY_STUDY)
    for key in keys:
        if key in tool_input and not _inside(tool_input[key], cwd):
            return Decision("deny", DENY_STUDY)
    for key in ("pattern", "glob"):  # a Glob pattern or Grep glob is a path too
        value = tool_input.get(key) if tool_name != "Grep" or key == "glob" else None
        if isinstance(value, str) and (
            os.path.isabs(value) or value.startswith("~") or ".." in Path(value).parts
        ):
            return Decision("deny", DENY_STUDY)
    return Decision("allow")


# end 032 Task 3


def _decide(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    commands: tuple[str, ...],
    capability: str,
    *,
    allow_git: bool,
    worker_tool: bool,
    allowed_tools: tuple[str, ...] = (),  # P5a Task 5
    helper_tool: bool = False,  # P2c Task 2
    helper: bool = False,  # P2c Task 3 fix round 1
) -> Decision:
    """`decide` without grants (the rules before them, unchanged)."""
    # end yolo mode
    # P5a final (ruling R15): a Scout run (its frozen profile holds a web
    # tool; never a build run) uses only what that profile lists. Anything
    # else (Read, a file tool, Bash, AskUserQuestion) is denied before any
    # rule that could allow or ask: never the operator's per-call choice.
    if (
        capability != "build"
        and WEB_TOOLS & set(allowed_tools)
        and tool_name not in allowed_tools
    ):
        return Decision("deny", DENY_SCOUT)
    # end P5a final
    if helper and tool_name == "AskUserQuestion":
        return Decision("deny", DENY_HELPER_TOOL)  # P2c final fix: no one to ask
    if tool_name == "AskUserQuestion":
        return Decision("allow")  # routed to the operator by the runtime itself
    # M4S Task 5: the web tools are off for every role (spec §4), before any
    # rule that could allow or ask: never the operator's per-call choice.
    # P5a Task 5: Scout alone has them (its frozen profile lists them); never
    # a build run, whatever the profile says.
    if tool_name in WEB_TOOLS:
        if capability != "build" and tool_name in allowed_tools:
            return Decision("allow")
        return Decision("deny", DENY_WEB)
    # end P5a Task 5
    # end M4S Task 5
    # M4 Task 13a: the worker tool only raises a routine question (spec
    # §10.2); both capabilities, so asking never needs a permission. Only
    # when Switchboard passed the server itself: a repo MCP server (allow_mcp)
    # could use the same name, and its tool is never auto-allowed.
    if tool_name == WORKER_TOOL_ID and worker_tool:
        return Decision("allow")
    # end M4 Task 13a
    # P2c Task 2: `request_agent` only asks Core (which decides); the same
    # rule: allowed only when Switchboard served it, never a repo server's.
    if tool_name == HELPER_TOOL_ID and helper_tool:
        return Decision("allow")
    # end P2c Task 2
    if tool_name == "Skill":
        skill = tool_input.get("skill") if isinstance(tool_input, dict) else None
        ok = isinstance(skill, str) and SKILL_NAME.fullmatch(skill) is not None
        # M4R final fix S-A: a skill can register hooks the CLI runs itself
        # (never through decide). Ask while anything under the worktree's
        # .claude/{skills,agents,commands} differs from the delivery's base.
        if ok and _skills_changed(cwd):
            return Decision("ask", ASK_SKILL_CHANGED)
        # end M4R final fix S-A
        return Decision("allow") if ok else Decision("ask")
    if not isinstance(tool_input, dict):
        tool_input = {}
    # P2c Task 3 fix round 1 (ruling R5): a helper never writes. A deny, not
    # an ask: no operator tap and no grant can turn it into a write.
    if helper and tool_name in EDIT_TOOLS:
        return Decision("deny", DENY_HELPER_EDIT)
    if helper and tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and _readonly_bash(
            command.strip(), cwd, allow_git=allow_git
        ):
            return Decision("allow")
        return Decision("deny", DENY_HELPER_BASH)
    # P2c final fix: deny by default. A helper's pinned repo MCP tools (and any
    # other tool) are denied, so no operator tap or grant can allow them.
    if helper:
        if tool_name in READ_TOOLS and is_auto_allowed(tool_name, tool_input, cwd, ()):
            return Decision("allow")
        return Decision("deny", DENY_HELPER_TOOL)
    # end P2c Task 3
    if capability == "build":
        ok = is_auto_allowed(tool_name, tool_input, cwd, commands)
        return Decision("allow") if ok else Decision("ask")
    if tool_name in EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
        if paths and all(is_path_in_artifacts(cwd, p) for p in paths):
            return Decision("allow")
        return Decision("deny", DENY_EDIT)  # not the operator's to grant
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and _readonly_bash(
            command.strip(), cwd, allow_git=allow_git
        ):
            return Decision("allow")
        return Decision("ask", "a read-only role asked to run a command that may write")
    if tool_name in READ_TOOLS and is_auto_allowed(tool_name, tool_input, cwd, ()):
        return Decision("allow")
    return Decision("ask")


# 042 Task 3
def _graph_rule(tool_name: str, tool_input: Any, worktree: Path) -> Decision:
    from switchboard.core.code_graph import GRAPH_TOOLS

    if tool_name.removeprefix(GRAPH_PREFIX) not in GRAPH_TOOLS:
        return Decision("deny", DENY_GRAPH_TOOL)
    path = tool_input.get("project_path") if isinstance(tool_input, dict) else None
    if (
        isinstance(path, str)
        and os.path.isabs(path)
        and ".." not in Path(path).parts
        and os.path.normpath(path) == os.path.normpath(str(worktree))
    ):
        return Decision("allow", GRAPH_READ)
    return Decision("deny", DENY_GRAPH_PATH.format(path=worktree))


# end 042 Task 3
