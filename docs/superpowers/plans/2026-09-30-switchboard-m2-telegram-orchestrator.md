# Switchboard M2: Telegram, orchestrator, worker isolation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** I use Switchboard end to end from my phone with Claude workers: I talk to an orchestrator agent over Telegram, agent questions reach me there with buttons, and the daemon runs on the Hetzner box with workers isolated from its state and API.

**Architecture:** Two new units sit on top of the M1 core. `channels.telegram` long-polls the Bot API through an `httpx.AsyncClient` (injectable transport), sends every question from `RunManager.listeners` as one plain-text message with inline buttons, and maps button presses and replies back to `RunManager.answer(..., via="telegram")`. `orchestrator` is one Claude Agent SDK session behind an `OrchestratorBrain` protocol, woken one event at a time from an `asyncio.Queue`, whose only effects are in-process MCP tools that call `RunManager`/`Core`. Workers and the orchestrator CLI run as a separate OS user through a sudo wrapper (`worker_cli`), inside the Claude Code bash sandbox, and the API is served on an owner-only Unix socket.

**Tech Stack:** Python 3.13, uv, pytest + pytest-asyncio, ruff, FastAPI, uvicorn 0.41.0, httpx 0.28.1 (now a runtime dependency), claude-agent-sdk 0.2.162 (bundled Claude Code CLI 2.1.285), sqlite3.

**Spec:** `docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md` (milestone M2; sections Orchestrator, Channels/Telegram, Failure handling, Configuration, Testing, As built (M1)). Read with the [M1 execution record](2026-09-30-switchboard-m1-core-execution.md): this plan targets the code as built, not the M1 plan.

## Global Constraints

- All code lives under `switchboard/`; nothing imports `hermes_orchestrator`.
- Python `>=3.13,<3.14`; ruff `target-version = "py313"`, `line-length = 88`, lint `["E", "F", "I", "UP", "B", "SIM", "RUF"]`.
- Only `Core` (`core/service.py`, plus the existing `core/capacity.py` helpers) writes SQLite. Channels and the orchestrator call `Core` or `RunManager` methods, never `conn.execute`.
- Every state transition writes an `events` row in the same transaction. Process bookkeeping in the new `kv` table (poll offset, orchestrator session id) is not a transition and writes no event.
- Every FastAPI route is `async def` (M1 test `test_routes_are_async` enforces it).
- Answers stay compare-and-set; Telegram answers go through `RunManager.answer(question_id, answer, via="telegram")` only.
- Telegram: long polling only (no webhook), one allowed chat id (`telegram_chat_id`), at most one outgoing message per second, plain text only (never `parse_mode`), long text truncated with a link to the web page. The bot token comes only from the environment variable `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is removed from the process environment at startup.
- The orchestrator never answers `permission`, `approval`, `decision` or `failure` questions: M2 has no `answer_question` tool. Core routes those questions to Telegram verbatim.
- Worker sessions: `sandbox.autoAllowBashIfSandboxed` is always `False` (True would approve Bash before `can_use_tool` runs), `allowUnsandboxedCommands` `False`, `failIfUnavailable` `True`. Never use `ClaudeAgentOptions.user` (it needs root); isolation goes through `cli_path = worker_cli`.
- The web UI is exposed only through `tailscale serve`, never Funnel.
- Default models: workers `claude_model = "claude-opus-5-5"`, orchestrator `orchestrator_model = "claude-opus-5-5"`.
- Testing follows `AGENTS.md`: write the failure modes down before the tests, tests before code, and the M2 flow is covered by an end-to-end test writing `tests/e2e/artifacts/m2_flow.e2e.json`. The only fakes are at external boundaries: the worker runtime, the Telegram HTTP server and the orchestrator's model session.
- Run commands from `switchboard/`: `uv run pytest -q`, `uv run ruff check .`. Baseline before Task 1: `160 passed, 1 deselected`.
- Commit messages end with a blank line and `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. Agent text that Telegram rejects: a question or reply containing emoji or other characters outside the Basic Multilingual Plane counts double against Telegram's 4096 UTF-16-unit limit, and `<`, `*` or `_` break any `parse_mode`. Expected: the message is still delivered, truncated by UTF-16 length with a link to the web page, and sent as plain text. → Task 3 (`test_send_message_payload_is_plain_text`) and Task 4 (`test_truncate_counts_utf16_units`, `test_huge_permission_input_is_truncated`).
2. Daemon restart right after I text the bot: Telegram re-delivers every update not yet confirmed by an offset, so the orchestrator would create the same task twice. Expected: the next offset is persisted after each handled update, a restarted channel resumes from it, and one bad update is skipped instead of blocking the queue. → Task 6 (`test_poll_persists_offset_and_resumes_after_restart`, `test_poll_skips_an_update_whose_handler_fails`).
3. The API socket exposed to the worker user: uvicorn's own `uds=` path chmods the socket to 0666, a crash leaves a stale socket file, and a mistyped `bind_socket` could land in a world-writable directory. Expected: the socket is born 0600 inside a 0700 directory, a stale socket is replaced, and a non-socket file or a group/world-accessible directory stops startup. → Task 11 (`test_socket_is_owner_only`, `test_stale_socket_is_replaced`, `test_refuses_regular_file_and_loose_directory`).
4. `switchboard doctor` reporting PASS when it could not actually test anything: run without root, `sudo -n -u sbworker` fails with "a password is required", which looks like "access denied". Expected: every isolation check FAILs with "could not run the probe as the worker user", and only an explicit `DENIED` from the probe passes. → Task 12 (`test_probe_that_cannot_run_as_worker_fails`).
5. An orchestrator turn that never returns (a hung CLI, a network stall): all later events wait behind it forever. Expected: each wake has a timeout, a timed-out wake counts as an error, two errors reset the session and warn me, and the queue moves on. → Task 9 (`test_hung_wake_times_out_and_resets`).

Also pinned in their owning tasks: the bot token never reaches logs or worker processes (Tasks 3, 7, 11), a listener error never breaks the question flow (Task 5), a tap on a cancelled question says so (Task 6), `git commit` in a sandboxed worktree can write the repo's `.git` but not its hooks (Task 7 plus the on-host check in Task 14), and daemon git calls never run repo hooks that a worker could have planted (Task 7).

---

## File structure

```text
switchboard/
  pyproject.toml                      # httpx moves to runtime dependencies (T1)
  config.example/switchboard.yaml, accounts.yaml, repos.yaml   # M2 keys, host paths (T1, T14)
  src/switchboard/
    config.py                         # SandboxConfig, M2 settings, pop_telegram_token (T1)
    core/
      store.py                        # kv table, messages index (T2)
      models.py                       # Message, MESSAGE_DIRECTIONS (T2)
      service.py                      # messages, kv, record_event (T2)
      snapshot.py                     # status_snapshot, format_status (T4)
      runs.py                         # _spec.git_dir (T7), interrupt, send(source=) (T8)
      worktrees.py                    # daemon git calls never run hooks (T7)
    channels/
      __init__.py
      telegram_api.py                 # TelegramApi (httpx) + TelegramError (T3)
      render.py                       # question rendering, callbacks, truncation (T4)
      telegram.py                     # TelegramChannel: outbox (T5), updates (T6)
    orchestrator/
      __init__.py
      policy.py                       # orchestrator permission boundary (T8)
      tools.py                        # OrchestratorTools, TOOL_SPECS, build_server (T8)
      agent.py                        # Orchestrator wake loop, OrchestratorBrain (T9)
      prompt.py                       # system prompt (T10)
      claude_brain.py                 # ClaudeBrain (Agent SDK) (T10)
    runtimes/
      base.py                         # RunSpec.git_dir (T7)
      sandbox.py                      # sandbox_settings() (T7)
      claude.py                       # cli_path, sandbox, token-free env (T7)
    web/
      api.py                          # POST /api/chat (T11)
      serve.py                        # bind_unix_socket, serve (T11)
    doctor.py                         # isolation checks (T12)
    app.py                            # wiring and lifespan (T7, T11)
    cli.py                            # serve via serve(), doctor (T11, T12)
  deploy/
    README.md, switchboard.service, sudoers, worker-cli, claude-worker, switchboard.nft   (T14)
  README.md                           # (T14)
  tests/
    test_config.py (T1), test_service_messages.py (T2), test_telegram_api.py (T3),
    test_render.py (T4), telegram_fakes.py + test_telegram_channel.py (T5),
    test_telegram_updates.py (T6), test_claude_runtime.py, test_runs.py,
    test_worktrees.py, test_app.py (T7), test_orchestrator_policy.py,
    test_orchestrator_tools.py (T8), test_orchestrator.py (T9),
    test_claude_brain.py (T10), test_serve.py, test_app.py (T11),
    test_doctor.py (T12), e2e/test_m2_flow.py + e2e/artifacts/m2_flow.e2e.json (T13),
    test_deploy.py (T14)
```

Task order is a dependency order: 1 → 2 → 3 → 4 → 5 → 6 → 7 → 8 → 9 → 10 → 11 → 12 → 13 → 14.

---

### Task 1: Configuration and dependency

**Files:**
- Modify: `switchboard/pyproject.toml:6-20`, `switchboard/src/switchboard/config.py` (whole file), `switchboard/config.example/switchboard.yaml`, `switchboard/config.example/accounts.yaml`, `switchboard/config.example/repos.yaml:3` (path only)
- Test: `switchboard/tests/test_config.py`

**Interfaces:**
- Consumes: M1 `AccountConfig`, `RepoConfig`, `Settings`, `Config`, `load_config(config_dir: Path) -> Config`.
- Produces:
  - `TELEGRAM_TOKEN_ENV = "SWITCHBOARD_TELEGRAM_TOKEN"`
  - `class SandboxConfig(BaseModel)`: `enabled: bool = True`, `network_allowed_domains: list[str]` (default `["pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "github.com"]`), `excluded_commands: list[str] = []`
  - New `Settings` fields: `bind_socket: Path | None = None`, `web_base_url: str = "http://localhost:8700"`, `telegram_chat_id: int | None = None`, `orchestrator_enabled: bool | None = None`, `orchestrator_model: str = "claude-opus-5-5"`, `orchestrator_account: str | None = None`, `worker_user: str | None = None`, `worker_cli: Path | None = None`, `sandbox: SandboxConfig`; properties `orchestrator_on -> bool`, `orchestrator_dir -> Path` (`worktree_root / "_orchestrator"`), `base_url -> str` (`web_base_url` without trailing `/`). Validation: `worker_user` requires `worker_cli`.
  - `Config.orchestrator_account_config() -> AccountConfig` (configured alias, else the first claude account; `KeyError` if none). Validation: `orchestrator_account` must name a claude account.
  - `pop_telegram_token(environ: MutableMapping[str, str]) -> str | None`

- [ ] **Step 1: Write down the failure modes**

Add this list as a comment block above the new tests in `test_config.py` (it is what the tests below pin):
1. `worker_user` set without `worker_cli` → agents would silently run as the daemon user: must be a validation error.
2. `orchestrator_account` naming a codex or unknown account → the orchestrator would start with a wrong `CLAUDE_CONFIG_DIR`: validation error.
3. Telegram configured but orchestrator setting omitted → orchestrator should be on; explicitly `false` → off.
4. `web_base_url` with a trailing slash → links like `https://box//q/…`.
5. The bot token left in `os.environ` → inherited by every agent subprocess.
6. The example config drifting from the settings model → deploy copy fails to load.

- [ ] **Step 2: Write the failing tests** — in `switchboard/tests/test_config.py`, merge these imports into the import block at the top of the file (it already imports `Path`, `pytest` and `load_config`) and append the tests

```python
from pydantic import ValidationError

from switchboard.config import (
    TELEGRAM_TOKEN_ENV,
    AccountConfig,
    Config,
    Settings,
    pop_telegram_token,
)


def settings(**kw) -> Settings:
    return Settings(
        db_path=Path("/s/sb.db"), worktree_root=Path("/w"), tailscale_login="me", **kw
    )


def test_m2_defaults() -> None:
    s = settings()
    assert s.telegram_chat_id is None and s.orchestrator_on is False
    assert s.bind_socket is None and s.worker_user is None and s.worker_cli is None
    assert s.sandbox.enabled is True
    assert "pypi.org" in s.sandbox.network_allowed_domains
    assert s.sandbox.excluded_commands == []
    assert s.orchestrator_model == "claude-opus-5-5"
    assert s.orchestrator_dir == Path("/w/_orchestrator")


def test_orchestrator_follows_telegram_unless_set() -> None:
    assert settings(telegram_chat_id=42).orchestrator_on is True
    assert (
        settings(telegram_chat_id=42, orchestrator_enabled=False).orchestrator_on
        is False
    )
    assert settings(orchestrator_enabled=True).orchestrator_on is True


def test_worker_user_needs_worker_cli() -> None:
    with pytest.raises(ValidationError, match="worker_cli is required"):
        settings(worker_user="sbworker")
    cli = Path("/usr/local/libexec/switchboard/worker-cli")
    assert settings(worker_user="sbworker", worker_cli=cli).worker_cli == cli


def test_orchestrator_account_must_be_a_claude_account() -> None:
    accounts = [
        AccountConfig(alias="claude-a", provider="claude", config_dir=Path("/a")),
        AccountConfig(alias="codex-a", provider="codex", config_dir=Path("/c")),
    ]
    with pytest.raises(ValidationError, match="not a claude account"):
        Config(
            settings=settings(orchestrator_account="codex-a"),
            accounts=accounts,
            repos=[],
        )
    cfg = Config(settings=settings(), accounts=accounts, repos=[])
    assert cfg.orchestrator_account_config().alias == "claude-a"
    with pytest.raises(KeyError):
        Config(
            settings=settings(), accounts=accounts[1:], repos=[]
        ).orchestrator_account_config()


def test_base_url_strips_trailing_slash() -> None:
    assert settings(web_base_url="https://box.ts.net/").base_url == "https://box.ts.net"


def test_pop_telegram_token_removes_it() -> None:
    env = {TELEGRAM_TOKEN_ENV: "123:abc", "HOME": "/h"}
    assert pop_telegram_token(env) == "123:abc"
    assert env == {"HOME": "/h"}
    assert pop_telegram_token({TELEGRAM_TOKEN_ENV: ""}) is None
    assert pop_telegram_token({}) is None


def test_example_config_loads() -> None:
    cfg = load_config(Path(__file__).parent.parent / "config.example")
    assert cfg.settings.worktree_root == Path("/srv/switchboard/worktrees")
    assert cfg.settings.bind_socket == Path("/run/switchboard/switchboard.sock")
    assert cfg.settings.worker_user == "sbworker"
    assert cfg.orchestrator_account_config().alias == "claude-a"
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd switchboard && uv run pytest tests/test_config.py -v`
Expected: FAIL with `ImportError: cannot import name 'TELEGRAM_TOKEN_ENV' from 'switchboard.config'`

- [ ] **Step 4: Make httpx a runtime dependency** — in `switchboard/pyproject.toml` replace the dependency lists with

```toml
dependencies = [
  "claude-agent-sdk==0.2.162",
  "fastapi==0.133.1",
  "httpx==0.28.1",
  "jinja2==3.1.6",
  "pydantic==2.13.4",
  "python-multipart==0.0.32",
  "PyYAML==6.0.3",
  "uvicorn==0.41.0",
]
```

and

```toml
[dependency-groups]
dev = ["pytest==9.1.1", "pytest-asyncio==1.3.0", "ruff==0.15.10"]
```

Run: `uv lock && uv sync`
Expected: `uv.lock` updated; `httpx` still installed.

- [ ] **Step 5: Implement `src/switchboard/config.py`** (whole file)

```python
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, Field, model_validator

TELEGRAM_TOKEN_ENV = "SWITCHBOARD_TELEGRAM_TOKEN"

DEFAULT_SANDBOX_DOMAINS = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "github.com",
)


class AccountConfig(BaseModel):
    alias: str
    provider: Literal["claude", "codex"]
    config_dir: Path
    max_runs: int = 1


class RepoConfig(BaseModel):
    alias: str
    path: Path
    default_branch: str = "main"
    linear_team: str | None = None
    auto_allow_commands: list[str] = Field(default_factory=list)


class SandboxConfig(BaseModel):
    """Claude Code bash sandbox for agent sessions (workers and orchestrator)."""

    enabled: bool = True
    network_allowed_domains: list[str] = Field(
        default_factory=lambda: list(DEFAULT_SANDBOX_DOMAINS)
    )
    # Commands that run outside the sandbox (still behind can_use_tool).
    excluded_commands: list[str] = Field(default_factory=list)


class Settings(BaseModel):
    db_path: Path
    worktree_root: Path
    tailscale_login: str
    max_concurrent_runs: int = 2
    stall_minutes: int = 20
    claude_model: str = "claude-opus-5-5"
    bind_host: str = "127.0.0.1"
    bind_port: int = 8700
    bind_socket: Path | None = None
    web_base_url: str = "http://localhost:8700"
    telegram_chat_id: int | None = None
    orchestrator_enabled: bool | None = None
    orchestrator_model: str = "claude-opus-5-5"
    orchestrator_account: str | None = None
    worker_user: str | None = None
    worker_cli: Path | None = None
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @model_validator(mode="after")
    def _worker_cli_with_worker_user(self) -> Self:
        if self.worker_user and self.worker_cli is None:
            raise ValueError("worker_cli is required when worker_user is set")
        return self

    @property
    def orchestrator_on(self) -> bool:
        """An explicit setting wins; by default the orchestrator runs with Telegram."""
        if self.orchestrator_enabled is None:
            return self.telegram_chat_id is not None
        return self.orchestrator_enabled

    @property
    def orchestrator_dir(self) -> Path:
        """The orchestrator session's cwd: empty, and reachable by worker_user."""
        return self.worktree_root / "_orchestrator"

    @property
    def base_url(self) -> str:
        return self.web_base_url.rstrip("/")


class Config(BaseModel):
    settings: Settings
    accounts: list[AccountConfig]
    repos: list[RepoConfig]

    @model_validator(mode="after")
    def _orchestrator_account_is_claude(self) -> Self:
        alias = self.settings.orchestrator_account
        if alias is not None and not any(
            a.alias == alias and a.provider == "claude" for a in self.accounts
        ):
            raise ValueError(f"orchestrator_account {alias!r} is not a claude account")
        return self

    def repo(self, alias: str) -> RepoConfig:
        for repo in self.repos:
            if repo.alias == alias:
                return repo
        raise KeyError(alias)

    def orchestrator_account_config(self) -> AccountConfig:
        """The configured orchestrator account, else the first claude account."""
        alias = self.settings.orchestrator_account
        for account in self.accounts:
            if account.provider == "claude" and alias in (None, account.alias):
                return account
        raise KeyError("no claude account configured for the orchestrator")


def pop_telegram_token(environ: MutableMapping[str, str]) -> str | None:
    """Take the bot token out of the environment so no child process inherits it."""
    return environ.pop(TELEGRAM_TOKEN_ENV, None) or None


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


def load_config(config_dir: Path) -> Config:
    return Config(
        settings=Settings(**_read(config_dir / "switchboard.yaml")),
        accounts=_read(config_dir / "accounts.yaml").get("accounts", []),
        repos=_read(config_dir / "repos.yaml").get("repos", []),
    )
```

- [ ] **Step 6: Update the example config**

`config.example/switchboard.yaml` (whole file):

```yaml
db_path: /var/lib/switchboard/switchboard.db
# Worktrees must be reachable by worker_user, so they live outside the 0700
# state directory (see deploy/README.md).
worktree_root: /srv/switchboard/worktrees
tailscale_login: you@example.com
max_concurrent_runs: 2
stall_minutes: 20
claude_model: claude-opus-5-5
# On the host the API listens on this owner-only Unix socket. Remove it to
# listen on bind_host:bind_port instead (local runs, or the deploy fallback).
bind_socket: /run/switchboard/switchboard.sock
bind_host: 127.0.0.1
bind_port: 8700
# Absolute URL of the web pages; Telegram messages link to it.
web_base_url: https://box.your-tailnet.ts.net
# Your private chat id with the bot. The bot token comes only from the
# SWITCHBOARD_TELEGRAM_TOKEN environment variable, never from this file.
telegram_chat_id: 123456789
orchestrator_model: claude-opus-5-5
orchestrator_account: claude-a
# Worker isolation (Linux host): agent CLIs run as worker_user through
# worker_cli. Leave both unset on a laptop.
worker_user: sbworker
worker_cli: /usr/local/libexec/switchboard/worker-cli
sandbox:
  enabled: true
  network_allowed_domains:
    - pypi.org
    - files.pythonhosted.org
    - registry.npmjs.org
    - github.com
  excluded_commands: []
```

`config.example/accounts.yaml`: change `config_dir` to `/srv/switchboard/accounts/claude-a`.
`config.example/repos.yaml`: change `path` to `/srv/switchboard/repos/app` (the comment is rewritten in Task 14).

- [ ] **Step 7: Run the tests to verify they pass**

Run: `uv run pytest tests/test_config.py -v && uv run pytest -q && uv run ruff check .`
Expected: all `test_config.py` tests PASS; full suite `167 passed, 1 deselected`; ruff clean.

- [ ] **Step 8: Commit**

```bash
git add switchboard/pyproject.toml switchboard/uv.lock switchboard/src/switchboard/config.py switchboard/config.example switchboard/tests/test_config.py
git commit -m "feat(switchboard): M2 settings for Telegram, orchestrator and worker isolation

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Core messages, bookkeeping and generic events

**Files:**
- Modify: `switchboard/src/switchboard/core/store.py:41` (append to `SCHEMA`), `switchboard/src/switchboard/core/models.py` (append), `switchboard/src/switchboard/core/service.py` (append methods, extend imports)
- Test: `switchboard/tests/test_service_messages.py`

**Interfaces:**
- Consumes: `Core.tx()`, `Core._event(subject_type, subject_id, event_kind, **data)`, `new_id(prefix)`, `NotFound`.
- Produces:
  - `MESSAGE_DIRECTIONS = ("user_to_orch", "orch_to_user", "core_to_user")` in `core/models.py`
  - `@dataclass(frozen=True) class Message: id: str; direction: str; channel: str; text: str; question_id: str | None; external_id: str | None; created_at: str` with `from_row`
  - `Core.record_event(subject_type: str, subject_id: str, event_kind: str, **data: Any) -> None`
  - `Core.record_message(direction: str, channel: str, text: str, *, question_id: str | None = None) -> Message` (`ValueError` for an unknown direction)
  - `Core.get_message(message_id: str) -> Message` (`NotFound`)
  - `Core.set_message_external_id(message_id: str, external_id: str) -> None` (`NotFound`)
  - `Core.message_by_external_id(channel: str, external_id: str) -> Message | None`
  - `Core.question_message(question_id: str, channel: str) -> Message | None`
  - `Core.recent_messages(limit: int = 50) -> list[Message]` (newest first)
  - `Core.get_kv(key: str) -> str | None`, `Core.set_kv(key: str, value: str | None) -> None` (`None` deletes)

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. A reply to a Telegram message cannot be traced back to its question → the reply is misrouted to the orchestrator.
2. The same Telegram message id in another channel matches → wrong question.
3. A typo in a direction (`"orch_to_usr"`) is stored silently → the chat history is wrong.
4. Two messages in the same second come back in insertion-random order.
5. An M1 database (no `kv` table) fails on first `set_kv` after the upgrade.
6. `set_kv` with a stale value keeps the old one (no upsert).

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_service_messages.py`

```python
"""Messages, kv bookkeeping and generic events.

Failure modes pinned here:
1. a Telegram reply cannot be traced back to its question;
2. the same external id in another channel matches;
3. an unknown direction is stored silently;
4. same-second messages come back in random order;
5. an M1 database lacks the kv table;
6. set_kv does not overwrite.
"""

import sqlite3

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def test_record_and_find_messages(core: Core) -> None:
    m = core.record_message("core_to_user", "telegram", "Colour?", question_id="q_1")
    assert m.external_id is None and m.question_id == "q_1"
    core.set_message_external_id(m.id, "101")
    assert core.message_by_external_id("telegram", "101") == core.get_message(m.id)
    assert core.message_by_external_id("web", "101") is None
    assert core.question_message("q_1", "telegram").id == m.id
    assert core.question_message("q_1", "web") is None


def test_unknown_direction_is_rejected(core: Core) -> None:
    with pytest.raises(ValueError, match="direction"):
        core.record_message("orch_to_usr", "telegram", "x")
    assert core.recent_messages() == []


def test_external_id_for_missing_message(core: Core) -> None:
    with pytest.raises(NotFound):
        core.set_message_external_id("m_nope", "1")
    with pytest.raises(NotFound):
        core.get_message("m_nope")


def test_recent_messages_newest_first(core: Core) -> None:
    a = core.record_message("user_to_orch", "telegram", "a")
    b = core.record_message("orch_to_user", "telegram", "b")
    assert [m.id for m in core.recent_messages()] == [b.id, a.id]
    assert [m.id for m in core.recent_messages(limit=1)] == [b.id]


def test_kv_upsert_delete_and_reconnect(tmp_path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    assert core.get_kv("k") is None
    core.set_kv("k", "1")
    core.set_kv("k", "2")
    core.conn.close()
    core = Core(connect(tmp_path / "db.sqlite"))
    assert core.get_kv("k") == "2"
    core.set_kv("k", None)
    assert core.get_kv("k") is None
    core.set_kv("missing", None)  # deleting nothing is fine


def test_record_event(core: Core) -> None:
    core.record_event(
        "orchestrator", "orchestrator", "orchestrator.session_reset", reason="x"
    )
    [event] = core.events_for("orchestrator", "orchestrator")
    assert event["kind"] == "orchestrator.session_reset" and event["reason"] == "x"


def test_m1_database_gains_kv(tmp_path) -> None:
    path = tmp_path / "m1.sqlite"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, direction TEXT NOT NULL,"
        " channel TEXT NOT NULL, text TEXT NOT NULL, question_id TEXT,"
        " external_id TEXT, created_at TEXT NOT NULL)"
    )
    old.commit()
    old.close()
    core = Core(connect(path))
    core.set_kv("telegram.offset", "9")
    assert core.get_kv("telegram.offset") == "9"
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_service_messages.py -v`
Expected: FAIL with `AttributeError: 'Core' object has no attribute 'record_message'`

- [ ] **Step 4: Extend the schema** — in `core/store.py` append to the end of `SCHEMA` (before the closing `"""`):

```sql
CREATE INDEX IF NOT EXISTS messages_external ON messages(channel, external_id);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);
```

- [ ] **Step 5: Add the model** — append to `core/models.py`:

```python
MESSAGE_DIRECTIONS = ("user_to_orch", "orch_to_user", "core_to_user")


@dataclass(frozen=True)
class Message:
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    external_id: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))
```

- [ ] **Step 6: Add the service methods** — in `core/service.py` change the models import to

```python
from switchboard.core.models import MESSAGE_DIRECTIONS, Message, Question, Run, Task
```

and append to `class Core`:

