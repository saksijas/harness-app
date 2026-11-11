"""The agents' gh guard (core/agent_gh.py says who gets gh, at which level).

`check(command, gh, cwd, scratch)` reads one Bash command line with Core's
own lexer (`approval_kind.split_commands`, `unwrap`, the Pair guard's
here-document messages and option tables) and answers:

- `deny` (with the reason the agent is told) for a gh command or API call
  outside the allowlist, a write a `read` run makes, a write outside the
  task's own PR, `gh pr create|ready|merge` (Core publishes), a repo that
  is not registered, gh run through an interpreter, `xargs`, `env -S` or
  `find -exec`, a GH_* or GITHUB_* variable set on the line, and a line that
  names gh but cannot be read for sure;
- `allow` for a whole line of allowed gh calls and reads (`gh api ... |
  jq ...`), `write=True` when it holds one allowed write (`check` then names
  what Core confirms with GitHub before it runs: `("thread", id)` or
  `("run", id)`, RunManager.gh_write_check);
- `not_mine` when the line runs no gh, or when its gh parts pass but the
  line also does something else: the policy then decides as usual
  (`gh_seen` tells the Codex escape check it held gh).

`strict` (a Codex escape, which runs outside the sandbox): the line must be
gh calls only, optionally piped into read-only filters given no file, with
no redirection at all.

`reads_secret` / `tool_reads_secret`: a Bash line or a file tool call that
reads the gh login (its dir, as given or resolved, `hosts.yml`,
`$GH_CONFIG_DIR`, `gh auth token`, `gh auth status -t`).

Like the Pair guard: allowlists only; what a line does not show (a script,
an interpreter's own code) is out of reach (accepted until 036).
"""

import contextlib
import dataclasses
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from switchboard.runtimes import pair_guard as pg
from switchboard.runtimes.approval_kind import (
    NULL_FILES,
    _lex,
    classify_command,
    split_commands,
    unwrap,
)
from switchboard.runtimes.policy import (
    CORE_PUBLISHES,
    PATH_KEYS,
    PATTERN_KEYS,
    in_scratch,
    is_path_in_artifacts,
    is_path_inside,
)

if TYPE_CHECKING:
    from switchboard.core.agent_gh import GhAccess


@dataclass(frozen=True)
class GhVerdict:
    verdict: Literal["allow", "deny", "not_mine"]
    reason: str = ""
    write: bool = False
    check: tuple[str, str] | None = None  # ("thread", id) | ("run", id)
    what: str = ""  # "gh pr comment", for the audit
    target: str = ""  # "o/r#5", "thread PRRT_x", "run 12"
    publishes: bool = False
    gh_seen: bool = False  # the line held gh (not_mine: and something else)


NOT_MINE = GhVerdict("not_mine")
NO_PR_YET = "this task has no PR yet; Core opens it after review"
READS = (
    "gh pr view/diff/checks/list, gh issue view/list, gh run view/list (--log,"
    " --log-failed), gh repo view, gh auth status, gh api GETs under"
    " repos/<registered repo>/ and gh api graphql queries"
)
ACTS = (
    "on this task's own PR: gh pr comment, gh pr edit (title, body, labels),"
    " replies to its review comments and threads, resolving its threads, gh run"
    " rerun of its CI"
)
UNREADABLE = (
    "this command line cannot be read for sure (an expansion, a subshell, a"
    " here-document or a shell given a string) and it names gh. Run gh as a"
    " plain command; write a long body to a file and use --body-file <file>"
)
WHOLE_WRITE = (
    "a GitHub write runs as a command of its own (optionally piped into jq,"
    " head or tail): run it alone"
)
_GH_WORD = re.compile(r"(?<![\w.-])gh(?![\w.-])")
_TOKEN = re.compile(r"[^\s'\";|&<>()`=]+")
_PATHLIKE = re.compile(r"[\w./-]+")
_URL = re.compile(r"^https?://([^/]+)/([^/?#]+)/([^/?#]+)(?:[/?#].*)?$")
_READ_KEYS = frozenset(
    {
        ("pr", "view"),
        ("pr", "diff"),
        ("pr", "checks"),
        ("pr", "list"),
        ("issue", "view"),
        ("issue", "list"),
        ("run", "view"),
        ("run", "list"),
        ("repo", "view"),
    }
)
_V, _B = pg.VALUED, pg.BOOL
_PR_COMMENT = {**pg.BODY_OPTIONS, "--edit-last": _B, "--create-if-none": _B}
_PR_EDIT = {
    **pg.BODY_OPTIONS,
    "-t": _V,
    "--title": _V,
    "--add-label": _V,
    "--remove-label": _V,
}
_RUN_RERUN = {"--failed": _B, "-j": _V, "--job": _V, "-d": _B, "--debug": _B}
THREAD_MUTATIONS = frozenset(
    {"resolveReviewThread", "unresolveReviewThread", "addPullRequestReviewThreadReply"}
)
_THREAD_KEYS = ("threadId", "pullRequestReviewThreadId")
# Codex escapes: what may follow a gh read through a pipe (no file argument:
# at most this many positionals, the filter's own program text).
STRICT_FILTERS = {
    "jq": 1,
    "head": 0,
    "tail": 0,
    "wc": 0,
    "sort": 0,
    "uniq": 0,
    "cut": 0,
    "grep": 1,
    "rg": 1,
    "tr": 2,
    "cat": 0,
    "column": 0,
    "nl": 0,
}
_PUBLISH_API = re.compile(
    r"^/(?:pulls(?:/\d+/(?:merge|update-branch))?|merges|git/refs.*)$"
)


