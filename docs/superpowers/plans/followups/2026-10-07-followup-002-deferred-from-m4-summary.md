<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_bb0641fe666e, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 002: deferred from M4

t_bb0641fe666e · done · plan

## Longest run message

I wrote the design and the implementation plan for follow-up 002. No product source was changed and nothing was committed; both files are under `.switchboard/`. You were on a phone, so I didn't stop to ask questions: every product decision is a stated assumption, and the open questions are listed below.

**How I split the eight items:**
- **Build now, as a small milestone I've called "M4G":**
  - **Agent-config gate gaps.** The gate currently misses a change to a file that `CLAUDE.md` pulls in with `@path`, or to the target of a config symlink that was already in the repo. Agents no longer load the checkout's `CLAUDE.md` (since M4S), so the reviewer isn't exposed. But after merge, your own Claude/Codex sessions follow those files, which is exactly what the gate warns about. The plan adds one new module that finds these indirect references; both the delivery gate and the stack-review gate pick it up. The gate question also says why a path is gated, e.g. "docs/b.md (imported by docs/a.md)". If something can't be read, the whole change goes to you to approve.
  - **Validations record which step ran them.** The dashboard timeline currently guesses by position, and the existing restart test shows one candidate can have an interrupted attempt and a passed one, so the guess can show the wrong attempt. The fix is one new database column, and older rows keep the old guess.
  - **Faster test suite.** `pytest-xdist` on by default, fixing whatever breaks in parallel at its cause rather than retrying. Target is 4 minutes or less (currently 7–13).
- **Filed as their own follow-ups:**
  - **017 macOS sandbox:** needs a quick test of feasibility first.
  - **018 per-account OS users:** server-only, low priority for a solo operator.
  - **019 reviewer-fix:** still deferred; it conflicts with keeping the reviewer independent, and 015 addresses the same cost more cheaply.
- **Kept out:**
  - **Auto-merge:** Switchboard doesn't yet record what happens to a PR after it opens. Collecting that belongs in 001.
  - **PR reviewer bot:** you said more review bots are skipped. M4b already reviews any PR stack by hand.

The plan has 6 tasks in 4 waves. Tasks 1, 4 and 5 can run in parallel. The plan writes the end-to-end tests first, and starts its one isolated test file with a list of failure modes, per AGENTS.md. A few details are educated guesses I couldn't confirm by reading, such as the minimal repo config shape and whether a test pins the database schema version. Each one is flagged in the step where it matters.

**Assumptions:**
- **A1:** only items 1–3 are built now.
- **A2:** the `@` import detection deliberately catches too much (it doesn't skip code blocks).
- **A3:** existing validation rows aren't backfilled with a step.
- **A4:** parallel tests are the default, with a 4-minute target.
- **A5:** anything unreadable means the whole change needs your approval.
- **A6:** only Claude and Gemini `@` import syntax is followed.

**Open questions:**
- **Q1:** Should 017 (macOS sandbox) or 018 (per-account OS users) join M4G instead of waiting?
- **Q2:** Should reviewer-fix be dropped in favour of 015, or kept as 019 until 001 shows how many correction cycles go to trivial findings?
- **Q3:** Is it OK to fold the auto-merge and PR-bot preconditions into 001 and 010?
- **Q4:** Should Switchboard also follow `@` imports when it reads the repo's instructions for its own agents?
- **Q5:** Is 4 minutes the right bar, and should parallel runs be the default or opt-in?

**Running it:** I recommend one fresh agent per task with a review after each. Tasks 2 and 3 build on Task 1's interfaces, and the gate is a security boundary, so a review per task is worth the cost.

Files are in `.switchboard/`:
- followup-002-design.md
- followup-002-plan.md