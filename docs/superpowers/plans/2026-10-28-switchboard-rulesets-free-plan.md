# Free-plan private repos: rulesets read as "none", not "unreadable"

**Bug.** Every Switchboard branch publish to harness-app was refused.
`push_branch.protection_problem()` reads
`gh api repos/{slug}/rules/branches/{target}`; for a private repo on GitHub's
free plan, GitHub answers HTTP 403:

```
{"message":"Upgrade to GitHub Pro or make this repository public to enable this feature.","documentation_url":"https://docs.github.com/rest/repos/rules#get-rules-for-a-branch","status":"403"}
```

Switchboard read any failed read as "can't tell" and refused. A free-plan
private repo cannot have rulesets, so this answer means "no rulesets". Doctor
and Settings → Integrations showed the same answer as "protection: unreadable".

## Ways it could fail (written before the code)

1. The plan 403 is read as a failure, so every publish to a free private repo
   is refused (the bug).
2. Any other 403 (a token without access, an org policy) is read as "no
   rulesets", including one that carries the same documentation URL.
3. A 404, a 500, a timeout or a non-JSON body is read as "no rulesets".
4. With no rulesets, the classic branch-protection read is skipped and a
   protected branch is published.
5. stderr (it can carry token fragments) reaches a refusal message.
6. A branch name with `/` reaches the wrong endpoint.

## Design

- **Shared classifier**, `core/github.py: rules_plan_unavailable(code, out, err)`.
  True only for a failed read whose JSON body has `status` "403" and a plan
  message ("Upgrade to GitHub Pro" / "make this repository public"), or whose
  gh stderr line has `(HTTP 403)` and that message. It never matches on the
  documentation URL alone, because other 403s on this endpoint carry the same
  URL. It returns only a bool, so stderr never leaves it.
- **Three outcomes**, `workflow/github_pr.py: branch_rules(auth, slug, branch)`
  returns `RulesRead(rules)` (ok), returns `RulesRead([], plan_unavailable=True)`,
  or raises `GhFailed` / `GhUncertain` with today's messages (`gh api ... failed
  (exit N)`, timeout, not JSON, not a list).
- **push_branch**: `protection_problem()` calls `branch_rules`. A plan-unavailable
  answer counts as no rulesets, and the classic read (`repos/{slug}/branches/{b}`,
  `.protected`) still runs and still refuses a protected branch. Every other
  error still fails closed with the same message as before.
- **doctor and integrations status**: `doctor.github_repo_checks` uses the same
  classifier (`_plan_403`) for both the protection read and the rulesets read.
  Plan 403s are not "unreadable". The check reads "unprotected: rulesets not
  available on this plan, so an agent with push rights could push to <b>", which
  `web/integrations_api` shows as `unprotected`. Any other failure stays
  `unreadable`.
- **security/probe.py**: its wake-world gh answers the rulesets read with `[]`,
  so Core's real checks see no rulesets. It needs no change and keeps working
  through `branch_rules`.
- **Branch-name encoding**: none is needed. Checked against api.github.com
  (`actions/checkout`, branch `releases/v1`): `branches/releases/v1` and
  `branches/releases%2Fv1` both resolve to that branch, and both
  `rules/branches/` forms return 200. Paths stay raw, as before, and the
  existing fake's `unquote` accepts either form.

## Tests (written first)

- `switchboard/tests/test_branch_rules.py` (recorded gh answers): 200 with a
  ruleset, 200 `[]`, 404, the plan 403 above, another 403 with the same
  documentation URL, 500, a timeout and non-JSON. It also covers the classifier
  edge cases (the plan message on a non-403 status, the documentation URL
  alone, exit 0), shows that stderr never reaches the error, and checks
  `protection_problem` for each answer: plan 403 with the branch unprotected is
  published, plan 403 with the branch protected is refused (regression), other
  failures fail closed, and a ruleset is still refused.
- E2E `tests/e2e/test_orch_push_branch.py::test_free_plan_private_repo`
  (artifact `orch_push_branch_free_plan.e2e.json`): fake gh `free_plan` mode
  answers with the recorded 403. It publishes to a new `sb/` branch and to an
  existing one (the classic read runs), refuses a branch-protected `sb/guarded`,
  and fails closed on another 403.
- E2E `tests/e2e/test_look_integrations.py`: plan 403 on both reads shows
  `unprotected` with "rulesets not available on this plan". A plan 403 on the
  rulesets read with another 403 on the protection read stays `unreadable`.