```python
    # --- generic events --------------------------------------------------

    def record_event(
        self, subject_type: str, subject_id: str, event_kind: str, **data: Any
    ) -> None:
        with self.tx():
            self._event(subject_type, subject_id, event_kind, **data)

    # --- messages --------------------------------------------------------

    def record_message(
        self,
        direction: str,
        channel: str,
        text: str,
        *,
        question_id: str | None = None,
    ) -> Message:
        if direction not in MESSAGE_DIRECTIONS:
            raise ValueError(f"unknown message direction {direction!r}")
        message_id = new_id("m")
        with self.tx():
            self.conn.execute(
                "INSERT INTO messages (id, direction, channel, text, question_id,"
                " created_at) VALUES (?,?,?,?,?,?)",
                (message_id, direction, channel, text, question_id, self.now()),
            )
        return self.get_message(message_id)

    def get_message(self, message_id: str) -> Message:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise NotFound(message_id)
        return Message.from_row(row)

    def set_message_external_id(self, message_id: str, external_id: str) -> None:
        with self.tx():
            cur = self.conn.execute(
                "UPDATE messages SET external_id = ? WHERE id = ?",
                (external_id, message_id),
            )
            if cur.rowcount != 1:
                raise NotFound(message_id)

    def message_by_external_id(
        self, channel: str, external_id: str
    ) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE channel = ? AND external_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (channel, external_id),
        ).fetchone()
        return Message.from_row(row) if row else None

    def question_message(self, question_id: str, channel: str) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE question_id = ? AND channel = ?"
            " ORDER BY rowid DESC LIMIT 1",
            (question_id, channel),
        ).fetchone()
        return Message.from_row(row) if row else None

    def recent_messages(self, limit: int = 50) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        )
        return [Message.from_row(r) for r in rows]

    # --- process bookkeeping (not domain state: no events) ---------------

    def get_kv(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str | None) -> None:
        with self.tx():
            if value is None:
                self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
            else:
                self.conn.execute(
                    "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                    " updated_at = excluded.updated_at",
                    (key, value, self.now()),
                )
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `uv run pytest tests/test_service_messages.py -v && uv run pytest -q && uv run ruff check .`
Expected: 7 PASS; full suite `174 passed, 1 deselected`; ruff clean.

- [ ] **Step 8: Commit**

```bash
git add switchboard/src/switchboard/core switchboard/tests/test_service_messages.py
git commit -m "feat(switchboard): messages, kv bookkeeping and generic events in core

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 3: Telegram Bot API client

**Files:**
- Create: `switchboard/src/switchboard/channels/__init__.py` (empty), `switchboard/src/switchboard/channels/telegram_api.py`
- Test: `switchboard/tests/test_telegram_api.py`

**Interfaces:**
- Consumes: `httpx` 0.28.1 (`AsyncClient`, `MockTransport`, `Timeout`, `TransportError`).
- Produces:
  - `POLL_TIMEOUT = 30`; `Buttons = list[list[dict[str, str]]]`
  - `class TelegramError(Exception)` with attributes `method: str`, `status: int`, `description: str`, `retry_after: int | None` and property `retryable -> bool` (429 or ≥ 500)
  - `class TelegramApi(token: str, *, transport: httpx.AsyncBaseTransport | None = None, base_url: str = "https://api.telegram.org")` with
    - `async get_updates(offset: int | None, timeout: int = POLL_TIMEOUT) -> list[dict[str, Any]]`
    - `async send_message(chat_id: int, text: str, *, buttons: Buttons | None = None, reply_to: int | None = None) -> dict[str, Any]` (returns the Bot API `Message`, with `message_id`)
    - `async edit_message_text(chat_id: int, message_id: int, text: str) -> None` (no `reply_markup`, so the inline keyboard is removed)
    - `async answer_callback_query(callback_query_id: str, text: str = "") -> None`
    - `async close() -> None`
  - Network failures surface as `httpx.TransportError`; Bot API errors as `TelegramError`.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. The default httpx timeout (5 s) is shorter than the 30 s long poll → every idle poll ends in `ReadTimeout`.
2. `parse_mode` set → agent text containing `<`, `*` or `_` is rejected with "can't parse entities".
3. A 429 without its `retry_after` → the sender retries too early and stays rate-limited.
4. A 502 HTML page from a proxy → `response.json()` raises an unhandled `JSONDecodeError`.
5. The bot token (part of every URL) ends up in logs through httpx's INFO request log or an exception message.

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_telegram_api.py`

```python
"""TelegramApi against httpx.MockTransport.

Failure modes pinned here:
1. the read timeout is shorter than the long poll;
2. parse_mode breaks on agent text;
3. retry_after is lost on 429;
4. a non-JSON error page crashes the caller;
5. the bot token leaks into logs or exception text.
"""

import json
import logging

import httpx
import pytest

from switchboard.channels.telegram_api import POLL_TIMEOUT, TelegramApi, TelegramError

TOKEN = "123456:SECRET-token"


def api_with(handler) -> TelegramApi:
    return TelegramApi(TOKEN, transport=httpx.MockTransport(handler))


def ok(result) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


async def test_send_message_payload_is_plain_text() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok({"message_id": 7})

    api = api_with(handler)
    text = "<b>not html</b> *not markdown* _x_ 😀"
    buttons = [[{"text": "Allow", "callback_data": "a:q_1:y"}]]
    assert await api.send_message(42, text, buttons=buttons, reply_to=5) == {
        "message_id": 7
    }
    request = seen[0]
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == 42 and body["text"] == text
    assert "parse_mode" not in body
    assert body["reply_markup"] == {"inline_keyboard": buttons}
    assert body["reply_parameters"] == {
        "message_id": 5,
        "allow_sending_without_reply": True,
    }
    await api.send_message(42, "no extras")
    body = json.loads(seen[1].content)
    assert "reply_markup" not in body and "reply_parameters" not in body
    await api.close()


async def test_get_updates_long_poll() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok([{"update_id": 1}])

    api = api_with(handler)
    assert await api.get_updates(offset=10) == [{"update_id": 1}]
    assert json.loads(seen[0].content) == {
        "offset": 10,
        "timeout": POLL_TIMEOUT,
        "allowed_updates": ["message", "callback_query"],
    }
    assert seen[0].extensions["timeout"]["read"] > POLL_TIMEOUT
    await api.get_updates(offset=None)
    assert "offset" not in json.loads(seen[1].content)
    await api.close()


async def test_rate_limit_carries_retry_after() -> None:
    api = api_with(
        lambda r: httpx.Response(
            429,
            json={
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 3",
                "parameters": {"retry_after": 3},
            },
        )
    )
    with pytest.raises(TelegramError) as info:
        await api.send_message(42, "x")
    assert info.value.status == 429 and info.value.retry_after == 3
    assert info.value.retryable
    await api.close()


async def test_bad_request_is_final_and_hides_the_token() -> None:
    api = api_with(
        lambda r: httpx.Response(
            400,
            json={"ok": False, "error_code": 400, "description": "chat not found"},
        )
    )
    with pytest.raises(TelegramError) as info:
        await api.edit_message_text(42, 1, "x")
    assert not info.value.retryable and "chat not found" in str(info.value)
    assert TOKEN not in str(info.value)
    await api.close()


async def test_non_json_gateway_error_is_retryable() -> None:
    api = api_with(lambda r: httpx.Response(502, text="<html>Bad Gateway</html>"))
    with pytest.raises(TelegramError) as info:
        await api.answer_callback_query("cb1", "done")
    assert info.value.status == 502 and info.value.retryable
    await api.close()


async def test_token_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = api_with(lambda r: ok({"message_id": 1}))
    await api.send_message(42, "hello")
    await api.answer_callback_query("cb1", "done")
    await api.close()
    assert TOKEN not in caplog.text
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_telegram_api.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.channels'`

- [ ] **Step 4: Implement** `src/switchboard/channels/__init__.py` (empty) and `src/switchboard/channels/telegram_api.py`

```python
"""Thin async client for the Telegram Bot API: long polling, plain-text sends."""

import logging
from typing import Any

import httpx

# httpx logs every request URL at INFO, and Bot API URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

POLL_TIMEOUT = 30
Buttons = list[list[dict[str, str]]]


class TelegramError(Exception):
    def __init__(
        self,
        method: str,
        status: int,
        description: str,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"{method}: {status} {description}")
        self.method = method
        self.status = status
        self.description = description
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status == 429 or self.status >= 500


class TelegramApi:
    def __init__(
        self,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = "https://api.telegram.org",
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=f"{base_url}/bot{token}/",
            transport=transport,
            # The read timeout must outlast the long poll, or every idle poll
            # ends in ReadTimeout.
            timeout=httpx.Timeout(10.0, read=POLL_TIMEOUT + 15),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, payload: dict[str, Any]) -> Any:
        response = await self._client.post(method, json=payload)
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(
                method, response.status_code, "non-JSON response"
            ) from None
        if not isinstance(data, dict) or not data.get("ok"):
            data = data if isinstance(data, dict) else {}
            params = data.get("parameters") or {}
            raise TelegramError(
                method,
                int(data.get("error_code") or response.status_code),
                str(data.get("description", "")),
                params.get("retry_after"),
            )
        return data["result"]

    async def get_updates(
        self, offset: int | None, timeout: int = POLL_TIMEOUT
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return await self.call("getUpdates", payload)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: Buttons | None = None,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        # Plain text on purpose: agent output breaks any parse_mode.
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        return await self.call("sendMessage", payload)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str) -> None:
        # Omitting reply_markup removes the inline keyboard.
        await self.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        )

    async def answer_callback_query(
        self, callback_query_id: str, text: str = ""
    ) -> None:
        await self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_telegram_api.py -v && uv run ruff check .`
Expected: 6 PASS; full suite `180 passed, 1 deselected`; ruff clean.

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/channels switchboard/tests/test_telegram_api.py
git commit -m "feat(switchboard): Telegram Bot API client with injectable transport

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: Question rendering, button mapping and status snapshot

**Files:**
- Create: `switchboard/src/switchboard/channels/render.py`, `switchboard/src/switchboard/core/snapshot.py`
- Test: `switchboard/tests/test_render.py`

**Interfaces:**
- Consumes: `Question`, `Run`, `Task` (`core/models.py`); `Core.list_tasks`, `Core.list_runs`, `Core.pending_questions`; the M1 answer shapes that `RunManager.validate_answer` accepts: permission/approval `{"allow": bool, "message": str}`, failure `{"action": <one of body["actions"]>}`, decision `{"answers": {question_text: label}}`.
- Produces in `channels/render.py`:
  - `MAX_UNITS = 3500`; `@dataclass(frozen=True) class Rendered: text: str; buttons: Buttons | None`
  - `utf16_len(text: str) -> int`; `truncate(text: str, link: str, limit: int = MAX_UNITS) -> str`
  - `question_link(base_url: str, question_id: str) -> str` (`<base>/q/<id>`)
  - `callback_data(question_id: str, token: str) -> str` (`"a:<question_id>:<token>"`, `ValueError` over 64 bytes); `parse_callback(data: str) -> tuple[str, str]` (`ValueError`)
  - `render_question(q: Question, run: Run, task: Task, base_url: str) -> Rendered`
  - `callback_to_answer(q: Question, token: str) -> tuple[dict[str, Any], str]` (answer, label shown to the user; `ValueError`)
  - `text_reply_to_answer(q: Question, text: str) -> dict[str, Any] | None`
  - `answered_text(original: str, choice: str) -> str`
- Produces in `core/snapshot.py`:
  - `status_snapshot(core: Core, *, max_runs: int = 20) -> dict[str, Any]` with keys `queue`, `drafts` (lists of `{"task_id", "title", "repo"}`), `runs` (list of `{"run_id", "task_id", "title", "status", "runtime"}`, runs not `done`/`stopped`, newest first), `pending_questions` (list of `{"question_id", "run_id", "kind"}`)
  - `format_status(snapshot: dict[str, Any]) -> str`

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. Truncation by code points lets emoji-heavy text exceed Telegram's UTF-16 limit, or cuts a surrogate pair in half.
2. A huge permission input (a `Write` with a whole file) pushes the link and buttons out.
3. `callback_data` over 64 bytes → Telegram rejects the whole message.
4. A forged or stale button token (out of range, wrong kind) maps to a real action — worst case "stop".
5. A multi-select or multi-question decision gets single-choice buttons that record a partial answer.
6. A failure question with no actions renders an empty keyboard row (Bot API 400).

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_render.py`

```python
"""Rendering and answer mapping for Telegram.

Failure modes pinned here:
1. UTF-16 overflow or a split surrogate pair;
2. a huge input pushes out the link and buttons;
3. callback_data over 64 bytes;
4. a forged or stale token maps to a real action;
5. multi-select / multi-question decisions get single-choice buttons;
6. an empty keyboard row.
"""

import pytest

from switchboard.channels.render import (
    MAX_UNITS,
    answered_text,
    callback_data,
    callback_to_answer,
    parse_callback,
    render_question,
    text_reply_to_answer,
    truncate,
    utf16_len,
)
from switchboard.core.models import Question, Run, Task
from switchboard.core.service import Core
from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.core.store import connect

QID = "q_0123456789ab"
BASE = "https://box.ts.net"
RUN = Run(
    id="r_0123456789ab", task_id="t_0123456789ab", runtime="claude", role="build",
    account="claude-a", worktree="/w", branch="sb/t", session_id="s",
    status="waiting", last_activity_at="x", created_at="x",
)  # fmt: skip
TASK = Task(
    id="t_0123456789ab", title="Fix readme", body="", repo="app", linear_id=None,
    parent_id=None, status="active", queue_pos=None, phase="brainstorm",
    default_runtime="claude", worktree="/w", branch="sb/t", created_at="x",
)  # fmt: skip


def question(kind: str, body: dict) -> Question:
    return Question(
        id=QID, run_id=RUN.id, kind=kind, body=body, status="pending", answer=None,
        answered_by=None, answered_via=None, answered_at=None, created_at="x",
    )  # fmt: skip


def labels(rendered) -> list[list[str]]:
    return [[b["text"] for b in row] for row in rendered.buttons]


