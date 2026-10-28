"""Graph specifications (M5 spec §2.5). A spec is data: the phase nodes and the
edges the recipe declares. Routing is Core's (build.route); the declared edges
are an alarm (§2.6). Shipped specs are never edited: a recipe change is a new
version in GRAPHS, and CURRENT names what new admissions get.

No LangGraph import here: ``executors.current_graph`` reads ``CURRENT`` in a
daemon where LangGraph may be absent."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

START, END = "__start__", "__end__"
SPECIAL = ("await_outcome", "failure", "finish", "close")  # close: X4


@dataclass(frozen=True)
class GraphSpec:
    kind: str
    version: int
    phase_nodes: tuple[str, ...]
    edges: Mapping[str, frozenset[str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.kind}/{self.version}"

    @property
    def nodes(self) -> tuple[str, ...]:
        return (*self.phase_nodes, *SPECIAL)

    def allowed(self, src: str, dst: str) -> bool:
        """Whether `src -> dst` is declared: START and await_outcome reach any
        node (an answer can open any step); every node reaches itself, the
        special nodes and END; a phase node reaches its recipe edges."""
        if src in (START, "await_outcome") or dst in (src, END, *SPECIAL):
            return True
        return dst in self.edges.get(src, frozenset())


def edges_from_recipe(
    recipe: Mapping[tuple[str, str], str | None],
) -> dict[str, frozenset[str]]:
    """The declared edges of an M4-style recipe `{(kind, outcome): next}`."""
    out: dict[str, set[str]] = {}
    for (kind, _outcome), nxt in recipe.items():
        out.setdefault(kind, set())
        if nxt is not None:
            out[kind].add(nxt)
    return {k: frozenset(v) for k, v in out.items()}


# deliver/1 = M4's RECIPE (workflow/engine.py:221), copied here as data so that a
# later edit of RECIPE cannot silently change a shipped graph.
DELIVER_V1 = GraphSpec(
    kind="deliver",
    version=1,
    phase_nodes=(
        "plan",
        "plan_gate",
        "build",
        "freeze",
        "validate",
        "review",
        "publish",
    ),
    edges={
        "plan": frozenset({"plan_gate"}),
        "plan_gate": frozenset({"build", "plan"}),
        "build": frozenset({"freeze"}),
        "freeze": frozenset({"validate", "build"}),
        "validate": frozenset({"review", "build"}),
        "review": frozenset({"publish", "build"}),
        "publish": frozenset(),
    },
)

# review_stack/1 = M4b's StackKind recipe (workflow/stack/verdicts.py next_step):
# the gate, then each PR in turn, then the whole stack when it has 2+ PRs.
STACK_V1 = GraphSpec(
    kind="review_stack",
    version=1,
    phase_nodes=("stack_gate", "review_pr", "review_combined"),
    edges={
        "stack_gate": frozenset({"review_pr"}),
        "review_pr": frozenset({"review_pr", "review_combined"}),
        "review_combined": frozenset(),
    },
)

GRAPHS: dict[str, GraphSpec] = {s.name: s for s in (DELIVER_V1, STACK_V1)}
# 031 Task 14: B replaced Deliver, so no new admission gets deliver/1; it
# stays in GRAPHS (a shipped spec is never edited) for pinned history, and
# RETIRED names it for a retired kind's display (graph/observe.graph_out).
CURRENT: dict[str, str] = {"review_stack": STACK_V1.name}
RETIRED: dict[str, str] = {"deliver": DELIVER_V1.name}
# end 031 Task 14
