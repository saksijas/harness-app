"""049: MCP servers installed from chat (spec 2026-11-03-049 §4, §5).

An install is a Core-held record (`mcp_installs`): the scope it loads into
(`@orchestrator`, `@jam:<alias>`, `@builders:<alias>`), the server's canonical
definition (env and header KEYS only), the package Core installed instead of
a launcher, the probe's tool list and pin hashes, and its state. On approve
Core writes one `mcp_pins` row under the scope key (`mcp_pins.pin_one`) and
every load re-verifies the server against that pin.

Secret values live only in `<state_dir>/mcp-secrets/<install_id>.json` (0600,
directory 0700, inside the state dir that home confinement denies to every
sandboxed command and a server's worker user cannot read; plan E5). They
never reach the database, an event, a log, an API response, a tool result or
an exception's text.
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
from switchboard.core.store import checkpoint_passive, new_id

if TYPE_CHECKING:
    from collections.abc import Sequence

    from switchboard.config import Config
    from switchboard.core.mcp_pins import Pin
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
RESERVED = frozenset({"switchboard", "switchboard_worker", "code_graph"})  # 042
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


def parse_scope_dict(key: str) -> dict[str, Any]:
    """049 Task 7: a scope key as the draft's `scope` input."""
    kind, repo = parse_scope(key)
    return {"kind": kind, "repo": repo}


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


# 049 Task 5: the state machine (spec §5).
WORK_STATES = frozenset({"installing", "probing"})
RESTARTED = "the daemon restarted while this was being checked; Retry"
CHANGED = "it changed since it was checked; Retry"
FIX = "re-install it from chat"


def _bad_value(value: Any) -> bool:
    return (
        not isinstance(value, str)
        or len(value.encode("utf-8")) > MAX_VALUE
        or any(c in value for c in "\r\n\x00")
    )


def hashes_of(d: ServerDef, roots: "Sequence[Path]") -> dict[str, Any]:
    """What approve compares and a pin stores. Blocking file IO."""
    from switchboard.core import mcp_pins

    path, digest, files = mcp_pins.hash_files(d, roots)
    return {
        "definition_sha256": mcp_pins.definition_sha256(d),
        "env_sha256": mcp_pins.env_sha256(d),
        "command_path": path,
        "command_sha256": digest,
        "file_args": files,
    }


def _pin_hashes(p: "Pin") -> dict[str, Any]:
    return {
        "definition_sha256": p.definition_sha256,
        "env_sha256": p.env_sha256,
        "command_path": p.command_path,
        "command_sha256": p.command_sha256,
        "file_args": list(p.file_args),
    }


