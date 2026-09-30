"""INFRA-586 / INFRA-602: the account usage census, driven through
``cli.main(["usage-census", "--json", ...])`` with fake ports.

No test here runs ``claude`` or ``security``, touches a real seat,
canonical store or Keychain item, reads a real process list or opens a
live database: every account store is a file under ``tmp_path``
(:class:`FakeKeychain`), every seat folder is a tmp directory, the
process list is a fake and every HTTP exchange is a fake opener."""

from __future__ import annotations

import email.message
import hashlib
import http.client
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli, usage_census
from hermes_orchestrator.account_switch import (
    SECURITY_STDIN_MAX_LINE,
    CredentialItemUnreadable,
    ProfileCapacityEvidence,
    SecurityCommandCredentialStore,
    _config_dir_fingerprint,
)
from hermes_orchestrator.cells import record_provider_limit_observation
from hermes_orchestrator.claude import MONTHLY_SPEND_LIMIT_KIND
from hermes_orchestrator.db import BUSY_TIMEOUT_ENV, Database
from hermes_orchestrator.keychain import KeychainItemMissing
from hermes_orchestrator.profiles import (
    AccountRegistry,
    ProfileConfig,
    ProfileRegistry,
    load_launch_profiles,
    monthly_spend_refusal,
    own_capacity_refusal,
    session_capacity_refusal,
)
from hermes_orchestrator.usage_census import (
    CAPACITY_SOURCE,
    CanonicalAccessRead,
    CapacityRow,
    CensusPorts,
    CensusStatus,
    DatabaseCapacitySink,
    LiveProcesses,
    OAuthAccountUsageRead,
    OAuthTokenRefresh,
    OAuthUsageOutcome,
    SinkResult,
)

SEATS = ("max-a", "max-b", "max-c")
ACCOUNTS = ("a", "b", "c", "d")
#: The default stored login of each seat (``.claude.json``).
DEFAULT_LOGINS = {"max-a": "a", "max-b": "b", "max-c": "c"}


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def _email(account: str) -> str:
    return f"{account}@example.invalid"


def _uuid(account: str) -> str:
    return f"00000000-0000-4000-8000-00000000000{ACCOUNTS.index(account)}"


def _merge_json(path: Path, **fields: Any) -> None:
    document = json.loads(path.read_text()) if path.exists() else {}
    document.update(fields)
    path.write_text(json.dumps(document))


def _oauth_body(
    *,
    five: float | None = 11.0,
    seven: float | None = 22.0,
    fable: float | None = None,
    five_resets: datetime | None = None,
    seven_resets: datetime | None = None,
    fable_resets: datetime | None = None,
) -> dict[str, Any]:
    """A ``GET /api/oauth/usage`` body in the shape the client caches as
    ``cachedUsageUtilization.utilization`` (the body shape itself is
    unverified live): top-level windows whose ``utilization`` may be a
    JSON float, ``seven_day_opus`` / ``seven_day_sonnet`` ``null``, and
    the Fable meter as a ``limits[]`` ``weekly_scoped`` entry."""

    now = datetime.now(UTC)
    five_resets = five_resets or now + timedelta(hours=2)
    seven_resets = seven_resets or now + timedelta(days=4)

    def window(used: float | None, resets: datetime) -> dict[str, Any] | None:
        if used is None:
            return None
        return {"utilization": float(used), "resets_at": resets.isoformat()}

    body: dict[str, Any] = {
        "five_hour": window(five, five_resets),
        "seven_day": window(seven, seven_resets),
        "seven_day_oauth_apps": None,
        "seven_day_opus": None,
        "seven_day_sonnet": None,
        "extra_usage": None,
        "limits": [],
    }
    if fable is not None:
        body["limits"].append(
            {
                "kind": "weekly_scoped",
                "scope": {"model": {"display_name": "Fable"}},
                "percent": fable,
                "resets_at": (fable_resets or seven_resets).isoformat(),
            }
        )
    return body


def _credential(
    access: str, refresh: str | None, expires: datetime | None
) -> dict[str, Any]:
    """A ``claudeAiOauth`` object in the native client's shape."""

    credential: dict[str, Any] = {
        "accessToken": access,
        "scopes": ["user:inference", "user:profile", "user:sessions:claude_code"],
        "subscriptionType": "max",
        "rateLimitTier": "default_claude_max_20x",
    }
    if refresh is not None:
        credential["refreshToken"] = refresh
    if expires is not None:
        credential["expiresAt"] = _ms(expires)
    return credential


#: The only word shapes ``security -i``'s own splitter (not POSIX) reads
#: verbatim: a plain word, or a single-quoted run with no quote and no
#: backslash inside.
_SECURITY_I_WORD = re.compile(r"'([A-Za-z0-9._~ -]*)'|([A-Za-z0-9._~-]+)")


def _security_i_words(line: str) -> list[str]:
    """Split one ``security -i`` stdin line the way the real one would
    for the forms it reads verbatim; any other form (a double quote, a
    backslash, an unterminated quote, a second line, an oversized line)
    fails the test instead of being guessed at."""

    assert line.endswith("\n") and line.count("\n") == 1
    assert len(line.encode("utf-8")) <= SECURITY_STDIN_MAX_LINE
    words: list[str] = []
    for part in _quoted_parts(line[:-1]):
        match = _SECURITY_I_WORD.fullmatch(part)
        assert match is not None, "a word security -i could read differently"
        words.append(match.group(1) if match.group(1) is not None else match.group(2))
    return words


def _quoted_parts(body: str) -> list[str]:
    parts: list[str] = []
    rest = body
    while rest:
        if rest.startswith("'"):
            end = rest.index("'", 1) + 1
        else:
            end = rest.find(" ") if " " in rest else len(rest)
        parts.append(rest[:end])
        rest = rest[end:]
        assert rest == "" or rest.startswith(" ")
        rest = rest[1:]
    return parts


class FakeKeychain:
    """A fake ``security`` executable -- the ``runner`` of a REAL
    :class:`SecurityCommandCredentialStore` behind the REAL
    :class:`usage_census.KeychainOAuthCredentials` (``self.port``) -- over
    one JSON file per Keychain item under ``root``, named by service.
    Never a real Keychain item, never a file in a seat folder.

    It models the real exit-code split: ``find-generic-password`` exits
    0 with the item, 44 (errSecItemNotFound) when absent and 51 for an
    item in ``unreadable`` (any other failure). A service is the sha256
    of the config dir STRING exactly as given (the production
    ``_service``), so a raw ``CLAUDE_CONFIG_DIR`` spelling and its
    realpath are different items. ``security -i`` writes then renames,
    like the one ``add-generic-password -U`` call it stands for."""

    ACCOUNT = "tester"

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        #: Services whose read fails with a non-44 exit.
        self.unreadable: set[str] = set()
        #: ``security -i`` exits 1 and writes nothing.
        self.fail_replace = False
        #: ``security -i`` exits 0 but stores an altered access token.
        self.alter_writes = False
        #: ``security -i`` exits 0 but alters a key other than
        #: ``claudeAiOauth``.
        self.alter_other_key = False
        #: Services whose ``find-generic-password`` exits 0 with this
        #: stdout instead of the item.
        self.raw_output: dict[str, str] = {}
        self.replaced: list[str] = []
        self.argv: list[list[str]] = []
        self.store = SecurityCommandCredentialStore(account=self.ACCOUNT, runner=self)
        self.port = usage_census.KeychainOAuthCredentials(self.store)

    @staticmethod
    def service(config_dir: Path | str | None) -> str:
        if config_dir is None:
            return usage_census.DEFAULT_LOGIN_SERVICE
        return SecurityCommandCredentialStore._service(config_dir)  # type: ignore[arg-type]

    def path(self, config_dir: Path | str | None) -> Path:
        return self.root / f"{self.service(config_dir)}.json"

    def put(
        self,
        config_dir: Path | str | None,
        credential: Mapping[str, Any],
        **other_keys: Any,
    ) -> None:
        item = {"claudeAiOauth": dict(credential), "mcpOAuth": {"x": 1}, **other_keys}
        self.path(config_dir).write_text(json.dumps(item))

    def __call__(
        self, argv: list[str], *, input: str | None = None, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.argv.append(list(argv))
        if argv[:2] == ["security", "find-generic-password"]:
            assert argv[argv.index("-a") + 1] == self.ACCOUNT
            service = argv[argv.index("-s") + 1]
            if service in self.unreadable:
                return subprocess.CompletedProcess(argv, 51, "", "")
            if service in self.raw_output:
                return subprocess.CompletedProcess(
                    argv, 0, self.raw_output[service], ""
                )
            path = self.root / f"{service}.json"
            if not path.exists():
                return subprocess.CompletedProcess(argv, 44, "", "")
            return subprocess.CompletedProcess(argv, 0, path.read_text(), "")
        assert argv == ["security", "-i"] and input is not None
        words = _security_i_words(input)
        assert words[:2] == ["add-generic-password", "-U"]
        assert words[words.index("-a") + 1] == self.ACCOUNT
        assert "-w" not in words
        service = words[words.index("-s") + 1]
        item = json.loads(bytes.fromhex(words[words.index("-X") + 1]))
        if self.fail_replace:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if self.alter_writes:
            item["claudeAiOauth"]["accessToken"] += "-altered"
        if self.alter_other_key:
            item["mcpOAuth"] = {"x": 2}
        path = self.root / f"{service}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(item))
        os.replace(tmp, path)
        self.replaced.append(service)
        return subprocess.CompletedProcess(argv, 0, "", "")


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeHTTP:
    """A ``urlopen`` double for both endpoints: the usage GET is answered
    by its bearer token, the token POST by the refresh grant in its body.
    Every outcome is bytes, a JSON-able mapping or an exception."""

    def __init__(self) -> None:
        self.usage: dict[str, Any] = {}
        self.grants: dict[str, Any] = {}
        self.calls: list[tuple[str, float]] = []
        self.refresh_calls: list[dict[str, Any]] = []
        #: Runs during a token POST (a competing store writer).
        self.on_refresh: Any = None

    def __call__(self, request: Any, timeout: float) -> _FakeHTTPResponse:
        self.calls.append((request.full_url, timeout))
        if request.full_url == usage_census.OAUTH_TOKEN_ENDPOINT:
            assert request.get_method() == "POST"
            payload = json.loads(request.data)
            self.refresh_calls.append(payload)
            if self.on_refresh is not None:
                self.on_refresh()
            outcome = self.grants[payload["refresh_token"]]
        else:
            assert request.full_url == usage_census.OAUTH_USAGE_ENDPOINT
            assert request.data is None
            auth = request.get_header("Authorization") or ""
            outcome = self.usage[auth.removeprefix("Bearer ")]
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, bytes):
            return _FakeHTTPResponse(outcome)
        return _FakeHTTPResponse(json.dumps(outcome).encode())


def _http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "no", email.message.Message(), None)


