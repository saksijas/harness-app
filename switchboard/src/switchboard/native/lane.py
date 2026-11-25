"""The native lane (spec 2026-11-25-091 §5, §6): what a native task's run spec
is, and the brief its session starts from. Built the way the crew lane is
(core/crew_loops.py, `RunSpec.crew_lane`): one flag on the spec that the
Claude runtime and the tool policy read."""

import dataclasses

from switchboard.config import NativeSettings
from switchboard.runtimes.base import RunSpec

# Spec §6, word for word: appended to Claude Code's own system prompt.
NATIVE_LANE_INSTRUCTIONS = (
    "You are the operator's own session for this task, run unattended by "
    "Switchboard. This checkout's agent setup and your user setup are your "
    "instructions; follow them as you would in the operator's terminal.\n"
    "\n"
    "1. **Understand.** Read the brief, the Linear issue and everything they "
    "link. Explore.\n"
    "2. **Design.** Use superpowers brainstorming, then writing-plans. The jam "
    "that produced the brief was the conversation with the operator: do not "
    "wait for the approvals those skills ask of a human partner. Where a "
    "choice has a repo convention or a safe default, make it and record it "
    "under Decisions in the spec.\n"
    "3. **Publish the plan.** Commit the spec and the plan on a docs-only "
    "branch, open a PR with the repo's PR template, and request the reviewers "
    "the brief names. Then park.\n"
    "4. **On a review:** address it, push, reply on the PR, and park again.\n"
    '5. **On "plan approved":** start a new branch from the base branch and '
    "build the plan (executing-plans or subagent-driven-development, TDD, the "
    "repo's gates). Open the implementation PR or PRs, then park.\n"
    "6. **Ask the operator** (AskUserQuestion, with your recommendation first) "
    "only for a decision that is his: a change to what the brief asks for, "
    "security or data-loss risk, an irreversible step, money, UI and wording "
    "taste.\n"
    "7. **Park** (`park` tool) whenever you have nothing to do until a review, "
    "CI or a merge. Say what you are waiting on. Never end a turn without "
    "parking or asking.\n"
    "8. Never merge a PR, never force push, never push to the default branch."
)

DIRECT_LINE = "Mode: direct. Skip the plan PR and build."


def brief(
    goal: str,
    *,
    issue: tuple[str, str] | None,
    reviewers: tuple[str, ...],
    direct: bool,
) -> str:
    """The goal, then, each on its own line and only when it applies, the
    Linear issue (identifier and URL; an empty URL is left out), the
    reviewers and direct mode."""
    lines: list[str] = []
    if issue is not None:
        lines.append("Linear: " + " ".join(p for p in issue if p))
    if reviewers:
        lines.append("Reviewers: " + ", ".join(reviewers))
    if direct:
        lines.append(DIRECT_LINE)
    return f"{goal}\n\n" + "\n".join(lines) if lines else goal


def shape(spec: RunSpec, settings: NativeSettings) -> RunSpec:
    """`spec` in the native lane: full access with skip-permissions,
    AskUserQuestion kept, the operator's own gh (never the daemon's), the
    task protocol as the only appended text, no persona tools, skills or
    plugins; `native.model` and `native.effort` when set."""
    return dataclasses.replace(
        spec,
        native_lane=True,
        full_access=True,
        skip_permissions=True,
        no_ask=False,
        gh=None,
        gh_fallback=False,
        instructions=NATIVE_LANE_INSTRUCTIONS,
        tools=(),
        skills=(),
        plugins=(),
        model=settings.model or spec.model,
        effort=settings.effort or spec.effort,
    )
