"""049 Task 2: drafting an MCP install from the orchestrator's tool input
(spec 2026-11-03-049 §5.1).

The input names the server in exactly one form: a `url`, an absolute
`command` with `args`, a `.mcp.json` `snippet`, or a `package`
(`npm:<pkg>[@ver]`, `pypi:<pkg>[==ver]`). A launcher command (`npx -y x`,
`uvx x`) becomes a package draft: Core installs the package at an exact
version and pins the installed binary (Task 4). Any value in a snippet's
`env` or `headers` is dropped and only its key kept; the operator enters
values on the card.

The operator's own stored message must name the server, its URL's host or
its package (D12), so text the orchestrator read elsewhere (a README, a tool
result) cannot start an install by itself.

Nothing here holds a value: the Draft's definition is the canonical one
(`mcp_pins.canonical`: env and header KEYS), and no error text quotes an
input's value.
"""

# 049 Task 2
import json
import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from switchboard.core import mcp_pins
from switchboard.core.mcp_installs import (
    KEY_RE,
    SCOPE_ORCHESTRATOR,
    InstallError,
    check_name,
    scope_key,
)
from switchboard.core.mcp_pins import CODE_ENV, CODE_ENV_PREFIXES, ServerDef, q
from switchboard.runtimes.connectors import claude_server

if TYPE_CHECKING:
    from switchboard.config import Config

FORMS = ("url", "command", "snippet", "package")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_KEYS = 32
MAX_ARGS = 64
MAX_ARG = 1024
NPM_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
PYPI_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
VERSION = re.compile(r"[0-9][0-9A-Za-z.+_-]{0,63}")
# A URL query parameter that looks like a credential: the URL is stored and
# shown, so a secret belongs in a header key instead.
SECRET_PARAM = re.compile(r"key|token|secret|auth|pass|sig|cred", re.I)
# A command-line flag that carries a credential: stored and shown, so the
# value belongs in an env key instead.
SECRET_FLAG = re.compile(
    r"-{1,2}[\w-]*(?:api[-_]?key|token|secret|password)[\w-]*", re.I
)
NPX_FLAGS = frozenset({"-y", "--yes", "-q", "--quiet", "--no-install"})
UVX_FLAGS = frozenset({"-q", "--quiet", "--no-cache", "--isolated"})


class DraftError(InstallError):
    """The draft cannot be made; the text says why (never a value)."""


@dataclass(frozen=True)
class Draft:
    name: str
    scope: str
    definition: dict[str, Any]  # mcp_pins.canonical: keys only, never values
    package: dict[str, Any] | None
    dropped_values: bool


# --- launchers ------------------------------------------------------------------


def _split_npm(spec: str) -> tuple[str, str | None]:
    at = spec.rfind("@")
    if at > 0:
        return spec[:at], spec[at + 1 :]
    return spec, None


def _version(raw: str | None, what: str) -> str | None:
    if raw is None or raw in ("", "latest"):
        return None
    if not VERSION.fullmatch(raw):
        raise DraftError(
            f"{what} must name an exact version (like 1.2.3) or none, not a range"
        )
    return raw


