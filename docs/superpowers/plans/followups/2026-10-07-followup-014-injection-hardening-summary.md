<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_ccc517361fcb, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 014: injection hardening

t_ccc517361fcb · done · plan

## Longest run message

I've written the design and the implementation plan for follow-up 014. No product source changed and nothing is committed. Because you're on a phone, I didn't wait for approval at each step of the design process; the assumptions I made are recorded as decisions D1–D10 in the design.

**What the code already does.** Several items in 014's "still open" list are partly built:
- **Approvals:** most are already tied to what was shown (plan version, commit, exact PR text, hook fingerprint). There's no "always allow" path on Claude or Codex.
- **Tool calls:** every tool call is already recorded as an event.
- **Size caps:** they exist for Linear text (30k), PR descriptions (8k), each prompt section (120k) and repo instructions (about 40k).
- **First review:** the reviewer never gets a builder summary.

**The real gaps:**
- Linear descriptions and comments, stack PR descriptions and repo instruction files reach agents with HTML comments and invisible characters intact.
- The stack reviewer reads the PR author's description in the same pass as the code.
- A builder can talk a re-reviewer into resolving a disputed finding without pointing at any code.
- The Telegram plan Approve approves whatever plan is newest when tapped, not the version the message showed.
- The event log can be edited and has no way to verify it.
- Nothing caps the size of a whole prompt.
- No test plays the attacker end to end.

**Recommended scope (milestone named "M6S" for now), built in this order:**
1. **A replay suite with an obedient fake agent.** The fake does whatever injected text it can see, and the tests check what actually got out. If a control holds against an agent that obeys, it holds against a model that's fooled. About 24 seeded attack cases. Cases whose control isn't built yet are marked expected-to-fail, and a disabled control must flip at least one case, so the tests are proven to catch something.
2. **Hidden content:** strip it from every prompt section, record what was removed, warn on Telegram, and show "what the agent sees" on the dashboard. Invisible or bidirectional control characters added to source code go through the existing leak-scan question.
3. **Reviewer narrative:**
   - The stack reviewer judges the code first and gets the PR description in a second turn. The second turn can add findings but never remove them.
   - A disputed finding resolves only when the reviewer cites a code line the builder didn't cite.
   - Lines in the change that talk to the reviewer are flagged to the reviewer and the operator.
4. **Approvals:** one binding table for every allow/approve action, Telegram approve tied to the shown plan version, allow answers expire after 72 hours and get asked again, and tests that pin "no always-allow".
5. **Audit:** the event log becomes append-only and hash-chained (migration 11), with `switchboard audit verify`/`export` and a doctor check.
6. **Prompt budget:** a 250k-character ceiling on a whole prompt, with a fixed order for what gets cut first.

Three rows move out:
- MCP drift goes to follow-up 012, whose tool registry already plans description diffs and rollback.
- Install-script quarantine becomes a new follow-up, 017.
- Per-PR GitHub tokens become a new follow-up, 018, because they need a GitHub App you'd create.

The plan has 15 tasks in six waves, about 6–8 hours of agent time, with tests written before code throughout. If you want the minimum, stopping after the stack and re-review tasks gives items 1–3 only.

**One gap I couldn't remove:** if the reviewer itself obeys a comment or commit message in the diff, nothing in Switchboard can stop the approval. The human merge is the final gate. The suite records that case as an accepted risk rather than hiding it.

**Open questions:**
1. Is "M6S" the right name, and should it go before or after 007–010?
2. Full scope, or stop after items 1–3?
3. Should the live replay against real models run on a schedule (it costs tokens), or stay manual?
4. Is 72 hours right for allow expiry, or no expiry since answers are already tied to exact versions?
5. Is one extra turn per stack PR review acceptable, or should the PR description be dropped entirely?
6. Should 017 and 018 be written as follow-up files now? I can't edit `docs/`.
7. Should the count of flagged reviewer-directed lines go in the PR body (visible publicly on public repos), or only Telegram and the dashboard?

Files are in `.switchboard/`:
- 014-injection-hardening-design.md
- 014-injection-hardening-plan.md