"""Launch spec for a managed seat on the ``codex`` runtime.

See ``docs/superpowers/specs/2026-09-29-codex-lead-seats-design.md``.

A Claude seat is configured through argv (``--append-system-prompt-file``,
``--mcp-config``) plus hooks in its ``settings.json``. A Codex seat is
configured through ONE per-seat profile file,
``$CODEX_HOME/harness-<seat uuid>.config.toml``, layered over the
account's own config by ``codex -p harness-<seat uuid>``. It carries the
role prompt (``developer_instructions``), the model, the harness control
channel and standard MCP servers, and the managed hooks. Nothing is
written to the account's ``config.toml`` or ``hooks.json``.

The harness still picks the seat UUID before launch -- it names the
profile, the channel config and every durable row -- and exports it in
the pane as ``HARNESS_SEAT_SESSION``. Codex mints its own session id,
which the seat's ``SessionStart`` hook reports; resuming passes that
native id to ``codex resume``.

This module is pure composition: it renders, writes and validates, and
never launches anything.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The pane variable that names the harness seat UUID. A Codex seat's
#: identity is proven from its process environment (``CODEX_HOME`` plus
#: this), not from argv as a Claude seat's is.
SEAT_SESSION_ENV = "HARNESS_SEAT_SESSION"

#: Mirrors ``--dangerously-skip-permissions`` on managed Claude seats.
BYPASS_FLAG = "--dangerously-bypass-approvals-and-sandbox"

#: Interactive Codex runs a config/profile hook only once it has been
#: reviewed and trusted in the TUI ("2 hooks need review before they
#: can run"); until then SessionStart and Stop are installed but
#: inactive, so the seat would neither record its session nor take
#: intake. Every hook in a seat's profile is written by the Harness
#: itself (:func:`render_profile`), which is exactly the case this flag
#: exists for ("automation that already vets hook sources"), and it
#: writes no trust record into the account's CODEX_HOME.
HOOK_TRUST_FLAG = "--dangerously-bypass-hook-trust"

_PROFILE_PREFIX = "harness-"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

#: The only two argv shapes a managed Codex seat runs (after the
#: executable). A native id is whatever Codex minted: a UUID today.
_SEAT_ARGS = re.compile(
    rf"^-p {_PROFILE_PREFIX}(?P<seat>{_UUID}) {re.escape(BYPASS_FLAG)}"
    rf" {re.escape(HOOK_TRUST_FLAG)}"
    rf"(?: resume (?P<native>{_UUID}))?$"
)


def kickoff_prompt(seat_session: str) -> str:
    """The initial prompt a FRESH Codex seat starts with.

    Interactive Codex creates its session lazily, on the first turn: a
    seat started with no prompt sits idle with no session, so its
    SessionStart hook never reports a native id and nothing can be
    queued to it. A fresh seat therefore starts one turn itself -- taking
    whatever is on offer for this seat, exactly what a lead does with
    ``next``. A resume needs no kickoff.
    """

    seat = canonical_session(seat_session)
    return (
        f"Harness seat {seat} started. Run `next --session={seat}` with the "
        "Harness CLI from your command card and follow what it returns."
    )


def canonical_session(session_id: str) -> str:
    """Canonical lowercase UUID text; raises ``ValueError`` otherwise."""

    return str(uuid.UUID(str(session_id)))


def profile_name(seat_session: str) -> str:
    """The ``codex -p`` profile name for one seat."""

    return f"{_PROFILE_PREFIX}{canonical_session(seat_session)}"


def profile_path(codex_home: Path, seat_session: str) -> Path:
    """Where ``codex -p <profile_name>`` reads the seat's profile from."""

    return codex_home / f"{profile_name(seat_session)}.config.toml"


@dataclass(frozen=True, slots=True)
class CodexSeatHooks:
    """The managed hook commands a Codex seat runs.

    Same commands a managed Claude seat installs
    (``hook_install.managed_hook_commands``), minus the Claude-only
    subagent/``SendMessage`` gates. ``pre_tool_use`` runs with no
    matcher -- Codex tool names differ from Claude's -- so every command
    in it must ignore payloads it does not govern, exactly as
    ``codex_ponytail_guard`` already does.
    """

    stop: str
    session_start: str
    pre_tool_use: tuple[str, ...] = ()
    #: ``child-start``/``child-stop``: Codex's multi-agent children fire
    #: SubagentStart/SubagentStop with the same ``agent_id`` /
    #: ``agent_transcript_path`` fields a Claude child does.
    subagent_start: str | None = None
    subagent_stop: str | None = None


