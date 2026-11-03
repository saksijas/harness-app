"""049: MCP servers installed from chat (spec 2026-11-03-049 §4, §5).

An install is a Core-held record (`mcp_installs`): the scope it loads into
(`@orchestrator`, `@jam:<alias>`, `@builders:<alias>`), the server's canonical
definition (env and header KEYS only), the package Core installed instead of
a launcher, the probe's tool list and pin hashes, and its state. On approve
Core writes one `mcp_pins` row under the scope key (`mcp_pins.pin_one`) and
every load re-verifies the server against that pin.

Secret values live only in `<state_dir>/mcp-secrets/<install_id>.json` (0600,
directory 0700, in `config.core_secrets` so every run's sandbox denies
reading them). They never reach the database, an event, a log, an API
response, a tool result or an exception's text.
"""

# 049 Task 1
import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from switchboard.core.mcp_pins import ServerDef, q
from switchboard.core.service import NotFound
from switchboard.core.store import new_id

if TYPE_CHECKING:
    from switchboard.config import Config
    from switchboard.core.service import Core

SUBJECT = "mcp_install"
SCOPE_ORCHESTRATOR = "@orchestrator"
SCOPE_KINDS = ("orchestrator", "jam", "builders")
ScopeKind = Literal["orchestrator", "jam", "builders"]
OPEN_STATES = frozenset({"needs_secrets", "installing", "probing", "ready", "failed"})
TERMINAL_STATES = frozenset({"denied", "discarded", "superseded", "removed"})
STATES = OPEN_STATES | TERMINAL_STATES | {"active"}
# state -> the states it may move to (anything else is WrongState).
TRANSITIONS: dict[str, frozenset[str]] = {
    "needs_secrets": frozenset(
        {"installing", "probing", "failed", "denied", "discarded"}
    ),
    "installing": frozenset({"probing", "failed"}),
    "probing": frozenset({"ready", "failed"}),
    "ready": frozenset(
        {"active", "removed", "denied", "installing", "probing", "needs_secrets"}
    ),
    "failed": frozenset(
        {"installing", "probing", "needs_secrets", "denied", "discarded"}
    ),
    "active": frozenset({"superseded", "removed"}),
    "denied": frozenset(),
    "discarded": frozenset(),
    "superseded": frozenset(),
    "removed": frozenset(),
}
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
RESERVED = frozenset({"switchboard", "switchboard_worker"})
KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
MAX_VALUE = 8 * 1024  # bytes of one secret value
MAX_TOOLS = 200


class InstallError(ValueError):
    """An install cannot be made; the text says why (no secret in it)."""


class WrongState(Exception):
    """The install is not in a state that allows this (HTTP 409)."""


# --- scopes -------------------------------------------------------------------


def scope_key(kind: str, repo: str | None = None) -> str:
    if kind == "orchestrator":
        if repo:
            raise InstallError("the orchestrator scope takes no repo")
        return SCOPE_ORCHESTRATOR
    if kind not in ("jam", "builders"):
        raise InstallError(f"unknown scope {q(kind)}: orchestrator, jam or builders")
    if not repo:
        raise InstallError(f"the {kind} scope needs a repo alias")
    return f"@{kind}:{repo}"


def parse_scope(key: str) -> tuple[ScopeKind, str | None]:
    if key == SCOPE_ORCHESTRATOR:
        return "orchestrator", None
    for kind in ("jam", "builders"):
        prefix = f"@{kind}:"
        if key.startswith(prefix) and len(key) > len(prefix):
            return kind, key[len(prefix) :]  # type: ignore[return-value]
    raise InstallError(f"not a scope key: {q(key)}")


def scope_label(key: str) -> str:
    """For a card: "the orchestrator", "jams on app", "builders on app"."""
    kind, repo = parse_scope(key)
    if kind == "orchestrator":
        return "the orchestrator"
    return f"{'jams' if kind == 'jam' else 'builders'} on {repo}"


def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise InstallError(
            "a server name is 1 to 40 of a-z, 0-9, _ and -, starting with a "
            "letter or digit"
        )
    if name in RESERVED:
        raise InstallError(f"{q(name)} is reserved for Switchboard's own server")
    return name


