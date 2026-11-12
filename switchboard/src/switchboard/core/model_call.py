"""A tool-less, settings-less model call on a Claude account (P5a Task 4,
cross-phase ruling X2). The Phase 2a judge, the P5a labeller and (Phase 3
Task 7) the evals share it, so there is one copy of the isolation.

    result = await call_model(core, config, system="...", prompt="...",
                              model="claude-haiku-5-5", max_tokens=2000)
    result.text, result.usage_usd

One `claude_agent_sdk` turn in an empty temp dir: no tools, no MCP servers, no
settings files, the account `capacity.select_account` ranks first (its config
dir and env), read-only egress and denied reads as for the orchestrator.

- `max_tokens` caps the answer through the CLI's `CLAUDE_CODE_MAX_OUTPUT_TOKENS`
  (the SDK has no such option); None leaves the model's own limit.
- `usage_usd` is the SDK's `total_cost_usd` for the call, 0.0 when it reports
  none (callers then record an estimate).
- No usable account raises `NoAccount` (callers wait, writing nothing); a
  failed or empty call raises `RuntimeError`; a call over `timeout_s` raises
  `TimeoutError`.

`ModelClient` binds (core, config) and is what callers hold: `account()` says
which alias the next call would use (None: none), `ask()` makes the call. Tests
swap in a fake with the same two methods.
"""

import asyncio
import os
import tempfile
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.core.service import Core

if TYPE_CHECKING:
    from switchboard.config import Config

DEFAULT_TIMEOUT_S = 180.0


class NoAccount(Exception):
    """No Claude account can take the call now: the caller waits."""


# 056 Task 1: the tokens a call reported (spec 2026-11-03-056 D1, D3)
@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def minus(self, other: "Usage") -> "Usage | None":
        """The difference, or None when any counter went down (a reset)."""
        d = Usage(*(a - b for a, b in zip(self.counts(), other.counts(), strict=True)))
        return None if min(d.counts()) < 0 else d

    def counts(self) -> tuple[int, int, int, int]:
        return (self.input_tokens, self.output_tokens, self.cache_read_tokens,
                self.cache_write_tokens)  # fmt: skip


def result_usage(msg: Any) -> Usage | None:
    """A ResultMessage's tokens (`model_usage` summed over models, else the
    per-turn `usage`), the same parse as a run's (claude_signals); None when
    it reports none. Never an estimate."""
    from switchboard.runtimes.claude_signals import usage_sample

    s = usage_sample(msg, "call", 0)
    if s is None:
        return None
    return Usage(s.input_tokens, s.output_tokens, s.cache_read_tokens,
                 s.cache_write_tokens)  # fmt: skip


# end 056 Task 1


@dataclass(frozen=True)
class ModelResult:
    text: str
    usage_usd: float = 0.0
    usage: Usage | None = None  # 056 Task 1


def resolve_account(core: Core, config: "Config") -> Any:
    from switchboard.core import capacity

    sel = capacity.select_account(core, "claude", ignore_busy=True)
    for a in config.accounts:
        if a.provider == "claude" and a.alias == sel.alias:
            return a
    raise NoAccount("no Claude account is usable for a model call")


def account_alias(core: Core, config: "Config") -> str | None:
    try:
        return str(resolve_account(core, config).alias)
    except NoAccount:
        return None


async def call_model(
    core: Core,
    config: "Config",
    *,
    system: str,
    prompt: str,
    model: str | None,
    max_tokens: int | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> ModelResult:
    from switchboard.runtimes.egress import plan_for
    from switchboard.runtimes.env import model_key_envs
    from switchboard.runtimes.home_confine import home_confinement
    from switchboard.runtimes.sandbox import isolation_options

    account = resolve_account(core, config)
    s = config.settings
    isolation = isolation_options(
        account.config_dir,
        s.sandbox,
        deny_read=config.sandbox_deny_read(),
        home=home_confinement(config),
        egress=plan_for("read_only", None, config),
        keep_env=model_key_envs(config).get(account.config_dir, ()),
    )
    return await ask_isolated(
        prompt, system=system, model=model, timeout_s=timeout_s,
        cli_path=s.worker_cli, isolation=isolation, max_tokens=max_tokens,
    )  # fmt: skip


async def ask_isolated(
    prompt: str,
    *,
    system: str,
    model: str | None,
    timeout_s: float,
    cli_path: Path | None,
    isolation: dict[str, Any],
    max_tokens: int | None = None,
) -> ModelResult:
    """The call itself, on `isolation_options(...)` of the account to use."""
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    if max_tokens is not None:
        isolation = {
            **isolation,
            "env": {
                **isolation.get("env", {}),
                "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens),
            },
        }
    with tempfile.TemporaryDirectory(prefix="sb-model-") as cwd:
        os.chmod(cwd, 0o755)  # worker_cli runs the CLI as the worker user
        options = ClaudeAgentOptions(
            model=model,
            cwd=cwd,
            cli_path=cli_path,
            tools=[],
            allowed_tools=[],
            mcp_servers={},
            strict_mcp_config=True,
            setting_sources=[],
            max_turns=1,
            system_prompt=system,
            **isolation,
        )
        async with asyncio.timeout(timeout_s):
            async with aclosing(query(prompt=prompt, options=options)) as stream:
                async for msg in stream:
                    if isinstance(msg, ResultMessage):
                        if msg.is_error:
                            raise RuntimeError("the model call failed")
                        return ModelResult(
                            msg.result or "",
                            float(msg.total_cost_usd or 0.0),
                            result_usage(msg),  # 056 Task 1
                        )
    raise RuntimeError("the model stream ended without a result")


class ModelClient:
    def __init__(self, core: Core, config: "Config") -> None:
        self.core = core
        self.config = config

    def account(self) -> str | None:
        return account_alias(self.core, self.config)

    async def ask(
        self,
        prompt: str,
        *,
        system: str,
        model: str | None,
        max_tokens: int | None = None,
        # 087 T7: doc pages wait 300 s (R34)
        timeout_s: float = DEFAULT_TIMEOUT_S,
        # end 087 T7
    ) -> ModelResult:
        return await call_model(
            self.core, self.config, system=system, prompt=prompt, model=model,
            max_tokens=max_tokens,
            timeout_s=timeout_s,  # 087 T7
        )  # fmt: skip
