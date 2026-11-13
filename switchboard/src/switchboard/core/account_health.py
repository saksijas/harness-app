"""Probe an account's login and limits (M3c). Never raises; every call has a timeout.

Claude: `claude auth status --json` (laptop: `claude_cli` or `claude` on PATH;
server: `worker_cli`, the sudo hop to sbworker), plus the fingerprint, which is
`oauthAccount.accountUuid` from `<CLAUDE_CONFIG_DIR>/.claude.json` (laptop:
read directly; server: `worker_cli --sb-fingerprint`, which prints only that
field). Codex: a short-lived app-server (`account/read`, then
`account/rateLimits/read`); the fingerprint is the `account/read` email only,
never the rateLimits `accountId` (which is missing whenever that second read
fails). Nothing else is read from an account's directory,
and no token is ever read, stored or logged.

`detail` is always a fixed or parsed string, never the CLI's stdout or
stderr or an exception message: Task 3 stores it in the account row and an
event, and CLI output can carry token-like text.

Only a definite "not logged in" is `auth`; anything unreadable, hung or
crashed is `error`, so a flaky probe never marks an account as needing a
re-login. Recording results is Task 3's (health monitor) job.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from switchboard.config import AccountConfig, Config
from switchboard.runtimes.codex_rpc import (
    CodexConnection,
    CodexRpcError,
    CodexUnavailable,
)
from switchboard.runtimes.egress import EGRESS_NS_ENV, hop_env, plan_for  # M4S T11
from switchboard.runtimes.env import (
    CODEX_PASS_THROUGH,
    MODEL_CREDENTIAL_ENVS,  # M4S Task 19
    SECURESTORAGE_ENV,  # Fix accounts-live
    codex_env,
    model_key_envs,  # M4S Task 19
)

try:  # M3c Task 1 owns these types (core/account_state.py).
    from switchboard.core.account_state import Kind, ProbeResult, UsageWindow
except ImportError:  # pragma: no cover - until Task 1 is merged
    # UNUSED once Task 1 is merged: the same shapes as account_state's.
    Kind = Literal["session", "weekly", "other"]  # type: ignore[misc]

    @dataclass(frozen=True)
    class UsageWindow:  # type: ignore[no-redef]
        kind: Kind
        used_percent: int | None
        resets_at: datetime | None

    @dataclass(frozen=True)
    class ProbeResult:  # type: ignore[no-redef]
        status: Literal["ok", "auth", "error"]
        detail: str
        fingerprint: str | None = None
        plan: str | None = None
        windows: tuple[UsageWindow, ...] = ()
        limit_reached: bool = False
        legacy_fingerprint: str | None = None
        live: bool = False


OUT_MAX = 20000
ERR_MAX = 2000
TERM_GRACE = 1.0  # SIGTERM -> SIGKILL, so sudo can relay the SIGTERM
REAP_SECONDS = 0.5
# The CLI's own form ("Not logged in" or "Not logged in. Run claude auth
# login ..."), at the start of a line; anything looser is an `error`.
NOT_LOGGED_IN = re.compile(r"^Not logged in(?:\.|$)", re.MULTILINE)

# 084: `account check` and `account login` prove a Claude login with a real
# request (a live probe), because `claude auth status` reads only the stored
# login and called a dead one fine (incident 2026-11-05/06). One short prompt,
# no tools, no MCP servers, no session file, the smallest model.
LIVE_PROMPT = "Reply with the single word OK."
LIVE_ARGS = (
    "-p",
    LIVE_PROMPT,
    "--output-format",
    "json",
    "--tools",
    "",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--no-session-persistence",
    "--model",
    "haiku",
)
LIVE_TIMEOUT = 60.0
LIVE_REFUSED = (
    "a real request was refused: the login is expired or revoked "
    "(claude auth status may still say logged in)"
)
# What the CLI says when the API refused its credential (401/403, or no
# credential at all). Matched in its result text only, never shown.
LOGIN_REFUSED_TEXT = re.compile(
    r"Not logged in|Please run /login|Failed to authenticate|"
    r"OAuth (?:access )?token (?:is invalid|has expired|has been revoked)|"
    r"Invalid API key|authentication_error",
    re.IGNORECASE,
)
LIMIT_TEXT = re.compile(r"hit your \w+ limit|limit reached", re.IGNORECASE)
# fix round 1: a 403 is also what an API incident or a policy refusal looks
# like ("permission_error", "Request not allowed"), so it counts as a login
# failure only when its body is an authentication error.
AUTH_ERROR_BODY = re.compile(
    r"authentication_error|OAuth (?:access )?token (?:is invalid|has expired|"
    r"has been revoked)|Invalid API key|Not logged in",
    re.IGNORECASE,
)


def login_refused(status: object, text: str) -> bool:
    """Whether an error reply refused the account's credential: a 401; a
    403 whose body is an authentication error; with no HTTP status, the
    CLI's own login texts. Never a usage limit."""
    if status == 429 or LIMIT_TEXT.search(text):
        return False
    if status == 401:
        return True
    if status == 403:
        return bool(AUTH_ERROR_BODY.search(text))
    if isinstance(status, int):
        return False
    return bool(LOGIN_REFUSED_TEXT.search(text))