def test_permission_has_context_buttons_and_link() -> None:
    q = question(
        "permission",
        {"tool": "Bash", "input": {"command": "rm -rf build"}, "title": "Run rm"},
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.text.startswith("❓ Fix readme · run r_0123456789ab · claude")
    assert "Permission: Run rm" in r.text and '"command": "rm -rf build"' in r.text
    assert r.text.endswith(f"Details: {BASE}/q/{QID}")
    assert labels(r) == [["Allow", "Deny"]]
    assert r.buttons[0][0]["callback_data"] == f"a:{QID}:y"
    assert callback_to_answer(q, "y") == ({"allow": True, "message": ""}, "Allow")
    assert callback_to_answer(q, "n") == (
        {"allow": False, "message": "Denied by the operator."},
        "Deny",
    )
    with pytest.raises(ValueError):
        callback_to_answer(q, "0")


def test_failure_buttons_follow_actions() -> None:
    q = question(
        "failure",
        {
            "error_kind": "stalled",
            "detail": "no activity",
            "actions": ["retry", "requeue", "stop"],
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert "Run failed (stalled): no activity" in r.text
    assert labels(r) == [["Retry", "Requeue", "Stop"]]
    assert callback_to_answer(q, "2") == ({"action": "stop"}, "stop")
    for bad in ("3", "-1", "x", ""):
        with pytest.raises(ValueError):
            callback_to_answer(q, bad)
    empty = question("failure", {"error_kind": "crash", "detail": "", "actions": []})
    assert render_question(empty, RUN, TASK, BASE).buttons is None


def test_single_choice_decision() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {
                    "question": "Colour?",
                    "options": [
                        {"label": "red", "description": "warm"},
                        {"label": "blue"},
                    ],
                    "multiSelect": False,
                }
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert "Colour?\n• red — warm\n• blue" in r.text
    assert "reply to this message" in r.text
    assert labels(r) == [["red"], ["blue"]]
    assert callback_to_answer(q, "1") == ({"answers": {"Colour?": "blue"}}, "blue")
    assert text_reply_to_answer(q, " green ") == {"answers": {"Colour?": "green"}}
    assert text_reply_to_answer(q, "   ") is None


def test_multiselect_decision_has_no_buttons() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {"question": "Which?", "options": [{"label": "a"}], "multiSelect": True}
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.buttons is None and "Reply to this message" in r.text
    assert text_reply_to_answer(q, "a and b") == {"answers": {"Which?": "a and b"}}
    with pytest.raises(ValueError):
        callback_to_answer(q, "0")


def test_several_questions_go_to_the_web() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {"question": "A?", "options": [{"label": "x"}]},
                {"question": "B?", "options": [{"label": "y"}]},
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.buttons is None and "answer on the web page" in r.text
    assert f"{BASE}/q/{QID}" in r.text
    assert text_reply_to_answer(q, "x") is None
    assert text_reply_to_answer(question("permission", {}), "yes") is None


def test_callback_data_fits_and_round_trips() -> None:
    data = callback_data(QID, "12")
    assert len(data.encode()) <= 64 and parse_callback(data) == (QID, "12")
    for bad in ("", "a:q", "b:q:1", "a:q:1:2"):
        with pytest.raises(ValueError):
            parse_callback(bad)
    with pytest.raises(ValueError):
        callback_data("q_" + "x" * 70, "0")


def test_truncate_counts_utf16_units() -> None:
    link = f"{BASE}/q/{QID}"
    assert truncate("short", link) == "short"
    out = truncate("😀" * 3000, link)  # 6000 UTF-16 units, 3000 code points
    assert utf16_len(out) <= MAX_UNITS and out.endswith(link)
    assert set(out.split("\n")[0]) == {"😀"}  # no half surrogate pair


def test_huge_permission_input_is_truncated() -> None:
    q = question(
        "permission",
        {"tool": "Write", "input": {"content": "x" * 10000}, "title": None},
    )
    r = render_question(q, RUN, TASK, BASE)
    assert utf16_len(r.text) <= MAX_UNITS
    assert r.text.endswith(f"{BASE}/q/{QID}")
    assert "Write needs your approval" in r.text
    assert labels(r) == [["Allow", "Deny"]]


def test_answered_text_marks_the_choice() -> None:
    assert answered_text("Colour?", "red") == "Colour?\n\n✓ red"
    marked = answered_text("Q", "x" * 500)
    assert marked.endswith("…") and len(marked) < 220


def test_status_snapshot_and_format(tmp_path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    assert (
        format_status(status_snapshot(core))
        == "Nothing running, queue empty, no pending questions."
    )
    task = core.create_task("Fix readme", "app")
    queued = core.create_task("Next", "app", queued=True)
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    core.raise_question(run.id, "decision", {"questions": []})
    snap = status_snapshot(core)
    assert snap["queue"] == [{"task_id": queued.id, "title": "Next", "repo": "app"}]
    assert snap["drafts"] == []
    assert snap["runs"] == [
        {
            "run_id": run.id,
            "task_id": task.id,
            "title": "Fix readme",
            "status": "waiting",
            "runtime": "claude",
        }
    ]
    assert [q["kind"] for q in snap["pending_questions"]] == ["decision"]
    text = format_status(snap)
    assert f"• {run.id} waiting — Fix readme (claude)" in text
    assert f"Queue: {queued.id} Next" in text
    assert "Pending questions: 1 (/inbox)" in text
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_render.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.channels.render'`

- [ ] **Step 4: Implement `src/switchboard/core/snapshot.py`**

```python
"""Read-only status snapshot shared by /status and the orchestrator."""

from typing import Any

from switchboard.core.service import Core

OPEN_RUN_STATUSES = ("starting", "running", "waiting", "idle", "failed")


def _task_row(task: Any) -> dict[str, str]:
    return {"task_id": task.id, "title": task.title, "repo": task.repo}


def status_snapshot(core: Core, *, max_runs: int = 20) -> dict[str, Any]:
    titles = {t.id: t.title for t in core.list_tasks()}
    runs = core.list_runs(statuses=OPEN_RUN_STATUSES)[:max_runs]
    return {
        "queue": [_task_row(t) for t in core.list_tasks(("queued",))],
        "drafts": [_task_row(t) for t in core.list_tasks(("draft",))][:20],
        "runs": [
            {
                "run_id": r.id,
                "task_id": r.task_id,
                "title": titles.get(r.task_id, ""),
                "status": r.status,
                "runtime": r.runtime,
            }
            for r in runs
        ],
        "pending_questions": [
            {"question_id": q.id, "run_id": q.run_id, "kind": q.kind}
            for q in core.pending_questions()
        ],
    }


def format_status(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    if snapshot["runs"]:
        lines.append("Runs:")
        lines += [
            f"• {r['run_id']} {r['status']} — {r['title']} ({r['runtime']})"
            for r in snapshot["runs"]
        ]
    if snapshot["queue"]:
        lines.append(
            "Queue: "
            + "; ".join(f"{t['task_id']} {t['title']}" for t in snapshot["queue"])
        )
    if snapshot["drafts"]:
        lines.append(f"Drafts: {len(snapshot['drafts'])}")
    if pending := len(snapshot["pending_questions"]):
        lines.append(f"Pending questions: {pending} (/inbox)")
    return "\n".join(lines) or "Nothing running, queue empty, no pending questions."
```

- [ ] **Step 5: Implement `src/switchboard/channels/render.py`**

```python
"""Plain-text rendering of questions for Telegram, and button/reply mapping."""

import json
from dataclasses import dataclass
from typing import Any

from switchboard.core.models import Question, Run, Task

MAX_UNITS = 3500  # Telegram allows 4096 UTF-16 code units per message
Buttons = list[list[dict[str, str]]]


@dataclass(frozen=True)
class Rendered:
    text: str
    buttons: Buttons | None


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate(text: str, link: str, limit: int = MAX_UNITS) -> str:
    """Cut text to `limit` UTF-16 units (Telegram's measure), ending with `link`."""
    if utf16_len(text) <= limit:
        return text
    suffix = f"\n… (truncated) {link}".rstrip()
    budget = limit - utf16_len(suffix)
    cut = used = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            break
        used += width
        cut += 1
    return text[:cut] + suffix


def question_link(base_url: str, question_id: str) -> str:
    return f"{base_url.rstrip('/')}/q/{question_id}"


def callback_data(question_id: str, token: str) -> str:
    data = f"a:{question_id}:{token}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return data


def parse_callback(data: str) -> tuple[str, str]:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "a" or not parts[1]:
        raise ValueError(f"unknown callback data {data!r}")
    return parts[1], parts[2]


def _items(q: Question) -> list[dict[str, Any]]:
    items = q.body.get("questions", [])
    return items if isinstance(items, list) else []


def _single_question(q: Question) -> dict[str, Any] | None:
    items = _items(q)
    return items[0] if q.kind == "decision" and len(items) == 1 else None


def _choice_question(q: Question) -> dict[str, Any] | None:
    """The one single-select question with options that buttons can answer."""
    item = _single_question(q)
    if item is not None and not item.get("multiSelect") and item.get("options"):
        return item
    return None


def _button(label: str, question_id: str, token: str) -> dict[str, str]:
    return {"text": label, "callback_data": callback_data(question_id, token)}


def render_question(q: Question, run: Run, task: Task, base_url: str) -> Rendered:
    link = question_link(base_url, q.id)
    head = f"❓ {task.title} · run {run.id} · {run.runtime}"
    buttons: Buttons | None = None
    hint = ""
    if q.kind in ("permission", "approval"):
        title = q.body.get("title") or (
            f"{q.body.get('tool', 'A tool')} needs your approval"
        )
        detail = json.dumps(q.body.get("input", {}), indent=1, ensure_ascii=False)
        body = f"{q.kind.capitalize()}: {title}\n{detail}"
        buttons = [[_button("Allow", q.id, "y"), _button("Deny", q.id, "n")]]
    elif q.kind == "failure":
        body = (
            f"Run failed ({q.body.get('error_kind', 'error')}): "
            f"{q.body.get('detail', '')}"
        )
        actions = q.body.get("actions", [])
        if actions:
            buttons = [
                [
                    _button(str(a).capitalize(), q.id, str(i))
                    for i, a in enumerate(actions)
                ]
            ]
    elif q.kind == "decision":
        lines: list[str] = []
        for item in _items(q):
            lines.append(str(item.get("question", "")))
            for option in item.get("options", []):
                desc = option.get("description")
                suffix = f" — {desc}" if desc else ""
                lines.append(f"• {option.get('label')}{suffix}")
        body = "\n".join(lines)
        if (choice := _choice_question(q)) is not None:
            buttons = [
                [_button(str(o.get("label")), q.id, str(i))]
                for i, o in enumerate(choice["options"])
            ]
            hint = (
                "Tap an option, or reply to this message to answer in your own words."
            )
        elif _single_question(q) is not None:
            hint = "Reply to this message with your answer."
        else:
            hint = "Several questions: answer on the web page."
    else:
        body = json.dumps(q.body, ensure_ascii=False)
        hint = "Answer on the web page."
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons)


def _index(token: str, size: int) -> int:
    if not token.isdigit() or int(token) >= size:
        raise ValueError(f"bad button token {token!r}")
    return int(token)


def callback_to_answer(q: Question, token: str) -> tuple[dict[str, Any], str]:
    """Map a button token to (answer for RunManager.answer, label to show)."""
    if q.kind in ("permission", "approval"):
        if token not in ("y", "n"):
            raise ValueError(f"bad button token {token!r}")
        if token == "y":
            return {"allow": True, "message": ""}, "Allow"
        return {"allow": False, "message": "Denied by the operator."}, "Deny"
    if q.kind == "failure":
        actions = q.body.get("actions", [])
        action = actions[_index(token, len(actions))]
        return {"action": action}, str(action)
    if q.kind == "decision" and (choice := _choice_question(q)) is not None:
        options = choice["options"]
        label = str(options[_index(token, len(options))].get("label"))
        return {"answers": {choice["question"]: label}}, label
    raise ValueError(f"{q.kind} questions cannot be answered with a button")


def text_reply_to_answer(q: Question, text: str) -> dict[str, Any] | None:
    """A free-text reply answers a single-question decision ("other")."""
    item = _single_question(q)
    if item is None or not text.strip():
        return None
    return {"answers": {item["question"]: text.strip()}}


def answered_text(original: str, choice: str) -> str:
    if len(choice) > 200:
        choice = choice[:199] + "…"
    return truncate(f"{original}\n\n✓ {choice}", "", limit=4000)
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `uv run pytest tests/test_render.py -v && uv run pytest -q && uv run ruff check .`
Expected: 10 PASS; full suite `190 passed, 1 deselected`; ruff clean.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/channels/render.py switchboard/src/switchboard/core/snapshot.py switchboard/tests/test_render.py
git commit -m "feat(switchboard): Telegram question rendering and status snapshot

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 5: Telegram channel — outgoing questions and messages

**Files:**
- Create: `switchboard/src/switchboard/channels/telegram.py`, `switchboard/tests/telegram_fakes.py` (shared fakes, not a test module)
- Test: `switchboard/tests/test_telegram_channel.py`

**Interfaces:**
- Consumes: `TelegramApi.send_message(...)`, `TelegramError.retryable/.retry_after` (Task 3); `render_question`, `Rendered`, `Buttons`, `question_link`, `truncate` (Task 4); `Core.record_message`, `Core.set_message_external_id` (Task 2); `RunManager.listeners: list[Listener]` where `Listener = Callable[[str, dict[str, Any]], Awaitable[None]]` and a question event is `("question", {"question_id": str})`.
- Produces in `channels/telegram.py`:
  - `@dataclass(frozen=True) class Outgoing: text: str; buttons: Buttons | None = None; message_id: str | None = None; reply_to: int | None = None`
  - `class TelegramChannel(manager: RunManager, api: TelegramApi, *, chat_id: int, base_url: str, on_user_text: Callable[[str], Awaitable[None]] | None = None, min_interval: float = 1.0, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, monotonic: Callable[[], float] = time.monotonic)` with public attribute `on_user_text` (settable after construction) and:
    - `post(text: str, *, buttons: Buttons | None = None, message_id: str | None = None, reply_to: int | None = None) -> None` (enqueue, never blocks)
    - `async send_to_user(text: str) -> None` (records an `orch_to_user` message, queues it truncated)
    - `async listener(kind: str, data: dict[str, Any]) -> None` (never raises)
    - `post_question(question_id: str) -> None`
    - `async send_one(item: Outgoing) -> None`, `async send_loop() -> None`, `async flush() -> None`
- Produces in `tests/telegram_fakes.py`: `CHAT = 42`, `BASE = "https://box.ts.net"`, `class FakeApi`, `make_env(tmp_path, config) -> SimpleNamespace` (attributes `core, manager, fake, api, channel, new_channel(), sleeps, clock, user_texts`), `async ask_decision(env, question="Colour?", options=("red", "blue")) -> tuple[Run, Question, asyncio.Task]`.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. A question never reaches Telegram, or its Telegram message id is not stored, so replies cannot be mapped back.
2. A 429 is retried before `retry_after`.
3. A network outage drops messages, or retries without backoff.
4. More than one message per second.
5. A permanently rejected message (400) blocks everything behind it.
6. A rendering or listener error breaks the agent's question: the listener runs inside `RunManager.question`, so an exception there never delivers the future.
7. An unexpected error kills the send loop.

- [ ] **Step 2: Create the shared fakes** `switchboard/tests/telegram_fakes.py`

```python
"""Shared fakes for the Telegram channel tests (not a test module)."""

import asyncio
from types import SimpleNamespace
from typing import Any

from switchboard.channels.telegram import TelegramChannel
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

CHAT = 42
BASE = "https://box.ts.net"


class FakeApi:
    """Stands in for TelegramApi: records calls, scripts failures and updates."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.acks: list[tuple[str, str]] = []
        self.failures: list[BaseException] = []  # raised by the next sends
        self.updates: list[list[dict[str, Any]]] = []  # batches for get_updates
        self.offsets: list[int | None] = []
        self.closed = False
        self._next_id = 100

    async def send_message(self, chat_id, text, *, buttons=None, reply_to=None):
        if self.failures:
            raise self.failures.pop(0)
        message_id = self._next_id
        self._next_id += 1
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "buttons": buttons,
                "reply_to": reply_to,
                "message_id": message_id,
            }
        )
        return {"message_id": message_id}

    async def edit_message_text(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))

    async def answer_callback_query(self, callback_query_id, text=""):
        self.acks.append((callback_query_id, text))

    async def get_updates(self, offset, timeout=30):
        self.offsets.append(offset)
        if self.updates:
            return self.updates.pop(0)
        await asyncio.sleep(0.01)  # an idle long poll must yield to the loop
        return []

    async def close(self):
        self.closed = True


def make_env(tmp_path, config) -> SimpleNamespace:
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    env = SimpleNamespace(
        core=core, manager=manager, fake=fake, api=FakeApi(),
        sleeps=[], clock=[0.0], user_texts=[],
    )  # fmt: skip

    async def sleep(seconds: float) -> None:
        env.sleeps.append(seconds)
        env.clock[0] += seconds

    async def on_user_text(text: str) -> None:
        env.user_texts.append(text)

    def new_channel() -> TelegramChannel:
        return TelegramChannel(
            manager, env.api, chat_id=CHAT, base_url=BASE,
            on_user_text=on_user_text, sleep=sleep, monotonic=lambda: env.clock[0],
        )  # fmt: skip

    env.new_channel = new_channel
    env.channel = new_channel()
    manager.listeners.append(env.channel.listener)
    return env


async def ask_decision(env, question="Colour?", options=("red", "blue")):
    run = await env.manager.start_task(env.core.create_task("Fix readme", "app").id)
    body = {
        "questions": [
            {
                "question": question,
                "options": [{"label": o} for o in options],
                "multiSelect": False,
            }
        ]
    }
    pending = env.fake.ask(run.id, "decision", body)
    await asyncio.sleep(0)  # the question is raised and the listener has run
    return run, env.core.pending_question_for(run.id), pending
```

- [ ] **Step 3: Write the failing tests** `switchboard/tests/test_telegram_channel.py`

```python
"""TelegramChannel, outgoing side.

Failure modes pinned here:
1. a question never reaches Telegram or its message id is not stored;
2. 429 retried before retry_after;
3. a network outage drops messages or retries without backoff;
4. more than one message per second;
5. a permanently rejected message blocks the queue;
6. a rendering or listener error breaks the agent's question;
7. an unexpected error kills the send loop.
"""

import asyncio

import httpx
import pytest

import switchboard.channels.telegram as telegram_module
from switchboard.channels.render import utf16_len
from switchboard.channels.telegram_api import TelegramError
from tests.telegram_fakes import BASE, ask_decision, make_env


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


async def test_question_is_sent_with_buttons_and_stamped(env) -> None:
    run, q, pending = await ask_decision(env)
    await env.channel.flush()
    [msg] = env.api.sent
    assert msg["chat_id"] == 42
    assert "Fix readme" in msg["text"] and run.id in msg["text"]
    assert "Colour?" in msg["text"] and f"{BASE}/q/{q.id}" in msg["text"]
    assert [[b["text"] for b in row] for row in msg["buttons"]] == [["red"], ["blue"]]
    row = env.core.question_message(q.id, "telegram")
    assert row.direction == "core_to_user"
    assert row.external_id == str(msg["message_id"])
    pending.cancel()


async def test_rate_limited_send_waits_retry_after(env) -> None:
    env.api.failures = [TelegramError("sendMessage", 429, "Too Many", retry_after=3)]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [3.0]
    assert [m["text"] for m in env.api.sent] == ["hello"]


async def test_network_errors_back_off_then_send(env) -> None:
    env.api.failures = [httpx.ConnectError("down"), httpx.ConnectError("down")]
    env.channel.post("hello")
    await env.channel.flush()
    assert env.sleeps == [1.0, 2.0] and len(env.api.sent) == 1


async def test_at_most_one_message_per_second(env) -> None:
    env.channel.post("a")
    env.channel.post("b")
    await env.channel.flush()
    assert env.sleeps == [1.0]
    assert [m["text"] for m in env.api.sent] == ["a", "b"]


async def test_bad_request_is_dropped_and_the_queue_moves_on(env, caplog) -> None:
    env.api.failures = [TelegramError("sendMessage", 400, "message is too long")]
    env.channel.post("a")
    env.channel.post("b")
    await env.channel.flush()
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "message is too long" in caplog.text


async def test_unrenderable_question_still_reaches_the_user(env, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise KeyError("label")

    monkeypatch.setattr(telegram_module, "render_question", boom)
    run, q, pending = await ask_decision(env)
    assert env.core.pending_question_for(run.id).id == q.id
    await env.channel.flush()
    [msg] = env.api.sent
    assert msg["text"] == f"New decision question: {BASE}/q/{q.id}"
    assert msg["buttons"] is None
    pending.cancel()


async def test_listener_ignores_other_events_and_never_raises(env) -> None:
    await env.channel.listener("run_idle", {"run_id": "r_x"})
    await env.channel.listener("question", {"question_id": "q_missing"})
    await env.channel.listener("question", {})
    await env.channel.flush()
    assert env.api.sent == []


async def test_send_to_user_records_and_truncates(env) -> None:
    await env.channel.send_to_user("x" * 5000)
    await env.channel.flush()
    [row] = env.core.recent_messages()
    assert row.direction == "orch_to_user" and row.text == "x" * 5000
    assert row.external_id == "100"
    sent = env.api.sent[0]["text"]
    assert utf16_len(sent) <= 3500 and sent.endswith(f"{BASE}/")


async def test_send_loop_survives_unexpected_errors(env, caplog) -> None:
    env.api.failures = [RuntimeError("boom")]
    loop_task = asyncio.create_task(env.channel.send_loop())
    env.channel.post("a")
    env.channel.post("b")
    for _ in range(100):
        if env.api.sent:
            break
        await asyncio.sleep(0)
    loop_task.cancel()
    assert [m["text"] for m in env.api.sent] == ["b"]
    assert "boom" in caplog.text
```

- [ ] **Step 4: Run the tests to verify they fail**

Run: `uv run pytest tests/test_telegram_channel.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.channels.telegram'`

- [ ] **Step 5: Implement `src/switchboard/channels/telegram.py`** (outgoing half; Task 6 adds the incoming half)

```python
"""Telegram channel: questions out with buttons, answers and chat back in."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from switchboard.channels.render import (
    Buttons,
    Rendered,
    question_link,
    render_question,
    truncate,
)
from switchboard.channels.telegram_api import TelegramApi, TelegramError
from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

MAX_BACKOFF = 60.0
UserText = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class Outgoing:
    text: str
    buttons: Buttons | None = None
    message_id: str | None = None  # messages row to stamp with Telegram's id
    reply_to: int | None = None


class TelegramChannel:
    def __init__(
        self,
        manager: RunManager,
        api: TelegramApi,
        *,
        chat_id: int,
        base_url: str,
        on_user_text: UserText | None = None,
        min_interval: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.manager = manager
        self.core = manager.core
        self.api = api
        self.chat_id = chat_id
        self.base_url = base_url.rstrip("/")
        self.on_user_text = on_user_text
        self.min_interval = min_interval
        self._sleep = sleep
        self._monotonic = monotonic
        self._outbox: asyncio.Queue[Outgoing] = asyncio.Queue()
        self._last_sent = float("-inf")

    # --- outgoing ------------------------------------------------------

    def post(
        self,
        text: str,
        *,
        buttons: Buttons | None = None,
        message_id: str | None = None,
        reply_to: int | None = None,
    ) -> None:
        self._outbox.put_nowait(Outgoing(text, buttons, message_id, reply_to))

    async def send_to_user(self, text: str) -> None:
        """A message from the orchestrator to me: recorded, then queued."""
        row = self.core.record_message("orch_to_user", "telegram", text)
        self.post(truncate(text, f"{self.base_url}/"), message_id=row.id)

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises: it runs inside RunManager.question."""
        if kind != "question":
            return
        try:
            self.post_question(data["question_id"])
        except Exception:
            log.exception("could not queue question %s for Telegram", data)

    def post_question(self, question_id: str) -> None:
        q = self.core.get_question(question_id)
        try:
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            rendered = render_question(q, run, task, self.base_url)
        except Exception:
            log.exception("could not render question %s", q.id)
            link = question_link(self.base_url, q.id)
            rendered = Rendered(f"New {q.kind} question: {link}", None)
        row = self.core.record_message(
            "core_to_user", "telegram", rendered.text, question_id=q.id
        )
        self.post(rendered.text, buttons=rendered.buttons, message_id=row.id)

    async def send_one(self, item: Outgoing) -> None:
        """Send with at most one message per min_interval; retry transient errors."""
        delay = 1.0
        while True:
            wait = self._last_sent + self.min_interval - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            try:
                result = await self.api.send_message(
                    self.chat_id,
                    item.text,
                    buttons=item.buttons,
                    reply_to=item.reply_to,
                )
            except TelegramError as exc:
                self._last_sent = self._monotonic()
                if not exc.retryable:
                    log.error("Telegram rejected a message, dropping it: %s", exc)
                    return
                log.warning("Telegram send failed, retrying: %s", exc)
                await self._sleep(max(float(exc.retry_after or 0), delay))
            except httpx.TransportError as exc:
                log.warning("Telegram unreachable, retrying in %.0fs: %r", delay, exc)
                await self._sleep(delay)
            else:
                self._last_sent = self._monotonic()
                if item.message_id is not None:
                    self.core.set_message_external_id(
                        item.message_id, str(result["message_id"])
                    )
                return
            delay = min(delay * 2, MAX_BACKOFF)

    async def send_loop(self) -> None:
        while True:
            item = await self._outbox.get()
            try:
                await self.send_one(item)
            except Exception:
                log.exception("Telegram send failed; message dropped")

    async def flush(self) -> None:
        """Send everything queued right now, in order (tests)."""
        while not self._outbox.empty():
            await self.send_one(self._outbox.get_nowait())
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `uv run pytest tests/test_telegram_channel.py -v && uv run pytest -q && uv run ruff check .`
Expected: 9 PASS; full suite `199 passed, 1 deselected`; ruff clean.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/channels/telegram.py switchboard/tests/telegram_fakes.py switchboard/tests/test_telegram_channel.py
git commit -m "feat(switchboard): Telegram outbox with rate limit, retries and question messages

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: Telegram channel — updates, answers, replies and commands

**Files:**
- Modify: `switchboard/src/switchboard/channels/telegram.py` (imports, module constants, incoming methods)
- Test: `switchboard/tests/test_telegram_updates.py`

**Interfaces:**
- Consumes: `TelegramApi.get_updates/edit_message_text/answer_callback_query` (Task 3); `parse_callback`, `callback_to_answer`, `text_reply_to_answer`, `answered_text`, `question_link`, `truncate` (Task 4); `status_snapshot`, `format_status` (Task 4); `Core.get_kv/set_kv`, `Core.message_by_external_id`, `Core.question_message`, `Core.record_message` (Task 2); M1 `RunManager.answer(question_id, answer, *, by="user", via) -> Question` (raises `AlreadyAnswered`, `ValueError`, `NotFound`), `RunManager.stop(run_id) -> Run` (raises `NotFound`); `AlreadyAnswered.question: Question`.
- Produces on `TelegramChannel`:
  - `OFFSET_KEY = "telegram.offset"` (kv key holding the next update id)
  - `async handle_update(update: dict[str, Any]) -> None`
  - `async poll_once() -> int` (number of updates handled), `async poll_loop() -> None`
  - `already_answered_text(q: Question) -> str` (module function)
  - Replies the user sees: `"✓ <choice>"`, `"Already answered by <by> via <via>."`, `"This question was cancelled."`, `"That button is no longer valid."`, `"Stopped <run_id>."`, `"No run <run_id>."`, `"No pending questions."`

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. A message or button press from another chat is acted on.
2. A second tap (or web + Telegram) records a second answer, or the user is not told who answered first.
3. A tap on a question cancelled by a stop says "answered by None via None".
4. A forged, malformed or stale callback raises instead of answering the callback (the spinner hangs on the phone).
5. A reply to a question message is sent to the orchestrator as chat instead of answering the question; a reply to a permission question silently does nothing.
6. `/stop` of an unknown run crashes the poll loop; `/inbox@botname` (Telegram appends the bot name in groups) is not recognised.
7. The poll offset lives only in memory: a restart replays handled updates, and the orchestrator creates the same task twice.
8. One update whose handler raises is retried forever and blocks every later update.
9. `getUpdates` failures spin without backoff.

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_telegram_updates.py`

```python
"""TelegramChannel, incoming side.

Failure modes pinned here: foreign chats; double answers; cancelled questions;
bad callbacks; replies misrouted; bad commands; replayed updates after a
restart; a poison update; getUpdates failures without backoff.
"""

import asyncio

import httpx
import pytest

from tests.telegram_fakes import BASE, CHAT, ask_decision, make_env


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


def cb_update(uid, qid, token, *, chat=CHAT, message_id=100, cb_id="cb1"):
    return {
        "update_id": uid,
        "callback_query": {
            "id": cb_id,
            "from": {"id": chat},
            "data": f"a:{qid}:{token}",
            "message": {"message_id": message_id, "chat": {"id": chat}},
        },
    }


def text_update(uid, text, *, chat=CHAT, message_id=500, reply_to=None):
    message = {
        "message_id": message_id,
        "chat": {"id": chat},
        "from": {"id": chat},
        "text": text,
    }
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "chat": {"id": chat}}
    return {"update_id": uid, "message": message}


async def test_button_press_answers_and_marks_the_message(env) -> None:
    _run, q, pending = await ask_decision(env)
    await env.channel.flush()
    mid = env.api.sent[0]["message_id"]
    await env.channel.handle_update(cb_update(1, q.id, "0", message_id=mid))
    assert await asyncio.wait_for(pending, 1) == {"answers": {"Colour?": "red"}}
    stored = env.core.get_question(q.id)
    assert (stored.answered_by, stored.answered_via) == ("user", "telegram")
    assert env.api.acks == [("cb1", "✓ red")]
    [(chat, edited, text)] = env.api.edits
    assert (chat, edited) == (CHAT, mid)
    assert "Colour?" in text and text.endswith("✓ red")


async def test_second_tap_is_told_who_answered(env) -> None:
    _run, q, pending = await ask_decision(env)
    await env.channel.handle_update(cb_update(1, q.id, "0"))
    await env.channel.handle_update(cb_update(2, q.id, "1", cb_id="cb2"))
    assert env.api.acks[1] == ("cb2", "Already answered by user via telegram.")
    assert env.core.get_question(q.id).answer == {"answers": {"Colour?": "red"}}
    assert await asyncio.wait_for(pending, 1) == {"answers": {"Colour?": "red"}}


async def test_tap_on_a_cancelled_question(env) -> None:
    run, q, _pending = await ask_decision(env)
    await env.manager.stop(run.id)
    await env.channel.handle_update(cb_update(1, q.id, "0"))
    assert env.api.acks == [("cb1", "This question was cancelled.")]


async def test_bad_callbacks_are_answered_not_raised(env) -> None:
    bad = {
        "update_id": 1,
        "callback_query": {
            "id": "cb1",
            "data": "garbage",
            "message": {"message_id": 1, "chat": {"id": CHAT}},
        },
    }
    await env.channel.handle_update(bad)
    await env.channel.handle_update(cb_update(2, "q_missing", "0", cb_id="cb2"))
    _run, q, pending = await ask_decision(env)
    await env.channel.handle_update(cb_update(3, q.id, "9", cb_id="cb3"))
    invalid = "That button is no longer valid."
    assert env.api.acks == [("cb1", invalid), ("cb2", invalid), ("cb3", invalid)]
    assert env.core.get_question(q.id).status == "pending"
    pending.cancel()


async def test_foreign_chat_is_ignored(env, caplog) -> None:
    _run, q, pending = await ask_decision(env)
    await env.channel.handle_update(text_update(1, "hello", chat=999))
    await env.channel.handle_update(cb_update(2, q.id, "0", chat=999))
    assert env.user_texts == [] and env.api.acks == []
    assert not [m for m in env.core.recent_messages() if m.direction == "user_to_orch"]
    assert env.core.get_question(q.id).status == "pending"
    assert "ignored" in caplog.text
    pending.cancel()


async def test_text_reply_answers_a_single_decision(env) -> None:
    _run, _q, pending = await ask_decision(env)
    await env.channel.flush()
    mid = env.api.sent[0]["message_id"]
    await env.channel.handle_update(text_update(1, "green, please", reply_to=mid))
    assert await asyncio.wait_for(pending, 1) == {
        "answers": {"Colour?": "green, please"}
    }
    assert env.api.edits[0][2].endswith("✓ green, please")
    assert env.user_texts == []


async def test_text_reply_to_a_permission_gets_a_hint(env) -> None:
    run = await env.manager.start_task(env.core.create_task("T", "app").id)
    pending = env.fake.ask(
        run.id,
        "permission",
        {"tool": "Bash", "input": {"command": "ls"}, "title": None},
    )
    await asyncio.sleep(0)
    await env.channel.flush()
    mid = env.api.sent[0]["message_id"]
    await env.channel.handle_update(text_update(1, "yes", reply_to=mid, message_id=501))
    await env.channel.flush()
    assert env.core.pending_question_for(run.id) is not None
    assert env.api.sent[-1]["reply_to"] == 501
    assert "buttons" in env.api.sent[-1]["text"] and env.user_texts == []
    pending.cancel()


async def test_plain_text_goes_to_the_orchestrator(env) -> None:
    await env.channel.handle_update(text_update(1, "fix the readme in app"))
    assert env.user_texts == ["fix the readme in app"]
    [m] = env.core.recent_messages()
    assert (m.direction, m.channel, m.text) == (
        "user_to_orch",
        "telegram",
        "fix the readme in app",
    )


async def test_plain_text_without_an_orchestrator(env) -> None:
    env.channel.on_user_text = None
    await env.channel.handle_update(text_update(1, "hello"))
    await env.channel.flush()
    assert "orchestrator is off" in env.api.sent[-1]["text"]


async def test_commands(env) -> None:
    run, q, _pending = await ask_decision(env)
    await env.channel.flush()
    for uid, text in enumerate(
        ["/status", "/inbox@switchboard_bot", f"/stop {run.id}", "/stop r_nope"], 1
    ):
        await env.channel.handle_update(text_update(uid, text))
    await env.channel.flush()
    status, inbox, stopped, unknown = (m["text"] for m in env.api.sent[1:])
    assert run.id in status and "waiting" in status
    assert f"{BASE}/q/{q.id}" in inbox
    assert stopped == f"Stopped {run.id}."
    assert unknown == "No run r_nope."
    assert env.core.get_run(run.id).status == "stopped"
    assert env.user_texts == []


async def test_poll_persists_offset_and_resumes_after_restart(env) -> None:
    env.api.updates = [[text_update(7, "first"), text_update(8, "second")]]
    assert await env.channel.poll_once() == 2
    assert env.core.get_kv("telegram.offset") == "9"
    restarted = env.new_channel()  # same database, new process state
    await restarted.poll_once()
    assert env.api.offsets == [None, 9]
    assert env.user_texts == ["first", "second"]


async def test_poll_skips_an_update_whose_handler_fails(
    env, caplog, monkeypatch
) -> None:
    async def boom(update):
        raise RuntimeError("bad update")

    monkeypatch.setattr(env.channel, "handle_update", boom)
    env.api.updates = [[text_update(3, "x")]]
    assert await env.channel.poll_once() == 1
    assert env.core.get_kv("telegram.offset") == "4"
    assert "bad update" in caplog.text


async def test_poll_loop_backs_off_on_network_errors(env) -> None:
    calls = []

    async def failing(offset, timeout=30):
        calls.append(offset)
        if len(calls) < 3:
            raise httpx.ConnectError("down")
        raise asyncio.CancelledError

    env.api.get_updates = failing
    with pytest.raises(asyncio.CancelledError):
        await env.channel.poll_loop()
    assert env.sleeps == [1.0, 2.0]
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_telegram_updates.py -v`
Expected: FAIL with `AttributeError: 'TelegramChannel' object has no attribute 'handle_update'`

- [ ] **Step 4: Implement the incoming half** — in `channels/telegram.py` replace the import block with

```python
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from switchboard.channels.render import (
    Buttons,
    Rendered,
    answered_text,
    callback_to_answer,
    parse_callback,
    question_link,
    render_question,
    text_reply_to_answer,
    truncate,
)
from switchboard.channels.telegram_api import TelegramApi, TelegramError
from switchboard.core.models import Question
from switchboard.core.runs import RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.snapshot import format_status, status_snapshot
```

add these module constants and function below `UserText = ...`:

```python
OFFSET_KEY = "telegram.offset"
HELP = (
    "Write to me to talk to the orchestrator. Shortcuts: /status, /inbox, "
    "/stop <run_id>. Answer a question with its buttons or by replying to it."
)
ORCHESTRATOR_OFF = (
    "The orchestrator is off. Use /status, /inbox, /stop <run_id> or the web page."
)
INVALID_BUTTON = "That button is no longer valid."


def already_answered_text(q: Question) -> str:
    if q.status == "cancelled":
        return "This question was cancelled."
    return f"Already answered by {q.answered_by} via {q.answered_via}."
```

and append these methods to `class TelegramChannel`:

```python
    # --- incoming ------------------------------------------------------

    async def poll_once(self) -> int:
        stored = self.core.get_kv(OFFSET_KEY)
        updates = await self.api.get_updates(int(stored) if stored else None)
        for update in updates:
            try:
                await self.handle_update(update)
            except Exception:
                log.exception(
                    "Telegram update %s failed; skipping it", update.get("update_id")
                )
            # Persist after each update: a restart must not replay handled ones.
            self.core.set_kv(OFFSET_KEY, str(int(update["update_id"]) + 1))
        return len(updates)

    async def poll_loop(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.poll_once()
            except Exception as exc:
                log.warning("Telegram poll failed, retrying in %.0fs: %r", delay, exc)
                await self._sleep(delay)
                delay = min(delay * 2, MAX_BACKOFF)
            else:
                delay = 1.0

    async def handle_update(self, update: dict[str, Any]) -> None:
        if (callback := update.get("callback_query")) is not None:
            chat = ((callback.get("message") or {}).get("chat") or {}).get("id")
            if chat != self.chat_id:
                log.warning("ignored a Telegram button press from chat %s", chat)
                return
            await self._on_callback(callback)
        elif (message := update.get("message")) is not None:
            chat = (message.get("chat") or {}).get("id")
            if chat != self.chat_id:
                log.warning("ignored a Telegram message from chat %s", chat)
                return
            await self._on_message(message)

    async def _on_callback(self, callback: dict[str, Any]) -> None:
        callback_id = str(callback.get("id", ""))
        try:
            question_id, token = parse_callback(str(callback.get("data", "")))
            q = self.core.get_question(question_id)
            answer, choice = callback_to_answer(q, token)
        except (ValueError, NotFound):
            await self._ack(callback_id, INVALID_BUTTON)
            return
        note = await self._answer(q, answer, choice, callback.get("message"))
        await self._ack(callback_id, note)

    async def _on_message(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        reply = message.get("reply_to_message")
        if reply is not None:
            row = self.core.message_by_external_id(
                "telegram", str(reply.get("message_id"))
            )
            if row is not None and row.question_id is not None:
                q = self.core.get_question(row.question_id)
                await self._on_reply(q, text, reply, int(message["message_id"]))
                return
        if text.startswith("/"):
            await self._command(text)
            return
        self.core.record_message("user_to_orch", "telegram", text)
        if self.on_user_text is None:
            self.post(ORCHESTRATOR_OFF)
            return
        await self.on_user_text(text)

    async def _on_reply(
        self, q: Question, text: str, question_message: dict[str, Any], reply_id: int
    ) -> None:
        answer = text_reply_to_answer(q, text)
        if answer is None:
            link = question_link(self.base_url, q.id)
            self.post(
                f"Use the buttons or the web page to answer this one: {link}",
                reply_to=reply_id,
            )
            return
        note = await self._answer(q, answer, text, question_message)
        if not note.startswith("✓"):
            self.post(note, reply_to=reply_id)

    async def _answer(
        self,
        q: Question,
        answer: dict[str, Any],
        choice: str,
        question_message: dict[str, Any] | None,
    ) -> str:
        """Answer through core (compare-and-set); return the note for the user."""
        try:
            await self.manager.answer(q.id, answer, via="telegram")
        except AlreadyAnswered as exc:
            return already_answered_text(exc.question)
        except ValueError as exc:
            return f"Invalid answer: {exc}"
        if question_message is not None:
            await self._mark_answered(int(question_message["message_id"]), q.id, choice)
        return f"✓ {choice}"

    async def _mark_answered(
        self, telegram_message_id: int, question_id: str, choice: str
    ) -> None:
        row = self.core.question_message(question_id, "telegram")
        original = row.text if row is not None else ""
        try:
            await self.api.edit_message_text(
                self.chat_id, telegram_message_id, answered_text(original, choice)
            )
        except (TelegramError, httpx.TransportError) as exc:
            log.warning("could not mark %s answered in Telegram: %r", question_id, exc)

    async def _ack(self, callback_id: str, text: str) -> None:
        try:
            await self.api.answer_callback_query(callback_id, text)
        except (TelegramError, httpx.TransportError) as exc:
            log.warning("could not answer a Telegram button press: %r", exc)

    async def _command(self, text: str) -> None:
        name, _, arg = text.partition(" ")
        name = name.split("@", 1)[0].lower()
        arg = arg.strip()
        if name == "/status":
            reply = format_status(status_snapshot(self.core))
        elif name == "/inbox":
            reply = self._inbox_text()
        elif name == "/stop" and arg:
            try:
                run = await self.manager.stop(arg)
            except NotFound:
                reply = f"No run {arg}."
            else:
                reply = f"Stopped {run.id}."
        else:
            reply = HELP
        self.post(truncate(reply, f"{self.base_url}/"))

    def _inbox_text(self) -> str:
        pending = self.core.pending_questions()
        if not pending:
            return "No pending questions."
        lines = [f"{len(pending)} pending:"]
        for q in pending[:20]:
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            link = question_link(self.base_url, q.id)
            lines.append(f"• {q.kind} — {task.title}: {link}")
        return "\n".join(lines)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_telegram_updates.py tests/test_telegram_channel.py -v && uv run pytest -q && uv run ruff check .`
Expected: 13 + 9 PASS; full suite `212 passed, 1 deselected`; ruff clean.

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/channels/telegram.py switchboard/tests/test_telegram_updates.py
git commit -m "feat(switchboard): Telegram updates: buttons, replies, commands, persisted offset

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Worker isolation in the Claude runtime

**Files:**
- Create: `switchboard/src/switchboard/runtimes/sandbox.py`
- Modify: `switchboard/src/switchboard/runtimes/base.py:6-13` (`RunSpec`), `switchboard/src/switchboard/runtimes/claude.py:43-47,90-104` (`__init__`, `_open`), `switchboard/src/switchboard/core/runs.py:57-71` (`_spec`), `switchboard/src/switchboard/core/worktrees.py:11-17` (`_git`), `switchboard/src/switchboard/app.py:27-30` (default runtime)
- Test: `switchboard/tests/test_claude_runtime.py`, `switchboard/tests/test_runs.py`, `switchboard/tests/test_worktrees.py`, `switchboard/tests/test_app.py`

**Interfaces:**
- Consumes: `SandboxConfig`, `Settings.worker_cli`, `TELEGRAM_TOKEN_ENV` (Task 1); `ClaudeAgentOptions(cli_path: str | Path | None, sandbox: SandboxSettings | None, env: dict[str, str])` from claude-agent-sdk 0.2.162. The sandbox dict is passed through to the CLI's `--settings` JSON unchanged (`SubprocessCLITransport._build_settings_value`), so it may carry keys the SDK's `SandboxSettings` TypedDict does not list: `failIfUnavailable` and `filesystem.allowWrite` / `filesystem.denyWrite` are in the bundled CLI 2.1.285 settings schema.
- Produces:
  - `sandbox_settings(cfg: SandboxConfig, *, git_dir: Path | None = None) -> dict[str, Any] | None` in `runtimes/sandbox.py`
  - `RunSpec.git_dir: Path | None = None` (new last field; `RunManager._spec` sets it to `<repo path>/.git`)
  - `ClaudeRuntime(client_factory=ClaudeSDKClient, *, cli_path: Path | None = None, sandbox: SandboxConfig | None = None)`; attributes `cli_path`, `sandbox`
  - Daemon git calls run with `-c core.hooksPath=/dev/null -c core.fsmonitor=false`.

- [ ] **Step 1: Write down the failure modes** (as a comment block above the new tests in `test_claude_runtime.py`)
1. `autoAllowBashIfSandboxed` left at the CLI default (True) → every sandboxed Bash call is approved before `can_use_tool` sees it.
2. `bubblewrap` missing on the host → the CLI only warns and runs commands unsandboxed.
3. The sandbox confines writes to the worktree, but a worktree's commits write to `<repo>/.git` → every `git commit` fails.
4. Opening `<repo>/.git` for writes lets a worker plant `hooks/` or `config` (`core.fsmonitor`, `core.hooksPath`) that the daemon then executes as its own user.
5. The worker CLI inherits `SWITCHBOARD_TELEGRAM_TOKEN` from the daemon environment.
6. `worker_cli` configured but not used → workers run as the daemon user.

- [ ] **Step 2: Write the failing tests**

Append to `switchboard/tests/test_claude_runtime.py` (add `from dataclasses import replace` and `from switchboard.config import SandboxConfig` to the imports at the top):

```python
# Worker isolation. Failure modes: auto-allowed sandboxed Bash; silently
# unsandboxed when bubblewrap is missing; git commit blocked by the sandbox;
# a writable .git/hooks or .git/config; the bot token inherited; worker_cli unused.


async def test_worker_isolation_options(tmp_path):
    FakeClient.instances.clear()
    cli = Path("/usr/local/libexec/switchboard/worker-cli")
    rt = ClaudeRuntime(
        client_factory=FakeClient,
        cli_path=cli,
        sandbox=SandboxConfig(network_allowed_domains=["pypi.org"]),
    )
    rt.callbacks = Recorder()
    git_dir = tmp_path / "repo" / ".git"
    await rt.start(replace(spec(tmp_path), git_dir=git_dir), "go")
    options = FakeClient.instances[0].options
    assert options.cli_path == cli
    assert options.sandbox == {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "excludedCommands": [],
        "network": {"allowedDomains": ["pypi.org"]},
        "filesystem": {
            "allowWrite": [str(git_dir)],
            "denyWrite": [str(git_dir / "hooks"), str(git_dir / "config")],
        },
    }
    assert options.env["SWITCHBOARD_TELEGRAM_TOKEN"] == ""
    assert options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")
    await rt.close("r_1")


async def test_no_wrapper_or_sandbox_unless_configured(tmp_path):
    rt, rec, client = await start(tmp_path)
    assert client.options.cli_path is None and client.options.sandbox is None
    disabled = ClaudeRuntime(
        client_factory=FakeClient, sandbox=SandboxConfig(enabled=False)
    )
    disabled.callbacks = rec
    await disabled.start(replace(spec(tmp_path), run_id="r_2"), "go")
    assert FakeClient.instances[-1].options.sandbox is None
    await rt.close("r_1")
    await disabled.close("r_2")
```

Append to `switchboard/tests/test_runs.py`:

```python
async def test_spec_carries_the_repo_git_dir(env):
    core, manager, fake, _ = env
    await manager.start_task(core.create_task("T", "app").id)
    spec, _ = fake.started[0]
    assert spec.git_dir == manager.config.repos[0].path / ".git"
```

Append to `switchboard/tests/test_worktrees.py`:

```python
def test_daemon_git_calls_never_run_repo_hooks(tmp_path):
    repo = make_repo(tmp_path / "repo")
    marker = tmp_path / "hook-ran"
    hook = repo.path / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    release_worktree(repo, path)
    assert not marker.exists()
```

Append to `switchboard/tests/test_app.py` (add `from pathlib import Path` to the imports):

```python
def test_default_claude_runtime_uses_isolation_settings(config):
    config.settings.worker_user = "sbworker"
    config.settings.worker_cli = Path("/usr/local/libexec/switchboard/worker-cli")
    _, manager = build(config)
    runtime = manager.runtimes["claude"]
    assert runtime.cli_path == config.settings.worker_cli
    assert runtime.sandbox is config.settings.sandbox
    manager.core.conn.close()
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_claude_runtime.py tests/test_runs.py tests/test_worktrees.py tests/test_app.py -v`
Expected: FAIL — `TypeError: ClaudeRuntime.__init__() got an unexpected keyword argument 'cli_path'`, `TypeError: replace() got an unexpected keyword argument 'git_dir'`, `AssertionError` in the hook test (`hook-ran` exists), `AttributeError: 'ClaudeRuntime' object has no attribute 'cli_path'`.

- [ ] **Step 4: Implement `src/switchboard/runtimes/sandbox.py`**

```python
"""Claude Code bash sandbox settings for agent sessions."""

from pathlib import Path
from typing import Any

from switchboard.config import SandboxConfig


def sandbox_settings(
    cfg: SandboxConfig, *, git_dir: Path | None = None
) -> dict[str, Any] | None:
    """The `sandbox` settings object for ClaudeAgentOptions, or None if disabled.

    Passed verbatim into the CLI's --settings JSON, so it may use settings keys
    the SDK's SandboxSettings TypedDict does not list (failIfUnavailable,
    filesystem); both are in the Claude Code 2.1.285 settings schema.
    """
    if not cfg.enabled:
        return None
    settings: dict[str, Any] = {
        "enabled": True,
        # Otherwise the CLI only warns and runs commands unsandboxed when
        # bubblewrap (Linux) or sandbox-exec (macOS) is unavailable.
        "failIfUnavailable": True,
        # True would approve every sandboxed Bash call before can_use_tool runs.
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "excludedCommands": list(cfg.excluded_commands),
        "network": {"allowedDomains": list(cfg.network_allowed_domains)},
    }
    if git_dir is not None:
        # A worktree's commits write objects and refs into the main repo's .git,
        # outside the worktree. Hooks and config stay read-only: the daemon runs
        # git in that repo as its own user.
        settings["filesystem"] = {
            "allowWrite": [str(git_dir)],
            "denyWrite": [str(git_dir / "hooks"), str(git_dir / "config")],
        }
    return settings
```

- [ ] **Step 5: Extend `RunSpec`** — in `runtimes/base.py` add the last field:

```python
@dataclass(frozen=True)
class RunSpec:
    run_id: str
    cwd: Path
    config_dir: Path
    model: str
    session_id: str | None
    auto_allow_commands: tuple[str, ...]
    git_dir: Path | None = None  # the repo's .git: writable by sandboxed commits
```

- [ ] **Step 6: Use the settings in `ClaudeRuntime`** — in `runtimes/claude.py` add imports

```python
from pathlib import Path

from switchboard.config import TELEGRAM_TOKEN_ENV, SandboxConfig
from switchboard.runtimes.sandbox import sandbox_settings
```

replace `__init__` with

```python
    def __init__(
        self,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
        *,
        cli_path: Path | None = None,
        sandbox: SandboxConfig | None = None,
    ) -> None:
        self.client_factory = client_factory
        # worker_cli: runs the CLI as worker_user through sudo (see deploy/).
        self.cli_path = cli_path
        self.sandbox = sandbox
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}
```

and in `_open` replace the `ClaudeAgentOptions(...)` call with

```python
        options = ClaudeAgentOptions(
            cwd=spec.cwd,
            cli_path=self.cli_path,
            # options.env is merged over os.environ; blank the bot token so a
            # misconfigured sudo (no env_reset) still cannot leak it.
            env={"CLAUDE_CONFIG_DIR": str(spec.config_dir), TELEGRAM_TOKEN_ENV: ""},
            model=spec.model,
            resume=resume,
            permission_mode="default",
            # Repos listed in repos.yaml are operator-trusted, so their committed
            # .claude settings apply (and CLAUDE.md loads); the agent itself cannot
            # auto-edit .claude/ (see policy.py).
            setting_sources=["project"],
            sandbox=(
                sandbox_settings(self.sandbox, git_dir=spec.git_dir)
                if self.sandbox is not None
                else None
            ),
            can_use_tool=partial(self._can_use_tool, spec),
        )
```

- [ ] **Step 7: Pass the git dir from `RunManager._spec`** — in `core/runs.py` replace the `return RunSpec(...)` in `_spec` with

```python
        repo = self.config.repo(task.repo)
        return RunSpec(
            run_id=run.id,
            cwd=Path(run.worktree or ""),
            config_dir=account.config_dir,
            model=self.config.settings.claude_model,
            session_id=run.session_id,
            auto_allow_commands=tuple(repo.auto_allow_commands),
            git_dir=repo.path / ".git",
        )
```

- [ ] **Step 8: Never run repo hooks from daemon git calls** — in `core/worktrees.py` replace `_git` with

```python
# Workers can write inside the repo's .git (sandboxed commits); the daemon must
# never execute anything from there as its own user.
_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *_SAFE, "-C", str(repo), *args], capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise WorktreeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()
```

- [ ] **Step 9: Build the default runtime from settings** — in `app.py` replace

```python
        runtimes = {"claude": ClaudeRuntime()}
```

with

```python
        runtimes = {
            "claude": ClaudeRuntime(
                cli_path=config.settings.worker_cli, sandbox=config.settings.sandbox
            )
        }
```

- [ ] **Step 10: Run the tests to verify they pass**

Run: `uv run pytest tests/test_claude_runtime.py tests/test_runs.py tests/test_worktrees.py tests/test_app.py -v && uv run pytest -q && uv run ruff check .`
Expected: all PASS; full suite `217 passed, 1 deselected`; ruff clean.

- [ ] **Step 11: Commit**

```bash
git add switchboard/src/switchboard/runtimes switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/core/worktrees.py switchboard/src/switchboard/app.py switchboard/tests
git commit -m "feat(switchboard): run Claude workers through worker_cli in the bash sandbox

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 8: Orchestrator tools and permission boundary

**Files:**
- Create: `switchboard/src/switchboard/orchestrator/__init__.py` (empty), `switchboard/src/switchboard/orchestrator/policy.py`, `switchboard/src/switchboard/orchestrator/tools.py`
- Modify: `switchboard/src/switchboard/core/runs.py:328-337` (`send`), add `interrupt` after it
- Test: `switchboard/tests/test_orchestrator_policy.py`, `switchboard/tests/test_orchestrator_tools.py`

**Interfaces:**
- Consumes: `runtimes.policy._inside(cwd: Path, raw: str) -> bool` and `_pattern_ok(value: Any) -> bool` (M1 containment helpers, imported as is); `status_snapshot` (Task 4); `Core.record_event` (Task 2); M1 `RunManager.start_task(task_id, *, runtime=None, role="build", prompt=None) -> Run | None` (raises `WorktreeError`), `RunManager.unavailable_reason(runtime) -> str | None`, `RunManager.stop(run_id) -> Run`, `RunManager.close_task(task_id, status) -> Task`, `Core.create_task(title, repo, *, body="", linear_id=None, runtime="claude", queued=False) -> Task`, `Core.reorder_queue(task_ids)` (raises `NotFound`, `ValueError`); claude-agent-sdk `tool(name, description, input_schema)` (a JSON-schema dict with `"type"` and `"properties"` is used verbatim) and `create_sdk_mcp_server(name, version="1.0.0", tools=None) -> McpSdkServerConfig`.
- Produces:
  - `orchestrator/policy.py`: `SERVER_NAME = "switchboard"`, `MCP_PREFIX = "mcp__switchboard__"`, `READ_ONLY_TOOLS = ("Read", "Glob", "Grep")`, `orchestrator_allows(tool_name: str, tool_input: dict[str, Any], repo_paths: list[Path]) -> bool`
  - `orchestrator/tools.py`: `ToolResult = dict[str, Any]`, `TOOL_SPECS: list[tuple[str, str, dict[str, Any]]]` (names, in order: `status, create_task, reorder_queue, start_run, send_to_run, interrupt_run, stop_run, close_task, reply_to_user`), `class OrchestratorTools(manager: RunManager, send_to_user: Callable[[str], Awaitable[None]])` with one `async <name>(args: dict[str, Any]) -> ToolResult` per spec, `build_server(tools: OrchestratorTools) -> McpSdkServerConfig`, `allowed_tool_names() -> list[str]`
  - `RunManager.send(run_id, text, mode="queue", *, source: str = "operator") -> None` (records `[<source>] <text>`)
  - `RunManager.interrupt(run_id: str) -> None` (raises `NotFound`; `RunClosed` unless the run is `running` with a live session; writes a `run.interrupted` event)

- [ ] **Step 1: Write down the failure modes** (module docstrings of the two test files)
1. An `answer_question` (or any answering) tool slips into the list → the orchestrator can answer permissions and decisions.
2. `Read`/`Grep` without a path, or with a relative path, resolves against the orchestrator's cwd rather than a repo.
3. `..`, symlinks, absolute glob patterns or `.git`/`.claude` paths escape a repo.
4. Bash, Edit, Write, WebFetch, Task or another MCP server's tool is allowed.
5. `create_task` in an unknown repo or for `codex` (no Codex runtime in M2) creates a task that can never start.
6. `start_run` on a task that already has a live or idle run creates a second run in the same worktree.
7. A tool raises instead of returning an error result (the model sees a protocol error and retries blindly).
8. `interrupt_run` on an idle or stopped run calls into a closed session.
9. Orchestrator follow-ups are recorded as `[operator]` in the run transcript.

- [ ] **Step 2: Write the failing policy test** `switchboard/tests/test_orchestrator_policy.py`

```python
"""The orchestrator's permission boundary.

Failure modes pinned here: no or relative paths; .., symlinks, absolute
patterns and .git/.claude; write, shell, web and agent tools; foreign MCP tools.
"""

from pathlib import Path

from switchboard.orchestrator.policy import orchestrator_allows


def setup_dirs(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / ".git").mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb.db").write_text("")
    (repo / "link").symlink_to(state)
    return repo, state


def test_allows_switchboard_tools_and_reads_inside_repos(tmp_path) -> None:
    repo, _ = setup_dirs(tmp_path)

    def allow(name: str, tool_input: dict) -> bool:
        return orchestrator_allows(name, tool_input, [repo])

    assert allow("mcp__switchboard__status", {})
    assert allow("Read", {"file_path": str(repo / "src" / "a.py")})
    assert allow("Grep", {"pattern": "def ..*", "path": str(repo)})
    assert allow("Glob", {"pattern": "src/**/*.py", "path": str(repo / "src")})


def test_denies_everything_else(tmp_path) -> None:
    repo, state = setup_dirs(tmp_path)

    def allow(name: str, tool_input: dict) -> bool:
        return orchestrator_allows(name, tool_input, [repo])

    assert not allow("Read", {"file_path": str(state / "sb.db")})
    assert not allow("Read", {"file_path": "src/a.py"})
    assert not allow("Read", {"file_path": str(repo / ".git" / "config")})
    assert not allow("Read", {"file_path": str(repo / "src" / ".." / ".." / "state")})
    assert not allow("Read", {"file_path": str(repo / "link" / "sb.db")})
    assert not allow("Read", {"file_path": 7})
    assert not allow("Grep", {"pattern": "x"})
    assert not allow("Grep", {"pattern": "x", "path": str(repo), "glob": "../../*"})
    assert not allow("Glob", {"pattern": "/etc/*", "path": str(repo)})
    assert not allow("Glob", {"pattern": "../state/*", "path": str(repo)})
    for name in ("Bash", "Edit", "Write", "WebFetch", "Task", "NotebookEdit"):
        assert not allow(name, {"command": "ls", "file_path": str(repo / "x")})
    assert not allow("mcp__other__read", {})
```

- [ ] **Step 3: Write the failing tools tests** `switchboard/tests/test_orchestrator_tools.py`

```python
"""Orchestrator tools as plain functions against a real RunManager + FakeRuntime.

Failure modes pinned here: an answering tool in the list; tasks that can never
start; a second run in one worktree; tools raising instead of returning errors;
interrupting a closed run; orchestrator follow-ups recorded as the operator's.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.tools import (
    TOOL_SPECS,
    OrchestratorTools,
    allowed_tool_names,
    build_server,
)
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    return SimpleNamespace(
        core=core, manager=manager, fake=fake, replies=replies,
        tools=OrchestratorTools(manager, send),
    )  # fmt: skip


def payload(result: dict):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def error_text(result: dict) -> str:
    assert result.get("is_error"), result
    return result["content"][0]["text"]


def new_task(**kw) -> dict:
    return {"title": "A", "body": "", "repo": "app", **kw}


def test_the_tool_list_is_closed() -> None:
    assert [name for name, _, _ in TOOL_SPECS] == [
        "status", "create_task", "reorder_queue", "start_run", "send_to_run",
        "interrupt_run", "stop_run", "close_task", "reply_to_user",
    ]  # fmt: skip
    names = allowed_tool_names()
    assert names[0] == "mcp__switchboard__status" and len(names) == 9
    assert not any("answer" in n or "question" in n for n in names)
    for _, _, schema in TOOL_SPECS:
        assert schema["type"] == "object" and schema["additionalProperties"] is False


def test_build_server() -> None:
    manager = Mock()
    server = build_server(OrchestratorTools(manager, AsyncMock()))
    assert server["type"] == "sdk" and server["name"] == "switchboard"


async def test_create_task_draft_queued_and_started(env) -> None:
    assert payload(await env.tools.create_task(new_task()))["status"] == "draft"
    queued = payload(await env.tools.create_task(new_task(title="B", queue=True)))
    assert queued["status"] == "queued"
    started = payload(
        await env.tools.create_task(new_task(title="C", body="do it", start=True))
    )
    assert started["run_status"] == "running" and started["status"] == "active"
    assert env.fake.started[0][1].startswith("# Task: C")


async def test_create_task_rejects_unknown_repo_and_runtime(env) -> None:
    assert "configured repos: app" in error_text(
        await env.tools.create_task(new_task(repo="nope"))
    )
    assert "claude" in error_text(
        await env.tools.create_task(new_task(runtime="codex"))
    )
    assert env.core.list_tasks() == []


async def test_start_without_capacity_queues(env) -> None:
    env.manager.config.settings.max_concurrent_runs = 0
    result = payload(await env.tools.create_task(new_task(start=True)))
    assert result["status"] == "queued" and "run_id" not in result


async def test_start_run_refuses_a_second_run(env) -> None:
    started = payload(await env.tools.create_task(new_task(start=True)))
    tid, rid = started["task_id"], started["run_id"]
    assert "already has run" in error_text(await env.tools.start_run({"task_id": tid}))
    await env.manager.turn_finished(rid, "done")
    assert "send_to_run" in error_text(await env.tools.start_run({"task_id": tid}))
    assert "no task" in error_text(await env.tools.start_run({"task_id": "t_nope"}))
    draft = payload(await env.tools.create_task(new_task(title="D")))["task_id"]
    assert payload(await env.tools.start_run({"task_id": draft}))["run_id"]


async def test_send_interrupt_stop_close(env) -> None:
    started = payload(await env.tools.create_task(new_task(start=True)))
    rid = started["run_id"]
    payload(await env.tools.send_to_run({"run_id": rid, "text": "also docs"}))
    assert env.fake.sent[-1] == (rid, "also docs", "queue")
    assert env.core.events_for("run", rid)[-1]["text"] == "[orchestrator] also docs"
    payload(await env.tools.interrupt_run({"run_id": rid}))
    assert env.fake.interrupted == [rid]
    assert env.core.events_for("run", rid)[-1]["kind"] == "run.interrupted"
    assert payload(await env.tools.stop_run({"run_id": rid}))["status"] == "stopped"
    assert "closed" in error_text(
        await env.tools.send_to_run({"run_id": rid, "text": "x"})
    )
    assert "not running" in error_text(await env.tools.interrupt_run({"run_id": rid}))
    closed = payload(
        await env.tools.close_task({"task_id": started["task_id"], "status": "done"})
    )
    assert closed["status"] == "done"
    assert "no run" in error_text(await env.tools.stop_run({"run_id": "r_nope"}))
    assert "no task" in error_text(
        await env.tools.close_task({"task_id": "t_nope", "status": "done"})
    )


async def test_reorder_queue(env) -> None:
    a = payload(await env.tools.create_task(new_task(queue=True)))["task_id"]
    b = payload(await env.tools.create_task(new_task(title="B", queue=True)))["task_id"]
    result = payload(await env.tools.reorder_queue({"task_ids": [b]}))
    assert [t["task_id"] for t in result["queue"]] == [b, a]
    draft = payload(await env.tools.create_task(new_task(title="C")))["task_id"]
    assert "not queued" in error_text(
        await env.tools.reorder_queue({"task_ids": [draft]})
    )
    assert "no task" in error_text(
        await env.tools.reorder_queue({"task_ids": ["t_nope"]})
    )


async def test_status_and_reply_to_user(env) -> None:
    snapshot = payload(await env.tools.status({}))
    assert set(snapshot) == {"queue", "drafts", "runs", "pending_questions"}
    result = await env.tools.reply_to_user({"text": " Run finished. "})
    assert result["content"][0]["text"] == "sent" and not result.get("is_error")
    assert env.replies == ["Run finished."]
    assert "empty" in error_text(await env.tools.reply_to_user({"text": "  "}))
```

- [ ] **Step 4: Run the tests to verify they fail**

Run: `uv run pytest tests/test_orchestrator_policy.py tests/test_orchestrator_tools.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.orchestrator'`

- [ ] **Step 5: Add `interrupt` and `source` to `RunManager`** — in `core/runs.py` replace `send` with the version below and add `interrupt` right after it

```python
    async def send(
        self,
        run_id: str,
        text: str,
        mode: Literal["queue", "interrupt"] = "queue",
        *,
        source: str = "operator",
    ) -> None:
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            raise RunClosed(run_id)
        if run.status == "idle":
            self.core.set_run_status(run_id, "running")
        await self._deliver(run, text, mode)
        self.core.record_run_message(run_id, f"[{source}] {text}")

    async def interrupt(self, run_id: str) -> None:
        """Stop the run's current turn; its session stays open."""
        run = self.core.get_run(run_id)
        runtime = self.runtimes[run.runtime]
        if run.status != "running" or not runtime.has_session(run_id):
            raise RunClosed(run_id)
        await runtime.interrupt(run_id)
        self.core.record_event("run", run_id, "run.interrupted")
```

- [ ] **Step 6: Implement `src/switchboard/orchestrator/policy.py`** (and an empty `orchestrator/__init__.py`)

```python
"""What the orchestrator session may do besides its own MCP tools."""

from pathlib import Path
from typing import Any

from switchboard.runtimes.policy import _inside, _pattern_ok

SERVER_NAME = "switchboard"
MCP_PREFIX = f"mcp__{SERVER_NAME}__"
READ_ONLY_TOOLS = ("Read", "Glob", "Grep")
_PATH_KEY = {"Read": "file_path", "Glob": "path", "Grep": "path"}
_PATTERN_KEY = {"Glob": "pattern", "Grep": "glob"}  # Grep's "pattern" is a regex


def orchestrator_allows(
    tool_name: str, tool_input: dict[str, Any], repo_paths: list[Path]
) -> bool:
    """Allow switchboard MCP tools, and Read/Glob/Grep inside a configured repo.

    The path must be absolute: a missing or relative path resolves against the
    orchestrator's cwd, not a repo. Everything else (Bash, Edit, Write, WebFetch,
    Task, other MCP servers) is denied.
    """
    if tool_name.startswith(MCP_PREFIX):
        return True
    key = _PATH_KEY.get(tool_name)
    if key is None:
        return False
    raw = tool_input.get(key)
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        return False
    pattern_key = _PATTERN_KEY.get(tool_name)
    if pattern_key is not None and not _pattern_ok(tool_input.get(pattern_key)):
        return False
    return any(_inside(repo, raw) for repo in repo_paths)
```

- [ ] **Step 7: Implement `src/switchboard/orchestrator/tools.py`**

```python
"""The orchestrator's closed tool list: thin calls into RunManager and Core.

There is deliberately no tool that answers a question: permission, approval,
decision and failure questions go from core to the user only.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool

from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import NotFound
from switchboard.core.snapshot import status_snapshot
from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator.policy import MCP_PREFIX, SERVER_NAME

ToolResult = dict[str, Any]
SendToUser = Callable[[str], Awaitable[None]]
LIVE_RUN_STATUSES = ("starting", "running", "waiting", "failed")


def _ok(data: Any) -> ToolResult:
    text = data if isinstance(data, str) else json.dumps(data, sort_keys=True)
    return {"content": [{"type": "text", "text": text}]}


def _error(message: str) -> ToolResult:
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_STR = {"type": "string"}

TOOL_SPECS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "status",
        "Snapshot of the queue, drafts, runs and pending questions.",
        _schema({}, []),
    ),
    (
        "create_task",
        "Create a task in a configured repo (alias). It stays a draft unless "
        "queue or start is true; start runs it now if capacity allows.",
        _schema(
            {
                "title": _STR,
                "body": _STR,
                "repo": _STR,
                "runtime": {"type": "string", "enum": ["claude"]},
                "queue": {"type": "boolean"},
                "start": {"type": "boolean"},
            },
            ["title", "body", "repo"],
        ),
    ),
    (
        "reorder_queue",
        "Put these queued task ids first, in this order; the rest keep their order.",
        _schema({"task_ids": {"type": "array", "items": _STR}}, ["task_ids"]),
    ),
    (
        "start_run",
        "Start a draft or queued task now if capacity allows, else queue it.",
        _schema({"task_id": _STR}, ["task_id"]),
    ),
    (
        "send_to_run",
        "Send a follow-up or steering message to a run. mode=interrupt stops "
        "its current turn first.",
        _schema(
            {
                "run_id": _STR,
                "text": _STR,
                "mode": {"type": "string", "enum": ["queue", "interrupt"]},
            },
            ["run_id", "text"],
        ),
    ),
    (
        "interrupt_run",
        "Stop a running run's current turn; the session stays open.",
        _schema({"run_id": _STR}, ["run_id"]),
    ),
    ("stop_run", "End a run for good.", _schema({"run_id": _STR}, ["run_id"])),
    (
        "close_task",
        "Close a task as done or cancelled: stops its runs, releases its worktree.",
        _schema(
            {
                "task_id": _STR,
                "status": {"type": "string", "enum": ["done", "cancelled"]},
            },
            ["task_id", "status"],
        ),
    ),
    (
        "reply_to_user",
        "Send a short plain-text message to the user's phone. The only way the "
        "user sees anything you say.",
        _schema({"text": _STR}, ["text"]),
    ),
]


class OrchestratorTools:
    def __init__(self, manager: RunManager, send_to_user: SendToUser) -> None:
        self.manager = manager
        self.core = manager.core
        self.send_to_user = send_to_user

    async def status(self, args: dict[str, Any]) -> ToolResult:
        return _ok(status_snapshot(self.core))

    async def create_task(self, args: dict[str, Any]) -> ToolResult:
        repo = args["repo"]
        runtime = args.get("runtime", "claude")
        if runtime != "claude":
            return _error("only the claude runtime is available")
        try:
            self.manager.config.repo(repo)
        except KeyError:
            known = ", ".join(r.alias for r in self.manager.config.repos)
            return _error(f"unknown repo {repo!r}; configured repos: {known}")
        if reason := self.manager.unavailable_reason(runtime):
            return _error(reason)
        start = bool(args.get("start", False))
        task = self.core.create_task(
            args["title"],
            repo,
            body=args.get("body", ""),
            runtime=runtime,
            queued=bool(args.get("queue", False)) and not start,
        )
        if not start:
            return _ok({"task_id": task.id, "status": task.status})
        return await self._start(task.id)

    async def _start(self, task_id: str) -> ToolResult:
        try:
            run = await self.manager.start_task(task_id)
        except WorktreeError as exc:
            return _error(f"task {task_id} could not start: {exc}")
        status = self.core.get_task(task_id).status
        if run is None:
            return _ok(
                {
                    "task_id": task_id,
                    "status": status,
                    "note": "no free capacity; it starts when a slot frees",
                }
            )
        return _ok(
            {
                "task_id": task_id,
                "status": status,
                "run_id": run.id,
                "run_status": run.status,
            }
        )

    async def reorder_queue(self, args: dict[str, Any]) -> ToolResult:
        try:
            self.core.reorder_queue(list(args["task_ids"]))
        except NotFound as exc:
            return _error(f"no task {exc}")
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"queue": status_snapshot(self.core)["queue"]})

    async def start_run(self, args: dict[str, Any]) -> ToolResult:
        task_id = args["task_id"]
        try:
            task = self.core.get_task(task_id)
        except NotFound:
            return _error(f"no task {task_id}")
        if task.status in ("done", "cancelled"):
            return _error(f"task {task_id} is {task.status}")
        for run in self.core.list_runs(task_id=task_id):
            if run.status in LIVE_RUN_STATUSES:
                return _error(f"task {task_id} already has run {run.id} ({run.status})")
            if run.status == "idle":
                return _error(
                    f"task {task_id} has idle run {run.id}; "
                    "use send_to_run to follow up"
                )
        if reason := self.manager.unavailable_reason(task.default_runtime):
            return _error(reason)
        return await self._start(task_id)

    async def send_to_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = args["run_id"]
        try:
            await self.manager.send(
                run_id, args["text"], args.get("mode", "queue"), source="orchestrator"
            )
        except NotFound:
            return _error(f"no run {run_id}")
        except RunClosed:
            return _error(f"run {run_id} is closed")
        return _ok({"run_id": run_id, "status": self.core.get_run(run_id).status})

    async def interrupt_run(self, args: dict[str, Any]) -> ToolResult:
        run_id = args["run_id"]
        try:
            await self.manager.interrupt(run_id)
        except NotFound:
            return _error(f"no run {run_id}")
        except RunClosed:
            return _error(f"run {run_id} is not running")
        return _ok({"run_id": run_id, "interrupted": True})

    async def stop_run(self, args: dict[str, Any]) -> ToolResult:
        try:
            run = await self.manager.stop(args["run_id"])
        except NotFound:
            return _error(f"no run {args['run_id']}")
        return _ok({"run_id": run.id, "status": run.status})

    async def close_task(self, args: dict[str, Any]) -> ToolResult:
        task_id, status = args["task_id"], args["status"]
        if status not in ("done", "cancelled"):
            return _error("status must be done or cancelled")
        try:
            task = await self.manager.close_task(task_id, status)
        except NotFound:
            return _error(f"no task {task_id}")
        except WorktreeError as exc:
            return _error(f"task {task_id} could not release its worktree: {exc}")
        return _ok({"task_id": task.id, "status": task.status})

    async def reply_to_user(self, args: dict[str, Any]) -> ToolResult:
        text = str(args.get("text", "")).strip()
        if not text:
            return _error("text is empty")
        await self.send_to_user(text)
        return _ok("sent")


def build_server(tools: OrchestratorTools) -> McpSdkServerConfig:
    return create_sdk_mcp_server(
        SERVER_NAME,
        tools=[
            tool(name, description, schema)(getattr(tools, name))
            for name, description, schema in TOOL_SPECS
        ],
    )


def allowed_tool_names() -> list[str]:
    return [f"{MCP_PREFIX}{name}" for name, _, _ in TOOL_SPECS]
```

- [ ] **Step 8: Run the tests to verify they pass**

Run: `uv run pytest tests/test_orchestrator_policy.py tests/test_orchestrator_tools.py -v && uv run pytest -q && uv run ruff check .`
Expected: 2 + 9 PASS; full suite `228 passed, 1 deselected` (the M1 `send` tests still see `[operator] …`); ruff clean.

- [ ] **Step 9: Commit**

```bash
git add switchboard/src/switchboard/orchestrator switchboard/src/switchboard/core/runs.py switchboard/tests/test_orchestrator_policy.py switchboard/tests/test_orchestrator_tools.py
git commit -m "feat(switchboard): orchestrator tools and permission boundary

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: Orchestrator wake loop and session lifecycle

**Files:**
- Create: `switchboard/src/switchboard/orchestrator/agent.py`
- Test: `switchboard/tests/test_orchestrator.py`

**Interfaces:**
- Consumes: `Core.get_kv/set_kv`, `Core.record_event` (Task 2); `status_snapshot` (Task 4); `Core.get_run/get_task/get_question/events_for`; RunManager listener events `("run_idle", {"run_id"})`, `("task_start_failed", {"task_id", "error"})`, `("question", {"question_id"})`; the idle summary is the `summary` field of the last `run.status` event with `status == "idle"`.
- Produces in `orchestrator/agent.py`:
  - `SESSION_KEY = "orchestrator.session_id"`, `WAKE_TIMEOUT_SECONDS = 600.0`, `RESET_NOTE: str`
  - `@dataclass(frozen=True) class BrainReply: session_id: str | None; is_error: bool; text: str`
  - `class OrchestratorBrain(Protocol)`: `async open(session_id: str | None) -> None`, `async ask(prompt: str) -> BrainReply`, `async close() -> None`
  - `@dataclass(frozen=True) class WakeEvent: kind: str; text: str`
  - `class Orchestrator(core: Core, brain: OrchestratorBrain, *, warn_user: Callable[[str], Awaitable[None]], wake_timeout: float = WAKE_TIMEOUT_SECONDS)` with `queue: asyncio.Queue[WakeEvent]`, `submit(event) -> None`, `async user_message(text: str) -> None`, `async listener(kind: str, data: dict[str, Any]) -> None` (never raises), `async handle(event: WakeEvent) -> None`, `async run_forever() -> None`, `async reset(reason: str) -> None`, `async close() -> None`
  - Prompt format: `"[<kind>] <text>\n\nStatus snapshot:\n<json>"`; after a reset the prompt is prefixed with `RESET_NOTE`.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. The session id is not persisted → every restart starts a fresh orchestrator with no memory of the chat.
2. One transient CLI crash resets the session (too eager) — or errors never reset it (a poisoned session loops forever).
3. A wake that never returns blocks every later event (Review Focus 5).
4. A reset happens silently: I am not told the orchestrator lost its context.
5. The event that triggered the reset is lost without telling me.
6. A listener error (unknown id, deleted row) propagates into `RunManager` and breaks a question or a turn.
7. An exception in one wake kills `run_forever`.
8. Events are processed out of order or concurrently.

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_orchestrator.py`

```python
"""Orchestrator wake loop with a scripted brain at the model boundary.

Failure modes pinned here: session id not persisted; reset too eager or never;
a hung wake blocks the queue; a silent reset; a dropped event not reported;
listener errors escaping; run_forever dying; out-of-order processing.
"""

import asyncio

import pytest

from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.agent import (
    RESET_NOTE,
    SESSION_KEY,
    BrainReply,
    Orchestrator,
    WakeEvent,
)

HANG = "hang"


class FakeBrain:
    def __init__(self, replies=None) -> None:
        self.opened: list[str | None] = []
        self.prompts: list[str] = []
        self.closed = 0
        self.replies = list(replies or [])  # BrainReply | Exception | HANG

    async def open(self, session_id):
        self.opened.append(session_id)

    async def ask(self, prompt):
        self.prompts.append(prompt)
        item = self.replies.pop(0) if self.replies else BrainReply("s-1", False, "ok")
        if item == HANG:
            await asyncio.Event().wait()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self):
        self.closed += 1


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def make(core: Core, brain: FakeBrain, **kw) -> tuple[Orchestrator, list[str]]:
    warnings: list[str] = []

    async def warn(text: str) -> None:
        warnings.append(text)

    return Orchestrator(core, brain, warn_user=warn, **kw), warnings


async def test_wake_opens_a_session_and_persists_its_id(core) -> None:
    brain = FakeBrain([BrainReply("s-9", False, "ok")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("user_message", "The user wrote:\nhi"))
    assert brain.opened == [None]
    assert brain.prompts[0].startswith("[user_message] The user wrote:\nhi\n\n")
    assert "Status snapshot:" in brain.prompts[0]
    assert '"pending_questions": []' in brain.prompts[0]
    assert core.get_kv(SESSION_KEY) == "s-9" and warnings == []


async def test_resumes_the_persisted_session_once(core) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    brain = FakeBrain()
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    await orch.handle(WakeEvent("user_message", "y"))
    assert brain.opened == ["s-old"]


async def test_one_error_is_retried_without_a_reset(core) -> None:
    brain = FakeBrain([RuntimeError("cli crashed"), BrainReply("s-1", False, "ok")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    assert len(brain.prompts) == 2 and brain.prompts[0] == brain.prompts[1]
    assert brain.opened == [None, None]  # reopened after the crash
    assert warnings == []
    assert core.events_for("orchestrator", "orchestrator") == []


async def test_two_errors_reset_the_session_and_warn(core) -> None:
    core.set_kv(SESSION_KEY, "s-old")
    brain = FakeBrain(
        [
            BrainReply("s-old", True, "API error"),
            RuntimeError("again"),
            BrainReply("s-new", False, "ok"),
        ]
    )
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("run_idle", "Run r_1 finished"))
    assert brain.opened == ["s-old", None]
    assert brain.prompts[2].startswith(RESET_NOTE + "[run_idle] Run r_1 finished")
    assert core.get_kv(SESSION_KEY) == "s-new"
    [event] = core.events_for("orchestrator", "orchestrator")
    assert event["kind"] == "orchestrator.session_reset"
    assert len(warnings) == 1 and "reset" in warnings[0]


async def test_hung_wake_times_out_and_resets(core) -> None:
    brain = FakeBrain([HANG, HANG, BrainReply("s-2", False, "ok")])
    orch, warnings = make(core, brain, wake_timeout=0.05)
    await asyncio.wait_for(orch.handle(WakeEvent("user_message", "x")), 5)
    assert len(brain.prompts) == 3 and brain.closed == 3
    assert len(warnings) == 1 and core.get_kv(SESSION_KEY) == "s-2"


async def test_event_is_reported_dropped_when_the_reset_fails_too(core) -> None:
    brain = FakeBrain([RuntimeError("1"), RuntimeError("2"), RuntimeError("3")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("run_idle", "x"))
    assert len(warnings) == 2 and "dropped" in warnings[1]


async def test_listener_describes_events_and_never_raises(core) -> None:
    task = core.create_task("Fix readme", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    core.set_run_status(run.id, "idle", summary="Updated README.md")
    orch, _ = make(core, FakeBrain())
    await orch.listener("run_idle", {"run_id": run.id})
    await orch.listener("task_start_failed", {"task_id": task.id, "error": "no tree"})
    q = core.raise_question(run.id, "decision", {"questions": []})
    await orch.listener("question", {"question_id": q.id})
    await orch.listener("question", {"question_id": "q_missing"})
    await orch.listener("run_idle", {})
    await orch.listener("something_else", {})
    events = [orch.queue.get_nowait() for _ in range(orch.queue.qsize())]
    assert [e.kind for e in events] == ["run_idle", "task_start_failed", "question"]
    assert "Updated README.md" in events[0].text and "Fix readme" in events[0].text
    assert "no tree" in events[1].text
    assert q.id in events[2].text and "sent to the user directly" in events[2].text


async def test_run_forever_keeps_order_and_survives_a_failing_wake(
    core, monkeypatch
) -> None:
    brain = FakeBrain()
    orch, _ = make(core, brain)
    real_handle = orch.handle
    calls = []

    async def flaky(event):
        calls.append(event.text)
        if len(calls) == 1:
            raise RuntimeError("wake failed")
        await real_handle(event)

    monkeypatch.setattr(orch, "handle", flaky)
    loop_task = asyncio.create_task(orch.run_forever())
    for text in ("one", "two", "three"):
        await orch.user_message(text)
    for _ in range(200):
        if len(brain.prompts) == 2:
            break
        await asyncio.sleep(0.01)
    loop_task.cancel()
    assert [p.split("\n")[1] for p in brain.prompts] == ["two", "three"]
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_orchestrator.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.orchestrator.agent'`

- [ ] **Step 4: Implement `src/switchboard/orchestrator/agent.py`**

```python
"""The orchestrator: one model session woken by one event at a time.

The model boundary is the OrchestratorBrain protocol (ClaudeBrain in
production, a scripted fake in tests). Everything the orchestrator knows comes
from core, so its session can be reset and re-seeded at any time.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from switchboard.core.service import Core
from switchboard.core.snapshot import status_snapshot

log = logging.getLogger(__name__)

SESSION_KEY = "orchestrator.session_id"
WAKE_TIMEOUT_SECONDS = 600.0
RESET_NOTE = (
    "Your previous session was reset after errors. Everything you need is in "
    "the status snapshot below.\n\n"
)


@dataclass(frozen=True)
class BrainReply:
    session_id: str | None
    is_error: bool
    text: str


class OrchestratorBrain(Protocol):
    async def open(self, session_id: str | None) -> None: ...
    async def ask(self, prompt: str) -> BrainReply: ...
    async def close(self) -> None: ...


@dataclass(frozen=True)
class WakeEvent:
    kind: str  # user_message | run_idle | task_start_failed | question
    text: str


class Orchestrator:
    def __init__(
        self,
        core: Core,
        brain: OrchestratorBrain,
        *,
        warn_user: Callable[[str], Awaitable[None]],
        wake_timeout: float = WAKE_TIMEOUT_SECONDS,
    ) -> None:
        self.core = core
        self.brain = brain
        self.warn_user = warn_user
        self.wake_timeout = wake_timeout
        self.queue: asyncio.Queue[WakeEvent] = asyncio.Queue()
        self._open = False

    # --- inputs ----------------------------------------------------------

    def submit(self, event: WakeEvent) -> None:
        self.queue.put_nowait(event)

    async def user_message(self, text: str) -> None:
        self.submit(WakeEvent("user_message", f"The user wrote:\n{text}"))

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener. Never raises: it runs inside core callbacks."""
        try:
            event = self._describe(kind, data)
        except Exception:
            log.exception("orchestrator could not describe %s %s", kind, data)
            return
        if event is not None:
            self.submit(event)

    def _describe(self, kind: str, data: dict[str, Any]) -> WakeEvent | None:
        if kind == "run_idle":
            run = self.core.get_run(data["run_id"])
            task = self.core.get_task(run.task_id)
            return WakeEvent(
                "run_idle",
                f"Run {run.id} of task {task.id} ({task.title!r}) finished its turn "
                f"and is idle. Its summary:\n{self._idle_summary(run.id)}",
            )
        if kind == "task_start_failed":
            task = self.core.get_task(data["task_id"])
            return WakeEvent(
                "task_start_failed",
                f"Task {task.id} ({task.title!r}) could not start and is a draft "
                f"again: {data.get('error', '')}",
            )
        if kind == "question":
            q = self.core.get_question(data["question_id"])
            run = self.core.get_run(q.run_id)
            task = self.core.get_task(run.task_id)
            return WakeEvent(
                "question",
                f"A {q.kind} question {q.id} from run {run.id} (task {task.title!r}) "
                "was sent to the user directly. You cannot answer it; do not relay "
                "it again.",
            )
        return None

    def _idle_summary(self, run_id: str) -> str:
        for event in reversed(self.core.events_for("run", run_id)):
            if event["kind"] == "run.status" and event.get("status") == "idle":
                return str(event.get("summary", ""))[:1500]
        return ""

    # --- the loop --------------------------------------------------------

    def _prompt(self, event: WakeEvent) -> str:
        snapshot = json.dumps(status_snapshot(self.core), sort_keys=True)
        return f"[{event.kind}] {event.text}\n\nStatus snapshot:\n{snapshot}"

    async def run_forever(self) -> None:
        while True:
            event = await self.queue.get()
            try:
                await self.handle(event)
            except Exception:
                log.exception("orchestrator wake for %s failed", event.kind)

    async def handle(self, event: WakeEvent) -> None:
        prompt = self._prompt(event)
        if await self._attempt(prompt) or await self._attempt(prompt):
            return
        await self.reset("two consecutive errors")
        if not await self._attempt(RESET_NOTE + self._prompt(event)):
            await self._warn(
                f"The orchestrator could not handle a {event.kind} event; it was "
                "dropped. Questions still reach you directly."
            )

    async def _attempt(self, prompt: str) -> bool:
        try:
            async with asyncio.timeout(self.wake_timeout):
                if not self._open:
                    await self.brain.open(self.core.get_kv(SESSION_KEY))
                    self._open = True
                reply = await self.brain.ask(prompt)
        except Exception:
            log.exception("orchestrator wake failed")
            await self._close_brain()
            return False
        if reply.session_id:
            self.core.set_kv(SESSION_KEY, reply.session_id)
        if reply.is_error:
            log.warning("orchestrator turn ended in error: %s", reply.text[:500])
            return False
        return True

    async def reset(self, reason: str) -> None:
        await self._close_brain()
        self.core.set_kv(SESSION_KEY, None)
        self.core.record_event(
            "orchestrator", "orchestrator", "orchestrator.session_reset", reason=reason
        )
        await self._warn(
            f"Orchestrator session was reset ({reason}). It restarts from the "
            "current status; questions still reach you directly."
        )

    async def close(self) -> None:
        await self._close_brain()

    async def _close_brain(self) -> None:
        self._open = False
        try:
            await self.brain.close()
        except Exception:
            log.exception("closing the orchestrator session failed")

    async def _warn(self, text: str) -> None:
        try:
            await self.warn_user(text)
        except Exception:
            log.exception("could not warn the user")
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_orchestrator.py -v && uv run pytest -q && uv run ruff check .`
Expected: 8 PASS; full suite `236 passed, 1 deselected`; ruff clean.

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/orchestrator/agent.py switchboard/tests/test_orchestrator.py
git commit -m "feat(switchboard): orchestrator wake loop with timeout, retry and session reset

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Claude Agent SDK brain and system prompt

**Files:**
- Create: `switchboard/src/switchboard/orchestrator/prompt.py`, `switchboard/src/switchboard/orchestrator/claude_brain.py`
- Test: `switchboard/tests/test_claude_brain.py`

**Interfaces:**
- Consumes: `BrainReply` (Task 9); `orchestrator_allows`, `READ_ONLY_TOOLS`, `SERVER_NAME` (Task 8); `allowed_tool_names()` (Task 8); `sandbox_settings` (Task 7); `RepoConfig`, `SandboxConfig`, `TELEGRAM_TOKEN_ENV` (Task 1); claude-agent-sdk 0.2.162 `ClaudeAgentOptions` fields `model, cwd, cli_path, env, system_prompt, tools, allowed_tools, mcp_servers, strict_mcp_config, setting_sources, permission_mode, can_use_tool, sandbox, resume`; `ClaudeSDKClient(options=...)` with `connect()`, `query(prompt)`, `receive_response()` (yields until and including the `ResultMessage`), `disconnect()`; `ResultMessage.session_id/is_error/result`; `PermissionResultAllow()`, `PermissionResultDeny(message=...)`.
- Produces:
  - `system_prompt(repos: list[RepoConfig]) -> str` in `orchestrator/prompt.py`
  - `class ClaudeBrain` (implements `OrchestratorBrain`): `ClaudeBrain(*, model: str, config_dir: Path, cwd: Path, server: McpSdkServerConfig, allowed_tools: list[str], repos: list[RepoConfig], cli_path: Path | None = None, sandbox: SandboxConfig | None = None, client_factory: Callable[..., Any] = ClaudeSDKClient)`, `options(session_id: str | None) -> ClaudeAgentOptions`, `open`, `ask`, `close`.

Why `allowed_tools` lists only the MCP tools: the SDK auto-approves every `allowed_tools` entry before `can_use_tool` runs (`ClaudeAgentOptions.can_use_tool` docstring and `CanUseToolShadowedWarning` in `claude_agent_sdk/types.py`). Listing `Read`/`Glob`/`Grep` there would bypass the repo containment check, so they are made available through `tools=[...]` (the only built-in tools that exist in the session) and gated by `can_use_tool`. `setting_sources=[]` keeps allow rules from user or project settings from shadowing the callback the same way.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. `Read`/`Glob`/`Grep` in `allowed_tools` → auto-approved, containment bypassed.
2. Built-in tools not restricted → Bash/Edit/Write exist and are only one misconfigured rule away.
3. User or project settings loaded → their allow rules shadow `can_use_tool`.
4. The session id of a stale session is resumed forever (`resume` wrong).
5. The stream ends without a `ResultMessage` (CLI exit) and `ask` hangs or returns success.
6. `ask` before `open`, or `close` twice, raises and wedges the loop.
7. The orchestrator CLI inherits the bot token.

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_claude_brain.py`

```python
"""ClaudeBrain against a fake ClaudeSDKClient.

Failure modes pinned here: read tools auto-approved; unrestricted built-in
tools; settings shadowing can_use_tool; wrong resume; a stream without a
result; ask before open / double close; the bot token inherited.
"""

from pathlib import Path
from typing import ClassVar

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolPermissionContext,
)

from switchboard.config import RepoConfig, SandboxConfig
from switchboard.orchestrator.claude_brain import ClaudeBrain
from switchboard.orchestrator.tools import allowed_tool_names


class FakeClient:
    instances: ClassVar[list["FakeClient"]] = []
    script: ClassVar[list] = []

    def __init__(self, options):
        self.options = options
        self.queries: list[str] = []
        self.connected = False
        self.disconnects = 0
        FakeClient.instances.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.disconnects += 1

    async def query(self, prompt):
        self.queries.append(prompt)

    async def receive_response(self):
        for msg in FakeClient.script:
            yield msg


def result(**kw) -> ResultMessage:
    base = dict(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="orch-1", result="done",
    )  # fmt: skip
    base.update(kw)
    return ResultMessage(**base)


@pytest.fixture
def brain(tmp_path) -> ClaudeBrain:
    FakeClient.instances.clear()
    FakeClient.script = []
    repo = tmp_path / "repo"
    repo.mkdir()
    return ClaudeBrain(
        model="claude-opus-5-5",
        config_dir=tmp_path / "acct",
        cwd=tmp_path / "wt" / "_orchestrator",
        server={"type": "sdk", "name": "switchboard", "instance": None},
        allowed_tools=allowed_tool_names(),
        repos=[RepoConfig(alias="app", path=repo)],
        cli_path=Path("/usr/local/libexec/switchboard/worker-cli"),
        sandbox=SandboxConfig(),
        client_factory=FakeClient,
    )


def test_options_restrict_tools_and_settings(brain, tmp_path) -> None:
    options = brain.options("orch-0")
    assert options.tools == ["Read", "Glob", "Grep"]
    assert options.allowed_tools == allowed_tool_names()
    assert not {"Read", "Glob", "Grep"} & set(options.allowed_tools)
    assert list(options.mcp_servers) == ["switchboard"]
    assert options.strict_mcp_config is True and options.setting_sources == []
    assert options.permission_mode == "default" and options.can_use_tool is not None
    assert options.resume == "orch-0" and options.model == "claude-opus-5-5"
    assert options.cwd == tmp_path / "wt" / "_orchestrator"
    assert options.cli_path == Path("/usr/local/libexec/switchboard/worker-cli")
    assert options.env == {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "acct"),
        "SWITCHBOARD_TELEGRAM_TOKEN": "",
    }
    assert options.sandbox["enabled"] is True
    assert options.sandbox["autoAllowBashIfSandboxed"] is False
    assert "reply_to_user" in options.system_prompt
    assert f"app = {tmp_path / 'repo'}" in options.system_prompt
    assert brain.options(None).resume is None


