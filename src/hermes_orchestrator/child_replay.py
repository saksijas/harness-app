"""Offline replay harness for child-task model comparison (INFRA-557 slice 2).

INFRA-557 compares Haiku, Sonnet and Opus per child-task class by replaying
15-20 real briefs per class captured by a sibling slice into a corpus JSONL
(one record per brief). This module is the pure library the CLI thin
wrapper (``operator-tools/child-replay.py``) defers to -- see that script's
docstring for the run shape.

The corpus input contract (one JSON object per line) is, verbatim, the
sibling slice's output shape:

* ``class``: one of ``inspection``, ``implementation``, ``correction``,
  ``critique``, ``planning``, ``other``;
* ``subagent_type``, ``model_used``, ``prompt``, ``parent_cwd``;
* ``worktree`` and ``branch`` (may be ``null``);
* ``base_sha`` (may be ``null``) and ``base_sha_source`` (``"branch"``,
  ``"main_at_time"`` or ``"none"`` -- informational only, not used by
  any replay/plan logic here);
* ``result`` (the original child's final text);
* ``metrics``: ``weighted_cost``, input/output/cache tokens, ``turns``,
  ``resumes``.

This module never invokes the real ``claude`` binary itself -- every
replay and judge call goes through the injected :class:`Runner` protocol,
so tests exercise a fake. :class:`ClaudeCliRunner` is the production
implementation an operator's ``--execute`` run wires in; it is not
exercised by this repo's test suite (INFRA-557 slice 2's build rules:
build and test the harness, never spend real tokens running it).

Safety rails, all enforced before anything runs:

* :func:`enforce_caps` refuses a planned run over ``--max-replays`` or
  ``--budget`` before a single :class:`Runner` call is made; the same
  ceiling is re-checked live, call by call (including judge calls), by
  the closure :func:`execute_replays` builds around its per-call cap
  state -- a judged ``inspection``/``critique``/``planning`` record makes
  two :class:`Runner` calls (replay + judge), and the live check is what
  catches a budget/cap crossed by the second one, not the static
  upfront count.
* :func:`guard_target_path` hard-refuses any path under ``~/.claude*``
  or under a protected repo root (by default, the checkout this module
  itself is running from) -- never the live checkout, never a live
  ``.claude*`` profile directory.
* An ``--execute`` replay is offline: briefs that require a
  side-effecting command are planned as skipped
  (:data:`SIDE_EFFECTING_BRIEF`); each replay runs in a disposable
  ``git clone --shared`` whose remotes have no usable push URL
  (:func:`create_replay_checkout`), under an allowlisted environment with
  every state dir redirected (:func:`build_replay_env`) and a
  ``--disallowedTools`` list covering push/gh/linear/Harness CLI
  (:func:`build_claude_argv`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any, Protocol

from hermes_orchestrator import command_aliases
from hermes_orchestrator.token_census import WEIGHTS

# ---------------------------------------------------------------------
# Model catalog: the one documented constant table backing both the
# plan-mode price-ratio cost estimate and the concrete model id each
# Runner call is made with.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelInfo:
    canonical: str
    model_id: str
    input_price_usd_per_mtok: float


#: Published Claude API list prices (input $/1M tokens; cached 2026-06-24
#: from the claude-api skill's pricing reference). Haiku 4.5 ($1/$5),
#: Sonnet 5 ($2/$10) and Opus 5 ($5/$25) all price output tokens at
#: exactly 5x their own input price -- the SAME ratio the corpus's
#: ``weighted_cost`` metric already applies to output tokens (see
#: :data:`hermes_orchestrator.token_census.WEIGHTS`, ``out`` = 5x
#: ``in``). That means the input price alone is a valid multiplier for
#: SCALING one model's ``weighted_cost`` to another model's: the ratio
#: holds for the blended input+output total, not only the input share.
#: Cache tokens are a small share of a typical child-task prompt and are
#: assumed to scale by the same ratio -- a documented approximation, not
#: an exact per-token-kind repricing.
MODEL_CATALOG: dict[str, ModelInfo] = {
    "haiku": ModelInfo("haiku", "claude-haiku-4-5", 1.00),
    "sonnet": ModelInfo("sonnet", "claude-sonnet-5", 2.00),
    "opus": ModelInfo("opus", "claude-opus-5", 5.00),
}


def normalize_model(raw: str | None) -> str | None:
    """Map a free-form model string (an alias, or a full model id like
    ``claude-sonnet-5``) to a :data:`MODEL_CATALOG` key, or ``None`` when
    it names none of them."""

    if not raw:
        return None
    low = raw.lower()
    for key in MODEL_CATALOG:
        if key in low:
            return key
    return None


def price_ratio(target: str, source: str) -> float:
    """``target`` model's input price divided by ``source``'s -- see
    :data:`MODEL_CATALOG`'s docstring for why this is a valid multiplier
    for a whole ``weighted_cost`` figure, not only its input share."""

    return (
        MODEL_CATALOG[target].input_price_usd_per_mtok
        / MODEL_CATALOG[source].input_price_usd_per_mtok
    )


# ---------------------------------------------------------------------
# Corpus records.
# ---------------------------------------------------------------------

#: The class vocabulary the sibling corpus-producing slice emits.
CLASSES: tuple[str, ...] = (
    "inspection",
    "implementation",
    "correction",
    "critique",
    "planning",
    "other",
)

#: Judged by diff + focused-test outcome after the replay runs.
TEST_JUDGED_CLASSES: frozenset[str] = frozenset({"implementation", "correction"})

#: Judged by a pairwise LLM-judge prompt (original result vs replay
#: result), for a fixed judge model -- ``needs_judge`` until that judge
#: call actually runs.
PAIRWISE_JUDGED_CLASSES: frozenset[str] = frozenset(
    {"inspection", "critique", "planning"}
)


@dataclass(frozen=True, slots=True)
class CorpusRecord:
    """One parsed corpus line. ``class`` is a Python keyword, so the
    field is ``cls`` here; :func:`parse_corpus_record` reads it from the
    JSON object's ``"class"`` key."""

    record_id: str
    cls: str
    subagent_type: str
    model_used: str
    prompt: str
    parent_cwd: str
    worktree: str | None
    branch: str | None
    base_sha: str | None
    base_sha_source: str
    result: str
    metrics: Mapping[str, Any]