class McpInstaller:
    """Drives an install from its draft to `active` (or `removed`). The
    probe and the package install are injectable for tests. Every error
    text it stores or raises is one cleaned line with the install's values
    redacted."""

    def __init__(
        self,
        core: "Core",
        config: "Config",
        *,
        prober: Any = None,
        packager: Any = None,
        roots: "Sequence[Path] | None" = None,
    ) -> None:
        self.core = core
        self.config = config
        self._prober = prober
        self._packager = packager
        self._roots = None if roots is None else tuple(roots)
        self._tasks: set[Any] = set()

    def roots(self) -> tuple[Path, ...]:
        from switchboard.core.mcp_pins import forbidden_roots

        return self._roots if self._roots is not None else forbidden_roots(self.config)

    # --- drafting ------------------------------------------------------------

    def _next(self, row: Install) -> str:
        if row.package is not None and not row.package.get("dir"):
            return "installing"
        return "probing"

    def _missing(self, row: Install) -> list[str]:
        have = read_secrets(self.config, row.id)
        return [k for k in row.keys if k not in have]

    def start(self, draft: Any, message_id: str) -> Install:
        """Store a draft; a re-pin when the name is active in its scope (the
        previous install's values are copied for the keys both have)."""
        prev = active_for(self.core, draft.scope, draft.name)
        row = create(
            self.core,
            scope=draft.scope,
            name=draft.name,
            action="install",
            definition=draft.definition,
            package=draft.package,
            message_id=message_id,
            previous_id=prev.id if prev else None,
        )
        if prev is not None:
            old = read_secrets(self.config, prev.id)
            kept = {k: v for k, v in old.items() if k in row.keys}
            if kept:
                write_secrets(self.config, row.id, kept)
        if not self._missing(row):
            row = set_state(self.core, row.id, self._next(row))
        return row

    def draft_remove(self, scope: str, name: str, message_id: str) -> Install:
        prev = active_for(self.core, scope, name)
        if prev is None:
            raise InstallError(f"{q(name)} is not installed for {scope_label(scope)}")
        row = create(
            self.core,
            scope=scope,
            name=name,
            action="remove",
            definition=prev.definition,
            package=prev.package,
            message_id=message_id,
            previous_id=prev.id,
            state="ready",
        )
        return self._copy_tools(row, prev)

    def _copy_tools(self, row: Install, prev: Install) -> Install:
        """The removal card lists what goes away: the active install's tools."""
        with self.core.tx():
            self.core.conn.execute(
                "UPDATE mcp_installs SET tools_json = ? WHERE id = ?",
                (_dump(prev.tools), row.id),
            )
        return get(self.core, row.id)

    # --- secrets -------------------------------------------------------------

    def save_secrets(self, install_id: str, values: dict[str, Any]) -> Install:
        """Store values for declared keys (merged with the stored ones). A
        complete set moves the install on (re-probed: the values changed)."""
        row = get(self.core, install_id)
        if row.action != "install" or row.state not in (
            "needs_secrets", "failed", "ready",
        ):  # fmt: skip
            raise WrongState(f"MCP install {install_id} is {row.state}")
        if not isinstance(values, dict) or not values:
            raise InstallError("no values given")
        unknown = [k for k in values if k not in row.keys]
        if unknown:
            raise InstallError(f"{q(str(unknown[0]))} is not a key of this server")
        for k, v in values.items():
            if _bad_value(v):
                raise InstallError(
                    f"the value of {q(k)} must be one line of at most "
                    f"{MAX_VALUE // 1024} KB"
                )
        merged = {**read_secrets(self.config, row.id), **values}
        write_secrets(self.config, row.id, merged)
        if self._missing(row):
            if row.state != "needs_secrets":
                row = set_state(self.core, row.id, "needs_secrets")
            return row
        return set_state(self.core, row.id, self._next(row))

    # --- checking --------------------------------------------------------------

    def _fail(self, row: Install, exc: BaseException) -> Install:
        from switchboard.core.mcp_probe import redact_values
        from switchboard.steps import clean

        values = read_secrets(self.config, row.id).values()
        line = clean(redact_values(str(exc), values)) or "the check failed"
        return set_state(
            self.core, row.id, "failed", event="mcp_install.failed", probe_error=line
        )

    async def advance(self, install_id: str) -> Install:
        """installing -> probing -> ready | failed. Returns the row as it
        ends; a row in another state is returned as it is."""
        import asyncio

        from switchboard.core import mcp_pins
        from switchboard.core.mcp_packages import PackageError
        from switchboard.core.mcp_probe import ProbeError

        row = get(self.core, install_id)
        try:
            if row.state == "installing":
                assert row.package is not None
                packager = self._packager
                if packager is None:
                    from switchboard.core.mcp_packages import install as packager
                values = read_secrets(self.config, row.id)
                env = {k: values[k] for k in row.env_keys if k in values}
                package, d = await packager(
                    self.config, row.id, row.name, row.package, env=env
                )
                row = set_state(
                    self.core, row.id, "probing",
                    package=package, definition=mcp_pins.canonical(d),
                )  # fmt: skip
            if row.state == "probing":
                d = server_def(self.config, row)
                prober = self._prober
                if prober is None:
                    from switchboard.core.mcp_probe import probe as prober
                tools = await prober(d)
                hashes = await asyncio.to_thread(hashes_of, d, self.roots())
                row = get(self.core, row.id)
                if row.state != "probing":  # discarded or failed meanwhile
                    return row
                row = set_state(
                    self.core, row.id, "ready", event="mcp_install.ready",
                    tools=tools[:MAX_TOOLS], hashes=hashes, probe_error=None,
                )  # fmt: skip
        except (ProbeError, PackageError, mcp_pins.PinProblem, OSError) as exc:
            return self._fail(get(self.core, install_id), exc)
        return row

    def kick(self, install_id: str) -> None:
        """Run `advance` in the background (the API and the tool return at
        once); a crash fails the install rather than leaving it hanging."""
        import asyncio

        async def go() -> None:
            try:
                await self.advance(install_id)
            except Exception as exc:  # stored as one clean line
                with contextlib.suppress(Exception):
                    row = get(self.core, install_id)
                    if row.state in WORK_STATES:
                        self._fail(row, exc)

        task = asyncio.get_running_loop().create_task(go())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- answers ---------------------------------------------------------------

    def approve(self, install_id: str, by: str) -> Install:
        """One tap: pin and activate (or unpin and remove), in one
        transaction. Refuses when the server's files, definition or values
        differ from what the probe checked (TOCTOU, Review Focus 2)."""
        from switchboard.core import mcp_pins

        row = get(self.core, install_id)
        if row.state != "ready":
            raise WrongState(f"MCP install {install_id} is {row.state}")
        now = self.core.now()
        if row.action == "remove":
            with self.core.tx():
                mcp_pins.unpin(self.core, row.scope, "claude", row.name, by)
                got = set_state(
                    self.core, row.id, "removed", event="mcp_install.removed",
                    answered_at=now, answered_by=by,
                )  # fmt: skip
                if row.previous_id is not None:
                    prev = get(self.core, row.previous_id)
                    if prev.state == "active":
                        set_state(self.core, prev.id, "removed")
            checkpoint_passive(self.core.conn)  # 049 Task 11: doctor reads the file
            return got
        d = server_def(self.config, row)
        try:
            with self.core.tx():
                pin = mcp_pins.pin_one(
                    self.core, row.scope, "claude", d, by, roots=self.roots()
                )
                if _pin_hashes(pin) != row.hashes:
                    raise WrongState(f"{q(row.name)}: {CHANGED}")
                got = set_state(
                    self.core, row.id, "active", event="mcp_install.approved",
                    pin_id=pin.id, answered_at=now, answered_by=by,
                )  # fmt: skip
                if row.previous_id is not None:
                    prev = get(self.core, row.previous_id)
                    if prev.state == "active":
                        set_state(
                            self.core, prev.id, "superseded",
                            event="mcp_install.superseded",
                        )  # fmt: skip
        except mcp_pins.PinProblem as exc:
            raise WrongState(f"{q(row.name)}: {CHANGED}") from exc
        checkpoint_passive(self.core.conn)  # 049 Task 11: doctor reads the file
        return got

    def deny(self, install_id: str, by: str) -> Install:
        row = get(self.core, install_id)
        if row.state not in ("needs_secrets", "ready", "failed"):
            raise WrongState(f"MCP install {install_id} is {row.state}")
        return set_state(
            self.core, install_id, "denied", event="mcp_install.denied",
            answered_at=self.core.now(), answered_by=by,
        )  # fmt: skip

    def discard(self, install_id: str, by: str) -> Install:
        row = get(self.core, install_id)
        if row.state not in ("needs_secrets", "failed"):
            raise WrongState(f"MCP install {install_id} is {row.state}")
        return set_state(
            self.core, install_id, "discarded", event="mcp_install.discarded",
            answered_at=self.core.now(), answered_by=by,
        )  # fmt: skip

    def retry(self, install_id: str) -> Install:
        row = get(self.core, install_id)
        if row.action != "install" or row.state not in ("failed", "ready"):
            raise WrongState(f"MCP install {install_id} is {row.state}")
        if self._missing(row):
            return set_state(self.core, install_id, "needs_secrets")
        return set_state(self.core, install_id, self._next(row))

    def expire_on_start(self) -> list[str]:
        """Daemon start: a check that was running died with the process."""
        out = []
        for row in list_installs(self.core, WORK_STATES):
            with contextlib.suppress(WrongState):
                set_state(
                    self.core, row.id, "failed", event="mcp_install.failed",
                    probe_error=RESTARTED,
                )  # fmt: skip
                out.append(row.id)
        return out

    # --- the card ----------------------------------------------------------------

    def diff(self, row: Install) -> dict[str, Any] | None:
        """A re-pin's changes against the install it replaces (None when it
        replaces nothing). Keys and names only, never a value."""
        if row.previous_id is None or row.action != "install":
            return None
        prev = get(self.core, row.previous_id)
        a, b = prev.definition, row.definition
        changed = [
            k for k in ("transport", "command", "args", "url")
            if a.get(k) != b.get(k)
        ]  # fmt: skip
        old_tools = {t["name"] for t in prev.tools or ()}
        new_tools = {t["name"] for t in row.tools or ()}
        old_keys, new_keys = set(prev.keys), set(row.keys)
        return {
            "changed": changed,
            "keys_added": sorted(new_keys - old_keys),
            "keys_removed": sorted(old_keys - new_keys),
            "version_from": (prev.package or {}).get("version"),
            "version_to": (row.package or {}).get("version"),
            "tools_added": sorted(new_tools - old_tools)
            if row.tools is not None
            else [],
            "tools_removed": sorted(old_tools - new_tools)
            if row.tools is not None
            else [],
        }


