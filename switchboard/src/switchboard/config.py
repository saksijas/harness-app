import argparse  # M3c Task 6 fixes
import base64
import binascii
import logging
import os  # M3c Task 6 fixes
import re  # M4 Task 1
import stat  # M4 final security review (I4)
import string  # 073
import sys  # fullaccess fixes
import warnings  # P1 Task 3
from collections.abc import (  # fullaccess: Callable
    Callable,
    Collection,
    Mapping,
    MutableMapping,
)
from functools import partial  # fullaccess
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,  # M4 Task 1
    Field,
    PrivateAttr,  # M3c Task 9
    StrictBool,  # local binding
    StringConstraints,  # 087 T1
    ValidationError,  # M4S final fix B
    field_validator,
    model_validator,
)

from switchboard.core.personas import ROLES, SKILL_RE
from switchboard.egress.hosts import DEFAULT_MODEL_HOSTS, validate_hosts  # M4S Task 4
from switchboard.pr_review.config import CredentialRef  # 081
from switchboard.runtimes import connectors as connector_rules  # Connectors Task 2

TELEGRAM_TOKEN_ENV = "SWITCHBOARD_TELEGRAM_TOKEN"
GOOGLE_CLIENT_SECRET_ENV = "SWITCHBOARD_GOOGLE_CLIENT_SECRET"
VAPID_PRIVATE_KEY_ENV = "SWITCHBOARD_VAPID_PRIVATE_KEY"
# Every secret the daemon reads from its environment: popped at startup and
# blanked in every agent CLI environment (runtimes/sandbox.py).
SECRET_ENVS = (TELEGRAM_TOKEN_ENV, GOOGLE_CLIENT_SECRET_ENV, VAPID_PRIVATE_KEY_ENV)
# The dashboard build (web-ui/dist next to src/) in a source checkout.
DEFAULT_DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "web-ui" / "dist"

# M4S Task 3: github.com is no longer a default. It accepts uploads, so any
# auto-allowed command could push or exfiltrate to it (audit 1c/5b). An
# operator may still list it in sandbox.network_allowed_domains. Task 4
# empties this tuple and moves package hosts to per-repo egress.hosts.
# M4S Task 4: empty (S2). Kept (never deleted): package hosts are per repo
# now (`egress.hosts`), so nothing is reachable by default. npm's registry
# accepts `npm publish` with any token: an upload channel nobody chose.
DEFAULT_SANDBOX_DOMAINS: tuple[str, ...] = ()
# end M4S Task 4
# end M4S Task 3
# M4S final fix B: the fix for a refused sandbox.network_allowed_domains
# entry (config load) and for a non-empty list on a server (doctor).
SANDBOX_DOMAINS_FIX = (
    "list each host exactly, without `*`, in the egress.hosts of the repos "
    "that need it (repos.yaml) and drop it from sandbox.network_allowed_domains; "
    "on a server this list never reaches the namespace proxy, so run "
    "`switchboard egress render` and the egress-setup step it prints afterwards"
)
# end M4S final fix B


# M4S Task 19: model-provider credentials. A worker's model credential comes
# from its account dir only; every one of these names is scrubbed from the
# Claude CLI env (blanked) and never passes the Codex allowlist, unless the
# account names its own provider's key in `model_key_env` (doctor WARNs).
# Inherited, a key reaches every sandboxed command the CLI starts, and on
# macOS any same-user process can read the CLI's launch env.
CLAUDE_CREDENTIAL_ENVS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
)
CODEX_CREDENTIAL_ENVS = ("OPENAI_API_KEY", "CODEX_API_KEY", "AZURE_OPENAI_API_KEY")
MODEL_CREDENTIAL_ENVS: tuple[str, ...] = (
    *CLAUDE_CREDENTIAL_ENVS,
    *CODEX_CREDENTIAL_ENVS,
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
)
PROVIDER_CREDENTIAL_ENVS = {
    "claude": CLAUDE_CREDENTIAL_ENVS,
    "codex": CODEX_CREDENTIAL_ENVS,
}
# end M4S Task 19


SHARED_TEXT = "shared with another tool"  # 038


class AccountConfig(BaseModel):
    alias: str
    provider: Literal["claude", "codex"]
    config_dir: Path
    max_runs: int = 1
    # M4S Task 19: the one model-credential env name this account's runs may
    # inherit from the daemon (None: the account dir's login only).
    model_key_env: str | None = None
    # 038: an account another tool also drains (e.g. a PR-review bot on the
    # same ChatGPT login); reviews prefer another runtime while one can run.
    shared: bool = False
    shared_reason: str | None = Field(default=None, max_length=200)

    @property
    def shared_label(self) -> str:
        why = (self.shared_reason or "").strip()
        return f"{SHARED_TEXT} ({why})" if why else SHARED_TEXT

    # end 038

    @model_validator(mode="after")
    def _own_provider_key(self) -> Self:
        allowed = PROVIDER_CREDENTIAL_ENVS[self.provider]
        if self.model_key_env is not None and self.model_key_env not in allowed:
            raise ValueError(
                f"account {self.alias}: model_key_env must be one of "
                f"{', '.join(allowed)} (a {self.provider} model credential)"
            )
        return self

    # end M4S Task 19


# M4 Task 1: per-repo delivery settings (spec §5, §6.3, §8) and the daemon's
# delivery settings. Defined before RepoConfig, whose fields use them.
# M4 Task 1 fixes: the owner cannot start with '-' (an option to gh/git);
# GitHub's own length limits (owner 39, name 100).
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
# Plan docs PR: a repo-relative directory for docs PRs (plan_docs_dir).
PLAN_DOCS_DIR_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
# end Plan docs PR


# Plan paths: one rule for plan_docs_dir and a repo's own AGENTS.md rule
def plan_dir_or_none(value: str) -> str | None:
    """`value` as a plain repo-relative directory (no trailing slash), or
    None: absolute, '..', '.', an empty part, `.git` or other characters."""
    s = value.strip()
    s = s if s.startswith("/") else s.rstrip("/")
    parts = s.split("/")
    if (
        not s
        or s.startswith("/")
        or not PLAN_DOCS_DIR_RE.fullmatch(s)
        or any(p in ("", ".", "..") for p in parts)
        or parts[0].casefold() == ".git"
    ):
        return None
    return s


# end Plan paths
# end M4 Task 1 fixes
CHECK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _relative_inside(value: str, what: str, *, allow_dot: bool = False) -> str:
    """A relative POSIX path with no '..', no NUL, not absolute, not empty."""
    if not value or "\0" in value or value.startswith(("/", "~")):
        raise ValueError(f"{what} must be a relative path inside the checkout")
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise ValueError(f"{what} must not contain '..'")
    # M4 Task 1 fixes: one spelling per path ('./a' and 'a//b' fold), '.'
    # (the checkout itself) only where the caller allows it, and never the
    # git dir or anything in it (case-folded: macOS volumes ignore case).
    normal = str(PurePosixPath(value))
    if normal == "." and not allow_dot:
        raise ValueError(f"{what} must name a path inside the checkout, not '.'")
    if any(p.lower() == ".git" for p in parts):
        raise ValueError(f"{what} must not be .git or inside it")
    # end M4 Task 1 fixes
    return normal


# P1 Task 3: the operator's copy-list and a repo's concurrency (roadmap 018).
with warnings.catch_warnings():
    # `copy` is the operator's key (018 W3); it shadows BaseModel.copy, which
    # pydantic deprecated for model_copy.
    warnings.filterwarnings("ignore", message='Field name "copy"')

    class WorkspaceConfig(BaseModel):
        """`workspace:` of a repo: files outside git a new build worktree
        gets a copy of (`core/workspace_copy.py`)."""

        model_config = ConfigDict(extra="forbid")
        copy: list[str] = Field(default_factory=list)

        @field_validator("copy")
        @classmethod
        def _copy_inside(cls, v: list[str]) -> list[str]:
            return [_relative_inside(e, f"workspace.copy entry {e!r}") for e in v]


# end P1 Task 3


class ValidationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    run: list[str] = Field(min_length=1, max_length=64)  # argv, never a shell string
    cwd: str = "."
    timeout_seconds: int = Field(default=1200, ge=1, le=7200)
    required: bool = True
    network: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not CHECK_NAME_RE.fullmatch(v):
            raise ValueError("name: lowercase letters, digits, '-', '_', at most 32")
        return v

    @field_validator("run")
    @classmethod
    def _argv(cls, v: list[str]) -> list[str]:
        for word in v:
            if not word or len(word) > 1000 or "\0" in word:
                raise ValueError("each argv word must be 1..1000 characters, no NUL")
        return v

    @field_validator("cwd")
    @classmethod
    def _cwd(cls, v: str) -> str:
        return _relative_inside(v, "cwd", allow_dot=True)  # M4 Task 1 fixes


class ValidationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commands: list[ValidationCommand] = Field(default_factory=list, max_length=20)
    # M4S Task 9: UNUSED. Validation is always offline (spec §5.7): a
    # `network: true` command is refused whatever these say. Kept so existing
    # repos.yaml files still load; load_config warns when one is set.
    # Was (plan review I3): the macOS laptop opt-in for `network: true`.
    macos_network: bool = False
    # M4S Task 9: UNUSED, as above. Was (M4 final security review I3): the
    # same opt-in on a Linux laptop.
    linux_network: bool = False
    # end M4S Task 9

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        names = [c.name for c in self.commands]
        if len(set(names)) != len(names):
            raise ValueError("validation command names must be unique")
        return self


class ReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checklist: str | None = None  # read at base_sha with `git show` (spec §6.3)

    @field_validator("checklist")
    @classmethod
    def _checklist(cls, v: str | None) -> str | None:
        return None if v is None else _relative_inside(v, "review.checklist")

    # 015 (W6): the documents a candidate is held to (a spec, a lifecycle
    # doc), read with the checklist at the default branch's tip and fenced
    # into composed build and review agents' prompts (compose/review_docs)
    target_documents: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("target_documents")
    @classmethod
    def _targets(cls, v: list[str]) -> list[str]:
        out = [_relative_inside(x, "review.target_documents") for x in v]
        if len(set(out)) != len(out):
            raise ValueError("review.target_documents lists a path twice")
        return out

    # end 015
    # 076 Task 2: open_pr only on a head a composed review passed
    required_before_pr: bool = False
    # end 076 Task 2
    # 076b: Core reviews each 013 plan task's pushed head with a composed
    # review agent before it opens that task's PR (compose/plan_run.py)
    per_plan_task: bool = False
    # end 076b


class PublishConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft: bool = False  # D13: approved PRs open ready for review unless true


class DeliverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_correction_cycles: int = Field(default=5, ge=1, le=20)  # D4
    output_retries: int = Field(default=2, ge=0, le=5)
    fixup_cap: int = Field(default=2, ge=0, le=5)  # per candidate (spec §3.2)
    rebuild_cap: int = Field(default=2, ge=0, le=5)  # per workflow (spec §8.5)
    routine_answer_minutes: int = Field(default=10, ge=1, le=1440)
    # Plan review I7 (unattended): Codex's experimentalApi + dynamic tools stay
    # off until live checklist item (c) passes; off, a Codex worker's questions
    # go to the operator as `decision` questions (requestUserInput).
    codex_routine_tool: bool = False
    # Server: the sudo hop deploy/check-worker-cli. None: laptop mode, the
    # daemon starts bwrap (Linux) or sandbox-exec (macOS) itself (Task 5).
    check_worker_cli: Path | None = None
    # Where daemon-owned validation logs go; None: <db dir>/validation.
    validation_log_dir: Path | None = None

    # M4 Task 1 fixes: the same rule plugin_dir follows (no daemon-cwd paths).
    @field_validator("validation_log_dir")
    @classmethod
    def _validation_log_dir_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("delivery.validation_log_dir must be an absolute path")
        return v

    # end M4 Task 1 fixes

    # M5 Task 2: the executor for newly admitted workflows (spec §7.1, E10)
    # and the graph saves file (None: <db dir>/graph-saves.sqlite).
    executor: Literal["python", "langgraph"] = "python"
    graph_saves: Path | None = None

    @field_validator("graph_saves")
    @classmethod
    def _graph_saves_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("delivery.graph_saves must be an absolute path")
        return v

    # end M5 Task 2


# end M4 Task 1


# M4L Task 1: Linear intake settings (M4L spec §9). Linear is on only when
# Settings.linear_config_dir is set (the daemon-only key file lives there).
# The team-key shape doctor's `linear mapping` check (M4L Task 9) names odd
# `linear_team` values with (RepoConfig keeps linear_team unvalidated).
# 091 Task 7 fix 2: a team key may start with a digit (1ALL) but holds a letter
LINEAR_TEAM_RE = re.compile(r"^(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,10}$")
# end 091 Task 7 fix 2


class LinearSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="switchboard", min_length=1, max_length=80)
    poll_seconds: int = Field(default=60, ge=15, le=3600)
    auto_start: bool = True  # L6
    require_own_label: bool = True  # U11: only labels the key's user added
    max_open: int = Field(default=3, ge=1, le=20)  # U12
    max_comments: int = Field(default=30, ge=0, le=100)  # U9
    write_back: bool = True  # U13
    write_state: bool = True  # U14
    started_state: str = Field(default="In Progress", min_length=1, max_length=80)
    review_state: str = Field(default="In Review", min_length=1, max_length=80)
    # 082 (spec 2026-11-12-082 D2): before a pasted or chat task starts, a
    # tool-less judge picks an open ticket of the repo's team to reuse, or
    # Switchboard creates one. Off by default.
    ticket_judge: bool = False
    ticket_judge_days: int = Field(default=60, ge=1, le=365)
    ticket_judge_model: str = Field(default="claude-haiku-5-5", min_length=1)
    # end 082


# end M4L Task 1


# M4b Task 1
class StackReviewSettings(BaseModel):
    """M4b stack reviews (M4b spec §11)."""

    model_config = ConfigDict(extra="forbid")

    max_prs: int = Field(default=8, ge=1, le=20)
    freshness_cache_seconds: int = Field(default=60, ge=10, le=3600)
    check_min_seconds: int = Field(default=10, ge=1, le=600)  # "Check now" spacing
    snapshot_timeout_seconds: int = Field(default=120, ge=10, le=600)
    max_commits_per_pr: int = Field(default=250, ge=10, le=1000)
    max_files_per_pr: int = Field(default=200, ge=10, le=1000)
    max_body_excerpt: int = Field(default=8000, ge=0, le=32000)


# end M4b Task 1