def _record_id(data: Mapping[str, Any]) -> str:
    """A stable id for one corpus record, used as half of the
    ``(record_id, model)`` resume/skip key -- deterministic across runs
    of the same corpus line, so re-running ``plan``/``run`` over an
    unchanged corpus always lands on the same keys."""

    basis = json.dumps(
        {
            "class": data.get("class"),
            "subagent_type": data.get("subagent_type"),
            "model_used": data.get("model_used"),
            "prompt": data.get("prompt"),
            "parent_cwd": data.get("parent_cwd"),
            "worktree": data.get("worktree"),
            "branch": data.get("branch"),
            "base_sha": data.get("base_sha"),
        },
        sort_keys=True,
    )
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def parse_corpus_record(data: Mapping[str, Any]) -> CorpusRecord:
    return CorpusRecord(
        record_id=_record_id(data),
        cls=str(data.get("class", "other")),
        subagent_type=str(data.get("subagent_type", "")),
        model_used=str(data.get("model_used", "")),
        prompt=str(data.get("prompt", "")),
        parent_cwd=str(data.get("parent_cwd", "")),
        worktree=data.get("worktree"),
        branch=data.get("branch"),
        base_sha=data.get("base_sha"),
        base_sha_source=str(data.get("base_sha_source") or "none"),
        result=str(data.get("result", "")),
        metrics=dict(data.get("metrics") or {}),
    )


def load_corpus(path: Path) -> list[CorpusRecord]:
    records: list[CorpusRecord] = []
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        records.append(parse_corpus_record(json.loads(stripped)))
    return records


# ---------------------------------------------------------------------
# Plan mode: never runs anything.
# ---------------------------------------------------------------------


#: ``skip_reason`` for a brief whose own text requires a side-effecting
#: command (see :data:`SIDE_EFFECT_PATTERNS`). Such a brief is planned
#: -- visible in the plan table and its counts -- but never run: its
#: outcome depends on pushing, submitting or mutating remote/live state,
#: which an offline replay must never do and cannot meaningfully fake.
SIDE_EFFECTING_BRIEF = "side_effecting_brief"

#: Commands whose presence in a brief's text marks it
#: :data:`SIDE_EFFECTING_BRIEF`. ``gh`` and ``linear issue`` count only
#: their mutating subcommands (``gh pr view``, ``gh api`` GETs and
#: ``linear issue view`` are reads -- still denied to the child by
#: :data:`REPLAY_DISALLOWED_TOOLS`, but not a reason to skip the brief);
#: ``hermes-orchestrator`` counts when a submit/candidate/reviewer-fix/
#: intake-ack/hermes-command verb follows it within its first few argv
#: tokens (the bare name, ``uv run hermes-orchestrator`` and the installed
#: launcher path alike), not anywhere later in a prose line; its
#: noun-verb spellings are resolved by :func:`_launcher_side_effect`.
#: ``git push`` counts wholesale, even in a prohibition -- a text match
#: cannot tell "run" from "never run", and skipping errs on the offline
#: side.
SIDE_EFFECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?push\b"),
    re.compile(
        r"\bgh\s+(?:pr\s+(?:create|merge|close|edit|comment|review|ready|reopen)"
        r"|issue\s+(?:create|edit|close|comment|reopen|delete)"
        r"|release\s+create|repo\s+(?:create|delete|edit))\b"
    ),
    re.compile(
        r"\bgh\s+api\b[^\n]*(?:-X|--method)[\s=]*[\"']?(?:POST|PATCH|PUT|DELETE)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\blinear\s+issue\s+(?:create|update|edit|comment|close|delete|move|"
        r"start|assign)\b"
    ),
    re.compile(
        r"\bhermes-orchestrator(?:[ \t]+-{0,2}[\w./=-]+){0,4}?[ \t]+"
        r"(?:submit|candidate|reviewer-fix|intake-ack|hermes-command)(?![\w-])"
    ),
)

#: The ``args.command`` values whose launcher invocation is side-effecting,
#: whichever spelling names them (``issue submit`` is ``candidate``,
#: ``review fix`` is ``reviewer-fix``, ``packet ack`` is ``intake-ack``,
#: ``review submit`` is ``submit-review``).
SIDE_EFFECTING_COMMANDS = frozenset(
    {"candidate", "reviewer-fix", "intake-ack", "hermes-command", "submit-review"}
)
_LAUNCHER_WORD = re.compile(r"(?<![\w-])hermes-orchestrator(?![\w-])")
#: Prose punctuation around a command word in a brief (``fix.``, `` `x` ``).
_PROSE_PUNCTUATION = "`'\".,;:()"


def _launcher_side_effect(prompt: str) -> bool:
    """Whether any ``hermes-orchestrator`` invocation in ``prompt``
    resolves to a :data:`SIDE_EFFECTING_COMMANDS` command.

    INFRA-600 (correction a34949b5, packet 1): resolved by
    :func:`command_aliases.legacy_command_of_argv` -- the one resolver
    the review gate uses, which skips a ``--`` and the root
    ``--repo-root``/``--state-dir`` options between the noun and its
    verb exactly where argparse does -- instead of a noun/verb adjacency
    regex that missed ``review --state-dir /s fix``."""

    for line in prompt.splitlines():
        for match in _LAUNCHER_WORD.finditer(line):
            words = [
                word.strip(_PROSE_PUNCTUATION) for word in line[match.end() :].split()
            ]
            command = command_aliases.legacy_command_of_argv(
                [word for word in words if word]
            )
            if command in SIDE_EFFECTING_COMMANDS:
                return True
    return False