# --- records ------------------------------------------------------------------


def _load(raw: str | None) -> Any:
    return None if raw is None else json.loads(raw)


@dataclass(frozen=True)
class Install:
    id: str
    scope: str
    name: str
    action: str
    definition: dict[str, Any]  # mcp_pins.canonical: keys, never values
    package: dict[str, Any] | None
    state: str
    tools: list[dict[str, Any]] | None
    probe_error: str | None
    hashes: dict[str, Any] | None
    pin_id: str | None
    previous_id: str | None
    message_id: str
    created_at: str
    answered_at: str | None
    answered_by: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Install":
        return cls(
            id=row["id"],
            scope=row["scope"],
            name=row["name"],
            action=row["action"],
            definition=json.loads(row["definition_json"]),
            package=_load(row["package_json"]),
            state=row["state"],
            tools=_load(row["tools_json"]),
            probe_error=row["probe_error"],
            hashes=_load(row["hashes_json"]),
            pin_id=row["pin_id"],
            previous_id=row["previous_id"],
            message_id=row["message_id"],
            created_at=row["created_at"],
            answered_at=row["answered_at"],
            answered_by=row["answered_by"],
        )

    @property
    def env_keys(self) -> list[str]:
        return list(self.definition.get("env_keys") or [])

    @property
    def header_keys(self) -> list[str]:
        return list(self.definition.get("header_keys") or [])

    @property
    def keys(self) -> list[str]:
        return [*self.env_keys, *self.header_keys]

    def event_data(self) -> dict[str, Any]:
        """What an event carries: ids, scope, name, state. Never a value."""
        return {
            "scope": self.scope,
            "name": self.name,
            "action": self.action,
            "state": self.state,
            "previous_id": self.previous_id,
            "pin_id": self.pin_id,
        }


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


def create(
    core: "Core",
    *,
    scope: str,
    name: str,
    action: str,
    definition: dict[str, Any],
    package: dict[str, Any] | None,
    message_id: str,
    previous_id: str | None = None,
    state: str = "needs_secrets",
) -> Install:
    """Insert a draft. InstallError when an open row of (scope, name)
    exists (the partial unique index decides, so two drafts at once
    cannot both land)."""
    parse_scope(scope)
    check_name(name)
    if action not in ("install", "remove"):
        raise InstallError(f"unknown action {q(action)}")
    if state not in OPEN_STATES:
        raise InstallError(f"a draft cannot start in {state}")
    install_id = new_id("mi")
    try:
        with core.tx():
            core.conn.execute(
                "INSERT INTO mcp_installs (id, scope, name, action, definition_json,"
                " package_json, state, previous_id, message_id, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    install_id, scope, name, action, _dump(definition),
                    _dump(package), state, previous_id, message_id, core.now(),
                ),
            )  # fmt: skip
            got = _get(core, install_id)
            core._event(SUBJECT, install_id, "mcp_install.drafted", **got.event_data())
    except sqlite3.IntegrityError as exc:
        raise InstallError(
            f"an install of {q(name)} for {scope_label(scope)} is already "
            "waiting; approve, deny or discard it first"
        ) from exc
    return got


