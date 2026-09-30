"""INFRA-511: standard MCP connectors for every harness-launched session.

``config/mcp.yaml`` declares a small ``standard_mcp_servers`` list. The
channel launcher (:class:`~hermes_orchestrator.channel_hub.ChannelLauncher`)
merges every entry into each generated ``channels/<session>.mcp.json``
beside ``harness-control``, so a Coordinator, Builder or Reviewer seat --
and every helper it runs -- gets the same connectors with no per-seat
setup.

Secret delivery. A server that needs a credential names it by Keychain
reference only (``keychain_env: {NOTION_TOKEN: {service, account}}``).
The generated entry does NOT carry the value: its command is the stable
deployed launcher running ``mcp-keychain-exec``, which reads each item
from the macOS Keychain when Claude Code starts the server
(``keychain.Keychain.read_classified``: the value arrives on a pipe,
never on an argv) and ``execvpe``\\ s the real server with the value only
in that child's environment. The token therefore never touches the
config file, a launch record, a managed launch command, a role package
snapshot, an event, a log line, an exception message, or any process's
argv; it lives only in the Keychain and in the one server process's
environment (readable only by the same uid, as the Claude process that
talks to it already is).

A missing or unreadable Keychain item never blocks a seat launch: the
launcher reads nothing at launch. When Claude Code starts the server the
wrapper writes one line to stderr (naming the server, the variable and
the Keychain service/account -- never a value) and exits
:data:`KEYCHAIN_EXEC_UNAVAILABLE_EXIT`; Claude Code shows that one
server as failed and ``harness-control`` is untouched.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, TextIO

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from hermes_orchestrator.channel_names import canonical_server_name
from hermes_orchestrator.hook_install import stable_launcher_path
from hermes_orchestrator.keychain import (
    Keychain,
    KeychainItemMissing,
    KeychainReadError,
)

#: The optional harness config file, under ``<repo_root>/config``.
CONFIG_FILE = "mcp.yaml"

#: The CLI subcommand the generated entry runs for a server with secrets.
KEYCHAIN_EXEC_COMMAND = "mcp-keychain-exec"

#: ``EX_CONFIG`` (sysexits.h): the server is not started because its
#: configured credential is not available.
KEYCHAIN_EXEC_UNAVAILABLE_EXIT = 78

#: The server key grammar (what Claude Code shows as ``server:<name>``).
_SERVER_NAME = r"^[a-z][a-z0-9_-]{0,62}$"
#: The environment variable grammar a secret is delivered under.
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
#: Keychain service/account words: exactly ``keychain._BARE_WORD``, so
#: ``NAME=service:account`` on the wrapper argv is unambiguous (neither
#: ``=`` nor ``:`` is a bare-word character).
_KEYCHAIN_WORD = r"^[A-Za-z0-9._~-]{1,128}$"
_SECRET_SPEC = re.compile(
    r"(?P<env>[A-Z_][A-Z0-9_]{0,127})="
    r"(?P<service>[A-Za-z0-9._~-]{1,128}):(?P<account>[A-Za-z0-9._~-]{1,128})"
)

ServerCommandToken = Annotated[str, Field(min_length=1)]

#: Every Keychain item a standard server may read is in this namespace,
#: so ``mcp-keychain-exec`` can never be pointed at an unrelated item
#: (the cmux socket password, a Claude login, ...) and hand it to a
#: server process.
SECRET_SERVICE_PREFIX = "harness-mcp-"

#: Variables a secret may never be delivered as: each changes what the
#: exec'd server (or its interpreter) loads or runs, so a config entry
#: could otherwise turn a Keychain value into code or a search path.
_FORBIDDEN_SECRET_ENV = frozenset({"PATH", "NODE_OPTIONS"})
_FORBIDDEN_SECRET_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON")


def secret_ref_problem(env_name: str, service: str) -> str | None:
    """Why ``env_name``/``service`` may not carry a secret, or ``None``.

    The ONE rule both config load and ``mcp-keychain-exec`` enforce."""

    if _ENV_NAME.fullmatch(env_name) is None:
        return f"{env_name!r} is not an env var name"
    if env_name in _FORBIDDEN_SECRET_ENV or env_name.startswith(
        _FORBIDDEN_SECRET_ENV_PREFIXES
    ):
        return f"{env_name!r} may not carry a secret"
    if (
        not service.startswith(SECRET_SERVICE_PREFIX)
        or service == SECRET_SERVICE_PREFIX
    ):
        return f"keychain service must start with {SECRET_SERVICE_PREFIX!r}"
    return None


class StandardMcpConfigError(ValueError):
    """``config/mcp.yaml`` is invalid. The message names locations and
    reasons only -- never an input value, so a token pasted into the
    file by mistake is not echoed into status output or a log."""


class KeychainSecretRef(BaseModel):
    """Where one secret lives in the Keychain -- a reference, never a value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    service: str = Field(pattern=_KEYCHAIN_WORD)
    account: str = Field(pattern=_KEYCHAIN_WORD)