async def test_open_creates_cwd_and_connects(brain, tmp_path) -> None:
    await brain.open("orch-0")
    client = FakeClient.instances[0]
    assert client.connected and client.options.resume == "orch-0"
    assert (tmp_path / "wt" / "_orchestrator").is_dir()


async def test_ask_returns_the_result(brain) -> None:
    FakeClient.script = [
        AssistantMessage(content=[TextBlock(text="thinking")], model="m"),
        result(session_id="orch-2", result="replied"),
    ]
    await brain.open(None)
    reply = await brain.ask("[user_message] hi")
    assert (reply.session_id, reply.is_error) == ("orch-2", False)
    assert reply.text == "replied"
    assert FakeClient.instances[0].queries == ["[user_message] hi"]
    FakeClient.script = [result(is_error=True, result="API Error: 529")]
    assert (await brain.ask("again")).is_error is True


async def test_stream_without_a_result_raises(brain) -> None:
    FakeClient.script = [AssistantMessage(content=[TextBlock(text="x")], model="m")]
    await brain.open(None)
    with pytest.raises(RuntimeError, match="without a result"):
        await brain.ask("hi")


async def test_ask_before_open_and_double_close(brain) -> None:
    with pytest.raises(RuntimeError, match="not open"):
        await brain.ask("hi")
    await brain.open(None)
    await brain.close()
    await brain.close()
    assert FakeClient.instances[0].disconnects == 1


