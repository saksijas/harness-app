# 017 — One correct PR watcher, owned by Core (stop agents re-inventing "babysit this PR")

**Status:** idea.
**Added:** 2026-10-07, by the operator.

## Asked for

Agents keep being asked to "watch" or "babysit" a PR until CI is green and the review comments are handled. Each session writes its own watcher loop from scratch, and almost every one has a flaw. The operator shared an audit of another machine's agent history that shows the cost:

- **227 watchers** were written from scratch over about 12 weeks.
- **223 (98%)** had at least one flaw, and **166** had a serious one.
- **About $570–720 at API prices, about 0.6B tokens**, went on empty polls and on writing watchers again.

Flaws found in those 227 watchers:

| flaw | count |
| --- | --- |
| hides `gh` errors (a failed call reads as "nothing new") | 203 |
| stops before late checks start (CI that queues after the first poll) | 98 |
| reads only the first page of comments | 50 |
| watches checks only, ignoring review comments | 45 |
| skips comments posted during a polling gap ("since" window) | 23 |
| never stops after the PR merges or closes | 13 |
| watches comments only, ignoring checks | 10 |
| misses inline (review-thread) comments | 8 |

The operator wants one correct, reusable watcher instead. The same audit was run on **this** machine; see the next section.

## Audit on this machine (2026-10-07)

Run from a `jo-loans` Claude Code session. The full agent reports and the token-counting scripts sit in that session's temporary scratchpad; copy them somewhere permanent if they're needed later.

**Findings**
- **Nobody asked for any of it.** The operator never asked an agent to babysit or watch a PR; the agents built pollers unprompted.
- **About 10 separate implementations** (9 built, 1 proposed), none reusing another:
  - **7 Claude Code sessions with ad-hoc pollers** (31 scripts). Sessions: `710e8089`, `bff23b48`, `0c034b45`, `8da82f82`, `0daafbd0`, `b7fc8e29`, `1050f55a`.
  - **Harness orchestrator "CI custody":** about 20k lines of code plus 32k lines of tests, in 6 stacked layers (`ci_window`, `ci_settlement`, `github`, `operator_notify`, `ci_watch_followup`, `watches`).
  - The copy of it in harness-app (imported 2026-09-30, deleted in the cleanup on 2026-10-06).
  - This follow-up (proposal only).
- **All 9 that ran had visible flaws.**
  - **The session pollers:**
    - hit the 10-minute Bash cap and were killed;
    - ended silently or expired;
    - claimed green too early;
    - put duplicate watchers on one PR;
    - reported stale results;
    - none stops on merge or close, and none reads review comments.
  - **Harness:**
    - **False "CI green" on `jo-loans`.** The repo is configured `ci: none`, so 6 PRs (#4069, #4101, #4104, #4106, #4130, #4133) were marked resolved without CI ever being checked, and the notifier would have worded that "CI green".
    - **No limits:** no timeout or backoff by default, and watches never expire.
    - **Blind spots:** it misses runs that finish between ticks, and ignores the branch's required checks.
    - **Refused the job:** it refused the `jo-loans` watch on 2026-10-05.
- **Cost at API prices** (cache writes estimated):
  - about **$69** for the 7 pollers (a lower bound);
  - about **$97** for all CI-status checks across 36 sessions;
  - about **$6–9** for the Hermes side;
  - about **$7** for writing this proposal.

  Most of the cost is **cache reads**: every poll tick re-reads a large session context. The cost of building Harness's CI custody isn't measured (it was built in a teammate's sessions).

**Requirements this adds to "What done looks like" below:**
- a hard **timeout**;
- **stop on merge or close**;
- **wait for the branch's required checks**, and treat a repo with no CI as "no CI", never as "green";
- **run outside the main agent session**, so no model re-reads its context for each poll.

## Today

- **Core already owns the PR:** it pushes the branch, opens exactly one PR and journals both (M4).
- **The work stops there.** Nothing in Switchboard follows the PR afterwards: it doesn't track CI results, new review comments, or merge or close. When the operator asks an agent to "watch the PR", the agent writes another ad hoc loop.
- **The pieces exist:**
  - M4b already reads PRs, their checks and their stack state through Core's GitHub layer.
  - M4R has a heartbeat and tick loop.
  - M5 has durable graph waits.

## What "done" looks like

1. **A Core PR watcher.** After publication, and on demand for any PR (`switchboard pr watch <url>` or "watch PR #n" in chat), Core polls through its own GitHub layer, with backoff and rate-limit awareness. It never uses a model; polling costs no tokens.
2. **Correct by construction.** Each listed flaw has a test:
   - a `gh` or API error is a visible watcher state, never "no news";
   - waiting continues until required checks have **started and finished**, including late-queued ones;
   - all pages of comments are read, including issue comments, review comments, inline review threads and review states;
   - comments are tracked by id, not by a time window;
   - it stops by itself on merge, close, or the operator's "stop".
3. **Reacting.**
   - New review comments or failed checks raise **one** Telegram and dashboard notice, deduped by condition, not by delivery (see 016's 2,307-duplicates lesson).
   - For a Switchboard delivery, the operator gets a choice: "Send the comments to the builder as a correction" (an existing M4 correction cycle, under the usual gates), "Take over", or "Ignore".
   - An agent is woken only when there is something to act on; there are no empty LLM polls.
4. **Agents stop re-inventing it.** Personas and the orchestrator get a `watch_pr` tool and an instruction: never write a polling loop for PR state; ask Core to watch it.
5. **The audit.** A one-off `switchboard audit pr-watchers` (or a research-radar task) reads local Claude Code and Codex history on this machine. It counts watcher loops written from scratch, classifies their flaws with the list above, and estimates the tokens and dollars wasted. It produces a report in `docs/superpowers/research/reports/`. It reads only session logs, never credentials, and output is redacted.

6. **A merge starts the next step.** When a watched docs PR merges, Core lists the specs and plans under `docs/superpowers/` that don't have a build yet. A plan counts as built once its execution record exists or a delivery references it. For each one, Core creates a **draft** build delivery, and the operator taps **Start delivery**. That keeps the rule that deliveries start only from the operator. It replaces the manual step of telling the orchestrator "merged". Asked for 2026-10-07: the workflow is brainstorm, spec, writing-plans, plan, one docs PR, and on merge, queue the builds.

## Open questions

- **Delivery PRs vs any PR.** Watching any PR on demand implies reading third-party repos; the M4b rules on read-only access apply.
- **GitHub webhooks vs polling.** On a laptop, polling only. A server could add webhooks later.
- **Where it lives.** It could be a standalone milestone, or part of 010 (GitHub Issues intake), which needs the same GitHub event plumbing.

## Related

- 001 (the work report: watcher outcomes feed it)
- 002 (deferred from M4: the PR reviewer bot, the reviewer-fix flow, auto-merge)
- 010 (GitHub intake)
- 013 (parallel plan execution: watching many PRs)
- 016 (salvage: dedupe lesson; the HTTP timeout that made merges look failed)
