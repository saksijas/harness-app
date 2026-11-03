"""MCP server pins (M4S Task 12; spec §6, S13; audit 4a, 4b).

A repo's MCP server loads into a run only when the repo allows MCP
(`allow_mcp`) and the server matches its pin. A pin is (repo, runtime, name)
with:
- `definition_sha256` over the canonical JSON of the server's definition:
  transport, command, args, url, cwd, the env and header KEYS, and (Codex)
  every other key of its table;
- `env_sha256` over its env and header VALUES, which are never stored, so a
  secret in a repo's `.mcp.json` never lands in the database in clear;
- `command_path` and `command_sha256` (stdio servers);
- `file_args`: each argument naming an existing regular file, with its
  sha256 (also the value of `--opt=path`, and a path relative to the server's
  working directory).

What can be pinned (`hash_files`): an absolute command outside every
agent-writable directory (`forbidden_roots`: the worktree root, every repo,
every account dir, /tmp, /var/tmp, /dev/shm, the worker homes, ~/.cache),
directly or through a symlink, readable by the daemon user; never a launcher
that downloads or looks up code at run time (npx, uvx, pipx, bunx, ...,
also inside `sh -c`), whose content no hash can cover. URL servers are
pinned by their definition.

Pins are set by the operator (`switchboard repo mcp-pin`, repo_cli.py) from
the repo's default branch, never from a worktree, and checked at every start
and resume against the run's own worktree and the files on disk (`verify`).
A re-pin supersedes the old row (`superseded_at`); nothing is ever deleted.
Accepted (spec R9): a pinned binary may load plugins or config from
elsewhere; only the command and its file arguments are hashed.
"""

import contextlib
import hashlib
import json
import os
import pwd
import re  # M4S final fix D
import stat
import tomllib
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from switchboard.core.store import checkpoint_passive, new_id
from switchboard.runtimes.base import RunRefused

if TYPE_CHECKING:
    import sqlite3

    from switchboard.config import Config, RepoConfig
    from switchboard.core.service import Core

