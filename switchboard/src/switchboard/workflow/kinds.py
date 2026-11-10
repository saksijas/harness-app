"""Workflow kinds (M4b Task 2, spec §1.4): stack reviews and composed tasks.

A kind decides its own recipe and runs its own agent steps, gates and finish;
everything else is the engine's: run start and completion (agent starts go
through `DeliveryEngine._start_agent_step`, so its refusal handling holds),
reservations, capacity, output follow-ups, failure questions, the generic
answer applier, the close of a workflow whose task closed (`TaskClosed`,
decided by the engine before the kind) and recovery of runs.

031 Task 14: Deliver (M4's own recipe, which had no kind object) was
replaced by composed tasks: `kind_for(engine, "deliver")` raises
KindNotBuilt, so a `deliver` workflow from before the upgrade loads as
history and never advances. Pair, dormant since shared blocks, is retired
(B-R21). Kinds are resolved lazily (the engine's `_resolve`), so a daemon
built before a kind's module exists waits with a reason instead of
crashing.

The tables below are static on purpose: the engine reads them where it has
no kind object (the pure `failure_body`, capacity reasons), and they hold
even while the kind's module is not built.
"""

import logging
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from switchboard.core.service import Core
    from switchboard.workflow.records import Step, WorkflowView

log = logging.getLogger(__name__)

# Workflow kind -> `module:Class`, built once per engine as `Class(engine)`.
KINDS: dict[str, str] = {
    "review_stack": "switchboard.workflow.stack.kind:StackKind",
}
# The step kinds each kind owns (a step kind belongs to one workflow kind).
KIND_STEPS: dict[str, tuple[str, ...]] = {
    "review_stack": ("stack_gate", "review_pr", "review_combined"),
}
# The failure-question actions each kind can apply (M4's generic applier);
# anything else (`manual`: a stack review has nothing to take over) is
# dropped by `failure_body`, and an empty intersection offers `cancel`.
FAILURE_ACTIONS: dict[str, tuple[str, ...]] = {
    "review_stack": ("retry_step", "cancel"),
}
# M4R Task 12: a cap question's Extend on a kind's step is a retry of it
# (the engine's plan entry) after the extension.
FAILURE_ACTIONS["review_stack"] += ("extend_budget",)
# end M4R Task 12
# 031 Task 1: a composed task (design B). Its kind never starts a step: the
# orchestrator drives it through Core-checked tools. `compose/kind.py` arrives
# in Task 3; until then a composed workflow waits with KindNotBuilt.
KINDS["composed"] = "switchboard.compose.kind:ComposeKind"
KIND_STEPS["composed"] = ()
FAILURE_ACTIONS["composed"] = ("cancel", "extend_budget")
# end 031 Task 1
# 050 Task 4 (spec §6, plan Q5): a composed task's Retry respawns its failed
# agent (core/recovery.retry -> compose/agents.respawn). Its agents' failures
# raise no workflow question (031 B-R11), so this is the declaration.
FAILURE_ACTIONS["composed"] += ("retry_step",)
# end 050 Task 4
# The `workflows.personas` slot of each agent step kind of a kind (M4's own
# kinds are `engine.PERSONA_SLOT`).
PERSONA_SLOTS: dict[str, str] = {"review_pr": "pr", "review_combined": "stack"}
# How the operator reads a step kind in waiting reasons.
STEP_LABELS: dict[str, str] = {
    "stack_gate": "Agent-config gate",
    "review_pr": "PR review",
    "review_combined": "Whole-stack review",  # M4b final fix 14
}
# 031 Task 14: B replaced Deliver (and Pair, dormant, is retired, B-R21)
DELIVER_REPLACED = "Deliver was replaced by composed tasks (031)"
# end 031 Task 14


class KindNotBuilt(RuntimeError):
    """The workflow's kind is unknown or its module is not in this daemon."""


