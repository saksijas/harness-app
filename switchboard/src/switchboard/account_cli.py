"""`switchboard account ...` commands: list, check, login, disable, enable (M3c).

- `list` probes every account now (Fix accounts-live: a saved verdict is
  never shown as current), each within the probe timeout, and marks each
  line `live`, or `last checked <time>` when its probe failed (it still
  works while a provider is down). It prints no path, token or fingerprint
  beyond 8 characters.
- `check` probes now through the real HealthMonitor rules (duplicate, drift,
  re-enable of a probe-disabled account); `--accept-login` first makes a
  pending login change the baseline.
- `login` runs the provider's own interactive login (absolute binary or the
  server's sudo wrapper, never a shell function) with an allowlisted
  environment, then probes and applies the result like `check`.
- `disable` sets the operator flag, which no probe clears; `enable` clears it
  and a run's usable switch-off, never a login that needs a fix (needs
  login, duplicate, changed login), and a cooldown only with
  `--clear-cooldown` (M3c Task 6 fixes).

Exit codes: 0 ok (a cooling account whose login is fine is ok); 1 an account
is not healthy or the login failed; 2 a usage error (unknown alias, no
terminal, nothing to accept, missing directory). Each command's --help
lists its own (DESCRIPTIONS).
"""

import argparse
import asyncio
import getpass
import json
import os
import shlex  # M3c Task 6 fixes
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from switchboard.config import AccountConfig, Config
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.account_health import AccountProber
from switchboard.core.account_state import ProbeResult  # Fix accounts-live
from switchboard.core.account_status import AccountStatus, account_status
from switchboard.core.health_monitor import (  # M3c final fixes
    LOGGED_OUT,
    LOGIN_NOT_VERIFIED,
    HealthMonitor,
    _login_fix,
    needs_fingerprint,
)
from switchboard.core.service import Core
from switchboard.core.store import connect

Interactive = Callable[[Sequence[str], Mapping[str, str]], int]

LOGIN_VERIFIED = "login verified by the operator"

# M3c Task 6 fixes: each command's --help text, with its exit codes.
DESCRIPTIONS = {
    "review-token": "Store the `claude setup-token` credential PR reviews use for\n"
    "ALIAS in the macOS Keychain (service switchboard-review-token). The token\n"
    "is read from a hidden prompt or one stdin line, and is never printed.\n\n"
    "exit codes: 0 stored (or removed with --remove); 1 the Keychain refused or\n"
    "nothing was stored; 2 no token given or unknown alias",
    "list": "Probe each account now and show its status, usage and fix line,\n"
    "marked live, or `last checked <time>` when the probe failed.\n\n"
    "exit codes: 0 always; 2 on a usage error or when the database cannot be opened\n"
    "(run it as the daemon user)",
    "check": "Probe logins now (all accounts, or ALIAS) and print each status.\n\n"
    "exit codes:\n"
    "  0  every checked account is logged in and verified (a cooling account\n"
    "     counts: it comes back by itself when the cooldown ends)\n"
    "  1  an account needs a fix (disabled, needs login, duplicate, changed\n"
    "     login, probe error); its fix line is printed\n"
    "  2  unknown alias, --accept-login without an alias or without a\n"
    "     pending login change, or the database cannot be opened",
    "login": "Run the provider's own login for ALIAS in this terminal, then\n"
    "verify it (on a server: Codex uses device auth).\n\n"
    "exit codes:\n"
    "  0  logged in and verified\n"
    "  1  the provider's login failed, or the account still needs a fix\n"
    "     (duplicate, changed login, disabled); its fix line is printed\n"
    "  2  unknown alias, no terminal, (server) a missing account directory,\n"
    "     or the database cannot be opened",
    "disable": "Stop using ALIAS until `account enable`. No probe clears it.\n\n"
    "exit codes: 0 disabled; 2 unknown alias or the database cannot be opened",
    "enable": "Clear `account disable` and a run's switch-off of ALIAS. A login\n"
    "that needs a fix (needs login, duplicate, changed login) stays off, and a\n"
    "cooldown stays unless --clear-cooldown.\n\n"
    "exit codes:\n"
    "  0  enabled (it may still be cooling)\n"
    "  1  the login needs its own fix first; the status and fix line are printed\n"
    "  2  unknown alias or the database cannot be opened",
}