@dataclass(frozen=True, slots=True)
class CodexSeatSpec:
    """Everything one Codex seat launch is configured with."""

    seat_session: str
    codex_home: Path
    hooks: CodexSeatHooks
    instructions: str | None = None
    model: str | None = None
    #: ``mcpServers`` entries in the Claude ``.mcp.json`` shape, e.g. the
    #: harness-control sidecar ``channel_hub.ChannelLauncher`` generated.
    mcp_servers: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Directories the seat works in. Interactive Codex otherwise stops at
    #: "Do you trust the contents of this directory?" and waits for a
    #: keypress; a managed seat's own checkout is trusted here, in the
    #: seat's profile, never in the account's config.
    trusted_dirs: tuple[Path, ...] = ()


def mcp_servers_from_channel_config(path: Path) -> dict[str, dict[str, Any]]:
    """The ``mcpServers`` table of a generated Claude channel config, for
    reuse in a Codex profile -- one sidecar and capability, two shapes."""

    document = json.loads(path.read_text(encoding="utf-8"))
    servers = document.get("mcpServers")
    if not isinstance(servers, dict):
        raise ValueError(f"{path} has no mcpServers table")
    return servers


def _codex_mcp_server(name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """One Claude ``mcpServers`` entry as a Codex ``mcp_servers`` table.

    Claude's ``type`` key does not exist in Codex: a ``command`` makes a
    stdio server, a ``url`` a streamable-HTTP one.
    """

    if "command" in entry:
        table: dict[str, Any] = {"command": str(entry["command"])}
        if entry.get("args"):
            table["args"] = [str(arg) for arg in entry["args"]]
        if entry.get("env"):
            table["env"] = {str(k): str(v) for k, v in entry["env"].items()}
        return table
    if "url" in entry:
        table = {"url": str(entry["url"])}
        if entry.get("headers"):
            table["http_headers"] = {
                str(k): str(v) for k, v in entry["headers"].items()
            }
        return table
    raise ValueError(f"MCP server {name!r} has neither command nor url")


def _toml_string(value: str) -> str:
    # A JSON string with ``ensure_ascii=False`` is a valid TOML basic
    # string: the same escapes, and no surrogate-pair ``\\u`` escapes.
    return json.dumps(value, ensure_ascii=False)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_string(key)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, Sequence):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return (
            "{ "
            + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
            + " }"
        )
    raise TypeError(f"cannot render {type(value).__name__} as TOML")


def _hook_block(event: str, commands: Sequence[str]) -> list[str]:
    if not commands:
        return []
    hooks = ", ".join(
        f'{{ type = "command", command = {_toml_string(command)} }}'
        for command in commands
    )
    return [f"[[hooks.{event}]]", f"hooks = [{hooks}]", ""]


def render_profile(spec: CodexSeatSpec) -> str:
    """The seat's ``harness-<uuid>.config.toml`` text."""

    canonical_session(spec.seat_session)
    lines = [
        "# Written by the Harness for one managed Codex seat; rewritten on",
        "# every launch. Layered over this account's config by `codex -p`.",
    ]
    if spec.model is not None:
        lines.append(f"model = {_toml_string(spec.model)}")
    if spec.instructions is not None:
        lines.append(f"developer_instructions = {_toml_string(spec.instructions)}")
    lines.append("")
    for name, entry in spec.mcp_servers.items():
        lines.append(f"[mcp_servers.{_toml_key(name)}]")
        for key, value in _codex_mcp_server(name, entry).items():
            lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    for directory in spec.trusted_dirs:
        # Codex compares the real path (``/private/tmp``, not ``/tmp``).
        lines.append(f"[projects.{_toml_string(os.path.realpath(directory))}]")
        lines.append('trust_level = "trusted"')
        lines.append("")
    lines += _hook_block("SessionStart", (spec.hooks.session_start,))
    lines += _hook_block("Stop", (spec.hooks.stop,))
    lines += _hook_block("PreToolUse", spec.hooks.pre_tool_use)
    if spec.hooks.subagent_start is not None:
        lines += _hook_block("SubagentStart", (spec.hooks.subagent_start,))
    if spec.hooks.subagent_stop is not None:
        lines += _hook_block("SubagentStop", (spec.hooks.subagent_stop,))
    return "\n".join(lines)


def write_profile(spec: CodexSeatSpec) -> Path:
    """Write the seat's profile, mode 0600 (it names the capability file
    and the control socket), replacing any previous launch's copy."""

    path = profile_path(spec.codex_home, spec.seat_session)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, render_profile(spec).encode("utf-8"))
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    return path