def _get(core: "Core", install_id: str) -> Install:
    row = core.conn.execute(
        "SELECT * FROM mcp_installs WHERE id = ?", (install_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no MCP install {install_id}")
    return Install.from_row(row)


def get(core: "Core", install_id: str) -> Install:
    return _get(core, install_id)


def list_installs(core: "Core", states: Collection[str] | None = None) -> list[Install]:
    if states is None:
        rows = core.conn.execute(
            "SELECT * FROM mcp_installs ORDER BY created_at, rowid"
        ).fetchall()
    else:
        marks = ",".join("?" * len(states))
        rows = core.conn.execute(
            f"SELECT * FROM mcp_installs WHERE state IN ({marks})"
            " ORDER BY created_at, rowid",
            tuple(states),
        ).fetchall()
    return [Install.from_row(r) for r in rows]


def active(core: "Core", scope: str) -> list[Install]:
    rows = core.conn.execute(
        "SELECT * FROM mcp_installs WHERE scope = ? AND state = 'active' ORDER BY name",
        (scope,),
    ).fetchall()
    return [Install.from_row(r) for r in rows]


def open_for(core: "Core", scope: str, name: str) -> Install | None:
    row = core.conn.execute(
        "SELECT * FROM mcp_installs WHERE scope = ? AND name = ? AND state IN"
        " ('needs_secrets', 'installing', 'probing', 'ready', 'failed')",
        (scope, name),
    ).fetchone()
    return None if row is None else Install.from_row(row)


def active_for(core: "Core", scope: str, name: str) -> Install | None:
    row = core.conn.execute(
        "SELECT * FROM mcp_installs WHERE scope = ? AND name = ? AND state = 'active'",
        (scope, name),
    ).fetchone()
    return None if row is None else Install.from_row(row)


_FIELDS = {
    "tools": ("tools_json", _dump),
    "hashes": ("hashes_json", _dump),
    "package": ("package_json", _dump),
    "definition": ("definition_json", _dump),
    "probe_error": ("probe_error", None),
    "pin_id": ("pin_id", None),
    "answered_at": ("answered_at", None),
    "answered_by": ("answered_by", None),
}


def set_state(
    core: "Core",
    install_id: str,
    state: str,
    *,
    event: str | None = None,
    **fields: Any,
) -> Install:
    """Move an install to `state` (compare-and-set on its current state),
    with the given fields and an optional event. WrongState when the
    transition table does not allow it. Joins the caller's transaction."""
    from switchboard.core.mcp_pins import _tx_or_current

    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    with _tx_or_current(core):
        cur = _get(core, install_id)
        if state not in TRANSITIONS[cur.state]:
            raise WrongState(f"MCP install {install_id} is {cur.state}")
        sets, params = ["state = ?"], [state]
        for key, value in fields.items():
            column, enc = _FIELDS[key]
            sets.append(f"{column} = ?")
            params.append(enc(value) if enc else value)
        changed = core.conn.execute(
            f"UPDATE mcp_installs SET {', '.join(sets)} WHERE id = ? AND state = ?",
            (*params, install_id, cur.state),
        ).rowcount
        if changed != 1:  # pragma: no cover (one writer; defensive)
            raise WrongState(f"MCP install {install_id} changed meanwhile")
        got = _get(core, install_id)
        if event is not None:
            core._event(SUBJECT, install_id, event, **got.event_data())
    return got


# --- secrets --------------------------------------------------------------------


def secrets_dir(config: "Config") -> Path:
    return config.settings.mcp_secrets_dir


def _secrets_path(config: "Config", install_id: str) -> Path:
    if not re.fullmatch(r"mi_[0-9a-f]{1,32}", install_id):
        raise ValueError("not an install id")
    return secrets_dir(config) / f"{install_id}.json"


def write_secrets(config: "Config", install_id: str, values: dict[str, str]) -> None:
    """Store an install's values: directory 0700, file 0600, written to a
    temporary file (O_EXCL, O_NOFOLLOW) and renamed over the old one."""
    path = _secrets_path(config, install_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(sorted(values.items())), fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_secrets(config: "Config", install_id: str) -> dict[str, str]:
    """An install's values ({} without the file). A file that is not a
    JSON object of strings reads as {} (the pin then refuses the server)."""
    path = _secrets_path(config, install_id)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except ValueError:
            return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def filled_keys(config: "Config", install: Install) -> set[str]:
    have = read_secrets(config, install.id)
    return {k for k in install.keys if k in have}


def server_def(
    config: "Config", install: Install, values: dict[str, str] | None = None
) -> ServerDef:
    """The install's ServerDef with its env and header values (from its
    secrets file unless `values` is given). A key with no value is left
    out, so the pin refuses the server (definition differs)."""
    d = install.definition
    have = read_secrets(config, install.id) if values is None else values
    return ServerDef(
        name=install.name,
        transport=d["transport"],
        command=d.get("command"),
        args=tuple(d.get("args") or ()),
        url=d.get("url"),
        env={k: have[k] for k in d.get("env_keys") or () if k in have},
        cwd=d.get("cwd"),
        headers={k: have[k] for k in d.get("header_keys") or () if k in have},
        extra=tuple(sorted((d.get("extra") or {}).items())),
    )


# end 049 Task 1