def _deny(reason: str, **kw: Any) -> GhVerdict:
    return GhVerdict("deny", f"gh guard: {reason}", **kw)


def _names_gh(args: list[str]) -> bool:
    for arg in args:
        for tok in _TOKEN.findall(arg):
            if pg.program(tok) == "gh":
                return True
    return False


def _slug_ok(value: str, gh: "GhAccess") -> bool:
    if value == "{owner}/{repo}":
        return True
    return value.casefold() in {s.casefold() for s in gh.registered_slugs}


def _own_slug(value: str, gh: "GhAccess") -> bool:
    pr = gh.own_pr
    if pr is None:
        return False
    if value == "{owner}/{repo}":
        return gh.repo_slug.casefold() == pr.slug.casefold()
    return value.casefold() == pr.slug.casefold()


def _repo_opt(value: str | None) -> str:
    return value or ""


def _file_ok(raw: str, cwd: Path | None, scratch: tuple[Path, ...]) -> bool:
    """A body or field file: inside the worktree or the run's scratch dirs."""
    if not raw or raw == "-" or cwd is None:
        return False
    return pg.inside(cwd, raw, cwd) or in_scratch(raw, scratch, write=False)


# --- the line ---------------------------------------------------------------


def check(
    command: Any,
    gh: "GhAccess",
    cwd: Path | None,
    scratch: tuple[Path, ...] = (),
    *,
    strict: bool = False,
) -> GhVerdict:
    if not isinstance(command, str):
        return NOT_MINE
    text, holes, unsafe = pg.heredoc_messages(command)
    named = bool(_GH_WORD.search(re.sub(r"[\\'\"]", "", text)))
    segments = split_commands(text)
    if segments is None:
        if named:
            return _deny(pg.UNSAFE_MESSAGE if unsafe else UNREADABLE, gh_seen=True)
        return NOT_MINE
    sets_env = any(
        re.match(r"^(?:GH_|GITHUB_)[A-Za-z0-9_]*=", w) for seg in segments for w in seg
    ) or any(
        seg
        and pg.program(seg[0]) in ("export", "declare", "typeset", "readonly", "unset")
        and any(w.startswith(("GH_", "GITHUB_")) for w in seg[1:])
        for seg in segments
    )
    cur: Path | None = cwd
    calls: list[GhVerdict] = []
    others: list[list[str]] = []
    moved = False
    for seg in segments:
        run = unwrap(seg)
        if run is None:
            if _names_gh(seg):
                return _deny(
                    "a wrapper hides the command it runs (env -S)", gh_seen=True
                )
            others.append(seg)
            continue
        words, _assigns = run
        if not words:
            others.append(seg)
            continue
        name = pg.program(words[0])
        if name in ("cd", "pushd", "popd"):
            moved = True
            args = [a for a in words[1:] if not a.startswith("-")]
            cur = (
                Path(os.path.normpath(cur / args[-1]))
                if name != "popd" and args and cur is not None
                and not args[-1].startswith("~")
                else None
            )  # fmt: skip
            others.append(seg)
            continue
        if name in ("alias", "function") and _names_gh(words[1:]):
            return _deny("an alias or function that names gh", gh_seen=True)
        if name == "gh":
            if sets_env:
                return _deny(
                    "a GH_* or GITHUB_* variable is set on this line; gh runs"
                    " with the run's own login",
                    gh_seen=True,
                )
            prefix = seg[: len(seg) - len(words)]
            if any(pg.program(t) == "env" for t in prefix) and any(
                t.startswith("--chdir")
                or (t.startswith("-") and not t.startswith("--") and "C" in t[1:])
                for t in prefix
            ):
                return _deny("env -C/--chdir before gh is denied", gh_seen=True)
            if holes and words.count(pg.HOLE) != pg.holes_placed(words):
                return _deny(
                    "a $(cat <<'EOF' ...) message may only be the value of gh"
                    " --body/--title",
                    gh_seen=True,
                )
            got = _check_gh(words[1:], gh, cur, scratch)
            if got.verdict == "deny":
                return dataclasses.replace(got, gh_seen=True)
            calls.append(got)
            continue
        if name in pg.INTERPRETERS and (
            any(
                _names_gh([a]) if _PATHLIKE.fullmatch(a) else _GH_WORD.search(a)
                for a in words[1:]
            )
            or (len(words) == 1 and named)
        ):
            return _deny(
                f"{name} is given code or input that names gh; run gh as a plain"
                " command",
                gh_seen=True,
            )
        if name not in pg.TEXT_PROGRAMS and _names_gh(words[1:]):
            return _deny(
                f"gh run through {name}; run gh as a plain command", gh_seen=True
            )
        others.append(seg)
    if not calls:
        return NOT_MINE
    writes = [c for c in calls if c.write]
    if len(writes) > 1:
        return _deny("one GitHub write per command", gh_seen=True)
    whole = not moved and _whole(text, segments, others, gh, cwd, strict=strict)
    if writes:
        if not whole:
            return _deny(WHOLE_WRITE, gh_seen=True)
        return dataclasses.replace(writes[0], gh_seen=True)
    if not whole:
        return GhVerdict("not_mine", gh_seen=True)
    return GhVerdict(
        "allow",
        "; ".join(dict.fromkeys(c.what for c in calls)),
        what=calls[0].what,
        target=calls[0].target,
        gh_seen=True,
    )