RUNTIMES = ("claude", "codex")
# runtimes/worker_tools.SERVER: Switchboard's in-process server for Claude.
# P2c Task 2: it serves `request_agent` too, so a repo server of this name
# would shadow both worker tools (still refused by the name alone).
RESERVED_NAMES = frozenset({"switchboard_worker"})
# Launchers that download (or resolve) code at run time: what runs is not
# what was hashed. Refused as the command, as the command's real name behind
# a symlink, and as any word of any argument (`sh -c "npx -y x"`).
LAUNCHERS = frozenset(
    {
        "npx",
        "pnpx",
        "npm",
        "pnpm",
        "yarn",
        "bunx",
        "bun",
        "uvx",
        "uv",
        "pipx",
        "pip",
        "pip3",
        "docker",
        "podman",
        "deno",
    }
)
# As the command only: runs whatever PATH finds first.
INDIRECT = frozenset({"env"})
LAUNCHER_FIX = "pin an installed server binary, not a launcher that downloads code"
# M4S final fix D (review Important 4): an interpreter runs whatever its
# arguments name, and a stdio server starts outside the sandbox. `python3 -m
# srv`, `-c "import srv"` and `node --require ./run` pinned with no file
# argument and then imported builder code from the worktree. An interpreter
# pins only when it runs an absolute script outside every agent-writable
# directory (hashed as a file argument), with nothing before the script but
# the few flags below (no -m/-c/-e/--require/-r/--import/--eval/...). A
# wrapper that runs another command (`nice`, `timeout`, ...) never pins, and
# neither do env keys that load code. A server starts in FIXED_CWD (Claude:
# to_sdk's wrapper; Codex: the thread's cwd override), never in the worktree.
INDIRECT = INDIRECT | frozenset(
    {
        "nice", "nohup", "timeout", "stdbuf", "xargs", "sudo", "doas", "su",
        "runuser", "time", "caffeinate", "arch", "setsid", "chrt", "ionice",
        "taskset", "flock", "unbuffer", "script", "busybox", "exec", "command",
        "builtin", "chroot", "unshare", "nsenter", "firejail", "bwrap",
        "sandbox-exec", "open", "launchctl", "watch", "parallel", "strace",
        "ltrace", "gdb", "lldb", "valgrind", "rlwrap", "proxychains",
        "proxychains4", "torsocks", "tini", "dumb-init", "chpst", "setpriv",
        "prlimit", "numactl", "faketime", "fakeroot", "eatmydata", "ccache",
        "systemd-run", "make", "gmake", "just", "rake", "cargo", "go",
        "gradle", "gradlew", "mvn", "mvnw", "dotnet", "swift", "poetry",
        "pdm", "hatch", "pipenv", "conda", "mamba", "micromamba", "rye", "pixi",
    }
)  # fmt: skip
# name pattern -> family (the flags allowed before the script).
INTERPRETERS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rx), family)
    for rx, family in (
        (r"(?:python|pythonw|pypy)[0-9.]*[tdm]?", "python"),
        (r"(?:node|nodejs)[0-9.]*|tsx|ts-node|ts-node-esm", "node"),
        (r"(?:sh|bash|zsh|dash|ksh|mksh|ash|yash|rbash|fish|csh|tcsh)", "shell"),
        (r"(?:ruby|jruby|truffleruby)[0-9.]*|irb", "ruby"),
        (r"perl[0-9.]*", "perl"),
        (r"(?:java|jshell|kotlin|scala|groovy|clojure|jbang)[0-9.]*", "java"),
        (r"php[0-9.]*(?:-cgi)?|lua[0-9.]*|luajit|rscript|r|julia|tclsh[0-9.]*"
         r"|wish[0-9.]*|expect|osascript|(?:g|m|n)?awk|sed|pwsh|powershell"
         r"|nu|elvish|xonsh|guile|racket|sbcl|ocaml|erl|escript|elixir|iex"
         r"|swipl|gawk", "other"),
    )
)  # fmt: skip
# Flags allowed before the script, per family (exact tokens); anything else
# that starts with "-" or "@" before it is refused (fail closed).
INTERPRETER_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-B", "-E", "-I", "-O", "-OO", "-P", "-q", "-s", "-S",
                         "-u", "-b", "-bb", "-d", "-R", "-v", "--"}),
    "node": frozenset({"--no-warnings", "--enable-source-maps", "--no-deprecation",
                       "--trace-warnings", "--trace-uncaught", "--"}),
    "shell": frozenset({"-e", "-u", "-eu", "-ue", "-x", "-f", "--norc",
                        "--noprofile", "--"}),
    "ruby": frozenset({"-w", "-W", "--disable-gems", "--"}),
    "perl": frozenset({"-w", "-W", "-T", "-t", "--"}),
    "java": frozenset(),
    "other": frozenset({"--"}),
}  # fmt: skip
_JAVA_MEM = re.compile(r"-Xm[sx][0-9]+[kKmMgG]?|-Xss[0-9]+[kKmMgG]?")
_NODE_HEAP = re.compile(r"--max-old-space-size=[0-9]+")
# Env keys that make a program load code from elsewhere (a relative value
# resolves in the server's cwd): never pinnable, for any stdio server.
CODE_ENV = frozenset(
    {
        "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONUSERBASE",
        "PYTHONINSPECT", "PYTHONEXECUTABLE", "PYTHONPLATLIBDIR",
        "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE",
        "PERL5LIB", "PERLLIB", "PERL5OPT", "PERL5DB", "RUBYLIB", "RUBYOPT",
        "GEM_HOME", "GEM_PATH", "BASH_ENV", "ENV", "ZDOTDIR",
        "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
        "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    }
)  # fmt: skip
CODE_ENV_PREFIXES = ("DYLD_", "BASH_FUNC_", "LD_")
# Where every pinned stdio server starts: fixed, never a worktree.
FIXED_CWD = "/"
# Claude's stdio config has no cwd key: to_sdk starts the server through
# /bin/sh with a fixed script; the command and its arguments stay
# positional parameters (never parsed by the shell).
CWD_SHELL = "/bin/sh"
CWD_SCRIPT = f'cd {FIXED_CWD} || exit 126; exec "$@"'
CWD_ARGV0 = "switchboard-mcp"
# end M4S final fix D
# Agent-writable on every host (tests replace this; Linux pytest temp dirs
# live under /tmp).
FIXED_ROOTS: tuple[Path, ...] = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))
MAX_FILE = 256 * 1024  # .mcp.json / .codex/config.toml (agent_setup.MAX_FILE)
MAX_SERVERS = 64
MAX_SHOWN = 80  # characters of a repo-written name in a message
CLAUDE_FILE = ".mcp.json"
CODEX_FILE = ".codex/config.toml"
CLAUDE_KEYS = frozenset({"type", "command", "args", "env", "url", "headers"})
# Codex keys with their own ServerDef field; any other key of a server's
# table is part of its definition as canonical JSON (`extra`).
CODEX_FIELDS = frozenset({"command", "args", "env", "cwd", "url", "http_headers"})


class PinProblem(ValueError):
    """A server that cannot be pinned (or checked); the text names it."""


class McpRefused(RunRefused):
    """A run's start or resume is refused: an MCP server is not pinned or
    differs from its pin. RunManager fails the run with `error_kind` "mcp"
    and the message (reason, then "Fix: ..." with the re-pin command), on
    start and on resume (Task 11's RunRefused mapping)."""

    error_kind = "mcp"


@dataclass(frozen=True)
class ServerDef:
    name: str
    transport: Literal["stdio", "http", "sse"]
    command: str | None
    args: tuple[str, ...]
    url: str | None
    env: dict[str, str]
    cwd: str | None
    headers: dict[str, str] = field(default_factory=dict)  # values like env's
    extra: tuple[tuple[str, str], ...] = ()  # (key, canonical JSON), Codex only


@dataclass(frozen=True)
class Pin:
    id: str
    repo: str
    runtime: str
    name: str
    definition_sha256: str
    definition_json: str
    env_sha256: str | None
    command_path: str | None
    command_sha256: str | None
    file_args: tuple[dict[str, str], ...]  # {"path", "sha256"}, by path
    pinned_by: str
    pinned_at: str

    @classmethod
    def from_row(cls, row: "sqlite3.Row") -> "Pin":
        return cls(
            id=row["id"],
            repo=row["repo"],
            runtime=row["runtime"],
            name=row["name"],
            definition_sha256=row["definition_sha256"],
            definition_json=row["definition_json"],
            env_sha256=row["env_sha256"],
            command_path=row["command_path"],
            command_sha256=row["command_sha256"],
            file_args=tuple(json.loads(row["file_args_json"])),
            pinned_by=row["pinned_by"],
            pinned_at=row["pinned_at"],
        )