class World:
    """Four canonical accounts and three seats, each with its own stored
    login, Keychain item and distinct tokens."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config"
        self.state = root / "state"
        self.out = root / "out"
        self.db_path = self.state / "state.db"
        self.config.mkdir()
        self.state.mkdir()
        self.keychain = FakeKeychain(root / "keychain")
        self.http = FakeHTTP()
        self.now = datetime.now(UTC).replace(microsecond=0)
        #: Every token this world ever issued (none may ever be output).
        self.secrets: set[str] = set()
        self.seat_dir = {alias: root / "seats" / alias for alias in SEATS}
        self.canon_dir = {alias: root / "canon" / alias for alias in ACCOUNTS}
        for directory in (*self.seat_dir.values(), *self.canon_dir.values()):
            directory.mkdir(parents=True)
        for index, alias in enumerate(ACCOUNTS):
            _merge_json(
                self.canon_dir[alias] / ".claude.json",
                oauthAccount={
                    "accountUuid": _uuid(alias),
                    "emailAddress": _email(alias),
                    "organizationRateLimitTier": "default_claude_max_20x",
                },
            )
            self.canonical(alias, expires=self.now + timedelta(hours=4))
            self.http.usage[self.access(alias)] = _oauth_body(
                five=10 + index, seven=20 + index, fable=30 + index
            )
        for seat, account in DEFAULT_LOGINS.items():
            self.login(seat, account)
        (self.config / "profiles.yaml").write_text(
            json.dumps(
                {
                    "profiles": [
                        {"alias": alias, "config_dir": str(path)}
                        for alias, path in self.seat_dir.items()
                    ]
                }
            )
        )
        (self.config / "accounts.yaml").write_text(
            json.dumps(
                {
                    "accounts": [
                        {"alias": alias, "config_dir": str(path)}
                        for alias, path in self.canon_dir.items()
                    ]
                }
            )
        )
        self.database = Database.open(self.db_path)

    @staticmethod
    def access(alias: str, generation: int = 1) -> str:
        return f"sk-ant-oat01-{alias}-access-{generation}-AAAA"

    @staticmethod
    def refresh(alias: str, generation: int = 1) -> str:
        return f"sk-ant-ort01-{alias}-refresh-{generation}-RRRR"

    def canonical(
        self,
        alias: str,
        *,
        expires: datetime | None,
        refresh: bool = True,
        generation: int = 1,
    ) -> None:
        access = self.access(alias, generation)
        grant = self.refresh(alias, generation) if refresh else None
        self.secrets.update(filter(None, (access, grant)))
        self.keychain.put(self.canon_dir[alias], _credential(access, grant, expires))

    def seat_store(self, seat: str, *, refresh: str) -> None:
        """The seat's own Keychain item (e.g. an ``account-switch`` copy
        of a canonical login)."""

        access = f"sk-ant-oat01-seat-{seat}-access-SSSS"
        self.secrets.update((access, refresh))
        self.keychain.put(
            self.seat_dir[seat],
            _credential(access, refresh, self.now + timedelta(hours=1)),
        )

    def login(self, seat: str, account: str | None) -> None:
        """A ``/login`` in ``seat``: its stored login names ``account``
        (upper-cased, to prove the match ignores case)."""

        path = self.seat_dir[seat] / ".claude.json"
        if account is None:
            _merge_json(path, oauthAccount=None)
            return
        _merge_json(
            path,
            oauthAccount={
                "accountUuid": _uuid(account),
                "emailAddress": _email(account).upper(),
            },
            # A cache the census must never read (INFRA-602: no cache tier).
            cachedUsageUtilization={
                "fetchedAtMs": _ms(self.now),
                "utilization": {"five_hour": {"utilization": 99.0}},
            },
        )

    def cell(
        self, cell_id: str, seat: str, *, project: str, lane_role: str = "development"
    ) -> None:
        stamp = datetime.now(UTC).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (cell_id, project, seat, f"sess-{cell_id}", stamp, stamp, lane_role),
            )

    def reviewer_seat(self, project: str, seat: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, 1, ?, ?, 'active', ?)",
                (
                    f"wb-{project}",
                    f"reviewer-seat:{project}",
                    f"sess-rev-{project}",
                    seat,
                    datetime.now(UTC).isoformat(),
                ),
            )

    def fence(self, kind: str, alias: str, directory: Path, expires: datetime) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO credential_invocation_fences(fence_id, aggregate_id, "
                "intent_event_id, alias_kind, alias, source_config_dir_fingerprint, "
                "claim_token, started_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"fence-{alias}",
                    "agg",
                    "intent",
                    kind,
                    alias,
                    _config_dir_fingerprint(directory),
                    "claim",
                    (expires - timedelta(minutes=10)).isoformat(),
                    expires.isoformat(),
                ),
            )

    def registries(self) -> tuple[Any, AccountRegistry]:
        seats = load_launch_profiles(self.config / "profiles.yaml").registry
        return seats, AccountRegistry.load(self.config / "accounts.yaml", seats=seats)

    def snapshot(self) -> dict[str, bytes]:
        """Every file of the world except the census's own outputs and
        the state db: account stores, seat folders, canonical folders."""

        skip = (self.out, self.state)
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file() and not any(path.is_relative_to(s) for s in skip)
        }


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path.resolve())


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def read(self) -> float:
        return self.value


class RecordingSink:
    def __init__(self) -> None:
        self.rows: list[CapacityRow] = []

    def write(self, rows: Any) -> SinkResult:
        self.rows.extend(rows)
        return SinkResult(written=len(rows))


class FakeOAuthUsage:
    """An :class:`usage_census.OAuthUsagePort` double for enrolled
    accounts: records every call and never touches a token."""

    def __init__(self, outcomes: Mapping[str, OAuthUsageOutcome]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, float]] = []

    def read(self, alias: str, *, timeout_seconds: float) -> OAuthUsageOutcome:
        self.calls.append((alias, timeout_seconds))
        return self.outcomes[alias]


class _FakeCredentialStore:
    """An ``AccountCredentialStore`` double: no Keychain, no real token."""

    def __init__(self, tokens: Mapping[str, str]) -> None:
        self._tokens = dict(tokens)

    def exists(self, alias: str) -> bool:
        return alias in self._tokens

    def read(self, alias: str) -> str:
        try:
            return self._tokens[alias]
        except KeyError:
            raise KeychainItemMissing("keychain item not found") from None

    def replace(self, alias: str, token: str) -> None:
        raise AssertionError("the usage census never writes a credential")


def _ports(
    world: World,
    *,
    clock: Clock | None = None,
    live: LiveProcesses | None = LiveProcesses(),  # noqa: B008 -- frozen
    sink: Any = None,
    oauth_usage: Any = None,
    oauth_enrolled: Any = None,
    now: datetime | None = None,
) -> CensusPorts:
    at = now or world.now
    clock = clock or Clock()
    usage = OAuthAccountUsageRead(urlopen=world.http, now=lambda: at)
    return CensusPorts(
        canonical_usage=CanonicalAccessRead(
            world.keychain.port,
            usage=usage,
            refresh=OAuthTokenRefresh(urlopen=world.http, now=lambda: at),
            now=lambda: at,
        ),
        oauth_usage=oauth_usage or FakeOAuthUsage({}),
        oauth_enrolled=oauth_enrolled or (lambda _alias: False),
        live_processes=lambda: live,
        sink=sink or RecordingSink(),
        now=lambda: at,
        monotonic=clock.read,
    )


def _census(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    world: World,
    ports: CensusPorts,
    *extra: str,
) -> dict[str, Any]:
    monkeypatch.setattr(usage_census, "build_ports", lambda **_kwargs: ports)
    code = cli.main(
        [
            "--repo-root",
            str(world.root),
            "--state-dir",
            str(world.state),
            "usage-census",
            "--json",
            "--config-dir",
            str(world.config),
            "--out-dir",
            str(world.out),
            *extra,
        ]
    )
    assert code == 0
    stdout = capsys.readouterr().out
    world.last_stdout = stdout  # type: ignore[attr-defined]
    return json.loads(stdout)


def _by_alias(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["alias"]: row for row in document["accounts"]}


def _by_seat(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["seat"]: row for row in document["seats"]}


def _assert_no_secret(world: World, caplog: pytest.LogCaptureFixture) -> None:
    """No token this world ever issued is in stdout, an output file, a
    log record or any seat folder."""

    seen = world.last_stdout + caplog.text  # type: ignore[attr-defined]
    for name in ("latest.json", "latest.md", "history.jsonl"):
        seen += (world.out / name).read_text()
    for directory in world.seat_dir.values():
        for path in directory.rglob("*"):
            if path.is_file():
                seen += path.read_text()
    for secret in world.secrets:
        assert secret not in seen
        assert hashlib.sha256(secret.encode()).hexdigest() not in seen


# ---------------------------------------------------------------------
# Audit: no process is spawned; a seat folder is read for its email only
# ---------------------------------------------------------------------

_AUDIT: list[tuple[str, tuple[Any, ...]]] | None = None
_AUDIT_INSTALLED = False
_SPAWN_EVENTS = (
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "os.fork",
    "os.startfile",
)


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if _AUDIT is None:
        return
    if event == "open" or event.startswith(_SPAWN_EVENTS):
        _AUDIT.append((event, args))


@pytest.fixture
def audit() -> Any:
    """Record every ``open`` and every process spawn made while the
    fixture is active (audit hooks cannot be removed; the hook is inert
    outside it)."""

    global _AUDIT, _AUDIT_INSTALLED
    if not _AUDIT_INSTALLED:
        sys.addaudithook(_audit_hook)
        _AUDIT_INSTALLED = True
    events: list[tuple[str, tuple[Any, ...]]] = []
    _AUDIT = events
    try:
        yield events
    finally:
        _AUDIT = None


def _opened_under(events: Any, directory: Path) -> list[str]:
    opened = []
    for event, args in events:
        if event != "open" or not isinstance(args[0], str | bytes | os.PathLike):
            continue
        path = os.path.realpath(os.fsdecode(args[0]))
        if Path(path).is_relative_to(os.path.realpath(directory)):
            opened.append(os.path.relpath(path, directory))
    return opened


def _spawned(events: Any) -> list[str]:
    return [event for event, _args in events if event != "open"]


# ---------------------------------------------------------------------
# INFRA-602 required cases
# ---------------------------------------------------------------------


def test_an_access_only_read_never_writes_a_refresh_token_anywhere(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    before = world.snapshot()

    document = _census(monkeypatch, capsys, world, _ports(world))

    assert world.snapshot() == before  # every store and folder byte-for-byte
    assert world.keychain.replaced == []
    assert world.http.refresh_calls == []
    rows = _by_alias(document)
    assert [row["alias"] for row in document["accounts"]] == list(ACCOUNTS)
    for index, alias in enumerate(ACCOUNTS):
        row = rows[alias]
        assert (row["status"], row["source"], row["refreshed"]) == (
            "ok",
            "canonical_access",
            False,
        )
        assert row["session"] == 10 + index and row["week_all"] == 20 + index
        assert row["week_fable"] == 30 + index
        assert row["session_resets"] and row["week_fable_resets"]
        assert row["fetched_at"] == world.now.isoformat() and row["fix"] is None
    # The usage GET carried only the access token: the fake keys on it,
    # and no request carried a body.
    assert {url for url, _ in world.http.calls} == {usage_census.OAUTH_USAGE_ENDPOINT}
    _assert_no_secret(world, caplog)


def test_the_access_only_copy_strips_every_refresh_field() -> None:
    credential = _credential("sk-ant-oat01-x", "sk-ant-ort01-y", datetime.now(UTC))
    credential["refreshTokenExpiresAt"] = 1

    copy = usage_census.access_only(credential)

    assert "refreshToken" not in copy and "refreshTokenExpiresAt" not in copy
    assert copy["accessToken"] == "sk-ant-oat01-x"
    assert "refreshToken" in credential  # the source is never mutated


def test_a_shared_grant_is_reported_and_never_refreshed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    # max-c holds an account-switch copy of b's canonical grant.
    world.seat_store("max-c", refresh=world.refresh("b"))
    world.seat_store("max-a", refresh="sk-ant-ort01-unrelated-grant-QQQQ")
    world.http.grants[world.refresh("b")] = AssertionError("must not refresh")
    before = world.snapshot()

    document = _census(monkeypatch, capsys, world, _ports(world))

    row = _by_alias(document)["b"]
    assert (row["status"], row["status_detail"]) == ("grant_shared", "seat max-c")
    assert row["fix"] == "hermes-orchestrator credential enroll --account b"
    assert row["session"] is None and row["refreshed"] is False
    assert world.http.refresh_calls == [] and world.keychain.replaced == []
    assert world.snapshot() == before
    seat = _by_seat(document)["max-b"]
    assert (seat["account"], seat["fresh"], seat["reason"]) == (
        "b",
        False,
        "grant_shared",
    )
    assert seat["fix"] == row["fix"]
    assert "grant_shared" in (world.out / "latest.md").read_text()
    _assert_no_secret(world, caplog)


def test_a_grant_shared_with_another_canonical_store_is_never_refreshed(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.keychain.put(
        world.canon_dir["d"],
        _credential(world.access("d"), world.refresh("b"), world.now),
    )

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == ("grant_shared", "account d")
    assert world.http.refresh_calls == []


def test_an_unshared_expired_grant_is_refreshed_in_the_canonical_store_only(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.seat_store("max-c", refresh="sk-ant-ort01-unrelated-grant-QQQQ")
    new_access, new_grant = world.access("b", 2), world.refresh("b", 2)
    world.secrets.update((new_access, new_grant))
    world.http.grants[world.refresh("b")] = {
        "token_type": "Bearer",
        "access_token": new_access,
        "refresh_token": new_grant,
        "expires_in": 28800,
        "scope": "user:inference user:profile",
    }
    world.http.usage[new_access] = _oauth_body(five=61, seven=62, fable=63)
    before = world.snapshot()
    canonical_b = str(world.keychain.path(world.canon_dir["b"]).relative_to(world.root))

    document = _census(monkeypatch, capsys, world, _ports(world))

    row = _by_alias(document)["b"]
    assert (row["status"], row["refreshed"], row["session"]) == ("ok", True, 61)
    assert world.http.refresh_calls == [
        {
            "grant_type": "refresh_token",
            "refresh_token": world.refresh("b"),
            "client_id": usage_census.OAUTH_CLIENT_ID,
        }
    ]
    after = world.snapshot()
    assert {key for key in after if after[key] != before.get(key)} == {canonical_b}
    stored = json.loads(after[canonical_b])
    assert stored["mcpOAuth"] == {"x": 1}  # the item's other keys are kept
    oauth = stored["claudeAiOauth"]
    assert (oauth["accessToken"], oauth["refreshToken"]) == (new_access, new_grant)
    assert oauth["expiresAt"] == _ms(world.now + timedelta(seconds=28800))
    assert oauth["subscriptionType"] == "max"
    assert oauth["scopes"] == ["user:inference", "user:profile"]
    _assert_no_secret(world, caplog)

    # Replay: the second run finds a valid token and refreshes nothing.
    world.http.grants[new_grant] = AssertionError("must not refresh again")
    replay = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]
    assert (replay["status"], replay["refreshed"], replay["session"]) == (
        "ok",
        False,
        61,
    )
    assert len(world.http.refresh_calls) == 1


def test_an_interrupted_refresh_leaves_the_canonical_store_unchanged(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A crash between the token fetch and the store write: the write
    raises, the store keeps its previous bytes, and the refreshed access
    token is never used."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.keychain.fail_replace = True
    before = world.snapshot()

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_not_saved",
        "canonical_store_write_unconfirmed",
    )
    assert row["fix"] == "hermes-orchestrator credential enroll --account b"
    assert world.snapshot() == before
    # The refreshed access token is never used: one GET per other account.
    gets = [
        url for url, _ in world.http.calls if url != usage_census.OAUTH_TOKEN_ENDPOINT
    ]
    assert len(gets) == len(ACCOUNTS) - 1


@pytest.mark.parametrize(
    ("response", "status", "detail"),
    [
        (
            _http_error(usage_census.OAUTH_TOKEN_ENDPOINT, 400),
            "grant_revoked",
            "http_400",
        ),
        (
            _http_error(usage_census.OAUTH_TOKEN_ENDPOINT, 429),
            "oauth_rate_limited",
            "http_429",
        ),
        (
            _http_error(usage_census.OAUTH_TOKEN_ENDPOINT, 500),
            "refresh_failed",
            "http_500",
        ),
        (TimeoutError("slow"), "refresh_failed", "timeout"),
        # A 2xx the census cannot use: the grant has probably rotated.
        (b"not json", "refresh_not_saved", "malformed_body"),
        ({"access_token": "x"}, "refresh_not_saved", "malformed_body"),
    ],
)
def test_a_failed_refresh_is_typed_and_writes_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    response: Any,
    status: str,
    detail: str,
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = response
    before = world.snapshot()

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (status, detail)
    assert world.snapshot() == before and row["fix"]
    if response in (b"not json", {"access_token": "x"}):
        assert row["fix"] == "hermes-orchestrator credential enroll --account b"


@pytest.mark.parametrize(
    ("live", "status", "detail"),
    [
        (None, "refresh_unproven", "process_list_unavailable"),
        ("canonical", "canonical_store_live", None),
    ],
)
def test_a_refresh_is_blocked_without_a_process_list_or_on_a_live_canonical_dir(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    live: str | None,
    status: str,
    detail: str | None,
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    processes = (
        None
        if live is None
        else LiveProcesses(config_dirs=frozenset({str(world.canon_dir["b"])}))
    )

    document = _census(monkeypatch, capsys, world, _ports(world, live=processes))

    row = _by_alias(document)["b"]
    assert row["status"] == status
    if detail is not None:
        assert row["status_detail"] == detail
    assert world.http.refresh_calls == []
    # Valid access tokens are still read: a read cannot rotate anything.
    assert _by_alias(document)["a"]["status"] == "ok"
    assert document["process_list"] == ("unavailable" if live is None else "ok")


def test_an_unreadable_peer_store_makes_the_refresh_unproven(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.keychain.unreadable.add(world.keychain.service(world.seat_dir["max-a"]))

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_unproven",
        "seat max-a unreadable",
    )
    assert world.http.refresh_calls == []


def test_a_live_unregistered_dir_and_the_default_login_are_compared_too(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stray = tmp_path.resolve() / "stray-claude"
    stray.mkdir()
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.canonical("c", expires=world.now - timedelta(minutes=1))
    world.keychain.put(stray, _credential("sk-ant-oat01-s", world.refresh("b"), None))
    world.keychain.put(None, _credential("sk-ant-oat01-z", world.refresh("c"), None))
    live = LiveProcesses(config_dirs=frozenset({str(stray)}))

    rows = _by_alias(_census(monkeypatch, capsys, world, _ports(world, live=live)))

    assert rows["b"]["status"] == "grant_shared"
    assert rows["b"]["status_detail"] == f"live {_config_dir_fingerprint(stray)}"
    assert (rows["c"]["status"], rows["c"]["status_detail"]) == (
        "grant_shared",
        "default login",
    )
    assert world.http.refresh_calls == []


def test_a_live_dir_is_compared_under_its_raw_spelling_and_gets_a_seat_row(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    audit: Any,
) -> None:
    """I1: the native client names its Keychain item after its
    ``CLAUDE_CONFIG_DIR`` string. A process running through a symlink
    with a trailing slash holds its grant under THAT spelling; resolving
    it first would miss the item (exit 44, absent) and rotate a shared
    grant. M4: a live directory in neither registry gets a seat row, and
    nothing inside it is opened."""

    stray = tmp_path.resolve() / "stray-claude"
    stray.mkdir()
    (stray / ".claude.json").write_text("{}")
    stray_raw = f"{tmp_path.resolve() / 'stray-link'}/"
    Path(stray_raw.rstrip("/")).symlink_to(stray)
    seat_raw = f"{tmp_path.resolve() / 'max-a-link'}/"
    Path(seat_raw.rstrip("/")).symlink_to(world.seat_dir["max-a"])
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.canonical("c", expires=world.now - timedelta(minutes=1))
    world.keychain.put(
        stray_raw, _credential("sk-ant-oat01-s", world.refresh("b"), None)
    )
    world.keychain.put(
        seat_raw, _credential("sk-ant-oat01-t", world.refresh("c"), None)
    )
    live = LiveProcesses(config_dirs=frozenset({stray_raw, seat_raw}))
    start = len(audit)

    document = _census(monkeypatch, capsys, world, _ports(world, live=live))

    rows = _by_alias(document)
    fingerprint = _config_dir_fingerprint(stray)
    assert (rows["b"]["status"], rows["b"]["status_detail"]) == (
        "grant_shared",
        f"live {fingerprint}",
    )
    assert (rows["c"]["status"], rows["c"]["status_detail"]) == (
        "grant_shared",
        "seat max-a (live path)",
    )
    assert world.http.refresh_calls == []
    seats = _by_seat(document)
    assert seats["max-a"]["process_live"] is True
    row = seats[f"live {fingerprint}"]
    assert (row["attribution"], row["reason"], row["live"]) == (
        "unregistered_live_dir",
        "unregistered_live_dir",
        True,
    )
    assert row["config_dir"] == str(stray) and row["fix"] and row["email"] is None
    assert _opened_under(audit[start:], stray) == []


def test_an_oversized_item_is_refused_before_the_post(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I2: ``security -i`` reads one command per line into a fixed
    buffer; an item whose hex line would not fit (with room for the
    refresh to grow it) is refused BEFORE the POST, with zero effects."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    item = json.loads(world.keychain.path(world.canon_dir["b"]).read_text())
    world.keychain.put(
        world.canon_dir["b"], item["claudeAiOauth"], mcpOAuth={"srv": "x" * 1600}
    )
    world.http.grants[world.refresh("b")] = AssertionError("must not refresh")
    before = world.snapshot()

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_unsavable",
        "item_not_stdin_safe",
    )
    assert row["fix"] == "hermes-orchestrator credential enroll --account b"
    assert world.http.refresh_calls == [] and world.snapshot() == before


def test_quotes_backslashes_and_non_ascii_in_an_item_are_saved_verbatim(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I2: the item rides ``-X`` hex, a plain word, so no content of it is
    ever quoted: whatever ``security -i``'s own splitter does with quotes
    and backslashes, the stored item is exactly the one written."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    item = json.loads(world.keychain.path(world.canon_dir["b"]).read_text())
    other = {"srv": 'it\'s \\ "q" caf\u00e9 {a: b}\n'}
    world.keychain.put(world.canon_dir["b"], item["claudeAiOauth"], mcpOAuth=other)
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.http.usage[world.access("b", 2)] = _oauth_body(five=1, seven=2)

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert row["status"] == "ok" and row["refreshed"] is True
    stored = json.loads(world.keychain.path(world.canon_dir["b"]).read_text())
    assert stored["mcpOAuth"] == other
    assert stored["claudeAiOauth"]["refreshToken"] == world.refresh("b", 2)


def test_a_write_that_does_not_read_back_is_refresh_not_saved(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.keychain.alter_writes = True

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_not_saved",
        "canonical_store_write_unconfirmed",
    )
    assert row["refreshed"] is False and row["session"] is None


def test_a_write_that_alters_another_key_is_refresh_not_saved(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """M-a: the read-back compares the WHOLE item written, not only
    ``claudeAiOauth``."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.keychain.alter_other_key = True

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_not_saved",
        "canonical_store_write_unconfirmed",
    )