# M4R Task 1: heartbeat, budget and hook settings (M4R spec §7.3, §8, §9).
# Every nested model forbids unknown keys. RepoConfig.hooks and
# Settings.heartbeat/.budget/.hooks/.silent_minutes() are at the end of
# their classes, fenced the same way.
class HeartbeatSettings(BaseModel):
    """`switchboard.yaml` `heartbeat:` (spec §3.4, §8)."""

    model_config = ConfigDict(extra="forbid")

    # None: Settings.stall_minutes (Settings.silent_minutes() reads both).
    silent_minutes: int | None = Field(default=None, ge=5, le=1440)
    no_progress_minutes: int = Field(default=45, ge=5, le=1440)
    loop_window: int = Field(default=12, ge=4, le=100)
    loop_distinct_max: int = Field(default=2, ge=1, le=20)
    tool_idle_minutes: int = Field(default=15, ge=1, le=1440)
    tool_max_minutes: int = Field(default=90, ge=5, le=1440)
    session_gone_seconds: int = Field(default=120, ge=10, le=3600)
    # Pair Task 18: a starting/running run with no session id this long is
    # `never_started` (the crash path: restarted once, then one question).
    # Pair Task 11: capped below run_recovery.CRASH_WINDOW (30 min), so a
    # restarted run that never starts either is the second crash (one
    # question), never restarted again.
    session_start_seconds: int = Field(default=300, ge=30, le=1500)
    # end Pair Task 11
    # end Pair Task 18
    git_probe_seconds: int = Field(default=60, ge=15, le=600)
    auto_restart: bool = True  # false: every stall asks
    # Pair Task 4 (noise fix 9): the first stall is Unread; on, it also
    # writes a notice row to the web's messages (never Telegram).
    notify_first_stall: bool = False

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        for low, high in (
            ("loop_distinct_max", "loop_window"),
            ("tool_idle_minutes", "tool_max_minutes"),
        ):
            if getattr(self, low) >= getattr(self, high):
                raise ValueError(
                    f"heartbeat.{low} ({getattr(self, low)}) must be less than "
                    f"heartbeat.{high} ({getattr(self, high)})"
                )
        return self


class CodexPrices(BaseModel):
    """USD per million tokens, for estimating Codex cost (spec §7.1)."""

    model_config = ConfigDict(extra="forbid")

    input: float = Field(ge=0)
    cached_input: float = Field(ge=0)
    output: float = Field(ge=0)


class BudgetSettings(BaseModel):
    """`switchboard.yaml` `budget:` (spec §7.3). A cap of 0 is off."""

    model_config = ConfigDict(extra="forbid")

    max_task_minutes: int = Field(default=180, ge=0)  # agent time
    max_task_tokens: int = Field(default=20_000_000, ge=0)
    max_task_cost_usd: float = Field(default=60.0, ge=0)
    extend_percent: int = Field(default=50, ge=10, le=500)
    codex_usd_per_mtok: CodexPrices | None = None  # None: Codex cost unknown
    # 056 Task 3: fleet spend caps per UTC day and week (0 is off): crossing
    # one drains crew (or holds new starts); and budget_mode frugal's model
    # for helpers, judges and asks (spec 2026-11-03-056 D10, D12)
    daily_usd: float = Field(default=0.0, ge=0)
    weekly_usd: float = Field(default=0.0, ge=0)
    frugal_model: str = Field(default="claude-haiku-5-5", min_length=1)
    # end 056 Task 3


HookPhase = Literal[
    "after_create", "before_run", "after_run", "before_publish", "before_remove"
]
HOOK_PHASES: tuple[str, ...] = (
    "after_create",
    "before_run",
    "after_run",
    "before_publish",
    "before_remove",
)
# The outside reviewer's policy (spec §9.2, H1-H3): setup and the push gate
# are fatal by default, reporting phases are not.
DEFAULT_FATAL: dict[str, bool] = {
    "after_create": True,
    "before_run": True,
    "after_run": False,
    "before_publish": True,
    "before_remove": False,
}
HookEvent = Literal[
    "stalled", "cap_reached", "question", "delivered", "cancelled", "failed"
]
HOOK_EVENTS: tuple[str, ...] = (
    "stalled",
    "cap_reached",
    "question",
    "delivered",
    "cancelled",
    "failed",
)
# Only these have an open step a fatal event hook could fail (R19).
FATAL_EVENTS: tuple[str, ...] = ("stalled", "cap_reached", "question")
EVENT_HOOK_NOT_FATAL = (
    "event hooks on delivered/cancelled/failed report; they cannot stop work (M4R)"
)


def _unique_names(items: list[Any], what: str) -> None:
    names = [i.name for i in items]
    if len(set(names)) != len(names):
        raise ValueError(f"{what} names must be unique")


class WorkspaceHook(BaseModel):
    """`repos.yaml` `hooks:` entry (spec §9.3; H4: operator config only).
    The same rules as ValidationCommand: argv, never a shell string."""

    model_config = ConfigDict(extra="forbid")

    name: str
    phase: HookPhase
    run: list[str] = Field(min_length=1, max_length=64)
    cwd: str = "."
    timeout_seconds: int = Field(default=600, ge=1, le=3600)
    fatal: bool | None = None  # None: DEFAULT_FATAL[phase]

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not CHECK_NAME_RE.fullmatch(v):
            raise ValueError("name: lowercase letters, digits, '-', '_', at most 32")
        return v

    @field_validator("run")
    @classmethod
    def _argv(cls, v: list[str]) -> list[str]:
        for word in v:
            if not word or len(word) > 1000 or "\0" in word:
                raise ValueError("each argv word must be 1..1000 characters, no NUL")
        return v

    @field_validator("cwd")
    @classmethod
    def _cwd(cls, v: str) -> str:
        return _relative_inside(v, "cwd", allow_dot=True)

    @property
    def is_fatal(self) -> bool:
        return DEFAULT_FATAL[self.phase] if self.fatal is None else self.fatal


class EventHook(BaseModel):
    """`switchboard.yaml` `hooks.events` entry (spec §9.5). `command` is
    absolute here; its owner, mode and location are checked when it is
    loaded and run (Task 7)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    on: list[HookEvent] = Field(min_length=1)
    command: Path
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    fatal: bool = False

    @model_validator(mode="before")
    @classmethod
    def _yaml_on_key(cls, data: Any) -> Any:
        # PyYAML reads an unquoted `on:` key as the boolean true (YAML 1.1),
        # so the spec's own YAML would not load: take it as `on`.
        if isinstance(data, dict) and True in data and "on" not in data:
            data = {("on" if k is True else k): v for k, v in data.items()}
        return data

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not CHECK_NAME_RE.fullmatch(v):
            raise ValueError("name: lowercase letters, digits, '-', '_', at most 32")
        return v

    @field_validator("command")
    @classmethod
    def _absolute(cls, v: Path) -> Path:
        if not v.is_absolute() or "\0" in str(v):
            raise ValueError("hooks.events command must be an absolute path")
        return Path(os.path.normpath(v))

    @model_validator(mode="after")
    def _fatal_only_where_a_step_is_open(self) -> Self:
        if self.fatal and not set(self.on) <= set(FATAL_EVENTS):
            raise ValueError(EVENT_HOOK_NOT_FATAL)
        return self


class HooksSettings(BaseModel):
    """`switchboard.yaml` `hooks:` (spec §9.5)."""

    model_config = ConfigDict(extra="forbid")

    events: list[EventHook] = Field(default_factory=list, max_length=20)

    @field_validator("events")
    @classmethod
    def _unique(cls, v: list[EventHook]) -> list[EventHook]:
        _unique_names(v, "hooks.events")
        return v


# end M4R Task 1


# M4S Task 4: egress allowlists (M4S spec §5.4, §12; E2, E3, S2, S10).
# Exact hostnames only, validated by egress.hosts (the one validator): a
# wildcard is a config error, never widened or ignored.
class RepoEgress(BaseModel):
    """`repos.yaml` `egress:`: the exact hosts this repo's builder may reach
    (its namespace on a server, its Claude Bash sandbox everywhere). Empty:
    model hosts only."""

    model_config = ConfigDict(extra="forbid")

    hosts: list[str] = Field(default_factory=list)

    @field_validator("hosts")
    @classmethod
    def _exact_hosts(cls, v: list[str]) -> list[str]:
        return validate_hosts(v, "egress.hosts")


EgressRuntime = Literal["claude", "codex"]


def _default_model_hosts() -> dict[EgressRuntime, list[str]]:
    return {k: list(v) for k, v in DEFAULT_MODEL_HOSTS.items()}  # type: ignore[misc]


class EgressSettings(BaseModel):
    """`switchboard.yaml` `egress:`. mode auto: namespaces and the proxy in
    server mode, best effort on a laptop; off: laptop only (a config error
    in server mode). model_hosts: every namespace reaches their union; a
    runtime left out keeps its S10 default."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "off"] = "auto"
    # Where `switchboard egress render` writes (server; Task 10's default).
    staging_dir: Path | None = None
    model_hosts: dict[EgressRuntime, list[str]] = Field(
        default_factory=_default_model_hosts
    )

    # M4S final fix B: `mode: off` written unquoted is YAML 1.1's false.
    @field_validator("mode", mode="before")
    @classmethod
    def _yaml_off(cls, v: Any) -> Any:
        return "off" if v is False else v

    # end M4S final fix B

    @field_validator("staging_dir")
    @classmethod
    def _staging_dir_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("egress.staging_dir must be an absolute path")
        return v

    @field_validator("model_hosts")
    @classmethod
    def _model_hosts(
        cls, v: dict[EgressRuntime, list[str]]
    ) -> dict[EgressRuntime, list[str]]:
        merged = _default_model_hosts()
        for runtime, hosts in v.items():
            merged[runtime] = validate_hosts(hosts, f"egress.model_hosts.{runtime}")
        return merged

    def all_model_hosts(self) -> tuple[str, ...]:
        """The union of every runtime's model hosts, sorted (sb-ro's list)."""
        return tuple(sorted({h for hosts in self.model_hosts.values() for h in hosts}))


# end M4S Task 4


# Connectors Task 2: subscription connectors (plan 2026-10-20 §2.1). Empty
# lists (the default) change nothing anywhere.
# orchestrator/agent.WAKE_TIMEOUT_SECONDS (600) minus room for the turn: an
# approval wait must end inside the wake (tests/test_connectors.py pins it).
APPROVAL_TIMEOUT_MIN = 30
APPROVAL_TIMEOUT_MAX = 600 - 120


class ConnectorHosts(BaseModel):
    """`connectors.hosts`: what each engine's connectors reach (server mode:
    the `sb-mcp` namespace and opted-in repos' builder namespaces)."""

    model_config = ConfigDict(extra="forbid")

    claude: list[str] = Field(
        default_factory=lambda: list(connector_rules.DEFAULT_HOSTS["claude"])
    )
    codex: list[str] = Field(
        default_factory=lambda: list(connector_rules.DEFAULT_HOSTS["codex"])
    )

    @field_validator("claude", "codex")
    @classmethod
    def _exact_hosts(cls, v: list[str], info: Any) -> list[str]:
        return validate_hosts(v, f"connectors.hosts.{info.field_name}")


class ConnectorsSettings(BaseModel):
    """`switchboard.yaml` `connectors:`. `claude` / `codex`: the subscription
    connectors that may load (the names the CLI reports: claude.ai's display
    names, Codex app ids); the orchestrator uses `claude` whenever it is not
    empty, a repo's planner and builder runs only with `repos.yaml`
    `connectors: true`. `read_tools`: fnmatch patterns of the bare tool name
    that run unasked; every other tool is a write the operator allows or
    denies. `approval_timeout_seconds`: how long the orchestrator waits for
    that answer."""

    model_config = ConfigDict(extra="forbid")

    claude: list[str] = Field(default_factory=list)
    codex: list[str] = Field(default_factory=list)
    read_tools: list[str] = Field(
        default_factory=lambda: list(connector_rules.DEFAULT_READ_TOOLS)
    )
    approval_timeout_seconds: int = Field(
        default=300, ge=APPROVAL_TIMEOUT_MIN, le=APPROVAL_TIMEOUT_MAX
    )
    hosts: ConnectorHosts = Field(default_factory=ConnectorHosts)

    @field_validator("claude", "codex")
    @classmethod
    def _names(cls, v: list[str], info: Any) -> list[str]:
        what = f"connectors.{info.field_name}"
        if len(v) > connector_rules.MAX_NAMES:
            raise ValueError(f"{what}: at most {connector_rules.MAX_NAMES} connectors")
        out: list[str] = []
        for name in v:
            if problem := connector_rules.name_problem(name):
                raise ValueError(f"{what}: {problem}")
            out.append(name.strip())
        if len({n.casefold() for n in out}) != len(out):
            raise ValueError(f"{what}: duplicate connector name")
        return out

    @field_validator("read_tools")
    @classmethod
    def _read_tools(cls, v: list[str]) -> list[str]:
        if len(v) > connector_rules.MAX_PATTERNS:
            raise ValueError(
                f"at most {connector_rules.MAX_PATTERNS} connectors.read_tools"
            )
        for pattern in v:
            if problem := connector_rules.pattern_problem(pattern):
                raise ValueError(problem)
        return v

    def names(self, runtime: str) -> list[str]:
        return list(self.claude if runtime == "claude" else self.codex)

    def on(self, runtime: str) -> bool:
        return bool(self.names(runtime))

    def any(self) -> bool:
        return bool(self.claude or self.codex)

    def hosts_of(self, runtimes: Collection[str]) -> tuple[str, ...]:
        """The connector hosts of each of `runtimes` with a connector listed."""
        out: set[str] = set()
        for runtime in runtimes:
            if self.on(runtime):
                out |= set(getattr(self.hosts, runtime))
        return tuple(sorted(out))


# end Connectors Task 2


# M4S Task 20: the pre-PR exfiltration scan (workflow/exfil_scan.py).
MAX_IGNORE_PATTERNS = 100
MAX_IGNORE_PATTERN = 200


# 081: a repo's CI rules (repos.yaml `ci:`), matched on a check's base name
# (`ci/circleci: A/B` -> `B`) or its full name. `approve_holds` is the opt-in:
# only the CircleCI approval holds named here are ever approved.
class RepoCiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ignore_checks: list[str] = Field(default_factory=list, max_length=100)
    approve_holds: list[str] = Field(default_factory=list, max_length=50)


# end 081