def remove_profile(codex_home: Path, seat_session: str) -> None:
    """Delete a retired seat's profile."""

    profile_path(codex_home, seat_session).unlink(missing_ok=True)


def seat_command(
    executable: str,
    seat_session: str,
    *,
    native_session: str | None = None,
    kickoff: bool = False,
) -> list[str]:
    """The pane argv: a fresh start (with :func:`kickoff_prompt` when
    ``kickoff``), or ``resume <native id>`` (never a kickoff)."""

    if not Path(executable).is_absolute():
        raise ValueError("the codex executable must be an absolute path")
    argv = [
        executable,
        "-p",
        profile_name(seat_session),
        BYPASS_FLAG,
        HOOK_TRUST_FLAG,
    ]
    if native_session is not None:
        argv += ["resume", canonical_session(native_session)]
    elif kickoff:
        argv.append(kickoff_prompt(seat_session))
    return argv


@dataclass(frozen=True, slots=True)
class ParsedSeatCommand:
    seat_session: str
    native_session: str | None


def parse_seat_command(argv: Sequence[str]) -> ParsedSeatCommand | None:
    """Recognize exactly the argv :func:`seat_command` composes (after
    the executable); ``None`` for anything else."""

    if len(argv) < 2:
        return None
    tail = list(argv[1:])
    match = _SEAT_ARGS.fullmatch(" ".join(tail))
    if match is None and len(tail) > 1:
        # A fresh start may carry exactly its own kickoff prompt.
        match = _SEAT_ARGS.fullmatch(" ".join(tail[:-1]))
        if (
            match is None
            or match["native"] is not None
            or tail[-1] != kickoff_prompt(match["seat"])
        ):
            return None
    if match is None:
        return None
    return ParsedSeatCommand(match["seat"], match["native"])


def seat_env(codex_home: Path, seat_session: str) -> dict[str, str]:
    """The variables a Codex seat pane sets on top of its base env."""

    return {
        "CODEX_HOME": str(codex_home),
        SEAT_SESSION_ENV: canonical_session(seat_session),
    }


#: The launcher subcommand a Codex seat's pane (and its stored resume
#: command) runs. It resolves the native session id at exec time, so one
#: stored command serves the first launch, cmux restore and restart.
SEAT_EXEC_SUBCOMMAND = "codex-seat-exec"

_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")


def _safe_path(value: str, what: str) -> str:
    if _SAFE_PATH.fullmatch(value) is None or len(value) > 1024:
        raise ValueError(f"{what} must be an absolute metacharacter-free path")
    return value


def seat_exec_argv(
    launcher_base: Sequence[str],
    *,
    seat_session: str,
    codex_home: Path,
    codex_executable: str,
) -> list[str]:
    """The pane argv: the stable Harness launcher running
    ``codex-seat-exec``, which then ``exec``s :func:`seat_command`."""

    for token in launcher_base:
        if token.startswith("/"):
            _safe_path(token, "a launcher path")
    return [
        *launcher_base,
        SEAT_EXEC_SUBCOMMAND,
        "--seat",
        canonical_session(seat_session),
        "--codex-home",
        _safe_path(str(codex_home), "CODEX_HOME"),
        "--codex",
        _safe_path(codex_executable, "the codex executable"),
    ]


def seat_exec_session(argv: Sequence[str]) -> str | None:
    """The seat session a ``codex-seat-exec`` argv launches, or ``None``
    when ``argv`` is not one."""

    tokens = list(argv)
    if SEAT_EXEC_SUBCOMMAND not in tokens:
        return None
    tail = tokens[tokens.index(SEAT_EXEC_SUBCOMMAND) + 1 :]
    if len(tail) != 6 or tail[0::2] != ["--seat", "--codex-home", "--codex"]:
        return None
    try:
        return canonical_session(tail[1])
    except ValueError:
        return None


def exec_environment(
    base: Mapping[str, str], *, codex_home: Path, seat_session: str
) -> dict[str, str]:
    """The environment ``codex-seat-exec`` hands Codex: the pane's own,
    minus Claude's account directory and every route-changing key a
    managed seat always scrubs, plus :func:`seat_env`."""

    from hermes_orchestrator.provider_routes import MAX_ROUTE_SCRUBBED_KEYS

    environment = {
        key: value
        for key, value in base.items()
        if key not in MAX_ROUTE_SCRUBBED_KEYS and key != "CLAUDE_CONFIG_DIR"
    }
    environment.update(seat_env(codex_home, seat_session))
    return environment