def side_effecting_reason(prompt: str) -> str | None:
    """:data:`SIDE_EFFECTING_BRIEF` if ``prompt`` names any command in
    :data:`SIDE_EFFECT_PATTERNS`, else ``None``."""

    for pattern in SIDE_EFFECT_PATTERNS:
        if pattern.search(prompt):
            return SIDE_EFFECTING_BRIEF
    if _launcher_side_effect(prompt):
        return SIDE_EFFECTING_BRIEF
    return None


@dataclass(frozen=True, slots=True)
class ReplayPlan:
    record: CorpusRecord
    target_model: str
    estimated_weighted_cost: float
    #: Set at plan time (see :func:`plan_replays`) for a pair that must
    #: never run; :func:`execute_replays` records it as a ``skipped`` row
    #: without a :class:`Runner` call, and caps/budget ignore it.
    skip_reason: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.record.record_id, self.target_model)


def plan_replays(
    records: Iterable[CorpusRecord], models: Iterable[str]
) -> list[ReplayPlan]:
    """One :class:`ReplayPlan` per ``(record, model)`` pair, with the
    original ``weighted_cost`` scaled by :func:`price_ratio`. A record
    whose own ``model_used`` isn't recognized, or a target model outside
    :data:`MODEL_CATALOG`, falls back to a 1.0 ratio (no scaling) rather
    than failing the whole plan -- the estimate is then just the
    original cost, clearly a same-tier assumption. A record whose brief
    is side-effecting (see :func:`side_effecting_reason`) is still
    planned, carrying ``skip_reason``, so it shows up in the plan and its
    counts instead of vanishing."""

    plans: list[ReplayPlan] = []
    for record in records:
        skip_reason = side_effecting_reason(record.prompt)
        source = normalize_model(record.model_used)
        original_cost = float(record.metrics.get("weighted_cost", 0.0) or 0.0)
        for raw_model in models:
            target = normalize_model(raw_model) or raw_model.strip().lower()
            if source is not None and target in MODEL_CATALOG:
                ratio = price_ratio(target, source)
            else:
                ratio = 1.0
            plans.append(
                ReplayPlan(
                    record=record,
                    target_model=target,
                    estimated_weighted_cost=original_cost * ratio,
                    skip_reason=skip_reason,
                )
            )
    return plans


def render_plan(plans: Sequence[ReplayPlan]) -> str:
    """The plan table. Skipped pairs are listed (with their skip reason)
    and counted, but excluded from the estimated-cost totals, which cover
    only the pairs an ``--execute`` run would actually make."""

    lines = [
        "record_id         class           subagent_type              "
        "model    estimated_weighted_cost  status",
    ]
    totals: dict[str, float] = defaultdict(float)
    runnable: dict[str, int] = defaultdict(int)
    skipped: dict[tuple[str, str], int] = defaultdict(int)
    for plan in plans:
        if plan.skip_reason is None:
            totals[plan.target_model] += plan.estimated_weighted_cost
            runnable[plan.target_model] += 1
            status = "planned"
        else:
            skipped[(plan.target_model, plan.skip_reason)] += 1
            status = f"skipped:{plan.skip_reason}"
        lines.append(
            f"{plan.record.record_id:<18}{plan.record.cls:<16}"
            f"{plan.record.subagent_type:<27}{plan.target_model:<9}"
            f"{plan.estimated_weighted_cost:<25,.2f}{status}"
        )
    lines.append("")
    lines.append("Totals by model (runnable pairs only):")
    for model in sorted(set(totals) | {m for m, _ in skipped}):
        lines.append(f"  {model}: {totals[model]:,.2f} ({runnable[model]} planned)")
    if skipped:
        lines.append("Skipped by model:")
        for (model, reason), count in sorted(skipped.items()):
            lines.append(f"  {model}: {count} {reason}")
    lines.append(
        f"Planned pairs: {sum(runnable.values())}; "
        f"skipped pairs: {sum(skipped.values())}"
    )
    lines.append(f"Grand total estimated weighted cost: {sum(totals.values()):,.2f}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------
# Caps -- checked before any Runner call is made.
# ---------------------------------------------------------------------


class ReplayCapExceeded(RuntimeError):
    """Raised by :func:`enforce_caps`, or live during a run, when
    ``--max-replays`` would be (or was) exceeded."""


class ReplayBudgetExceeded(RuntimeError):
    """Raised by :func:`enforce_caps`, or live during a run, when
    ``--budget`` would be (or was) exceeded."""


class ReplayTargetRefused(RuntimeError):
    """Raised when a planned replay's repo resolves to a protected path
    (see :func:`guard_target_path`) -- never the live checkout, never a
    ``~/.claude*`` profile directory."""


def enforce_caps(
    plans: Sequence[ReplayPlan], *, max_replays: int | None, budget: float | None
) -> None:
    """Static, upfront refusal over the WHOLE planned set, before a
    single :class:`Runner` call is made. Does not by itself account for
    extra judge calls a judged record adds -- those are metered live by
    the closure :func:`execute_replays` builds (see this module's
    docstring). Pairs carrying a plan-time ``skip_reason`` never run, so
    they count toward neither cap."""

    plans = [plan for plan in plans if plan.skip_reason is None]
    if max_replays is not None and len(plans) > max_replays:
        raise ReplayCapExceeded(
            f"{len(plans)} planned replays exceeds --max-replays {max_replays}; "
            "refusing before running anything"
        )
    if budget is not None:
        total = sum(plan.estimated_weighted_cost for plan in plans)
        if total > budget:
            raise ReplayBudgetExceeded(
                f"estimated weighted cost {total:,.2f} exceeds --budget {budget:,.2f}; "
                "refusing before running anything"
            )


# ---------------------------------------------------------------------
# Target-path safety rails.
# ---------------------------------------------------------------------


def _this_repo_root() -> Path | None:
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(Path(__file__).resolve().parent),
                "rev-parse",
                "--show-toplevel",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip()).resolve()