def package_from_launcher(command: str, args: Sequence[str]) -> dict[str, Any] | None:
    """`npx [-y] pkg[@v] ...` -> an npm package, `uvx [--from pkg] x[==v]
    ...` or `uv tool run ...` -> a PyPI package; None for any other
    command. DraftError for a launcher line this cannot read safely."""
    name = Path(command).name
    rest = list(args)
    if name == "uv" and rest[:2] == ["tool", "run"]:
        name, rest = "uvx", rest[2:]
    if name == "npx":
        while rest and rest[0] in NPX_FLAGS:
            rest.pop(0)
        if not rest or rest[0].startswith("-"):
            raise DraftError("the npx line has a flag Switchboard cannot read")
        pkg, ver = _split_npm(rest.pop(0))
        if not NPM_NAME.fullmatch(pkg):
            raise DraftError(f"{q(pkg)} is not an npm package name")
        return {
            "manager": "npm",
            "package": pkg,
            "version": _version(ver, "the npm package"),
            "args": rest,
        }
    if name == "uvx":
        source: str | None = None
        while rest and rest[0].startswith("-"):
            flag = rest.pop(0)
            if flag == "--from" and rest:
                source = rest.pop(0)
            elif flag not in UVX_FLAGS:
                raise DraftError("the uvx line has a flag Switchboard cannot read")
        if not rest:
            raise DraftError("the uvx line names no command")
        entry_spec = rest.pop(0)
        entry, _, entry_ver = entry_spec.partition("==")
        if "@" in entry:
            entry, _, entry_ver = entry.partition("@")
        pkg_spec = source if source is not None else entry_spec
        pkg, _, ver = pkg_spec.partition("==")
        if "@" in pkg:
            pkg, _, ver = pkg.partition("@")
        if source is None:
            ver = entry_ver
        for label, value in (("package", pkg), ("command", entry)):
            if not PYPI_NAME.fullmatch(value):
                raise DraftError(f"{q(value)} is not a PyPI {label} name")
        return {
            "manager": "pypi",
            "package": pkg,
            "version": _version(ver or None, "the PyPI package"),
            "entry": entry,
            "args": rest,
        }
    return None


def parse_package(text: str) -> dict[str, Any]:
    """`npm:<pkg>[@ver]` or `pypi:<pkg>[==ver]` -> a package dict."""
    manager, sep, spec = text.partition(":")
    if not sep:
        raise DraftError("a package is npm:<name>[@version] or pypi:<name>[==version]")
    if manager == "npm":
        pkg, ver = _split_npm(spec)
        if not NPM_NAME.fullmatch(pkg):
            raise DraftError(f"{q(pkg)} is not an npm package name")
        return {
            "manager": "npm",
            "package": pkg,
            "version": _version(ver, "the npm package"),
            "args": [],
        }
    if manager == "pypi":
        pkg, _, ver = spec.partition("==")
        if not PYPI_NAME.fullmatch(pkg):
            raise DraftError(f"{q(pkg)} is not a PyPI package name")
        return {
            "manager": "pypi",
            "package": pkg,
            "version": _version(ver or None, "the PyPI package"),
            "entry": pkg,
            "args": [],
        }
    raise DraftError("a package is npm:<name>[@version] or pypi:<name>[==version]")


# --- checks --------------------------------------------------------------------


def _keys(raw: Any, what: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(k, str) for k in raw):
        raise DraftError(f"{what} must be a list of names")
    if len(raw) > MAX_KEYS:
        raise DraftError(f"{what} has more than {MAX_KEYS} names")
    for k in raw:
        if not KEY_RE.fullmatch(k):
            raise DraftError(f"{what}: {q(k)} is not a key name")
    return list(dict.fromkeys(raw))


def _code_env(keys: Sequence[str]) -> None:
    for k in keys:
        if k in CODE_ENV or k.startswith(CODE_ENV_PREFIXES):
            raise DraftError(
                f"the env key {q(k)} makes a program load code from elsewhere; "
                "it cannot be part of an installed server"
            )


def _check_url(url: Any) -> str:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise DraftError("the url must be a non-empty string")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.username is not None or parts.password is not None:
        raise DraftError(
            "the url carries a user or password; put the credential in a "
            "header key instead and fill it on the card"
        )
    secure = parts.scheme == "https" and bool(host)
    if not secure and not (parts.scheme == "http" and host in LOCAL_HOSTS):
        raise DraftError("the url must be https (plain http only for localhost)")
    for key, _ in parse_qsl(parts.query, keep_blank_values=True):
        if SECRET_PARAM.search(key):
            raise DraftError(
                f"the url's query parameter {q(key)} looks like a credential; "
                "put it in a header key instead and fill it on the card"
            )
    return url