@dataclass(frozen=True)
class PinSet:
    """What a run checks its servers against (RunSpec.mcp_pins): the repo's
    live pins for the run's runtime and the roots no pinned file may live
    under. Read by RunManager._spec at every start and resume."""

    repo: str
    runtime: str
    pins: tuple[Pin, ...] = ()
    roots: tuple[Path, ...] = ()

    def by_name(self) -> dict[str, Pin]:
        return {p.name: p for p in self.pins}


def q(text: str) -> str:
    """A repo-written name for a message or a terminal: JSON-quoted (control
    and bidi characters escaped) and cut."""
    shown = text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "..."
    return json.dumps(shown)


# --- reading definitions ----------------------------------------------------


def _regular_or_close(fd: int, problem: Exception) -> None:
    """Raise `problem` (closing `fd`) unless `fd` is a regular file: a
    directory, FIFO or device is never read."""
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except BaseException:
        os.close(fd)
        raise
    if not regular:
        os.close(fd)
        raise problem


def _read_capped(path: Path, what: str) -> str | None:
    """`path`'s text, None when it does not exist. ValueError when it is not
    a regular file, is larger than MAX_FILE or is not UTF-8. Never blocks on
    a FIFO (O_NONBLOCK, then fstat)."""
    if not os.path.lexists(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"{what} cannot be read ({exc.strerror or exc})") from exc
    _regular_or_close(fd, ValueError(f"{what} is not a regular file"))
    with os.fdopen(fd, "rb") as fh:
        if os.fstat(fh.fileno()).st_size > MAX_FILE:
            raise ValueError(f"{what} is larger than {MAX_FILE // 1024} KB")
        data = fh.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError(f"{what} is larger than {MAX_FILE // 1024} KB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{what} is not UTF-8 text") from exc


def _strs(value: Any, label: str, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{label}: {what} must be a list of strings")
    return tuple(value)


def _str_map(value: Any, label: str, what: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError(f"{label}: {what} must map names to strings")
    return dict(value)


def _cap(servers: dict[Any, Any], where: str) -> None:
    if len(servers) > MAX_SERVERS:
        raise ValueError(f"{where} defines more than {MAX_SERVERS} MCP servers")


def _claude_def(name: str, raw: Any, where: str) -> ServerDef:
    label = f"{where}: server {q(name)}"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} is not an object")
    for key in raw:
        if key not in CLAUDE_KEYS:
            raise ValueError(f"{label} has an unknown key {q(str(key))}")
    kind = raw.get("type")
    if kind is None:
        if "command" in raw and "url" in raw:
            raise ValueError(f"{label} has both a command and a url")
        if "url" in raw:
            raise ValueError(f"{label} has a url but no type (http or sse)")
        if "command" not in raw:
            raise ValueError(f"{label} has neither a command nor a url")
        kind = "stdio"
    if kind not in ("stdio", "http", "sse"):
        raise ValueError(f"{label} has an unknown type")
    if kind == "stdio":
        if "url" in raw or "headers" in raw:
            raise ValueError(f"{label} is a stdio server with a url or headers")
        command = raw.get("command")
        if not isinstance(command, str) or not command:
            raise ValueError(f"{label} has no command")
        return ServerDef(
            name=name,
            transport="stdio",
            command=command,
            args=_strs(raw.get("args", []), label, "args"),
            url=None,
            env=_str_map(raw.get("env", {}), label, "env"),
            cwd=None,
        )
    if any(k in raw for k in ("command", "args", "env")):
        raise ValueError(f"{label} is a {kind} server with a command")
    url = raw.get("url")
    if not isinstance(url, str) or not url:
        raise ValueError(f"{label} has no url")
    return ServerDef(
        name=name,
        transport=kind,
        command=None,
        args=(),
        url=url,
        env={},
        cwd=None,
        headers=_str_map(raw.get("headers", {}), label, "headers"),
    )


def parse_claude_defs(data: Any, where: str = CLAUDE_FILE) -> list[ServerDef]:
    """A parsed `.mcp.json` -> its servers. Strict: ValueError naming any
    shape Claude Code's format does not have (fails closed)."""
    if not isinstance(data, dict):
        raise ValueError(f"{where} is not a JSON object")
    for key in data:
        if key != "mcpServers":
            raise ValueError(f"{where} has an unknown top-level key {q(str(key))}")
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{where}: mcpServers is not an object")
    _cap(servers, where)
    return [_claude_def(str(name), raw, where) for name, raw in servers.items()]


def parse_claude_text(text: str, where: str = CLAUDE_FILE) -> list[ServerDef]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{where} is not valid JSON") from exc
    return parse_claude_defs(data, where)


def read_claude_defs(root: Path) -> list[ServerDef]:
    """`<root>/.mcp.json`'s servers ([] without the file). Blocking file IO."""
    text = _read_capped(root / CLAUDE_FILE, CLAUDE_FILE)
    return [] if text is None else parse_claude_text(text)


def codex_def(name: str, raw: Any) -> ServerDef:
    """One `mcp_servers` table of Codex's config (TOML or config/read)."""
    label = f"Codex MCP server {q(name)}"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} is not a table")
    command, url = raw.get("command"), raw.get("url")
    if (command is None) == (url is None):
        raise ValueError(f"{label} needs exactly one of command and url")
    for key, value in (("command", command), ("url", url)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"{label}: {key} must be a string")
    cwd = raw.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError(f"{label}: cwd must be a string")
    extra: list[tuple[str, str]] = []
    for key in sorted(str(k) for k in raw):
        if key in CODEX_FIELDS:
            continue
        try:
            extra.append((key, _canon(raw[key])))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}: {q(key)} cannot be pinned") from exc
    return ServerDef(
        name=name,
        transport="stdio" if command is not None else "http",
        command=command,
        args=_strs(raw.get("args", []), label, "args"),
        url=url,
        env=_str_map(raw.get("env", {}), label, "env"),
        cwd=cwd,
        headers=_str_map(raw.get("http_headers", {}), label, "http_headers"),
        extra=tuple(extra),
    )


