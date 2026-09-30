# Linear hygiene ledger, 2026-09-08

Paired with INFRA-239. Every nonterminal Agent Orchestration issue was audited
against durable delivery evidence only: merged commits on `origin/main` (at
`5294e50`, the active runtime generation at audit time), pull-request merge
subjects, and each issue's own acceptance text. Historical issue titles are
reproduced verbatim and were not renamed. No issue was deleted.

## Transitions recorded by the operator's baseline pass

| Issue | Before | After | Evidence |
| --- | --- | --- | --- |
| INFRA-215 | In Progress | Done | five settled deliveries; latest PR #191, merge `e0537f9` |
| INFRA-187 | In Progress | Done | five settled deliveries; latest PR #187, merge `25218e9` |
| INFRA-250 | In Progress | Todo | PR #190, merge `fc25825` shipped; the live operator-facing Photon exchange is unproven |
| INFRA-253 | In Progress | In Progress | latest measured refill fraction below the 90% target |

## Issues delivered during the same day (terminal, cited as prerequisites)

| Issue | Evidence |
| --- | --- |
| INFRA-279 | PR #211, merge `a0dec2e` |
| INFRA-287 | PR #212, merge `1c9df83` |
| INFRA-276 | PR #213, merge `2976354` |
| INFRA-274 | PR #214, merge `9f8cda0` |
| INFRA-278 | PR #215, merge `5294e50` |

## Remaining nonterminal issues (21): before and after

No state changes. Two issues gained a dated historical-state comment; the
other nineteen have no durable evidence yet and were left untouched.

| Issue | Title | State | Action | Evidence |
| --- | --- | --- | --- | --- |
| INFRA-241 | Make ClaudeCodeLocal Environment materialization deterministic | Backlog | untouched | `activation.py` still runs plain `npm ci`; no commit references the issue |
| INFRA-242 | Keep Environment and Run artifacts outside source Checkouts | Backlog | untouched | no `.hermes/` ignore entry on main; no commit |
| INFRA-246 | Let Reviewer Runs apply policy-safe mechanical corrections | Todo | untouched | no commit; no classification code |
| INFRA-249 | Keep a Candidate with its Reviewer Seat through CI Completion Check | Todo | historical-state comment | PR #176 (`01a829a`) proves the unrelated-branch bullet; the CI-ownership bullets remain unproven |
| INFRA-273 | Garbage-collect inactive Environment artifacts with Receipts | Todo | untouched | no prune automation in source |
| INFRA-275 | Bound ClaudeCodeLocal context input for an explicit Run | Todo | untouched | the described unconditional stdin read is still present |
| INFRA-277 | Resume an existing Delivery when its external prerequisite arrives | Todo | untouched | no commit |
| INFRA-280 | Make Core the sole lifecycle authority | Todo | untouched | parent epic; no specific commit |
| INFRA-281 | Make Seats and Runs provider-neutral | Todo | untouched | no commit |
| INFRA-282 | Introduce the Execution Environment boundary | Todo | untouched | parent epic; children delivered separately |
| INFRA-283 | Unify effects and Connectors | Todo | untouched | no commit |
| INFRA-284 | Build one read model and make the web Console primary | Todo | untouched | no commit |
| INFRA-285 | Shadow, cut over, prove, and remove | Todo | untouched | no commit |
| INFRA-286 | Prove the parallel PR2 continuity lane with ordinary migration canaries | Todo | untouched | depends on INFRA-285 |
| INFRA-288 | Prevent foreground assignment thrash across unsubmitted Builder leases | Todo | untouched | the generic hold/requeue transition is unbuilt; its narrated incident cites issues now Done |
| INFRA-289 | Make archived role chats permanently ineligible and replace from Brief | Todo | untouched | the invariant is documented in the canonical contract (PR #211); the Core check is unbuilt |
| INFRA-290 | Re-audit the canonical Harness contract through fresh Reviewer generation 3 | Todo | untouched | no generation-3 verdict evidenced |
| INFRA-291 | Deliver ClaudeCodeLocal intake by channel with one fallback Stop callback | In Progress | historical-state comment | both named blockers Done (PR #212, PR #215); Layer 2 not yet on main at audit time |
| INFRA-292 | Scope stale ReviewerFix receipts to their owning Candidate | Todo | untouched | blocker INFRA-287 Done; the scoping itself is unbuilt |
| INFRA-293 | Fail closed before admitting Candidates with partial provenance | Todo | untouched | no admission guard exists; the cited candidate merged as PR #213 |
| INFRA-294 | Compose assignment delivery and worktree lease creation as one replayable target transition | Todo | untouched | the ordering defect reproduced again on 2026-09-08; no composed transition exists |

No duplicates or supersessions were identified: INFRA-280 through INFRA-294
form a parent and children tree with distinct acceptance, and none restates a
delivered issue.

## Deferred reconciliation

`docs/operations/restart-stalled-lead.md` is reserved to the unsettled
INFRA-291 lane and was left at its base `5294e50` content by this pass (no
canonical-terms mapping added). That reconciliation is a post-INFRA-291
rebase check: revisit it only if a concrete contradiction against the
canonical contract remains once INFRA-291 has a reviewed merge on `main`.
