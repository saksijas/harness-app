"""The New task form's "existing PR" path, callable (090 Task 2).

Opens a task on an existing PR: the PR is checked against GitHub first (nothing
is written on a refusal), the plan is waived, and the goal reads the PR. The
form and the Run on a changes-requested PR action both call it."""

from __future__ import annotations

from typing import Any

from switchboard.compose import admit
from switchboard.workflow import intake


# 090 Task 2
async def open_pr_task(
    engine: Any,
    core: Any,
    *,
    repo: str,
    pr: str,
    title: str,
    text: str,
    start: bool = True,
) -> str:
    """The new task's id. Raises `intake.AdmissionRefused` on a refusal."""
    from switchboard.workflow import targets

    ref = pr.strip().removeprefix("#")
    form = ("dashboard", "operator")
    parsed = targets.parse({"pr": ref}, engine.config, repo)
    if (why := admit.precheck(core, engine.config, repo=repo, goal=text,
                              plan="skip", form=form)) is not None:  # fmt: skip
        raise admit.refused(why)
    target = await targets.resolve(engine, repo, parsed)
    if (why := admit.precheck(core, engine.config, repo=repo, goal=text,
                              target=target, plan="skip",
                              form=form)) is not None:  # fmt: skip
        raise admit.refused(why)
    brief = intake.FormSource().capture(
        title=title, repo=repo, body=text, now=core.clock(),
    )  # fmt: skip
    slug = engine.config.repo(repo).github
    url = f"https://github.com/{slug}/pull/{target.pr_number}"
    admitted = await admit.admit_brief(
        engine, brief, started_by="operator", origin="dashboard",
        via="api", start=start, target=target, plan="skip", form_waiver=True,
        goal=admit.pr_goal(brief, target, url),
        wake_line=f"Continue PR #{target.pr_number}: read the PR,"
                  " then compose it from the goal.",
    )  # fmt: skip
    return admitted.task.id


# end 090 Task 2