def parse_codex_toml(text: str, where: str = CODEX_FILE) -> list[ServerDef]:
    """The `mcp_servers` table of a Codex config.toml, nothing else."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{where} is not valid TOML ({exc})") from exc
    servers = data.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{where}: mcp_servers is not a table")
    _cap(servers, where)
    return [codex_def(str(name), raw) for name, raw in servers.items()]


def read_codex_defs(
    config_read: Any,
    *,
    layers: Collection[str],
    names: Collection[str] | None = None,
) -> list[ServerDef]:
    """The servers `config/read` shows in layers of the given types (only
    `names`, when given). A server defined in two such layers is a
    ValueError: Codex merges the tables, so neither alone is what runs."""
    raw_layers = config_read.get("layers") if isinstance(config_read, dict) else None
    if not isinstance(raw_layers, list):
        raise ValueError("config/read returned no layers")
    found: dict[str, ServerDef] = {}
    for layer in raw_layers:
        source = layer.get("name") if isinstance(layer, dict) else None
        kind = source.get("type") if isinstance(source, dict) else None
        if not isinstance(kind, str) or kind not in layers:
            continue
        config = layer.get("config") or {}
        if not isinstance(config, dict):
            raise ValueError(f"config/read returned a malformed {kind} layer")
        servers = config.get("mcp_servers") or {}
        if not isinstance(servers, dict):
            raise ValueError(f"config/read returned a malformed {kind} layer")
        for server, raw in servers.items():
            server = str(server)
            if names is not None and server not in names:
                continue
            if server in found:
                raise ValueError(
                    f"MCP server {q(server)} is defined in more than one Codex "
                    "config layer"
                )
            found[server] = codex_def(server, raw)
    return list(found.values())


def _commit(repo: "RepoConfig", rev: str) -> str:
    from switchboard.core.worktrees import WorktreeError
    from switchboard.workflow import gitops

    if not rev or rev.startswith("-"):
        raise ValueError(f"not a revision: {rev!r}")
    try:
        out = gitops._read(
            repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"
        )
        return gitops._sha(out)
    except (WorktreeError, ValueError) as exc:
        raise ValueError(f"repo {repo.alias} has no commit {rev}") from exc


def default_rev(repo: "RepoConfig") -> tuple[str, str]:
    """(ref, commit SHA) of the repo's default branch: the remote-tracking
    ref when there is one (what was merged), else the local branch."""
    from switchboard.workflow import gitops

    branch = gitops._branch(repo.default_branch)
    for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
        try:
            return ref, _commit(repo, ref)
        except ValueError:
            continue
    raise ValueError(
        f"repo {repo.alias} has no {branch} branch (neither refs/remotes/origin/"
        f"{branch} nor refs/heads/{branch})"
    )


def _text_at(repo: "RepoConfig", rev: str, path: str) -> str | None:
    from switchboard.workflow import gitops

    sha = _commit(repo, rev)
    if not gitops.exists_at(repo, sha, path):
        return None
    text = gitops.show_at(repo, sha, path, MAX_FILE)
    if text is None:
        raise ValueError(
            f"{path} at {sha[:12]} is not a UTF-8 text file under {MAX_FILE // 1024} KB"
        )
    return text


def read_claude_defs_at(repo: "RepoConfig", rev: str) -> list[ServerDef]:
    """`.mcp.json` at `rev` (`git cat-file`, never the worktree)."""
    text = _text_at(repo, rev, CLAUDE_FILE)
    return [] if text is None else parse_claude_text(text, f"{CLAUDE_FILE} at {rev}")


def read_codex_defs_at(repo: "RepoConfig", rev: str) -> list[ServerDef]:
    """`.codex/config.toml`'s `mcp_servers` at `rev`."""
    text = _text_at(repo, rev, CODEX_FILE)
    return [] if text is None else parse_codex_toml(text, f"{CODEX_FILE} at {rev}")


# --- hashing ----------------------------------------------------------------


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def canonical(d: ServerDef) -> dict[str, Any]:
    """The pinned definition: env and header KEYS only, sorted."""
    return {
        "transport": d.transport,
        "command": d.command,
        "args": list(d.args),
        "url": d.url,
        "env_keys": sorted(d.env),
        "cwd": d.cwd,
        "header_keys": sorted(d.headers),
        "extra": dict(d.extra),
    }