def _whole(
    text: str,
    segments: list[list[str]],
    others: list[list[str]],
    gh: "GhAccess",
    cwd: Path | None,
    *,
    strict: bool,
) -> bool:
    """Every part not a gh call is a read (Core's classifier), and every
    redirection stays put: /dev/null, an fd, or (read level) the
    .switchboard/ artifacts dir / (act level) the worktree. `strict`: gh
    first, then `|` into STRICT_FILTERS only, no redirection at all."""
    try:
        tokens = _lex(text)
    except Exception:
        return False
    ops = [v for k, v in tokens if k == "op"]
    redirs: list[tuple[str, str]] = []
    for i, (kind, value) in enumerate(tokens):
        if kind == "redir":
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            if nxt is None or nxt[0] != "word":
                return False
            redirs.append((value, nxt[1].text))
    if any(op in ("&", ";;") for op in ops):
        return False
    if strict:
        if redirs or any(op != "|" for op in ops):
            return False
        if (
            not segments
            or pg.program((unwrap(segments[0]) or ([""], []))[0][0]) != "gh"
        ):
            return False
        return all(_strict_filter(seg) for seg in others)
    for op, target in redirs:
        if op in (">&", "<&") and (target.isdigit() or target == "-"):
            continue
        if target in NULL_FILES:
            continue
        if cwd is None:
            return False
        try:
            if (op.startswith("<") and op != "<>") or gh.level == "act":
                if not is_path_inside(cwd, target):
                    return False
            elif not is_path_in_artifacts(cwd, target):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return all(classify_command(shlex.join(seg), cwd) == "read" for seg in others)


def _strict_filter(seg: list[str]) -> bool:
    if not seg or "=" in seg[0]:
        return False
    name = seg[0]
    if name not in STRICT_FILTERS or "/" in name:
        return False
    positionals = [a for a in seg[1:] if not a.startswith("-") or a == "-"]
    if len(positionals) > STRICT_FILTERS[name]:
        return False
    if any(a.startswith("-") and ("/" in a or "=" in a) for a in seg[1:]):
        return False
    return classify_command(shlex.join(seg), None) == "read"


# --- one gh call --------------------------------------------------------------