class ExfilScanConfig(BaseModel):
    """`repos.yaml` `exfil_scan:` (operator config only; nothing in the repo
    can set it). `ignore_paths`: path patterns (`PurePosixPath.full_match`,
    `**` spans directories) the scan skips, for test fixtures that hold
    fake secrets on purpose. A pattern that matches every path, an absolute
    one or one with `..` is a config error."""

    model_config = ConfigDict(extra="forbid")

    ignore_paths: list[str] = Field(default_factory=list)

    @field_validator("ignore_paths")
    @classmethod
    def _narrow_patterns(cls, v: list[str]) -> list[str]:
        if len(v) > MAX_IGNORE_PATTERNS:
            raise ValueError(f"at most {MAX_IGNORE_PATTERNS} exfil_scan.ignore_paths")
        for p in v:
            parts = p.split("/")
            if not p.strip() or len(p) > MAX_IGNORE_PATTERN:
                raise ValueError(f"exfil_scan.ignore_paths: bad pattern {p[:40]!r}")
            if p.startswith("/") or ".." in parts or "" in parts:
                raise ValueError(
                    f"exfil_scan.ignore_paths: {p!r} must be a relative path "
                    "pattern without `..`"
                )
            if all(set(part) <= {"*"} for part in parts):
                raise ValueError(
                    f"exfil_scan.ignore_paths: {p!r} matches every path; name "
                    "the fixture directory (e.g. tests/fixtures/**)"
                )
        return v


# end M4S Task 20


# P3 Task 2: how `switchboard eval harvest` runs a repo's tests over the
# hidden test files of a merged PR (argv; the files' repo-root paths are
# appended to `test_runner`). `setup` runs first, offline, at each commit
# (an offline dependency install); its failure rejects the PR as
# `offline_install_failed`.
class EvalHarvestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    test_runner: list[str] = Field(min_length=1, max_length=64)
    setup: list[list[str]] = Field(default_factory=list, max_length=10)
    timeout_seconds: int = Field(default=600, ge=1, le=7200)
    # P3 Task 4: each scored accept command's own limit (None: timeout_seconds)
    accept_timeout_seconds: int | None = Field(default=None, ge=1, le=7200)
    # end P3 Task 4

    @field_validator("test_runner")
    @classmethod
    def _runner(cls, v: list[str]) -> list[str]:
        for word in v:
            if not word or len(word) > 1000 or "\0" in word:
                raise ValueError("each argv word must be 1..1000 characters, no NUL")
        return v

    @field_validator("setup")
    @classmethod
    def _setup(cls, v: list[list[str]]) -> list[list[str]]:
        for argv in v:
            if not argv or len(argv) > 64:
                raise ValueError("each setup command is an argv of 1..64 words")
            if any(not w or len(w) > 1000 or "\0" in w for w in argv):
                raise ValueError("each argv word must be 1..1000 characters, no NUL")
        return v


# end P3 Task 2


# 073 Human QA: a named tester checks the PR before the operator's merge
# (spec 2026-11-10-073-human-qa-design). Reached on GitHub: Core's PR
# comment @mentions them; they answer `/qa pass` or `/qa fail <notes>`.
QA_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
QA_NAME_RE = re.compile(r"^[\w .'-]{1,40}$")
QA_PREVIEW_KEYS = frozenset({"number", "branch"})