class CodexSeatLauncher:
    """Everything the cmux seater needs to launch a seat on a Codex slot.

    ``providers`` answers a profile alias's provider (``ProfileRegistry``);
    ``launcher_base`` is the stable Harness launcher plus its
    ``--repo-root``/``--state-dir`` (``hook_install.managed_hook_commands``
    builds the hooks on the same base).
    """

    def __init__(
        self,
        *,
        launcher_base: Sequence[str],
        hooks: CodexSeatHooks,
        codex_executable: str,
        providers: Mapping[str, str],
    ) -> None:
        self._launcher_base = tuple(launcher_base)
        self._hooks = hooks
        self._codex_executable = codex_executable
        self._providers = dict(providers)
        self._unavailable: str | None = None

    @classmethod
    def unavailable(
        cls, reason: str, *, providers: Mapping[str, str]
    ) -> CodexSeatLauncher:
        """A launcher for a host that has Codex slots but cannot launch a
        Codex seat: it still claims those slots (so a Codex lease never
        falls through to the Claude launch path) and refuses each launch
        with ``reason``."""

        launcher = cls(
            launcher_base=(),
            hooks=CodexSeatHooks(stop="", session_start=""),
            codex_executable="",
            providers=providers,
        )
        launcher._unavailable = reason
        return launcher

    def is_codex(self, profile_alias: str) -> bool:
        return self._providers.get(profile_alias) == "codex"

    def command(self, *, seat_session: str, codex_home: Path) -> str:
        """The pane (and stored resume) command; writes nothing. Raises
        ``ValueError`` when this host cannot launch a Codex seat."""

        if self._unavailable is not None:
            raise ValueError(f"cannot launch a Codex seat: {self._unavailable}")
        return " ".join(
            seat_exec_argv(
                self._launcher_base,
                seat_session=seat_session,
                codex_home=codex_home,
                codex_executable=self._codex_executable,
            )
        )

    def prepare(
        self,
        *,
        seat_session: str,
        codex_home: Path,
        instructions_path: Path | None,
        model: str | None,
        channel_config: Path | None,
        cwd: Path | None = None,
    ) -> str:
        """Write the seat's profile and return its pane command."""

        if self._unavailable is not None:
            raise ValueError(f"cannot launch a Codex seat: {self._unavailable}")
        instructions = (
            None
            if instructions_path is None
            else instructions_path.read_text(encoding="utf-8")
        )
        servers = (
            {}
            if channel_config is None
            else mcp_servers_from_channel_config(channel_config)
        )
        write_profile(
            CodexSeatSpec(
                seat_session=seat_session,
                codex_home=codex_home,
                hooks=self._hooks,
                instructions=instructions,
                model=model,
                mcp_servers=servers,
                trusted_dirs=() if cwd is None else (cwd,),
            )
        )
        return self.command(seat_session=seat_session, codex_home=codex_home)


def build_codex_seat_launcher(
    registry: object, *, repo_root: Path, state_dir: Path
) -> CodexSeatLauncher | None:
    """The seater's :class:`CodexSeatLauncher`, or ``None`` when
    ``registry`` (a ``profiles.ProfileRegistry``) has no Codex slot --
    every launch then stays exactly as before.

    With Codex slots but no deployed stable launcher or no ``codex``
    binary, the launcher is :meth:`CodexSeatLauncher.unavailable`.
    """

    from hermes_orchestrator.codex_accounts import resolve_codex_executable
    from hermes_orchestrator.hook_install import (
        REVIEW_GATE_SUBCOMMAND,
        ponytail_guard_command,
        stable_launcher_path,
    )

    all_profiles = getattr(registry, "all_profiles", ())
    providers = {profile.alias: profile.provider for profile in all_profiles}
    if "codex" not in providers.values():
        return None
    launcher = stable_launcher_path(state_dir)
    if not launcher.exists():
        return CodexSeatLauncher.unavailable(
            f"no stable Harness launcher at {launcher}", providers=providers
        )
    executable = resolve_codex_executable()
    if executable is None:
        return CodexSeatLauncher.unavailable(
            "no codex executable is installed", providers=providers
        )
    base = [str(launcher), "--repo-root", str(repo_root), "--state-dir", str(state_dir)]
    shell_base = " ".join(base)
    return CodexSeatLauncher(
        launcher_base=base,
        hooks=CodexSeatHooks(
            stop=f"{shell_base} stop-callback",
            session_start=f"{shell_base} seat-session-start",
            pre_tool_use=(
                ponytail_guard_command(f"{shell_base} {REVIEW_GATE_SUBCOMMAND}"),
                f"{shell_base} checkout-guard",
            ),
            subagent_start=f"{shell_base} child-start",
            subagent_stop=f"{shell_base} child-stop",
        ),
        codex_executable=executable,
        providers=providers,
    )