def definition_sha256(d: ServerDef) -> str:
    return _sha_text(_canon(canonical(d)))


def env_sha256(d: ServerDef) -> str | None:
    """sha256 of the env and header values (None when there are none)."""
    if not d.env and not d.headers:
        return None
    return _sha_text(_canon({"env": d.env, "headers": d.headers}))


def forbidden_roots(config: "Config", *extra: Path) -> tuple[Path, ...]:
    """Directories an agent can write (spec §6.2): no pinned command or file
    argument may live under one. Each with its resolved form."""
    s = config.settings
    paths: list[Path] = [
        *FIXED_ROOTS,
        s.worktree_root,
        *(r.path for r in config.repos),
        *(a.config_dir for a in config.accounts),
    ]
    for user in (s.worker_user, s.codex_worker_user):
        if user:
            with contextlib.suppress(KeyError):  # doctor reports a missing user
                paths.append(Path(pwd.getpwnam(user).pw_dir))
    with contextlib.suppress(RuntimeError):
        paths.append(Path.home() / ".cache")
    paths += extra
    return _with_real(paths)


def _with_real(paths: Sequence[Path]) -> tuple[Path, ...]:
    out: list[Path] = []
    for p in paths:
        literal = Path(os.path.normpath(os.path.abspath(p)))
        out.append(literal)
        with contextlib.suppress(OSError, RuntimeError):
            out.append(literal.resolve())
    return tuple(dict.fromkeys(out))


def _under(paths: Sequence[Path], roots: Sequence[Path]) -> bool:
    return any(p.is_relative_to(r) for p in paths for r in roots)


def _real(path: Path, label: str) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise PinProblem(f"{label}: {q(str(path))} cannot be resolved") from exc


def _hash(real: Path, label: str, shown: str) -> str:
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except PermissionError as exc:
        raise PinProblem(
            f"{label}: {q(shown)} is not readable by the daemon user; make it "
            "world-readable or root-owned in /usr/local"
        ) from exc
    except OSError as exc:
        raise PinProblem(
            f"{label}: {q(shown)} cannot be read ({exc.strerror or exc})"
        ) from exc
    _regular_or_close(fd, PinProblem(f"{label}: {q(shown)} is not a regular file"))
    with os.fdopen(fd, "rb") as fh:
        digest = hashlib.sha256()
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _refuse_launcher(label: str, d: ServerDef) -> None:
    assert d.command is not None
    name = Path(d.command).name
    if name in LAUNCHERS or name in INDIRECT:
        raise PinProblem(f"{label}: {LAUNCHER_FIX} ({q(name)})")
    for arg in d.args:
        for word in arg.split():
            if Path(word).name in LAUNCHERS:
                raise PinProblem(
                    f"{label}: {LAUNCHER_FIX} ({q(word)} in its arguments)"
                )


def _candidates(arg: str) -> Iterator[str]:
    yield arg
    if arg.startswith("-") and "=" in arg:
        yield arg.split("=", 1)[1]


def _server_cwd(d: ServerDef, base: Path | None) -> Path | None:
    """UNUSED since M4S final fix D (a server starts in FIXED_CWD or its own
    absolute cwd: `_start_dir`); kept, never deleted."""
    if d.cwd is None:
        return base
    if os.path.isabs(d.cwd):
        return Path(d.cwd)
    return base / d.cwd if base is not None else None


# M4S final fix D: interpreters, code-loading env keys, the server's cwd.
INTERPRETER_FIX = (
    "an interpreter pins only to run an absolute script outside every "
    "agent-writable directory, with no -m/-c/-e/--require/-r/--import/--eval "
    "(or similar) before it"
)


def interpreter_family(name: str) -> str | None:
    """The interpreter family of a command's file name, or None."""
    low = name.lower()
    return next((fam for rx, fam in INTERPRETERS if rx.fullmatch(low)), None)


def _refuse_code_env(label: str, d: ServerDef) -> None:
    for key in d.env:
        if key in CODE_ENV or key.startswith(CODE_ENV_PREFIXES):
            raise PinProblem(
                f"{label}: its environment sets {q(key)}, which makes a program "
                "load code from elsewhere (a relative value resolves in the "
                "worktree); remove it from the server's env"
            )


def _script_index(label: str, shown: str, family: str, args: Sequence[str]) -> int:
    """The index of the script an interpreter runs; PinProblem when anything
    before it could make it run other code, or when there is none."""
    allowed = INTERPRETER_FLAGS[family]
    i = 0
    while i < len(args):
        a = args[i]
        if family == "java":
            if a == "-jar" and i + 1 < len(args):
                return i + 1
            if _JAVA_MEM.fullmatch(a):
                i += 1
                continue
        elif a == "--" and a in allowed:
            if i + 1 < len(args):
                return i + 1
            break
        elif not a.startswith(("-", "@", "+")):
            return i
        elif a in allowed or (family == "node" and _NODE_HEAP.fullmatch(a)):
            i += 1
            continue
        raise PinProblem(
            f"{label}: {q(shown)} is an interpreter and {q(a)} before its script "
            f"could make it run code from the worktree; {INTERPRETER_FIX}"
        )
    raise PinProblem(
        f"{label}: {q(shown)} is an interpreter with no script to run; "
        f"{INTERPRETER_FIX}"
    )