def _args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise DraftError("args must be a list of strings")
    if len(raw) > MAX_ARGS or any(len(a) > MAX_ARG for a in raw):
        raise DraftError("args are too long")
    _secret_flags(raw)
    return list(raw)


def _secret_flags(args: Sequence[str]) -> None:
    for i, a in enumerate(args):
        flag, eq, _ = a.partition("=")
        if not SECRET_FLAG.fullmatch(flag):
            continue
        nxt = args[i + 1] if i + 1 < len(args) else None
        if eq or (nxt is not None and not nxt.startswith("-")):
            raise DraftError(
                f"the argument {q(flag)} carries a credential; pass it as an env "
                "key instead and fill it on the card"
            )


def _snippet(raw: Any, name: str) -> tuple[ServerDef, bool]:
    """One server of a `.mcp.json` snippet with every value dropped (empty
    strings), and whether any value was dropped."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise DraftError("the snippet is not valid JSON") from exc
    if not isinstance(raw, dict):
        raise DraftError("the snippet must be a JSON object")
    servers = raw.get("mcpServers", raw) if "mcpServers" in raw else raw
    if not isinstance(servers, dict) or len(servers) != 1:
        raise DraftError("the snippet must define exactly one server")
    (only,) = servers.values()
    dropped = False
    if isinstance(only, dict):
        only = dict(only)
        for field in ("env", "headers"):
            values = only.get(field)
            if isinstance(values, dict):
                dropped = dropped or any(v != "" for v in values.values())
                only[field] = {str(k): "" for k in values}
    try:
        (d,) = mcp_pins.parse_claude_defs({"mcpServers": {name: only}}, "the snippet")
    except ValueError as exc:
        # parse_claude_defs names keys and shapes, never values.
        raise DraftError(str(exc)) from exc
    return d, dropped


def _named(message_text: str, name: str, extra: Sequence[str]) -> bool:
    text = message_text.casefold()
    for cand in (name, *extra):
        cand = (cand or "").casefold().strip()
        if len(cand) >= 2 and cand in text:
            return True
    return False


def _hosts(url: str) -> list[str]:
    host = (urlsplit(url).hostname or "").lower()
    out = [host]
    labels = host.split(".")
    if len(labels) > 2:
        out.append(".".join(labels[-2:]))  # mcp.sentry.dev -> sentry.dev
        out.append(labels[-2])  # sentry
    return out


def pasted_values(args: dict[str, Any]) -> list[str]:
    """The env and header values a pasted snippet carried: only for cutting
    them out of the audited copy of the operator's message (never stored)."""
    raw = args.get("snippet")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return []
    if not isinstance(raw, dict):
        return []
    servers = raw.get("mcpServers", raw)
    out: list[str] = []
    for server in servers.values() if isinstance(servers, dict) else ():
        for field in ("env", "headers"):
            values = server.get(field) if isinstance(server, dict) else None
            if isinstance(values, dict):
                out += [v for v in values.values() if isinstance(v, str)]
    return out


# --- the draft ------------------------------------------------------------------


def _scope(raw: Any) -> str:
    if raw is None or raw == "orchestrator":
        return SCOPE_ORCHESTRATOR
    if isinstance(raw, dict):
        return scope_key(str(raw.get("kind") or "orchestrator"), raw.get("repo"))
    raise DraftError("scope is {kind: orchestrator|jam|builders, repo}")


def _def(
    name: str,
    transport: str,
    *,
    command: str | None = None,
    args: Sequence[str] = (),
    url: str | None = None,
    env_keys: Sequence[str] = (),
    header_keys: Sequence[str] = (),
) -> dict[str, Any]:
    d = ServerDef(
        name=name,
        transport=transport,  # type: ignore[arg-type]
        command=command,
        args=tuple(args),
        url=url,
        env=dict.fromkeys(env_keys, ""),
        cwd=None,
        headers=dict.fromkeys(header_keys, ""),
    )
    return mcp_pins.canonical(d)