class StandardMcpServer(BaseModel):
    """One standard stdio MCP server.

    There is deliberately no ``env`` field: a value written in harness
    config would be written to disk in every session's config, so a
    credential can only be named by :class:`KeychainSecretRef`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_SERVER_NAME)
    command: tuple[ServerCommandToken, ...] = Field(min_length=1)
    keychain_env: dict[str, KeychainSecretRef] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _not_the_control_server(cls, value: str) -> str:
        # The control-channel verifiers find harness-control by its key;
        # a standard server may never claim either accepted spelling.
        if canonical_server_name(value) is not None:
            raise ValueError(f"{value!r} is reserved for the harness control channel")
        return value

    @field_validator("keychain_env")
    @classmethod
    def _env_names(
        cls, value: dict[str, KeychainSecretRef]
    ) -> dict[str, KeychainSecretRef]:
        for name, ref in value.items():
            problem = secret_ref_problem(name, ref.service)
            if problem is not None:
                raise ValueError(problem)
        return value


class StandardMcpConfig(BaseModel):
    """The ``config/mcp.yaml`` document."""

    model_config = ConfigDict(extra="forbid")

    standard_mcp_servers: list[StandardMcpServer] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> StandardMcpConfig:
        names = [server.name for server in self.standard_mcp_servers]
        if len(set(names)) != len(names):
            raise ValueError("standard_mcp_servers names must be unique")
        return self


def load_standard_mcp_servers(config_dir: Path) -> tuple[StandardMcpServer, ...]:
    """The configured standard servers; ``()`` when the file is absent."""

    path = config_dir / CONFIG_FILE
    if not path.exists():
        return ()
    try:
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
    except yaml.MarkedYAMLError as error:
        # The mark's line/column only: ``str(error)`` quotes the line.
        mark = error.problem_mark
        where = "" if mark is None else f" at line {mark.line + 1}"
        raise StandardMcpConfigError(f"{path}: not valid YAML{where}") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise StandardMcpConfigError(
            f"{path}: unreadable ({type(error).__name__})"
        ) from None
    if document is None:
        return ()
    if not isinstance(document, dict):
        raise StandardMcpConfigError(f"configuration root must be a mapping: {path}")
    try:
        config = StandardMcpConfig.model_validate(document)
    except ValidationError as error:
        # ``loc`` and ``msg`` only -- pydantic's own ``str`` embeds each
        # offending ``input_value``.
        reasons = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise StandardMcpConfigError(f"{path}: {reasons}") from None
    return tuple(config.standard_mcp_servers)


def render_standard_entries(
    servers: Sequence[StandardMcpServer], *, state_dir: Path
) -> dict[str, dict[str, Any]]:
    """The ``mcpServers`` entries for ``servers``, in configured order.

    A server without secrets is its own command verbatim. A server with
    secrets runs through the stable deployed launcher (the same file
    every installed hook binds to, so it survives runtime activations)
    as ``mcp-keychain-exec --server <name> --secret-env
    NAME=service:account ... -- <command...>``: Keychain references on
    the argv, never a value."""

    entries: dict[str, dict[str, Any]] = {}
    for server in servers:
        if not server.keychain_env:
            entries[server.name] = {
                "type": "stdio",
                "command": server.command[0],
                "args": list(server.command[1:]),
            }
            continue
        args = [KEYCHAIN_EXEC_COMMAND, "--server", server.name]
        for env_name, ref in server.keychain_env.items():
            args += ["--secret-env", f"{env_name}={ref.service}:{ref.account}"]
        args += ["--", *server.command]
        entries[server.name] = {
            "type": "stdio",
            "command": str(stable_launcher_path(state_dir)),
            "args": args,
        }
    return entries


def keychain_exec(
    *,
    server: str,
    secret_specs: Sequence[str],
    command: Sequence[str],
    keychain: Keychain | None = None,
    environ: Mapping[str, str] | None = None,
    execvpe: Callable[[str, Sequence[str], Mapping[str, str]], object] | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Read each secret from the Keychain and exec ``command`` with them
    in its environment only. Returns (instead of exec'ing) only on
    refusal, with one stderr line that never carries a secret value."""

    err = stderr if stderr is not None else sys.stderr
    target = list(command)
    if target and target[0] == "--":
        target = target[1:]

    def refuse(reason: str, code: int = 2) -> int:
        print(f"harness mcp {server}: {reason}; server not started", file=err)
        return code

    if not target:
        return refuse("no server command after --")
    parsed: list[tuple[str, str, str]] = []
    for spec in secret_specs:
        match = _SECRET_SPEC.fullmatch(spec)
        if match is None:
            return refuse("malformed --secret-env (want NAME=service:account)")
        problem = secret_ref_problem(match["env"], match["service"])
        if problem is not None:
            return refuse(f"refused --secret-env: {problem}")
        parsed.append((match["env"], match["service"], match["account"]))
    reader = keychain if keychain is not None else Keychain()
    env = dict(os.environ if environ is None else environ)
    for env_name, service, account in parsed:
        where = f"keychain item service={service} account={account} for {env_name}"
        try:
            env[env_name] = reader.read_classified(service, account)
        except KeychainItemMissing:
            return refuse(f"{where} is missing", KEYCHAIN_EXEC_UNAVAILABLE_EXIT)
        except (KeychainReadError, OSError):
            # KeychainReadError's message is fixed and value-free; an
            # OSError (``security`` not runnable) names at most a path.
            return refuse(f"{where} could not be read", KEYCHAIN_EXEC_UNAVAILABLE_EXIT)
    try:
        (os.execvpe if execvpe is None else execvpe)(target[0], target, env)
    except OSError as error:
        # Never ``str(error)``-with-env: only the errno name and argv[0].
        return refuse(
            f"cannot exec {target[0]!r} ({type(error).__name__})",
            KEYCHAIN_EXEC_UNAVAILABLE_EXIT,
        )
    return 0