def default_protected_roots() -> list[Path]:
    """The checkout this module itself runs from -- never a valid
    clone source for a throwaway replay."""

    root = _this_repo_root()
    return [root] if root is not None else []


def guard_target_path(
    path: Path,
    *,
    home: Path | None = None,
    protected_roots: Iterable[Path] | None = None,
) -> str | None:
    """A refusal reason string if ``path`` must never be used as a
    replay source or destination, else ``None``. Refuses:

    * any path under ``<home>/.claude*`` -- a live Claude Code profile
      directory;
    * any path equal to, or under, one of ``protected_roots`` (default:
      :func:`default_protected_roots`, this module's own checkout) --
      the live/main checkout this tool runs from.
    """

    resolved = path.resolve()
    home_resolved = (home or Path.home()).resolve()
    try:
        rel = resolved.relative_to(home_resolved)
    except ValueError:
        rel = None
    if rel is not None and rel.parts and rel.parts[0].startswith(".claude"):
        return f"refusing to target a path under ~/.claude*: {resolved}"

    roots = (
        list(protected_roots)
        if protected_roots is not None
        else default_protected_roots()
    )
    for root in roots:
        root_resolved = root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            return f"refusing to target the protected repo root: {root_resolved}"
    return None


# ---------------------------------------------------------------------
# The Runner protocol.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunnerResult:
    """One completed :class:`Runner` call. Cache-write tokens are split
    5m/1h exactly like :mod:`hermes_orchestrator.token_census`'s
    ``Turn``, so :meth:`weighted_cost` reuses the same
    :data:`~hermes_orchestrator.token_census.WEIGHTS` table."""

    result_text: str
    input_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    turns: int = 0
    is_error: bool = False
    raw: Mapping[str, Any] | None = None

    def weighted_cost(self) -> float:
        return (
            self.input_tokens * WEIGHTS["in"]
            + self.cache_write_5m_tokens * WEIGHTS["cw5"]
            + self.cache_write_1h_tokens * WEIGHTS["cw1h"]
            + self.cache_read_tokens * WEIGHTS["cr"]
            + self.output_tokens * WEIGHTS["out"]
        )


class Runner(Protocol):
    def run(self, *, model: str, prompt: str, cwd: Path) -> RunnerResult: ...


def parse_claude_json_output(raw: str) -> RunnerResult:
    """Parse ``claude -p --output-format json``'s stdout. Only ever
    exercised in this repo's tests against a canned string -- never
    against a real invocation (see this module's docstring)."""

    data = json.loads(raw)
    usage = data.get("usage") or {}
    cache_creation = usage.get("cache_creation")
    cache_creation = cache_creation if isinstance(cache_creation, dict) else {}
    cw1h = int(cache_creation.get("ephemeral_1h_input_tokens", 0) or 0)
    total_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    cw5 = int(cache_creation.get("ephemeral_5m_input_tokens", total_write - cw1h) or 0)
    return RunnerResult(
        result_text=str(data.get("result", "")),
        input_tokens=int(usage.get("input_tokens", 0) or 0),
        cache_write_5m_tokens=cw5,
        cache_write_1h_tokens=cw1h,
        cache_read_tokens=int(usage.get("cache_read_input_tokens", 0) or 0),
        output_tokens=int(usage.get("output_tokens", 0) or 0),
        turns=int(data.get("num_turns", 0) or 0),
        is_error=bool(data.get("is_error", False)),
        raw=data,
    )


#: The only variables a replayed child inherits from the operator's
#: environment (an allowlist, never a denylist -- anything not named here,
#: including every ``GH_*``/``GITHUB_*``/``LINEAR_*``/``HERMES_*``/
#: ``HARNESS_*``/``ANTHROPIC_*``/``CLAUDE_*`` variable, is dropped).
#: ``CLAUDE_CODE_OAUTH_TOKEN`` is the one credential passed through: it is
#: how ``claude`` authenticates a replay, since the child's
#: ``CLAUDE_CONFIG_DIR`` and ``HOME`` are redirected to an empty per-replay
#: directory and so never reach the operator's profile or its hooks (an
#: operator mints one with ``claude setup-token`` and exports it for the
#: ``--execute`` run).
REPLAY_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "USER",
    "LOGNAME",
    "SHELL",
    "CLAUDE_CODE_OAUTH_TOKEN",
)

#: Relative path of the installed Harness launcher under the operator's
#: real home (see ``capabilities.py``'s ``launcher``).
HARNESS_LAUNCHER_RELPATH = ".local/share/hermes-orchestrator/bin/hermes-orchestrator"

#: ``--disallowedTools`` rules every replayed child runs under (the
#: installed launcher's absolute path is appended by
#: :func:`build_claude_argv`). Deny rules still apply under
#: ``--permission-mode bypassPermissions``.
REPLAY_DISALLOWED_TOOLS: tuple[str, ...] = (
    "Bash(git push:*)",
    "Bash(gh:*)",
    "Bash(linear:*)",
    "Bash(hermes-orchestrator:*)",
    "Bash(uv run hermes-orchestrator:*)",
)


def build_replay_env(base_env: Mapping[str, str], state_dir: Path) -> dict[str, str]:
    """The explicit environment a replayed child runs with: only
    :data:`REPLAY_ENV_ALLOWLIST` variables copied from ``base_env``, plus
    every state/config location the codebase or ``claude`` derives
    (``HOME`` -- the Harness state dir is ``~/.local/share/
    hermes-orchestrator`` and ``db.py`` resolves it from
    ``Path.home()`` --, ``HERMES_HOME``, ``XDG_*``, ``CLAUDE_CONFIG_DIR``)
    pointed under ``state_dir``, a per-replay tmp directory. ``PATH``
    entries under a ``hermes-orchestrator`` directory (the installed
    launcher's ``bin``) are dropped. Git runs without system/global config
    (no credential helpers) and never prompts."""

    env = {key: base_env[key] for key in REPLAY_ENV_ALLOWLIST if key in base_env}
    if "PATH" in env:
        env["PATH"] = os.pathsep.join(
            entry
            for entry in env["PATH"].split(os.pathsep)
            if entry and "hermes-orchestrator" not in entry
        )
    redirected = {
        "HOME": state_dir / "home",
        "HERMES_HOME": state_dir / "hermes-home",
        "XDG_CONFIG_HOME": state_dir / "xdg-config",
        "XDG_DATA_HOME": state_dir / "xdg-data",
        "XDG_STATE_HOME": state_dir / "xdg-state",
        "XDG_CACHE_HOME": state_dir / "xdg-cache",
        "CLAUDE_CONFIG_DIR": state_dir / "claude-config",
    }
    for key, path in redirected.items():
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "child-replay",
            "GIT_AUTHOR_EMAIL": "child-replay@invalid",
            "GIT_COMMITTER_NAME": "child-replay",
            "GIT_COMMITTER_EMAIL": "child-replay@invalid",
        }
    )
    return env