def _check_gh(
    args: list[str], gh: "GhAccess", cur: Path | None, scratch: tuple[Path, ...]
) -> GhVerdict:
    repo_opt: str | None = None
    while args and args[0].startswith("-"):
        t = args[0]
        if t in ("-R", "--repo"):
            value, args = (args[1] if len(args) > 1 else ""), args[2:]
        elif t.startswith("--repo="):
            value, args = t.split("=", 1)[1], args[1:]
        elif t.startswith("-R") and len(t) > 2:
            value, args = t[2:], args[1:]
        elif t == "--version" and len(args) == 1:
            return GhVerdict("allow", "gh --version", what="gh --version")
        else:
            return _deny(f"gh option {t} before the command is not allowed")
        if not _slug_ok(value, gh):
            return _deny(f"gh -R/--repo {value!r} is not a registered repo")
        repo_opt = value
    if not args:
        return _deny("gh: name the command (gh pr view, gh api ...)")
    group = args[0]
    if group == "version" and len(args) == 1:
        return GhVerdict("allow", "gh version", what="gh version")
    if group in ("alias", "extension", "config"):
        return _deny(f"gh {group} is not allowed: it can change what gh runs")
    if group == "auth":
        if args[1:] == ["status"]:
            return GhVerdict("allow", "gh auth status", what="gh auth status")
        return _deny(
            "gh auth: only plain `gh auth status` is allowed; the login is Core's"
        )
    if group == "api":
        return _check_api(args[1:], gh, cur, scratch)
    if len(args) < 2:
        return _deny(f"`gh {group}` is not a gh command agents may run; reads: {READS}")
    key = (group, args[1])
    what = f"gh {group} {args[1]}"
    if key in pg.GH_PUBLISH:
        return _deny(f"{what}: {CORE_PUBLISHES}", publishes=True)
    if key in _READ_KEYS:
        parsed = pg.parse_options(args[2:], {**pg.COMMON_OPTIONS, **pg.GH_ALLOWED[key]})
        if isinstance(parsed, str):
            return _deny(f"{what}: {parsed} is not allowed")
        pos, opts = parsed
        for name, value in opts:
            if name in ("-R", "--repo") and not _slug_ok(_repo_opt(value), gh):
                return _deny(f"gh -R/--repo {value!r} is not a registered repo")
        for p in pos:
            m = _URL.match(p)
            if p.startswith(("http:", "https:")) and not (
                m and m[1].casefold() == "github.com" and _slug_ok(f"{m[2]}/{m[3]}", gh)
            ):
                return _deny(f"{what}: {p!r} is not a URL of a registered repo")
            if key == ("repo", "view") and not m and not _slug_ok(p, gh):
                return _deny(f"gh repo view: {p!r} is not a registered repo")
        target = repo_opt or gh.repo_slug
        return GhVerdict("allow", what, what=what, target=target)
    if key not in (("pr", "comment"), ("pr", "edit"), ("run", "rerun")):
        return _deny(
            f"`{what}` is not a gh command agents may run; reads: {READS}"
            + (f"; writes {ACTS}" if gh.level == "act" else "")
            + ". Core publishes: never push, create or merge PRs"
        )
    if gh.level != "act":
        return _deny(f"{what} is a write: this run may only read GitHub ({READS})")
    pr = gh.own_pr
    if pr is None:
        return _deny(f"{what}: {NO_PR_YET}")
    if repo_opt is not None and not _own_slug(repo_opt, gh):
        return _deny(f"{what}: -R must be this task's repo {pr.slug}")
    if key == ("run", "rerun"):
        parsed = pg.parse_options(args[2:], {**pg.COMMON_OPTIONS, **_RUN_RERUN})
        if isinstance(parsed, str):
            return _deny(f"{what}: {parsed} is not allowed")
        pos, opts = parsed
        for name, value in opts:
            if name in ("-R", "--repo") and not _own_slug(_repo_opt(value), gh):
                return _deny(f"{what}: -R must be this task's repo {pr.slug}")
            if name in ("-j", "--job") and not _repo_opt(value).isdigit():
                return _deny(f"{what}: --job takes a job id")
        if len(pos) != 1 or not pos[0].isdigit():
            return _deny(f"{what} takes one run id (gh run rerun <id> [--failed])")
        return GhVerdict(
            "allow", what, write=True, check=("run", pos[0]), what=what,
            target=f"run {pos[0]}",
        )  # fmt: skip
    table = _PR_COMMENT if key == ("pr", "comment") else _PR_EDIT
    parsed = pg.parse_options(args[2:], {**pg.COMMON_OPTIONS, **table})
    if isinstance(parsed, str):
        return _deny(
            f"{what}: {parsed} is not allowed"
            + ("; gh pr edit changes only the title, body and labels"
               if key == ("pr", "edit") else "")
        )  # fmt: skip
    pos, opts = parsed
    for name, value in opts:
        if name in ("-R", "--repo") and not _own_slug(_repo_opt(value), gh):
            return _deny(f"{what}: -R must be this task's repo {pr.slug}")
        if name in ("-F", "--body-file") and not _file_ok(
            _repo_opt(value), cur, scratch
        ):
            return _deny(
                f"{what}: --body-file must be a file inside the task's worktree or"
                " the run's scratch dir"
            )
    pinned_form = f"`{what} {pr.number} -R {pr.slug} ...`"
    if len(pos) != 1 or not _is_own(pos[0], gh):
        return _deny(
            f"{what} may only change this task's own PR #{pr.number} (name it:"
            f" {pinned_form}), not {' '.join(pos) or 'the current branch'}"
        )
    # correction p2: gh picks the repo of a bare number or branch from the
    # shell's cwd (its remotes, gh-resolved, set-default), which can move:
    # the line must name the own repo itself (-R <slug>, or the PR's URL)
    named = [repo_opt, *(v for n, v in opts if n in ("-R", "--repo"))]
    pinned = (
        any(v is not None and v.casefold() == pr.slug.casefold() for v in named)
        or _URL_PR.fullmatch(pos[0]) is not None
    )
    if not pinned:
        return _deny(
            f"{what}: name this task's repo, not just the PR: {pinned_form} (or"
            f" the URL https://github.com/{pr.slug}/pull/{pr.number})"
        )
    return GhVerdict(
        "allow", what, write=True, what=what, target=f"{pr.slug}#{pr.number}"
    )


