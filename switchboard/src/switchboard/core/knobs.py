"""054 Task 2: the knob registry (spec 2026-11-03-054 §2).

Switchboard's tunable defaults, each a config key with its bounds (or
choices) and an optional signal, registered with crew as
`switchboard.<key>`. crew's learner moves one knob at a time within its
bounds for 24 hours and reverts it when its objective gets worse.

- **Never a knob:** `denied` (security, Rule-of-Two, credentials, crew
  itself, budgets). `define` refuses them (`KnobDenied`), at import for the
  table below and for anything defined later.
- **One read function:** `value(core, settings, key)`. crew off, a pinned
  knob, or crew's value of the wrong type or out of bounds: the config
  value; otherwise crew's last value (kv `knobs.crew.<key>`, written by
  `sync`). One kv read, never a crew call. `section` gives a config section
  with its knobs' values, for callers that take a section.
- **Pins** (054 v1.2: crew's real pin, crew 0.1.2): the operator's pin is
  kv `knobs.pinned.<key>`; `sync` tells crew (`crew knob pin|unpin`), so
  crew's learner never tries the knob and a trial running on it ends. A
  pinned knob reads as its config value. It is registered with its real
  bounds (no longer collapsed).
- **`sync`** (the `knobs_sync` job): register every knob, then one `crew
  knob list` reads every value, pin and trial back; a pin crew does not
  have yet (or still has) is sent. crew down: nothing is written (the last
  values stay).
- **Trial state** (crew v1.2): the cache keeps crew's latest trial of each
  knob (outcome running/kept/reverted/ended, old and new value, until,
  the numbers it was judged on), shown on the Knobs card.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from switchboard.core.service import Core

log = logging.getLogger(__name__)

CLIENT = "switchboard"
CACHE = "knobs.crew."
PIN = "knobs.pinned."

DENIED_PREFIXES = (
    "egress", "sandbox", "hooks", "connectors", "grants", "permissions",
    "security", "rule_of_two", "repo_guard", "mcp", "crew", "budget",
    "worker_user", "codex_worker_user", "tailscale_login", "gh_config_dir",
    "linear_config_dir", "tool_gateway",
)  # fmt: skip
DENIED_WORDS = ("token", "secret", "allow", "deny", "auth", "trust", "password", "key")


class KnobDenied(ValueError):
    """A security, Rule-of-Two or credential setting offered as a knob."""


@dataclass(frozen=True)
class Knob:
    key: str  # the config key under Settings, dotted
    label: str
    min: int | None = None
    max: int | None = None
    choices: tuple[str, ...] | None = None
    signal: str | None = None
    threshold: float | None = None
    direction: str | None = None  # "up" | "down"

    @property
    def crew_name(self) -> str:
        return f"{CLIENT}.{self.key}"

    def valid(self, v: Any) -> bool:
        if self.choices is not None:
            return isinstance(v, str) and v in self.choices
        if isinstance(v, bool) or not isinstance(v, int):
            return False
        lo, hi = self.min, self.max
        return lo is not None and hi is not None and lo <= v <= hi


def denied(key: str) -> str | None:
    """Why `key` can never be a knob, or None."""
    low = key.lower()
    first = low.split(".", 1)[0]
    if first in DENIED_PREFIXES:
        return f"{first} settings are never knobs (security, credentials or crew)"
    for word in DENIED_WORDS:
        if word in low:
            return f"a setting naming {word!r} is never a knob"
    return None


def _getter(key: str):
    if key == "stall_minutes":  # heartbeat.silent_minutes, else stall_minutes
        return lambda s: s.silent_minutes()

    def get(s: Any) -> Any:
        obj = s
        for part in key.split("."):
            obj = getattr(obj, part)
        return obj

    return get


def _exists(key: str) -> bool:
    from switchboard.config import Settings

    model: Any = Settings
    for part in key.split("."):
        fields = getattr(model, "model_fields", None)
        if fields is None or part not in fields:
            return False
        model = fields[part].annotation
    return True


def define(
    key: str,
    label: str,
    *,
    min: int | None = None,
    max: int | None = None,
    choices: tuple[str, ...] | None = None,
    signal: str | None = None,
    threshold: float | None = None,
    direction: str | None = None,
) -> Knob:
    why = denied(key)
    if why is not None:
        raise KnobDenied(f"{key}: {why}")
    if not _exists(key):
        raise ValueError(f"{key}: no such setting")
    if choices is None and (min is None or max is None or min > max):
        raise ValueError(f"{key}: a knob needs min <= max or choices")
    return Knob(key, label, min, max, choices, signal, threshold, direction)


KNOBS: dict[str, Knob] = {
    k.key: k
    for k in (
        define("agents.ask_per_day", "Ask: asks per day", min=10, max=100),
        define("tasks.retry_limit", "Retries per task", min=1, max=5,
               signal="switchboard.stops.error_failed", threshold=3, direction="down"),
        define("compose.context_handoff_percent", "Context hand-off (%)", min=50,
               max=80, signal="switchboard.stops.rotate_context", threshold=3,
               direction="up"),
        define("stall_minutes", "Stall after (minutes)", min=10, max=40,
               signal="switchboard.stops.stale", threshold=3, direction="up"),
        define("max_concurrent_runs", "Runs at once", min=1, max=4,
               signal="switchboard.conflicts", threshold=2, direction="down"),
        define("pr_watch.judge_model", "Review model (PR judge)",
               choices=("claude-haiku-5-5", "claude-sonnet-5-5"),
               signal="switchboard.fix_rounds", threshold=2, direction="up"),
        define("helpers.max_per_task", "Helpers per task", min=1, max=6),
        define("helpers.max_open_per_task", "Open helpers per task", min=1, max=3),
        define("review.github_rounds", "Review rounds on GitHub", min=1,
               max=5),  # 055 Task 1
        define("code_graph.rebuild_debounce_s", "Code graph rebuild debounce (s)",
               min=10, max=300),  # 042 Task 1
        define("compose.max_parallel_builders", "Plan builders at once", min=1,
               max=4),  # 013
    )
}  # fmt: skip


def config_value(settings: Any, key: str) -> Any:
    return _getter(key)(settings)


def pinned(core: Core, key: str) -> bool:
    return core.get_kv(PIN + key) == "1"


def set_pin(core: Core, key: str, on: bool) -> None:
    if key not in KNOBS:
        raise KeyError(key)
    core.set_kv(PIN + key, "1" if on else None)
    core.record_event("knob", key, "knob.pinned" if on else "knob.unpinned")


def _cached(core: Core, key: str) -> dict[str, Any] | None:
    raw = core.get_kv(CACHE + key)
    if raw is None:
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    return d if isinstance(d, dict) and "value" in d else None


def _crew_on(settings: Any) -> bool:
    return bool(getattr(getattr(settings, "crew", None), "enabled", False))


def value(core: Core, settings: Any, key: str) -> Any:
    """The knob's value now: crew's last value when crew is on, the knob is
    not pinned, its config value is in bounds (else crew refuses to register
    it) and crew's value is of the config's type and in bounds; else the
    config value. `settings` is the root `Settings`."""
    base = config_value(settings, key)
    k = KNOBS.get(key)
    if k is None or not _crew_on(settings) or pinned(core, key):
        return base
    if not k.valid(base):  # crew refuses to register it, so never tunes it
        return base
    got = _cached(core, key)
    if got is None:
        return base
    v = got["value"]
    if type(v) is not type(base) or not k.valid(v):
        return base
    return v


def section(core: Core, settings: Any, name: str) -> Any:
    """A copy of the config section `name` (`helpers`, `pr_watch`, ...) with
    each of its knobs at `value`."""
    sec = getattr(settings, name)
    update = {
        key.split(".", 1)[1]: value(core, settings, key)
        for key in KNOBS
        if key.startswith(name + ".")
    }
    return sec.model_copy(update=update)


def _register_args(k: Knob) -> dict[str, Any]:
    args: dict[str, Any] = (
        {"choices": list(k.choices)} if k.choices else {"min": k.min, "max": k.max}
    )
    if k.signal:
        args |= {"signal": k.signal, "threshold": k.threshold, "direction": k.direction}
    return args


async def sync(core: Core, settings: Any, keys: list[str] | None = None) -> list[str]:
    """Register each knob (all, or `keys`) with crew, then read it back into
    the cache. Returns the problems (empty: all synced). crew down stops the
    sync and writes nothing more; a knob crew refuses is skipped."""
    from switchboard.core.crew import Crew, CrewRefusal, CrewUnavailable

    crew = Crew(settings.crew)
    problems: list[str] = []
    registered: list[str] = []
    try:
        for key in keys or list(KNOBS):
            k = KNOBS[key]
            try:
                await crew.knob_register(
                    k.crew_name, config_value(settings, key), **_register_args(k)
                )
            except CrewRefusal as exc:
                problems.append(f"{key}: crew refused it ({exc.code}: {exc})")
                log.warning("knob %s not synced: %s", key, exc)
                continue
            registered.append(key)
        got = await crew.knob_list()
        for key in registered:
            k = KNOBS[key]
            row = got.get(k.crew_name)
            if row is None:
                problems.append(f"{key}: crew did not list it")
                continue
            want = pinned(core, key)
            if row["pinned"] != want:
                try:
                    if want:
                        await crew.knob_pin(k.crew_name, "pinned in Switchboard")
                    else:
                        await crew.knob_unpin(k.crew_name)
                except CrewRefusal as exc:
                    problems.append(f"{key}: crew refused the pin ({exc.code}: {exc})")
                    continue
                row = await crew.knob_get(k.crew_name)  # a pin may end a trial
            core.set_kv(CACHE + key, json.dumps({
                "value": row["value"], "at": core.now(), "pinned": row["pinned"],
                "trial": row["trial"],
            }))  # fmt: skip
    except CrewUnavailable as exc:
        problems.append(f"crew unavailable: {exc}")
        log.warning("knob sync stopped: crew unavailable: %s", exc)
    return problems


@dataclass(frozen=True)
class KnobRow:
    key: str
    label: str
    default: Any
    crew_value: Any
    crew_at: str | None
    effective: Any
    min: int | None
    max: int | None
    choices: list[str] | None
    pinned: bool
    # crew off | default outside bounds | pinned | not synced | on trial |
    # at default | moved by crew
    state: str
    # crew's latest trial of this knob (crew v1.2), None before the first:
    # {outcome, old_value, new_value, signal, started_at, trial_until,
    # ended_at, numbers: {day, trial, baseline} | None, reason}
    trial: dict[str, Any] | None = None


def rows(core: Core, settings: Any) -> list[KnobRow]:
    out = []
    on = _crew_on(settings)
    for key, k in KNOBS.items():
        base = config_value(settings, key)
        got = _cached(core, key)
        pin = pinned(core, key)
        if not on:
            state = "crew off"
        elif not k.valid(base):  # crew refuses to register it: never tuned
            state = "default outside bounds"
        elif pin:
            state = "pinned"
        elif got is None:
            state = "not synced"
        elif (got.get("trial") or {}).get("outcome") == "running":
            state = "on trial"
        elif got["value"] == base:
            state = "at default"
        else:
            state = "moved by crew"
        out.append(
            KnobRow(
                key=key,
                label=k.label,
                default=base,
                crew_value=got["value"] if got else None,
                crew_at=got.get("at") if got else None,
                effective=value(core, settings, key),
                min=k.min,
                max=k.max,
                choices=list(k.choices) if k.choices else None,
                pinned=pin,
                state=state,
                trial=got.get("trial") if got and on else None,
            )
        )
    return out