def build_claude_argv(model: str, *, launcher_path: Path) -> list[str]:
    """``claude -p`` argv for one replay: JSON output, permissions
    bypassed, no MCP servers (``--strict-mcp-config`` with none given),
    only the (empty, redirected) user settings source -- so no project
    ``.claude/settings.json`` hooks from the replayed checkout -- and
    :data:`REPLAY_DISALLOWED_TOOLS` plus ``launcher_path`` denied. The
    disallowed rules come last because the flag is variadic; the prompt
    goes on stdin."""

    return [
        "claude",
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--permission-mode",
        "bypassPermissions",
        "--strict-mcp-config",
        "--setting-sources",
        "user",
        "--disallowedTools",
        *REPLAY_DISALLOWED_TOOLS,
        f"Bash({launcher_path}:*)",
    ]


class ClaudeCliRunner:
    """The production :class:`Runner`: ``claude -p`` (argv from
    :func:`build_claude_argv`) with an explicit env from
    :func:`build_replay_env` over a fresh per-call state dir, cwd set to
    the disposable replay clone. :meth:`run` itself is NEVER exercised by
    this repo's tests or by any build/test step -- wired in only for an
    operator's own ``--execute`` invocation (INFRA-557 slice 2's build
    rules); :meth:`build_invocation` is the seam tests inspect."""

    def __init__(self, *, base_env: Mapping[str, str] | None = None) -> None:
        self._base_env = dict(os.environ if base_env is None else base_env)

    def build_invocation(
        self, *, model: str, state_dir: Path
    ) -> tuple[list[str], dict[str, str]]:
        real_home = Path(self._base_env.get("HOME") or Path.home())
        argv = build_claude_argv(
            model, launcher_path=real_home / HARNESS_LAUNCHER_RELPATH
        )
        return argv, build_replay_env(self._base_env, state_dir)

    def run(self, *, model: str, prompt: str, cwd: Path) -> RunnerResult:
        state_dir = Path(tempfile.mkdtemp(prefix="child-replay-state-"))
        try:
            argv, env = self.build_invocation(model=model, state_dir=state_dir)
            proc = subprocess.run(
                argv,
                input=prompt,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=1800,
            )
        finally:
            shutil.rmtree(state_dir, ignore_errors=True)
        return parse_claude_json_output(proc.stdout)


# ---------------------------------------------------------------------
# Disposable replay checkout.
# ---------------------------------------------------------------------

#: Push URL every remote in a replay checkout is set to -- not a
#: resolvable repository, so any ``git push`` fails.
NO_PUSH_URL = "no-push"


def _git(
    args: Sequence[str], *, cwd: Path, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout
    )


def create_replay_checkout(repo_root: Path, base_sha: str, dest: Path) -> str | None:
    """Clone ``repo_root`` into ``dest`` (``--shared --no-checkout``: a
    standalone repository borrowing objects via alternates, so NOTHING is
    registered in ``repo_root``'s ``git worktree list`` and none of its
    config -- remotes, credential settings -- is shared), check out
    ``base_sha`` detached, then point every remote's push URL (including
    the clone's own ``origin``, which is ``repo_root`` itself) at
    :data:`NO_PUSH_URL`. ``None`` on success, else a skip reason."""

    clone = _git(
        ["clone", "--quiet", "--shared", "--no-checkout", str(repo_root), str(dest)],
        cwd=repo_root,
    )
    if clone.returncode != 0:
        return f"git clone failed: {clone.stderr.strip()}"
    checkout = _git(["checkout", "--quiet", "--detach", base_sha], cwd=dest)
    if checkout.returncode != 0:
        return f"git checkout failed: {checkout.stderr.strip()}"
    remotes = _git(["remote"], cwd=dest)
    if remotes.returncode != 0:
        return f"git remote failed: {remotes.stderr.strip()}"
    for remote in remotes.stdout.split():
        set_url = _git(["remote", "set-url", "--push", remote, NO_PUSH_URL], cwd=dest)
        if set_url.returncode != 0:
            return f"git remote set-url --push failed: {set_url.stderr.strip()}"
    return None


# ---------------------------------------------------------------------
# Prompt rewriting.
# ---------------------------------------------------------------------


def rewrite_prompt_worktree(
    prompt: str, *, original_worktree: str | None, tmp_worktree: Path
) -> str:
    """Replace every occurrence of the record's original worktree path
    with the throwaway tmp worktree's path. A no-op when the record
    carried no worktree path."""

    if not original_worktree:
        return prompt
    return prompt.replace(original_worktree, str(tmp_worktree))


# ---------------------------------------------------------------------
# Focused-test judging (implementation / correction).
# ---------------------------------------------------------------------

_TEST_FILE_PATTERN = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*(?:test_[\w.-]+\.py|[\w.-]+_test\.py))"
)


def extract_focused_test_files(prompt: str) -> list[str]:
    """Every distinct pytest-style test file path named in ``prompt``,
    in first-seen order."""

    seen: list[str] = []
    for match in _TEST_FILE_PATTERN.finditer(prompt):
        path = match.group(1)
        if path not in seen:
            seen.append(path)
    return seen