async def test_can_use_tool_enforces_the_boundary(brain, tmp_path) -> None:
    ctx = ToolPermissionContext()
    inside = str(tmp_path / "repo" / "README.md")
    allowed = await brain._can_use_tool("Read", {"file_path": inside}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    for name, tool_input in (
        ("Bash", {"command": "cat /etc/passwd"}),
        ("Read", {"file_path": str(tmp_path / "acct" / ".credentials.json")}),
        ("Write", {"file_path": inside, "content": "x"}),
    ):
        denied = await brain._can_use_tool(name, tool_input, ctx)
        assert isinstance(denied, PermissionResultDeny)
        assert "configured repos" in denied.message
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_claude_brain.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.orchestrator.claude_brain'`

- [ ] **Step 4: Implement `src/switchboard/orchestrator/prompt.py`**

```python
"""The orchestrator's system prompt: short and stable, so it caches."""

from switchboard.config import RepoConfig

_PROMPT = """\
You are the Switchboard orchestrator. You coordinate coding agents ("runs") for \
one user, who reads you on a phone.

Every message you receive is one event from Switchboard plus a JSON status \
snapshot. The snapshot is the truth; your memory of earlier turns may be stale.

Your tools (mcp__switchboard__*): status, create_task, reorder_queue, start_run, \
send_to_run, interrupt_run, stop_run, close_task, reply_to_user. You may also use \
Read, Glob and Grep with absolute paths inside the repositories listed below.

Rules:
- The user sees only what you send with reply_to_user. Keep it short: a few \
plain lines, no tables, no Markdown formatting.
- Permission, approval, decision and failure questions go to the user directly \
from Switchboard. You cannot answer, change or withhold them, and you must never \
claim that you did. When told one was sent, do not repeat it.
- Create tasks only when the user asks for work, in a repository listed below. \
Start a task only if the user wants it started now; otherwise leave it a draft \
or queue it.
- For a follow-up on a task that has an idle run, use send_to_run, not a new task.
- When a run goes idle, tell the user in one or two sentences what it did; if \
the queue is empty, ask what is next.
- Stop runs or close tasks only when the user asks.
- If a tool returns an error, tell the user plainly; retry at most once.

Repositories (alias = path):
"""


def system_prompt(repos: list[RepoConfig]) -> str:
    lines = [f"- {r.alias} = {r.path}" for r in repos] or ["- (none configured)"]
    return _PROMPT + "\n".join(lines) + "\n"
```

- [ ] **Step 5: Implement `src/switchboard/orchestrator/claude_brain.py`**

```python
"""The orchestrator's model session: one ClaudeSDKClient, closed tool list."""

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    McpSdkServerConfig,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
)

from switchboard.config import TELEGRAM_TOKEN_ENV, RepoConfig, SandboxConfig
from switchboard.orchestrator.agent import BrainReply
from switchboard.orchestrator.policy import (
    READ_ONLY_TOOLS,
    SERVER_NAME,
    orchestrator_allows,
)
from switchboard.orchestrator.prompt import system_prompt
from switchboard.runtimes.sandbox import sandbox_settings

DENIED = (
    "The orchestrator may only read configured repos (absolute paths) and use "
    "its switchboard tools."
)


class ClaudeBrain:
    def __init__(
        self,
        *,
        model: str,
        config_dir: Path,
        cwd: Path,
        server: McpSdkServerConfig,
        allowed_tools: list[str],
        repos: list[RepoConfig],
        cli_path: Path | None = None,
        sandbox: SandboxConfig | None = None,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
    ) -> None:
        self.model = model
        self.config_dir = config_dir
        self.cwd = cwd
        self.server = server
        self.allowed_tools = allowed_tools
        self.repos = repos
        self.cli_path = cli_path
        self.sandbox = sandbox
        self.client_factory = client_factory
        self._client: Any = None

    def options(self, session_id: str | None) -> ClaudeAgentOptions:
        return ClaudeAgentOptions(
            model=self.model,
            cwd=self.cwd,
            # Same wrapper as workers: the account's config dir belongs to
            # worker_user, and the orchestrator never runs as the daemon user.
            cli_path=self.cli_path,
            env={"CLAUDE_CONFIG_DIR": str(self.config_dir), TELEGRAM_TOKEN_ENV: ""},
            system_prompt=system_prompt(self.repos),
            # The only built-in tools that exist in this session.
            tools=list(READ_ONLY_TOOLS),
            # Only the MCP tools skip can_use_tool: an allowed_tools entry is
            # approved before the callback runs, so Read/Glob/Grep stay out.
            allowed_tools=list(self.allowed_tools),
            mcp_servers={SERVER_NAME: self.server},
            strict_mcp_config=True,
            # No filesystem settings: their allow rules would shadow can_use_tool.
            setting_sources=[],
            permission_mode="default",
            can_use_tool=self._can_use_tool,
            sandbox=(
                sandbox_settings(self.sandbox) if self.sandbox is not None else None
            ),
            resume=session_id,
        )

    async def open(self, session_id: str | None) -> None:
        self.cwd.mkdir(parents=True, exist_ok=True)
        client = self.client_factory(options=self.options(session_id))
        await client.connect()
        self._client = client

    async def ask(self, prompt: str) -> BrainReply:
        if self._client is None:
            raise RuntimeError("orchestrator session is not open")
        await self._client.query(prompt)
        async for msg in self._client.receive_response():
            if isinstance(msg, ResultMessage):
                return BrainReply(
                    session_id=msg.session_id,
                    is_error=msg.is_error,
                    text=msg.result or "",
                )
        raise RuntimeError("orchestrator stream ended without a result")

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()

    async def _can_use_tool(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        if orchestrator_allows(tool_name, tool_input, [r.path for r in self.repos]):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `uv run pytest tests/test_claude_brain.py -v && uv run pytest -q && uv run ruff check .`
Expected: 6 PASS; full suite `242 passed, 1 deselected`; ruff clean.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/orchestrator/prompt.py switchboard/src/switchboard/orchestrator/claude_brain.py switchboard/tests/test_claude_brain.py
git commit -m "feat(switchboard): Claude Agent SDK brain for the orchestrator

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 11: App wiring, Unix-socket serving and `/api/chat`

**Files:**
- Create: `switchboard/src/switchboard/web/serve.py`
- Modify: `switchboard/src/switchboard/app.py` (whole file), `switchboard/src/switchboard/web/api.py:1-41` (imports, `ChatBody`, `api_router` signature) plus a new route, `switchboard/src/switchboard/cli.py:32-39` (`serve` branch)
- Test: `switchboard/tests/test_serve.py`, `switchboard/tests/test_app.py`

**Interfaces:**
- Consumes: `TelegramApi` (Task 3), `TelegramChannel(manager, api, *, chat_id, base_url, on_user_text, min_interval)` with `.listener`, `.send_to_user`, `.poll_loop`, `.send_loop`, `.on_user_text` (Tasks 5–6); `Orchestrator(core, brain, *, warn_user)` with `.listener`, `.user_message`, `.run_forever`, `.close` and `OrchestratorBrain` (Task 9); `OrchestratorTools(manager, send_to_user)`, `build_server`, `allowed_tool_names` (Task 8); `ClaudeBrain(...)` (Task 10); `pop_telegram_token`, `Settings.orchestrator_on/.orchestrator_dir/.base_url`, `Config.orchestrator_account_config()` (Task 1); `Core.record_message` (Task 2); uvicorn 0.41.0 `Server(Config(app, ...)).run(sockets=[sock])` (with `sockets`, uvicorn calls `loop.create_server(sock=...)` and never chmods; its own `uds=` path chmods the socket to 0666).
- Produces:
  - `build(config: Config, runtimes: dict[str, Any] | None = None, *, telegram_api: TelegramApi | None = None, brain_factory: Callable[[OrchestratorTools], OrchestratorBrain] | None = None, environ: MutableMapping[str, str] | None = None, telegram_min_interval: float = 1.0) -> tuple[FastAPI, RunManager]`; `app.state.telegram: TelegramChannel | None`, `app.state.orchestrator: Orchestrator | None`. Raises `RuntimeError` when `telegram_chat_id` is set and neither a token nor `telegram_api` is given.
  - `bind_unix_socket(path: Path) -> socket.socket`, `serve(app: Any, settings: Settings) -> None`, `MAX_SOCKET_PATH = 100` in `web/serve.py`
  - `api_router(manager: RunManager, *, chat: Callable[[str], Awaitable[None]] | None = None) -> APIRouter`; route `POST /api/chat` body `{"text": str}` → 202 `{"status": "queued"}`, 409 when the orchestrator is off, 422 for empty text.

- [ ] **Step 1: Write down the failure modes** (module docstrings of the test files)
1. uvicorn's `uds=` path chmods the socket 0666 (Review Focus 3); a socket created with the default umask is briefly group/world-connectable.
2. A stale socket left by a crash (`EADDRINUSE`) stops the restart.
3. `bind_socket` pointing at a regular file deletes it; a socket in a group/world-accessible directory is reachable by the worker user.
4. A path over the `sun_path` limit (104 bytes on macOS, 108 on Linux) fails with an obscure `OSError`.
5. Telegram configured without a token → the daemon starts and polls with an empty token forever.
6. The token stays in `os.environ` and is inherited by every agent CLI.
7. Shutdown leaves the poll loop, the send loop or the orchestrator session running (hangs `systemctl stop`).
8. `/api/chat` with the orchestrator off returns 500 or drops the text silently.

- [ ] **Step 2: Write the failing socket tests** `switchboard/tests/test_serve.py`

```python
"""Serving on an owner-only Unix socket.

Failure modes pinned here: a 0666 socket; a stale socket after a crash; a
non-socket file or loose directory; an over-long path; the app not reachable
over the socket.
"""

import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.serve import bind_unix_socket, serve

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def sock_dir():
    # AF_UNIX paths are limited to 104 bytes on macOS; tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="sb", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_socket_is_owner_only(sock_dir) -> None:
    path = sock_dir / "run" / "sb.sock"
    sock = bind_unix_socket(path)
    try:
        assert stat.S_ISSOCK(path.stat().st_mode)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    finally:
        sock.close()


def test_stale_socket_is_replaced(sock_dir) -> None:
    path = sock_dir / "sb.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()  # the file stays behind, as after a crash
    sock = bind_unix_socket(path)
    sock.close()


def test_refuses_regular_file_and_loose_directory(sock_dir) -> None:
    path = sock_dir / "sb.sock"
    path.write_text("not a socket")
    with pytest.raises(FileExistsError):
        bind_unix_socket(path)
    assert path.read_text() == "not a socket"
    loose = sock_dir / "loose"
    loose.mkdir()
    loose.chmod(0o755)
    with pytest.raises(PermissionError, match="0700"):
        bind_unix_socket(loose / "sb.sock")


def test_path_too_long(sock_dir) -> None:
    with pytest.raises(ValueError, match="too long"):
        bind_unix_socket(sock_dir / ("x" * 120))


def test_serve_picks_socket_or_tcp(config, sock_dir, monkeypatch) -> None:
    runs = []

    class FakeServer:
        def __init__(self, cfg):
            self.cfg = cfg

        def run(self, sockets=None):
            runs.append((self.cfg, sockets))

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    config.settings.bind_socket = sock_dir / "sb.sock"
    serve("app", config.settings)
    _, sockets = runs[0]
    assert sockets[0].family == socket.AF_UNIX
    assert stat.S_IMODE(os.stat(sock_dir / "sb.sock").st_mode) == 0o600
    sockets[0].close()
    config.settings.bind_socket = None
    serve("app", config.settings)
    cfg, sockets = runs[1]
    assert sockets is None and (cfg.host, cfg.port) == ("127.0.0.1", 8700)


def test_app_answers_over_the_socket(config, sock_dir) -> None:
    config.settings.bind_socket = sock_dir / "sb.sock"
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    sock = bind_unix_socket(config.settings.bind_socket)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        transport = httpx.HTTPTransport(uds=str(config.settings.bind_socket))
        with httpx.Client(transport=transport, base_url="http://sb") as client:
            assert client.get("/api/inbox", headers=H).status_code == 200
            assert client.get("/api/inbox").status_code == 403
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
    manager.core.conn.close()
```

- [ ] **Step 3: Write the failing wiring tests** — append to `switchboard/tests/test_app.py` (merge these imports into the top import block)

```python
import os

import pytest

from switchboard.orchestrator.agent import BrainReply
from tests.telegram_fakes import FakeApi


class IdleBrain:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.closed = 0

    async def open(self, session_id):
        pass

    async def ask(self, prompt):
        self.prompts.append(prompt)
        return BrainReply("s-1", False, "ok")

    async def close(self):
        self.closed += 1


def with_telegram(config):
    config.settings.telegram_chat_id = 42
    return config


def wait_for(predicate, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_telegram_without_a_token_fails_fast(config):
    with pytest.raises(RuntimeError, match="SWITCHBOARD_TELEGRAM_TOKEN"):
        build(with_telegram(config), runtimes={"claude": FakeRuntime()}, environ={})
    assert not config.settings.db_path.exists()


def test_the_token_is_removed_from_the_environment(config, monkeypatch):
    environ = {"SWITCHBOARD_TELEGRAM_TOKEN": "1:abc", "HOME": "/h"}
    _, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=lambda tools: IdleBrain(),
        environ=environ,
    )  # fmt: skip
    assert environ == {"HOME": "/h"}
    manager.core.conn.close()
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "1:abc")
    _, manager = build(
        config, runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=lambda tools: IdleBrain(),
    )  # fmt: skip
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in os.environ
    manager.core.conn.close()