# end 049 Task 5


# 049 Task 8: loading an active install (spec §6, §8). Every open re-reads
# the scope's active installs and their values and checks each against its
# live pin; a mismatch skips that one server (an event; a run note) and the
# rest load.
@dataclass(frozen=True)
class Loaded:
    server: ServerDef  # with its values: never logged, never stored
    read_only: frozenset[str]  # tool names the probe saw readOnlyHint on
    install_id: str


def _check_loads(
    pins: "Any", items: "list[tuple[ServerDef, Install]]"
) -> "tuple[list[tuple[ServerDef, Install]], list[tuple[Install, str]]]":
    """Blocking (hashing): the items that match their pin, and the refused
    ones with what differs (no value in it)."""
    from switchboard.core import mcp_pins

    known = pins.by_name()
    ok, refused = [], []
    for d, row in items:
        what = mcp_pins._mismatch(known.get(d.name), d, pins.roots, None)
        if what is None:
            ok.append((d, row))
        else:
            refused.append((row, what))
    return ok, refused


async def load(
    core: "Core", config: "Config", scope: str
) -> tuple[list[Loaded], list[str]]:
    """The scope's active installs that match their pins, and one line per
    refused one ("<name> changed since it was pinned (...); re-install it
    from chat"), each also an `mcp_install.refused` event."""
    import asyncio

    from switchboard.core import mcp_pins

    rows = active(core, scope)
    if not rows:
        return [], []
    pins = mcp_pins.pin_set(core, config, scope, "claude")
    items = [(server_def(config, r), r) for r in rows]
    ok, refused = await asyncio.to_thread(_check_loads, pins, items)
    notes = []
    for row, what in refused:
        line = f"installed MCP server {row.name} {what}; {FIX}"
        notes.append(line)
        core.record_event(
            SUBJECT, row.id, "mcp_install.refused", scope=scope, name=row.name,
            reason=what,
        )  # fmt: skip
    loaded = [
        Loaded(
            server=d,
            read_only=frozenset(
                t["name"] for t in row.tools or () if t.get("read_only")
            ),
            install_id=row.id,
        )
        for d, row in ok
    ]
    return loaded, notes


# end 049 Task 8