def draft(
    args: dict[str, Any],
    *,
    message_text: str,
    connectors: Sequence[str] = (),
    roots: Sequence[Path] = (),
) -> Draft:
    """The install the tool input describes. DraftError naming what is
    wrong; never quotes a value."""
    name = check_name(args.get("name"))  # type: ignore[arg-type]
    for c in connectors:
        if name in (c.strip().casefold(), claude_server(c).casefold()):
            raise DraftError(f"{q(name)} is the name of a connected connector")
    scope = _scope(args.get("scope"))
    given = [f for f in FORMS if args.get(f) not in (None, "", [], {})]
    if len(given) != 1:
        raise DraftError("give exactly one of url, command, snippet or package")
    form = given[0]
    env_keys = _keys(args.get("env_keys"), "env_keys")
    header_keys = _keys(args.get("header_keys"), "header_keys")
    dropped = False
    package: dict[str, Any] | None = None
    mention: list[str] = []
    if form == "snippet":
        d, dropped = _snippet(args["snippet"], name)
        env_keys = list(dict.fromkeys([*d.env, *env_keys]))
        header_keys = list(dict.fromkeys([*d.headers, *header_keys]))
        if d.transport == "stdio":
            assert d.command is not None
            form, cmd, cmd_args = "command", d.command, _args(list(d.args))
        else:
            form, url, transport = "url", d.url, d.transport
    elif form == "command":
        cmd = args["command"]
        if not isinstance(cmd, str):
            raise DraftError("command must be a string")
        cmd_args = _args(args.get("args"))
        if not cmd_args and " " in cmd.strip():
            try:
                cmd, *cmd_args = shlex.split(cmd)
            except ValueError as exc:
                raise DraftError("the command line cannot be split") from exc
            _args(cmd_args)
    elif form == "url":
        url, transport = args["url"], str(args.get("transport") or "http")
    if form == "url":
        if transport not in ("http", "sse"):
            raise DraftError("a url server's transport is http or sse")
        url = _check_url(url)
        if env_keys:
            raise DraftError("a url server takes header keys, not env keys")
        definition = _def(name, transport, url=url, header_keys=header_keys)
        mention = _hosts(url)
    else:
        if header_keys:
            raise DraftError("a command server takes env keys, not header keys")
        _code_env(env_keys)
        if form == "package":
            if not isinstance(args["package"], str):
                raise DraftError("package must be a string")
            package = parse_package(args["package"])
            package["args"] = _args(args.get("args"))
        else:
            package = package_from_launcher(cmd, cmd_args)
        if package is not None:
            mention = [package["package"], package["package"].rsplit("/", 1)[-1]]
            definition = _def(name, "stdio", args=package["args"], env_keys=env_keys)
        else:
            if not os.path.isabs(cmd):
                raise DraftError(
                    f"the command must be an absolute path, not {q(Path(cmd).name)}"
                )
            d = ServerDef(
                name, "stdio", cmd, tuple(cmd_args), None,
                dict.fromkeys(env_keys, ""), None,
            )  # fmt: skip
            try:
                mcp_pins.hash_files(d, roots)
            except mcp_pins.PinProblem as exc:
                raise DraftError(str(exc)) from exc
            definition = mcp_pins.canonical(d)
            mention = [Path(cmd).name]
    if set(env_keys) & set(header_keys):
        raise DraftError("a key cannot be both an env key and a header key")
    if not _named(message_text, name, mention):
        raise DraftError("the operator's message does not name this server")
    return Draft(
        name=name,
        scope=scope,
        definition=definition,
        package=package,
        dropped_values=dropped,
    )


def draft_for(config: "Config", args: dict[str, Any], *, message_text: str) -> Draft:
    """`draft` with the daemon's connector names and agent-writable roots."""
    return draft(
        args,
        message_text=message_text,
        connectors=config.settings.connectors.claude,
        roots=mcp_pins.forbidden_roots(config),
    )


# end 049 Task 2