def run_focused_tests(
    cwd: Path,
    test_files: Sequence[str],
    *,
    timeout: float = 600.0,
    env: Mapping[str, str] | None = None,
) -> str:
    """``"pass"``, ``"fail"`` or ``"unknown"`` for the named test files
    in the tmp worktree. ``"unknown"`` when none of the named files
    exist there, or the test command itself could not be run/timed out
    (never conflated with a genuine test failure). ``env`` (the replay's
    scrubbed :func:`build_replay_env` environment, from ``_replay_one``)
    keeps the replayed checkout's own tests off live credentials and
    state too."""

    existing = [f for f in test_files if (cwd / f).exists()]
    if not existing:
        return "unknown"
    try:
        proc = subprocess.run(
            ["uv", "run", "pytest", *existing, "-q"],
            cwd=str(cwd),
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if proc.returncode == 0:
        return "pass"
    if proc.returncode == 1:
        return "fail"
    return "unknown"


def capture_diff(cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "diff"], capture_output=True, text=True, timeout=60
        )
    except OSError:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


# ---------------------------------------------------------------------
# Pairwise judging (inspection / critique / planning).
# ---------------------------------------------------------------------


def build_judge_prompt(record: CorpusRecord, replay_result_text: str) -> str:
    return (
        "You are comparing two AI outputs for the same task. Decide which "
        "is better overall, or call it a tie, and give one sentence why.\n\n"
        f"## Task class: {record.cls}\n\n"
        f"## Original prompt:\n{record.prompt}\n\n"
        f"## Response A (original, model={record.model_used}):\n{record.result}\n\n"
        f"## Response B (replay):\n{replay_result_text}\n\n"
        "Answer with exactly one line: 'A', 'B', or 'TIE', followed by a "
        "dash and a one-sentence reason."
    )


# ---------------------------------------------------------------------
# Run mode.
# ---------------------------------------------------------------------


