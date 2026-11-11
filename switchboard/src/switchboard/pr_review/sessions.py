"""One headless model call per review stage, on a Switchboard account login.

A session reads untrusted PR content, so each call is isolated. What a
model may read is the PR tree, the run's ``inputs`` directory (the diff, the
merge-base guidance, the requester's context files) and the mirror's git
objects. Everything private to a call -- a login copy, a config directory,
a home directory -- lives in its own ``private_dir``, which no model can
read and which is deleted as soon as the call ends.

* **Claude** (``claude -p --restricted``): ``--restricted`` removes every
  command-running tool, ignores user/project/local settings and confines the
  file tools to the working directories (the tree plus ``--add-dir`` of the
  inputs); ``--tools Read,Grep,Glob`` narrows that to reading;
  ``--strict-mcp-config`` loads no MCP server; ``--permission-mode dontAsk``
  denies anything not already allowed. The login is an enrolled ``claude
  setup-token`` credential passed as ``CLAUDE_CODE_OAUTH_TOKEN`` into a
  fresh, empty ``CLAUDE_CONFIG_DIR``. The process runs under a macOS
  ``sandbox-exec`` profile that denies the operator's home directory except
  the tree, the inputs, the git objects and the binary's own install.
* **Codex** (``codex exec``): a fresh ``CODEX_HOME`` holding a copy of the
  account's ``auth.json`` and a generated ``config.toml``: no MCP servers,
  no hooks, a shell environment that inherits nothing, and a permission
  profile built on Codex's read-only sandbox (no writes, no network) that
  also denies the home directory except the same readable roots. Codex
  applies that profile to every command the model runs; an outer
  ``sandbox-exec`` is impossible here (macOS refuses to nest sandboxes, so
  Codex's own would fail). ChatGPT refresh tokens rotate, so a login the
  run refreshed is adopted back into the account's directory, only while
  that directory still holds exactly what was copied.
* **Environment**: an allowlist. No GitHub, Slack or other token reaches a
  session.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from switchboard.pr_review.config import CredentialRef
from switchboard.pr_review.secrets import SecretMissing, resolve_secret

Tools = Literal["read", "none"]

#: Environment variables a session may inherit.
_ENV_ALLOWLIST: Final = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TERM")
_READ_TOOLS: Final = "Read,Grep,Glob"
_CODEX_EFFORT: Final = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",  # Codex has no "max"
}


class SessionFailed(Exception):
    """A model call ended without a usable structured result."""

    def __init__(self, message: str, *, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class CredentialProblem(SessionFailed):
    """The login a session needs is missing or unreadable."""


class UsageLimited(SessionFailed):
    """The login hit its subscription usage limit (Claude's session or
    weekly limit, ChatGPT's usage limit). Another login may still work;
    ``reset`` is the CLI's own words for when this one does again
    (``"2:40pm (America/Chicago)"``), when it said."""

    def __init__(
        self, message: str, *, reset: str | None = None, usage: Usage | None = None
    ) -> None:
        super().__init__(message, usage=usage)
        self.reset = reset


#: How the CLIs word a subscription limit: Claude's "You've hit your
#: session limit · resets 2:40pm (America/Chicago)", "Claude AI usage limit
#: reached", Codex's "You've hit your usage limit ... try again at ...".
_LIMIT_TEXT: Final = re.compile(
    r"hit your (?:\w+ )?limit|usage limit|(?:session|weekly|5-hour) limit"
    r"|limit reached|rate[ _]limit",
    re.IGNORECASE,
)
_RESET_TEXT: Final = re.compile(
    r"(?:resets|try again at)\s+([0-9][^\n·.]*?(?:\([^)]*\))?)\s*(?:[·.]|$)",
    re.IGNORECASE,
)


def limit_reset(text: str) -> tuple[bool, str | None]:
    """Whether ``text`` reports a usage limit, and its reset wording."""

    if not _LIMIT_TEXT.search(text):
        return False, None
    match = _RESET_TEXT.search(text)
    return True, match.group(1).strip() if match else None


@dataclass(frozen=True)
class Usage:
    """What a call consumed. ``known`` is False when the CLI reported
    nothing, in which case the pipeline makes no further calls."""

    known: bool
    #: Claude reports an equivalent API cost even on a subscription login.
    cost_usd: float | None = None
    #: As the CLI reports it: Codex counts cached input inside
    #: ``input_tokens``; Claude reports only the uncached part there.
    input_tokens: int | None = None
    output_tokens: int | None = None
    #: Input served from the prompt cache (Codex ``cached_input_tokens``,
    #: Claude ``cache_read_input_tokens``). A subscription meters it far
    #: below fresh input, so a cost estimate needs it apart.
    cached_input_tokens: int | None = None
    #: Claude ``cache_creation_input_tokens`` (Codex reports none).
    cache_write_tokens: int | None = None
    #: Codex ``reasoning_output_tokens`` (counted inside ``output_tokens``).
    reasoning_output_tokens: int | None = None
    #: Codex: the shell commands the session ran, per program (``rg``,
    #: ``grep``, ``sed``, ``cat``, ``git`` ...): ``calls``, ``output_chars``
    #: (what came back into the context), ``failed`` (non-zero exit) and
    #: ``not_found`` (the program does not exist in the sandbox).
    tools: Mapping[str, Mapping[str, int]] | None = None
    #: Codex: the ``MAX_READS`` commands whose output put the most into the
    #: context, largest first: ``command`` (without the shell wrapper, cut
    #: short) and ``chars``. Where a session's fresh input went.
    reads: Sequence[Mapping[str, Any]] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "known": self.known,
            "cost_usd": self.cost_usd,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_output_tokens": self.reasoning_output_tokens,
            "tools": (
                {name: dict(stats) for name, stats in sorted(self.tools.items())}
                if self.tools is not None
                else None
            ),
            "reads": (
                [dict(read) for read in self.reads] if self.reads is not None else None
            ),
        }

    @property
    def total_input_tokens(self) -> int:
        """Every input token, cached or not, on either CLI's convention."""

        fresh = self.input_tokens or 0
        if self.cache_write_tokens is not None:
            # Claude: input_tokens excludes both cache reads and writes.
            return fresh + (self.cached_input_tokens or 0) + self.cache_write_tokens
        return fresh


def _int(block: Mapping[str, Any], key: str) -> int | None:
    value = block.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class SessionInput:
    cwd: Path
    #: Model-readable inputs beside the tree (diff, guidance, context, home).
    inputs_dir: Path
    #: The tree's git objects (the bare mirror), readable for ``git``.
    git_dir: Path
    #: Where this call's private files go; never model-readable, deleted
    #: after the call.
    private_dir: Path
    prompt: str
    schema: Mapping[str, Any]
    model: str
    effort: str
    timeout_s: float
    max_turns: int
    tools: Tools = "read"
    label: str = ""


@dataclass(frozen=True)
class SessionOutput:
    raw: Any
    usage: Usage
    duration_ms: int
    #: The model the CLI reports it used; ``None`` when it did not say.
    resolved_model: str | None = None
    account: str | None = None
    #: Set when the call ran on another provider/model than the role's own
    #: (a failover); ``None`` means the role's own.
    provider: str | None = None
    model: str | None = None
    #: Logins tried first and passed over: (provider, account, model, why).
    skipped: tuple[tuple[str, str, str, str], ...] = ()


class Session(Protocol):
    provider: str
    account: str | None

    def __call__(self, request: SessionInput) -> SessionOutput: ...


@dataclass(frozen=True)
class RunResult:
    code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


Runner = Callable[..., RunResult]


#: Process groups of the model CLIs running now (each runs in its own
#: session, so it would outlive the daemon's exec): the PR review service
#: ends them when it stops (:func:`live_process_groups`).
_LIVE_GROUPS: dict[int, None] = {}
_LIVE_LOCK = threading.Lock()


def live_process_groups() -> list[int]:
    with _LIVE_LOCK:
        return list(_LIVE_GROUPS)


def run_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin: str,
    timeout_s: float,
) -> RunResult:
    """Run ``argv`` in its own process group; a timeout kills the group."""

    process = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    with _LIVE_LOCK:
        _LIVE_GROUPS[process.pid] = None
    try:
        stdout, stderr = process.communicate(stdin, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = process.communicate()
        return RunResult(None, stdout or "", stderr or "", timed_out=True)
    finally:
        with _LIVE_LOCK:
            _LIVE_GROUPS.pop(process.pid, None)
    return RunResult(process.returncode, stdout or "", stderr or "")


def session_environment(
    home: Path, extra: Mapping[str, str], environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    env = {key: source[key] for key in _ENV_ALLOWLIST if source.get(key)}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["HOME"] = str(home)
    env.update(extra)
    return env


def _tail(result: RunResult) -> str:
    text = (result.stderr or result.stdout).strip()
    return " ".join(text.split("\n")[-4:])[:400]


# -- the read/write confinement (macOS sandbox-exec; Linux bwrap below) --


def _sbpl_string(path: Path | str) -> str:
    text = str(path)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class Sandbox:
    """A ``sandbox-exec`` profile: nothing under ``home`` is readable or
    writable except ``readable`` (read) and ``writable`` (read + write)."""

    home: Path
    readable: tuple[Path, ...] = ()
    writable: tuple[Path, ...] = ()
    binary: str = "/usr/bin/sandbox-exec"

    def profile(self) -> str:
        lines = [
            "(version 1)",
            "(allow default)",
            f"(deny file-read-data (subpath {_sbpl_string(self.home)}))",
            f"(deny file-write* (subpath {_sbpl_string(self.home)}))",
        ]
        for path in (*self.readable, *self.writable):
            lines.append(f"(allow file-read-data (subpath {_sbpl_string(path)}))")
        for path in self.writable:
            lines.append(f"(allow file-write* (subpath {_sbpl_string(path)}))")
        return "\n".join(lines) + "\n"

    def wrap(self, argv: Sequence[str], profile_path: Path) -> list[str]:
        profile_path.write_text(self.profile(), encoding="utf-8")
        return [self.binary, "-f", str(profile_path), *argv]


@dataclass(frozen=True)
class BwrapSandbox:
    """INFRA-748: the Linux equivalent of :class:`Sandbox`, a ``bwrap``
    (bubblewrap) wrapper. The whole system is bound read-only, ``home`` is
    replaced by an empty tmpfs, and only ``readable`` (read-only) and
    ``writable`` (read + write) paths are bound back into it; ``/tmp`` is a
    private tmpfs. The network namespace is shared, as under ``sandbox-exec``."""

    home: Path
    readable: tuple[Path, ...] = ()
    writable: tuple[Path, ...] = ()
    binary: str = "bwrap"

    def wrap(self, argv: Sequence[str], profile_path: Path | None = None) -> list[str]:
        del profile_path  # bwrap takes its profile on the command line
        out = [
            self.binary,
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--tmpfs", str(self.home),
            "--unshare-pid",
            "--die-with-parent",
        ]  # fmt: skip
        for path in self.readable:
            if path.exists():
                out += ["--ro-bind", str(path), str(path)]
        for path in self.writable:
            if path.exists():
                out += ["--bind", str(path), str(path)]
        return [*out, "--", *argv]


def sandbox_tool(
    platform: str | None = None,
    exists: Callable[[str], bool] = os.path.exists,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    """INFRA-748: which confinement tool this host has: ``sandbox-exec`` on
    macOS, else ``bwrap`` on ``PATH``; ``None`` when there is neither."""

    if (platform or sys.platform) == "darwin" and exists("/usr/bin/sandbox-exec"):
        return "sandbox-exec"
    return "bwrap" if (which or shutil.which)("bwrap") else None


def make_sandbox(
    home: Path,
    *,
    readable: tuple[Path, ...] = (),
    writable: tuple[Path, ...] = (),
    tool: str | None = None,
) -> Sandbox | BwrapSandbox:
    """The confinement for this host (``tool`` as :func:`sandbox_tool`)."""

    if (tool or sandbox_tool()) == "bwrap":
        return BwrapSandbox(home=home, readable=readable, writable=writable)
    return Sandbox(home=home, readable=readable, writable=writable)


def codex_tool_dir(binary: str) -> Path | None:
    """The directory of helper programs a Codex install ships for its
    shell tool (``codex-path/``: its own ``rg``), found beside the resolved
    binary. A review's commands run with ``inherit = "none"`` and a fixed
    ``PATH``, so without it the reviewer has no ``rg`` and falls back to
    ``grep -r`` (slower, unbounded output)."""

    resolved = Path(os.path.realpath(shutil.which(binary) or binary))
    for parent in list(resolved.parents)[:6]:
        candidate = parent / "codex-path"
        if (candidate / "rg").is_file() and os.access(candidate / "rg", os.X_OK):
            return candidate
    return None


def install_roots(binary: str) -> tuple[Path, ...]:
    """What a CLI binary needs to read of itself: its resolved location's
    directory and that directory's parent (a versioned install)."""

    resolved = shutil.which(binary) or binary
    real = Path(os.path.realpath(resolved))
    return (real.parent, real.parent.parent)


# -- Claude ------------------------------------------------------------------


def claude_argv(request: SessionInput, binary: str) -> list[str]:
    if not request.model.strip():
        raise ValueError("a session requires an explicit model")
    argv = [
        binary,
        "-p",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(request.schema, separators=(",", ":")),
        "--restricted",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
        "--model",
        request.model,
        "--effort",
        request.effort,
        "--max-turns",
        str(request.max_turns),
        "--tools",
        _READ_TOOLS if request.tools == "read" else "",
    ]
    if request.tools == "read":
        argv += ["--add-dir", str(request.inputs_dir)]
    return argv


def _claude_report(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        for line in reversed(text.split("\n")):
            if line.strip().startswith("{"):
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                return parsed if isinstance(parsed, dict) else None
    return None


def _resolved_claude_model(requested: str, usage: Any) -> str | None:
    """The ``modelUsage`` key matching the requested model (the CLI also
    reports a small model it uses internally); never a guess."""

    keys = list(usage) if isinstance(usage, dict) else []
    want = requested.lower().split("[")[0]
    matching = [
        k for k in keys if k.lower() == want or k.lower().startswith(want + "-")
    ]
    if len(matching) == 1:
        return matching[0]
    return keys[0] if len(keys) == 1 else None


@dataclass
class ClaudeSession:
    """``claude -p`` on an enrolled account credential."""

    token: str
    account: str | None
    binary: str = "claude"
    sandbox_home: Path | None = None
    runner: Runner = run_process
    provider: str = field(default="claude", init=False)

    def __call__(self, request: SessionInput) -> SessionOutput:
        token = self.token
        if not token:
            raise CredentialProblem(
                f"claude account {self.account or '?'} credential unavailable"
            )
        run_dir = _fresh_dir(request.private_dir, request.label or "claude")
        try:
            return self._call(request, token, run_dir)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def _call(self, request: SessionInput, token: str, run_dir: Path) -> SessionOutput:
        config_dir = run_dir / "claude-config"
        home = run_dir / "home"
        config_dir.mkdir()
        home.mkdir()
        env = session_environment(
            home,
            {
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "CLAUDE_CODE_OAUTH_TOKEN": token,
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
        )
        argv = claude_argv(request, self.binary)
        if self.sandbox_home is not None:
            sandbox = make_sandbox(
                self.sandbox_home,
                readable=(
                    request.cwd,
                    request.inputs_dir,
                    request.git_dir,
                    *install_roots(self.binary),
                ),
                writable=(run_dir,),
            )
            argv = sandbox.wrap(argv, run_dir / "sandbox.sb")
        started = time.monotonic()
        result = self.runner(
            argv,
            cwd=request.cwd,
            env=env,
            stdin=request.prompt,
            timeout_s=request.timeout_s,
        )
        duration = int((time.monotonic() - started) * 1000)
        if result.timed_out:
            raise SessionFailed(f"claude timed out after {int(request.timeout_s)}s")
        report = _claude_report(result.stdout)
        if report is None:
            limited, reset = limit_reset(result.stdout + "\n" + result.stderr)
            if limited:
                raise UsageLimited(
                    f"claude account {self.account} is at its usage limit"
                    + (f" (resets {reset})" if reset else ""),
                    reset=reset,
                )
            raise SessionFailed(f"claude exited with {result.code}: {_tail(result)}")
        cost = report.get("total_cost_usd")
        usage_block = (
            report.get("usage") if isinstance(report.get("usage"), dict) else {}
        )
        usage = Usage(
            known=isinstance(cost, (int, float)) and cost >= 0,
            cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
            input_tokens=_int(usage_block, "input_tokens"),
            output_tokens=_int(usage_block, "output_tokens"),
            cached_input_tokens=_int(usage_block, "cache_read_input_tokens"),
            cache_write_tokens=_int(usage_block, "cache_creation_input_tokens"),
        )
        if (
            result.code != 0
            or report.get("is_error")
            or report.get("subtype") != "success"
        ):
            # is_error wins: a usage limit arrives as subtype "success".
            detail = report.get("result")
            text = detail if isinstance(detail, str) else json.dumps(detail)[:300]
            limited, reset = limit_reset(str(text))
            if limited:
                raise UsageLimited(
                    f"claude account {self.account} is at its usage limit"
                    + (f" (resets {reset})" if reset else ""),
                    reset=reset,
                    usage=usage,
                )
            raise SessionFailed(
                f"claude ended with an error ({report.get('subtype')}): "
                f"{str(text)[:300]}",
                usage=usage,
            )
        raw = report.get("structured_output")
        if raw is None and isinstance(report.get("result"), str):
            try:
                raw = json.loads(report["result"])
            except ValueError:
                raw = None
        if raw is None:
            raise SessionFailed("claude returned no structured output", usage=usage)
        return SessionOutput(
            raw=raw,
            usage=usage,
            duration_ms=int(report.get("duration_ms") or duration),
            resolved_model=_resolved_claude_model(
                request.model, report.get("modelUsage")
            ),
            account=self.account,
        )


# -- Codex -------------------------------------------------------------------


def _toml_string(value: str) -> str:
    return json.dumps(value)


#: The permission profile every Codex review command runs under.
CODEX_PROFILE: Final = "pr-review"


def codex_config_toml(
    *,
    path_value: str,
    command_home: Path,
    readable: Sequence[Path],
    deny_home: Path | None,
) -> str:
    """The per-run ``config.toml``: no MCP servers, no hooks, an empty
    environment for commands, and a permission profile on top of Codex's
    read-only sandbox that denies ``deny_home`` except ``readable``."""

    lines = [
        "# Generated per review call by switchboard.pr_review.sessions.",
        f"default_permissions = {_toml_string(CODEX_PROFILE)}",
        "",
        f"[permissions.{CODEX_PROFILE}]",
        'extends = ":read-only"',
        "",
        f"[permissions.{CODEX_PROFILE}.filesystem]",
    ]
    if deny_home is not None:
        lines.append(f'{_toml_string(str(deny_home))} = "deny"')
    # TOML refuses a repeated key: each path once, and never the denied home.
    seen = {str(deny_home)} if deny_home is not None else set()
    for path in readable:
        if str(path) in seen:
            continue
        seen.add(str(path))
        lines.append(f'{_toml_string(str(path))} = "read"')
    lines += [
        "",
        "[shell_environment_policy]",
        'inherit = "none"',
        f"set = {{ PATH = {_toml_string(path_value)}, "
        f"HOME = {_toml_string(str(command_home))} }}",
        "",
    ]
    return "\n".join(lines)


def codex_argv(
    request: SessionInput, binary: str, schema_path: Path, output_path: Path
) -> list[str]:
    if not request.model.strip():
        raise ValueError("a session requires an explicit model")
    return [
        binary,
        "exec",
        "--ephemeral",
        "--strict-config",
        "--skip-git-repo-check",
        "--color",
        "never",
        "--json",
        "--cd",
        str(request.cwd),
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        str(output_path),
        "--model",
        request.model,
        "-c",
        f'model_reasoning_effort="{_CODEX_EFFORT.get(request.effort, "high")}"',
        "-",
    ]


#: ``bash -lc '<script>'`` and the like: the wrapper Codex runs a command in.
_SHELL_WRAPPER: Final = re.compile(
    r"^\s*(?:/\S*/)?(?:ba|z|da)?sh\s+-l?c\s+(?P<q>['\"]?)(?P<body>.*)(?P=q)\s*$",
    re.DOTALL,
)
_NOT_FOUND: Final = re.compile(
    r"command not found|: not found\b|No such file or directory"
)
#: Words that are not the program a command line runs.
_PREFIX_WORDS: Final = frozenset({"env", "time", "command", "exec", "nice"})
#: Steps that only set up or report; the step after them is the tool.
_HELPERS: Final = frozenset(
    {"cd", "echo", "printf", "true", ":", "set", "export", "pwd", "wc", "head"}
)


#: How many of a session's shell commands ``Usage.reads`` keeps.
MAX_READS: Final = 10
#: How much of a command line ``Usage.reads`` keeps.
MAX_READ_COMMAND: Final = 200


def _unwrapped(command: Any) -> str:
    """A Codex command line without its ``bash -lc`` wrapper."""

    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    text = str(command or "")
    wrapped = _SHELL_WRAPPER.match(text)
    return wrapped.group("body") if wrapped else text


def command_text(command: Any, limit: int = MAX_READ_COMMAND) -> str:
    """The command line a Codex session ran, without the shell wrapper, on
    one line, cut to ``limit`` characters."""

    text = " ".join(_unwrapped(command).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def command_program(command: Any) -> str:
    """The program a Codex shell command runs (``rg``, ``sed``, ``git`` ...):
    the first word of the first ``&&``/``;``-joined step that is not a
    helper (``cd``, ``echo``, ``export`` ...) or a variable assignment;
    ``?`` when unknown."""

    text = _unwrapped(command)
    programs: list[str] = []
    for step in re.split(r"&&|\|\||;|\n", text):
        for word in step.split("|", 1)[0].split():
            if "=" in word and not word.startswith(("-", "/")):
                continue
            if word in _PREFIX_WORDS:
                continue
            name = word.rsplit("/", 1)[-1].strip("'\"()")
            if name:
                programs.append(name)
            break
    useful = [name for name in programs if name not in _HELPERS]
    return (useful or programs or ["?"])[0]


def _tool_stats(
    item: Mapping[str, Any],
    tools: dict[str, dict[str, int]],
    reads: list[dict[str, Any]],
) -> None:
    command = item.get("command")
    program = command_program(command)
    output = item.get("aggregated_output")
    text = output if isinstance(output, str) else ""
    code = item.get("exit_code")
    stats = tools.setdefault(
        program, {"calls": 0, "output_chars": 0, "failed": 0, "not_found": 0}
    )
    stats["calls"] += 1
    stats["output_chars"] += len(text)
    if isinstance(code, int) and code != 0:
        stats["failed"] += 1
        if code == 127 or _NOT_FOUND.search(text[-400:]):
            stats["not_found"] += 1
    reads.append({"command": command_text(command), "chars": len(text)})


def parse_codex_events(stdout: str) -> tuple[Usage, str | None, str | None]:
    """``(usage, error, model)`` from ``codex exec --json`` JSONL."""

    input_tokens = output_tokens = cached = reasoning = 0
    seen_usage = False
    tools: dict[str, dict[str, int]] = {}
    reads: list[dict[str, Any]] = []
    error: str | None = None
    model: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        usage = event.get("usage")
        item = event.get("item")
        if (
            kind == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "command_execution"
        ):
            _tool_stats(item, tools, reads)
        if kind == "turn.completed" and isinstance(usage, dict):
            seen_usage = True
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
            cached += int(usage.get("cached_input_tokens") or 0)
            reasoning += int(usage.get("reasoning_output_tokens") or 0)
        elif kind in ("turn.failed", "error"):
            detail = event.get("error") if kind == "turn.failed" else event
            message = detail.get("message") if isinstance(detail, dict) else None
            error = str(message or kind)[:300]
        if isinstance(event.get("model"), str):
            model = event["model"]
    reads.sort(key=lambda read: -int(read["chars"]))  # stable: ties keep order
    usage_record = (
        Usage(
            known=True,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached,
            reasoning_output_tokens=reasoning,
            tools=tools,
            reads=tuple(reads[:MAX_READS]),
        )
        if seen_usage
        else Usage(known=False)
    )
    return usage_record, error, model


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


@dataclass
class CodexSession:
    """``codex exec`` on a ``provider: codex`` account from profiles.yaml."""

    config_dir: Path
    account: str | None
    binary: str = "codex"
    sandbox_home: Path | None = None
    runner: Runner = run_process
    provider: str = field(default="codex", init=False)

    def __call__(self, request: SessionInput) -> SessionOutput:
        source_auth = self.config_dir / "auth.json"
        if not source_auth.is_file():
            raise CredentialProblem(
                f"codex account {self.account or '?'} has no login "
                f"(no auth.json in {self.config_dir})"
            )
        run_dir = _fresh_dir(request.private_dir, request.label or "codex")
        try:
            return self._call(request, source_auth, run_dir)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def _call(
        self, request: SessionInput, source_auth: Path, run_dir: Path
    ) -> SessionOutput:
        codex_home = run_dir / "codex-home"
        codex_home.mkdir()
        copied = codex_home / "auth.json"
        shutil.copyfile(source_auth, copied)
        os.chmod(copied, 0o600)
        original = _digest(source_auth)
        command_home = request.inputs_dir / "home"
        command_home.mkdir(parents=True, exist_ok=True)
        base_env = session_environment(run_dir, {})
        tool_dir = codex_tool_dir(self.binary)
        command_path = (
            f"{tool_dir}:{base_env['PATH']}"
            if tool_dir is not None
            else base_env["PATH"]
        )
        cwd = request.cwd if request.tools == "read" else command_home
        readable = (
            (request.cwd, request.inputs_dir, request.git_dir)
            if request.tools == "read"
            else (command_home,)
        )
        (codex_home / "config.toml").write_text(
            codex_config_toml(
                path_value=command_path,
                command_home=command_home,
                readable=readable,
                deny_home=self.sandbox_home,
            ),
            encoding="utf-8",
        )
        schema_path = run_dir / "schema.json"
        output_path = run_dir / "last-message.json"
        schema_path.write_text(json.dumps(request.schema), encoding="utf-8")
        env = {**base_env, "CODEX_HOME": str(codex_home)}
        argv = codex_argv(
            SessionInput(**{**request.__dict__, "cwd": cwd}),
            self.binary,
            schema_path,
            output_path,
        )
        started = time.monotonic()
        try:
            result = self.runner(
                argv,
                cwd=cwd,
                env=env,
                stdin=request.prompt,
                timeout_s=request.timeout_s,
            )
        finally:
            self._adopt_refreshed_login(copied, source_auth, original)
        duration = int((time.monotonic() - started) * 1000)
        if result.timed_out:
            raise SessionFailed(f"codex timed out after {int(request.timeout_s)}s")
        usage, error, model = parse_codex_events(result.stdout)
        if result.code != 0 or error:
            limited, reset = limit_reset(f"{error or ''}\n{result.stderr}")
            if limited:
                raise UsageLimited(
                    f"codex account {self.account} is at its usage limit"
                    + (f" (resets {reset})" if reset else ""),
                    reset=reset,
                    usage=usage,
                )
            raise SessionFailed(
                f"codex exited with {result.code}: {error or _tail(result)}",
                usage=usage,
            )
        try:
            raw = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SessionFailed(
                "codex returned no structured output", usage=usage
            ) from None
        return SessionOutput(
            raw=raw,
            usage=usage,
            duration_ms=duration,
            resolved_model=model,
            account=self.account,
        )

    @staticmethod
    def _adopt_refreshed_login(
        copied: Path, source: Path, original: str | None
    ) -> None:
        """ChatGPT refresh tokens rotate: if this run refreshed the login,
        the account's own copy is now stale. Write the refreshed one back,
        atomically, only while the account still holds exactly what was
        copied (a concurrent seat refresh wins)."""

        refreshed = _digest(copied)
        if refreshed is None or refreshed == original or _digest(source) != original:
            return
        staging = source.with_name(f".auth.json.pr-review-{os.getpid()}")
        shutil.copyfile(copied, staging)
        os.chmod(staging, 0o600)
        if _digest(source) == original:
            os.replace(staging, source)
        else:
            staging.unlink(missing_ok=True)


def _fresh_dir(parent: Path, label: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in label)[:40]
    index = 1
    while True:
        candidate = parent / f"{index:03d}-{safe}"
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            index += 1


# -- the Claude review token (macOS Keychain) ---------------------------------

REVIEW_TOKEN_SERVICE: Final = "switchboard-review-token"
#: What `claude setup-token` produces. Anything else is refused before it
#: reaches `security`'s own command parser.
_TOKEN_SHAPE: Final = re.compile(r"[A-Za-z0-9._~+/=-]+")
_ALIAS_SHAPE: Final = re.compile(r"[A-Za-z0-9._-]+")


def review_token(alias: str) -> str | None:
    """The stored `claude setup-token` credential for `alias`, or None."""

    try:
        return resolve_secret(CredentialRef(keychain=f"{REVIEW_TOKEN_SERVICE}/{alias}"))
    except SecretMissing:
        return None


def _security(argv: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
    """The `security` seam: tests replace it, so none touches the Keychain."""

    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=15)


SecurityRunner = Callable[[list[str], "str | None"], "subprocess.CompletedProcess[str]"]


def store_review_token(
    alias: str, token: str, runner: SecurityRunner | None = None
) -> bool:
    """Store `token` under `switchboard-review-token/<alias>`. The command
    goes to `security -i` on stdin, so the token is never in argv (`ps`).
    Never prints or raises with the token."""

    if not _TOKEN_SHAPE.fullmatch(token) or not _ALIAS_SHAPE.fullmatch(alias):
        return False
    command = (
        f"add-generic-password -U -s {REVIEW_TOKEN_SERVICE} -a {alias} -w {token}\n"
    )
    try:
        done = (runner or _security)(["security", "-i"], command)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def remove_review_token(alias: str, runner: SecurityRunner | None = None) -> bool:
    try:
        done = (runner or _security)(
            [
                "security",
                "delete-generic-password",
                "-s",
                REVIEW_TOKEN_SERVICE,
                "-a",
                alias,
            ],
            None,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0