class WorkflowKind(Protocol):
    """What a kind gives the engine (Task 10's `StackKind`)."""

    name: str
    # An M4 `AgentSteps` subclass (or anything with these two coroutines):
    # `start(view, step)` (called inside `_start_agent_step`, so its
    # WorkspaceBusy / RuntimeUnavailable / ... become M4's busy wait and
    # failure questions) and `read(view, step)`.
    steps: Any

    def decide(self, view: "WorkflowView") -> Any:
        """Pure: one of the engine's actions. The engine has already
        answered a terminal workflow (`Wait(status)`) and a closed task
        (`TaskClosed`). `StepRunEnded`, `RaiseFailure` and `Wait` are
        handled by M4; `RunCoreStep` fails the step (no kind has one)."""
        ...

    async def raise_gate(self, view: "WorkflowView", step: "Step") -> None: ...
    async def finish(self, view: "WorkflowView", status: str) -> None: ...
    async def recover(self) -> None:
        """Startup (spawned, never awaited by `recover()`): finish what the
        last run of the daemon left half done."""
        ...


def kind_for(engine: Any, wf_kind: str) -> WorkflowKind:
    """The kind object of a workflow kind, built once per engine and cached
    in `engine._kinds`. KindNotBuilt for an unknown kind, one whose module is
    not in this daemon, and `deliver` (031 Task 14: its rows are history)."""
    if wf_kind == "deliver":
        raise KindNotBuilt(DELIVER_REPLACED)  # 031 Task 14
    cache: dict[str, Any] = engine._kinds
    if wf_kind in cache:
        return cache[wf_kind]
    target = KINDS.get(wf_kind)
    if target is None:
        raise KindNotBuilt(f"unknown workflow kind {wf_kind!r}")
    from switchboard.workflow.engine import _resolve  # the engine imports us

    try:
        cls = _resolve(target)
        kind = None if cls is None else cls(engine)
    except Exception as exc:  # a broken module: the workflow waits, logged
        log.exception("workflow kind %s could not be loaded", wf_kind)
        raise KindNotBuilt(
            f"workflow kind {wf_kind!r} could not be loaded ({exc!r:.200})"
        ) from exc
    if kind is None:
        raise KindNotBuilt(f"workflow kind {wf_kind!r} is not built in this daemon")
    cache[wf_kind] = kind
    return kind


def kind_of_step(step_kind: str) -> str | None:
    """The workflow kind that owns `step_kind` (None: one of M4's)."""
    for name, steps in KIND_STEPS.items():
        if step_kind in steps:
            return name
    return None


def filter_failure(
    step_kind: str, actions: list[str], plan: dict[str, dict] | None
) -> tuple[list[str], dict[str, dict] | None]:
    """A failure question's actions and plan for a step of `step_kind`:
    unchanged for M4's steps; for a kind's, only the actions the kind can
    apply (at least `cancel`) and only their plan entries."""
    owner = kind_of_step(step_kind)
    if owner is None:
        return actions, plan
    allowed = FAILURE_ACTIONS.get(owner, ("cancel",))
    kept = [a for a in actions if a in allowed] or ["cancel"]
    if plan is not None:
        plan = {a: p for a, p in plan.items() if a in kept}
    return kept, plan


def kinds_in_use(core: "Core") -> list[str]:
    """The registered kinds that have at least one workflow row."""
    names = list(KINDS)
    if not names:
        return []
    rows = core.conn.execute(
        "SELECT DISTINCT kind FROM workflows"
        f" WHERE kind IN ({','.join('?' * len(names))})",
        names,
    ).fetchall()
    found = {row[0] for row in rows}
    return [n for n in names if n in found]


async def recover_kinds(engine: Any, names: list[str] | None = None) -> None:
    """Startup: each built kind (of `names`, default every kind in use)
    finishes what its last run left half done. A kind that is not built
    or whose recovery raises is logged; the others still run."""
    for name in names if names is not None else kinds_in_use(engine.core):
        try:
            kind = kind_for(engine, name)
        except KindNotBuilt as exc:
            log.warning("%s; its workflows wait", exc)
            continue
        try:
            await kind.recover()
        except Exception:
            log.exception("recovery of workflow kind %s failed", name)