def _interactive(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """The provider's login in the operator's terminal (stdin/stdout shared).
    Ctrl-C aborts it: reported as a failed login, never verified."""
    try:
        return subprocess.run(list(argv), env=dict(env)).returncode
    except KeyboardInterrupt:
        return 130
    except OSError:
        return 127


def _open(config: Config) -> Core:
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    capacity.sync_accounts(core, config.accounts)
    return core


def _usage_text(s: st.AccountState) -> str:
    parts = [
        f"{w.kind} {w.used_percent}%" for w in s.usage if w.used_percent is not None
    ]
    return ", ".join(parts) or "-"


# Fix accounts-live
def _checked(result: ProbeResult | None, before: tuple[str, str] | None) -> str:
    """`live` when this probe answered (logged in or not); else when the
    last verdict a probe gave (`st.last_verdict`, read before it) was taken."""
    if result is not None and result.status in ("ok", "auth"):
        return "live"
    return f"last checked {before[1]}" if before else "never checked"


# end Fix accounts-live


def _rows(
    core: Core,
    configured: set[str],
    hint: str,
    results: Mapping[str, ProbeResult] | None = None,  # Fix accounts-live
    before: Mapping[str, tuple[str, str] | None] | None = None,
) -> list[dict[str, str | None]]:
    now = core.clock()
    rows: list[dict[str, str | None]] = []
    for s in st.list_states(core):
        if s.alias not in configured:
            continue  # a row left by an alias removed from accounts.yaml
        status = account_status(s, now, hint)
        rows.append(
            {
                "alias": s.alias,
                "provider": s.provider,
                "status": status.label,
                "health": s.health,
                "usage": _usage_text(s),
                "fix": status.fix,
                "warning": status.warning,  # M3c Task 6 fixes
                "fingerprint": (s.fingerprint or "")[:8] or None,
                # Fix accounts-live
                "checked": _checked(
                    (results or {}).get(s.alias), (before or {}).get(s.alias)
                ),
            }
        )
    return rows


# M3c Task 6 fixes
def _fix_lines(status: AccountStatus) -> list[str]:
    """`fix: <cmd>`, or for a cooldown `override: <cmd>` plus its warning."""
    if not status.fix:
        return []
    if status.warning:
        return [f"  override: {status.fix}", f"  warning: {status.warning}"]
    return [f"  fix: {status.fix}"]


def _print_check(core: Core, aliases: Sequence[str], hint: str) -> bool:
    """One status per account. When a fix line follows, only the status label
    is printed: the health detail may carry the monitor's own fix command,
    and the operator must see one command (M3c Task 6 fixes). A cooling
    account whose login is fine is ok (it comes back by itself)."""
    all_ok = True
    for alias in aliases:
        s = st.get_state(core, alias)
        status = account_status(s, core.clock(), hint)
        cooling = status.warning is not None
        ok = s.health == "ok" and (status.label == "ready" or cooling)
        all_ok &= ok
        lines = _fix_lines(status)
        if lines:
            # Fix accounts-live: a detail that carries no command of its own
            # ("not logged in") says why.
            why = s.health_detail if s.health == "auth" else None
            why = f" ({why})" if why and "fix:" not in why else ""
            print(f"{alias}: {status.label}{why}")
            print("\n".join(lines))
        else:
            label = "ok" if ok else status.label
            print(f"{alias}: {label} - {s.health_detail or s.health}")
    return all_ok


# end M3c Task 6 fixes


def login_command(
    config: Config, acct: AccountConfig, prober: AccountProber
) -> tuple[list[str], dict[str, str]]:
    """The provider's login argv and its environment: the probes' allowlist
    (no SWITCHBOARD_*, no GH_*). Server mode goes through the sudo wrappers,
    so the login runs as the worker user that owns the directory (M4S Task
    11: inside the read-only namespace, SB_EGRESS_NS=sb-ro)."""
    if acct.provider == "claude":
        return [*prober.claude_prefix(), "auth", "login"], prober.claude_env(
            acct.config_dir
        )
    env = dict(prober.codex_env_for(acct.config_dir))
    env.update(prober.egress_env())  # M4S Task 11: sb-ro on a server
    if config.settings.worker_user:
        # codex-worker accepts TMPDIR only as a run's own temp dir; the
        # operator's shell value would be refused (and a login needs none).
        env.pop("TMPDIR", None)
        # M3c Task 6 fixes: a headless server cannot take the browser's
        # localhost callback: device auth, the one login vector codex-worker
        # accepts. Laptop mode keeps the bare (browser) login.
        return [*config.codex_cli_prefix(), "login", "--device-auth"], env
    return [*config.codex_cli_prefix(), "login"], env


def _owner(config: Config, acct: AccountConfig) -> str | None:
    s = config.settings
    if not s.worker_user:
        return None
    return (
        (s.codex_worker_user or s.worker_user)
        if acct.provider == "codex"
        else s.worker_user
    )


def _missing(path: Path) -> bool:
    """True only when the directory is definitely absent. On the server the
    daemon user may not be allowed to look (PermissionError): not missing,
    the wrapper validates it as the owner. (os.stat, not Path.exists: that
    one reads any OSError, EACCES included, as absent.)"""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def run(
    args: argparse.Namespace,
    config: Config,
    config_hint: str,
    *,
    prober: AccountProber | None = None,
    run_interactive: Interactive | None = None,
    isatty: Callable[[], bool] | None = None,
) -> int:
    cmd = args.account_command
    alias = getattr(args, "alias", None)
    known = {a.alias: a for a in config.accounts}
    if alias is not None and alias not in known:
        print(f"unknown account: {alias}", file=sys.stderr)
        return 2
    if cmd == "check" and args.accept_login and alias is None:
        print("--accept-login needs an alias", file=sys.stderr)
        return 2
    if cmd == "review-token":  # 077 T5: Keychain only; no Core, no probes
        return _review_token(alias, args.remove)
    if cmd == "login":  # refused before anything is opened, synced or run
        if not (isatty or sys.stdin.isatty)():
            print(
                "account login needs a terminal: the provider's login asks you to "
                "finish in a browser. Run it from an interactive shell.",
                file=sys.stderr,
            )
            return 2
        acct = known[alias]
        owner = _owner(config, acct)
        if owner and _missing(acct.config_dir):
            path = shlex.quote(str(acct.config_dir))  # M3c Task 6 fixes
            print(
                f"{acct.config_dir} does not exist. fix: install -d -o {owner} "
                f"-m 0700 {path}",
                file=sys.stderr,
            )
            return 2
    core = _open(config)
    if cmd == "enable":
        return _enable(core, alias, args.clear_cooldown, config_hint)
    if cmd == "disable":
        st.set_disabled(core, alias, True, args.reason or "")
        print(f"disabled {alias}")
        return 0
    prober = prober or AccountProber(config)
    # M3c Task 6 fixes: the monitor's fix lines name this config dir.
    monitor = HealthMonitor(core, config.accounts, prober, config_hint=config_hint)
    if cmd == "list":
        # Fix accounts-live: probe now; a failed probe keeps (and names the
        # time of) the last verdict a probe gave.
        before = {a: st.last_verdict(core.conn, a) for a in known}
        results = asyncio.run(monitor.check())
        rows = _rows(core, set(known), config_hint, results, before)
        if args.json:
            print(json.dumps(rows))
            return 0
        for r in rows:
            print(
                f"{r['alias']:<14}{r['provider']:<8}{r['status']:<40}"
                f"{r['usage']:<24}{r['checked']}"
            )
            lines = _fix_lines(AccountStatus(r["status"], r["fix"], r["warning"]))
            if lines:
                print("\n".join(lines))
        return 0
    if cmd == "check":
        if args.accept_login:
            try:
                st.accept_drift(core, alias, configured=set(known))
            except st.LoginHeld as exc:
                # M3c final fixes: never adopt a login another alias holds.
                print(
                    f"{exc}; nothing accepted. {_login_fix(alias, config_hint)} "
                    f"with a different account than {exc.holder}",
                    file=sys.stderr,
                )
                return 1
            except ValueError as exc:
                # M3c Task 6 fixes: nothing to accept: say what to run.
                fix = f"account check {alias} --config {shlex.quote(config_hint)}"
                print(f"{exc}; run switchboard {fix}", file=sys.stderr)
                return 2
        aliases = [alias] if alias else sorted(known)
        asyncio.run(monitor.check(set(aliases)))
        return 0 if _print_check(core, aliases, config_hint) else 1
    return _login(
        config,
        core,
        known[alias],
        prober,
        monitor,
        config_hint,
        run_interactive or _interactive,
    )


def _read_token() -> str:
    """The token from a terminal prompt (no echo) or, when piped, one stdin
    line. Never printed."""

    if sys.stdin.isatty():
        return getpass.getpass("Claude review token (input hidden): ").strip()
    return sys.stdin.readline().strip()


def _review_token(alias: str, remove: bool) -> int:
    """077 T5: `account review-token <alias> [--remove]`. The token comes
    from stdin, goes to the Keychain under `switchboard-review-token/<alias>`
    and is never echoed, logged or put in argv."""

    from switchboard.pr_review import sessions

    if remove:
        if sessions.remove_review_token(alias):
            print(f"removed the review token for {alias}")
            return 0
        print(f"no review token stored for {alias}", file=sys.stderr)
        return 1
    token = _read_token()
    if not token:
        print("no token given; nothing stored", file=sys.stderr)
        return 2
    if not sessions.store_review_token(alias, token):
        print(
            "could not store the token (it must look like a `claude "
            "setup-token` credential, and the Keychain must be reachable)",
            file=sys.stderr,
        )
        return 1
    print(f"stored the review token for {alias}")
    return 0


# M3c Task 6 fixes
CLEARED_COOLDOWN = (
    "cooldown cleared: the account is picked again now; if its limit has not "
    "reset, the next run hits it again (a weekly limit will hit again at once)"
)


def _enable(core: Core, alias: str, clear_cooldown: bool, hint: str) -> int:
    """Clear what `disable` set and a run's switch-off (st.operator_enable).
    A login that needs a fix stays off: its status and own fix line are
    printed, exit 1. A cooldown stays unless clear_cooldown."""
    cleared = st.operator_enable(
        core, alias, clear_cooldown=clear_cooldown, logged_out=LOGGED_OUT
    )
    s = st.get_state(core, alias)
    status = account_status(s, core.clock(), hint)
    if s.health in st.ENABLE_BLOCKED_HEALTH or not s.usable:
        note = " (the disable flag is cleared)" if "disabled" in cleared else ""
        print(f"{alias} is not usable until its login is fixed{note}")
        print(f"{alias}: {status.label}")
        print("\n".join(_fix_lines(status)))
        return 1
    print(f"enabled {alias}")
    if "cooldown" in cleared:
        print(CLEARED_COOLDOWN)
    if status.label != "ready":
        print(f"{alias}: {status.label}")
        lines = _fix_lines(status)
        if lines:
            print("\n".join(lines))
    return 0


# end M3c Task 6 fixes


def _login(
    config: Config,
    core: Core,
    acct: AccountConfig,
    prober: AccountProber,
    monitor: HealthMonitor,
    hint: str,
    run_interactive: Interactive,
) -> int:
    if not config.settings.worker_user and _missing(acct.config_dir):
        acct.config_dir.mkdir(parents=True, mode=0o700)
    argv, env = login_command(config, acct, prober)
    print(
        f"Logging {acct.alias} in ({acct.provider}). Finish the browser step, "
        "then come back.",
        flush=True,
    )
    code = run_interactive(argv, env)
    if code != 0:
        print(
            f"{acct.provider} login exited with {code}; nothing was verified",
            file=sys.stderr,
        )
        return 1
    results = asyncio.run(monitor.check({acct.alias}))
    s = st.get_state(core, acct.alias)
    result = results.get(acct.alias)
    # M3c final fixes: the monitor's rule. A check without a fingerprint
    # verifies nothing on an account that has a login to compare with.
    unverified = (
        result is not None and result.fingerprint is None and needs_fingerprint(core, s)
    )
    if unverified and not s.usable:
        print(f"{acct.alias}: {LOGIN_NOT_VERIFIED}; it stays off", flush=True)
    if (
        result is not None
        and result.status == "ok"
        and not unverified
        and s.health == "ok"
        and not s.usable
        and not s.disabled
    ):
        # The operator just logged in and the probe verified it (not a
        # duplicate or drift): bring back an account a run switched off. The
        # operator `disabled` flag and any cooldown are left alone.
        st.set_usable(core, acct.alias, True, LOGIN_VERIFIED)
    return 0 if _print_check(core, [acct.alias], hint) else 1