def _resolve_repo_root(
    worktree_str: str | None, *, fallback_repo_root: Path | None = None
) -> tuple[Path | None, str | None]:
    """``(repo_root, None)`` on success, else ``(None, skip_reason)``.

    Tries the record's OWN worktree path first (the original child's
    worktree, if it's still on disk -- the repo is then derived from it
    via ``git rev-parse --git-common-dir``, never hardcoded). Real
    corpus records routinely fail this: per-child worktrees are cleaned
    up once their slice merges, well before a replay ever runs. In that
    case (or when the record carries no worktree path at all), falls
    back to ``fallback_repo_root`` -- a live checkout of the SAME repo,
    supplied by the caller (see ``execute_replays``'s own
    ``fallback_repo_root`` parameter) -- since a record only ever gets
    this far with a non-null ``base_sha`` in the first place, which the
    sibling corpus-producing slice only ever sets for THIS repo (see
    ``resolve_base_sha`` there); there is no other repo a fallback here
    could mean."""

    if worktree_str:
        worktree = Path(worktree_str)
        if worktree.is_dir():
            try:
                proc = subprocess.run(
                    ["git", "-C", str(worktree), "rev-parse", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            except OSError as exc:
                return None, f"missing repo: git lookup failed: {exc}"
            if proc.returncode != 0:
                return None, f"missing repo: not a git worktree: {worktree}"
            common_dir = Path(proc.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = (worktree / common_dir).resolve()
            repo_root = common_dir.parent if common_dir.name == ".git" else common_dir
            return repo_root.resolve(), None

    if fallback_repo_root is not None and fallback_repo_root.is_dir():
        return fallback_repo_root.resolve(), None

    if not worktree_str:
        return None, (
            "missing repo: record has no worktree path, and no fallback "
            "repo configured"
        )
    return None, f"missing repo: worktree path does not exist: {worktree_str}"


def _load_done_keys(out_path: Path) -> set[tuple[str, str]]:
    if not out_path.exists():
        return set()
    keys: set[tuple[str, str]] = set()
    for line in out_path.read_text().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            continue
        record_id = row.get("record_id")
        model = row.get("model")
        if record_id and model:
            keys.add((str(record_id), str(model)))
    return keys


def _replay_one(
    plan: ReplayPlan,
    *,
    runner: Runner,
    call_runner: Callable[..., RunnerResult],
    judge_runner: Runner | None,
    judge_model: str,
    protected_roots: Iterable[Path] | None,
    home: Path | None,
    fallback_repo_root: Path | None,
) -> dict[str, Any]:
    record = plan.record
    base_row: dict[str, Any] = {
        "record_id": record.record_id,
        "class": record.cls,
        "subagent_type": record.subagent_type,
        "source_model": record.model_used,
        "model": plan.target_model,
        "estimated_weighted_cost": plan.estimated_weighted_cost,
    }

    if plan.skip_reason is not None:
        return {**base_row, "status": "skipped", "skip_reason": plan.skip_reason}

    if not record.base_sha:
        return {**base_row, "status": "skipped", "skip_reason": "no base_sha"}

    repo_root, repo_error = _resolve_repo_root(
        record.worktree, fallback_repo_root=fallback_repo_root
    )
    if repo_error is not None:
        return {**base_row, "status": "skipped", "skip_reason": repo_error}
    assert repo_root is not None

    refusal = guard_target_path(repo_root, home=home, protected_roots=protected_roots)
    if refusal is not None:
        raise ReplayTargetRefused(refusal)
    if record.worktree:
        refusal = guard_target_path(
            Path(record.worktree), home=home, protected_roots=protected_roots
        )
        if refusal is not None:
            raise ReplayTargetRefused(refusal)

    scratch = Path(tempfile.mkdtemp(prefix="child-replay-"))
    tmp_dir = scratch / "repo"
    try:
        checkout_error = create_replay_checkout(repo_root, record.base_sha, tmp_dir)
        if checkout_error is not None:
            return {**base_row, "status": "skipped", "skip_reason": checkout_error}

        prompt = rewrite_prompt_worktree(
            record.prompt, original_worktree=record.worktree, tmp_worktree=tmp_dir
        )
        model_id = (
            MODEL_CATALOG[plan.target_model].model_id
            if plan.target_model in MODEL_CATALOG
            else plan.target_model
        )
        result = call_runner(runner, model_id=model_id, prompt=prompt, cwd=tmp_dir)

        row = dict(base_row)
        row.update(
            {
                "result": result.result_text,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cache_write_5m_tokens": result.cache_write_5m_tokens,
                "cache_write_1h_tokens": result.cache_write_1h_tokens,
                "cache_read_tokens": result.cache_read_tokens,
                "turns": result.turns,
                "weighted_cost": result.weighted_cost(),
            }
        )

        if record.cls in TEST_JUDGED_CLASSES:
            diff = capture_diff(tmp_dir)
            test_files = extract_focused_test_files(record.prompt)
            test_outcome = (
                run_focused_tests(
                    tmp_dir,
                    test_files,
                    env=build_replay_env(os.environ, scratch / "test-state"),
                )
                if test_files
                else "unknown"
            )
            row.update(
                {
                    "status": "ran",
                    "diff": diff,
                    "test_outcome": test_outcome,
                    "success": (test_outcome == "pass")
                    if test_outcome != "unknown"
                    else None,
                }
            )
        elif record.cls in PAIRWISE_JUDGED_CLASSES:
            judge_prompt = build_judge_prompt(record, result.result_text)
            row["judge_prompt"] = judge_prompt
            if judge_runner is not None:
                judge_key = normalize_model(judge_model) or judge_model
                judge_id = (
                    MODEL_CATALOG[judge_key].model_id
                    if judge_key in MODEL_CATALOG
                    else judge_model
                )
                judge_result = call_runner(
                    judge_runner, model_id=judge_id, prompt=judge_prompt, cwd=tmp_dir
                )
                verdict = judge_result.result_text.strip()
                row.update(
                    {
                        "status": "judged",
                        "judge_verdict": verdict,
                        "success": verdict.upper().startswith("B"),
                    }
                )
            else:
                row.update({"status": "needs_judge", "success": None})
        else:
            row.update({"status": "ran", "success": None})

        return row
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def execute_replays(
    plans: Sequence[ReplayPlan],
    *,
    runner: Runner,
    out_path: Path,
    max_replays: int | None = None,
    budget: float | None = None,
    judge_runner: Runner | None = None,
    judge_model: str = "opus",
    protected_roots: Iterable[Path] | None = None,
    home: Path | None = None,
    fallback_repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Run every not-yet-done ``(record, model)`` pair in ``plans``,
    appending one JSON row per pair to ``out_path`` (resumable: a pair
    already present there is skipped without a :class:`Runner` call).

    Caps are enforced twice: :func:`enforce_caps` refuses the whole
    batch upfront (zero calls made) when the STATIC plan already exceeds
    ``max_replays``/``budget``; a live per-call check inside this
    function's own closure additionally covers judge calls, which the
    static count does not include (see this module's docstring).
    """

    enforce_caps(plans, max_replays=max_replays, budget=budget)

    done = _load_done_keys(out_path)
    state = {"runs": 0, "spent": 0.0}

    def call_runner(
        which: Runner, *, model_id: str, prompt: str, cwd: Path
    ) -> RunnerResult:
        if max_replays is not None and state["runs"] >= max_replays:
            raise ReplayCapExceeded(
                f"--max-replays {max_replays} reached mid-run; refusing further calls"
            )
        if budget is not None and state["spent"] >= budget:
            raise ReplayBudgetExceeded(
                f"--budget {budget:,.2f} exhausted mid-run; refusing further calls"
            )
        result = which.run(model=model_id, prompt=prompt, cwd=cwd)
        state["runs"] += 1
        state["spent"] += result.weighted_cost()
        return result

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    with out_path.open("a", encoding="utf-8") as fh:
        for plan in plans:
            if plan.key in done:
                continue
            row = _replay_one(
                plan,
                runner=runner,
                call_runner=call_runner,
                judge_runner=judge_runner,
                judge_model=judge_model,
                protected_roots=protected_roots,
                home=home,
                fallback_repo_root=fallback_repo_root,
            )
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            rows.append(row)
    return rows


# ---------------------------------------------------------------------
# Report mode.
# ---------------------------------------------------------------------

#: Below this many judged replays for a (class, model) pair, the
#: corpus's own 15-20-brief-per-class size is too small to support a
#: "cheaper model proven" claim -- the report still shows the raw
#: numbers, but marks the column "n too small" instead of yes/no.
MIN_JUDGED_N = 15

#: A model's success rate within this many percentage points of Opus's
#: (same class, same corpus) counts as "no proven quality loss" --
#: documented here so a report reader can see the bar without
#: re-deriving it against a noise floor for a 15-20-brief sample.
SUCCESS_TOLERANCE = 0.05


@dataclass(frozen=True, slots=True)
class Aggregate:
    cls: str
    model: str
    n_total: int
    n_judged: int
    success_rate: float | None
    median_weighted_cost: float | None
    median_input_tokens: float | None
    median_output_tokens: float | None
    median_turns: float | None


def _median(values: Sequence[Any]) -> float | None:
    data = [float(v) for v in values if v is not None]
    return median(data) if data else None


def aggregate_results(rows: Iterable[Mapping[str, Any]]) -> list[Aggregate]:
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("status") == "skipped":
            continue
        cls = row.get("class")
        model = row.get("model")
        if not cls or not model:
            continue
        groups[(str(cls), str(model))].append(row)

    aggregates: list[Aggregate] = []
    for (cls, model), group_rows in groups.items():
        judged = [r for r in group_rows if r.get("success") is not None]
        success_rate = (
            (sum(1 for r in judged if r["success"]) / len(judged)) if judged else None
        )
        aggregates.append(
            Aggregate(
                cls=cls,
                model=model,
                n_total=len(group_rows),
                n_judged=len(judged),
                success_rate=success_rate,
                median_weighted_cost=_median(
                    [r.get("weighted_cost") for r in group_rows]
                ),
                median_input_tokens=_median(
                    [r.get("input_tokens") for r in group_rows]
                ),
                median_output_tokens=_median(
                    [r.get("output_tokens") for r in group_rows]
                ),
                median_turns=_median([r.get("turns") for r in group_rows]),
            )
        )
    return aggregates


def render_report(aggregates: Sequence[Aggregate]) -> str:
    lines = [
        "# Child-task model comparison replay report",
        "",
        f'"cheaper model proven" requires success within {SUCCESS_TOLERANCE:.0%} '
        f"of Opus's (same class) at n >= {MIN_JUDGED_N} judged replays; below "
        'that n it reads "n too small" rather than yes/no.',
        "",
        "| class | model | success rate | n (judged/total) | median weighted cost | "
        "cost ratio vs opus | median input tok | median output tok | median turns | "
        "cheaper model proven |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]

    by_class: dict[str, dict[str, Aggregate]] = defaultdict(dict)
    for agg in aggregates:
        by_class[agg.cls][agg.model] = agg

    for cls in sorted(by_class):
        class_aggs = by_class[cls]
        opus = class_aggs.get("opus")
        for model in sorted(class_aggs):
            agg = class_aggs[model]
            success_text = (
                f"{agg.success_rate:.0%}" if agg.success_rate is not None else "—"
            )
            cost_text = (
                f"{agg.median_weighted_cost:,.0f}"
                if agg.median_weighted_cost is not None
                else "—"
            )
            if (
                opus is not None
                and opus.median_weighted_cost
                and agg.median_weighted_cost is not None
            ):
                ratio_text = (
                    f"{(agg.median_weighted_cost / opus.median_weighted_cost):.2f}x"
                )
            else:
                ratio_text = "—"
            in_text = (
                f"{agg.median_input_tokens:,.0f}"
                if agg.median_input_tokens is not None
                else "—"
            )
            out_text = (
                f"{agg.median_output_tokens:,.0f}"
                if agg.median_output_tokens is not None
                else "—"
            )
            turns_text = (
                f"{agg.median_turns:,.1f}" if agg.median_turns is not None else "—"
            )

            proven = "—"
            if model != "opus" and opus is not None and opus.success_rate is not None:
                if agg.n_judged >= MIN_JUDGED_N and agg.success_rate is not None:
                    proven = (
                        "yes"
                        if agg.success_rate >= opus.success_rate - SUCCESS_TOLERANCE
                        else "no"
                    )
                else:
                    proven = "n too small"

            lines.append(
                f"| {cls} | {model} | {success_text} | {agg.n_judged}/{agg.n_total} | "
                f"{cost_text} | {ratio_text} | {in_text} | {out_text} | {turns_text} | "
                f"{proven} |"
            )
    lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="child-replay",
        add_help=add_help,
        description=(
            "Offline replay harness for child-task model comparison "
            "(INFRA-557 slice 2). Default mode plans replays and prints a "
            "cost estimate without running anything; --execute actually "
            "runs them (spends real tokens -- operator-gated); --report "
            "aggregates a results JSONL into a class x model markdown table."
        ),
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help="corpus JSONL (required unless --report)",
    )
    parser.add_argument(
        "--models",
        type=str,
        default="haiku,sonnet,opus",
        help="comma-separated target models",
    )
    parser.add_argument(
        "--class",
        dest="classes",
        type=str,
        default=None,
        help="optional comma-separated class filter",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="actually run replays (spends real tokens; operator-gated)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=(
            "results JSONL path (required with --execute; also the default "
            "--results source for --report)"
        ),
    )
    parser.add_argument(
        "--fallback-repo-root",
        type=Path,
        default=None,
        dest="fallback_repo_root",
        help=(
            "repo to clone a replay checkout from when a record's own "
            "worktree directory no longer exists on disk (--execute mode "
            "only); required for replaying corpus records whose original "
            "worktree has been cleaned up"
        ),
    )
    parser.add_argument("--max-replays", type=int, default=None, dest="max_replays")
    parser.add_argument("--budget", type=float, default=None)
    parser.add_argument("--run-judge", action="store_true", dest="run_judge")
    parser.add_argument("--judge-model", type=str, default="opus", dest="judge_model")
    parser.add_argument(
        "--report",
        action="store_true",
        help="aggregate an existing results JSONL instead of planning/running",
    )
    parser.add_argument(
        "--results",
        type=Path,
        default=None,
        help="results JSONL to aggregate (--report mode; defaults to --out)",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=None,
        dest="report_out",
        help="markdown report output path (--report mode; default: stdout)",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    if args.report:
        results_path = args.results or args.out
        if results_path is None:
            print("error: --report needs --results (or --out)")
            return 2
        rows = [
            json.loads(line)
            for line in results_path.read_text().splitlines()
            if line.strip()
        ]
        markdown = render_report(aggregate_results(rows))
        if args.report_out is not None:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(markdown)
        print(markdown, end="")
        return 0

    if args.corpus is None:
        print("error: --corpus is required")
        return 2

    records = load_corpus(args.corpus)
    if args.classes:
        wanted = {c.strip() for c in args.classes.split(",") if c.strip()}
        records = [r for r in records if r.cls in wanted]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    plans = plan_replays(records, models)

    if not args.execute:
        print(render_plan(plans), end="")
        return 0

    if args.out is None:
        print("error: --execute needs --out")
        return 2

    try:
        execute_replays(
            plans,
            runner=ClaudeCliRunner(),
            out_path=args.out,
            max_replays=args.max_replays,
            budget=args.budget,
            judge_runner=ClaudeCliRunner() if args.run_judge else None,
            judge_model=args.judge_model,
            fallback_repo_root=args.fallback_repo_root,
        )
    except (ReplayCapExceeded, ReplayBudgetExceeded, ReplayTargetRefused) as exc:
        print(f"refused: {exc}")
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