@dataclass(frozen=True)
class CmdResult:
    code: int
    out: str
    err: str
    timed_out: bool = False


Runner = Callable[[Sequence[str], Mapping[str, str], float], Awaitable[CmdResult]]


class _Group:
    """A process group stopped with codex_rpc's logic (reused, not copied):
    `_signal_group` / `_group_alive` / `_wait_group_gone` only need `_pgid`."""

    _signal_group = CodexConnection._signal_group
    _group_alive = CodexConnection._group_alive
    _wait_group_gone = CodexConnection._wait_group_gone

    def __init__(self, pgid: int) -> None:
        self._pgid = pgid


_REAPING: set[asyncio.Future[None]] = set()  # strong refs while a reap runs

# 035: what `run_cmd` bounds the command with. Tests replace it to count the
# timeout from the moment their fake CLI is ready, not from a launch that a
# loaded machine delays.
_wait_for = asyncio.wait_for


async def _stop(proc: asyncio.subprocess.Process) -> None:
    # start_new_session: pid == pgid, so grandchildren holding the pipes stop
    # too. SIGTERM first: in server mode the leader is sudo, which relays
    # SIGTERM to the CLI it runs as sbworker; a SIGKILL is not relayed and
    # killpg cannot reach sbworker's process (EPERM), so the CLI would live on.
    group = _Group(proc.pid)
    group._signal_group(signal.SIGTERM)
    if not await group._wait_group_gone(TERM_GRACE):
        group._signal_group(signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        proc.kill()
    # A grandchild that left the group (setsid) can hold the pipes, and wait()
    # waits for them: close them so the reap is bounded.
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), REAP_SECONDS)


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """Stop and reap proc. A cancel of the caller does not cut the reap short
    (the task finishes on its own: no zombie, no unclosed transport)."""
    task = asyncio.ensure_future(_stop(proc))
    _REAPING.add(task)
    task.add_done_callback(_REAPING.discard)
    await asyncio.shield(task)


