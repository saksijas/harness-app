# 004 — Self-review, cleanup and maintenance

**Status:** idea
**Added:** 2026-10-05, by the operator

## The problem

Code rots. Dependencies age, tests get flaky, docs drift from the code, and unused code piles up. Every milestone so far needed a final review that found real security issues. That review should not happen only at milestone ends, or only when someone remembers.

## What done looks like

Scheduled **maintenance jobs**. Each one is a Switchboard workflow (read-only by default) that ends in one of two ways:
- a short report, when nothing needs doing
- a proposal, delivered as a normal PR after the operator approves it

| Job | Cadence | Output |
| --- | --- | --- |
| **Security self-review**: the same focus as the milestone final reviews (key and token paths, untrusted text, authority, git integrity, sandbox) over the code changed since the last pass | weekly + after each merged milestone | findings with file:line, scenario, fix; Critical ones ping Telegram |
| **Dependency check**: outdated or vulnerable Python/npm deps, CLI versions (claude-agent-sdk, codex-cli, gh) | weekly | one bundled update PR, full suite + E2E run |
| **Flaky-test hunt**: tests that failed then passed, slowest tests, wall-clock waits | weekly | a list + fix PR for the worst offender |
| **Dead code and UNUSED markers**: anything marked UNUSED, unreferenced modules, stale fixtures | monthly | a deletion proposal (never deletes without approval) |
| **Docs drift**: README, deploy README, config examples and doctor checks vs the code (the `test_docs_*` tests cover some of it) | after each milestone | doc fix PR |
| **Ledger update**: fill actuals from git and PR data, refresh rates | after each milestone | ledger PR |
| **Live checklist re-run** (opt-in, spends quota) | monthly or before a release | pass/fail per item |

## Rules

- Jobs run under their own low-priority capacity, so they never block deliveries.
- Every job is read-only until the operator approves a proposal. Deletion follows the standing rule: propose, approve, then delete.
- Each job's report follows the work-report format (001): what was checked, what was found, links, and time spent.
- A job that finds nothing says so in one line. No noise.

## Open questions

- What should each job's cadence be, and should the security self-review always ping Telegram or only on Critical?
- Which persona runs reviews: Codex by default, like deliveries?
- Should the dependency job open PRs on its own, or only propose?

## Related

- 003: self-improvement (the same delivery pipeline, different input)
- 002: deferred items (suite speed, macOS sandbox)
- The post-implementation cleanup after M5, which is the first manual run of the dead-code job

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