def _check_script(label: str, shown: str, script: str, roots: Sequence[Path]) -> None:
    if not os.path.isabs(script):
        raise PinProblem(
            f"{label}: {q(shown)} is an interpreter and its script {q(script)} "
            f"is not an absolute path (it would resolve in the worktree); "
            f"{INTERPRETER_FIX}"
        )
    path = Path(os.path.normpath(script))
    target = _real(path, label) if os.path.lexists(path) else None
    if target is not None and _under((path, target), roots):
        raise PinProblem(
            f"{label}: its script {q(script)} is inside an agent-writable directory"
        )
    if target is None or not target.is_file():
        raise PinProblem(
            f"{label}: {q(shown)} is an interpreter and its script {q(script)} "
            f"is not a regular file; {INTERPRETER_FIX}"
        )


def _start_dir(label: str, d: ServerDef, roots: Sequence[Path]) -> Path:
    """Where the server starts: its own absolute cwd (Codex) when no agent
    can write it, else FIXED_CWD. A relative cwd would resolve in the
    worktree: PinProblem."""
    if d.cwd is None:
        return Path(FIXED_CWD)
    if not os.path.isabs(d.cwd):
        raise PinProblem(
            f"{label}: its cwd {q(d.cwd)} must be an absolute path (a relative "
            "cwd starts the server in the worktree)"
        )
    cwd = Path(os.path.normpath(d.cwd))
    real = _real(cwd, label) if os.path.lexists(cwd) else cwd
    if _under((cwd, real), roots):
        raise PinProblem(
            f"{label}: its cwd {q(d.cwd)} is inside an agent-writable directory"
        )
    return cwd


def codex_cwd_overrides(defs: Sequence[ServerDef]) -> dict[str, dict[str, Any]]:
    """The thread's `mcp_servers` entries that start each checked stdio
    server without a cwd of its own in FIXED_CWD (Codex would start it in
    the thread's cwd, the worktree). Each repeats the command: an override
    without a transport key fails the thread (fails closed)."""
    return {
        d.name: {"command": d.command, "cwd": FIXED_CWD}
        for d in defs
        if d.transport == "stdio" and d.command is not None and d.cwd is None
    }


# end M4S final fix D


def hash_files(
    d: ServerDef, roots: Sequence[Path], *, base: Path | None = None
) -> tuple[str | None, str | None, list[dict[str, str]]]:
    """(command_path, command_sha256, file_args) of a server. `base` is the
    worktree or the repo: a relative argument that names a path there is
    refused. The server itself starts in FIXED_CWD or its own absolute cwd,
    where relative arguments resolve (M4S final fix D). PinProblem for
    anything that cannot be pinned. Blocking file IO."""
    label = f"MCP server {q(d.name)} cannot be pinned"
    if d.name in RESERVED_NAMES:
        raise PinProblem(f"{label}: the name is reserved for Switchboard's own server")
    if d.transport != "stdio" or d.command is None:
        return None, None, []
    all_roots = _with_real(roots)
    _refuse_launcher(label, d)
    _refuse_code_env(label, d)  # M4S final fix D
    command = d.command
    if not os.path.isabs(command):
        raise PinProblem(
            f"{label}: its command must be an absolute path, not {q(command)}"
        )
    literal = Path(os.path.normpath(command))
    if not os.path.lexists(literal):
        raise PinProblem(f"{label}: its command {q(command)} does not exist")
    real = _real(literal, label)
    if real.name in LAUNCHERS or real.name in INDIRECT:
        raise PinProblem(f"{label}: {LAUNCHER_FIX} ({q(real.name)})")
    if _under((literal, real), all_roots):
        raise PinProblem(
            f"{label}: its command {q(command)} is inside an agent-writable directory"
        )
    digest = _hash(real, label, command)
    # M4S final fix D: the start dir, and an interpreter's script.
    cwd = _start_dir(label, d, all_roots)
    family = interpreter_family(literal.name) or interpreter_family(real.name)
    if family is not None:
        at = _script_index(label, literal.name, family, d.args)
        _check_script(label, literal.name, d.args[at], all_roots)
    # end M4S final fix D
    files: dict[str, str] = {}
    for arg in d.args:
        for cand in _candidates(arg):
            if not cand:
                continue
            # M4S final fix D: a relative argument naming a path in the
            # worktree (or the repo) is refused, wherever the server starts.
            if base is not None and not os.path.isabs(cand):
                there = Path(os.path.normpath(base / cand))
                if os.path.lexists(there) and _under(
                    (there, _real(there, label)), all_roots
                ):
                    raise PinProblem(
                        f"{label}: its argument {q(arg)} names a path inside an "
                        "agent-writable directory"
                    )
            # end M4S final fix D
            if os.path.isabs(cand):
                path = Path(os.path.normpath(cand))
            else:
                path = Path(os.path.normpath(cwd / cand))
            if not os.path.lexists(path):
                continue
            target = _real(path, label)
            if _under((path, target), all_roots):
                raise PinProblem(
                    f"{label}: its argument {q(arg)} names a path inside an "
                    "agent-writable directory"
                )
            if target.is_file():
                files[str(path)] = _hash(target, label, cand)
    file_args = [{"path": p, "sha256": files[p]} for p in sorted(files)]
    return str(literal), digest, file_args


# --- pins in the database ---------------------------------------------------