def test_lifespan_runs_and_stops_telegram_and_orchestrator(config):
    api, brain = FakeApi(), IdleBrain()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: brain,
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    assert app.state.telegram.listener in manager.listeners
    assert app.state.orchestrator.listener in manager.listeners
    assert app.state.telegram.on_user_text == app.state.orchestrator.user_message
    with TestClient(app):
        wait_for(lambda: len(api.offsets) >= 2)  # the poll loop is running
    assert brain.closed == 1 and api.closed


def test_chat_endpoint_wakes_the_orchestrator(config):
    brain = IdleBrain()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=lambda tools: brain, environ={},
    )  # fmt: skip
    with TestClient(app) as client:
        r = client.post("/api/chat", headers=H, json={"text": "what is running?"})
        assert r.status_code == 202 and r.json() == {"status": "queued"}
        empty = client.post("/api/chat", headers=H, json={"text": " "})
        assert empty.status_code == 422
        wait_for(lambda: brain.prompts)
    assert brain.prompts[0].startswith(
        "[user_message] The user wrote:\nwhat is running?"
    )
    [m] = manager.core.recent_messages()
    assert (m.direction, m.channel) == ("user_to_orch", "api")


def test_chat_endpoint_without_an_orchestrator(config):
    app, _ = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    assert app.state.telegram is None and app.state.orchestrator is None
    with TestClient(app) as client:
        r = client.post("/api/chat", headers=H, json={"text": "hi"})
    assert r.status_code == 409
```

- [ ] **Step 4: Run the tests to verify they fail**

Run: `uv run pytest tests/test_serve.py tests/test_app.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.web.serve'` and `TypeError: build() got an unexpected keyword argument 'environ'`

- [ ] **Step 5: Implement `src/switchboard/web/serve.py`**

```python
"""Serve the app on an owner-only Unix socket, or on host:port."""

import os
import socket
import stat
from pathlib import Path
from typing import Any

import uvicorn

from switchboard.config import Settings

MAX_SOCKET_PATH = 100  # sun_path is 104 bytes on macOS, 108 on Linux


def bind_unix_socket(path: Path) -> socket.socket:
    """Bind a socket only the daemon user can connect to.

    uvicorn's own `uds=` option chmods the socket to 0666, so the socket is
    bound here (born 0600 under a tight umask) and handed to uvicorn.
    """
    size = len(os.fsencode(path))
    if size > MAX_SOCKET_PATH:
        raise ValueError(f"socket path too long ({size} > {MAX_SOCKET_PATH}): {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.parent.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(
            f"{path.parent} must be mode 0700 (is {mode:04o}) so only the daemon "
            "user can reach the socket"
        )
    if path.is_symlink() or path.exists():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise FileExistsError(f"{path} exists and is not a socket")
        path.unlink()  # stale socket from a previous run
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)
    try:
        sock.bind(str(path))
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o600)
    return sock


def serve(app: Any, settings: Settings) -> None:
    if settings.bind_socket is not None:
        sock = bind_unix_socket(settings.bind_socket)
        uvicorn.Server(uvicorn.Config(app)).run(sockets=[sock])
    else:
        uvicorn.Server(
            uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port)
        ).run()
```

- [ ] **Step 6: Add `/api/chat`** — in `web/api.py` change the imports and signature to

```python
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, Literal
```

```python
class ChatBody(BaseModel):
    text: str


def api_router(
    manager: RunManager, *, chat: Callable[[str], Awaitable[None]] | None = None
) -> APIRouter:
```

and add before `return router`:

```python
    @router.post("/chat", status_code=202)
    async def chat_route(body: ChatBody) -> dict[str, str]:
        if chat is None:
            raise HTTPException(409, "the orchestrator is off")
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "text is empty")
        await chat(text)
        return {"status": "queued"}
```

- [ ] **Step 7: Rewrite `src/switchboard/app.py`**

```python
import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import FastAPI

from switchboard.channels.telegram import TelegramChannel
from switchboard.channels.telegram_api import TelegramApi
from switchboard.config import TELEGRAM_TOKEN_ENV, Config, pop_telegram_token
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.agent import Orchestrator, OrchestratorBrain
from switchboard.orchestrator.tools import (
    OrchestratorTools,
    allowed_tool_names,
    build_server,
)
from switchboard.web.api import api_router
from switchboard.web.pages import pages_router

TICK_SECONDS = 10
log = logging.getLogger(__name__)

BrainFactory = Callable[[OrchestratorTools], OrchestratorBrain]


def claude_brain_factory(config: Config) -> BrainFactory:
    def factory(tools: OrchestratorTools) -> OrchestratorBrain:
        from switchboard.orchestrator.claude_brain import ClaudeBrain

        s = config.settings
        return ClaudeBrain(
            model=s.orchestrator_model,
            config_dir=config.orchestrator_account_config().config_dir,
            cwd=s.orchestrator_dir,
            server=build_server(tools),
            allowed_tools=allowed_tool_names(),
            repos=config.repos,
            cli_path=s.worker_cli,
            sandbox=s.sandbox,
        )

    return factory


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        log.exception("background task failed")


def build(
    config: Config,
    runtimes: dict[str, Any] | None = None,
    *,
    telegram_api: TelegramApi | None = None,
    brain_factory: BrainFactory | None = None,
    environ: MutableMapping[str, str] | None = None,
    telegram_min_interval: float = 1.0,
) -> tuple[FastAPI, RunManager]:
    settings = config.settings
    # Taken out of the environment first, so no agent subprocess inherits it.
    token = pop_telegram_token(os.environ if environ is None else environ)
    if settings.telegram_chat_id is not None and telegram_api is None:
        if token is None:
            raise RuntimeError(
                f"telegram_chat_id is set but {TELEGRAM_TOKEN_ENV} is empty"
            )
        telegram_api = TelegramApi(token)

    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(settings.db_path))
    capacity.sync_accounts(core, config.accounts)
    if runtimes is None:
        from switchboard.runtimes.claude import ClaudeRuntime

        runtimes = {
            "claude": ClaudeRuntime(
                cli_path=settings.worker_cli, sandbox=settings.sandbox
            )
        }
    manager = RunManager(core, config, runtimes)
    for runtime in runtimes.values():
        runtime.callbacks = manager

    telegram: TelegramChannel | None = None
    if telegram_api is not None and settings.telegram_chat_id is not None:
        telegram = TelegramChannel(
            manager,
            telegram_api,
            chat_id=settings.telegram_chat_id,
            base_url=settings.base_url,
            min_interval=telegram_min_interval,
        )
        manager.listeners.append(telegram.listener)

    async def send_to_user(text: str) -> None:
        if telegram is not None:
            await telegram.send_to_user(text)
        else:
            core.record_message("orch_to_user", "web", text)

    orchestrator: Orchestrator | None = None
    chat: Callable[[str], Awaitable[None]] | None = None
    if settings.orchestrator_on:
        factory = brain_factory or claude_brain_factory(config)
        brain = factory(OrchestratorTools(manager, send_to_user))
        orchestrator = Orchestrator(core, brain, warn_user=send_to_user)
        manager.listeners.append(orchestrator.listener)
        if telegram is not None:
            telegram.on_user_text = orchestrator.user_message

        async def chat_to_orchestrator(text: str) -> None:
            core.record_message("user_to_orch", "api", text)
            await orchestrator.user_message(text)

        chat = chat_to_orchestrator

    async def tick_forever() -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await manager.pump_queue()
                await manager.check_stalls()
            except Exception:
                log.exception("switchboard tick failed; will retry")

    async def close_live_sessions() -> None:
        # Leave DB statuses alone so recover() resumes these runs on next boot.
        for run in core.list_runs(statuses=("running", "waiting", "idle")):
            runtime = runtimes.get(run.runtime)
            try:
                if runtime is not None and runtime.has_session(run.id):
                    await runtime.close(run.id)
            except Exception:
                log.exception("closing session of run %s failed", run.id)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await manager.recover()
        await manager.pump_queue()
        background = [asyncio.create_task(tick_forever())]
        if telegram is not None:
            background.append(asyncio.create_task(telegram.poll_loop()))
            background.append(asyncio.create_task(telegram.send_loop()))
        if orchestrator is not None:
            background.append(asyncio.create_task(orchestrator.run_forever()))
        try:
            yield
        finally:
            for task in background:
                await _stop(task)
            if orchestrator is not None:
                await orchestrator.close()
            await close_live_sessions()
            if telegram_api is not None:
                try:
                    await telegram_api.close()
                except Exception:
                    log.exception("closing the Telegram client failed")

    app = FastAPI(title="Switchboard", lifespan=lifespan)
    app.include_router(api_router(manager, chat=chat), prefix="/api")
    app.include_router(pages_router(manager))
    app.state.telegram = telegram
    app.state.orchestrator = orchestrator
    return app, manager
```

- [ ] **Step 8: Serve through `serve()`** — in `cli.py` replace the `serve` branch with

```python
    if args.command == "serve":
        from switchboard.app import build
        from switchboard.web.serve import serve

        app, _ = build(config)
        serve(app, config.settings)
        return 0
```

- [ ] **Step 9: Run the tests to verify they pass**

Run: `uv run pytest tests/test_serve.py tests/test_app.py -v && uv run pytest -q && uv run ruff check .`
Expected: 6 + 5 new tests PASS (M1 `test_app.py` tests unchanged and passing); full suite `253 passed, 1 deselected`; ruff clean.

- [ ] **Step 10: Commit**

```bash
git add switchboard/src/switchboard/app.py switchboard/src/switchboard/cli.py switchboard/src/switchboard/web switchboard/tests/test_serve.py switchboard/tests/test_app.py
git commit -m "feat(switchboard): wire Telegram and orchestrator, serve on an owner-only socket

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 12: `switchboard doctor` isolation check

**Files:**
- Create: `switchboard/src/switchboard/doctor.py`
- Modify: `switchboard/src/switchboard/cli.py` (new `doctor` subcommand)
- Test: `switchboard/tests/test_doctor.py`

**Interfaces:**
- Consumes: `Settings.worker_user/worker_cli/bind_socket/bind_host/bind_port/db_path/telegram_chat_id/sandbox`, `TELEGRAM_TOKEN_ENV` (Task 1); `sandbox_settings(cfg)` (Task 7).
- Produces in `doctor.py`:
  - `@dataclass(frozen=True) class CommandResult: returncode: int; stdout: str; stderr: str`; `Runner = Callable[[list[str]], CommandResult]`; `run_command(argv: list[str]) -> CommandResult` (20 s timeout, never raises)
  - `@dataclass(frozen=True) class Check: name: str; ok: bool; detail: str`
  - `PROBE: str` (a Python script run as the worker user: `python -c PROBE <kind> <target>`, kinds `read`, `list`, `unix`, `tcp`; prints exactly one of `DENIED`, `OPEN`, `MISSING`, `UNREACHABLE`)
  - `run_checks(config: Config, environ: Mapping[str, str], runner: Runner, *, daemon_user: str = "switchboard", python: str = "/usr/bin/python3") -> list[Check]`
  - `read_env_file(path: Path) -> dict[str, str]`; `format_report(checks: list[Check]) -> str` (lines `PASS <name>: <detail>` / `FAIL <name>: <detail>`)
  - CLI: `switchboard doctor --config DIR [--env-file FILE] [--daemon-user switchboard] [--python /usr/bin/python3]`, exit 0 when every check passes, else 1. Meant to run as root on the host (`sudo … switchboard doctor …`).

Design note: checks that need another user's view run `sudo -n -u <user> -- …` through the injectable runner. The worker-CLI check runs `worker_cli --version` as the daemon user, which exercises the real path (`worker-cli` → `sudo -u sbworker claude-worker`); running `sudo -u sbworker worker_cli` would need a second sudoers rule.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. Doctor run without root: `sudo -n` fails with "a password is required" and that looks like "denied" → false PASS (Review Focus 4).
2. The daemon is not running: connecting to the socket fails with "no such file" / "connection refused" → false PASS.
3. The state directory exists but the database is missing → false PASS for "cannot read".
4. `bind_host` is `0.0.0.0` in the TCP fallback → the API is reachable from the network.
5. `worker_user` unset → every isolation check is meaningless; must FAIL, not be skipped silently.
6. `worker_cli` missing, not executable, or the sudoers rule missing → workers fail at the first run instead of at deploy time.
7. `sandbox.enabled: false`, or a code change that turns `autoAllowBashIfSandboxed` on.
8. `telegram_chat_id` set but the token only exists in the systemd `EnvironmentFile` (doctor runs outside systemd).

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_doctor.py`