class QaTester(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    github: str

    @field_validator("name")
    @classmethod
    def _plain_name(cls, v: str) -> str:
        s = v.strip()
        if not QA_NAME_RE.fullmatch(s):
            raise ValueError(
                f"qa tester name must be 1 to 40 plain characters, got {v!r}"
            )
        return s

    @field_validator("github")
    @classmethod
    def _login(cls, v: str) -> str:
        s = v.strip().removeprefix("@")
        if not QA_LOGIN_RE.fullmatch(s):
            raise ValueError(f"qa tester github must be a GitHub login, got {v!r}")
        return s


class QaConfig(BaseModel):
    """`repos.yaml` `qa:`: the repo's Human QA stop (absent: off)."""

    model_config = ConfigDict(extra="forbid")

    testers: list[QaTester] = Field(min_length=1, max_length=5)
    # https template; `{number}` the PR's number, `{branch}` the task branch
    preview_url: str | None = Field(default=None, max_length=300)

    @field_validator("preview_url")
    @classmethod
    def _template(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        try:
            keys = {k for _, k, _, _ in string.Formatter().parse(s) if k is not None}
            s.format(number=1, branch="b")
        except (ValueError, IndexError, KeyError):
            keys = {"?"}
        if not s.startswith("https://") or not keys <= QA_PREVIEW_KEYS:
            raise ValueError(
                "qa preview_url must be an https link using only {number} and"
                f" {{branch}}, got {v!r}"
            )
        return s

    def preview(self, branch: str, number: int) -> str | None:
        if self.preview_url is None:
            return None
        return self.preview_url.format(number=number, branch=branch)


# end 073


# 087 T1
_DocPagesList = Annotated[
    list[Annotated[str, StringConstraints(max_length=80)]], Field(max_length=200)
]


class RepoDocPages(BaseModel):
    """A repo's opt-in to doc pages (spec 087 R1). `customers` and
    `deny_terms` guard the questions brief and never reach the model (R32)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    customers: _DocPagesList = Field(default_factory=list)
    deny_terms: _DocPagesList = Field(default_factory=list)


# end 087 T1


# 091 final fix I1
def _setup_path(v: Path | None) -> Path | None:
    """A native setup path (`agent_setup_from`, `native.user_setup_from`):
    `~` expanded, then absolute (RepoConfig._path_is_absolute's rule)."""
    if v is None:
        return None
    try:
        v = Path(v).expanduser()
    except RuntimeError:  # `~user` with no such user
        raise ValueError(f"setup path {v} must be an absolute path") from None
    if not v.is_absolute():
        raise ValueError(f"setup path {v} must be an absolute path")
    return Path(os.path.normpath(v))


# end 091 final fix I1


class RepoConfig(BaseModel):
    alias: str
    path: Path
    default_branch: str = "main"
    linear_team: str | None = None
    auto_allow_commands: list[str] = Field(default_factory=list)
    # Repo-native role skills: persona role -> the repo's own skill name.
    roles: dict[str, str] = Field(default_factory=dict)
    # Project .mcp.json / .codex MCP servers are off unless the operator opts in.
    allow_mcp: bool = False
    # M4 Task 1: delivery (spec §5, §6.3, §8). RepoConfig keeps extra="ignore"
    # (an older daemon still reads a newer repos.yaml); the nested models
    # forbid unknown keys, so a typo inside `validation:` fails at load.
    github: str | None = None  # owner/name; a trailing .git is stripped
    validation: ValidationConfig | None = None
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    doc_pages: RepoDocPages | None = None  # 087 T1
    publish: PublishConfig = Field(default_factory=PublishConfig)
    # M4L Task 1: with linear_team, routes a Linear issue to this repo (an
    # issue in that project; None: any project of the team). linear_team keeps
    # no validator (accepted as-is since M1; an odd value never routes).
    linear_project: str | None = Field(default=None, min_length=1, max_length=200)
    # end M4L Task 1
    # M4S Task 4: the exact hosts this repo's builder may reach (S2).
    egress: RepoEgress = Field(default_factory=RepoEgress)
    # end M4S Task 4
    # M4S Task 20: fixture paths the pre-PR exfiltration scan skips.
    exfil_scan: ExfilScanConfig = Field(default_factory=ExfilScanConfig)
    # end M4S Task 20
    # yolo mode: Claude runs of this repo's tasks run every Bash command
    # unasked (inside the Bash sandbox; runtimes/policy.decide). Off by
    # default; doctor WARNs per repo with it on.
    # Pair Task 20: None inherits switchboard.yaml `yolo` (on by default;
    # `repo_yolo`); a yolo run is never asked: what no grant covers is
    # denied with a reason to the agent, and Codex runs with approvals off.
    yolo: bool | None = None
    # end Pair Task 20
    # end yolo mode
    # fullaccess: this repo's build runs (Deliver builder and fix steps,
    # manual build tasks, composed build agents) and its validation run
    # with no sandbox, full network and the operator's environment. None
    # inherits switchboard.yaml `full_access` (on by default); a server
    # (worker_user) ignores it (`repo_full_access`).
    full_access: bool | None = None
    # end fullaccess
    # agents push: this repo's composed build agents push their own task
    # branch through Core (`git push origin HEAD[:<branch>]`: Core scans and
    # performs it). None inherits switchboard.yaml `agents_push`
    # (`repo_agents_push`: unset, on for a laptop and off on a server).
    agents_push: bool | None = None
    # end agents push
    # skip permissions: every Claude run of this repo starts in
    # `bypassPermissions` (`claude --dangerously-skip-permissions`): nothing
    # is asked but AskUserQuestion and connector writes, and Switchboard
    # denies nothing (runtimes/policy.decide). None inherits switchboard.yaml
    # `skip_permissions` (on by default; `repo_skip_permissions`).
    skip_permissions: bool | None = None
    # end skip permissions
    # 041: the Deliver plan gate approves the latest plan without asking
    # (the operator still merges every PR). None inherits switchboard.yaml
    # `auto_approve_plan` (off by default; `repo_auto_approve_plan`).
    auto_approve_plan: bool | None = None
    # end 041
    # 091 Task 1: native tasks (spec 2026-11-25-091 §5). `task_mode` None
    # inherits switchboard.yaml `native.default_mode` (`repo_task_mode`);
    # `agent_setup_from`: the original checkout whose `.claude` a native
    # task's worktree links; `reviewers`: who a native task's PRs ask.
    task_mode: Literal["composed", "native"] | None = None
    agent_setup_from: Path | None = None
    reviewers: list[str] = Field(default_factory=list)
    # end 091 Task 1
    # 062 stack on built: a plan task's dependents start once its PR is open
    # (built), without waiting for review approval. None inherits
    # switchboard.yaml `plan_stack_on_built` (`repo_plan_stack_on_built`).
    plan_stack_on_built: bool | None = None
    # end 062
    # P1 Task 3: files a new build worktree copies from the checkout; "serial":
    # at most one open delivery of this repo (admission holds the next).
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    concurrency: Literal["parallel", "serial"] = "parallel"
    # end P1 Task 3
    # P2b Task 1: poll this repo's GitHub issues (needs `github`).
    github_issues: bool = False
    # end P2b Task 1
    # P3 Task 2: `switchboard eval harvest` (None: the repo cannot be harvested)
    eval_harvest: EvalHarvestConfig | None = None
    # end P3 Task 2
    # Plan docs PR: where "Open docs PR" commits a plan-mode task's plan and
    # where a composed task's plan must be (None: the repo's own AGENTS.md or
    # CLAUDE.md rule, else docs/superpowers/specs when the base has it, else
    # docs/plans; workflow/plan_paths.py).
    plan_docs_dir: str | None = None
    # 063 agent notes: the operator's standing notes for this repo's composed
    # agents (where the database is, what never to run), in every first
    # prompt after Core's rules. Operator text, never an agent's.
    agent_notes: str | None = Field(default=None, max_length=4000)
    # end 063
    # Connectors Task 2: this repo's planner and builder runs get the
    # subscription connectors `switchboard.yaml` lists for their runtime
    # (never a reviewer, helper, Scout or Pair run). Doctor WARNs per repo.
    connectors: bool = False
    # end Connectors Task 2
    # 081: the CI watcher's per-repo rules (ignored checks, approved holds)
    ci: RepoCiConfig = Field(default_factory=RepoCiConfig)
    # end 081
    # 042 Task 1: builders and planners get the code graph (addendum A4);
    # `add_repo` writes true while code_graph.enabled. None/false: off.
    code_graph: bool | None = None
    # end 042 Task 1
    # 073 Human QA: the stop between review and merge (None: off)
    qa: QaConfig | None = None
    # end 073

    @field_validator("plan_docs_dir")
    @classmethod
    def _plan_docs_dir_inside(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = plan_dir_or_none(v)  # Plan paths
        if s is None:
            raise ValueError(
                f"plan_docs_dir must be a relative path inside the repo with "
                f"no '..' (e.g. docs/plans), got {v!r}"
            )
        return s

    # end Plan docs PR

    # P2b Task 1
    @model_validator(mode="after")
    def _github_issues_needs_slug(self) -> Self:
        if self.github_issues and self.github is None:
            raise ValueError("github_issues: true needs github (owner/name)")
        return self

    # end P2b Task 1

    # 073 Human QA
    @model_validator(mode="after")
    def _qa_needs_slug(self) -> Self:
        if self.qa is not None and self.github is None:
            raise ValueError(
                "qa needs github (owner/name): testers are asked on its PRs"
            )
        return self

    # end 073

    @field_validator("github")
    @classmethod
    def _github_slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip().removesuffix(".git")
        name = s.split("/")[-1] if "/" in s else ""
        if not SLUG_RE.fullmatch(s) or not name.strip("."):  # M4 Task 1 fixes
            raise ValueError(f"github must be owner/name, got {v!r}")
        return s

    # end M4 Task 1

    # 091 final fix I1: `~` expanded, then absolute, as `path` is
    @field_validator("agent_setup_from")
    @classmethod
    def _setup_path_is_absolute(cls, v: Path | None) -> Path | None:
        return _setup_path(v)

    # end 091 final fix I1

    # M3c final fixes: startup and `Config.reload_repos` both validate here.
    @field_validator("path")
    @classmethod
    def _path_is_absolute(cls, v: Path) -> Path:
        """A relative path would name a different directory per cwd (the
        daemon's, a CLI's): refused; `..` and trailing slashes are folded."""
        if not v.is_absolute():
            raise ValueError(f"repo path {v} must be an absolute path")
        return Path(os.path.normpath(v))

    @field_validator("roles")
    @classmethod
    def _roles_are_known_roles_and_plain_skill_names(
        cls, v: dict[str, str]
    ) -> dict[str, str]:
        for role, skill in v.items():
            if role not in ROLES:
                raise ValueError(f"unknown role {role!r}; one of {list(ROLES)}")
            if skill.lower() == "all" or not SKILL_RE.fullmatch(skill):
                raise ValueError(f"{skill!r} is not a plain skill name")
        return v

    # M4R Task 1: workspace hooks (spec §9.3). Operator config only (H4):
    # RepoAdds refuses a `hooks` key (Task 8), nothing else writes them.
    hooks: list[WorkspaceHook] = Field(default_factory=list, max_length=20)

    @field_validator("hooks")
    @classmethod
    def _unique_hooks(cls, v: list[WorkspaceHook]) -> list[WorkspaceHook]:
        _unique_names(v, "hook")
        return v

    # end M4R Task 1


class SandboxConfig(BaseModel):
    """Claude Code bash sandbox for agent sessions (workers and orchestrator)."""

    enabled: bool = True
    network_allowed_domains: list[str] = Field(
        default_factory=lambda: list(DEFAULT_SANDBOX_DOMAINS)
    )
    # Commands that run outside the sandbox (still behind can_use_tool).
    excluded_commands: list[str] = Field(default_factory=list)
    # Local binding: sandboxed commands may listen on localhost ports (dev
    # servers, tests that start a server). macOS only (Claude Code's
    # network.allowLocalBinding); no outbound host is added. doctor WARNs.
    allow_local_binding: StrictBool = False
    # end local binding

    # M4S Task 4: an extra list added to every builder run, so the same
    # exact-host rule applies (E3: no wildcards anywhere in egress).
    @field_validator("network_allowed_domains")
    @classmethod
    def _exact_domains(cls, v: list[str]) -> list[str]:
        # M4S final fix B: the fix line with the refusal (an old wildcard
        # entry is the usual case after the upgrade).
        try:
            return validate_hosts(v, "sandbox.network_allowed_domains")
        except ValueError as exc:
            raise ValueError(f"{exc}; fix: {SANDBOX_DOMAINS_FIX}") from None
        # end M4S final fix B

    # end M4S Task 4


class AuthConfig(BaseModel):
    """UNUSED: Sign in with Google, planned as a second lock after the
    Tailscale header and dropped in M2b (user decision: Tailscale only).

    Kept, not deleted. Its only runtime effect is app.build's startup check
    that refuses an `auth` block without SWITCHBOARD_GOOGLE_CLIENT_SECRET;
    nothing reads it otherwise and no route signs anyone in.
    """

    google_client_id: str = Field(min_length=1)
    allowed_emails: list[str] = Field(min_length=1, max_length=3)
    session_days: int = Field(default=30, ge=1, le=365)

    @field_validator("allowed_emails")
    @classmethod
    def _normalize_emails(cls, emails: list[str]) -> list[str]:
        normalized = [e.strip().lower() for e in emails]
        for email in normalized:
            local, _, domain = email.partition("@")
            if not local or "." not in domain or " " in email:
                raise ValueError(f"not an email address: {email!r}")
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed_emails lists an address twice")
        return normalized

    def allows(self, email: str) -> bool:
        return email.strip().lower() in self.allowed_emails


class PushConfig(BaseModel):
    """Web Push (VAPID) as a pointer (086 T8, spec §5; M2b's "no Web Push"
    is superseded by the operator's 086 item).

    Off unless configured: with this block and SWITCHBOARD_VAPID_PRIVATE_KEY
    (whose public key must be `vapid_public_key`), `app.build` binds
    `core/web_push.Pusher`, the `/api/push/*` routes answer and the
    `push_notify` job runs. A push says only "N need you" and links the
    inbox. A block without the key refuses startup.
    """

    # base64url (no padding) of the uncompressed P-256 point: what browsers
    # take as applicationServerKey.
    vapid_public_key: str
    # The VAPID "sub" claim: how a push service can reach the operator.
    subject: str

    @field_validator("vapid_public_key")
    @classmethod
    def _public_key_is_a_p256_point(cls, key: str) -> str:
        try:
            raw = base64.b64decode(
                key + "=" * (-len(key) % 4), altchars=b"-_", validate=True
            )
        except (binascii.Error, ValueError) as exc:
            raise ValueError("vapid_public_key is not base64url") from exc
        if len(raw) != 65 or raw[0] != 4:
            raise ValueError("vapid_public_key is not an uncompressed P-256 key")
        return key

    @field_validator("subject")
    @classmethod
    def _subject_is_contact(cls, subject: str) -> str:
        if not subject.startswith(("mailto:", "https://")):
            raise ValueError("subject must be a mailto: or https:// URL")
        return subject


# P2 Task 2: the PR watcher (sb/prwatch). All defaults per the Phase 2a plan.
# 081: the CI watcher's settings (spec 2026-11-12-081 D1). The token is a
# reference (keychain or env), resolved only when a CircleCI call is made.
class CiWatchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # at most activity.REDACT_CAP: redact cuts anything past it
    log_cap_bytes: int = Field(default=262_144, ge=4096, le=262_144)
    log_max_bytes: int = Field(default=8_388_608, ge=65_536, le=268_435_456)
    log_tail_lines: int = Field(default=40, ge=5, le=400)
    circleci_token: CredentialRef = Field(
        default_factory=lambda: CredentialRef(keychain="switchboard-circleci/token")
    )


# end 081


class PrWatchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    auto_watch_deliveries: bool = True
    poll_seconds: int = Field(default=300, ge=60, le=3600)
    backoff_minutes: tuple[int, ...] = (5, 10, 20, 40)
    max_consecutive_errors: int = 5
    checks_grace_minutes: int = 10
    deadline_days: int = 14
    body_cap_chars: int = 4000
    brief_cap_chars: int = 30000
    judge_enabled: bool = True
    judge_model: str = "claude-haiku-5-5"
    judge_timeout_minutes: int = 30
    judge_diff_max_lines: int = 200
    delta_enabled: bool = False
    delta_max_per_day: int = 5
    delta_min_new_lines: int = 20
    delta_quiet_minutes: int = 30
    delta_fix_margin_lines: int = 12
    merge_next_enabled: bool = True
    # 071: the merge lane (the operator's Merge press; nothing merges without
    # it), "Merge blocked" after this long, one merge call's lease
    merge_lane: bool = True
    merge_blocked_minutes: int = Field(default=10, ge=1, le=1440)
    merge_lease_minutes: int = Field(default=6, ge=2, le=60)
    # end 071
    # 081: the CI watcher (prwatch/ci_watch.py), off by default
    ci: CiWatchSettings = Field(default_factory=CiWatchSettings)
    # end 081


# end P2 Task 2


# 060 self-restart: the daemon pulls its own checkout and restarts itself
# (core/self_update.py). `enabled` unset: on for a macOS laptop only
# (`self_update_enabled`, the default_full_access pattern).
class SelfUpdateSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    poll_seconds: int = Field(default=120, ge=10, le=86400)
    # how long a restart waits for a starting run or a push/publish to clear
    max_wait_minutes: int = Field(default=10, ge=0, le=1440)


# end 060 self-restart


# 016 salvage (Harness 477): new workers wait while host memory is low
# (core/host_pressure.py). No floor set: the gate is off.
class HostPressureSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # available memory at or below: yellow holds background work, red every
    # new run start; running workers are never stopped
    yellow_free_gib: float | None = Field(default=None, gt=0)
    red_free_gib: float | None = Field(default=None, gt=0)
    # 016s-a: free disk (the lower of the state dir and the worktrees root)
    # and the one-minute load per core; None: that signal is off
    yellow_free_disk_gib: float | None = Field(default=None, gt=0)
    red_free_disk_gib: float | None = Field(default=None, gt=0)
    yellow_load_ratio: float | None = Field(default=None, gt=0)
    red_load_ratio: float | None = Field(default=None, gt=0)
    # 016s-a: on entering red, each running builder is asked once to commit
    # and stop at a clean point (never killed or interrupted)
    checkpoint_on_red: bool = False
    # calmer samples in a row (one per tick) before the level relaxes a step
    calm_samples: int = Field(default=3, ge=1, le=100)

    @model_validator(mode="after")
    def _red_below_yellow(self) -> "HostPressureSettings":
        y, r = self.yellow_free_gib, self.red_free_gib
        if y is not None and r is not None and r > y:
            raise ValueError(
                "host_pressure.red_free_gib must not exceed yellow_free_gib"
            )
        # 016s-a: disk is a floor (red lower), load a ceiling (red higher)
        y, r = self.yellow_free_disk_gib, self.red_free_disk_gib
        if y is not None and r is not None and r > y:
            raise ValueError(
                "host_pressure.red_free_disk_gib must not exceed yellow_free_disk_gib"
            )
        y, r = self.yellow_load_ratio, self.red_load_ratio
        if y is not None and r is not None and r < y:
            raise ValueError(
                "host_pressure.red_load_ratio must not be below yellow_load_ratio"
            )
        return self


# end 016 salvage


# 075c: question deadlines (workflow/deadlines.py). A composed task's
# ask_operator question may carry a deadline and a default; the reminder at
# half the deadline always goes. Off: Core never answers in the operator's
# name. On: a low-risk question outside the exclusion list is answered with
# its default at the deadline.
class QuestionsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_answer_low_risk: bool = False


# end 075c


# P2b Task 1: GitHub issues intake (sb/github_issues).
class GitHubIssuesSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    label: str = "switchboard"
    operator_login: str | None = None
    poll_seconds: int = Field(default=60, ge=15, le=3600)
    auto_start: bool = True
    require_own_label: bool = True
    max_open: int = Field(default=3, ge=1, le=20)
    max_comments: int = Field(default=30, ge=0, le=100)
    comments_from: Literal["collaborators", "all"] = "collaborators"
    write_back: bool = True
    close_via_pr: bool = True
    body_cap_chars: int = Field(default=20000, ge=200)
    comment_cap_chars: int = Field(default=4000, ge=200)
    brief_cap_chars: int = Field(default=30000, ge=200)
    # P2b Final (ruling R28): the dashboard link in a public issue comment is
    # opt-in, so the operator's private hostname is not published.
    comment_dashboard_link: bool = False
    # end P2b Final


# end P2b Task 1
# P2c Task 1: helper agents (sb/helpers). All defaults per the Phase 2c plan.
class HelperSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_per_task: int = Field(default=3, ge=0, le=10)
    max_open_per_task: int = Field(default=1, ge=1, le=3)
    timeout_minutes: int = Field(default=30, ge=5, le=240)
    wait_minutes: int = Field(default=10, ge=1, le=60)
    result_cap_chars: int = Field(default=8000, ge=1000, le=30000)
    brief_cap_chars: int = Field(default=4000, ge=200, le=20000)


# end P2c Task 1


# P5a Task 1: self-improvement on spare quota (sb/improve).
class ImproveSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # 032 Task 1: about 4-5 deep Research Scout studies a week (was 5.0)
    max_usd_per_week: float = Field(default=20.0, ge=0, le=100)
    miner_every_days: int = Field(default=7, ge=1)
    scout_every_days: int = Field(default=7, ge=1)
    ux_every_days: int = Field(default=30, ge=1)
    label_model: str = "claude-haiku-5-5"
    ux_model: str = "claude-sonnet-5-5"
    transcript_days: int = Field(default=14, ge=1, le=90)
    bucket_max_line: int = Field(default=500, ge=1)
    scout_max_minutes: int = Field(default=30, ge=1)  # P5a Task 5
    # P5a final (ruling R16): Scout's model and effort, whatever its persona
    # says (never the maximum effort), and its runs carry an SDK hard budget.
    scout_model: str = Field(default="claude-sonnet-5-5", min_length=1)
    scout_effort: Literal["low", "medium", "high"] = "medium"
    # end P5a final
    # P5a Task 6: the pages the UX reviewer screenshots, as routes; `{task}`
    # is the demo world's task. New pages are added here, not in code.
    ux_routes: list[str] = Field(
        # P5a final: the 2e navigation (Home, Tasks, Chat, Settings; Improve
        # is a Settings group).
        default_factory=lambda: [
            "/",
            "/tasks",
            "/chat",
            "/tasks/{task}",
            "/settings",
            "/settings/improve",
        ],
        min_length=1,
    )
    # end P5a Task 6
    # P5a Task 7: the repo alias a started finding is delivered on.
    # P5a final: None = the first configured repo (as the bucket list).
    repo: str | None = None
    # end P5a Task 7
    # asks Task 1: the asks check (sb/improve/asks.py): what agents had to
    # bring to you, over the last `asks_days`; a pattern seen
    # `asks_min_count` times becomes an idea.
    asks_enabled: bool = True
    asks_every_days: int = Field(default=1, ge=1)
    asks_days: int = Field(default=14, ge=1, le=90)
    asks_min_count: int = Field(default=3, ge=2)
    # end asks Task 1
    # 032 Task 1: the Research Scout (sb/improve/study.py): studies Monday to
    # Thursday on spare quota, each under its own hard budget and time limit;
    # weekly GitHub discovery with these queries; a follow-up of a project
    # studied `study_followup_days` ago.
    study_enabled: bool = True
    study_max_usd: float = Field(default=5.0, gt=0, le=100)
    study_max_minutes: int = Field(default=45, ge=1, le=240)
    study_followup_days: int = Field(default=60, ge=7)
    study_discover_max: int = Field(default=3, ge=0, le=10)
    study_queries: list[str] = Field(
        default_factory=lambda: [
            "agent orchestrator coding agents",
            "coding agent web ui",
            "mcp server tooling",
        ],
        max_length=10,
    )
    # end 032 Task 1
    # 033 Task 1: the operator's preferences memory (sb/improve/prefs.py),
    # capped across its sections; auto-start of an earned category (the
    # ladder, sb/improve/ladder.py), off by default.
    prefs_enabled: bool = True
    prefs_max_chars: int = Field(default=6000, ge=500, le=20000)
    auto_start: bool = False
    auto_start_window: int = Field(default=10, ge=3, le=50)
    auto_start_needed: int = Field(default=9, ge=1, le=50)
    auto_start_per_week: int = Field(default=2, ge=1, le=10)

    @model_validator(mode="after")
    def _auto_start_window(self) -> Self:
        if self.auto_start_needed > self.auto_start_window:
            raise ValueError("improve.auto_start_needed is over auto_start_window")
        return self

    # end 033 Task 1


# end P5a Task 1


# mockups Task 4: design mockups on Telegram (core/mockup_render.py).
class MockupSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Send a question's mockups as photos before its text (else the text
    # says how many are on the dashboard).
    telegram: bool = True
    # The Chrome or Chromium that rasterises SVG and HTML mockups for
    # Telegram; None: found on its own (macOS app bundles, then PATH).
    browser: Path | None = None


# end mockups Task 4


# 048 Task 4: Ask, a side question about an agent (spec 2026-11-03-048-050
# §3.5): a tool-less call on the account the capacity scheduler picks.
class AgentsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ask_model: str = "claude-sonnet-5-5"
    # asks and explains across all agents per UTC day; past it a 429
    ask_per_day: int = Field(default=40, ge=0)


# end 048 Task 4


# 050 Task 4: Retry, Resume, Start over on the task card (spec §6, D8)
class TasksSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Retries per task (the card's Retry and the retry_task tool); past it
    # the button is disabled: start over or ask in Chat
    retry_limit: int = Field(default=3, ge=0)


# end 050 Task 4


# 031 Task 14: Pair mode (Pair Task 1, dormant) is retired with B (B-R21):
# its `pair:` block is accepted and ignored for one release, so a
# switchboard.yaml that has one still loads; doctor WARNs (`pair`).
PAIR_RETIRED = "pair.* is retired; remove it"
# end 031 Task 14


# 031 Task 1: composed tasks (design B). 031 Task 14: B replaced Deliver, so
# they are on by default on a laptop.
class ComposeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 067 finish drafts: `finish` accepts a draft PR (the operator marks it
    # ready, which sends it to review; a repo with CODEOWNERS requests
    # reviews on ready). False: a draft is refused, as before.
    finish_accepts_draft: bool = True
    # end 067

    # 031 Task 14: unset reads as on for a laptop and off for a server
    # (Settings resolves it: no worker_user); an explicit `true` with
    # worker_user set is still refused until roadmap 036.
    enabled: bool | None = None
    # 031 Task 13 (B-R22): with `enabled`, a labelled Linear or GitHub issue,
    # the operator's Start or pick and an Improve Start admit a composed
    # task. 031 Task 14: on by default; off, those sources admit nothing.
    intake: bool = True
    # end 031 Task 13
    # 030: a composed build agent past this share of its context window is
    # asked to commit, write a resume note and hand off to a fresh session
    # of itself. 0 turns the hand-off off; at most 95 (below auto-compact).
    context_handoff_percent: int = Field(default=60, ge=0, le=95)
    # end 030
    # 057 (spec 2026-11-04-057): what a task wake costs. Each defaults to
    # the new behaviour; setting it back restores the old path.
    # D1: at most one routine wake per task per window (0: every event wakes)
    wake_coalesce_s: int = Field(default=90, ge=0, le=3600)
    # D2: a met wait wakes only when a decision is needed
    wake_skip_routine: bool = True
    # D3: a capacity wait (usage limit) wakes nothing
    limit_quiet: bool = True
    # D4: the same wait condition re-wakes a task after this (0: off), and a
    # task's routine wakes per hour before one operator question (0: off)
    wake_rewake_s: int = Field(default=60, ge=0, le=3600)
    max_wakes_per_hour: int = Field(default=6, ge=0, le=1000)
    # D5: a routine wake's status is its task's, with no connectors
    wake_slim: bool = True
    # end 057
    # 013 (spec 2026-11-04-013 D3): at most this many plan builders of one
    # task at once (also bounded by capacity and crew); a 054 knob [1..4]
    max_parallel_builders: int = Field(default=2, ge=1, le=4)
    # 015 (W5): the Claude model per kind of agent work, picked by
    # spawn_agent's `tier` (a build agent without one is `build`); null is
    # the runtime's default. No fallback: a run on a model that is not
    # available fails as any run does. Judge a change with 008's evals.
    model_tiers: "ModelTiers" = Field(default_factory=lambda: ModelTiers())
    # 082 (spec 2026-11-12-082 D8): just before a run's row is written, no
    # other open task of the repo may use its branch (the create-then-launch
    # race). On: a kill switch only.
    launch_guard: bool = True
    # end 082


# 015 (W5)
class ModelTiers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: str | None = Field(default=None, min_length=1)  # plans
    build: str | None = Field(default=None, min_length=1)  # implementation
    fix: str | None = Field(default=None, min_length=1)  # bounded fixes


ComposeSettings.model_rebuild()
# end 015


# end 031 Task 1


# 055 Task 1: the review conversation on GitHub (spec 2026-11-03-055). Off
# by default: off, no verdict is posted and nothing changes.
class ReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    github_conversation: bool = False
    # `changes` verdicts the builder is asked to fix; the next goes to the
    # operator as one question (D10). Also a 054 knob [1..5].
    github_rounds: int = Field(default=3, ge=1, le=5)
    # 038 (spec 2026-11-04-038): a review whose runtime's accounts are all
    # out runs on Claude, on an account the build did not use (`wait`: it
    # waits, as before); one waiting longer than `fallback_after_min` moves
    # too (compose/review_fallback.py).
    fallback: Literal["claude", "wait"] = "claude"
    fallback_after_min: int = Field(default=10, ge=0, le=10080)
    # end 038
    # 029 (spec 2026-11-04-029): an approval (or a builder's "tests pass")
    # that admits a failure goes back to the same session once, then is
    # flagged "admits" (compose/admission_check.py)
    admission_check: bool = True
    # CC4 Task 3 (spec 2026-11-10-cc4): Core's review pipeline for composed
    # review agents: triage, the checked list, a second pass, the post-filter
    # and a forced third pass (compose/review_pipeline.py). Off until 008
    # judges it.
    pipeline: bool = False
    # end CC4 Task 3
    # 069 Task 2 (spec 2026-11-10-069): a re-review's non-blocking findings on
    # code unchanged since the first reviewed head are declined, each an
    # event listed on the task card with Reopen (compose/review_guard.py)
    loop_guard: bool = False
    # end 069 Task 2
    # 002a reviewer-fix (spec 2026-11-10-071 D11): a review's small `fix`
    # diff becomes a labelled commit for the idle builder
    # (compose/reviewer_fix.py). Off until 008 judges it.
    reviewer_fix: bool = False
    # end 002a
    # 080 (spec 2026-11-12-080): with `pipeline`, the post-filter also drops
    # nits and duplicates and anchors path-less findings, and a code change
    # with no findings gets the forced third pass (compose/review_pipeline.py)
    postfilter: bool = False
    # end 080


# end 055 Task 1


# CC8: a build or plan turn that ends asking permission gets one Core
# message in the same session (spec 2026-11-04-cc8, core/turn_nudge.py).
class TurnEndSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nudge: bool = True
    max_nudges_per_run: int = Field(default=3, ge=0, le=20)
    # the operator is away (no dashboard open): the stronger text, more nudges
    max_nudges_away: int = Field(default=5, ge=0, le=20)


# end CC8


# 079: the reviewer wiki (spec 2026-11-12-079). `builder`: a composed build
# agent's first prompt gets the committed pages picked for its brief. The
# 077 reviewer's flag is pr-review.yaml `wiki`.
class WikiSettings(BaseModel):
    builder: bool = False


# end 079


# 012: the tool gateway (spec 2026-11-12-012 D3, D4). Off by default; a tool
# starts disabled for every role and the operator enables it per role.
GATEWAY_ROLES = (*ROLES, "read", "research")  # persona roles, compose capabilities


class ToolGatewaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    roles: dict[str, list[str]] = Field(default_factory=dict)
    rate_per_minute: int = Field(default=20, ge=1, le=600)
    max_output_bytes: int = Field(default=256 * 1024, ge=1024, le=1024 * 1024)
    docs_paths: list[Path] = Field(default_factory=list)

    @model_validator(mode="after")
    def _known(self) -> Self:
        from switchboard.gateway.registry import TOOLS

        for role, tools in self.roles.items():
            if role not in GATEWAY_ROLES:
                raise ValueError(
                    f"tool_gateway.roles: unknown role {role!r}; one of "
                    + ", ".join(GATEWAY_ROLES)
                )
            for name in tools:
                if name not in TOOLS:
                    raise ValueError(
                        f"tool_gateway.roles.{role}: unknown tool {name!r}; one of "
                        + ", ".join(TOOLS)
                    )
        for p in self.docs_paths:
            if not p.is_absolute():
                raise ValueError(f"tool_gateway.docs_paths: {p} is not absolute")
        return self

    def tools_for(self, role: str | None) -> tuple[str, ...]:
        """The tools `role` may call (none while the gateway is off)."""
        if not self.enabled or role is None:
            return ()
        return tuple(dict.fromkeys(self.roles.get(role, ())))


# end 012


# 042 Task 1: the code graph (spec 2026-11-04-042 addendum A2). graphify's
# own MCP server, pinned per repo; Core rebuilds the graph (A7).
class CodeGraphSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    server: Path | None = None  # graphify-mcp; None: ~/.local/bin/graphify-mcp
    builder: Path | None = None  # graphify; None: ~/.local/bin/graphify
    build_timeout_s: int = Field(default=120, ge=10, le=1800)
    rebuild_debounce_s: int = Field(default=30, ge=0, le=3600)  # a 054 knob

    @model_validator(mode="after")
    def _absolute(self) -> Self:
        for key in ("server", "builder"):
            p = getattr(self, key)
            if p is not None and not p.is_absolute():
                raise ValueError(f"code_graph.{key} must be an absolute path, not {p}")
        return self

    def server_path(self) -> Path:
        return self.server or Path.home() / ".local/bin/graphify-mcp"

    def builder_path(self) -> Path:
        return self.builder or Path.home() / ".local/bin/graphify"


# end 042 Task 1


# 052 Task 1: Switchboard runs under crew (spec 2026-11-03-052). Off by
# default: with it off nothing calls crew and nothing changes.
class CrewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    bin: Path | None = None  # the `crew` executable, absolute
    timeout_s: float = Field(default=5.0, ge=0.5, le=60)
    home: Path | None = None  # CREW_HOME for crew; None: crew's own (~/.crew)
    # 054 Task 4: crew's rule proposals judged by 008's evals (spec 054 §3).
    # The runner adds a worktree of the PR head and runs `eval run --split
    # dev` on the set the manifest names, capped at protocol_eval_max_usd.
    protocol_eval: bool = True
    protocol_eval_max_usd: float = Field(default=5.0, ge=0.5, le=50)
    protocol_eval_sets: dict[str, Path] = Field(default_factory=dict)  # name: dir
    # end 054 Task 4

    @model_validator(mode="after")
    def _bin_when_enabled(self) -> Self:
        if self.bin is not None and not self.bin.is_absolute():
            raise ValueError(f"crew.bin must be an absolute path, not {self.bin}")
        if self.enabled and self.bin is None:
            raise ValueError("crew.enabled needs crew.bin (the absolute path of crew)")
        if self.home is not None and not self.home.is_absolute():
            raise ValueError(f"crew.home must be an absolute path, not {self.home}")
        for name, path in self.protocol_eval_sets.items():  # 054 Task 4
            if not path.is_absolute():
                raise ValueError(
                    f"crew.protocol_eval_sets.{name} must be an absolute path"
                )
        return self


# end 052 Task 1


# 088 T4: the platform repo's crew protocol, read and ruled from Switchboard
# (spec 088). Off by default.
CREW_LOOP_ROLES = ("builder", "reviewer", "briefer", "planner", "qa", "scheduler")


# crew loop tuning: a model and an effort per role, and per numbered loop
_CREW_MODEL = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$"


class CrewLoopTuning(BaseModel):
    """What one loop runs on. Unset means: the role's value, else the
    persona's (model, effort) or any account."""

    model_config = ConfigDict(extra="forbid")

    account: str | None = None
    model: str | None = Field(None, pattern=_CREW_MODEL)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None


class CrewLoopSpec(CrewLoopTuning):
    count: int = Field(0, ge=0, le=8)
    # by the loop's number: `each: {2: {account: claude-b}}` is `reviewer2`
    each: dict[int, CrewLoopTuning] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _numbers(self) -> Self:
        for n in self.each:
            if not 1 <= n <= self.count:
                raise ValueError(f"each.{n}: no such loop (count is {self.count})")
        return self

    def tuning(self, n: int | None) -> CrewLoopTuning:
        """Loop `n`'s account, model and effort: its own, else the role's."""
        own = self.each.get(n) if n is not None else None
        return CrewLoopTuning(
            account=(own and own.account) or self.account,
            model=(own and own.model) or self.model,
            effort=(own and own.effort) or self.effort,
        )


# end crew loop tuning


class CrewPlatformSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    repo: str | None = None  # a repos.yaml alias
    person: str | None = None
    python: Path = Path("/usr/bin/python3")
    env_file: Path | None = None
    refresh_minutes: int = Field(10, ge=2, le=120)
    timeout_s: float = Field(60, ge=5, le=600)
    gh_config_dir: Path | None = None
    loops: dict[str, CrewLoopSpec] = Field(default_factory=dict)
    tick_minutes: int = Field(5, ge=1, le=60)
    # 088 T15: crew's policy `email` (contract §3.6): the controls' `fleet ·
    # <email>: …` line finds this host's loops by it
    email: str | None = None
    # end 088 T15

    @model_validator(mode="after")
    def _needs(self) -> Self:
        if self.enabled and not self.repo:
            raise ValueError("crew_platform.repo is required when enabled")
        if self.enabled and not self.person:
            raise ValueError("crew_platform.person is required when enabled")
        for key in ("python", "env_file", "gh_config_dir"):
            path = getattr(self, key)
            if path is not None and not path.is_absolute():
                raise ValueError(
                    f"crew_platform.{key} must be an absolute path, not {path}"
                )
        for role in self.loops:
            if role not in CREW_LOOP_ROLES:
                raise ValueError(
                    f"crew_platform.loops.{role}: unknown role "
                    f"(one of {', '.join(CREW_LOOP_ROLES)})"
                )
        return self


# end 088 T4


# 086 T5
class TelegramSettings(BaseModel):
    """Telegram button behaviour (086 §5), both off by default.

    - `merge_button`: a composed task's "PR ready" notice carries Merge
      (`mg:<task>:<head>`), which presses the merge lane at that head.
    - `always_behind_more`: an approval card shows Deny and Allow once, then
      "More…"; "Always allow ..." appears only after More.
    """

    model_config = ConfigDict(extra="forbid")

    merge_button: bool = False
    always_behind_more: bool = False


# end 086 T5


# 087 T1
class DocPagesSettings(BaseModel):
    """Doc pages (spec 087 R1): diagrams, briefings and question briefs made
    from a doc. Off by default; a repo also needs `doc_pages: {enabled: true}`."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    model: str = "claude-sonnet-5-5"
    daily_usd: float = Field(default=3.0, ge=0)
    per_version_usd: float = Field(default=1.5, ge=0)
    kinds: list[str] = Field(
        default_factory=lambda: ["spec", "plan", "note", "roadmap"]
    )
    max_tokens: int = Field(default=24000, ge=1)
    timeout_s: int = Field(default=300, ge=1)


# end 087 T1


# 090 Task 1
class MyPrsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str | None = None  # a repos.yaml alias; None: the My PRs page is off


# end 090 Task 1


# 091 Task 1: native tasks (spec 2026-11-25-091 §5.1, §5.3)
class NativeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_mode: Literal["composed", "native"] = "composed"
    user_setup_from: Path | None = None
    plugins: list[str] = Field(default_factory=list)
    model: str | None = None
    effort: str | None = None
    agent_reviewers: list[str] = Field(default_factory=list)
    ping_reviewers: bool = True

    # 091 final fix I1
    @field_validator("user_setup_from")
    @classmethod
    def _setup_path_is_absolute(cls, v: Path | None) -> Path | None:
        return _setup_path(v)

    # end 091 final fix I1


# end 091 Task 1


class Settings(BaseModel):
    db_path: Path
    worktree_root: Path
    tailscale_login: str
    max_concurrent_runs: int = 2
    # P1 Task 2: each building task leases `port_block` consecutive ports of
    # `port_range` (inclusive); its commands see the first as SB_PORT_BASE.
    port_range: tuple[int, int] = (20000, 29999)
    port_block: int = 10
    pr_watch: PrWatchSettings = Field(default_factory=PrWatchSettings)  # P2 Task 2
    self_update: SelfUpdateSettings = Field(  # 060 self-restart
        default_factory=SelfUpdateSettings
    )
    # P2b Task 1
    github_issues: GitHubIssuesSettings = Field(default_factory=GitHubIssuesSettings)
    # end P2b Task 1
    helpers: HelperSettings = Field(default_factory=HelperSettings)  # P2c Task 1
    improve: ImproveSettings = Field(default_factory=ImproveSettings)  # P5a Task 1
    pair: Any = None  # 031 Task 14: retired, ignored (PAIR_RETIRED)
    # 031 Task 1
    compose: ComposeSettings = Field(default_factory=ComposeSettings)
    crew: CrewSettings = Field(default_factory=CrewSettings)  # 052 Task 1
    # 088 T4
    crew_platform: CrewPlatformSettings = Field(
        default_factory=CrewPlatformSettings
    )
    # end 088 T4
    review: ReviewSettings = Field(default_factory=ReviewSettings)  # 055 Task 1
    my_prs: MyPrsSettings = Field(default_factory=MyPrsSettings)  # 090 Task 1
    native: NativeSettings = Field(default_factory=NativeSettings)  # 091 Task 1
    turn_end: TurnEndSettings = Field(default_factory=TurnEndSettings)  # CC8
    code_graph: CodeGraphSettings = Field(default_factory=CodeGraphSettings)  # 042
    wiki: WikiSettings = Field(default_factory=WikiSettings)  # 079
    tool_gateway: ToolGatewaySettings = Field(  # 012
        default_factory=ToolGatewaySettings
    )
    # end 031 Task 1
    doc_pages: DocPagesSettings = Field(default_factory=DocPagesSettings)  # 087 T1
    mockups: MockupSettings = Field(default_factory=MockupSettings)  # mockups Task 4
    agents: AgentsSettings = Field(default_factory=AgentsSettings)  # 048 Task 4
    tasks: TasksSettings = Field(default_factory=TasksSettings)  # 050 Task 4
    host_pressure: HostPressureSettings = Field(  # 016 salvage
        default_factory=HostPressureSettings
    )
    questions: QuestionsSettings = Field(default_factory=QuestionsSettings)  # 075c
    # 075d: slow calls (crew controls, jam publish and refresh) answer 202
    # {job_id} and run as jobs (GET /api/jobs/{id}); off: they answer inline.
    slow_calls_as_jobs: bool = False
    # 056 Task 3 (043): frugal | normal | wild; Home can override it
    budget_mode: Literal["frugal", "normal", "wild"] = "normal"
    # Pair Task 20: the global yolo default every repo inherits unless its
    # repos.yaml entry sets `yolo` (config.repo_yolo).
    yolo: bool = True
    # end Pair Task 20
    # fullaccess: the global full-access default every repo inherits unless
    # its repos.yaml entry sets `full_access` (config.repo_full_access).
    # Laptop only: with worker_user set it is ignored.
    # fullaccess fixes: unset means on for a macOS laptop only
    # (`default_full_access`); Linux opts in explicitly (doctor WARNs).
    full_access: bool | None = None
    # end fullaccess fixes
    # end fullaccess
    # agents push: the default every repo inherits unless its repos.yaml
    # entry sets `agents_push` (config.repo_agents_push). Unset: on for a
    # laptop, off with worker_user set (a server opts in explicitly).
    agents_push: bool | None = None
    # end agents push
    # skip permissions: the global default every repo inherits unless its
    # repos.yaml entry sets `skip_permissions` (config.repo_skip_permissions);
    # also the orchestrator's own session. Laptop and server alike.
    skip_permissions: bool = True
    # end skip permissions
    # 041: the default every repo inherits unless its repos.yaml entry sets
    # `auto_approve_plan` (config.repo_auto_approve_plan). Off by default.
    auto_approve_plan: bool = False
    # end 041
    # 062 stack on built: the default every repo inherits (operator
    # 2026-11-06: "we dont need approvals on specs, we can build on top")
    plan_stack_on_built: bool = True
    # end 062

    # 031 Task 14: compose.enabled unset is on for a laptop, off for a server
    @model_validator(mode="after")
    def _compose_default(self) -> "Settings":
        if self.compose.enabled is None:
            self.compose.enabled = not self.worker_user
        return self

    # end 031 Task 14

    @model_validator(mode="after")
    def _port_range_fits(self) -> "Settings":
        lo, hi = self.port_range
        if lo < 1024:
            raise ValueError("port_range must start at 1024 or above")
        if self.port_block < 1:
            raise ValueError("port_block must be at least 1")
        if hi - lo + 1 < self.port_block:
            raise ValueError("port_range must hold at least one port_block")
        if hi > 65535:
            raise ValueError("port_range must end at 65535 or below")
        return self

    # end P1 Task 2
    stall_minutes: int = 20
    claude_model: str = "claude-opus-5-5"
    # None: let the Codex app-server pick its own default model.
    codex_model: str | None = Field(default=None, min_length=1)
    bind_host: str = "127.0.0.1"
    bind_port: int = 8700
    # When set, the app serves only on this owner-only Unix socket and
    # bind_host/bind_port are ignored.
    bind_socket: Path | None = None
    web_base_url: str = "http://localhost:8700"
    telegram_chat_id: int | None = None
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)  # 086 T5
    # P1 Task 10: the operator's first Telegram message after this many hours
    # of silence gets the work digest before the reply.
    digest_after_silence_hours: int = Field(default=8, ge=1)
    # end P1 Task 10
    # M4 final security review (I4): the bot token from a file (0600, owned
    # by the daemon user) instead of SWITCHBOARD_TELEGRAM_TOKEN. Popping the
    # variable does not erase the daemon's launch environment, which a
    # same-user process can read (on macOS a validation command too). The
    # variable still wins when both are set.
    telegram_token_file: Path | None = None
    orchestrator_enabled: bool | None = None
    orchestrator_model: str = "claude-opus-5-5"
    # 057 D6: the model of routine task wakes (empty: orchestrator_model);
    # the chat, answers, plan approval and resume keep orchestrator_model
    orchestrator_wake_model: str | None = "claude-sonnet-5-5"
    orchestrator_account: str | None = None
    # 078: wakes that arrive while the orchestrator's accounts are at their
    # usage limit are kept (kv `orch.kept_wakes`) and replayed at the reset.
    # On by default: it only replays work the system already owed.
    orchestrator_replay_after_limit: bool = True
    worker_user: str | None = None
    worker_cli: Path | None = None
    # Codex workers. Laptop mode: the codex binary (None = `codex` on PATH).
    # Server mode (worker_user set): the sudo hop deploy/codex-worker-cli.
    codex_cli: Path | None = None
    codex_worker_cli: Path | None = None
    # Server mode: Codex runs as this OS user (sbcodex), not as worker_user, so
    # Claude credentials and Codex credentials are unreadable to each other.
    codex_worker_user: str | None = None
    # M3c Task 2: account probes (core/account_health.py). Laptop mode: the
    # `claude` binary for `claude auth status` and `switchboard account login`
    # (None = `claude` on PATH); server mode uses worker_cli instead. Every
    # probe call is killed after probe_timeout_seconds.
    claude_cli: Path | None = None
    probe_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    # end M3c Task 2
    # M3c Task 7 fixes: "retry on another account" copies a Claude session
    # (core/session_move.py, at most MAX_COPY_BYTES) and kills the copy
    # after this.
    session_copy_timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    # end M3c Task 7 fixes
    # M3c Task 5: an account whose fresh usage (any window) is at or above
    # this percent is passed over while another account is free; when every
    # free account is over it, the least used one still runs
    # (core/capacity.select_account).
    usage_skip_percent: int = Field(default=90, ge=1, le=100)
    # end M3c Task 5
    # P1 Task 6: a run that hits a usage limit moves to another eligible
    # account by itself (off: the failure question is asked, as before).
    auto_move_on_limit: bool = True
    # end P1 Task 6
    # Pair Task 14: a crashed run is retried once by itself (resumed, or
    # restarted with no session) per (task, step); off: the failure question
    # is asked at the first crash, as before (spec §6.4 fix 3).
    auto_retry_crash: bool = True
    # end Pair Task 14
    # workspace Task 1: a closed task's run transcripts (core/transcript.py)
    # are kept this many days after it closed; the workspace sweep drops them.
    transcript_keep_days: int = Field(default=30, ge=1)
    # end workspace Task 1
    # fullaccess accounts: no step waits while any account is free. The
    # persona's runtime is a preference: with none of its accounts ready, the
    # step runs on a ready account of another runtime (that runtime's default
    # model); a review prefers an account the build never used, else runs on
    # the builder's own in a fresh session (core/capacity.choose_account).
    # Off: the step waits for its persona's runtime and an independent
    # account, as before.
    account_fallback: bool = True
    # end fullaccess accounts
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    # M4 Task 1: delivery workflows (caps, routine questions, check-worker).
    delivery: DeliverySettings = Field(default_factory=DeliverySettings)
    # end M4 Task 1
    # M4b Task 1: read-only reviews of existing PR stacks.
    stack_review: StackReviewSettings = Field(default_factory=StackReviewSettings)
    # end M4b Task 1
    # M4S Task 4: egress mode, model hosts, the render staging dir.
    egress: EgressSettings = Field(default_factory=EgressSettings)
    # Connectors Task 2
    connectors: ConnectorsSettings = Field(default_factory=ConnectorsSettings)
    # end Connectors Task 2
    # end M4S Task 4
    # UNUSED (both): no runtime effect beyond app.build refusing a block whose
    # secret is missing from the environment. Access is the Tailscale header
    # only, in every bind mode (bind_socket does not require `auth`), and
    # notifications go to Telegram.
    auth: AuthConfig | None = None
    push: PushConfig | None = None
    # Where the built dashboard (web-ui/dist) is; default: the source checkout.
    dashboard_dir: Path | None = None
    # Operator-owned Claude plugins that personas may use (core/plugins.py:
    # no hooks, no .mcp.json, no symlinks out). None: no plugins.
    plugin_dir: Path | None = None
    # M3c Task 11: laptop mode (no worker_user) only. "auto": sandboxed Bash
    # may not read $HOME except the worktrees, repos and toolchains a run
    # needs (runtimes/home_confine.py; best effort). home_read_allow: extra
    # paths to re-allow (absolute or ~/...); $HOME, its parents and
    # credential locations are refused at startup.
    home_confinement: Literal["auto", "off"] = "auto"
    home_read_allow: list[Path] = Field(default_factory=list)

    # M3c Task 8: GitHub for Core only. gh_cli None = `gh` on PATH.
    # gh_config_dir is the daemon user's GH_CONFIG_DIR (0700, daemon-owned,
    # e.g. /srv/switchboard/gh), passed per command, never set in the daemon's
    # own environment. None: GitHub features are off (never ~/.config/gh).
    gh_cli: Path | None = None
    gh_config_dir: Path | None = None

    @field_validator("gh_config_dir")
    @classmethod
    def _gh_config_dir_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("gh_config_dir must be an absolute path")
        return value

    # end M3c Task 8

    # M4L Task 1: Linear intake. linear_config_dir is the daemon user's Linear
    # dir (0700, daemon-owned, e.g. /srv/switchboard/linear) holding the key
    # file; None: Linear is off. Like gh_config_dir it is in
    # Config.sandbox_deny_read and never reaches a worker.
    linear_config_dir: Path | None = None
    linear: LinearSettings = Field(default_factory=LinearSettings)

    @field_validator("linear_config_dir")
    @classmethod
    def _linear_config_dir_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("linear_config_dir must be an absolute path")
        return value

    # end M4L Task 1

    # M3c Task 3: how often the health monitor probes every account (it also
    # probes once at startup, in the background).
    health_interval_minutes: int = Field(default=30, ge=1)
    # end M3c Task 3
    # M3c Task 9: `switchboard repo add` clones into repos_root/<alias>
    # (server: /srv/switchboard/repos, where codex-worker expects every repo)
    # and, in server mode, gives the clone to worker_group (sbwork) with the
    # deploy step 6 modes. None: `repo add` refuses with a fix.
    repos_root: Path | None = None
    worker_group: str | None = Field(default=None, min_length=1)

    @field_validator("repos_root")
    @classmethod
    def _repos_root_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("repos_root must be an absolute path")
        return value

    # end M3c Task 9
    # M3c Task 9 fixes: where the repo list lives. None: <config dir>/repos.yaml.
    # Server: a daemon-owned file (e.g. /var/lib/switchboard/repos.yaml), so
    # `repo add` can write it while /etc/switchboard stays root-owned. Startup,
    # the tick's reload, `repo add`, `repo list` and doctor all use this file;
    # a missing one is an empty list (`repo add` creates it).
    # Where each file lives on a server, and who owns it: deploy/README.md,
    # "Layout" and step 7 (switchboard.yaml and accounts.yaml stay
    # root:switchboard 0640 in /etc/switchboard; only the repo list moves,
    # into the daemon's 0700 state dir, never a worker-writable one).
    repos_file: Path | None = None

    @field_validator("repos_file")
    @classmethod
    def _repos_file_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("repos_file must be an absolute path")
        return value

    # end M3c Task 9 fixes

    # P3 Task 1: where eval results and the held-out freeze record live;
    # None means <db dir>/evals.
    eval_dir: Path | None = None

    @field_validator("eval_dir")
    @classmethod
    def _eval_dir_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("eval_dir must be an absolute path")
        return value

    # end P3 Task 1

    # P3 Task 3: the ports an eval instance leases (its port_range). It has
    # its own database, so it cannot see the live daemon's leases: the two
    # ranges must never overlap.
    eval_port_range: tuple[int, int] = (30000, 30999)

    # P3 final review: one eval attempt that runs longer than this many
    # wall-clock minutes is recorded `infra` (a hung agent cannot hold a run).
    eval_attempt_max_minutes: float = Field(default=120.0, gt=0)

    @model_validator(mode="after")
    def _eval_ports_apart(self) -> Self:
        lo, hi = self.eval_port_range
        if lo < 1024 or hi > 65535 or hi - lo + 1 < self.port_block:
            raise ValueError(
                "eval_port_range must lie within 1024-65535 and hold one port_block"
            )
        live_lo, live_hi = self.port_range
        if lo <= live_hi and live_lo <= hi:
            raise ValueError(
                f"eval_port_range {lo}-{hi} overlaps port_range {live_lo}-{live_hi}"
            )
        return self

    # end P3 Task 3

    @field_validator("plugin_dir")
    @classmethod
    def _plugin_dir_absolute(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_absolute():
            raise ValueError("plugin_dir must be an absolute path")
        return v

    @model_validator(mode="after")
    def _worker_cli_with_worker_user(self) -> Self:
        if self.worker_user and self.worker_cli is None:
            raise ValueError("worker_cli is required when worker_user is set")
        return self

    # P2b Task 1
    @model_validator(mode="after")
    def _github_issues_needs_gh(self) -> Self:
        if self.github_issues.enabled and self.gh_config_dir is None:
            raise ValueError(
                "github_issues.enabled needs gh_config_dir "
                "(set gh_config_dir (switchboard github login))"
            )
        return self

    # end P2b Task 1

    # M5 Task 2 (spec S5): the graph saves file lives in the state dir (0700,
    # denied to sandboxed commands), never where an agent could write it.
    @model_validator(mode="after")
    def _graph_saves_in_state_dir(self) -> Self:
        p = self.delivery.graph_saves
        if p is not None:
            state = self.db_path.parent.resolve()
            real = p.resolve()
            if real == state:
                raise ValueError(
                    "delivery.graph_saves must be a file, not the state dir"
                )
            if real.parent != state and state not in real.parents:
                raise ValueError(
                    f"delivery.graph_saves must be a file under the state dir {state}"
                )
        return self

    # end M5 Task 2

    def default_model(self, runtime: str) -> str | None:
        """The model a new run of `runtime` uses until personas choose one (M3b)."""
        if runtime == "claude":
            return self.claude_model
        if runtime == "codex":
            return self.codex_model
        return None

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

    # attachments Task 1
    @property
    def attachments_dir(self) -> Path:
        """The chat's attachments (core/attachments.py): written by Core,
        read-only for worker_user (dirs 0750, files 0640, group by setgid)."""
        return self.worktree_root / "_attachments"

    # end attachments Task 1

    # 087 T1
    @property
    def doc_pages_dir(self) -> Path:
        """The doc pages Core made (docpages/store.py): the daemon's state
        dir, 0700, never readable by workers."""
        return self.db_path.parent / "doc-pages"

    # end 087 T1

    # mockups Task 4
    @property
    def mockups_dir(self) -> Path:
        """The design mockups Core copied from agents' worktrees
        (core/mockups.py), content-addressed: the daemon's state dir, 0700,
        never readable by workers."""
        return self.db_path.parent / "mockups"

    # end mockups Task 4

    # 049 Task 1: an installed MCP server's secret values (one 0600 file per
    # install) and the packages Core installs instead of a launcher. Both in
    # the state dir, outside every agent-writable root.
    @property
    def mcp_secrets_dir(self) -> Path:
        return self.db_path.parent / "mcp-secrets"

    @property
    def mcp_packages_dir(self) -> Path:
        return self.db_path.parent / "mcp-packages"

    # end 049 Task 1

    @property
    def base_url(self) -> str:
        return self.web_base_url.rstrip("/")

    @property
    def redirect_uri(self) -> str:
        """UNUSED: the OAuth redirect URI Google sign-in would have registered
        (no /auth routes exist; see AuthConfig)."""
        return f"{self.base_url}/auth/callback"

    @property
    def dashboard_path(self) -> Path:
        return self.dashboard_dir or DEFAULT_DASHBOARD_DIR

    # M4R Task 1: the heartbeat, task caps and event hooks (spec §8).
    # stall_minutes stays: it is the default of heartbeat.silent_minutes.
    heartbeat: HeartbeatSettings = Field(default_factory=HeartbeatSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    hooks: HooksSettings = Field(default_factory=HooksSettings)

    def silent_minutes(self) -> int:
        """heartbeat.silent_minutes, else stall_minutes."""
        if self.heartbeat.silent_minutes is not None:
            return self.heartbeat.silent_minutes
        return self.stall_minutes

    # end M4R Task 1

    # 012 hardening: a docs dir is the operator's, never a tree a worker or
    # Core writes (a worktree, a repo clone, the state dir), in either
    # direction (a docs dir holding one is refused too)
    @model_validator(mode="after")
    def _docs_paths_outside_workspaces(self) -> Self:
        def real(p: Path) -> Path:
            return Path(os.path.realpath(p))

        guarded = {
            "the worktree root": self.worktree_root,
            "the state dir": self.db_path.parent,
        }
        if self.repos_root is not None:
            guarded["the repos root"] = self.repos_root
        for docs in self.tool_gateway.docs_paths:
            d = real(docs)
            for name, where in guarded.items():
                w = real(where)
                if d == w or d.is_relative_to(w) or w.is_relative_to(d):
                    raise ValueError(
                        f"tool_gateway.docs_paths: {docs} overlaps {name} ({where}); "
                        "list a folder of your own notes outside Switchboard's"
                    )
        return self

    # end 012 hardening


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

    @model_validator(mode="after")
    def _codex_wrapper_in_server_mode(self) -> Self:
        s = self.settings
        if (
            s.worker_user
            and (s.codex_worker_cli is None or not s.codex_worker_user)
            and any(a.provider == "codex" for a in self.accounts)
        ):
            which = (
                "codex_worker_cli"
                if s.codex_worker_cli is None
                else "codex_worker_user"
            )
            raise ValueError(
                f"{which} is required when worker_user is set and a codex "
                "account is configured"
            )
        if s.codex_worker_user and s.codex_worker_user == s.worker_user:
            raise ValueError("codex_worker_user must differ from worker_user")
        return self

    # M4 Task 1
    @model_validator(mode="after")
    def _check_worker_in_server_mode(self) -> Self:
        check_worker_rule(self.settings, self.repos)  # M4 Task 1 fixes
        return self

    # end M4 Task 1

    # M4S Task 4 (S17, spec §5.3, §12): the daemon never starts in server
    # mode without the Claude Bash sandbox or the egress namespaces.
    @model_validator(mode="after")
    def _egress_in_server_mode(self) -> Self:
        s = self.settings
        if s.worker_user and not s.sandbox.enabled:
            raise ValueError(
                "the Claude Bash sandbox is required in server mode (M4S); "
                "set sandbox.enabled: true"
            )
        if s.worker_user and s.egress.mode == "off":
            raise ValueError(
                "egress.mode auto is required in server mode (M4S); "
                "remove egress.mode: off"
            )
        return self

    # end M4S Task 4

    # 031 Task 1: the same rule as pair (a server worker would hold the
    # daemon's tokens).
    @model_validator(mode="after")
    def _compose_not_on_server(self) -> Self:
        if self.settings.worker_user and self.settings.compose.enabled:
            raise ValueError(
                "compose.enabled: true is refused in server mode until per-task "
                "scoped tokens exist (roadmap 036)"
            )
        return self

    # end 031 Task 1

    def codex_cli_prefix(self) -> list[str]:
        s = self.settings
        if s.worker_user and s.codex_worker_cli is not None:
            return [str(s.codex_worker_cli)]
        return [str(s.codex_cli or "codex")]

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

    # M3c Task 8
    def sandbox_deny_read(self) -> list[Path]:
        """Paths sandboxed commands may never read: every account's config dir
        (credentials, transcripts), then the gh config dir when set. Each is
        followed by its resolved form when that differs (M3c security review:
        `/tmp/x` must also deny `/private/tmp/x`, a symlink its target)."""
        paths = [a.config_dir for a in self.accounts]
        if self.settings.gh_config_dir is not None:
            paths.append(self.settings.gh_config_dir)
        # M4L Task 1: the Linear key's dir, the gh dir's twin.
        if self.settings.linear_config_dir is not None:
            paths.append(self.settings.linear_config_dir)
        # end M4L Task 1
        # M4S Task 11 (Task 4's finding): the Telegram bot token file, a
        # core secret (core_secrets) that sandboxed Bash could still read.
        if self.settings.telegram_token_file is not None:
            paths.append(self.settings.telegram_token_file)
        # end M4S Task 11
        expanded: list[Path] = []
        for p in paths:
            real = p.resolve()
            expanded += [p] if real == p else [p, real]
        return list(dict.fromkeys(expanded))

    # M3c Task 9: repos.yaml is re-read on the daemon's tick, so `repo add`
    # (CLI or dashboard) reaches a running daemon without a restart.
    _config_dir: Path | None = PrivateAttr(default=None)
    _repos_sig: tuple[int, int, int] | None = PrivateAttr(default=None)
    # M3c Task 9 fixes: the last in-use aliases passed to reload_repos, and
    # the aliases kept although the file dropped or changed them (logged once).
    _repos_in_use: frozenset[str] = PrivateAttr(default_factory=frozenset)
    _repos_kept: set[str] = PrivateAttr(default_factory=set)

    @property
    def config_dir(self) -> Path | None:
        """The directory load_config read; None for a Config built in code."""
        return self._config_dir

    # M3c Task 9 fixes
    @property
    def repos_path(self) -> Path | None:
        """The repo list file: `repos_file` when set, else <config dir>/
        repos.yaml; None for a Config built in code without either."""
        if self.settings.repos_file is not None:
            return self.settings.repos_file
        if self._config_dir is None:
            return None
        return self._config_dir / "repos.yaml"

    def reload_repos(
        self, force: bool = False, in_use: Collection[str] | None = None
    ) -> bool:
        """Re-read the repo list file (`repos_path`) when it changed (inode,
        mtime, size) and update `self.repos` in place, so every holder of the
        list sees it. True if the list changed. A missing, unreadable or
        invalid file keeps the old list (logged once per file version): a
        half-written file never empties it.

        M3c Task 9 fixes. Additive while tasks use a repo: `in_use` is the
        aliases of tasks that are not done or cancelled (the daemon's tick
        passes it; None: the last set passed). Such an alias is never dropped
        or changed; its old entry stays until a restart (logged once). New
        aliases and entries no open task uses are taken from the file. The
        candidate list must pass home_confinement and check_new_repo_paths
        (the checks `repo add` runs), else the old list stays, logged like
        invalid YAML."""
        path = self.repos_path
        if path is None:
            return False
        if in_use is not None:
            self._repos_in_use = frozenset(in_use)
        try:
            info = path.stat()
            sig = (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            sig = (0, 0, -1)  # missing: keep the list, log once
        if not force and sig == self._repos_sig:
            return False
        self._repos_sig = sig
        log = logging.getLogger(__name__)
        try:
            data = _read(path)
            if not isinstance(data, dict):
                raise ValueError("it is not a mapping")
            entries = data.get("repos") or []
            if not isinstance(entries, list):
                raise ValueError("`repos:` is not a list")
            merged, kept = self._merge_repos(
                [RepoConfig.model_validate(r) for r in entries]
            )
            warn_ignored_repo_keys(entries, path)  # M4 Task 1 fixes
            current = {r.alias: r for r in self.repos}
            fresh = [r for r in merged if current.get(r.alias) != r]
            warn_network_validation(  # M4S Task 9; fullaccess: per repo
                fresh, path, partial(_repo_full_access_of, self.settings)
            )
            candidate = self.model_copy(update={"repos": merged})
            # M4 Task 1 fixes: model_copy skips the model validators; the
            # rule startup enforces is checked on the candidate list here.
            check_worker_rule(self.settings, merged)
            # end M4 Task 1 fixes
            # Imported here: home_confine imports this module.
            from switchboard.runtimes.home_confine import home_confinement

            home_confinement(candidate)
            check_new_repo_paths(candidate, fresh)
        except Exception as exc:
            log.warning(
                "%s could not be re-read (%s); keeping the old list of %d repo(s)",
                path,
                str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                len(self.repos),
            )
            return False
        for alias in sorted(kept - self._repos_kept):
            log.warning(
                "%s dropped or changed repo %r, but open tasks use it: the old "
                "entry is kept; the removal or change needs a restart",
                path,
                alias,
            )
        self._repos_kept = kept
        if merged == self.repos:
            return False
        self.repos[:] = merged
        return True

    def _merge_repos(
        self, repos: list[RepoConfig]
    ) -> tuple[list[RepoConfig], set[str]]:
        """The file's list, except that an alias in use keeps its current
        entry, also when the file dropped it. (list, aliases kept)."""
        current = {r.alias: r for r in self.repos}
        in_file = {r.alias for r in repos}
        merged: list[RepoConfig] = []
        kept: set[str] = set()
        for repo in repos:
            old = current.get(repo.alias)
            if old is not None and repo.alias in self._repos_in_use:
                if old != repo:
                    kept.add(repo.alias)
                merged.append(old)
            else:
                merged.append(repo)
        for old in self.repos:
            if old.alias not in in_file and old.alias in self._repos_in_use:
                kept.add(old.alias)
                merged.append(old)
        return merged, kept

    # end M3c Task 9 fixes

    def _remember_dir(self, config_dir: Path, sig: tuple[int, int, int] | None) -> None:
        self._config_dir = config_dir
        self._repos_sig = sig

    # end M3c Task 9


# M4 Task 1 fixes
def check_worker_rule(settings: Settings, repos: Collection[RepoConfig]) -> None:
    """Server mode (worker_user) runs validation commands through the sudo hop
    deploy/check-worker-cli: a repo with a `validation:` block needs
    `delivery.check_worker_cli`, which must be absolute. Raises ValueError.
    Config's model validator and `Config.reload_repos` (whose model_copy
    skips validators) both call it."""
    d = settings.delivery
    if d.check_worker_cli is not None and not d.check_worker_cli.is_absolute():
        raise ValueError("delivery.check_worker_cli must be an absolute path")
    if (
        settings.worker_user
        and d.check_worker_cli is None
        and any(r.validation is not None for r in repos)
    ):
        raise ValueError(
            "delivery.check_worker_cli is required when worker_user is set and a "
            "repo has a validation block (deploy/check-worker-cli)"
        )


def warn_ignored_repo_keys(entries: object, source: Path) -> None:
    """RepoConfig ignores unknown top-level keys (an older daemon reads a
    newer file), so a typo like `valdation:` would turn checks off silently:
    one warning per repo naming the ignored keys. Never their values."""
    if not isinstance(entries, list):
        return
    known = set(RepoConfig.model_fields)
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        extra = sorted(str(k)[:64] for k in entry if k not in known)
        if not extra:
            continue
        alias = entry.get("alias")
        name = repr(alias[:64]) if isinstance(alias, str) else f"#{i + 1}"
        logging.getLogger(__name__).warning(
            "%s: repo %s has unknown keys, ignored: %s",
            source,
            name,
            ", ".join(extra),
        )


# end M4 Task 1 fixes


# M4S Task 9
def warn_network_validation(
    repos: list["RepoConfig"],
    source: Path,
    full_access: Callable[["RepoConfig"], bool] | None = None,  # fullaccess
) -> None:
    """Validation is always offline (spec §5.7). A config that still asks for
    the network loads (the daemon starts, doctor can list it), but each such
    repo gets one warning naming its `network: true` commands and the fix
    (admission refuses the repo until it is fixed), and one naming the old
    opt-in keys it sets, which are UNUSED. Names only, never values."""
    # Imported here: workflow.validation imports this module.
    from switchboard.workflow.validation import NETWORK_REFUSED, network_commands

    log = logging.getLogger(__name__)
    for repo in repos:
        if repo.validation is None:
            continue
        # fullaccess: a full-access repo's validation runs online (no
        # warning); `full_access` reads the entry against switchboard.yaml
        if full_access is not None and full_access(repo):
            continue
        # end fullaccess
        if names := network_commands(repo.validation):
            log.warning(
                "%s: repo %r: validation commands %s ask for the network, so "
                "deliveries are refused; fix: %s",
                source,
                repo.alias,
                ", ".join(names),
                NETWORK_REFUSED,
            )
        keys = [
            f"validation.{k}"
            for k in ("macos_network", "linux_network")
            if getattr(repo.validation, k)
        ]
        if keys:
            log.warning(
                "%s: repo %r sets %s, which are UNUSED since M4S (validation is "
                "always offline) and ignored; fix: remove them",
                source,
                repo.alias,
                ", ".join(keys),
            )


# end M4S Task 9


def pop_secret(environ: MutableMapping[str, str], name: str) -> str | None:
    """Take a secret out of the environment so no child process inherits it."""
    return environ.pop(name, None) or None


def pop_telegram_token(environ: MutableMapping[str, str]) -> str | None:
    """Take the bot token out of the environment so no child process inherits it."""
    return pop_secret(environ, TELEGRAM_TOKEN_ENV)


# M4 final security review (I4)
def read_secret_file(path: Path, setting: str) -> str:
    """The stripped text of a secret file: a regular file (no symlink) that
    only its owner can read or write. ValueError names `setting` and the
    fix otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"{setting} {path} cannot be opened: {exc.strerror}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{setting} {path} is not a regular file")
        if st.st_mode & 0o077:
            raise ValueError(
                f"{setting} {path} is readable by others; fix: chmod 600 {path}"
            )
        with os.fdopen(fd, closefd=False) as fh:
            text = fh.read(4096).strip()
    finally:
        os.close(fd)
    if not text:
        raise ValueError(f"{setting} {path} is empty")
    return text


def telegram_token(
    settings: "Settings", environ: MutableMapping[str, str]
) -> str | None:
    """The bot token: SWITCHBOARD_TELEGRAM_TOKEN (always popped from
    `environ`), else `telegram_token_file`. ValueError for an unsafe file."""
    token = pop_telegram_token(environ)
    if token is None and settings.telegram_token_file is not None:
        token = read_secret_file(settings.telegram_token_file, "telegram_token_file")
    return token


# end M4 final security review (I4)


# M4S Task 4 (spec §7.4, S18): Core's own secrets, for the tracker-token
# test (Task 17) and doctor. Intake sources declare theirs on the source
# (workflow/intake.IntakeSource.secret_envs / secret_dirs).
def core_secrets(config: "Config") -> tuple[tuple[str, ...], tuple[Path, ...]]:
    """(env names, paths): every daemon secret env name (SECRET_ENVS, the
    GitHub and Linear names) and every secret dir or file that is set (the
    gh dir, the Linear dir, the Telegram token file, each account dir).
    Never values."""
    # Imported here: runtimes.env imports this module.
    from switchboard.runtimes.env import GITHUB_ENVS, LINEAR_ENVS

    envs = tuple(dict.fromkeys((*SECRET_ENVS, *GITHUB_ENVS, *LINEAR_ENVS)))
    s = config.settings
    paths = [s.gh_config_dir, s.linear_config_dir, s.telegram_token_file]
    paths += [a.config_dir for a in config.accounts]
    return envs, tuple(dict.fromkeys(p for p in paths if p is not None))


CORE_SECRETS = core_secrets  # the plan's name (Tasks 14, 17)
# end M4S Task 4


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


# M3c Task 9 fixes
def check_new_repo_paths(candidate: Config, repos: list[RepoConfig]) -> None:
    """The reload's hook for new or changed repo paths: `repos` are the
    entries of `candidate` that a hand edit of the repo list added or changed.
    Raise ValueError to refuse the reload (the old list stays, logged).

    M3c Task 10 fixes: each path is vetted like `repo add` vets it
    (`home_confine.check_read_allow`: laptop mode only)."""
    # Imported here: home_confine imports this module.
    from switchboard.runtimes.home_confine import check_read_allow

    for repo in repos:
        if problem := check_read_allow(candidate, repo.path):
            raise ValueError(f"repo {repo.alias}: {problem}")


# end M3c Task 9 fixes


# 087 T1
def repo_doc_pages(config: "Config", alias: str) -> bool:
    """True when doc pages are on globally and the repo's entry opts in.
    False for an unknown alias."""
    if not config.settings.doc_pages.enabled:
        return False
    repo = next((r for r in config.repos if r.alias == alias), None)
    return bool(repo and repo.doc_pages and repo.doc_pages.enabled)


# end 087 T1


# Pair Task 20
def repo_yolo(config: "Config", alias: str) -> bool:
    """The repo's `yolo` when its repos.yaml entry sets it, else
    switchboard.yaml's (on by default). KeyError for an unknown alias."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        raise KeyError(alias)
    return repo.yolo if repo.yolo is not None else config.settings.yolo


# end Pair Task 20


# 041
# 062 stack on built
def repo_plan_stack_on_built(config: "Config", alias: str | None) -> bool:
    """The repo's `plan_stack_on_built` when set, else switchboard.yaml's."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is not None and repo.plan_stack_on_built is not None:
        return repo.plan_stack_on_built
    return config.settings.plan_stack_on_built


# end 062


def repo_auto_approve_plan(config: "Config", alias: str | None) -> bool:
    """The repo's `auto_approve_plan` when its repos.yaml entry sets it, else
    switchboard.yaml's (off by default). False for an unknown alias (fail
    closed: the operator is asked)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return False
    if repo.auto_approve_plan is not None:
        return repo.auto_approve_plan
    return config.settings.auto_approve_plan


# 091 Task 1
def repo_task_mode(
    config: "Config", alias: str | None
) -> Literal["composed", "native"]:
    """The repo's `task_mode` when its repos.yaml entry sets it, else
    switchboard.yaml's `native.default_mode` ("composed" by default).
    "composed" for an unknown alias (the existing flow)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return "composed"
    if repo.task_mode is not None:
        return repo.task_mode
    return config.settings.native.default_mode


# end 091 Task 1


AutoApproveSource = Literal["repo", "inherited"]


def auto_approve_plan_source(config: "Config", alias: str) -> AutoApproveSource:
    """Where the repo's value comes from (doctor, the event): its repos.yaml
    entry, or switchboard.yaml."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is not None and repo.auto_approve_plan is not None:
        return "repo"
    return "inherited"


# end 041


# fullaccess
FullAccessSource = Literal["repo", "inherited", "server"]


# fullaccess fixes
MACOS = sys.platform == "darwin"  # a module attribute: tests set it


def default_full_access(settings: "Settings") -> bool:
    """switchboard.yaml's `full_access` when set, else on for a macOS laptop
    (no worker_user) only: the brief's laptop mode; elsewhere opt-in."""
    if settings.full_access is not None:
        return settings.full_access
    return MACOS and not settings.worker_user


# end fullaccess fixes


# 060 self-restart
def self_update_enabled(settings: "Settings") -> bool:
    """`self_update.enabled` when set, else on for a macOS laptop (no
    worker_user) only, like `default_full_access`."""
    if settings.self_update.enabled is not None:
        return settings.self_update.enabled
    return MACOS and not settings.worker_user


# end 060 self-restart


def repo_full_access(config: "Config", alias: str | None) -> bool:
    """Full-access mode for the repo's build runs and validation: False
    whenever `worker_user` is set (a server keeps its isolation) or the
    alias is unknown (fail closed), else the repo's `full_access` when its
    repos.yaml entry sets it, else switchboard.yaml's (unset: on for a macOS
    laptop only, `default_full_access`)."""
    if config.settings.worker_user:
        return False
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return False
    if repo.full_access is not None:
        return repo.full_access
    return default_full_access(config.settings)  # fullaccess fixes


# agents push
def repo_agents_push(config: "Config", alias: str | None) -> bool:
    """A composed build agent of the repo pushes its own task branch through
    Core: the repo's `agents_push` when set, else switchboard.yaml's, else on
    for a laptop (no worker_user) and off on a server. An unknown alias is
    off (fail closed)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return False
    if repo.agents_push is not None:
        return repo.agents_push
    if config.settings.agents_push is not None:
        return config.settings.agents_push
    return not config.settings.worker_user


# end agents push


def full_access_source(config: "Config", alias: str) -> FullAccessSource:
    """Where the repo's full-access value comes from (doctor, the UI):
    "server" (ignored there), "repo" (its repos.yaml entry), "inherited"."""
    if config.settings.worker_user:
        return "server"
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is not None and repo.full_access is not None:
        return "repo"
    return "inherited"


def _repo_full_access_of(settings: "Settings", repo: "RepoConfig") -> bool:
    """`repo_full_access` for one entry against `settings` (the load-time
    warning reads entries before a Config holds them)."""
    if settings.worker_user:
        return False
    if repo.full_access is not None:
        return repo.full_access
    return default_full_access(settings)  # fullaccess fixes


# end fullaccess


# skip permissions
SkipPermissionsSource = Literal["repo", "inherited"]


def repo_skip_permissions(config: "Config", alias: str | None) -> bool:
    """Skip-permissions mode for the repo's Claude runs: the repo's
    `skip_permissions` when its repos.yaml entry sets it, else
    switchboard.yaml's (on by default); False for an unknown alias (fail
    closed, like `repo_full_access`)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return False
    if repo.skip_permissions is not None:
        return repo.skip_permissions
    return config.settings.skip_permissions


def skip_permissions_source(config: "Config", alias: str) -> SkipPermissionsSource:
    """Where the repo's skip-permissions value comes from (doctor, the UI)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is not None and repo.skip_permissions is not None:
        return "repo"
    return "inherited"


# end skip permissions


def load_config(config_dir: Path, *, settings_text: str | None = None) -> Config:
    # config changes: `settings_text` stands in for switchboard.yaml's text
    # (a change from chat, validated by this same loader before it is written)
    if settings_text is None:
        settings = Settings(**_read(config_dir / "switchboard.yaml"))
    else:
        settings = Settings(**(yaml.safe_load(settings_text) or {}))
    # end config changes
    # M3c Task 9 fixes: `repos_file` when set (a missing one is an empty
    # list: `repo add` creates it), else <config dir>/repos.yaml.
    repos_path = settings.repos_file or config_dir / "repos.yaml"
    # M3c Task 9: the file's signature is taken before it is read, so a
    # change racing the read is picked up by the next reload_repos().
    absent = False  # M3c final review
    try:
        info = repos_path.stat()
        repos_sig = (info.st_ino, info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        repos_sig, absent = None, True
    except OSError:
        repos_sig = None
    missing_ok = settings.repos_file is not None and repos_sig is None
    # M3c final review: a missing default <config dir>/repos.yaml is an empty
    # list too (logged once here; the reload stays quiet until the file
    # appears), not a traceback in every command and the daemon.
    if absent and not missing_ok:
        logging.getLogger(__name__).warning(
            "%s does not exist: the repo list is empty (`switchboard repo add` "
            "creates it)",
            repos_path,
        )
        missing_ok, repos_sig = True, (0, 0, -1)
    repo_entries = [] if missing_ok else _read(repos_path).get("repos", [])
    config = Config(
        settings=settings,
        accounts=_read(config_dir / "accounts.yaml").get("accounts", []),
        repos=repo_entries,
    )
    warn_ignored_repo_keys(repo_entries, repos_path)  # M4 Task 1 fixes
    warn_network_validation(  # M4S Task 9; fullaccess: per repo
        config.repos, repos_path, partial(_repo_full_access_of, settings)
    )
    config._remember_dir(config_dir, repos_sig)
    return config


# M4S final fix B: a refused config as text for `serve`, `doctor` and every
# other command (cli.main), instead of a traceback.
def config_error_text(exc: ValidationError) -> str:
    """One `<file> <setting>: <message>` per problem, joined with "; ".
    Never the input value (pydantic's `input_value` would print a secret
    set in the wrong place), no URL, no traceback."""
    parts = []
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    for err in errors:
        loc = [str(p) for p in err.get("loc", ())]
        if exc.title == "Settings":
            file = "switchboard.yaml"
        elif loc[:1] == ["accounts"]:
            file = "accounts.yaml"
        elif loc[:1] == ["repos"]:
            file = "repos.yaml"
        else:
            file = ""
        where = " ".join(x for x in (file, ".".join(loc)) if x)
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        parts.append(f"{where}: {msg}" if where else msg)
    return "; ".join(parts) or "invalid"


# end M4S final fix B


# M3c Task 6 fixes: `--config` defaults, so a printed fix line runs as
# written on the server. Read when the parser is built (each `main` call).
CONFIG_ENV = "SWITCHBOARD_CONFIG"
DEFAULT_CONFIG_DIR = Path("/etc/switchboard")


def default_config_dir(environ: Mapping[str, str] | None = None) -> Path | None:
    """$SWITCHBOARD_CONFIG when set, else /etc/switchboard when it exists,
    else None (the flag stays required)."""
    env = os.environ if environ is None else environ
    if env.get(CONFIG_ENV):
        return Path(env[CONFIG_ENV])
    return DEFAULT_CONFIG_DIR if DEFAULT_CONFIG_DIR.is_dir() else None


def add_config_argument(parser: argparse.ArgumentParser) -> None:
    """Every subcommand's `--config`, with the same default."""
    default = default_config_dir()
    parser.add_argument(
        "--config",
        type=Path,
        default=default,
        required=default is None,
        help=(
            f"config directory (default: ${CONFIG_ENV}, else "
            f"{DEFAULT_CONFIG_DIR} if it exists)"
        ),
    )


# end M3c Task 6 fixes
