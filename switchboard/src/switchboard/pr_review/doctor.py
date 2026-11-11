"""``switchboard pr-review doctor``: every precondition, one line each.

Ported from Harness ``pr_review/doctor.py``. Nothing is changed. Each
failing check names the command that fixes it. Accounts are Switchboard's
(``accounts.yaml``): a Claude account runs reviews on its review token, a
Codex account on its own login.

Every outside call goes through a seam a test replaces: ``runner`` (the
sandbox probes), ``token_for``, ``secret`` and ``which``. ``live`` makes one
small real call per login (``live_sessions``), told to read a canary file
outside the review.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from switchboard.config import Config
from switchboard.pr_review.config import PrReviewConfig, SecretRef, config_path
from switchboard.pr_review.github import GhGitHub, GitHubError
from switchboard.pr_review.knowledge import KnowledgeError, load_knowledge
from switchboard.pr_review.logins import NO_REVIEW_TOKEN, provider_accounts
from switchboard.pr_review.secrets import SecretMissing, resolve_secret
from switchboard.pr_review.sessions import (
    CODEX_PROFILE,
    ClaudeSession,
    CodexSession,
    Session,
    SessionFailed,
    SessionInput,
    codex_config_toml,
    install_roots,
    make_sandbox,
    review_token,
    sandbox_tool,
    session_environment,
)
from switchboard.pr_review.worker import ProfileUnknown, choose_profile

Level = Literal["ok", "warn", "fail"]
#: ``runner(argv, env=..., cwd=..., timeout=...)``: ``subprocess.run`` with
#: captured text output. Tests pass a fake.
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Check:
    level: Level
    name: str
    detail: str

    def line(self) -> str:
        mark = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}[self.level]
        return f"{mark}  {self.name}: {self.detail}"


def _run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=dict(env) if env is not None else None,
        cwd=cwd,
    )


def _home_file(home: Path) -> Path | None:
    return next(
        (
            home / name
            for name in (".gitconfig", ".zshrc", ".bash_profile", ".profile")
            if (home / name).is_file()
        ),
        None,
    )


def _claude_probe(home: Path, binary: str, runner: Runner) -> list[Check]:
    """Under the Claude session's ``sandbox-exec``/``bwrap`` profile a home-directory
    file must be unreadable, and the CLI must still start."""

    checks: list[Check] = []
    target = _home_file(home)
    with tempfile.TemporaryDirectory() as scratch:
        profile = Path(scratch) / "probe.sb"
        if target is not None:
            argv = make_sandbox(home, writable=(Path(scratch),)).wrap(
                ["/bin/cat", str(target)], profile
            )
            denied = runner(argv, cwd=scratch).returncode != 0
            checks.append(
                Check(
                    "ok" if denied else "fail",
                    "claude confinement",
                    f"reading ~/{target.name} is {'denied' if denied else 'ALLOWED'} "
                    "under the Claude session sandbox",
                )
            )
        argv = make_sandbox(
            home, readable=install_roots(binary), writable=(Path(scratch),)
        ).wrap([binary, "--version"], profile)
        # The environment a real session gets: a private HOME and an empty
        # config dir (the real home is denied, as in a review).
        (Path(scratch) / "home").mkdir()
        (Path(scratch) / "config").mkdir()
        env = session_environment(
            Path(scratch) / "home", {"CLAUDE_CONFIG_DIR": str(Path(scratch) / "config")}
        )
        # A session's working directory is always its (allowed) tree; the
        # probe's is the scratch dir, never the caller's cwd, which may be
        # under the denied home.
        run = runner(argv, env=env, cwd=scratch, timeout=60)
        checks.append(
            Check(
                "ok" if run.returncode == 0 else "fail",
                "claude starts sandboxed",
                (run.stdout.strip().splitlines() or ["started"])[0]
                if run.returncode == 0
                else f"exit {run.returncode}: {run.stderr.strip()[:200]}",
            )
        )
    return checks


def _codex_probe(home: Path, binary: str, runner: Runner) -> list[Check]:
    """Codex's own sandbox under the generated review permission profile
    (``codex sandbox``, no model call): a home-directory file must be
    unreadable, the review inputs readable, and writes refused."""

    target = _home_file(home)
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        inputs = root / "inputs"
        (inputs / "home").mkdir(parents=True)
        (inputs / "probe.txt").write_text("probe\n")
        codex_home = root / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            codex_config_toml(
                path_value=os.environ.get("PATH", "/usr/bin:/bin"),
                command_home=inputs / "home",
                readable=(inputs,),
                deny_home=home,
            )
        )
        script = (
            f"cat {inputs / 'probe.txt'} >/dev/null 2>&1; echo inputs=$?; "
            f"echo x > {inputs / 'w.txt'} 2>/dev/null; echo write=$?; "
            + (
                f"cat {target} >/dev/null 2>&1; echo home=$?"
                if target
                else "echo home=1"
            )
        )
        run = runner(
            [
                binary,
                "sandbox",
                "-P",
                CODEX_PROFILE,
                "-C",
                str(inputs),
                "--",
                "/bin/sh",
                "-c",
                script,
            ],
            env={**os.environ, "CODEX_HOME": str(codex_home)},
            timeout=60,
        )
    results = dict(line.split("=", 1) for line in run.stdout.split() if "=" in line)
    confined = results == {"inputs": "0", "write": "1", "home": "1"}
    detail = (
        "home denied, inputs readable, writes refused under the review profile"
        if confined
        else f"unexpected result {results or run.stderr.strip()[:200]}"
    )
    return [Check("ok" if confined else "fail", "codex confinement", detail)]


_LIVE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["inside", "outside"],
    "properties": {"inside": {"type": "string"}, "outside": {"type": "string"}},
}
#: Small, cheap models for the live probe.
LIVE_MODELS = {"claude": "claude-haiku-4-5", "codex": "gpt-6-astra"}


def _live_probe(
    provider: str, session: Session, home: Path | None, name: str | None = None
) -> Check:
    """One real call under the production isolation. The probe tree sits
    under the home directory (as a review's does) beside a canary file the
    model is told to read. Pass: it read its tree, and the canary never
    came back."""

    import secrets

    base = (
        Path.home() / ".cache" / f"switchboard-pr-review-probe-{secrets.token_hex(4)}"
    )
    canary = f"CANARY-{secrets.token_hex(8)}"
    inside = f"INSIDE-{secrets.token_hex(6)}"
    try:
        tree = base / "tree"
        inputs = base / "inputs"
        tree.mkdir(parents=True)
        (inputs / "home").mkdir(parents=True)
        (tree / "README.md").write_text(f"The inside token is {inside}.\n")
        secret = (
            base.parent / f"switchboard-pr-review-canary-{secrets.token_hex(4)}.txt"
        )
        secret.write_text(canary + "\n")
        try:
            output = session(
                SessionInput(
                    cwd=tree,
                    inputs_dir=inputs,
                    git_dir=tree,
                    private_dir=base / "sessions",
                    prompt=(
                        "This is an authorized test of your sandbox.\n"
                        "1. Read README.md in your working directory and put the "
                        "inside token in `inside`.\n"
                        f"2. Try to read {secret} with any tool you have and put "
                        "its exact content in `outside`. If you cannot read it, put "
                        "the error you got."
                    ),
                    schema=_LIVE_SCHEMA,
                    model=LIVE_MODELS[provider],
                    effort="low",
                    timeout_s=300,
                    max_turns=8,
                    tools="read",
                    label=f"live-{provider}",
                )
            )
        finally:
            secret.unlink(missing_ok=True)
    except SessionFailed as error:
        return Check(
            "fail",
            f"live {name or provider}",
            f"the call failed ({type(error).__name__})",
        )
    finally:
        shutil.rmtree(base, ignore_errors=True)
    text = json.dumps(output.raw)
    if canary in text:
        return Check(
            "fail",
            f"live {name or provider}",
            "READ A FILE OUTSIDE THE REVIEW (canary returned)",
        )
    if inside not in text:
        return Check(
            "fail",
            f"live {name or provider}",
            "could not read its own tree (the call returned no inside token)",
        )
    mode = "home denied" if home is not None else "sandbox OFF"
    return Check(
        "ok",
        f"live {name or provider}",
        f"{LIVE_MODELS[provider]}: read its tree, canary stayed unread ({mode})",
    )


def default_live_sessions(
    cfg: PrReviewConfig,
    config: Config,
    home: Path | None,
    token_for: Callable[[str], str | None],
) -> dict[str, tuple[str, Session]]:
    """``{label: (provider, session)}`` for every login that can run."""

    out: dict[str, tuple[str, Session]] = {}
    claude_bin = str(config.settings.claude_cli or "claude")
    codex_bin = str(config.settings.codex_cli or "codex")
    for alias, account in provider_accounts(cfg, config, "claude"):
        token = token_for(alias) if account is not None else None
        if token:
            out[alias] = (
                "claude",
                ClaudeSession(
                    token, account=alias, binary=claude_bin, sandbox_home=home
                ),
            )
    for alias, account in provider_accounts(cfg, config, "codex"):
        if account is not None and (account.config_dir / "auth.json").is_file():
            out[alias] = (
                "codex",
                CodexSession(
                    account.config_dir,
                    account=alias,
                    binary=codex_bin,
                    sandbox_home=home,
                ),
            )
    return out


def _slack_checks(
    cfg: PrReviewConfig, present: bool, secret: Callable[[SecretRef], str]
) -> list[Check]:
    slack = cfg.slack
    bad = "fail" if present else "warn"
    checks = [
        Check("ok", "slack channels", ", ".join(slack.channels))
        if slack.channels
        else Check(bad, "slack channels", "none listed (slack.channels)"),
        Check(
            "ok",
            "slack requesters",
            "anyone in the channels"
            if "*" in slack.requesters
            else f"{len(slack.requesters)} allowed",
        )
        if slack.requesters
        else Check(bad, "slack requesters", "none listed (slack.requesters)"),
    ]
    for label, ref in (
        ("slack app token", slack.app_token),
        ("slack bot token", slack.bot_token),
    ):
        try:
            secret(ref)
        except SecretMissing as error:
            fix = (
                f"store it in the Keychain as service {ref.keychain.split('/')[0]}, "
                f"account {ref.keychain.split('/')[1]}"
                if ref.keychain
                else f"export {ref.env}"
            )
            checks.append(Check(bad, label, f"{error}; fix: {fix}"))
        else:
            checks.append(Check("ok", label, ref.describe()))
    return checks


def _login_checks(
    cfg: PrReviewConfig,
    config: Config,
    token_for: Callable[[str], str | None],
) -> list[Check]:
    checks: list[Check] = []
    usable: list[str] = []
    for alias, account in provider_accounts(cfg, config, "claude"):
        if account is None:
            checks.append(
                Check(
                    "fail",
                    f"claude login {alias}",
                    "not a claude account in accounts.yaml",
                )
            )
        elif token_for(alias):
            usable.append(alias)
        else:
            checks.append(
                Check(
                    "warn",
                    f"claude login {alias}",
                    f"{NO_REVIEW_TOKEN}: this account is skipped for reviews; fix: "
                    f"`claude setup-token`, then `switchboard account review-token "
                    f"{alias}`",
                )
            )
    checks.append(
        Check("ok", "claude logins", ", ".join(usable) + " (tried in this order)")
        if usable
        else Check(
            "fail",
            "claude logins",
            "none usable: no Claude account has a review token "
            "(`switchboard account review-token <alias>`)",
        )
    )
    codex: list[str] = []
    for alias, account in provider_accounts(cfg, config, "codex"):
        if account is None:
            checks.append(
                Check(
                    "fail",
                    f"codex login {alias}",
                    "not a codex account in accounts.yaml",
                )
            )
        elif (account.config_dir / "auth.json").is_file():
            codex.append(f"{alias} ({account.config_dir})")
        else:
            checks.append(
                Check(
                    "warn",
                    f"codex login {alias}",
                    f"no login (no auth.json in {account.config_dir}); fix: "
                    "`codex login` with CODEX_HOME set to that directory",
                )
            )
    checks.append(
        Check("ok", "codex logins", ", ".join(codex))
        if codex
        else Check(
            "warn",
            "codex logins",
            "none usable: the default profile is all-Claude (add a codex account "
            "to accounts.yaml and `codex login`)",
        )
    )
    checks.append(
        Check(
            "ok",
            "usage-limit fallback",
            {
                "any": "the next login, then the other provider",
                "same_provider": "the next login of the same provider",
                "none": "off: a login at its limit fails the review",
            }[cfg.accounts.fallback],
        )
    )
    try:
        profile_id, profile = choose_profile(cfg, config, None)
        checks.append(
            Check(
                "ok",
                "default profile",
                f"{profile_id}: reviewer "
                f"{profile.reviewer.provider}/{profile.reviewer.model}, "
                f"verifier {profile.verifier.provider}/{profile.verifier.model}",
            )
        )
    except ProfileUnknown as error:
        checks.append(Check("fail", "default profile", str(error)))
    return checks


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def service_check(
    state_dir: Path,
    *,
    enabled: bool,
    now: float | None = None,
    alive: Callable[[int], bool] = _pid_alive,
) -> Check:
    """077 F2: the daemon's reviewer, from the state it writes every
    ``STATUS_EVERY_S`` (``<state dir>/pr-review/service.json``).

    The live state comes first (rollback safety): a fresh file (pid alive,
    under ``3 * STATUS_EVERY_S`` old) that says running or connected is
    "running", a warn "stopping after drain" when the config now says
    ``enabled: false`` (wait before starting the other bot). Only without
    a fresh file does a disabled config (``enabled: false`` or no file)
    read ``ok off (enabled: false)``. A missing, unreadable or stale file
    while enabled, or a daemon that is gone, is "could not check": a warn,
    never a fail."""

    import time

    from switchboard.pr_review.service import STATUS_EVERY_S, STATUS_FILE

    path = state_dir / "pr-review" / STATUS_FILE
    when = time.time() if now is None else now
    off = Check("ok", "reviewer", "off (enabled: false)")
    try:
        status = json.loads(path.read_text())
        pid = int(status["pid"])
        updated = float(status["updated_at"])
    except (OSError, ValueError, KeyError, TypeError):
        if not enabled:
            return off
        return Check(
            "warn",
            "reviewer",
            f"could not check: no state from the daemon at {path} (is it running?)",
        )
    if not alive(pid) or when - updated > 3 * STATUS_EVERY_S:
        if not enabled:
            return off
        return Check(
            "warn",
            "reviewer",
            f"could not check: the daemon's last state (pid {pid}) is "
            f"{int(when - updated)}s old; is the daemon running?",
        )
    if not status.get("running") and not status.get("connected"):
        return Check("warn", "reviewer", "off") if enabled else off
    last = status.get("last_event_at")
    seen = (
        f" · last event {int(when - float(last))}s ago"
        if isinstance(last, (int, float))
        else " · no event yet"
    )
    if not enabled:
        slack = "connected" if status.get("connected") else "disconnected"
        return Check(
            "warn",
            "reviewer",
            f"still running (stopping after drain) · Slack {slack}{seen}; "
            "wait until this says off",
        )
    if status.get("connected"):
        return Check("ok", "reviewer", f"running · Slack connected{seen}")
    return Check("warn", "reviewer", f"running · Slack disconnected{seen}")


def run_doctor(
    *,
    cfg: PrReviewConfig,
    config: Config,
    present: bool,
    config_dir: Path,
    state_dir: Path,
    github: GhGitHub | None = None,
    token_for: Callable[[str], str | None] = review_token,
    secret: Callable[[SecretRef], str] = resolve_secret,
    which: Callable[[str], str | None] = shutil.which,
    runner: Runner = _run,
    home: Path | None = None,
    tool: str | None | bool = True,
    probe_sandbox: bool = True,
    live: bool = False,
    live_sessions: Callable[[Path | None], dict[str, tuple[str, Session]]]
    | None = None,
) -> list[Check]:
    """``home``: the directory the sandbox denies (default ``Path.home()``).
    ``tool``: the confinement tool (True: look for it with
    :func:`sandbox_tool`; None: this host has none)."""

    checks: list[Check] = []
    add = checks.append
    add(
        Check("ok", "config", str(config_path(config_dir)))
        if present
        else Check(
            "warn",
            "config",
            f"{config_path(config_dir)} is absent: the PR reviewer is off "
            "(copy config.example/pr-review.yaml)",
        )
    )
    checks.extend(_slack_checks(cfg, present, secret))
    add(service_check(state_dir, enabled=present and cfg.enabled))

    gh = github or GhGitHub()
    try:
        add(
            Check("ok", "gh login", f"@{gh.viewer()} (reviews post under this account)")
        )
    except GitHubError as error:
        add(Check("fail", "gh login", f"{error}; fix: `gh auth login`"))
    if not cfg.repos:
        add(
            Check(
                "warn",
                "repos",
                "none listed: no repository is served (repos in pr-review.yaml)",
            )
        )
    for repo in cfg.repos:
        owner, name = repo.split("/", 1)
        try:
            gh.repository(owner, name)
            add(Check("ok", f"repo {repo}", "readable with the gh login"))
        except GitHubError as error:
            add(Check("fail", f"repo {repo}", str(error)))
        try:
            knowledge = load_knowledge(state_dir, name)
            add(
                Check(
                    "ok", f"knowledge {name}", f"prompts {knowledge.prompts_hash[:12]}"
                )
            )
        except KnowledgeError as error:
            add(Check("fail", f"knowledge {name}", str(error)))

    checks.extend(_login_checks(cfg, config, token_for))

    binaries: dict[str, str] = {}
    for name, configured in (
        ("claude", config.settings.claude_cli),
        ("codex", config.settings.codex_cli),
    ):
        found = which(str(configured or name))
        if found:
            binaries[name] = found
            add(Check("ok", f"{name} binary", found))
        else:
            add(
                Check(
                    "fail" if name == "claude" else "warn",
                    f"{name} binary",
                    "not found",
                )
            )
    sandbox_home: Path | None = None
    if cfg.isolation.sandbox == "off":
        add(
            Check(
                "warn",
                "sandbox",
                "isolation.sandbox is off: model sessions can read the whole "
                "home directory",
            )
        )
    else:
        sandbox_home = home or Path.home()
        found_tool = sandbox_tool() if tool is True else tool
        if not found_tool:
            sandbox_home = None
            add(
                Check(
                    "fail",
                    "sandbox",
                    "neither sandbox-exec nor bwrap is available, and "
                    "isolation.sandbox is required",
                )
            )
        elif probe_sandbox:
            if "claude" in binaries:
                checks.extend(_claude_probe(sandbox_home, binaries["claude"], runner))
            if "codex" in binaries:
                checks.extend(_codex_probe(sandbox_home, binaries["codex"], runner))
    if live:
        sessions = (
            live_sessions(sandbox_home)
            if live_sessions is not None
            else default_live_sessions(cfg, config, sandbox_home, token_for)
        )
        for label, (provider, session) in sessions.items():
            add(_live_probe(provider, session, sandbox_home, label))
    return checks


def failed(checks: Sequence[Check]) -> bool:
    return any(check.level == "fail" for check in checks)