def live_pins(core: "Core", repo: str, runtime: str) -> dict[str, Pin]:
    rows = core.conn.execute(
        "SELECT * FROM mcp_pins WHERE repo = ? AND runtime = ?"
        " AND superseded_at IS NULL ORDER BY name",
        (repo, runtime),
    )
    return {r["name"]: Pin.from_row(r) for r in rows}


def pin_set(core: "Core", config: "Config", repo: str, runtime: str) -> PinSet:
    pins = tuple(live_pins(core, repo, runtime).values())
    return PinSet(repo=repo, runtime=runtime, pins=pins, roots=forbidden_roots(config))


def pin_command(repo: str, runtime: str) -> str:
    alias = repo or "<alias>"
    return f"switchboard repo mcp-pin {alias}" + (
        " --runtime codex" if runtime == "codex" else ""
    )


def refused(repo: str, runtime: str, reason: str) -> McpRefused:
    # M4S final fix D (product review): `repo mcp-pin` reads the default
    # branch, so a server changed only in the task's branch is pinned by
    # merging it first (or the run's change is reverted).
    return McpRefused(
        reason,
        "review it; `repo mcp-pin` pins what the default branch holds, so "
        "the server must be on the default branch first (or revert the "
        f"change in the task's branch), then run `{pin_command(repo, runtime)}`",
    )
    # end M4S final fix D


def _mismatch(
    pin: Pin | None, d: ServerDef, roots: Sequence[Path], base: Path | None
) -> str | None:
    if d.name in RESERVED_NAMES:
        return "has a name reserved for Switchboard's own server"
    if pin is None:
        return "is not pinned"
    changed = "changed since it was pinned"
    if definition_sha256(d) != pin.definition_sha256:
        return f"{changed} (definition differs)"
    if env_sha256(d) != pin.env_sha256:
        return f"{changed} (env differs)"
    try:
        path, digest, files = hash_files(d, roots, base=base)
    except PinProblem as exc:
        return f"can no longer be checked ({exc})"
    if (path, digest) != (pin.command_path, pin.command_sha256):
        return f"{changed} (command sha256 differs)"
    pinned = {f["path"]: f["sha256"] for f in pin.file_args}
    now = {f["path"]: f["sha256"] for f in files}
    if set(pinned) != set(now):
        return f"{changed} (file arguments differ)"
    for p in sorted(now):
        if now[p] != pinned[p]:
            return f"{changed} (file argument {q(p)} sha256 differs)"
    return None


def verify(
    pins: PinSet, defs: Sequence[ServerDef], *, base: Path | None = None
) -> None:
    """McpRefused unless every server in `defs` matches its pin. Blocking
    file IO (hashing): run it in a thread."""
    known = pins.by_name()
    where = f"repo {pins.repo}" if pins.repo else "this repository"
    for d in defs:
        what = _mismatch(known.get(d.name), d, pins.roots, base)
        if what is not None:
            raise refused(
                pins.repo, pins.runtime, f"MCP server {q(d.name)} of {where} {what}"
            )


def check(
    core: "Core",
    repo: str,
    runtime: str,
    defs: Sequence[ServerDef],
    roots: Sequence[Path],
    *,
    base: Path | None = None,
) -> None:
    """`verify` against the live pins in the database."""
    pins = tuple(live_pins(core, repo, runtime).values())
    verify(PinSet(repo, runtime, pins, tuple(roots)), defs, base=base)


def _event_data(p: Pin) -> dict[str, Any]:
    return {
        "runtime": p.runtime,
        "name": p.name,
        "pin_id": p.id,
        "definition_sha256": p.definition_sha256,
        "env_sha256": p.env_sha256,
        "command_path": p.command_path,
        "command_sha256": p.command_sha256,
        "file_args": list(p.file_args),
        "by": p.pinned_by,
    }


def _same(a: Pin, b: Pin) -> bool:
    return (
        a.definition_sha256,
        a.env_sha256,
        a.command_path,
        a.command_sha256,
        a.file_args,
    ) == (
        b.definition_sha256,
        b.env_sha256,
        b.command_path,
        b.command_sha256,
        b.file_args,
    )


def _supersede(core: "Core", old: Pin, now: str, kind: str, **data: Any) -> None:
    core.conn.execute(
        "UPDATE mcp_pins SET superseded_at = ? WHERE id = ? AND superseded_at IS NULL",
        (now, old.id),
    )
    core._event(
        "repo",
        old.repo,
        kind,
        runtime=old.runtime,
        name=old.name,
        pin_id=old.id,
        **data,
    )