async def run_cmd(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> CmdResult:
    """Run argv in its own process group with exactly `env`. On timeout (or
    when the caller cancels) the whole group is stopped (SIGTERM, then SIGKILL
    after TERM_GRACE) and reaped within about TERM_GRACE + REAP_SECONDS.
    Never raises except CancelledError; a binary that cannot start is 127."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=dict(env),
            cwd="/",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return CmdResult(127, "", str(exc))
    try:
        out, err = await _wait_for(proc.communicate(), timeout)
    except TimeoutError:
        await _reap(proc)
        return CmdResult(124, "", "", timed_out=True)
    except asyncio.CancelledError:
        with contextlib.suppress(asyncio.CancelledError):
            await _reap(proc)
        raise
    return CmdResult(
        proc.returncode or 0,
        out.decode(errors="replace")[:OUT_MAX],
        err.decode(errors="replace")[:ERR_MAX],
    )


def fingerprint_of(raw: str) -> str:
    """First 16 hex chars of sha256: stored to tell accounts apart, never the
    raw id."""
    return hashlib.sha256(raw.strip().encode()).hexdigest()[:16]


def window_kind(minutes: int | None) -> Kind:
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        return "other"
    if 9000 <= minutes <= 12000:  # the weekly window (10080), not a monthly one
        return "weekly"
    if 0 < minutes <= 360:  # the 5-hour window (300)
        return "session"
    return "other"


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _window(raw: Any) -> UsageWindow | None:
    if not isinstance(raw, Mapping) or not _number(raw.get("usedPercent")):
        return None
    reset, resets_at = raw.get("resetsAt"), None
    if _number(reset):
        with contextlib.suppress(OverflowError, ValueError, OSError):
            resets_at = datetime.fromtimestamp(reset, UTC)
    return UsageWindow(
        window_kind(raw.get("windowDurationMins")), int(raw["usedPercent"]), resets_at
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


async def _ignore(*_: Any) -> None:
    return None


async def _refuse(method: str, params: dict[str, Any]) -> dict[str, Any]:
    # A probe never approves anything; it starts no thread, so nothing asks.
    raise CodexRpcError(-32601, f"probe does not serve {method}")


class AccountProber:
    def __init__(
        self,
        config: Config,
        runner: Runner = run_cmd,
        *,
        timeout: float | None = None,
        # M4S Task 19: None (was `codex_env`): codex_env with the account's
        # own model_key_env, as its runs get it.
        codex_env_for: Callable[[Path], Mapping[str, str]] | None = None,
        codex_command: Sequence[str] | None = None,
        live: bool = False,  # 084: prove a Claude login with a real request
        live_timeout: float = LIVE_TIMEOUT,
    ) -> None:
        self.config, self.runner = config, runner
        self.timeout = timeout or config.settings.probe_timeout_seconds
        self.live, self.live_timeout = live, live_timeout  # 084
        # M4S Task 19
        self.model_keys = model_key_envs(config)
        if codex_env_for is None:

            def codex_env_for(config_dir: Path) -> Mapping[str, str]:
                return codex_env(config_dir, keep=self.model_keys.get(config_dir, ()))

        # end M4S Task 19
        self.codex_env_for, self.codex_command = codex_env_for, codex_command

    def _server(self) -> bool:
        s = self.config.settings
        return bool(s.worker_user) and s.worker_cli is not None

    def claude_prefix(self) -> list[str]:
        s = self.config.settings
        if self._server():
            return [str(s.worker_cli)]
        return [str(s.claude_cli or "claude")]

    def claude_env(self, config_dir: Path) -> dict[str, str]:
        """An allowlist (no SWITCHBOARD_* secret can reach the CLI)."""
        env = {k: os.environ[k] for k in CODEX_PASS_THROUGH if k in os.environ}
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        env[SECURESTORAGE_ENV] = str(config_dir)  # Fix accounts-live
        env.update(self.egress_env())  # M4S Task 11
        # M4S Task 19: the account's own model_key_env, as its runs get it
        # (without it an env-key account probes as "not logged in").
        for name in self.model_keys.get(config_dir, ()):
            if name in MODEL_CREDENTIAL_ENVS and name in os.environ:
                env[name] = os.environ[name]
        # end M4S Task 19
        return env

    # M4S Task 11
    def egress_env(self) -> dict[str, str]:
        """{SB_EGRESS_NS: "sb-ro"} on a server: probes and `account login`
        reach the model and OAuth hosts through the read-only namespace
        (spec §5.3, live checklist L9); {} on a laptop."""
        return hop_env(plan_for("read_only", None, self.config))

    # end M4S Task 11

    async def probe(self, account: AccountConfig) -> ProbeResult:
        """One account's login and limits within about `timeout` seconds."""
        name = "claude auth status" if account.provider == "claude" else "codex"
        try:
            # The calls inside have their own timeouts; this one also bounds an
            # injected runner that ignores its timeout argument.
            extra = self.live_timeout if self.live else 0.0  # 084
            async with asyncio.timeout(
                self.timeout + extra + 2 * (TERM_GRACE + REAP_SECONDS) + 1
            ):
                if account.provider == "claude":
                    return await self._claude(account)
                return await self._codex(account)
        except TimeoutError:
            return ProbeResult("error", f"{name} timed out after {self.timeout:g}s")
        except Exception as exc:  # a probe must never take the tick down
            return ProbeResult("error", f"probe crashed ({type(exc).__name__})")

    def _left(self, deadline: float) -> float:
        return max(0.1, deadline - asyncio.get_running_loop().time())

    async def _claude(self, account: AccountConfig) -> ProbeResult:
        deadline = asyncio.get_running_loop().time() + self.timeout
        env = self.claude_env(account.config_dir)
        res = await self.runner(
            [*self.claude_prefix(), "auth", "status", "--json"], env, self.timeout
        )
        if res.timed_out:
            return ProbeResult(
                "error", f"claude auth status timed out after {self.timeout:g}s"
            )
        if res.code == 127 and not res.out:
            return ProbeResult("error", "cannot run claude (exit 127)")
        try:
            data = json.loads(res.out)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
            # Only the CLI's own failure: exit 1 and its "Not logged in"
            # line. A proxy or network error that mentions it is an error.
            if res.code == 1 and NOT_LOGGED_IN.search(f"{res.out}\n{res.err}"):
                return ProbeResult("auth", "not logged in")
            return ProbeResult("error", f"unreadable auth status (exit {res.code})")
        if not data["loggedIn"]:
            return ProbeResult("auth", "not logged in")
        fingerprint = await self._claude_fingerprint(account, env, deadline)
        if self.live:  # 084: the stored login says yes; ask the API itself
            refused = await self._claude_live(env)
            if refused is not None:
                return refused
        return ProbeResult(
            "ok",
            "logged in",
            fingerprint=fingerprint,
            plan=_text(data.get("subscriptionType")),
            live=self.live,  # fix round 1: a real request worked
        )

    # 084
    async def _claude_live(self, env: Mapping[str, str]) -> ProbeResult | None:
        """One real request through the account's config dir (on a server:
        the worker wrapper, which also exports the account's long-lived
        token). None when the API answered, or refused only for a usage
        limit (the login works); else `auth` (the credential was refused) or
        `error`. The detail never carries the CLI's output."""
        res = await self.runner(
            [*self.claude_prefix(), *LIVE_ARGS], env, self.live_timeout
        )
        if res.timed_out:
            return ProbeResult(
                "error", f"the real request timed out after {self.live_timeout:g}s"
            )
        data = None
        for line in reversed(res.out.strip().splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            break
        if not isinstance(data, dict) or not isinstance(data.get("is_error"), bool):
            if NOT_LOGGED_IN.search(f"{res.out}\n{res.err}"):
                return ProbeResult("auth", LIVE_REFUSED)
            return ProbeResult(
                "error", f"the real request gave no readable result (exit {res.code})"
            )
        if not data["is_error"]:
            return None
        status = data.get("api_error_status")
        text = data.get("result") if isinstance(data.get("result"), str) else ""
        if status == 429 or LIMIT_TEXT.search(text):
            return None  # a usage limit: the login itself works
        if login_refused(status, text):
            return ProbeResult("auth", LIVE_REFUSED)
        shown = f"API error {status}" if isinstance(status, int) else "an error"
        return ProbeResult("error", f"the real request failed ({shown})")

    async def claude_email(self, account: AccountConfig) -> str | None:
        """The email of the account's stored Claude login
        (`oauthAccount.emailAddress` in `.claude.json`; on a server through
        `claude-worker --sb-email`, as the fingerprint is), or None."""
        if self._server():
            env = {
                k: v
                for k, v in self.claude_env(account.config_dir).items()
                if k != EGRESS_NS_ENV
            }
            res = await self.runner(
                [str(self.config.settings.worker_cli), "--sb-email"], env, self.timeout
            )
            lines = res.out.strip().splitlines()
            if res.timed_out or res.code != 0 or len(lines) != 1:
                return None
            email = lines[0].strip()
        else:
            try:
                data = json.loads((account.config_dir / ".claude.json").read_text())
                email = data["oauthAccount"]["emailAddress"]
            except (OSError, ValueError, KeyError, TypeError):
                return None
        if not isinstance(email, str) or "@" not in email or not email.isprintable():
            return None
        return email.strip()[:320]

    # end 084

    async def _claude_fingerprint(
        self, account: AccountConfig, env: Mapping[str, str], deadline: float
    ) -> str | None:
        if self._server():
            # The daemon cannot read sbworker's dir: the wrapper prints the one
            # field (deploy/claude-worker --sb-fingerprint).
            # M4S Task 11: no network needed, so the direct sudo line
            # (spec §5.3), never a namespace.
            direct = {k: v for k, v in env.items() if k != EGRESS_NS_ENV}
            res = await self.runner(
                [str(self.config.settings.worker_cli), "--sb-fingerprint"],
                direct,
                self._left(deadline),
            )
            lines = res.out.strip().splitlines()
            if res.timed_out or res.code != 0 or len(lines) != 1:
                return None
            return fingerprint_of(lines[0])
        try:
            data = json.loads((account.config_dir / ".claude.json").read_text())
            uuid = data["oauthAccount"]["accountUuid"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return fingerprint_of(uuid) if _text(uuid) else None

    async def _codex(self, account: AccountConfig) -> ProbeResult:
        deadline = asyncio.get_running_loop().time() + self.timeout
        command = list(
            self.codex_command
            or [*self.config.codex_cli_prefix(), "app-server", "--listen", "stdio://"]
        )
        # codex-worker refuses TMPDIR (exit 64); a probe needs no temp dir.
        env = {
            k: v
            for k, v in self.codex_env_for(account.config_dir).items()
            if k != "TMPDIR"
        }
        env.update(self.egress_env())  # M4S Task 11: sb-ro on a server
        conn = CodexConnection(
            command,
            env,
            Path("/"),
            on_notification=_ignore,
            on_request=_refuse,
            on_exit=_ignore,
            handshake_timeout=self.timeout,
        )
        try:
            await conn.start()
            acct = await conn.request(
                "account/read", {"refreshToken": False}, self._left(deadline)
            )
            if not isinstance(acct, dict):
                return ProbeResult("error", "unreadable account/read reply")
            info, needs = acct.get("account"), acct.get("requiresOpenaiAuth")
            if info is None and "account" in acct and needs is True:
                return ProbeResult("auth", "not logged in")  # the definite form
            if info is None and needs is False:
                # A provider that needs no OpenAI login: nothing to fix.
                return ProbeResult("ok", "no OpenAI login required")
            if not isinstance(info, dict):
                # A missing key, a non-bool flag, a null result (`{}` from
                # codex_rpc): unreadable, never a logout.
                return ProbeResult("error", "unreadable account/read reply")
            try:
                limits = await conn.request(
                    "account/rateLimits/read", {}, self._left(deadline)
                )
            except (CodexRpcError, TimeoutError, CodexUnavailable):
                # API-key accounts have no limits, and an app-server that
                # exits here already confirmed the login: still ok.
                limits = {}
        except TimeoutError:
            return ProbeResult(
                "error", f"codex app-server timed out after {self.timeout:g}s"
            )
        except CodexRpcError as exc:
            return ProbeResult("error", f"codex app-server error {exc.code}")
        except CodexUnavailable as exc:
            started = not str(exc).startswith("cannot start codex")
            return ProbeResult(
                "error", "codex app-server exited" if started else "cannot start codex"
            )
        finally:
            with contextlib.suppress(Exception):
                await conn.close(grace=0.2)
        if not isinstance(limits, dict):
            limits = {}
        snap = limits.get("rateLimits")
        snap = snap if isinstance(snap, dict) else {}
        windows = tuple(
            w
            for w in (_window(snap.get("primary")), _window(snap.get("secondary")))
            if w
        )
        reached = bool(snap.get("rateLimitReachedType")) or any(
            (w.used_percent or 0) >= 100 for w in windows
        )
        # One source only: `account/read`, which every ok probe has. Its only
        # stable identity (codex-cli 0.159.3: ChatgptAccount has `email`,
        # `planType`, `type`; no id) is the email. The rateLimits `accountId`
        # is gone when that read fails, so mixing the two flagged a false
        # drift on a flaky tick. No email (API key, Bedrock, null): None.
        email = _text(info.get("email"))
        fp = fingerprint_of(email) if email else None
        # The old derivation of this same reply (accountId, else email), so a
        # baseline stored before this fix is re-baselined, not flagged.
        old_id = _text(limits.get("accountId"))
        legacy = fingerprint_of(old_id) if old_id else None
        return ProbeResult(
            "ok",
            "logged in",
            fingerprint=fp,
            plan=_text(info.get("planType")) or _text(info.get("type")),
            windows=windows,
            limit_reached=reached,
            legacy_fingerprint=legacy if legacy != fp else None,
        )