_URL_PR = re.compile(r"https://github\.com/[^/]+/[^/]+/pull/\d+/?")


def _is_own(ref: str, gh: "GhAccess") -> bool:
    pr = gh.own_pr
    if pr is None:
        return False
    if ref.lstrip("#").isdigit():
        return int(ref.lstrip("#")) == pr.number
    m = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)/?", ref)
    if m:
        return m[1].casefold() == pr.slug.casefold() and int(m[2]) == pr.number
    return pr.head_ref is not None and ref == pr.head_ref


# --- gh api ----------------------------------------------------------------------


def _check_api(
    args: list[str], gh: "GhAccess", cur: Path | None, scratch: tuple[Path, ...]
) -> GhVerdict:
    allowed = dict.fromkeys(pg.API_VALUED, _V) | dict.fromkeys(pg.API_BOOL, _B)
    parsed = pg.parse_options(args, allowed)
    if isinstance(parsed, str):
        return _deny(f"gh api: {parsed} is not allowed")
    pos, opts = parsed
    if len(pos) != 1:
        return _deny("gh api takes exactly one endpoint")
    endpoint = pos[0].lstrip("/")
    path = endpoint.split("?", 1)[0]
    method: str | None = None
    fields: list[tuple[str, str]] = []
    for name, value in opts:
        value = value or ""
        if name in ("-X", "--method"):
            method = value.upper()
        elif name == "--hostname":
            return _deny("gh api --hostname is not allowed: github.com only")
        elif name == "--input":
            return _deny("gh api --input is not allowed")
        elif name in ("-H", "--header") and "method" in value.lower():
            return _deny("gh api: a method-override header is not allowed")
        elif name in pg.API_FIELDS:
            fields.append((name, value))
    if path == "graphql":
        return _graphql(fields, method, gh, cur, scratch)
    m = re.fullmatch(r"repos/([^/]+)/([^/]+)(/.*)?", path)
    if not m:
        return _deny(f"gh api {path!r}: only repos/<registered repo>/... and graphql")
    slug, rest = f"{m[1]}/{m[2]}", m[3] or ""
    if not _slug_ok(slug, gh):
        return _deny(f"gh api: {slug} is not a registered repo")
    if method is None:
        method = "POST" if fields else "GET"  # gh's own default
    for name, value in fields:
        val = value.partition("=")[2]
        if (
            name in ("-F", "--field")
            and val.startswith("@")
            and not _file_ok(val[1:], cur, scratch)
        ):
            return _deny("gh api: a @file field must be inside the task's worktree")
    if method == "GET":
        return GhVerdict("allow", "gh api GET", what="gh api GET", target=slug)
    if _PUBLISH_API.match(rest):
        return _deny(f"gh api {method} {path}: {CORE_PUBLISHES}", publishes=True)
    if gh.level != "act":
        return _deny(f"gh api {method} is a write: this run may only read GitHub")
    pr = gh.own_pr
    if pr is None:
        return _deny(f"gh api {method}: {NO_PR_YET}")
    reply = re.fullmatch(r"/pulls/(\d+)/comments/(\d+)/replies", rest)
    comment = re.fullmatch(r"/issues/(\d+)/comments", rest)
    hit = reply or comment
    if method != "POST" or hit is None or not _own_slug(slug, gh):
        return _deny(
            f"gh api {method} {path} is not allowed; writes: POST"
            f" repos/{pr.slug}/pulls/{pr.number}/comments/<id>/replies or"
            f" repos/{pr.slug}/issues/{pr.number}/comments (body only)"
        )
    if int(hit[1]) != pr.number:
        return _deny(f"gh api: #{hit[1]} is not this task's own PR #{pr.number}")
    keys = [value.partition("=")[0] for _, value in fields]
    if keys != ["body"]:
        return _deny("gh api comment: exactly one field, body")
    what = "gh api reply" if reply else "gh api comment"
    return GhVerdict(
        "allow", what, write=True, what=what, target=f"{pr.slug}#{pr.number}"
    )