#: The Harness hook commands whose payload ``session_id`` must name the
#: HARNESS seat session. Codex reports its own native session id there;
#: a Claude seat's two ids are the same, so this changes nothing for it.
#: ``seat-session-start`` is deliberately absent: it records the native
#: id and needs it as sent.
SEAT_SESSION_HOOK_COMMANDS = frozenset(
    {
        "stop-callback",
        "child-start",
        "child-stop",
        "review-gate",
        "checkout-guard",
        "cmux-hook",
        "subagent-gate",
        "resume-gate",
    }
)


def seat_hook_payload(raw: bytes, environ: Mapping[str, str]) -> bytes:
    """A Codex seat's hook payload with ``session_id`` naming the seat.

    Only when the hook runs inside a managed Codex seat (``environ``
    carries :data:`SEAT_SESSION_ENV`) and ``raw`` is a JSON object with a
    ``session_id``: that becomes the seat session and the native id is
    kept as ``native_session_id``. Anything else is returned unchanged.
    """

    seat = environ.get(SEAT_SESSION_ENV)
    if not seat:
        return raw
    try:
        payload = json.loads(raw.decode("utf-8"))
        seat = canonical_session(seat)
    except (UnicodeDecodeError, ValueError):
        return raw
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str):
        return raw
    if payload["session_id"] != seat:
        payload["native_session_id"] = payload["session_id"]
        payload["session_id"] = seat
    return json.dumps(payload).encode("utf-8")


class CodexQueueNudge:
    """Wake an idle Codex seat after the hub pushes it an event.

    A Claude seat acts on the channel notification; Codex does not, and
    the Harness never types into an idle pane (it cannot prove the input
    buffer is empty). ``codex queue --thread <native id>`` queues a
    message into the running session without touching the buffer, and
    an idle interactive seat runs it as a turn (verified on codex-cli
    0.151.0). The message is the same ``<KIND> <packet id>`` envelope
    the intake paths use, so the seat fetches the packet as usual.

    A session with no recorded native id (not a Codex seat, or one whose
    kickoff turn has not reported yet) is skipped: the durable packet is
    still offered at its next Stop.
    """

    def __init__(
        self,
        *,
        database: object,
        codex_homes: Mapping[str, Path],
        executable: str,
        base_env: Mapping[str, str],
        runner: Any = None,
        timeout: float = 30.0,
    ) -> None:
        self._database = database
        self._codex_homes = dict(codex_homes)
        self._executable = executable
        self._base_env = dict(base_env)
        self._runner = runner
        self._timeout = timeout

    def _target(self, session_id: str) -> tuple[str, Path] | None:
        from hermes_orchestrator.seat_native_sessions import native_session_for

        with self._database.transaction() as connection:  # type: ignore[attr-defined]
            native = native_session_for(connection, session_id)
            if native is None:
                return None
            row = connection.execute(
                "SELECT profile_alias FROM project_cells WHERE session_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (canonical_session(session_id),),
            ).fetchone()
        home = None if row is None else self._codex_homes.get(str(row[0]))
        return None if home is None else (native, home)

    async def __call__(self, kind: str, packet_id: str, session_id: str) -> None:
        import asyncio

        target = self._target(session_id)
        if target is None:
            return
        native, home = target
        runner = self._runner or asyncio.create_subprocess_exec
        process = await runner(
            self._executable,
            "queue",
            "--thread",
            native,
            "--message",
            f"{kind} {packet_id}",
            env=exec_environment(
                self._base_env, codex_home=home, seat_session=session_id
            ),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(process.wait(), self._timeout)
        except TimeoutError:
            process.kill()
            raise


def build_codex_queue_nudge(
    registry: object, *, database: object, base_env: Mapping[str, str]
) -> CodexQueueNudge | None:
    """The hub's ``after_send`` for Codex seats, or ``None`` when there is
    no Codex slot or no ``codex`` binary."""

    from hermes_orchestrator.codex_accounts import resolve_codex_executable

    homes = {
        profile.alias: profile.config_dir
        for profile in getattr(registry, "all_profiles", ())
        if profile.provider == "codex"
    }
    if not homes:
        return None
    executable = resolve_codex_executable()
    if executable is None:
        return None
    return CodexQueueNudge(
        database=database,
        codex_homes=homes,
        executable=executable,
        base_env=base_env,
    )