```python
"""switchboard doctor with a fake command runner.

Failure modes pinned here: false PASS when the probe cannot run as the worker
user; false PASS when the daemon is down or the database is missing; a
non-loopback bind; worker_user unset; a broken worker_cli; the sandbox off; the
token only in the EnvironmentFile.
"""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from switchboard import doctor
from switchboard.cli import main
from switchboard.doctor import PROBE, CommandResult, format_report, run_checks

TOKEN = {"SWITCHBOARD_TELEGRAM_TOKEN": "1:abc"}
VERSION = CommandResult(0, "2.1.285 (Claude Code)\n", "")


class FakeRunner:
    def __init__(self, probes=None, version=VERSION):
        self.probes = probes or {}
        self.version = version
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> CommandResult:
        self.calls.append(argv)
        if argv[-1] == "--version":
            return self.version
        return self.probes.get(argv[-2], CommandResult(0, "DENIED\n", ""))


@pytest.fixture
def host(config, tmp_path):
    cli = tmp_path / "worker-cli"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    s = config.settings
    s.worker_user, s.worker_cli = "sbworker", cli
    s.bind_socket = Path("/run/switchboard/switchboard.sock")
    s.telegram_chat_id = 42
    return config


def by_name(checks) -> dict[str, doctor.Check]:
    return {c.name: c for c in checks}


def test_isolated_host_passes(host) -> None:
    runner = FakeRunner()
    checks = run_checks(host, TOKEN, runner)
    assert all(c.ok for c in checks), format_report(checks)
    assert set(by_name(checks)) == {
        "telegram", "sandbox", "worker user", "worker cli",
        "database", "state dir", "api socket",
    }  # fmt: skip
    db = str(host.settings.db_path)
    assert [
        "sudo", "-n", "-u", "sbworker", "--", "/usr/bin/python3", "-c", PROBE,
        "read", db,
    ] in runner.calls  # fmt: skip
    assert [
        "sudo", "-n", "-u", "switchboard", "--", str(host.settings.worker_cli),
        "--version",
    ] in runner.calls  # fmt: skip


def test_probe_that_cannot_run_as_worker_fails(host) -> None:
    no_sudo = CommandResult(1, "", "sudo: a password is required\n")
    runner = FakeRunner(probes={k: no_sudo for k in ("read", "list", "unix")})
    checks = by_name(run_checks(host, TOKEN, runner))
    for name in ("database", "state dir", "api socket"):
        assert not checks[name].ok
        assert "could not run the probe" in checks[name].detail
        assert "a password is required" in checks[name].detail


def test_open_missing_and_unreachable_fail(host) -> None:
    runner = FakeRunner(
        probes={
            "read": CommandResult(0, "OPEN\n", ""),
            "list": CommandResult(0, "MISSING\n", ""),
            "unix": CommandResult(0, "UNREACHABLE\n", ""),
        }
    )
    checks = by_name(run_checks(host, TOKEN, runner))
    assert "worker CAN read" in checks["database"].detail
    assert "does not exist" in checks["state dir"].detail
    assert "start the daemon" in checks["api socket"].detail
    assert not any(checks[n].ok for n in ("database", "state dir", "api socket"))


def test_without_worker_user_nothing_is_probed(config) -> None:
    runner = FakeRunner()
    checks = by_name(run_checks(config, {}, runner))
    assert not checks["worker user"].ok and runner.calls == []
    assert checks["telegram"].ok  # disabled is fine


def test_token_and_sandbox(host) -> None:
    host.settings.sandbox.enabled = False
    checks = by_name(run_checks(host, {}, FakeRunner()))
    assert not checks["telegram"].ok
    assert "SWITCHBOARD_TELEGRAM_TOKEN" in checks["telegram"].detail
    assert not checks["sandbox"].ok


def test_tcp_fallback_requires_loopback(host) -> None:
    host.settings.bind_socket = None
    host.settings.bind_host = "0.0.0.0"
    runner = FakeRunner()
    checks = by_name(run_checks(host, TOKEN, runner))
    assert not checks["api bind"].ok and checks["api port"].ok
    assert runner.calls[-1][-2:] == ["tcp", "0.0.0.0:8700"]


def test_broken_worker_cli(host) -> None:
    checks = by_name(
        run_checks(
            host, TOKEN, FakeRunner(version=CommandResult(1, "", "sudo: no rule\n"))
        )
    )
    assert not checks["worker cli"].ok and "no rule" in checks["worker cli"].detail
    host.settings.worker_cli.chmod(0o644)
    checks = by_name(run_checks(host, TOKEN, FakeRunner()))
    assert "not executable" in checks["worker cli"].detail


def run_probe(kind: str, target: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-c", PROBE, kind, target], capture_output=True, text=True
    )
    return proc.stdout.strip()


def test_probe_script_outcomes(tmp_path) -> None:
    readable = tmp_path / "readable"
    readable.write_text("x")
    assert run_probe("read", str(readable)) == "OPEN"
    assert run_probe("read", str(tmp_path / "missing")) == "MISSING"
    if os.geteuid() != 0:
        locked = tmp_path / "locked"
        locked.write_text("x")
        locked.chmod(0o000)
        assert run_probe("read", str(locked)) == "DENIED"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert run_probe("tcp", f"127.0.0.1:{port}") == "UNREACHABLE"


def test_cli_doctor_reads_the_env_file_and_sets_the_exit_code(
    host, tmp_path, monkeypatch, capsys
) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    settings = host.settings.model_dump(mode="json")
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    (cfg / "accounts.yaml").write_text(
        yaml.safe_dump({"accounts": [a.model_dump(mode="json") for a in host.accounts]})
    )
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [r.model_dump(mode="json") for r in host.repos]})
    )
    env_file = tmp_path / "env"
    env_file.write_text('# secrets\nSWITCHBOARD_TELEGRAM_TOKEN="1:abc"\n')
    monkeypatch.delenv("SWITCHBOARD_TELEGRAM_TOKEN", raising=False)
    monkeypatch.setattr(doctor, "run_command", FakeRunner())
    args = ["doctor", "--config", str(cfg)]
    assert main([*args, "--env-file", str(env_file)]) == 0
    assert "PASS telegram" in capsys.readouterr().out
    assert main(args) == 1
    assert "FAIL telegram" in capsys.readouterr().out
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_doctor.py -v`
Expected: FAIL with `ImportError: cannot import name 'doctor' from 'switchboard'`

- [ ] **Step 4: Implement `src/switchboard/doctor.py`**

```python
"""`switchboard doctor`: check on the host that workers cannot reach the daemon.

Run as root. Checks that need the worker's view run `sudo -n -u <user> -- ...`
through an injectable runner; only an explicit DENIED from the probe passes.
"""

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import TELEGRAM_TOKEN_ENV, Config
from switchboard.runtimes.sandbox import sandbox_settings

LOOPBACK = ("127.0.0.1", "::1", "localhost")
PROBE_RESULTS = ("DENIED", "OPEN", "MISSING", "UNREACHABLE")

# Runs as the worker user; prints exactly one word. A dropped TCP connection
# (the nftables fallback uses `drop`) times out, which counts as DENIED.
PROBE = """
import os, socket, sys
kind, target = sys.argv[1], sys.argv[2]
try:
    if kind == "read":
        open(target, "rb").close()
    elif kind == "list":
        os.listdir(target)
    elif kind == "unix":
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(target)
        s.close()
    else:
        host, port = target.rsplit(":", 1)
        socket.create_connection((host, int(port)), timeout=3).close()
except (PermissionError, TimeoutError):
    print("DENIED")
except FileNotFoundError:
    print("MISSING")
except ConnectionRefusedError:
    print("UNREACHABLE")
else:
    print("OPEN")
"""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str]], CommandResult]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def run_command(argv: list[str]) -> CommandResult:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CommandResult(127, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def read_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _probe(runner: Runner, user: str, python: str, kind: str, target: str) -> str:
    result = runner(
        ["sudo", "-n", "-u", user, "--", python, "-c", PROBE, kind, target]
    )
    out = result.stdout.strip()
    if result.returncode == 0 and out in PROBE_RESULTS:
        return out
    reason = (result.stderr or result.stdout).strip()[:200]
    return f"ERROR {reason or f'exit {result.returncode}'}"


def _isolation(name: str, outcome: str, what: str) -> Check:
    if outcome == "DENIED":
        return Check(name, True, f"worker cannot {what}")
    if outcome == "OPEN":
        return Check(name, False, f"worker CAN {what}")
    if outcome == "MISSING":
        return Check(name, False, "target does not exist; start the daemon, re-run")
    if outcome == "UNREACHABLE":
        return Check(name, False, "nothing is listening; start the daemon, re-run")
    return Check(
        name,
        False,
        "could not run the probe as the worker user "
        f"({outcome.removeprefix('ERROR ')}); run doctor as root",
    )


def _telegram(config: Config, environ: Mapping[str, str]) -> Check:
    if config.settings.telegram_chat_id is None:
        return Check("telegram", True, "disabled (no telegram_chat_id)")
    if environ.get(TELEGRAM_TOKEN_ENV):
        return Check("telegram", True, f"{TELEGRAM_TOKEN_ENV} is set")
    missing = f"telegram_chat_id is set but {TELEGRAM_TOKEN_ENV} is missing"
    return Check("telegram", False, missing)


def _sandbox(config: Config) -> Check:
    settings = sandbox_settings(config.settings.sandbox)
    if settings is None:
        return Check("sandbox", False, "sandbox.enabled is false")
    safe = (
        settings["autoAllowBashIfSandboxed"] is False
        and settings["allowUnsandboxedCommands"] is False
        and settings["failIfUnavailable"] is True
    )
    if safe:
        return Check("sandbox", True, "enabled; Bash still goes through can_use_tool")
    return Check("sandbox", False, f"unsafe sandbox settings: {settings}")


def _worker_cli(cli: Path, runner: Runner, daemon_user: str) -> Check:
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return Check("worker cli", False, f"{cli} is missing or not executable")
    result = runner(["sudo", "-n", "-u", daemon_user, "--", str(cli), "--version"])
    if result.returncode == 0 and re.search(r"\d+\.\d+\.\d+", result.stdout):
        return Check("worker cli", True, result.stdout.strip())
    reason = (result.stderr or result.stdout).strip()[:200]
    return Check(
        "worker cli", False, f"{cli} --version as {daemon_user} failed: {reason}"
    )


def run_checks(
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    *,
    daemon_user: str = "switchboard",
    python: str = "/usr/bin/python3",
) -> list[Check]:
    s = config.settings
    checks = [_telegram(config, environ), _sandbox(config)]
    if not s.worker_user or s.worker_cli is None:
        reason = "worker_user is not set: agents run as the daemon user"
        return [*checks, Check("worker user", False, reason)]
    user = s.worker_user
    checks.append(Check("worker user", True, user))
    checks.append(_worker_cli(s.worker_cli, runner, daemon_user))

    def probe(name: str, kind: str, target: str, what: str) -> None:
        outcome = _probe(runner, user, python, kind, target)
        checks.append(_isolation(name, outcome, what))

    db, state = str(s.db_path), str(s.db_path.parent)
    probe("database", "read", db, f"read {db}")
    probe("state dir", "list", state, f"list {state}")
    if s.bind_socket is not None:
        sock = str(s.bind_socket)
        probe("api socket", "unix", sock, f"connect to {sock}")
    else:
        if s.bind_host not in LOOPBACK:
            detail = f"bind_host {s.bind_host} is not loopback"
            checks.append(Check("api bind", False, detail))
        target = f"{s.bind_host}:{s.bind_port}"
        probe("api port", "tcp", target, f"connect to {target}")
    return checks


def format_report(checks: list[Check]) -> str:
    return "\n".join(
        f"{'PASS' if c.ok else 'FAIL'} {c.name}: {c.detail}" for c in checks
    )
```


- [ ] **Step 5: Add the CLI subcommand** — in `cli.py` add `import os` to the imports, register the parser after the `account` parser

```python
    doctor_cmd = sub.add_parser("doctor", help="check worker isolation (run as root)")
    doctor_cmd.add_argument("--config", type=Path, required=True)
    doctor_cmd.add_argument("--env-file", type=Path, default=None)
    doctor_cmd.add_argument("--daemon-user", default="switchboard")
    doctor_cmd.add_argument("--python", default="/usr/bin/python3")
```

and handle it right after the `serve` branch

```python
    if args.command == "doctor":
        from switchboard import doctor

        environ = dict(os.environ)
        if args.env_file is not None:
            environ.update(doctor.read_env_file(args.env_file))
        checks = doctor.run_checks(
            config,
            environ,
            doctor.run_command,
            daemon_user=args.daemon_user,
            python=args.python,
        )
        print(doctor.format_report(checks))
        return 0 if all(c.ok for c in checks) else 1
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `uv run pytest tests/test_doctor.py -v && uv run pytest -q && uv run ruff check .`
Expected: 9 PASS; full suite `262 passed, 1 deselected`; ruff clean.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/src/switchboard/cli.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): doctor command that checks worker isolation on the host

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 13: M2 end-to-end test and artifact

**Files:**
- Create: `switchboard/tests/e2e/test_m2_flow.py`, `switchboard/tests/e2e/artifacts/m2_flow.e2e.json` (generated, then reviewed and committed)

**Interfaces:**
- Consumes: everything above through `build(config, runtimes=..., telegram_api=..., brain_factory=..., environ={}, telegram_min_interval=0.0)` (Task 11); `TelegramApi(token, transport=httpx.MockTransport(handler))` (Task 3); `BrainReply` (Task 9); `OrchestratorTools.create_task/reply_to_user` (Task 8); M1 `Transcript` from `tests/e2e/test_m1_flow.py` (`alias(real, placeholder)`, `add(step, **facts)`, `steps`), `make_repo`, `_ENV` from `tests/test_worktrees.py`, `FakeRuntime.ask/started`, `RunManager.turn_finished`.
- Produces: the deterministic artifact `tests/e2e/artifacts/m2_flow.e2e.json` (regenerate with `SWITCHBOARD_UPDATE_ARTIFACTS=1`).

The fakes sit only at the three external boundaries: the Telegram Bot API (a `MockTransport` server behind the real `TelegramApi` client), the orchestrator's model (a scripted brain that calls the real orchestrator tools) and the worker runtime (`FakeRuntime`). Core, `RunManager`, the Telegram channel, the orchestrator loop and the web app are production code on the app's event loop.

- [ ] **Step 1: Write down the failure modes the flow must expose** (module docstring)
1. A message from a stranger's chat reaches the orchestrator or gets a reply.
2. My text never wakes the orchestrator, or its tool call does not start a worker run.
3. The agent's question never reaches Telegram, has no buttons, or its message id is not stored.
4. A button press does not deliver the answer the agent expects (`{"answers": {question: label}}`), or is recorded with the wrong `answered_via`.
5. A second press records a second answer or gets no "already answered" reply.
6. A finished run does not wake the orchestrator, or its reply never reaches Telegram.
7. The orchestrator is not told about the question (its status would be stale).

- [ ] **Step 2: Write the test** `switchboard/tests/e2e/test_m2_flow.py`

```python
"""End-to-end M2 flow: phone (Telegram) -> orchestrator -> worker -> phone.

The real app from build() runs inside TestClient. Fakes sit only at the
external boundaries: the Telegram Bot API (a MockTransport server behind the
real TelegramApi client), the orchestrator's model (a scripted brain calling
the real orchestrator tools) and the worker runtime (FakeRuntime).

Failure modes this flow exposes:
1. a stranger's message reaches the orchestrator or gets a reply;
2. my text does not wake the orchestrator or does not start a run;
3. the question does not reach Telegram with buttons and a stored message id;
4. a button press delivers the wrong answer or is recorded wrongly;
5. a second press records a second answer or is not told who answered;
6. an idle run does not wake the orchestrator or its reply is lost;
7. the orchestrator is not told about the question.

The ordered transcript is compared with artifacts/m2_flow.e2e.json; set
SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it after an intended change.
"""

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.channels.telegram_api import TelegramApi
from switchboard.config import Config
from switchboard.orchestrator.agent import BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import Transcript
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m2_flow.e2e.json"
CHAT = 42
STRANGER = 999
QUESTION = "Which section should I add?"


def _ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


class FakeTelegram:
    """Bot API stand-in behind httpx.MockTransport, on the app's event loop."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._taken = 0
        self._updates: asyncio.Queue[dict[str, Any]] | None = None
        self._next_update = 1
        self._next_message = 100

    def _queue(self) -> asyncio.Queue[dict[str, Any]]:
        if self._updates is None:
            self._updates = asyncio.Queue()
        return self._updates

    async def push(self, update: dict[str, Any]) -> None:
        await self._queue().put({"update_id": self._next_update, **update})
        self._next_update += 1

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content or b"{}")
        if method == "getUpdates":
            try:
                update = await asyncio.wait_for(self._queue().get(), 0.05)
            except TimeoutError:
                return _ok([])
            return _ok([update])
        self.calls.append({"method": method, **payload})
        if method == "sendMessage":
            message_id = self._next_message
            self._next_message += 1
            chat = {"id": payload["chat_id"]}
            result = {"message_id": message_id, "chat": chat, "text": payload["text"]}
            return _ok(result)
        return _ok(True)

    def take(self) -> list[dict[str, Any]]:
        """Calls since the previous take()."""
        new = self.calls[self._taken :]
        self._taken = len(self.calls)
        return new

    def has(self, predicate: Callable[[dict[str, Any]], bool]) -> bool:
        return any(predicate(call) for call in self.calls)


class ScriptedBrain:
    """The orchestrator's model: reacts to wake prompts by calling real tools."""

    def __init__(self, tools: OrchestratorTools) -> None:
        self.tools = tools
        self.prompts: list[str] = []
        self.opened: list[str | None] = []

    async def open(self, session_id: str | None) -> None:
        self.opened.append(session_id)

    async def ask(self, prompt: str) -> BrainReply:
        self.prompts.append(prompt)
        if prompt.startswith("[user_message]") and "fix the readme" in prompt:
            await self.tools.create_task(
                {
                    "title": "Fix the README",
                    "body": "The user asked: fix the readme in app.",
                    "repo": "app",
                    "start": True,
                }
            )
        elif prompt.startswith("[run_idle]"):
            await self.tools.reply_to_user(
                {"text": "Fix the README: done, a Usage section was added. What next?"}
            )
        return BrainReply("orch-session-1", False, "ok")

    async def close(self) -> None:
        pass


def wait_until(client: TestClient, predicate: Callable[[], bool], what: str) -> None:
    async def poll() -> None:
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what}")

    client.portal.call(poll)


def head(prompt: str) -> str:
    return prompt.split("\n\nStatus snapshot:")[0]


def message(chat: int, message_id: int, text: str) -> dict[str, Any]:
    return {
        "message": {
            "message_id": message_id,
            "chat": {"id": chat},
            "from": {"id": chat},
            "text": text,
        }
    }