def test_an_unreadable_grant_at_the_compare_and_set_is_its_own_detail(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """M-b: the compare-and-set read failing (nothing written) is named
    ``canonical_grant_unreadable``, not a write failure."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.http.on_refresh = lambda: world.keychain.unreadable.add(
        world.keychain.service(world.canon_dir["b"])
    )

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_not_saved",
        "canonical_grant_unreadable",
    )
    assert world.keychain.replaced == []
    assert [argv for argv in world.keychain.argv if argv[1] == "-i"] == []


def test_a_seat_symlinked_to_the_canonical_dir_is_compared(
    world: World,
) -> None:
    """Re-critique I1: an item is named after the exact path string, so a
    seat whose ``config_dir`` is a symlink to the canonical directory has
    its OWN item; one holding the canonical grant blocks the refresh.

    The config loaders resolve every ``config_dir`` (and refuse a seat
    that resolves onto a canonical directory), so this drives
    :func:`run_census_pass` directly with a hand-built registry."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    link = world.root / "seats" / "b-link"
    link.symlink_to(world.canon_dir["b"])
    world.keychain.put(
        link, _credential("sk-ant-oat01-link", world.refresh("b"), world.now)
    )
    world.http.grants[world.refresh("b")] = AssertionError("must not refresh")
    plain_seats, accounts = world.registries()
    # Built by hand: the loaders resolve ``config_dir``, so a registered
    # seat reaches here resolved today; the census must not rely on it.
    seats = ProfileRegistry(
        tuple(
            ProfileConfig(alias=p.alias, config_dir=link) if p.alias == "max-a" else p
            for p in plain_seats.profiles
        )
    )

    result = usage_census.run_census_pass(
        usage_census.CensusInputs(
            accounts=accounts, seats=seats, fenced=lambda *_args: False
        ),
        _ports(world),
        usage_census.CensusSettings(),
    )

    row = _by_alias(result.document)["b"]
    assert (row["status"], row["status_detail"]) == ("grant_shared", "seat max-a")
    assert world.http.refresh_calls == []


def test_a_live_config_dir_that_is_not_a_directory_blocks_every_refresh(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Re-critique I3: ``CLAUDE_CONFIG_DIR=/x/My Seats/canon`` is parsed
    as ``/x/My``. A parsed value that is not an existing directory could
    hide a live canonical directory, so no refresh runs this census."""

    spaced = tmp_path / "My Seats" / "canon"
    spaced.mkdir(parents=True)
    live = usage_census.live_claude_from_ps(
        f"/opt/bin/claude TERM=xterm CLAUDE_CONFIG_DIR={spaced} HOME=/h"
    )
    assert live.config_dirs == frozenset({str(tmp_path / "My")})
    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = AssertionError("must not refresh")

    rows = _by_alias(_census(monkeypatch, capsys, world, _ports(world, live=live)))

    assert (rows["b"]["status"], rows["b"]["status_detail"]) == (
        "refresh_unproven",
        "live_config_dir_unresolved",
    )
    assert world.http.refresh_calls == []
    # A valid access token is still read.
    assert rows["a"]["status"] == "ok"


def test_a_grant_changed_during_the_refresh_is_never_overwritten(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I3: compare-and-set. A competing writer (a ``/login`` or an
    ``account-switch``) replaces the canonical item between the digest
    check and the write; the census refuses and keeps its content."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = {
        "access_token": world.access("b", 2),
        "refresh_token": world.refresh("b", 2),
        "expires_in": 3600,
    }
    world.http.on_refresh = lambda: world.canonical(
        "b", expires=world.now + timedelta(hours=8), generation=3
    )

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_not_saved",
        "canonical_grant_changed",
    )
    assert world.keychain.replaced == []
    stored = json.loads(world.keychain.path(world.canon_dir["b"]).read_text())
    assert stored["claudeAiOauth"]["refreshToken"] == world.refresh("b", 3)


def test_an_expired_token_without_a_grant_or_a_store_is_typed(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.canonical("b", expires=world.now - timedelta(minutes=1), refresh=False)
    world.keychain.path(world.canon_dir["c"]).unlink()
    world.canonical("d", expires=world.now + timedelta(minutes=2))  # within margin

    rows = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))

    assert (rows["b"]["status"], rows["b"]["status_detail"]) == (
        "token_expired",
        "no_refresh_grant",
    )
    assert rows["c"]["status"] == "credential_unavailable"
    assert rows["c"]["fix"] == "hermes-orchestrator credential enroll --account c"
    # d expires inside REFRESH_MARGIN: it is refreshed, not read stale.
    assert world.http.refresh_calls[0]["refresh_token"] == world.refresh("d")


def test_seat_attribution_follows_the_stored_email_after_a_login(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sink = RecordingSink()
    first = _census(monkeypatch, capsys, world, _ports(world, sink=sink))
    assert {s: r["account"] for s, r in _by_seat(first).items()} == DEFAULT_LOGINS
    assert {(row.profile_alias, row.account_alias) for row in sink.rows} == {
        ("max-a", "a"),
        ("max-b", "b"),
        ("max-c", "c"),
    }

    # /login in max-b with account c (the INFRA-602 incident: two seats
    # on one account). The next run follows the stored login.
    world.login("max-b", "c")
    sink = RecordingSink()
    second = _census(monkeypatch, capsys, world, _ports(world, sink=sink))

    seats = _by_seat(second)
    assert (seats["max-b"]["account"], seats["max-b"]["email"]) == (
        "c",
        _email("c").upper(),
    )
    assert [s["seat"] for s in _by_alias(second)["c"]["seats"]] == ["max-b", "max-c"]
    assert _by_alias(second)["b"]["seats"] == []
    assert {(row.profile_alias, row.account_alias) for row in sink.rows} == {
        ("max-a", "a"),
        ("max-b", "c"),
        ("max-c", "c"),
    }
    # Every seat's numbers are its account's, never a seat cache's 99%.
    assert all(row.used_percent != 99 for row in sink.rows)


def test_an_unattributable_seat_has_a_reason_and_a_fix(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.login("max-a", None)
    _merge_json(
        world.seat_dir["max-b"] / ".claude.json",
        oauthAccount={"emailAddress": "stranger@example.invalid"},
    )
    _merge_json(
        world.canon_dir["d"] / ".claude.json",
        oauthAccount={"emailAddress": _email("c")},
    )
    live = LiveProcesses(config_dirs=frozenset(str(world.seat_dir[s]) for s in SEATS))

    seats = _by_seat(_census(monkeypatch, capsys, world, _ports(world, live=live)))

    assert seats["max-a"]["reason"] == "no_stored_login"
    assert seats["max-b"]["reason"] == "unknown_account"
    assert seats["max-c"]["reason"] == "email_ambiguous"
    for seat in seats.values():
        assert seat["live"] and not seat["fresh"] and seat["account"] is None
        assert seat["fix"].startswith(f"run /login in seat {seat['seat']}")


def test_a_live_coordinator_seat_is_read_for_its_email_only_and_never_runs_claude(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    audit: Any,
) -> None:
    """The Coordinator seat has a running claude process and no project
    cell. It counts as live; only its ``.claude.json`` is opened (for the
    stored email) and no process is spawned anywhere in the census."""

    live = LiveProcesses(config_dirs=frozenset({str(world.seat_dir["max-c"])}))
    (world.seat_dir["max-c"] / "settings.json").write_text("{}")
    (world.seat_dir["max-c"] / ".credentials.json").write_text("{}")

    start = len(audit)

    document = _census(monkeypatch, capsys, world, _ports(world, live=live))

    events = audit[start:]
    assert _opened_under(events, world.seat_dir["max-c"]) == [".claude.json"]
    for seat in SEATS:
        assert set(_opened_under(events, world.seat_dir[seat])) <= {".claude.json"}
    assert _spawned(events) == []
    seat = _by_seat(document)["max-c"]
    assert (seat["live"], seat["process_live"], seat["sessions"]) == (True, True, [])
    assert (seat["account"], seat["fresh"], seat["reason"]) == ("c", True, None)
    assert _by_seat(document)["max-a"]["live"] is False
    assert "live (no project cell)" in (world.out / "latest.md").read_text()


def test_live_sessions_name_role_and_project(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.cell("cell-1", "max-a", project="alpha", lane_role="harness")
    world.reviewer_seat("beta", "max-b")

    document = _census(monkeypatch, capsys, world, _ports(world))

    seats = _by_seat(document)
    assert seats["max-a"]["sessions"] == [
        {
            "session": "sess-cel",
            "project": "alpha",
            "role": "harness",
            "cell_id": "cell-1",
        }
    ]
    assert seats["max-b"]["sessions"] == [
        {
            "session": "sess-rev",
            "project": "beta",
            "role": "reviewer",
            "cell_id": "reviewer-seat:beta",
        }
    ]
    assert seats["max-a"]["live"] and seats["max-a"]["process_live"] is False
    assert _by_alias(document)["a"]["seats"] == [
        {"seat": "max-a", "live": True, "sessions": seats["max-a"]["sessions"]}
    ]
    markdown = (world.out / "latest.md").read_text()
    assert "harness/alpha/sess-cel" in markdown
    assert "reviewer/beta/sess-rev" in markdown


def test_a_weekly_meter_over_90_with_a_live_seat_is_warned(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.http.usage[world.access("a")] = _oauth_body(five=5, seven=40, fable=93)
    world.http.usage[world.access("b")] = _oauth_body(five=5, seven=95)
    live = LiveProcesses(config_dirs=frozenset({str(world.seat_dir["max-a"])}))

    document = _census(monkeypatch, capsys, world, _ports(world, live=live))

    # b is at 95% but max-b is not live: no warning.
    assert document["warnings"] == [
        {"account": "a", "week_all": 40, "week_fable": 93, "live_seats": ["max-a"]}
    ]
    assert "**a** is at 93%" in (world.out / "latest.md").read_text()


def test_every_live_seat_is_fresh_or_carries_a_reason_and_fix(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.http.usage[world.access("b")] = _http_error(
        usage_census.OAUTH_USAGE_ENDPOINT, 429
    )
    live = LiveProcesses(config_dirs=frozenset(str(world.seat_dir[s]) for s in SEATS))

    document = _census(monkeypatch, capsys, world, _ports(world, live=live))

    for seat in document["seats"]:
        assert seat["live"]
        if seat["fresh"]:
            fetched = datetime.fromisoformat(seat["fetched_at"])
            assert world.now - fetched < usage_census.FRESH_WITHIN
        else:
            assert seat["reason"] and seat["fix"]
    max_b = _by_seat(document)["max-b"]
    assert (max_b["reason"], max_b["fix"]) == (
        "oauth_rate_limited",
        "hermes-orchestrator usage-census",
    )


def test_seat_in_use_not_enrolled_is_gone_and_a_busy_account_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "seat_in_use_not_enrolled" not in {status.value for status in CensusStatus}
    world.cell("cell-1", "max-a", project="alpha")
    live = LiveProcesses(config_dirs=frozenset({str(world.seat_dir["max-a"])}))

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world, live=live)))["a"]

    assert (row["status"], row["source"]) == ("ok", "canonical_access")


def test_every_status_has_a_fix_mapping_and_renders() -> None:
    for status in CensusStatus:
        fix = usage_census.fix_command(status, "a")
        assert (fix is None) == (status in {CensusStatus.OK, CensusStatus.NO_METERS})
        row = usage_census._account_row(
            alias="a",
            login={"email": None, "tier": None},
            status=status,
            detail="why",
            reading=None,
            source=None,
            refreshed=False,
            last_ok_at=None,
            seats=[],
        )
        document = json.loads(
            json.dumps({"at": "t", "seats": [], "accounts": [row], "warnings": []})
        )
        assert CensusStatus(document["accounts"][0]["status"]) is status
        assert f"{status.value} (why)" in usage_census.render_markdown(document)


def test_a_fenced_canonical_store_is_still_read_but_never_refreshed(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expires = world.now + timedelta(hours=1)
    world.fence("canonical", "a", world.canon_dir["a"], expires)
    world.fence("canonical", "b", world.canon_dir["b"], expires)
    world.canonical("b", expires=world.now - timedelta(minutes=1))

    rows = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))

    assert rows["a"]["status"] == "ok"
    assert rows["b"]["status"] == "fenced_skipped"
    assert world.http.refresh_calls == []


def test_enrolled_accounts_are_read_with_their_own_token_not_the_store(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    oauth = FakeOAuthUsage(
        {
            "c": OAuthUsageOutcome(
                CensusStatus.OK,
                reading=usage_census.oauth_reading(
                    _oauth_body(five=77), fetched_at=world.now
                ),
            )
        }
    )
    world.keychain.unreadable.add(world.keychain.service(world.canon_dir["c"]))
    ports = _ports(world, oauth_usage=oauth, oauth_enrolled=lambda a: a == "c")

    rows = _by_alias(_census(monkeypatch, capsys, world, ports))

    assert (rows["c"]["status"], rows["c"]["source"], rows["c"]["session"]) == (
        "ok",
        "oauth_usage",
        77,
    )
    assert [alias for alias, _ in oauth.calls] == ["c"]


def test_the_global_budget_yields_budget_exhausted(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = Clock()

    class SlowUsage(OAuthAccountUsageRead):
        def read_with_token(self, token: str, *, timeout_seconds: float) -> Any:
            clock.value += 40
            return super().read_with_token(token, timeout_seconds=timeout_seconds)

    ports = _ports(world, clock=clock)
    ports.canonical_usage._usage = SlowUsage(  # type: ignore[attr-defined]
        urlopen=world.http, now=lambda: world.now
    )

    rows = _by_alias(_census(monkeypatch, capsys, world, ports, "--budget", "60"))

    assert [rows[a]["status"] for a in ACCOUNTS] == [
        "ok",
        "ok",
        "budget_exhausted",
        "budget_exhausted",
    ]
    assert rows["c"]["fix"] == "hermes-orchestrator usage-census"


def test_a_second_run_never_replays_the_previous_numbers(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))
    assert first["a"]["status"] == "ok"
    world.http.usage[world.access("a")] = urllib.error.URLError("no route")

    later = world.now + timedelta(minutes=15)
    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world, now=later)))["a"]

    assert row["status"] == "oauth_read_failed" and row["session"] is None
    assert row["last_ok_at"] == world.now.isoformat()


def test_an_unclassified_error_in_one_account_never_ends_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.http.usage[world.access("c")] = RuntimeError("boom sk-ant-oat01-LEAK")

    class Exploding(CanonicalAccessRead):
        def read(self, config_dir: Path, **kwargs: Any) -> OAuthUsageOutcome:
            if config_dir == world.canon_dir["d"]:
                raise RuntimeError("boom sk-ant-oat01-LEAK")
            return super().read(config_dir, **kwargs)

    ports = _ports(world)
    base = ports.canonical_usage
    ports.canonical_usage = Exploding(
        world.keychain.port,
        usage=base._usage,  # type: ignore[attr-defined]
        refresh=base._refresh,  # type: ignore[attr-defined]
        now=lambda: world.now,
    )

    document = _census(monkeypatch, capsys, world, ports)

    rows = _by_alias(document)
    assert (rows["c"]["status"], rows["c"]["status_detail"]) == (
        "oauth_read_failed",
        "transport_RuntimeError",
    )
    assert (rows["d"]["status"], rows["d"]["status_detail"]) == (
        "read_error",
        "RuntimeError",
    )
    assert rows["a"]["status"] == "ok"
    assert "LEAK" not in json.dumps(document)


def test_a_plan_without_meters_has_its_own_status(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.http.usage[world.access("a")] = {"five_hour": None, "limits": []}
    sink = RecordingSink()

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world, sink=sink)))["a"]

    assert (row["status"], row["status_detail"]) == ("no_meters", "no_usage_meters")
    assert row["session"] is None
    assert all(r.account_alias != "a" for r in sink.rows)


# ---------------------------------------------------------------------
# The process list and the Keychain adapter (no real ps, no security)
# ---------------------------------------------------------------------


def test_the_process_list_keeps_claude_processes_and_their_config_dirs(
    tmp_path: Path,
) -> None:
    seat = tmp_path / "seat"
    seat.mkdir()
    link = tmp_path / "link"
    link.symlink_to(seat)
    text = "\n".join(
        [
            f"/opt/bin/claude --resume x TERM=xterm CLAUDE_CONFIG_DIR={seat} HOME=/h",
            f"/opt/bin/claude TERM=xterm CLAUDE_CONFIG_DIR={link}/ HOME=/h",
            "/usr/local/bin/claude TERM=xterm HOME=/h",
            f"/bin/zsh -l CLAUDE_CONFIG_DIR={tmp_path / 'not-claude'}",
            f"/usr/bin/python3 claude CLAUDE_CONFIG_DIR={tmp_path / 'argv1'}",
        ]
    )

    live = usage_census.live_claude_from_ps(text)

    # The raw spelling, never resolved: it names the Keychain item.
    assert live == LiveProcesses(config_dirs=frozenset({str(seat), f"{link}/"}))


def test_an_unreadable_process_list_is_none() -> None:
    calls: list[list[str]] = []

    def failing(argv: list[str], **_kwargs: Any) -> Any:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "")

    def raising(argv: list[str], **_kwargs: Any) -> Any:
        raise OSError("no ps")

    assert usage_census.process_list_live_claude(run=failing) is None
    assert usage_census.process_list_live_claude(run=raising) is None
    assert calls == [["ps", "-E", "-ww", "-axo", "command="]]


def test_the_keychain_adapter_replaces_on_stdin_keeping_other_keys(
    tmp_path: Path,
) -> None:
    keychain = FakeKeychain(tmp_path / "keychain")
    config_dir = tmp_path / "canon"
    keychain.put(config_dir, _credential("old-a", "old-r", None))
    adapter = keychain.port

    assert adapter.read(config_dir)["accessToken"] == "old-a"  # type: ignore[index]
    assert adapter.rewritable(config_dir) is True
    adapter.replace(
        config_dir,
        _credential("new-a", "new-r", None),
        expected_refresh_sha256=hashlib.sha256(b"old-r").hexdigest(),
    )

    service = SecurityCommandCredentialStore._service(config_dir)
    assert keychain.argv[0][-2:] == ["-s", service]
    assert keychain.replaced == [service]
    for argv in keychain.argv:
        assert not any("new-" in part or "old-" in part for part in argv)
    stored = json.loads(keychain.path(config_dir).read_text())
    assert stored["mcpOAuth"] == {"x": 1}
    assert stored["claudeAiOauth"]["accessToken"] == "new-a"
    # The write is confirmed by a read-back: find, find, -i, find.
    assert [argv[1] for argv in keychain.argv][-2:] == ["-i", "find-generic-password"]
    adapter.read(None)
    assert keychain.argv[-1][-2:] == ["-s", usage_census.DEFAULT_LOGIN_SERVICE]


def test_the_keychain_adapter_reads_absent_only_on_exit_44(tmp_path: Path) -> None:
    """C1: only errSecItemNotFound is absence. Any other ``security``
    failure raises, so an unreadable peer can never read as "does not
    hold the grant"."""

    keychain = FakeKeychain(tmp_path / "keychain")
    present, absent, locked = (tmp_path / name for name in ("p", "a", "l"))
    keychain.put(present, _credential("x", "r", None))
    keychain.put(locked, _credential("y", "r", None))
    keychain.unreadable.add(keychain.service(locked))

    assert keychain.port.read(present) is not None
    assert keychain.port.read(absent) is None
    with pytest.raises(CredentialItemUnreadable):
        keychain.port.read(locked)
    with pytest.raises(CredentialItemUnreadable):
        keychain.port.rewritable(locked)
    # A str is looked up verbatim: a trailing slash is another item.
    assert keychain.port.read(f"{present}/") is None


@pytest.mark.parametrize(
    "stdout", ["", "   \n", "not json", '{"claudeAiOauth": ', "[]", '"x"', "7", "null"]
)
def test_an_exit_0_read_that_is_not_an_object_is_unreadable(
    tmp_path: Path, stdout: str
) -> None:
    """M-d: exit 0 with empty, non-JSON or non-object output is never an
    item and never absence. M-c: the decode error (whose ``doc`` is the
    item text) is not chained onto the raised exception."""

    keychain = FakeKeychain(tmp_path / "keychain")
    config_dir = tmp_path / "canon"
    keychain.raw_output[keychain.service(config_dir)] = stdout

    with pytest.raises(CredentialItemUnreadable) as error:
        keychain.store.read_item(config_dir)

    assert error.value.__cause__ is None and error.value.__context__ is None
    with pytest.raises(CredentialItemUnreadable):
        keychain.port.read(config_dir)


def test_the_write_line_is_plain_words_with_the_item_as_hex(tmp_path: Path) -> None:
    """I2 (INFRA-434 S1): no JSON is ever quoted onto the ``security -i``
    line, and the line is bounded."""

    keychain = FakeKeychain(tmp_path / "keychain")
    config_dir = tmp_path / "canon"
    keychain.put(config_dir, _credential("a", "r", None))
    lines: list[str] = []
    real_call = keychain.__call__

    def recording(argv: list[str], *, input: str | None = None, **kwargs: Any) -> Any:
        if input is not None:
            lines.append(input)
        return real_call(argv, input=input, **kwargs)

    keychain.store._runner = recording
    keychain.store.replace_oauth(
        config_dir,
        _credential("a2", "r2", None),
        expected_refresh_sha256=hashlib.sha256(b"r").hexdigest(),
    )

    (line,) = lines
    assert "{" not in line and '"' not in line and "\\" not in line
    assert len(line.encode()) <= SECURITY_STDIN_MAX_LINE
    words = _security_i_words(line)
    assert words[words.index("-s") + 1] == keychain.service(config_dir)
    assert json.loads(bytes.fromhex(words[words.index("-X") + 1])) == json.loads(
        keychain.path(config_dir).read_text()
    )


@pytest.mark.parametrize(
    ("setup", "refused"),
    [
        ("absent", "CredentialItemAbsent"),
        ("grant_changed", "CredentialGrantChanged"),
        ("unsafe", "CredentialPayloadNotStdinSafe"),
    ],
)
def test_the_store_replace_refuses_before_any_write(
    tmp_path: Path, setup: str, refused: str
) -> None:
    from hermes_orchestrator.account_switch import CredentialReplaceRefused

    keychain = FakeKeychain(tmp_path / "keychain")
    config_dir = tmp_path / "canon"
    if setup != "absent":
        keychain.put(
            config_dir,
            _credential("a", "other-r" if setup == "grant_changed" else "r", None),
        )
    new = _credential("a2", "r2", None)
    if setup == "unsafe":
        new["note"] = "x" * SECURITY_STDIN_MAX_LINE
    before = sorted(p.read_bytes() for p in keychain.root.iterdir())

    with pytest.raises(CredentialReplaceRefused) as error:
        keychain.store.replace_oauth(
            config_dir, new, expected_refresh_sha256=hashlib.sha256(b"r").hexdigest()
        )

    assert type(error.value).__name__ == refused
    assert [argv for argv in keychain.argv if argv[1] == "-i"] == []
    assert sorted(p.read_bytes() for p in keychain.root.iterdir()) == before


def test_the_token_refresh_keeps_the_old_grant_when_none_is_issued() -> None:
    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    http = FakeHTTP()
    http.grants["r1"] = {"access_token": "a2", "expires_in": 60}

    outcome = OAuthTokenRefresh(urlopen=http, now=lambda: now).refresh(
        _credential("a1", "r1", now), timeout_seconds=5
    )

    assert outcome.status is CensusStatus.OK and outcome.credential is not None
    assert outcome.credential["accessToken"] == "a2"
    assert outcome.credential["refreshToken"] == "r1"
    assert outcome.credential["expiresAt"] == _ms(now + timedelta(seconds=60))
    assert "a2" not in repr(outcome)


# ---------------------------------------------------------------------
# The OAuth usage GET (kept from INFRA-586 D7)
# ---------------------------------------------------------------------


def _fake_urlopen(responses: Mapping[str, bytes | BaseException]) -> Any:
    calls: list[tuple[Any, float]] = []

    def urlopen(request: Any, timeout: float) -> _FakeHTTPResponse:
        calls.append((request, timeout))
        token = (request.get_header("Authorization") or "").removeprefix("Bearer ")
        outcome = responses[token]
        if isinstance(outcome, BaseException):
            raise outcome
        return _FakeHTTPResponse(outcome)

    urlopen.calls = calls  # type: ignore[attr-defined]
    return urlopen


def test_oauth_usage_read_parses_a_schema_shaped_response_per_alias() -> None:
    now = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)
    five_resets = now + timedelta(hours=2)
    seven_resets = now + timedelta(days=4)
    body_one = _oauth_body(
        five=41, seven=12, fable=67, five_resets=five_resets, seven_resets=seven_resets
    )
    body_two = _oauth_body(
        five=5, seven=2, five_resets=five_resets, seven_resets=seven_resets
    )
    store = _FakeCredentialStore(
        {"acct-one": "sk-ant-oat01-token-one", "acct-two": "sk-ant-oat01-token-two"}
    )
    urlopen = _fake_urlopen(
        {
            "sk-ant-oat01-token-one": json.dumps(body_one).encode(),
            "sk-ant-oat01-token-two": json.dumps(body_two).encode(),
        }
    )
    port = OAuthAccountUsageRead(store, urlopen=urlopen, now=lambda: now)

    outcome_one = port.read("acct-one", timeout_seconds=5)
    outcome_two = port.read("acct-two", timeout_seconds=5)

    assert outcome_one.status == CensusStatus.OK and outcome_one.reading is not None
    assert outcome_one.reading.windows.five_hour_used == 41
    assert outcome_one.reading.windows.five_hour_resets_at == five_resets.isoformat()
    assert outcome_one.reading.windows.seven_day_used == 12
    assert outcome_one.reading.windows.fable_used == 67
    assert outcome_one.reading.fetched_at == now
    assert outcome_two.status == CensusStatus.OK and outcome_two.reading is not None
    assert outcome_two.reading.windows.fable_used is None
    request_one, timeout_one = urlopen.calls[0]
    assert request_one.full_url == usage_census.OAUTH_USAGE_ENDPOINT
    assert request_one.get_header("Authorization") == "Bearer sk-ant-oat01-token-one"
    assert request_one.get_header("Anthropic-beta") == "oauth-2025-04-20"
    assert request_one.get_header("User-agent", "").startswith("claude-code/")
    assert timeout_one == 5


def test_oauth_usage_read_refuses_with_typed_statuses_never_raising() -> None:
    store = _FakeCredentialStore({"a": "sk-ant-oat01-token"})
    endpoint = usage_census.OAUTH_USAGE_ENDPOINT

    def _outcome(response: bytes | BaseException) -> OAuthUsageOutcome:
        urlopen = _fake_urlopen({"sk-ant-oat01-token": response})
        return OAuthAccountUsageRead(store, urlopen=urlopen).read(
            "a", timeout_seconds=5
        )

    expected = [
        (_http_error(endpoint, 401), CensusStatus.OAUTH_UNAUTHORIZED, "http_401"),
        (_http_error(endpoint, 403), CensusStatus.OAUTH_UNAUTHORIZED, "http_403"),
        (_http_error(endpoint, 500), CensusStatus.OAUTH_READ_FAILED, "http_500"),
        (_http_error(endpoint, 302), CensusStatus.OAUTH_READ_FAILED, "http_302"),
        (_http_error(endpoint, 429), CensusStatus.OAUTH_RATE_LIMITED, "http_429"),
        (TimeoutError("t"), CensusStatus.OAUTH_READ_TIMEOUT, "timeout"),
        (
            urllib.error.URLError(TimeoutError("t")),
            CensusStatus.OAUTH_READ_TIMEOUT,
            "timeout",
        ),
        (
            urllib.error.URLError("no route"),
            CensusStatus.OAUTH_READ_FAILED,
            "transport_URLError",
        ),
        (b"not json", CensusStatus.OAUTH_READ_FAILED, "malformed_json"),
        (b"[]", CensusStatus.OAUTH_READ_FAILED, "malformed_body"),
        (b"{}", CensusStatus.NO_METERS, "no_usage_meters"),
    ]
    for response, status, detail in expected:
        assert _outcome(response) == OAuthUsageOutcome(status, detail)

    unenrolled = OAuthAccountUsageRead(store, urlopen=_fake_urlopen({})).read(
        "missing-alias", timeout_seconds=5
    )
    assert unenrolled == OAuthUsageOutcome(
        CensusStatus.CREDENTIAL_UNAVAILABLE, "enrolled_token_unreadable"
    )
    assert OAuthAccountUsageRead(store, urlopen=_fake_urlopen({})).read_with_token(
        "x", timeout_seconds=0
    ) == OAuthUsageOutcome(CensusStatus.OAUTH_READ_TIMEOUT, "no_time_left")


def test_oauth_reading_clamps_percent_and_drops_shapes_it_cannot_use() -> None:
    now = datetime.now(UTC)

    out_of_range = usage_census.oauth_reading(
        {
            "five_hour": {"utilization": 150.0, "resets_at": "2026-01-01T00:00:00Z"},
            "seven_day": {"utilization": 30.4, "resets_at": "2026-01-01T00:00:00Z"},
            "seven_day_opus": None,
        },
        fetched_at=now,
    )
    assert out_of_range is not None
    assert out_of_range.windows.five_hour_used == 100  # clamped, so capped
    assert out_of_range.windows.seven_day_used == 30
    assert out_of_range.windows.fable_used is None

    negative = usage_census.oauth_reading(
        {"five_hour": {"utilization": -5, "resets_at": "x"}}, fetched_at=now
    )
    assert negative is not None and negative.windows.five_hour_used == 0

    for unusable in (
        {"five_hour": "nonsense"},
        {},
        *(
            {"five_hour": {"utilization": not_a_percent, "resets_at": "x"}}
            for not_a_percent in (True, float("nan"), float("inf"), "50")
        ),
    ):
        reading = usage_census.oauth_reading(unusable, fetched_at=now)
        assert reading is not None and not usage_census._has_meters(reading)


def test_a_sonnet_only_scoped_meter_never_caps_the_fable_slot() -> None:
    now = datetime.now(UTC)
    resets = (now + timedelta(days=2)).isoformat()
    body = _oauth_body(five=10, seven=20)
    body["seven_day_sonnet"] = {"utilization": 100.0, "resets_at": resets}
    body["limits"] = [
        {
            "kind": "weekly_scoped",
            "scope": {"model": {"display_name": "Sonnet"}},
            "percent": 100,
            "resets_at": resets,
        }
    ]

    reading = usage_census.oauth_reading(body, fetched_at=now)

    assert reading is not None and reading.windows.fable_used is None
    rows = usage_census.capacity_rows(
        account_alias="a", seat_aliases=["max-a"], reading=reading, now=now
    )
    weekly = [row for row in rows if row.model == "fable"]
    assert [(row.state, row.used_percent) for row in weekly] == [("available", 20)]


_LEAKY_TOKEN = "sk-ant-oat01-LEAKY-TOKEN-NEVER-PRINTED"


class _RaisingBodyResponse(_FakeHTTPResponse):
    def __init__(self, error: BaseException) -> None:
        super().__init__(b"")
        self._error = error

    def read(self) -> bytes:
        raise self._error


@pytest.mark.parametrize(
    ("make", "detail"),
    [
        (
            lambda: _RaisingBodyResponse(http.client.IncompleteRead(b"par")),
            "transport_IncompleteRead",
        ),
        (lambda: http.client.BadStatusLine("garbage"), "transport_BadStatusLine"),
        (
            lambda: ValueError(f"Invalid header value b'Bearer {_LEAKY_TOKEN}\\n'"),
            "transport_ValueError",
        ),
    ],
)
def test_an_oauth_protocol_failure_is_typed_and_the_pass_continues(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make: Any,
    detail: str,
) -> None:
    store = _FakeCredentialStore({"c": _LEAKY_TOKEN, "d": "sk-ant-oat01-d"})
    body = json.dumps(_oauth_body(five=9.0)).encode()

    def urlopen(request: Any, timeout: float) -> Any:
        if request.get_header("Authorization") != f"Bearer {_LEAKY_TOKEN}":
            return _FakeHTTPResponse(body)
        outcome = make()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    port = OAuthAccountUsageRead(store, urlopen=urlopen)
    ports = _ports(world, oauth_usage=port, oauth_enrolled=lambda a: a in {"c", "d"})

    document = _census(monkeypatch, capsys, world, ports)

    rows = _by_alias(document)
    assert (rows["c"]["status"], rows["c"]["status_detail"]) == (
        "oauth_read_failed",
        detail,
    )
    assert rows["d"]["status"] == "ok" and rows["d"]["session"] == 9
    written = "".join(
        (world.out / name).read_text()
        for name in ("latest.json", "latest.md", "history.jsonl")
    )
    assert _LEAKY_TOKEN not in json.dumps(document) + written


def test_the_default_opener_never_follows_a_redirect() -> None:
    """A 3xx surfaces as an HTTPError: the redirect is never followed, so
    neither the bearer token nor a refresh grant is ever re-sent. A fake
    HTTPS handler answers every request; no network is used."""

    seen: list[str] = []

    class Redirecting(urllib.request.BaseHandler):
        handler_order = 100  # ahead of the default HTTPS handler

        def https_open(self, request: urllib.request.Request) -> Any:
            seen.append(request.full_url)
            headers = email.message.Message()
            headers["Location"] = "https://elsewhere.invalid/steal"
            response = urllib.response.addinfourl(
                io.BytesIO(b""), headers, request.full_url, code=302
            )
            response.msg = "Found"
            return response

    opener = urllib.request.build_opener(usage_census._NoRedirect, Redirecting)
    for url in (usage_census.OAUTH_USAGE_ENDPOINT, usage_census.OAUTH_TOKEN_ENDPOINT):
        request = urllib.request.Request(url, headers={"Authorization": "Bearer x"})
        with pytest.raises(urllib.error.HTTPError) as caught:
            opener.open(request, timeout=1)
        caught.value.close()
        assert caught.value.code == 302
    assert seen == [
        usage_census.OAUTH_USAGE_ENDPOINT,
        usage_census.OAUTH_TOKEN_ENDPOINT,
    ]


# ---------------------------------------------------------------------
# Capacity rows (real database sink); a census row never weakens a cap
# ---------------------------------------------------------------------


def test_capacity_rows_use_the_census_source_one_set_per_attributed_seat(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.login("max-b", "a")
    world.http.usage[world.access("a")] = _oauth_body(
        five=100,
        seven=40,
        fable=95,
        five_resets=world.now + timedelta(hours=2),
    )
    sink = RecordingSink()

    document = _census(monkeypatch, capsys, world, _ports(world, sink=sink))

    # d has no seat logged into it: no rows.
    assert {row.account_alias for row in sink.rows} == {"a", "c"}
    assert all(row.source == CAPACITY_SOURCE == "usage_census" for row in sink.rows)
    by_key = {
        (row.profile_alias, row.model): row
        for row in sink.rows
        if row.account_alias == "a"
    }
    assert set(by_key) == {
        ("max-a", "fable:session"),
        ("max-a", "fable"),
        ("max-b", "fable:session"),
        ("max-b", "fable"),
    }
    session = by_key[("max-a", "fable:session")]
    assert session.state == "capped" and session.limit_kind == "session"
    assert session.used_percent == 100 and session.resets_at is not None
    weekly = by_key[("max-b", "fable")]
    assert weekly.state == "available" and weekly.resets_at is None
    assert weekly.used_percent == 95 and weekly.limit_kind is None
    assert document["capacity_rows"]["written"] == 6


def test_the_default_sink_writes_detail_or_refuses_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    now = datetime.now(UTC)
    rows = [
        CapacityRow(
            profile_alias="max-a",
            model=model,
            state="available",
            observed_at=now,
            resets_at=None,
            limit_kind=kind,
            account_alias="a",
            used_percent=10,
        )
        for model, kind in (("fable:session", "session"), ("fable", None))
    ]

    result = DatabaseCapacitySink(db_path).write(rows)

    connection = sqlite3.connect(db_path)
    stored = connection.execute(
        "SELECT source, account_alias, used_percent, detail "
        "FROM profile_capacity_observations"
    ).fetchall()
    connection.close()
    assert result.refused is None and result.written == 2
    assert set(stored) == {("usage_census", "a", 10.0, None)}


def _provider_cap(
    world: World,
    seat: str,
    *,
    limit_kind: str,
    observed_at: datetime,
    resets_at: datetime | None,
) -> None:
    with world.database.transaction() as connection:
        record_provider_limit_observation(
            connection,
            profile_alias=seat,
            limit_kind=limit_kind,
            resets_at=resets_at,
            detail="provider said so",
            observed_at=observed_at,
        )


def _newest(world: World, seat: str, model: str) -> sqlite3.Row:
    row = world.database.execute(
        "SELECT state, source, limit_kind, used_percent, resets_at "
        "FROM profile_capacity_observations WHERE profile_alias = ? AND model = ? "
        "ORDER BY observation_id DESC LIMIT 1",
        (seat, model),
    ).fetchone()
    assert row is not None
    return row


def _db_census(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    at = now or world.now
    sink = DatabaseCapacitySink(world.db_path, now=lambda: at)
    return _census(monkeypatch, capsys, world, _ports(world, sink=sink, now=now))


def _only_a(world: World, body: dict[str, Any]) -> None:
    """Only max-a is attributed (to a); the others are logged out."""

    world.login("max-b", None)
    world.login("max-c", None)
    world.http.usage[world.access("a")] = body


@pytest.mark.parametrize("cap_age", [timedelta(minutes=1), timedelta(minutes=10)])
def test_a_live_provider_weekly_cap_is_never_cleared_by_a_census_reading(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cap_age: timedelta,
) -> None:
    _only_a(world, _oauth_body(five=11, seven=22))
    _provider_cap(
        world,
        "max-a",
        limit_kind="fable",
        observed_at=world.now - cap_age,
        resets_at=world.now + timedelta(days=2),
    )

    document = _db_census(world, monkeypatch, capsys)

    assert document["capacity_rows"] == {
        "written": 1,
        "refused": None,
        "preserved": 1,
        "unchanged": 0,
    }
    weekly = _newest(world, "max-a", "fable")
    assert (weekly["state"], weekly["source"]) == ("capped", "provider_limit")
    assert _newest(world, "max-a", "fable:session")["source"] == "usage_census"
    refusal = own_capacity_refusal(
        "max-a", world.now, ProfileCapacityEvidence(world.database)
    )
    assert refusal is not None and refusal.kind == "capped"


def test_a_replayed_reading_writes_no_rows_and_a_changed_state_writes_one(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _only_a(world, _oauth_body(five=11, seven=22))

    def census_rows() -> int:
        return int(
            world.database.scalar(
                "SELECT count(*) FROM profile_capacity_observations "
                "WHERE source = 'usage_census'"
            )
        )

    first = _db_census(world, monkeypatch, capsys)
    assert first["capacity_rows"]["written"] == 2 and census_rows() == 2

    replay = _db_census(world, monkeypatch, capsys)
    assert replay["capacity_rows"] == {
        "written": 0,
        "refused": None,
        "preserved": 0,
        "unchanged": 2,
    }
    assert census_rows() == 2

    world.http.usage[world.access("a")] = _oauth_body(
        five=11, seven=100, seven_resets=world.now + timedelta(days=2)
    )
    changed = _db_census(world, monkeypatch, capsys)
    assert (
        changed["capacity_rows"]["written"],
        changed["capacity_rows"]["unchanged"],
    ) == (1, 1)
    assert census_rows() == 3
    assert _newest(world, "max-a", "fable")["state"] == "capped"


def test_a_monthly_spend_cap_is_never_cleared_or_superseded_by_the_census(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _only_a(world, _oauth_body(five=11, seven=100, fable=100))
    _provider_cap(
        world,
        "max-a",
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        observed_at=world.now - timedelta(days=10),
        resets_at=None,
    )

    for _run in range(2):
        document = _db_census(world, monkeypatch, capsys)
        assert document["capacity_rows"]["preserved"] == 1

    newest = _newest(world, "max-a", "fable")
    assert newest["limit_kind"] == MONTHLY_SPEND_LIMIT_KIND
    assert newest["source"] == "provider_limit"
    evidence = ProfileCapacityEvidence(world.database)
    assert monthly_spend_refusal("max-a", evidence) is not None


def test_an_expired_provider_cap_is_cleared_by_a_newer_census_reading(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _only_a(world, _oauth_body(five=11, seven=22, fable=33))
    _provider_cap(
        world,
        "max-a",
        limit_kind="fable",
        observed_at=world.now - timedelta(hours=3),
        resets_at=world.now - timedelta(hours=1),
    )

    document = _db_census(world, monkeypatch, capsys)

    assert document["capacity_rows"]["preserved"] == 0
    weekly = _newest(world, "max-a", "fable")
    assert (weekly["state"], weekly["source"]) == ("available", "usage_census")
    assert weekly["used_percent"] == 33
    evidence = ProfileCapacityEvidence(world.database)
    assert own_capacity_refusal("max-a", world.now, evidence) is None


def test_a_live_watchdog_session_cap_is_preserved(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _only_a(world, _oauth_body(five=20, seven=22))
    _provider_cap(
        world,
        "max-a",
        limit_kind="session",
        observed_at=world.now - timedelta(minutes=1),
        resets_at=world.now + timedelta(minutes=30),
    )

    document = _db_census(world, monkeypatch, capsys)

    assert document["capacity_rows"]["preserved"] == 1
    session = _newest(world, "max-a", "fable:session")
    assert (session["state"], session["source"]) == ("capped", "provider_limit")
    assert _newest(world, "max-a", "fable")["source"] == "usage_census"
    evidence = ProfileCapacityEvidence(world.database)
    assert session_capacity_refusal("max-a", world.now, evidence) is not None


def test_a_census_cap_reaching_further_may_supersede_a_live_timed_cap(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _only_a(
        world,
        _oauth_body(
            five=11, seven=22, fable=100, fable_resets=world.now + timedelta(days=3)
        ),
    )
    _provider_cap(
        world,
        "max-a",
        limit_kind="fable",
        observed_at=world.now - timedelta(minutes=1),
        resets_at=world.now + timedelta(hours=1),
    )

    document = _db_census(world, monkeypatch, capsys)

    assert document["capacity_rows"]["preserved"] == 0
    weekly = _newest(world, "max-a", "fable")
    assert (weekly["state"], weekly["source"]) == ("capped", "usage_census")
    refusal = own_capacity_refusal(
        "max-a",
        world.now + timedelta(hours=2),
        ProfileCapacityEvidence(world.database),
    )
    assert refusal is not None and refusal.kind == "capped"


def test_an_out_of_range_percent_is_clamped_not_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.login("max-c", None)
    world.http.usage[world.access("a")] = _oauth_body(five=101, seven=-3)
    world.http.usage[world.access("b")] = _oauth_body(five=150)

    document = _db_census(world, monkeypatch, capsys)

    assert document["capacity_rows"]["refused"] is None
    assert document["capacity_rows"]["written"] == 4
    rows = _by_alias(document)
    assert rows["a"]["session"] == 100 and rows["a"]["week_all"] == 0
    assert rows["b"]["session"] == 100
    for seat in ("max-a", "max-b"):
        session = _newest(world, seat, "fable:session")
        assert (session["state"], session["used_percent"]) == ("capped", 100.0)


def test_a_locked_database_is_a_typed_sink_status_and_outputs_are_written(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(BUSY_TIMEOUT_ENV, "0")
    holder = sqlite3.connect(world.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        document = _db_census(world, monkeypatch, capsys)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert document["capacity_rows"] == {
        "written": 0,
        "refused": "capacity_db_unavailable: OperationalError",
        "preserved": 0,
        "unchanged": 0,
    }
    latest = json.loads((world.out / "latest.json").read_text())
    assert latest["capacity_rows"]["refused"].startswith("capacity_db_unavailable")
    assert len((world.out / "history.jsonl").read_text().splitlines()) == 1


def _census_row(state: str, observed_at: datetime, resets_at: datetime | None) -> Any:
    return CapacityRow(
        profile_alias="max-a",
        model="fable",
        state=state,
        observed_at=observed_at,
        resets_at=resets_at,
        limit_kind=None,
        account_alias="a",
        used_percent=100 if state == "capped" else 20,
    )


def test_a_newer_attestation_is_never_superseded_by_an_older_census_cap(
    world: World,
) -> None:
    now = datetime.now(UTC)
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations(profile_alias, model, "
            "state, source, observed_at) "
            "VALUES ('max-a', 'fable', 'available', 'operator_attestation', ?)",
            (now.isoformat(),),
        )

    result = DatabaseCapacitySink(world.db_path, now=lambda: now).write(
        [_census_row("capped", now - timedelta(minutes=8), now + timedelta(hours=2))]
    )

    assert result == SinkResult(written=0, preserved=1)
    newest = _newest(world, "max-a", "fable")
    assert (newest["state"], newest["source"]) == ("available", "operator_attestation")


def test_a_census_cap_on_a_provider_cap_never_lets_a_census_available_clear_it(
    world: World,
) -> None:
    now = datetime.now(UTC)
    _provider_cap(
        world,
        "max-a",
        limit_kind="fable",
        observed_at=now - timedelta(minutes=10),
        resets_at=now + timedelta(hours=1),
    )
    sink = DatabaseCapacitySink(world.db_path, now=lambda: now)

    capped = sink.write(
        [_census_row("capped", now - timedelta(minutes=5), now + timedelta(hours=2))]
    )
    available = sink.write([_census_row("available", now, None)])

    assert capped == SinkResult(written=1, preserved=0)
    assert available == SinkResult(written=0, preserved=1)
    newest = _newest(world, "max-a", "fable")
    assert (newest["state"], newest["source"]) == ("capped", "usage_census")
    evidence = ProfileCapacityEvidence(world.database)
    assert own_capacity_refusal("max-a", now, evidence) is not None


# ---------------------------------------------------------------------
# CLI edges
# ---------------------------------------------------------------------


def test_the_example_job_command_parses_through_cli_main(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import yaml

    example = Path(__file__).resolve().parents[1] / "config" / "jobs.example.yaml"
    [job] = [
        job
        for job in yaml.safe_load(example.read_text())["jobs"]
        if job["name"] == "usage-census"
    ]

    with pytest.raises(SystemExit) as parsed:
        cli.main([*job["command"][1:], "--help"])

    assert parsed.value.code == 0
    assert "usage-census" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--no-idle-probe", "--max-age=5", "--idle-every=5"])
def test_the_removed_native_read_flags_are_gone(
    world: World, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--state-dir", str(world.state), "usage-census", flag])
    assert "unrecognized arguments" in capsys.readouterr().err


def test_outputs_are_replaced_atomically_and_a_crash_keeps_the_previous(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _census(monkeypatch, capsys, world, _ports(world))
    before = (world.out / "latest.json").read_bytes()

    def crash(_source: Any, _target: Any) -> None:
        raise OSError("disk went away")

    monkeypatch.setattr(usage_census.os, "replace", crash)
    world.http.usage[world.access("a")] = _oauth_body(five=13)
    with pytest.raises(OSError, match="disk went away"):
        _census(monkeypatch, capsys, world, _ports(world))

    assert (world.out / "latest.json").read_bytes() == before
    assert sorted(path.name for path in world.out.iterdir()) == [
        usage_census.CENSUS_LOCK_NAME,
        "history.jsonl",
        "latest.json",
        "latest.md",
    ]


def test_a_missing_state_db_is_a_typed_refusal_with_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        usage_census, "build_ports", lambda **_k: pytest.fail("ports built")
    )
    out = tmp_path / "out"

    code = cli.main(
        [
            "--state-dir",
            str(tmp_path / "state"),
            "usage-census",
            "--json",
            "--db",
            str(tmp_path / "absent.db"),
            "--out-dir",
            str(out),
        ]
    )

    assert code == 1
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["ok"] is False and refusal["reason"] == "state_db_missing"
    assert not out.exists() and not (tmp_path / "absent.db").exists()


def test_an_unusable_config_refuses_with_no_writes(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.config / "accounts.yaml").write_text("accounts: [")
    monkeypatch.setattr(
        usage_census, "build_ports", lambda **_k: pytest.fail("ports built")
    )

    code = cli.main(
        [
            "--state-dir",
            str(world.state),
            "usage-census",
            "--json",
            "--config-dir",
            str(world.config),
            "--out-dir",
            str(world.out),
        ]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "census_config_unusable"
    # The census lock is taken before the config is read (packet 2 of
    # correction 6cf4c737); no output is written.
    assert sorted(path.name for path in world.out.iterdir()) == [
        usage_census.CENSUS_LOCK_NAME
    ]


# ---------------------------------------------------------------------
# Correction 6cf4c737: one refresher per grant, re-checked before the POST
# ---------------------------------------------------------------------


def _refreshable(world: World, alias: str) -> str:
    """``alias``'s canonical token expired, with a grant the fake token
    endpoint rotates; returns the new access token."""

    world.canonical(alias, expires=world.now - timedelta(minutes=1))
    new_access, new_grant = world.access(alias, 2), world.refresh(alias, 2)
    world.secrets.update((new_access, new_grant))
    world.http.grants[world.refresh(alias)] = {
        "access_token": new_access,
        "refresh_token": new_grant,
        "expires_in": 3600,
    }
    world.http.usage[new_access] = _oauth_body(five=41, seven=42, fable=43)
    return new_access


def test_a_grant_rotated_before_the_request_is_never_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Packet 1: a concurrent refresher rotates the canonical grant after
    the peer check and before the pre-request read. The census re-reads
    the store, sees a different grant digest and sends nothing: the
    rotated-away grant is never replayed to the token endpoint."""

    _refreshable(world, "b")
    ports = _ports(world)
    rewritable = world.keychain.port.rewritable
    rotated: dict[str, bytes] = {}

    def rotate_then_check(config_dir: Path) -> bool:
        if config_dir == world.canon_dir["b"] and not rotated:
            world.canonical("b", expires=world.now + timedelta(hours=8), generation=3)
            rotated.update(world.snapshot())
        return rewritable(config_dir)

    monkeypatch.setattr(world.keychain.port, "rewritable", rotate_then_check)

    row = _by_alias(_census(monkeypatch, capsys, world, ports))["b"]

    assert rotated, "the competing rotation ran"
    assert (row["status"], row["status_detail"], row["refreshed"]) == (
        "refresh_unproven",
        "canonical_grant_changed",
        False,
    )
    assert row["fix"] == "hermes-orchestrator usage-census"
    assert world.http.refresh_calls == []
    assert world.keychain.replaced == []
    assert world.snapshot() == rotated  # every store byte-identical


def _renewal_event(
    world: World, event_type: str, alias: str = "b", **payload: Any
) -> str:
    from hermes_orchestrator import credential_renewal
    from hermes_orchestrator.events import EventInput, EventStore

    _seats, accounts = world.registries()
    aggregate_id = credential_renewal._aggregate_id(
        "canonical", alias, accounts.config_dir("canonical", alias)
    )
    event = EventInput(
        event_type=f"credential_renewal.{event_type}",
        aggregate_type=credential_renewal.AGGREGATE_TYPE,
        aggregate_id=aggregate_id,
        payload=payload,
    )
    with world.database.transaction() as connection:
        EventStore(world.database).append(connection, event)
    return event.event_id


@pytest.mark.parametrize(
    "journal",
    ["claimed", "takeover", "renewed_after_expired_claim", "trigger_intended"],
)
def test_an_open_renewal_claim_blocks_the_refresh(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    journal: str,
) -> None:
    """Packet 3: INFRA-388's renewal owner holds the canonical grant (an
    open, unexpired claim, or an unsettled trigger intent even after its
    claim was released): the census sends nothing."""

    _refreshable(world, "b")
    ahead = (world.now + timedelta(minutes=5)).isoformat()
    past = (world.now - timedelta(minutes=5)).isoformat()
    if journal == "renewed_after_expired_claim":
        _renewal_event(world, "claimed", claim_token="t", expires_at=past)
        _renewal_event(world, "renewed", claim_token="t", expires_at=ahead)
    elif journal == "trigger_intended":
        _renewal_event(world, "claimed", claim_token="t", expires_at=ahead)
        _renewal_event(world, "trigger_intended", claim_token="t")
        _renewal_event(world, "released", claim_token="t")
    else:
        _renewal_event(world, journal, claim_token="t", expires_at=ahead)
    before = world.snapshot()

    rows = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))

    assert (rows["b"]["status"], rows["b"]["status_detail"]) == (
        "refresh_unproven",
        "renewal_claim_open",
    )
    assert rows["b"]["fix"] == "hermes-orchestrator usage-census"
    assert world.http.refresh_calls == []
    assert world.snapshot() == before
    assert rows["a"]["status"] == "ok"  # another grant is unaffected


@pytest.mark.parametrize("closed_by", ["released", "completed", "expired"])
def test_a_closed_renewal_claim_does_not_block_the_refresh(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    closed_by: str,
) -> None:
    """Packet 3: a released or completed claim (credential_renewal
    journals ``completed`` with its ``released``), a settled intent, or a
    claim whose lease has expired does not hold the grant."""

    _refreshable(world, "b")
    ahead = (world.now + timedelta(minutes=5)).isoformat()
    past = (world.now - timedelta(minutes=5)).isoformat()
    if closed_by == "expired":
        _renewal_event(world, "claimed", claim_token="t", expires_at=past)
    else:
        _renewal_event(world, "claimed", claim_token="t", expires_at=ahead)
        intent = _renewal_event(world, "trigger_intended", claim_token="t")
        _renewal_event(world, "trigger_landed", intent_event_id=intent)
        if closed_by == "completed":
            _renewal_event(world, "completed", claim_token="t")
        _renewal_event(world, "released", claim_token="t")

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["refreshed"], row["session"]) == ("ok", True, 41)
    assert len(world.http.refresh_calls) == 1


def test_an_unreadable_renewal_journal_blocks_the_refresh(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Packet 3: a claim read that fails proves nothing, so no request."""

    def unreadable(_database: Any, _now: Any) -> Any:
        def held(*_args: Any) -> bool:
            raise sqlite3.OperationalError("database is locked")

        return held

    monkeypatch.setattr(usage_census, "renewal_claim_check", unreadable)
    _refreshable(world, "b")

    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]

    assert (row["status"], row["status_detail"]) == (
        "refresh_unproven",
        "renewal_claim_unreadable",
    )
    assert world.http.refresh_calls == []


def test_a_second_census_is_refused_while_one_runs(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Packet 2: with the census lock held by another pass, run() refuses
    ``census_running`` before any read: no ports, no refresh, no sink,
    no outputs. A plain rerun after the holder finishes clears it."""

    import fcntl

    _refreshable(world, "b")
    world.out.mkdir()
    before = world.snapshot()
    with open(world.out / usage_census.CENSUS_LOCK_NAME, "a") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(
            usage_census, "build_ports", lambda **_k: pytest.fail("ports built")
        )
        monkeypatch.setattr(
            usage_census, "write_outputs", lambda *_a: pytest.fail("outputs written")
        )
        monkeypatch.setattr(
            usage_census,
            "run_census_pass",
            lambda *_a: pytest.fail("census pass ran"),
        )

        code = cli.main(
            [
                "--state-dir",
                str(world.state),
                "usage-census",
                "--json",
                "--config-dir",
                str(world.config),
                "--out-dir",
                str(world.out),
            ]
        )

        assert code == 1
        assert json.loads(capsys.readouterr().out) == {
            "ok": False,
            "reason": "census_running",
        }
        assert world.http.calls == []
        assert world.keychain.argv == []
        assert world.snapshot() == before
        assert sorted(path.name for path in world.out.iterdir()) == [
            usage_census.CENSUS_LOCK_NAME
        ]
    monkeypatch.undo()

    sink = RecordingSink()
    row = _by_alias(_census(monkeypatch, capsys, world, _ports(world, sink=sink)))["b"]
    assert (row["status"], row["refreshed"]) == ("ok", True)
    assert sink.rows and (world.out / "latest.json").is_file()


def test_run_local_refusals_carry_their_own_fix_not_enroll(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Packet 4: ``process_list_unavailable`` and
    ``live_config_dir_unresolved`` are states of the run, not of the
    canonical store: enrolling clears neither. Each row -- and the seat
    rows that carry the account's fix -- names its own fix."""

    world.canonical("b", expires=world.now - timedelta(minutes=1))
    world.http.grants[world.refresh("b")] = AssertionError("must not refresh")

    unavailable = _census(monkeypatch, capsys, world, _ports(world, live=None))
    row = _by_alias(unavailable)["b"]
    assert (row["status_detail"], row["fix"]) == (
        "process_list_unavailable",
        "hermes-orchestrator usage-census",
    )
    assert _by_seat(unavailable)["max-b"]["fix"] == "hermes-orchestrator usage-census"

    cut = tmp_path / "My"
    live = LiveProcesses(config_dirs=frozenset({str(cut)}))
    unresolved = _census(monkeypatch, capsys, world, _ports(world, live=live))
    row = _by_alias(unresolved)["b"]
    fingerprint = _config_dir_fingerprint(Path(os.path.realpath(cut)))
    assert row["status_detail"] == "live_config_dir_unresolved"
    assert fingerprint in row["fix"]
    assert "stop the claude process" in row["fix"]
    assert row["fix"].endswith("then rerun hermes-orchestrator usage-census")
    assert "credential enroll" not in row["fix"]
    assert _by_seat(unresolved)["max-b"]["fix"] == row["fix"]
    # The unresolved directory's own seat row carries the same fingerprint.
    assert f"live {fingerprint}" in _by_seat(unresolved)
    assert world.http.refresh_calls == []

    # A store problem enrolment does clear keeps the enroll fix.
    world.keychain.unreadable.add(world.keychain.service(world.seat_dir["max-a"]))
    peer = _by_alias(_census(monkeypatch, capsys, world, _ports(world)))["b"]
    assert (peer["status_detail"], peer["fix"]) == (
        "seat max-a unreadable",
        "hermes-orchestrator credential enroll --account b",
    )