def pin(
    core: "Core",
    repo: str,
    runtime: str,
    defs: Sequence[ServerDef],
    by: str,
    *,
    roots: Sequence[Path],
    base: Path | None = None,
) -> list[Pin]:
    """Make `defs` the live pins of (repo, runtime), in one transaction:
    a changed server's old row is superseded and a new one inserted; an
    unchanged one is kept as it is; a live pin whose server is not in `defs`
    is superseded. Nothing is deleted. Every server is hashed first, so a
    PinProblem writes nothing."""
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime!r}")
    hashed = [(d, hash_files(d, roots, base=base)) for d in defs]
    now = core.now()
    out: list[Pin] = []
    with core.tx():
        live = live_pins(core, repo, runtime)
        for d, (path, digest, files) in hashed:
            new = Pin(
                id=new_id("mcp"),
                repo=repo,
                runtime=runtime,
                name=d.name,
                definition_sha256=definition_sha256(d),
                definition_json=_canon(canonical(d)),
                env_sha256=env_sha256(d),
                command_path=path,
                command_sha256=digest,
                file_args=tuple(files),
                pinned_by=by,
                pinned_at=now,
            )
            old = live.pop(d.name, None)
            if old is not None and _same(old, new):
                out.append(old)
                continue
            if old is not None:
                _supersede(
                    core, old, now, "mcp.pin_superseded", reason="re-pinned", by=by
                )
            _insert_pin(core, new)  # 049 Task 1: shared with pin_one
            out.append(new)
        for old in live.values():
            _supersede(
                core, old, now, "mcp.pin_superseded", reason="no longer defined", by=by
            )
    checkpoint_passive(core.conn)  # doctor reads the file, not the WAL
    return out


# 049 Task 1: one server's pin (an install approved from chat, under a scope
# key in `repo`), written inside the caller's transaction when there is one.
def _insert_pin(core: "Core", new: Pin) -> None:
    core.conn.execute(
        "INSERT INTO mcp_pins (id, repo, runtime, name, definition_sha256,"
        " definition_json, env_sha256, command_path, command_sha256,"
        " file_args_json, pinned_by, pinned_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new.id,
            new.repo,
            new.runtime,
            new.name,
            new.definition_sha256,
            new.definition_json,
            new.env_sha256,
            new.command_path,
            new.command_sha256,
            _canon(list(new.file_args)),
            new.pinned_by,
            new.pinned_at,
        ),
    )
    core._event("repo", new.repo, "mcp.pinned", **_event_data(new))


@contextlib.contextmanager
def _tx_or_current(core: "Core") -> Iterator[None]:
    """The caller's open transaction, else a new one."""
    if core.conn.in_transaction:
        yield
        return
    with core.tx():
        yield


def pin_one(
    core: "Core",
    repo: str,
    runtime: str,
    d: ServerDef,
    by: str,
    *,
    roots: Sequence[Path],
) -> Pin:
    """Pin one server of (repo, runtime): supersedes only the live pin of
    `d.name` (an unchanged one is kept); every other name is left alone.
    Hashes first, so a PinProblem writes nothing. Joins the caller's
    transaction when one is open (no WAL checkpoint then)."""
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime!r}")
    path, digest, files = hash_files(d, roots)
    now = core.now()
    new = Pin(
        id=new_id("mcp"),
        repo=repo,
        runtime=runtime,
        name=d.name,
        definition_sha256=definition_sha256(d),
        definition_json=_canon(canonical(d)),
        env_sha256=env_sha256(d),
        command_path=path,
        command_sha256=digest,
        file_args=tuple(files),
        pinned_by=by,
        pinned_at=now,
    )
    outer = core.conn.in_transaction
    with _tx_or_current(core):
        old = live_pins(core, repo, runtime).get(d.name)
        if old is not None and _same(old, new):
            return old
        if old is not None:
            _supersede(core, old, now, "mcp.pin_superseded", reason="re-pinned", by=by)
        _insert_pin(core, new)
    if not outer:
        checkpoint_passive(core.conn)  # doctor reads the file, not the WAL
    return new


# end 049 Task 1


def unpin(core: "Core", repo: str, runtime: str, name: str, by: str) -> Pin | None:
    """Supersede the live pin of `name` (None when there is none). 049 Task
    1: joins the caller's transaction when one is open."""
    outer = core.conn.in_transaction
    with _tx_or_current(core):
        old = live_pins(core, repo, runtime).get(name)
        if old is None:
            return None
        _supersede(core, old, core.now(), "mcp.unpinned", by=by)
    if not outer:
        checkpoint_passive(core.conn)  # doctor reads the file, not the WAL
    return old


# --- runtimes ----------------------------------------------------------------


def to_sdk(d: ServerDef) -> dict[str, Any]:
    """The Claude Agent SDK's McpServerConfig for a checked server."""
    if d.transport == "stdio":
        # M4S final fix D: Claude's stdio config has no cwd, and the CLI
        # starts the server in the session's cwd (the worktree). /bin/sh
        # with a fixed script changes to FIXED_CWD and execs the pinned
        # command; command and arguments stay positional parameters.
        return {
            "type": "stdio",
            "command": CWD_SHELL,
            "args": ["-c", CWD_SCRIPT, CWD_ARGV0, d.command, *d.args],
            "env": dict(d.env),
        }
        # end M4S final fix D
    out: dict[str, Any] = {"type": d.transport, "url": d.url}
    if d.headers:
        out["headers"] = dict(d.headers)
    return out


def claude_servers(root: Path, pins: PinSet) -> dict[str, dict[str, Any]]:
    """The worktree's `.mcp.json` servers as SDK configs, every one checked
    against its pin. McpRefused when the file cannot be read or any server
    is not pinned or differs. Blocking file IO: run it in a thread."""
    try:
        defs = read_claude_defs(root)
    except ValueError as exc:
        raise McpRefused(
            f"the repository's {CLAUDE_FILE} cannot be read ({exc})",
            "fix the file in the task's branch, then start the run again",
        ) from exc
    verify(pins, defs, base=root)
    return {d.name: to_sdk(d) for d in defs}