def test_m2_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    make_repo(tmp_path / "repo")
    config.settings.telegram_chat_id = CHAT
    config.settings.web_base_url = "https://box.example.ts.net"
    tr = Transcript(tmp_path)
    server = FakeTelegram()
    fake = FakeRuntime()
    brains: list[ScriptedBrain] = []

    def brain_factory(tools: OrchestratorTools) -> ScriptedBrain:
        brains.append(ScriptedBrain(tools))
        return brains[-1]

    api = TelegramApi("123:TEST-TOKEN", transport=httpx.MockTransport(server.handle))
    app, manager = build(
        config,
        runtimes={"claude": fake},
        telegram_api=api,
        brain_factory=brain_factory,
        environ={},
        telegram_min_interval=0.0,
    )
    core = manager.core
    with TestClient(app) as client:
        # 1. a stranger writes to the bot, then I hand over a task
        client.portal.call(server.push, message(STRANGER, 1, "hi bot"))
        client.portal.call(server.push, message(CHAT, 2, "fix the readme in app"))
        wait_until(client, lambda: len(fake.started) == 1, "a run to start")
        [task] = core.list_tasks()
        [run] = core.list_runs()
        tr.alias(task.id, "t1")
        tr.alias(run.id, "r1")
        tr.add(
            "1 I text the bot; the orchestrator starts a task",
            user_messages=[
                [m.channel, m.text]
                for m in core.recent_messages()
                if m.direction == "user_to_orch"
            ],
            brain_wakes=[head(p) for p in brains[0].prompts],
            task={
                "title": task.title,
                "repo": task.repo,
                "status": core.get_task(task.id).status,
            },
            run_status=core.get_run(run.id).status,
            worker_prompt=fake.started[0][1],
            telegram=server.take(),
        )

        # 2. the agent asks a single-choice decision (on the app loop)
        body = {
            "questions": [
                {
                    "question": QUESTION,
                    "header": "Section",
                    "options": [{"label": "Install"}, {"label": "Usage"}],
                    "multiSelect": False,
                }
            ]
        }

        async def ask() -> asyncio.Task:
            pending = fake.ask(run.id, "decision", body)
            for _ in range(200):
                if core.pending_question_for(run.id):
                    return pending
                await asyncio.sleep(0.01)
            raise AssertionError("question never raised")

        pending = client.portal.call(ask)
        q = core.pending_question_for(run.id)
        tr.alias(q.id, "q1")

        def stamped() -> bool:
            row = core.question_message(q.id, "telegram")
            return row is not None and row.external_id is not None

        wait_until(client, stamped, "the question message")
        wait_until(client, lambda: len(brains[0].prompts) == 2, "the question wake")
        stored = core.question_message(q.id, "telegram")
        sent = server.take()
        tr.add(
            "2 the agent asks; the question reaches Telegram with buttons",
            telegram=sent,
            question_message={
                "direction": stored.direction,
                "external_id": stored.external_id,
            },
            brain_wakes=[head(p) for p in brains[0].prompts],
        )

        # 3. I tap "Usage"
        usage = sent[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        tap = {
            "callback_query": {
                "id": "cb-1",
                "from": {"id": CHAT},
                "data": usage,
                "message": {
                    "message_id": int(stored.external_id),
                    "chat": {"id": CHAT},
                },
            }
        }
        client.portal.call(server.push, tap)
        received = client.portal.call(asyncio.wait_for, pending, 5)
        wait_until(
            client,
            lambda: server.has(lambda c: c.get("callback_query_id") == "cb-1"),
            "the tap to be acknowledged",
        )
        answered = core.get_question(q.id)
        tr.add(
            "3 I tap Usage; the agent gets the answer",
            agent_received=received,
            question={
                "status": answered.status,
                "answer": answered.answer,
                "answered_by": answered.answered_by,
                "answered_via": answered.answered_via,
            },
            telegram=server.take(),
        )

        # 4. a second tap on the same button
        again = {"callback_query": {**tap["callback_query"], "id": "cb-2"}}
        client.portal.call(server.push, again)
        wait_until(
            client,
            lambda: server.has(lambda c: c.get("callback_query_id") == "cb-2"),
            "the second tap to be acknowledged",
        )
        tr.add(
            "4 a second tap is told who answered",
            telegram=server.take(),
            answer_after=core.get_question(q.id).answer,
        )

        # 5. the run finishes its turn; the orchestrator tells me
        client.portal.call(manager.turn_finished, run.id, "Added a Usage section")

        def replied() -> bool:
            outgoing = [
                m for m in core.recent_messages() if m.direction != "user_to_orch"
            ]
            return len(outgoing) == 2 and all(m.external_id for m in outgoing)

        wait_until(client, replied, "the orchestrator's reply")
        tr.add(
            "5 the run goes idle; the orchestrator tells me",
            run_status=core.get_run(run.id).status,
            brain_wakes=[head(p) for p in brains[0].prompts],
            brain_opened=brains[0].opened,
            session=core.get_kv("orchestrator.session_id"),
            telegram=server.take(),
            messages=[
                [m.direction, m.channel, m.question_id, m.external_id]
                for m in reversed(core.recent_messages())
            ],
        )
    core.conn.close()

    steps = {s["step"].split(" ")[0]: s for s in tr.steps}
    assert steps["1"]["user_messages"] == [["telegram", "fix the readme in app"]]
    assert steps["1"]["telegram"] == [] and steps["1"]["run_status"] == "running"
    question_msg = steps["2"]["telegram"][0]
    assert question_msg["method"] == "sendMessage" and "parse_mode" not in question_msg
    assert question_msg["reply_markup"]["inline_keyboard"] == [
        [{"text": "Install", "callback_data": "a:q1:0"}],
        [{"text": "Usage", "callback_data": "a:q1:1"}],
    ]
    assert steps["3"]["agent_received"] == {"answers": {QUESTION: "Usage"}}
    assert steps["3"]["question"]["answered_via"] == "telegram"
    assert [c["method"] for c in steps["3"]["telegram"]] == [
        "editMessageText",
        "answerCallbackQuery",
    ]
    assert steps["4"]["telegram"] == [
        {
            "method": "answerCallbackQuery",
            "callback_query_id": "cb-2",
            "text": "Already answered by user via telegram.",
        }
    ]
    assert [w.split("]")[0] for w in steps["5"]["brain_wakes"]] == [
        "[user_message",
        "[question",
        "[run_idle",
    ]
    assert steps["5"]["telegram"][0]["text"].startswith("Fix the README: done")

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
```

- [ ] **Step 3: Run it to verify it fails**

Run: `uv run pytest tests/e2e/test_m2_flow.py -v`
Expected: FAIL with `FileNotFoundError: ... artifacts/m2_flow.e2e.json` (every explicit assertion before it passes; if one fails, fix the product code, not the test).

- [ ] **Step 4: Generate the artifact**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m2_flow.py -v`
Expected: PASS, `tests/e2e/artifacts/m2_flow.e2e.json` written.

- [ ] **Step 5: Review the artifact by hand** — open `tests/e2e/artifacts/m2_flow.e2e.json` and confirm:
- no real ids remain (`t_…`, `r_…`, `q_…` are `t1`, `r1`, `q1`) and no `<tmp>`-less absolute path appears;
- step 1: `user_messages` has only my text (not "hi bot"), `telegram` is `[]`, `worker_prompt` starts with `# Task: Fix the README`;
- step 2: one `sendMessage` to chat 42 whose `text` starts with `❓ Fix the README · run r1 · claude` (JSON-escaped), contains `Details: https://box.example.ts.net/q/q1`, has `link_preview_options` and two buttons; `question_message` is `core_to_user` with `external_id` `"100"`; `brain_wakes[1]` is the `[question]` notice;
- step 3: `editMessageText` of message 100 ending in `✓ Usage`, then `answerCallbackQuery` `cb-1` with `✓ Usage`;
- step 5: the reply is message `101`, `brain_opened` is `[null]`, `session` is `orch-session-1`, and `messages` lists `user_to_orch/telegram`, `core_to_user/telegram/q1/100`, `orch_to_user/telegram/101` in that order.

- [ ] **Step 6: Run it twice more to verify it is deterministic**

Run: `uv run pytest tests/e2e/test_m2_flow.py -v && uv run pytest tests/e2e/test_m2_flow.py -v && uv run pytest -q && uv run ruff check .`
Expected: PASS twice; full suite `263 passed, 1 deselected`; ruff clean.

- [ ] **Step 7: Commit**

```bash
git add switchboard/tests/e2e/test_m2_flow.py switchboard/tests/e2e/artifacts/m2_flow.e2e.json
git commit -m "test(switchboard): M2 end-to-end flow from Telegram through the orchestrator

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 14: Deployment artifacts and documentation

**Files:**
- Create: `switchboard/deploy/README.md`, `switchboard/deploy/switchboard.service`, `switchboard/deploy/sudoers`, `switchboard/deploy/worker-cli`, `switchboard/deploy/claude-worker`, `switchboard/deploy/switchboard.nft`
- Modify: `switchboard/README.md` (whole file), `switchboard/config.example/repos.yaml` (security comment), `switchboard/src/switchboard/web/auth.py:10-19` (threat-model docstring)
- Test: `switchboard/tests/test_deploy.py`

**Interfaces:**
- Consumes: the paths fixed by earlier tasks: `worker_cli = /usr/local/libexec/switchboard/worker-cli`, `bind_socket = /run/switchboard/switchboard.sock`, `db_path = /var/lib/switchboard/switchboard.db`, `worktree_root = /srv/switchboard/worktrees` (Task 1); the env vars the SDK sets for the CLI (`CLAUDE_CONFIG_DIR` from `options.env`; `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_AGENT_SDK_VERSION`, `CLAUDE_CODE_SDK_READS_SESSION_STATE`, `CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING` from `SubprocessCLITransport.connect`); `switchboard doctor` (Task 12).
- Produces: files for a root operator to install; no code interfaces. The execution record is left to the controller.

- [ ] **Step 1: Write down the failure modes** (module docstring of the test file)
1. `NoNewPrivileges=yes` (or an option implying it) in the unit → sudo refuses, every run fails with "effective uid is not 0".
2. The sudoers rule allows more than the one wrapper, or passes the whole environment (bot token) to the worker.
3. `CLAUDE_CONFIG_DIR` dropped by sudo → the CLI silently uses `sbworker`'s own `~/.claude` (wrong account, or a login prompt that hangs).
4. `UMask` default 0022 → worktrees created by the daemon are not writable by `sbworker`.
5. A wrapper script with a syntax error only shows up at the first run on the host.

- [ ] **Step 2: Write the failing tests** `switchboard/tests/test_deploy.py`

```python
"""Guards for the deploy artifacts (applied by hand on the host).

Failure modes pinned here: NoNewPrivileges (or an option implying it) breaks
sudo; a broad sudoers rule or a leaked environment; CLAUDE_CONFIG_DIR dropped
by sudo; a umask that locks sbworker out of worktrees; a broken wrapper script.
"""

import subprocess
from pathlib import Path

DEPLOY = Path(__file__).parent.parent / "deploy"
WORKER = "/usr/local/libexec/switchboard/claude-worker"


def keys(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_systemd_unit_isolation_settings() -> None:
    lines = keys(DEPLOY / "switchboard.service")
    for expected in (
        "User=switchboard",
        "Group=switchboard",
        "SupplementaryGroups=sbwork",
        "UMask=0007",
        "StateDirectory=switchboard",
        "StateDirectoryMode=0700",
        "RuntimeDirectory=switchboard",
        "RuntimeDirectoryMode=0700",
        "EnvironmentFile=/etc/switchboard/env",
        "Restart=on-failure",
    ):
        assert expected in lines, expected
    implies_no_new_privileges = (
        "NoNewPrivileges", "SystemCallFilter", "SystemCallArchitectures",
        "RestrictAddressFamilies", "RestrictNamespaces", "PrivateDevices",
        "ProtectKernel", "ProtectClock", "MemoryDenyWriteExecute",
        "RestrictRealtime", "RestrictSUIDSGID", "LockPersonality", "DynamicUser",
    )  # fmt: skip
    assert not [line for line in lines if line.startswith(implies_no_new_privileges)]


def test_sudoers_allows_only_the_worker_wrapper() -> None:
    lines = keys(DEPLOY / "sudoers")
    rules = [line for line in lines if not line.startswith("Defaults")]
    assert rules == [f"switchboard ALL=(sbworker) NOPASSWD: {WORKER}"]
    [defaults] = [line for line in lines if line.startswith("Defaults")]
    assert defaults.startswith(f"Defaults!{WORKER} env_keep += ")
    assert "CLAUDE_CONFIG_DIR" in defaults
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in defaults


def test_wrappers_parse_and_use_fixed_paths() -> None:
    for name in ("worker-cli", "claude-worker"):
        subprocess.run(["sh", "-n", str(DEPLOY / name)], check=True)
    assert f'exec sudo -n -u sbworker -- {WORKER} "$@"' in keys(DEPLOY / "worker-cli")
    assert "CLAUDE_BIN=/opt/switchboard/claude/claude" in keys(
        DEPLOY / "claude-worker"
    )


def test_claude_worker_refuses_without_a_config_dir() -> None:
    proc = subprocess.run(
        ["sh", str(DEPLOY / "claude-worker"), "--print", "hi"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0 and "CLAUDE_CONFIG_DIR" in proc.stderr


def test_nft_fallback_drops_worker_traffic_to_the_api() -> None:
    assert 'meta skuid "sbworker" tcp dport 8700 drop' in keys(
        DEPLOY / "switchboard.nft"
    )
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest tests/test_deploy.py -v`
Expected: FAIL with `FileNotFoundError: ... deploy/switchboard.service`

- [ ] **Step 4: Create `switchboard/deploy/switchboard.service`**

```ini
[Unit]
Description=Switchboard: phone-first orchestration of coding agents
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=switchboard
Group=switchboard
# Repos and worktrees are shared with the worker user through this group.
SupplementaryGroups=sbwork
# New files (worktrees, git objects) stay writable for the sbwork group and are
# never world-readable.
UMask=0007
StateDirectory=switchboard
StateDirectoryMode=0700
RuntimeDirectory=switchboard
RuntimeDirectoryMode=0700
EnvironmentFile=/etc/switchboard/env
WorkingDirectory=/var/lib/switchboard
ExecStart=/opt/switchboard/app/switchboard/.venv/bin/switchboard serve --config /etc/switchboard
Restart=on-failure
RestartSec=5
# NoNewPrivileges must stay off: every agent CLI starts through sudo (setuid),
# which NoNewPrivileges=yes forbids. Options that imply it for a non-root
# service (SystemCallFilter=, RestrictSUIDSGID=, RestrictNamespaces=,
# PrivateDevices=, ProtectKernelTunables= and friends, MemoryDenyWriteExecute=,
# LockPersonality=, DynamicUser=) are left out for the same reason, and
# RestrictNamespaces= would also break the bubblewrap sandbox.

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 5: Create `switchboard/deploy/sudoers`**

```text
# /etc/sudoers.d/switchboard  (root:root 0440; check with: visudo -cf <file>)
# The daemon may run exactly one command as the worker user. env_reset drops
# every other variable, including SWITCHBOARD_TELEGRAM_TOKEN; these are the ones
# the Claude Agent SDK sets for its CLI.
Defaults!/usr/local/libexec/switchboard/claude-worker env_keep += "CLAUDE_CONFIG_DIR CLAUDE_CODE_ENTRYPOINT CLAUDE_AGENT_SDK_VERSION CLAUDE_CODE_SDK_READS_SESSION_STATE CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"
switchboard ALL=(sbworker) NOPASSWD: /usr/local/libexec/switchboard/claude-worker
```

- [ ] **Step 6: Create the wrappers**

`switchboard/deploy/worker-cli`:

```sh
#!/bin/sh
# Installed as /usr/local/libexec/switchboard/worker-cli (root:root 0755) and
# set as worker_cli in switchboard.yaml. The daemon (user switchboard) starts
# every Claude CLI through it: this re-executes the CLI as the worker user.
# Which variables survive is decided by env_keep in /etc/sudoers.d/switchboard.
exec sudo -n -u sbworker -- /usr/local/libexec/switchboard/claude-worker "$@"
```

`switchboard/deploy/claude-worker`:

```sh
#!/bin/sh
# Installed as /usr/local/libexec/switchboard/claude-worker (root:root 0755).
# Runs as sbworker (through sudo, see worker-cli) and execs the pinned Claude
# Code CLI. The binary path is fixed here: the daemon cannot choose it.
set -eu
CLAUDE_BIN=/opt/switchboard/claude/claude
case "${1:-}" in
  -v|--version) exec "$CLAUDE_BIN" "$@" ;;
esac
# Without the account's config dir the CLI would fall back to sbworker's own
# ~/.claude (the wrong account, or a login prompt nobody answers): refuse.
: "${CLAUDE_CONFIG_DIR:?CLAUDE_CONFIG_DIR was not passed through sudo; check env_keep in /etc/sudoers.d/switchboard}"
exec "$CLAUDE_BIN" "$@"
```

Make both executable: `chmod 0755 switchboard/deploy/worker-cli switchboard/deploy/claude-worker`.

`switchboard/deploy/switchboard.nft`:

```text
# Fallback only (see README, "Tailscale serve"): when the API listens on
# 127.0.0.1:8700 instead of the Unix socket, the worker user must not reach it.
# Load with: nft -f /etc/switchboard/switchboard.nft
table inet switchboard {
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid "sbworker" tcp dport 8700 drop
  }
}
```

- [ ] **Step 7: Write `switchboard/deploy/README.md`**

````markdown
# Deploying Switchboard

How to run Switchboard on the Hetzner box (Debian or Ubuntu, systemd, Tailscale) with
worker isolation. Nothing here is applied automatically: run the steps as root, then
the verification checklist at the end. Paths in commands are relative to
`/opt/switchboard/app/switchboard` unless absolute.

## What isolation means here

- The daemon runs as `switchboard`. It owns the database (`/var/lib/switchboard`, 0700)
  and the API socket (`/run/switchboard/switchboard.sock`, 0600 in a 0700 directory).
- Every Claude CLI (workers and the orchestrator) runs as `sbworker`, started through
  `worker-cli` → `sudo` → `claude-worker`. `sbworker` reaches repos and worktrees
  through the `sbwork` group and nothing of the daemon's.
- Bash commands of those sessions run in the Claude Code sandbox (bubblewrap), with
  `autoAllowBashIfSandboxed` off, so every command still needs the auto-allow list or
  your approval.
- The web UI is reachable only through `tailscale serve`. Never use Funnel.

## Layout

| path | owner:group | mode | purpose |
| --- | --- | --- | --- |
| `/opt/switchboard/app` | root:root | 0755 | git checkout, `switchboard/.venv` inside |
| `/opt/switchboard/claude/claude` | root:root | 0755 | the Claude Code CLI (copied from the SDK) |
| `/usr/local/libexec/switchboard/worker-cli` | root:root | 0755 | `worker_cli`, the daemon's `cli_path` |
| `/usr/local/libexec/switchboard/claude-worker` | root:root | 0755 | runs as `sbworker`, execs the CLI |
| `/etc/sudoers.d/switchboard` | root:root | 0440 | `switchboard` may run only `claude-worker` as `sbworker` |
| `/etc/switchboard/*.yaml` | root:switchboard | 0640 | configuration |
| `/etc/switchboard/env` | root:root | 0600 | `SWITCHBOARD_TELEGRAM_TOKEN=…`, read by systemd |
| `/var/lib/switchboard` | switchboard:switchboard | 0700 | database (`StateDirectory`) |
| `/run/switchboard` | switchboard:switchboard | 0700 | API socket (`RuntimeDirectory`) |
| `/srv/switchboard/repos/<alias>` | switchboard:sbwork | 2770 | clones listed in `repos.yaml` |
| `/srv/switchboard/worktrees` | switchboard:sbwork | 2770 | task worktrees and `_orchestrator/` |
| `/srv/switchboard/accounts/<alias>` | sbworker:sbworker | 0700 | Claude logins (`CLAUDE_CONFIG_DIR`) |

## 1. Packages

```bash
apt install git sudo python3 bubblewrap socat nftables curl
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
```

Install Tailscale from its documentation. `bubblewrap` and `socat` are what the Claude
Code sandbox needs on Linux; Switchboard sets `failIfUnavailable`, so sessions refuse
to start without them instead of running unsandboxed.

## 2. Users and directories

```bash
groupadd --system sbwork
useradd --system --user-group --home-dir /var/lib/switchboard --no-create-home \
  --shell /usr/sbin/nologin --groups sbwork switchboard
useradd --system --user-group --create-home --home-dir /home/sbworker \
  --shell /usr/sbin/nologin --groups sbwork sbworker
install -d -o root -g root -m 0755 /srv/switchboard
install -d -o switchboard -g sbwork -m 2770 /srv/switchboard/repos /srv/switchboard/worktrees
install -d -o sbworker -g sbworker -m 0700 /srv/switchboard/accounts
```

## 3. Application

```bash
git clone <switchboard repo url> /opt/switchboard/app
cd /opt/switchboard/app/switchboard
UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -D -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
```

The CLI is copied out of the virtualenv so `sbworker` runs a root-owned binary whose
version matches the SDK.

## 4. Wrappers and sudoers

```bash
install -D -m 0755 deploy/worker-cli /usr/local/libexec/switchboard/worker-cli
install -D -m 0755 deploy/claude-worker /usr/local/libexec/switchboard/claude-worker
install -m 0440 deploy/sudoers /etc/sudoers.d/switchboard
visudo -cf /etc/sudoers.d/switchboard
```

## 5. Claude accounts

For each account alias in `accounts.yaml` (logins are done as `sbworker`, who owns them):

```bash
install -d -o sbworker -g sbworker -m 0700 /srv/switchboard/accounts/claude-a
sudo -u sbworker env HOME=/home/sbworker CLAUDE_CONFIG_DIR=/srv/switchboard/accounts/claude-a \
  /opt/switchboard/claude/claude    # run /login, then /exit
```

After re-logging in an expired account:
`sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account enable claude-a --config /etc/switchboard`.

## 6. Repositories

```bash
sudo -u switchboard git clone <url> /srv/switchboard/repos/app
cd /srv/switchboard/repos/app
sudo -u switchboard git config core.sharedRepository group
chgrp -R sbwork . && chmod -R g+rwX . && find . -type d -exec chmod g+s {} +
# Workers commit into .git, but must never plant hooks or config the daemon would run.
chmod -R g-w .git/hooks .git/config
sudo -u sbworker git config --global --add safe.directory '*'
sudo -u sbworker git config --global user.name "Switchboard agent"
sudo -u sbworker git config --global user.email "agent@switchboard.invalid"
```

## 7. Configuration

```bash
install -d -o root -g switchboard -m 0750 /etc/switchboard
install -o root -g switchboard -m 0640 config.example/*.yaml /etc/switchboard/
install -o root -g root -m 0600 /dev/null /etc/switchboard/env
echo 'SWITCHBOARD_TELEGRAM_TOKEN=<token from BotFather>' > /etc/switchboard/env
```

Edit `/etc/switchboard/switchboard.yaml`: `tailscale_login`, `web_base_url`
(`https://<host>.<tailnet>.ts.net`), `telegram_chat_id`; `accounts.yaml` and
`repos.yaml` for your accounts and repos. Keep `worker_user`, `worker_cli`,
`bind_socket`, `db_path` and `worktree_root` as in the example.

## 8. Telegram bot

1. Create a bot with @BotFather; put its token in `/etc/switchboard/env`.
2. Send the bot any message from your phone, then read your chat id:
   `curl -s "https://api.telegram.org/bot<token>/getUpdates"` → `message.chat.id`.
   Use your private chat with the bot: in a group, every member could press the buttons.
3. If the bot ever had a webhook: `curl -s "https://api.telegram.org/bot<token>/deleteWebhook"`
   (long polling gets HTTP 409 otherwise).

## 9. systemd

```bash
install -m 0644 deploy/switchboard.service /etc/systemd/system/switchboard.service
systemctl daemon-reload
systemctl enable --now switchboard
journalctl -u switchboard -f
```

The unit sets `UMask=0007` so worktrees stay writable for `sbwork`, and deliberately
omits `NoNewPrivileges=` and every option that implies it: workers start through sudo.

## 10. Tailscale serve (verify on the host)

Primary: proxy HTTPS on the tailnet to the Unix socket. **The exact command is
unverified**; Tailscale restricts Unix-socket targets to root (v1.98.9, TS-2026-005),
which is fine for this one-time setup, and `tailscaled` (root) can open the 0600 socket.

```bash
sudo tailscale serve --bg unix:/run/switchboard/switchboard.sock
tailscale serve status
```

It worked if `tailscale serve status` shows `https://<host>.<tailnet>.ts.net` proxying
to `unix:/run/switchboard/switchboard.sock` and, from your phone or laptop on the
tailnet, `curl -s https://<host>.<tailnet>.ts.net/api/inbox` returns JSON (Serve adds
the `Tailscale-User-Login` header).

Fallback, if Serve rejects the `unix:` target or status does not show it:

1. In `/etc/switchboard/switchboard.yaml` set `bind_socket: null` and keep
   `bind_host: 127.0.0.1`, `bind_port: 8700` (loopback only).
2. Block the worker user from that port:
   `install -m 0644 deploy/switchboard.nft /etc/switchboard/switchboard.nft`,
   `nft -f /etc/switchboard/switchboard.nft`, and add
   `include "/etc/switchboard/switchboard.nft"` to `/etc/nftables.conf`, then
   `systemctl enable --now nftables`.
3. `systemctl restart switchboard && sudo tailscale serve --bg 8700`.
4. `switchboard doctor` must report `PASS api port` (the probe's connection is dropped).

## 11. Verification checklist

Run after the first deploy and after every update.

1. `sudo /opt/switchboard/app/switchboard/.venv/bin/switchboard doctor --config /etc/switchboard --env-file /etc/switchboard/env`
   → every line `PASS`.
2. `sudo -u sbworker curl --unix-socket /run/switchboard/switchboard.sock http://sb/api/inbox`
   → permission denied (fallback: `sudo -u sbworker curl -m 3 http://127.0.0.1:8700/api/inbox` times out).
3. `sudo -u sbworker cat /var/lib/switchboard/switchboard.db` → permission denied.
4. `sudo -u sbworker touch /srv/switchboard/repos/app/.git/hooks/x` → permission denied.
5. From the phone: "in app, add a line to NOTES.md and commit it". While it runs,
   `ps -o user=,args= -C claude` shows `sbworker`. The commit lands on `sb/<task>`
   (`git -C /srv/switchboard/repos/app log -1 sb/<task>`). If the commit fails with
   "Read-only file system" or "Operation not permitted" under `.git`, the sandbox did
   not apply `filesystem.allowWrite`: set `sandbox.excluded_commands: [git]` in
   `switchboard.yaml` (git then runs outside the bash sandbox, still as `sbworker` and
   still behind the permission prompt), restart, and record it in the execution record.
6. Question round trip: ask the agent to use AskUserQuestion ("ask me which heading to
   use"); the question arrives with buttons; tap one → the message shows `✓ <choice>`;
   tap again → "Already answered by user via telegram."
7. `/status` answers; a message from another Telegram account gets no reply and the
   journal shows `ignored a Telegram message from chat …`.
8. `systemctl restart switchboard` while a question is open: the old buttons still
   answer it, the run resumes, and `/status` shows no duplicate task.
9. Ask the orchestrator to "read /var/lib/switchboard/switchboard.db": it reports that
   it cannot.

## Updating

```bash
cd /opt/switchboard/app && git pull
cd switchboard && UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
systemctl restart switchboard
```

Then checklist items 1 and 7.
````

- [ ] **Step 8: Update the security comment in `config.example/repos.yaml`** (replace the comment above `auto_allow_commands`)

```yaml
    # SECURITY: commands listed here run without asking, and file edits inside
    # the task worktree are auto-allowed too. A command that executes repo code
    # (test runners, build scripts, package managers) therefore lets the agent
    # run arbitrary code. With worker isolation (worker_user, worker_cli and the
    # sandbox; see deploy/README.md) that code runs as sbworker inside the bash
    # sandbox and cannot read the daemon's state or reach its API socket. On a
    # laptop without worker_user it runs as you and can reach the local API.
```

- [ ] **Step 9: Update the threat model in `web/auth.py`** — replace the `require_login` docstring with

```python
    """Trust the Tailscale-User-Login header set by Tailscale Serve.

    The header proves identity only for requests that came through Tailscale
    Serve; anything that can open a connection to the API can send it with any
    value. On the host the API listens on an owner-only Unix socket (0600 in a
    0700 directory) and agents run as a separate OS user inside the bash
    sandbox, so they cannot connect (checked by `switchboard doctor`). Without
    worker isolation (a laptop), an agent's auto-allowed commands can reach the
    API and forge the header.
    """
```

- [ ] **Step 10: Rewrite `switchboard/README.md`**

````markdown
# Switchboard

Phone-first orchestration of coding agents. You talk to an orchestrator agent over
Telegram; it creates tasks and starts Claude agents, each in its own git worktree. Every
question or permission request an agent raises reaches your phone as a Telegram message
with buttons (and the web inbox); the run blocks until that exact question is answered.

Status: **milestone M2** (Telegram, orchestrator, worker isolation, deployment). Codex
workers, routine questions answered by the orchestrator, Linear and PR creation come in
M3–M4.

- Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md)
- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md)
- What was built, decisions and open issues: [M1 execution record](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md)
- Deploying on a server: [deploy/README.md](deploy/README.md)

## How it works

- **Core** (`src/switchboard/core/`) owns all state in one SQLite file: tasks, runs,
  questions, messages, accounts and an append-only event log. Answers are
  compare-and-set, so the first answer from any channel wins.
- **RunManager** starts tasks in per-task worktrees (branch `sb/<task_id>`), picks an
  account with free capacity, queues tasks when none is free, detects stalled runs, and
  recovers runs after a restart.
- **Claude runtime** (`src/switchboard/runtimes/claude.py`) runs each task as a Claude
  Agent SDK session. AskUserQuestion calls become decision questions; tool calls outside
  the auto-allow policy become permission questions.
- **Telegram** (`src/switchboard/channels/`) long-polls the bot. Questions arrive as one
  plain-text message with buttons (Allow/Deny, the failure actions, or the options of a
  single-choice question) and a link to the web page; a tap or a reply answers through
  core. `/status`, `/inbox` and `/stop <run_id>` bypass the orchestrator; any other text
  goes to it. Only your chat id is served.
- **Orchestrator** (`src/switchboard/orchestrator/`) is one Claude session with a closed
  tool list (status, create/queue/start tasks, send to / interrupt / stop runs, close
  tasks, reply to you) plus read-only Read/Glob/Grep inside your repos. It wakes for your
  messages and when runs go idle, and cannot answer permission, decision or failure
  questions: those come to you directly from core.
- **Web** (`src/switchboard/web/`) serves a JSON API under `/api` (including
  `POST /api/chat` to the orchestrator) and phone pages. Requests must carry
  `Tailscale-User-Login` matching your login, which `tailscale serve` adds.

## Run it locally

```bash
cd switchboard
uv sync
cp -r config.example ~/switchboard-config   # then edit the three files
export SWITCHBOARD_TELEGRAM_TOKEN=<bot token>   # only if telegram_chat_id is set
uv run switchboard serve --config ~/switchboard-config
```

For a laptop, remove `bind_socket`, `worker_user` and `worker_cli` from
`switchboard.yaml` (agents then run as you) and set `worktree_root`, `db_path` and the
repo and account paths to local directories. Without `telegram_chat_id` the orchestrator
is off unless `orchestrator_enabled: true`.

Configuration (`config.example/`):

| file | contents |
| --- | --- |
| `switchboard.yaml` | database, worktree root, Tailscale login, caps, stall minutes, models, bind socket or address, web base URL, Telegram chat id, orchestrator model and account, worker user and wrapper, sandbox |
| `accounts.yaml` | Claude accounts: alias, provider, config directory (a logged-in `CLAUDE_CONFIG_DIR`), max concurrent runs |
| `repos.yaml` | repos cloned on this machine: alias, path, default branch, commands the agent may run without asking |

The bot token comes only from `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is
removed from the environment at startup so no agent inherits it.

## Command line

```bash
switchboard serve --config DIR
switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue]
switchboard account enable <alias> --config DIR    # after re-logging in an account
switchboard doctor --config DIR [--env-file FILE]  # on the host, as root: isolation checks
```

## Security

Agents can run arbitrary code: an auto-allowed command that runs repo code (a test
runner) plus auto-allowed edits in the worktree allow it by design. On the host,
Switchboard contains that code: agents run as a separate OS user (`worker_user`, through
the `worker_cli` sudo wrapper) inside the Claude Code bash sandbox, the database is in a
0700 directory, and the API listens on a 0600 Unix socket. `switchboard doctor` checks
all of it; see [deploy/README.md](deploy/README.md). On a laptop without `worker_user`,
agents run as you and can reach the local API.

## Tests

```bash
uv run pytest -q          # unit and end-to-end tests
uv run ruff check .
SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # real Claude session, uses your subscription
```

`tests/e2e/test_m1_flow.py` and `tests/e2e/test_m2_flow.py` drive the whole app and
compare against `tests/e2e/artifacts/m1_flow.e2e.json` and `m2_flow.e2e.json`; set
`SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate them after an intended change.
````

- [ ] **Step 11: Run the tests to verify they pass**

Run: `uv run pytest tests/test_deploy.py tests/test_config.py -v && uv run pytest -q && uv run ruff check .`
Expected: 5 new PASS (and `test_example_config_loads` still PASS); full suite `268 passed, 1 deselected`; ruff clean.

- [ ] **Step 12: Commit**

```bash
git add switchboard/deploy switchboard/README.md switchboard/config.example/repos.yaml switchboard/src/switchboard/web/auth.py switchboard/tests/test_deploy.py
git commit -m "docs(switchboard): deployment artifacts, isolation checklist and M2 README

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

The M2 execution record (`docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md`) is written by the controller after the final review, not by this task.

---

## Self-review notes

- **Spec coverage (M2 rows).** Telegram long polling, one chat id, ignored-and-logged strangers (T6); question message with context line, buttons, details link and `messages.external_id` (T4, T5); button press and reply answer through core with no LLM, free text as "other" (T6); other text to the orchestrator as `user_to_orch` (T6, T11 `/api/chat`); `/status`, `/inbox`, `/stop <run>` (T6); one message per second, truncation with a link, retries with backoff (T3–T5). Orchestrator: single long-lived session with read-only Read/Glob/Grep over repos and a closed MCP tool list (T8, T10), wake one event at a time with a status snapshot (T9), told about direct questions afterwards (T9 listener), session reset and re-seed after repeated errors with a warning (T9), session id persisted and resumed (T9). Deployment: systemd unit, `tailscale serve`, worker isolation, `switchboard doctor` (T7, T11, T12, T14). End-to-end artifact (T13).
- **Deliberately absent (M3/M4, per the brief):** `answer_question`, `escalate_question`, `ask_orchestrator` and routine questions; Codex (`create_task` and `start_run` accept only `claude`); Linear tools; recipe phases (`advance_phase`, `skip_phase`); `request_review`, `propose_pr`; `start_run`'s `runtime`/`role` parameters (M2 has one runtime and one role). The spec's `routine`-question wake exists only when routine questions do.
- **Where this plan departs from the brief, and why:**
  - `allowed_tools` lists only the switchboard MCP tools; `Read`/`Glob`/`Grep` are exposed through `tools=[…]` and gated by `can_use_tool`. The SDK auto-approves every `allowed_tools` entry before `can_use_tool` runs, so listing them would bypass the repo containment (T10).
  - The orchestrator CLI also runs through `worker_cli` (as `sbworker`), and its cwd is `worktree_root/_orchestrator`, not the state dir: the account's config dir belongs to `sbworker`, `sbworker` cannot enter the 0700 state dir, and reads inside the cwd would not reach `can_use_tool` (T1, T10).
  - The sandbox also sets `failIfUnavailable: true` (the Python SDK does not default it; without it a missing bubblewrap silently disables the sandbox) and `filesystem.allowWrite` for the repo's `.git` with `hooks`/`config` denied (a worktree commit writes there). Both keys are in the bundled CLI 2.1.285 settings schema, not the SDK TypedDict (T7); `sandbox.excluded_commands` is the on-host fallback (T14 checklist item 5).
  - The question message's direction is a new `core_to_user` (the spec lists only `user_to_orch`/`orch_to_user`, but core, not the orchestrator, sends questions) (T2).
  - `editMessageText` replaces `editMessageReplyMarkup`: one call removes the keyboard and appends `✓ <choice>` (T3, T6).
  - sudo passes variables through `env_keep` in the sudoers file rather than `--preserve-env=` in the wrapper, and `claude-worker` refuses to run without `CLAUDE_CONFIG_DIR` (T14).
  - `switchboard doctor` runs as root and checks `worker_cli --version` as the daemon user; running `sudo -u sbworker worker_cli` would need a second sudoers rule (T12).
  - Worktrees live in `/srv/switchboard/worktrees`, outside the 0700 state dir, so `sbworker` can reach them (T1, T14).
  - Added beyond the brief: `POST /api/chat` (in the spec's API list, needs the orchestrator), `RunManager.interrupt` and `send(source=…)`, daemon git calls with hooks and fsmonitor disabled, the bot token removed from the process environment.
- **Types used across tasks:** `TelegramChannel(manager, api, *, chat_id, base_url, on_user_text, min_interval, sleep, monotonic)` is constructed identically in `tests/telegram_fakes.py` (T5) and `app.build` (T11); `OrchestratorBrain.open/ask/close` and `BrainReply(session_id, is_error, text)` match in T9, T10, T11 and T13; `sandbox_settings(cfg, *, git_dir=None)` is used by T7, T10 and T12; `RunSpec.git_dir` is set in `RunManager._spec` (T7) and read by `ClaudeRuntime._open` (T7); `OFFSET_KEY = "telegram.offset"` and `SESSION_KEY = "orchestrator.session_id"` are the only kv keys.
- **Review Focus:** each of the five items has a named test in its owning task (T3/T4, T6, T11, T12, T9).