def api_publishes(command: Any) -> bool:
    """A readable line whose `gh api` part writes to a merge or ref endpoint
    (`-X PUT .../pulls/N/merge`, a POST to `.../git/refs`, `.../merges`,
    `.../pulls`): a publish by API (policy.publishes)."""
    if not isinstance(command, str):
        return False
    segments = split_commands(pg.heredoc_messages(command)[0])
    for seg in segments or ():
        run = unwrap(seg)
        words = run[0] if run else []
        if len(words) < 2 or pg.program(words[0]) != "gh" or "api" not in words[1:3]:
            continue
        args = words[words.index("api", 1) + 1 :]
        allowed = dict.fromkeys(pg.API_VALUED, _V) | dict.fromkeys(pg.API_BOOL, _B)
        parsed = pg.parse_options(args, allowed)
        if isinstance(parsed, str) or len(parsed[0]) != 1:
            continue
        pos, opts = parsed
        method = next(
            ((v or "").upper() for n, v in opts if n in ("-X", "--method")), None
        )
        fields = any(n in pg.API_FIELDS or n == "--input" for n, _ in opts)
        method = method or ("POST" if fields else "GET")
        m = re.fullmatch(r"/?repos/[^/]+/[^/]+(/[^?]*)?(?:\?.*)?", pos[0])
        if method != "GET" and m and _PUBLISH_API.match(m[1] or ""):
            return True
    return False


# --- graphql -----------------------------------------------------------------------

_GQL_PUNCT = "!$&()[]{}:=@|"


def _gql_tokens(doc: str) -> list[tuple[str, str]] | None:
    """GraphQL tokens: ("name", x), ("str", value), ("num", x), ("p", ch),
    ("spread", "..."); comments and commas dropped. None on anything else."""
    out: list[tuple[str, str]] = []
    i, n = 0, len(doc)
    while i < n:
        ch = doc[i]
        if ch in " \t\r\n,﻿":
            i += 1
        elif ch == "#":
            while i < n and doc[i] not in "\r\n":
                i += 1
        elif doc.startswith('"""', i):
            j = doc.find('"""', i + 3)
            while j != -1 and doc[j - 1] == "\\":
                j = doc.find('"""', j + 3)
            if j == -1:
                return None
            out.append(("str", doc[i + 3 : j]))
            i = j + 3
        elif ch == '"':
            j, buf = i + 1, ""
            while j < n and doc[j] != '"':
                if doc[j] in "\r\n":
                    return None
                if doc[j] == "\\" and j + 1 < n:
                    buf += doc[j : j + 2]
                    j += 2
                    continue
                buf += doc[j]
                j += 1
            if j >= n:
                return None
            out.append(("str", buf))
            i = j + 1
        elif doc.startswith("...", i):
            out.append(("spread", "..."))
            i += 3
        elif ch in _GQL_PUNCT:
            out.append(("p", ch))
            i += 1
        elif ch.isalpha() or ch == "_":
            j = i
            while j < n and (doc[j].isalnum() or doc[j] == "_"):
                j += 1
            out.append(("name", doc[i:j]))
            i = j
        elif ch.isdigit() or ch == "-":
            j = i + 1
            while j < n and (doc[j].isalnum() or doc[j] in ".+-"):
                j += 1
            out.append(("num", doc[i:j]))
            i = j
        else:
            return None
    return out


