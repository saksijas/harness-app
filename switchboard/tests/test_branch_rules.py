"""Reading a branch's rulesets: `gh api repos/<slug>/rules/branches/<b>`.

A private repo on GitHub's free plan cannot have rulesets, and GitHub answers
that read with HTTP 403 and a plan message. That answer means "no rulesets";
every other failure still means "cannot tell" (fail closed).

Ways it could fail, written down before the code:
1. the plan 403 is read as a failure, so every push to a free private repo
   is refused (the bug);
2. any other 403 (a token without access, an org policy) is read as "no
   rulesets", even one that carries the same documentation URL;
3. a 404, a 500, a timeout or a non-JSON body is read as "no rulesets";
4. with no rulesets readable, the classic branch protection read is skipped
   and a protected branch is pushed;
5. stderr (it can carry token fragments) reaches the refusal message;
6. a branch name with `/` reaches the wrong endpoint.
"""

import json
from pathlib import Path

import pytest

from switchboard.core.github import CmdResult, GitHubAuth, rules_plan_unavailable
from switchboard.orchestrator.push_branch import protection_problem
from switchboard.workflow import github_pr as g

SLUG = "octo/app"
DOCS = "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch"

# Recorded `gh api repos/<slug>/rules/branches/<b>` answers (exit, stdout,
# stderr). PLAN_403 is GitHub's real answer for a free-plan private repo.
OK_200 = CmdResult(0, json.dumps([{"type": "pull_request", "ruleset_id": 1}]), "")
EMPTY_200 = CmdResult(0, "[]", "")
NOT_FOUND_404 = CmdResult(
    1,
    '{"message":"Not Found","documentation_url":"' + DOCS + '","status":"404"}',
    "gh: Not Found (HTTP 404)",
)
PLAN_403 = CmdResult(
    1,
    '{"message":"Upgrade to GitHub Pro or make this repository public to enable '
    'this feature.","documentation_url":"' + DOCS + '","status":"403"}',
    "gh: Upgrade to GitHub Pro or make this repository public to enable this "
    "feature. (HTTP 403)",
)
OTHER_403 = CmdResult(
    1,
    '{"message":"Resource not accessible by personal access token",'
    '"documentation_url":"' + DOCS + '","status":"403"}',
    "gh: Resource not accessible by personal access token (HTTP 403)",
)
SERVER_500 = CmdResult(
    1, '{"message":"Server Error","status":"500"}', "gh: Server Error (HTTP 500)"
)
TIMED_OUT = CmdResult(-9, "", "", timed_out=True)
NOT_JSON = CmdResult(0, "<html>unicorn</html>", "")


class Gh:
    """A gh that answers by api path; logs every path asked."""

    def __init__(self, answers: dict[str, CmdResult]) -> None:
        self.answers = answers
        self.paths: list[str] = []

    async def __call__(self, argv, env, timeout) -> CmdResult:
        path = argv[2]
        self.paths.append(path)
        return self.answers.get(path, CmdResult(1, "", "gh: Not Found (HTTP 404)"))


AUTH = GitHubAuth("gh", Path("/nonexistent/gh"))


def test_plan_unavailable_only_on_the_plan_403():
    assert rules_plan_unavailable(PLAN_403.code, PLAN_403.out, PLAN_403.err)
    # only the body, or only stderr, still says it
    assert rules_plan_unavailable(1, PLAN_403.out, "")
    assert rules_plan_unavailable(1, "", PLAN_403.err)
    for r in (OK_200, EMPTY_200, NOT_FOUND_404, OTHER_403, SERVER_500, TIMED_OUT):
        assert not rules_plan_unavailable(r.code, r.out, r.err), r
    # the plan message on a status that is not 403 is not it (mode 2)
    assert not rules_plan_unavailable(1, PLAN_403.out.replace("403", "500"), "")
    assert not rules_plan_unavailable(1, "", PLAN_403.err.replace("403", "404"))
    # nor the documentation URL alone
    body = {"message": "Must have admin rights", "documentation_url": DOCS}
    assert not rules_plan_unavailable(1, json.dumps({**body, "status": "403"}), "")
    # a success is never "unavailable"
    assert not rules_plan_unavailable(0, PLAN_403.out, PLAN_403.err)


async def test_branch_rules_three_outcomes():
    path = f"repos/{SLUG}/rules/branches/sb/t_1"
    got = await g.branch_rules(AUTH, SLUG, "sb/t_1", runner=Gh({path: OK_200}))
    assert got == g.RulesRead(rules=[{"type": "pull_request", "ruleset_id": 1}])
    got = await g.branch_rules(AUTH, SLUG, "sb/t_1", runner=Gh({path: EMPTY_200}))
    assert got == g.RulesRead(rules=[]) and not got.plan_unavailable
    got = await g.branch_rules(AUTH, SLUG, "sb/t_1", runner=Gh({path: PLAN_403}))
    assert got == g.RulesRead(rules=[], plan_unavailable=True)


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (NOT_FOUND_404, g.GhFailed),
        (OTHER_403, g.GhFailed),
        (SERVER_500, g.GhFailed),
        (TIMED_OUT, g.GhUncertain),
        (NOT_JSON, g.GhUncertain),
    ],
)
async def test_branch_rules_other_failures_raise(answer, kind):
    gh = Gh({f"repos/{SLUG}/rules/branches/sb/t_1": answer})
    with pytest.raises(kind) as exc:
        await g.branch_rules(AUTH, SLUG, "sb/t_1", runner=gh)
    assert "HTTP" not in str(exc.value) and "token" not in str(exc.value)  # mode 5


def _gh(rules: CmdResult, protected: bool | None) -> Gh:
    answers = {f"repos/{SLUG}/rules/branches/sb/x": rules}
    if protected is not None:
        branch = {"name": "sb/x", "protected": protected}
        answers[f"repos/{SLUG}/branches/sb/x"] = CmdResult(0, json.dumps(branch), "")
    return Gh(answers)


async def test_protection_plan_403_is_no_rulesets():
    # the target exists and is not protected: pushed (mode 1)
    gh = _gh(PLAN_403, protected=False)
    assert await protection_problem(AUTH, SLUG, "sb/x", True, gh) is None
    # the classic read still ran, and with the raw `/` (GitHub takes it as is)
    assert gh.paths == [
        f"repos/{SLUG}/rules/branches/sb/x",
        f"repos/{SLUG}/branches/sb/x",
    ]
    # a new target: nothing else to read
    gh = _gh(PLAN_403, protected=None)
    assert await protection_problem(AUTH, SLUG, "sb/x", False, gh) is None


async def test_protection_plan_403_still_refuses_a_protected_branch():
    gh = _gh(PLAN_403, protected=True)  # mode 4
    msg = await protection_problem(AUTH, SLUG, "sb/x", True, gh)
    assert msg is not None and "protected on GitHub (branch protection)" in msg


@pytest.mark.parametrize("answer", [NOT_FOUND_404, OTHER_403, SERVER_500, TIMED_OUT])
async def test_protection_other_failures_fail_closed(answer):
    msg = await protection_problem(AUTH, SLUG, "sb/x", True, _gh(answer, False))
    assert msg is not None
    assert msg.startswith("not pushed: Switchboard could not read whether sb/x")
    assert "Resource not accessible" not in msg and "HTTP" not in msg


async def test_protection_ruleset_still_refuses():
    msg = await protection_problem(AUTH, SLUG, "sb/x", True, _gh(OK_200, False))
    assert msg is not None and "ruleset: pull_request" in msg