def _balanced(toks: list[tuple[str, str]], i: int, open_: str, close: str) -> int:
    """The index after the group opened at toks[i] (== open_), or -1."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j] == ("p", open_):
            depth += 1
        elif toks[j] == ("p", close):
            depth -= 1
            if depth == 0:
                return j + 1
    return -1


def _graphql(
    fields: list[tuple[str, str]],
    method: str | None,
    gh: "GhAccess",
    cur: Path | None,
    scratch: tuple[Path, ...],
) -> GhVerdict:
    if method not in (None, "POST"):
        return _deny("gh api graphql takes no -X")
    query: str | None = None
    variables: dict[str, str] = {}
    # correction p1: gh applies every -f before every -F, so for a key given
    # twice the value Core would read is not the one gh sends: never allowed
    keys = [value.partition("=")[0] for _, value in fields]
    if dupes := sorted({k for k in keys if keys.count(k) > 1}):
        return _deny(
            f"gh api graphql: field {dupes[0]!r} is given more than once; give"
            " each field once"
        )
    for name, value in fields:
        key, _, val = value.partition("=")
        if key == "query":
            if name in ("-F", "--field") and val.startswith("@"):
                return _deny(
                    "gh api graphql: a query file is not allowed; pass the query"
                    " inline with -f query='...'"
                )
            if query is not None:
                return _deny("gh api graphql: one query")
            query = val
            continue
        if (
            name in ("-F", "--field")
            and val.startswith("@")
            and not _file_ok(val[1:], cur, scratch)
        ):
            return _deny("gh api: a @file field must be inside the task's worktree")
        variables[key] = val
    if query is None:
        return _deny("gh api graphql needs -f query='...'")
    toks = _gql_tokens(query)
    if toks is None or not toks:
        return _deny("gh api graphql: the query cannot be read")
    names = {t.casefold() for kind, t in toks if kind == "name"}
    if not names & {"mutation", "subscription"}:
        return GhVerdict(
            "allow", "gh api graphql query", what="gh api graphql query",
            target=gh.repo_slug,
        )  # fmt: skip
    if gh.level != "act":
        return _deny("a graphql mutation is a write: this run may only read GitHub")
    if gh.own_pr is None:
        return _deny(f"gh api graphql mutation: {NO_PR_YET}")
    got = _thread_mutation(toks, variables)
    if isinstance(got, str):
        return _deny(f"gh api graphql: {got}")
    field, thread = got
    return GhVerdict(
        "allow", f"gh api graphql {field}", write=True, check=("thread", thread),
        what=f"gh api graphql {field}", target=f"thread {thread}",
    )  # fmt: skip


def _thread_mutation(
    toks: list[tuple[str, str]], variables: dict[str, str]
) -> tuple[str, str] | str:
    """(field, thread id) for exactly `mutation [Name] [(vars)] { field(args)
    [{...}] }` with one field of THREAD_MUTATIONS; a reason otherwise."""
    bad = "only one resolveReviewThread, unresolveReviewThread or"
    bad += " addPullRequestReviewThreadReply mutation, no alias or fragment"
    if any(k == "spread" for k, _ in toks) or any(
        k == "name" and t == "fragment" for k, t in toks
    ):
        return bad
    i = 0
    if toks[i] != ("name", "mutation"):
        return bad
    i += 1
    if i < len(toks) and toks[i][0] == "name":
        i += 1
    if i < len(toks) and toks[i] == ("p", "("):
        i = _balanced(toks, i, "(", ")")
        if i < 0:
            return bad
    if i >= len(toks) or toks[i] != ("p", "{"):
        return bad
    end = _balanced(toks, i, "{", "}")
    if end != len(toks):
        return bad
    i += 1
    if i + 1 >= len(toks) or toks[i][0] != "name" or toks[i + 1] == ("p", ":"):
        return bad
    field = toks[i][1]
    if field not in THREAD_MUTATIONS:
        return bad
    i += 1
    if toks[i] != ("p", "("):
        return bad
    args_end = _balanced(toks, i, "(", ")")
    if args_end < 0:
        return bad
    args = toks[i:args_end]
    i = args_end
    if i < len(toks) and toks[i] == ("p", "{"):
        i = _balanced(toks, i, "{", "}")
        if i < 0:
            return bad
    if i != len(toks) - 1:  # only the operation's closing brace is left
        return bad
    ids: list[str] = []
    for j, (kind, text) in enumerate(args):
        if (
            kind == "name"
            and text in _THREAD_KEYS
            and args[j + 1 : j + 2] == [("p", ":")]
        ):
            val = args[j + 2 : j + 4]
            if val[:1] and val[0][0] == "str":
                ids.append(val[0][1])
            elif len(val) == 2 and val[0] == ("p", "$") and val[1][0] == "name":
                if val[1][1] not in variables:
                    return f"the thread id variable ${val[1][1]} is not given (-f)"
                ids.append(variables[val[1][1]])
            else:
                return "the thread id must be a string or a variable"
    if len(ids) != 1:
        return "name exactly one review thread (threadId)"
    return field, ids[0]


# --- token reads ------------------------------------------------------------------

_GH_DIR_VAR = re.compile(r"\$\{?GH_CONFIG_DIR\b")
_AUTH_TOKEN = re.compile(r"(?<![\w-])auth\s+token(?![\w-])")
_AUTH_STATUS = re.compile(r"(?<![\w-])auth\s+status(?![\w-])([^;&|\n]*)")


def _secret_texts(gh: "GhAccess") -> list[str]:
    out: list[str] = []
    home = str(Path.home())
    for p in gh.secret_paths:
        text = str(p)
        out.append(text)
        if text.startswith(home + os.sep):
            out.append("~" + text[len(home) :])
            out.append("$HOME" + text[len(home) :])
            out.append("${HOME}" + text[len(home) :])
    return out


def reads_secret(command: Any, gh: "GhAccess") -> bool:
    """A Bash line that names the gh login: its dir (as given, resolved or
    home-relative), $GH_CONFIG_DIR, hosts.yml, `gh auth token`, or
    `gh auth status` with -t/--show-token."""
    if not isinstance(command, str):
        return False
    plain = re.sub(r"[\\'\"]", "", command)
    low = plain.casefold()
    for text in _secret_texts(gh):
        if re.search(re.escape(text.casefold()) + r"(?![\w.-])", low):
            return True
    # the variable's expansion (the bare name is fine: source code says it)
    if _GH_DIR_VAR.search(command) or "hosts.yml" in low or "hosts.yaml" in low:
        return True
    if _AUTH_TOKEN.search(low) or "--show-token" in low:
        return True
    for m in _AUTH_STATUS.finditer(low):
        for word in m[1].split():
            if re.fullmatch(r"-[a-z]*t[a-z]*", word):
                return True
    return False


def tool_reads_secret(
    tool_name: str, tool_input: Any, gh: "GhAccess", cwd: Path | None
) -> bool:
    """A file tool call (Read, Grep, Glob, Edit, Write, NotebookEdit, ...)
    whose path or pattern base resolves into the gh dir, or names
    hosts.yml."""
    if tool_name == "Bash" or not isinstance(tool_input, dict):
        return False
    roots = []
    for p in gh.secret_paths:
        roots.append(Path(os.path.normpath(p)))
        with contextlib.suppress(OSError, RuntimeError):
            roots.append(p.resolve())
    for key in (*PATH_KEYS, *PATTERN_KEYS):
        raw = tool_input.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        if "hosts.yml" in raw.casefold() or "hosts.yaml" in raw.casefold():
            return True
        try:
            expanded = os.path.expanduser(raw)
            base = Path(expanded)
            if not base.is_absolute():
                if cwd is None:
                    continue
                base = cwd / base
            lexical = Path(os.path.normpath(base))
            # a pattern's base: the part before its first glob character
            parts = []
            for part in lexical.parts:
                if set(part) & set("*?[{"):
                    break
                parts.append(part)
            candidates = [lexical, Path(*parts) if parts else lexical]
            candidates += [c.resolve() for c in list(candidates)]
        except (OSError, ValueError, RuntimeError):
            return True  # fail closed
        for c in candidates:
            for root in roots:
                cf, rf = str(c).casefold(), str(root).casefold()
                if cf == rf or cf.startswith(rf.rstrip(os.sep) + os.sep):
                    return True
                # a search rooted above the gh dir walks into it
                if (
                    tool_name in ("Glob", "Grep")
                    and key == "path"
                    and rf.startswith(cf.rstrip(os.sep) + os.sep)
                ):
                    return True
    return False


def unwrap_codex(command: str) -> str:
    """A Codex approval's command without its `bash -lc '...'` wrapper
    (exactly that shape, a bare or system-path shell), else unchanged."""
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    shells = {
        f"{d}{n}" for n in ("bash", "sh", "zsh") for d in ("", "/bin/", "/usr/bin/")
    }
    if len(words) == 3 and words[0] in shells and words[1] in ("-c", "-lc"):
        return words[2]
    return command
