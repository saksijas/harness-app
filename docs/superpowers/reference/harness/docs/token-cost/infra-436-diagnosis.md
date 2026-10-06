# INFRA-436 diagnosis: what a lead's 476k per-message context is actually made of

Measured 2026-09-22 against the live fleet. No production code was changed to
produce any number here. The live state database was read through a `.backup`
copy; transcripts were read in place, never written.

## 1. Method

Three independent measurements, in increasing order of what they can prove.

**(a) Fleet baseline** — `operator-tools/token-cost.py 24`
(`/Users/<operator>/.local/share/hermes-orchestrator/operator-tools/token-cost.py`),
the instrument the ticket itself names.

**(b) Exact per-session attribution.** A Claude Code session's bill is
`sum over API calls of that call's context size`. A block of content is in the
context of exactly those calls that descend from it in the message tree, so

```
cost(block) = size(block) x (number of API calls in its subtree)
```

Rebuilding the tree from `parentUuid` and counting API calls per subtree gives
that carry count exactly — it handles resumes, branches and compaction without
modelling anything. Block sizes are characters; each session's total is scaled
once so that it reproduces that session's measured
`cache_read + cache_creation + input` total, and the resulting chars-per-token
(1.8–2.4 for this traffic, which is JSON-dense) is printed for inspection.
Scripts: `ctx_attrib.py`, `attrib.py`, `harness_cli.py`, `measure3.py` in the
session scratchpad.

**(c) Ceiling replay.** The measured per-call growth steps of real lead sessions
are replayed under a lower ceiling: whenever the context would exceed `C` the
session resets to the measured post-compaction floor and the compaction turn is
charged. Nothing is modelled except the ceiling (`sim.py`).

## 2. The fleet baseline still holds

`token-cost.py 24`, run 2026-09-22:

| kind | cache_read | messages | ctx/msg |
| --- | --- | --- | --- |
| lead/coordinator | 11,283,716,931 | 23,555 | **479,037** |
| subagent | 7,341,328,506 | 43,157 | 170,107 |
| total | 18,625,045,437 | 66,712 | |

Leads are 61% of all cache reads on 35% of the messages. The ticket's headline
number is confirmed: 479k vs the recorded 476k.

Per session (reconstructed from the transcripts, not from the summary tool):

| session | API calls | context tokens billed | mean/msg | max | first call |
| --- | --- | --- | --- | --- | --- |
| `dd1dd2b4` max-a AO Builder | 3,415 | 1,685,421,698 | 493,534 | 966,586 | 37,061 |
| `05d4dc06` max-b pr2 Builder | 2,249 | 1,110,673,117 | 493,851 | 966,393 | 58,112 |
| `5c3e623e` max-e | 1,652 | 758,107,265 | 458,902 | 964,697 | 56,861 |
| `5998a992` max-e | 921 | 447,162,270 | 485,518 | 970,769 | 55,103 |
| `af455996` max-a (this seat) | 674 | 312,499,294 | 463,648 | 966,981 | — |

Every lead sawtooths between roughly 55k and 966k. `966k` is Claude Code's own
auto-compact firing at the top of the 1M window. **A ceiling already exists; it
is just set at 1M.** The mean context is almost exactly the midpoint of floor and
ceiling: `(55,000 + 966,000) / 2 = 510,500` against a measured 486,466.

## 3. What the context is made of

Carry-weighted attribution over 5 lead sessions — 8,911 API calls,
4,313,863,644 context tokens billed as cache reads:

| what sits in the context | cache-read tokens | % |
| --- | --- | --- |
| `tool_result:Bash` | 1,136,643,670 | 26.35 |
| `tool_use:Bash` (the command text the lead writes) | 707,407,236 | 16.40 |
| `user:text` (packets, operator turns, compact summaries) | 429,775,652 | 9.96 |
| `tool_use:Agent` (child briefs) | 420,783,212 | 9.75 |
| `attachment:queued_command` (channel notices, task notifications, relays) | 373,100,614 | 8.65 |
| `assistant:text` | 220,310,473 | 5.11 |
| `tool_result:Agent` (child reports) | 86,172,934 | 2.00 |
| `tool_result:Read` | 83,261,315 | 1.93 |
| Claude Code's own per-turn attachments (batching/total-token reminders, instructions, skill and tool listings, hook records) | ~390,000,000 | ~9 |
| everything else | remainder | ~10 |

Grouped: **Bash traffic 42.8%**, text delivered into the session 18.6%, child
briefs and reports 11.8%, the model's own prose 5.6%.

The fixed per-request prefix — the whole of what the harness composes once per
session — is:

* the appended system prompt
  `/Users/<operator>/.local/share/hermes-orchestrator/packages/f2885347…/instructions.md`,
  **18,168 bytes** (`prompts/claude-lead.md` 13,392 B + `prompts/review-contract.md`
  4,659 B + 117 B scaffolding), built at
  `src/hermes_orchestrator/launch_packages.py:299` and materialised at `:822`;
* **one** MCP tool, `hermes_acknowledge_intake`, **406 bytes** of tool-definition
  JSON (`channels/hermes-control/src/mcp.ts:11`);
* no `CLAUDE.md` anywhere on this path — the harness writes none and
  `launch_packages.py:199` actively refuses one inside a package;
* the Stop-hook intake offer, ~250 bytes and only when a packet is pending
  (`src/hermes_orchestrator/cli.py:16218`).

That is **≈4,600 tokens, 0.95% of a 480k context.** Measured directly as the
first-call context of a fresh session: 37,061–58,112 tokens, which is the prompt,
the tool definitions, the first turn and Claude Code's own startup attachments
together.

### What the harness itself puts in, measured

Bucketing Bash traffic by the harness subcommand named in the command text
(4 sessions, 3,275,693,594 tokens billed):

| surface | calls | command | output | total | % of bill |
| --- | --- | --- | --- | --- | --- |
| raw `sqlite3` on `state.db` | 1,282 | 104,760,477 | 132,557,164 | 237,317,640 | **7.24** |
| `hermes-command` | 277 | 26,912,966 | 54,524,598 | 81,437,564 | 2.49 |
| `candidate*` | 228 | 16,204,581 | 8,124,810 | 24,329,391 | 0.74 |
| `work-graph` | 65 | 8,734,189 | 13,281,786 | 22,015,975 | 0.67 |
| `work-context` | 56 | 5,661,412 | 15,566,625 | 21,228,036 | 0.65 |
| `intake-ack` / `intake-fetch` | 114 | 9,304,043 | 8,594,314 | 17,898,357 | 0.54 |
| **all harness CLI + state-db reads** | | | | **472,343,126** | **14.42** |

Note for the record: `work_context.py` is the largest *structurally unbounded*
payload a lead can pull, but empirically it is 0.65% of the bill. The leads'
hand-written SQL against the live database is eleven times bigger. Capping
`work-context` would have been the obvious move and would have bought almost
nothing.

## 4. How fast a lead refills

9,702 measured growth steps across 9,936 API calls: **median 1,281 tokens per
call, mean 2,110.** Measured post-reset floor 37k–71k.

Time for a *freshly started* lead to cross 150k, per segment: 19, 23, 32, 36, 36,
39, 42, 43, 43, 45, 51, 55, 63, 64, 70, 73 calls — 4 to 30 minutes of work.

Throughput from the live state database (read-only copy): **68 reviews reached
`merge_sha` in the last 24h**, against 23,555 lead messages — **≈346 lead API
calls per merged candidate.**

## 5. Premise verdict

**The premise that lead context per message is the dominant cost multiplier:
CONFIRMED.** 479,037 ctx/msg, 61% of all cache reads.

**The prescribed mechanism — "compact or rotate at an issue boundary, after a
candidate is submitted, never mid-candidate", targeting under 150k — cannot
reach its own acceptance criterion.** A candidate costs ~346 lead API calls; at
1,281–2,110 tokens per call the session is at 450–780k by the time the candidate
exists. Resetting only at candidate boundaries yields a mean context of roughly
280k (the 500k row of the replay below), about 1.8x. Holding ctx/msg under 150k
requires a reset every ~44 calls — about **eight resets per candidate**, i.e.
squarely mid-candidate. The ticket's "never mid-candidate" boundary and its
"sustains under 150k" acceptance are mutually exclusive. This is the same thing
the Coordinator observed on 2026-09-22 ("the freshly rotated AO Builder already
516k … untouched by rotation"), now with the mechanism behind it.

**Two further corrections to the ticket's framing:**

1. *"Compact or rotate" conflates two very different operations.* Compaction
   keeps the session, its seat binding, its running children, its worktree and
   its claims; Claude Code already performs it (6 times in `dd1dd2b4` alone, 15
   across the five measured sessions) and
   the summary it leaves costs ~10k tokens. Rotation replaces the session and
   needs `lead_rotation.py`, a handoff document, an execution permit and a claim
   re-bind. **Only the compaction threshold is needed here.** Rotation is the
   expensive way to buy the same property.
2. *No instruction has to be delivered at all.* The ticket makes INFRA-421's
   `lead-instruct` inbox a prerequisite. It is not one: Claude Code 2.1.280
   accepts the ceiling as launch configuration —
   `--autocompact <auto|tokens>`, the `CLAUDE_CODE_AUTO_COMPACT_WINDOW`
   environment variable ("To enforce it, set CLAUDE_CODE_AUTO_COMPACT_WINDOW=…",
   "is set and takes precedence"), and the `autoCompactWindow` setting. The
   harness already owns the one managed launch boundary that composes that
   environment (`cmux_surfaces.py:2783 _managed_launch_env`). **Delete the
   delivery requirement from this issue.**

### What the ceiling is worth (replay of the real growth steps)

Post-reset floor 55,000 (measured):

| ceiling | resulting mean ctx/msg | bill | vs today | resets | calls per reset |
| --- | --- | --- | --- | --- | --- |
| today (≈966k) | 486,466 | 4,833,528,981 | 1.00x | — | ~364 |
| 150,000 | 103,845 | 1,030,566,113 | **4.59x** | 222 | 44 |
| 200,000 | 129,848 | 1,278,622,469 | 3.72x | 145 | 67 |
| 250,000 | 152,962 | 1,500,412,982 | 3.19x | 107 | 91 |
| 300,000 | 179,251 | 1,754,157,206 | 2.73x | 84 | 116 |
| 500,000 | 278,012 | 2,710,061,921 | 1.78x | 46 | 211 |

Applied to the measured lead traffic, a 160k ceiling predicts lead cache_read
falling from 11.28B/day to roughly **2.6B/day — about 8.7B/day saved**, ahead of
the ticket's ~5B estimate, because the ticket assumed rotation could hold the
mean at 150k rather than at the floor-to-ceiling midpoint. Two deductions this
number does not yet make — the Coordinator is not a managed lead seat and is
therefore not covered, and nothing takes effect until a seat relaunches — are in
`docs/infra-436-candidate-notes.md`, which quotes ~7.1B/day for the shipped
default instead.

**What any of these ceilings costs, stated against the measured rate (M1).**
Leads compact today about once per 596 API calls (15 compactions over the 8,937
calls of the five measured sessions; the replay model's own "today" row is one
per ~364). A 200,000 ceiling is one per 67 calls — roughly **9x more often than
today**; 150,000 is one per 44, roughly **13x**. That is the real trade, and it
is larger than "compaction is already routine" makes it sound. The failure mode
at a high rate is thrashing, and Claude Code carries two circuit breakers for it
(the 3-refills-in-3-turns thrash detector, and `compact_auto_prefix_overflow`
for a fixed prefix too large for compaction to help); neither is observable from
inside the harness until slice 2 lands.

### The decision this leaves you (not a bug — an inherent trade)

How low the ceiling goes is a trade between tokens and continuity, and it is
yours:

* **160,000** — the value the existing policy already implies
  (`context_window_tokens` 200,000 x `context_rotate_percent` 80%,
  `config.py:702-707`). Predicted ~107k ctx/msg, meets the ticket's acceptance,
  compaction roughly every 44 calls.
* **250,000** — ~153k ctx/msg, 3.2x, compaction every ~91 calls; misses the
  ticket's stated 150k but halves the compaction rate.
* **300,000+** — 2.7x or less, one compaction per ~116 calls, closest to
  "roughly once per candidate".

**Settled at 200,000** (operator decision on critique 54b1b7f1, I2), made
configurable in one line and raised if the correction rate rises. The candidate
originally proposed 160,000; the deciding fact is that the ceiling reaches the
process as an environment variable and is therefore PROCESS-wide, so it caps the
lead's subagents too, and the measured subagent mean is 170,107 tokens per
message — above 160,000. 200,000 sits above that mean, so a child is not forced
to compact mid-task, and it still replays to 129,848 per message (3.72x) against
103,845 at 150,000. The thing to watch is thrashing: with an 18.2 KB system
prompt plus a ~10k-token compact summary the fixed floor is ~55k, so a 200k
window leaves ~145k of working room, and Claude Code has its own auto-compact
circuit breakers below that.

### A second finding, unasked for but load-bearing

**The harness already contains a complete context-cap engine, and it has never
run in production.** `src/hermes_orchestrator/context.py` implements
`healthy → prepare → rotation_pending → rotate_now` with thresholds, active-hour
limits, compaction/rapid-refill rules and a safe-boundary gate; `cells.py:5733
_observe_context` consumes it and freezes assignments and requires a handoff.
Its only two call sites (`cells.py:2730`, `cells.py:2829`) are inside the
headless stream loop, and for the production topology `dispatch` returns at
`cells.py:2646` (`if self._classic_seats:`) long before that loop is reached.

Live proof, from the read-only copy of the state database:

* `context_evidence` — **0 rows**, ever.
* `context.compacted` events — 38 in the database's whole history, 8 in the last
  24h, while the transcripts record 15 real compactions across the five measured
  sessions in the same 24h (`subtype == "compact_boundary"`: `af455996` 1,
  `dd1dd2b4` 6, `05d4dc06` 4, `5998a992` 2, `5c3e623e` 2).

  *Correction (critique 54b1b7f1, M1): an earlier draft of this document said
  "~24 compactions in a single session". The counted figure is 6 in `dd1dd2b4`
  and 15 across the five. The conclusion — the engine is blind, recording 8
  events against 15 real ones — is unchanged, but the corrected rate is
  load-bearing the other way and is restated under the ceiling table below.*

So there is nothing to delete and nothing to re-invent: there is an engine that
is not wired, and a measurement it has never been given.

## 6. Slices

Four independently reviewable slices. Only slice 1 is implemented in this
candidate.

### Slice 1 — the seat launches with a context ceiling (this candidate)

The one managed launch boundary carries `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, so
every lead compacts at the policy's ceiling instead of at 1M.

* Files: `src/hermes_orchestrator/cmux.py` (env-prefix grammar: compose, strip,
  max length), `src/hermes_orchestrator/cmux_surfaces.py` (`_managed_launch_env`,
  `CmuxLeadSeater`), `src/hermes_orchestrator/config.py` (one policy field),
  `src/hermes_orchestrator/cli.py` and `src/hermes_orchestrator/runtime.py`
  (wire the policy value into the seater).
* Tests: `tests/test_lead_context_ceiling.py` (new) driving the real composition
  path — `_managed_launch_env` → `compose_managed_resume_command` →
  `validate_respawn_command` → `resume_command_after_managed_env_prefix`, and
  the real `CmuxLeadSeater.ensure` — and asserting a *bound* (the launched
  window is at or below the policy ceiling, and the mean context it predicts is
  below the 150k the issue asks for), not a string; plus the existing
  `tests/test_cmux_surfaces.py` / `tests/test_cmux.py` suites for the grammar,
  and `tests/test_config.py` for the policy default.
* No migration, no new table, no delivery, no new mechanism.
* **Nothing changes for a running lead.** The window is read at process start,
  so an existing seat keeps its current behaviour until its next launch. This is
  deliberately the launch environment and not `settings.json`: Claude Code
  re-resolves the `autoCompactWindow` *setting* at each turn start, which would
  change a live seat mid-session.
* Clearing command: set the policy field to `0` and relaunch the seat — the
  token then disappears from the composed command and Claude Code's own default
  applies. (This is why it is a policy field and not a constant: the environment
  variable takes precedence over the in-pane `/autocompact`, so an operator
  inside the pane could not otherwise raise it back.)

### Slice 2 — a zero-token context meter for classic seats

Read the seat's own transcript `jsonl` — the read `child_evidence.py:16` already
performs for subagent liveness — take the last assistant record's usage, derive
occupancy with the existing `context.derive_context_occupancy`, and record it as
a `context_evidence` row plus a `hermes-orchestrator context-report` surface.

* Files: `src/hermes_orchestrator/context.py` (reuse), a new reader beside
  `child_evidence.py`, `src/hermes_orchestrator/cli.py`.
* Tests: a production-shaped transcript fixture (a real jsonl shape, several
  requestIds, one compaction) asserting the derived occupancy against the
  measured token counts, and the zero-row → first-row transition.
* Depends on nothing. This is what makes the acceptance criterion falsifiable
  from inside the harness instead of from a shell script.

### Slice 3 — give the existing engine its signal

Route slice 2's measurements into `ContextMonitor.record` for classic seats, so
`prepare`/`rotation_pending`/`rotate_now`, the assignment freeze and the handoff
request finally fire for real leads, and extend the safe boundary from
"turn completed" to "turn completed **and** no started `lead_children` rows
**and** no candidate mid-review".

* Files: `src/hermes_orchestrator/cells.py` (the classic-seat path at
  `cells.py:2646`), `src/hermes_orchestrator/context.py`,
  `src/hermes_orchestrator/checkpoints.py`.
* Tests: the boundary gate (a lead with a started child is not rotated), the
  sticky state machine against real occupancy sequences, and the refusal paths.
* **Must land after slice 2**, and it is the one slice that changes what a
  running lead sees mid-session: it can freeze assignments and demand a handoff
  from a live seat. Gate it behind the policy mode and give it a clearing command
  (`context-clear <cell>`), or it will strand a seat.

### Slice 4 — cut the growth rate, not just the ceiling

14.42% of the lead bill is the harness's own read surfaces, of which 7.24% is
leads hand-writing SQL against `state.db` (1,282 calls, 105M tokens of *command
text* alone). Give the lead one bounded answer for the questions it currently
asks in SQL.

* Files: `src/hermes_orchestrator/work_context.py`, `orientation.py` (its
  `budget_tokens=1500` drop-order is the pattern to copy), `cli.py`.
* Tests: a byte budget asserted against a production-shaped state fixture.
* Independent of 1–3, and it overlaps INFRA-438's batching rule; it belongs to
  whichever of the two lands first.

## 7. What this issue should no longer claim

* Drop "deliver the instruction through INFRA-421's `lead-instruct` inbox" — no
  instruction is delivered.
* Drop "rotating" from the outcome — rotation is not the mechanism; the
  compaction ceiling is. Rotation stays for provider caps and stalls.
* Either drop "never mid-candidate" or drop "under 150k". They cannot both hold;
  section 5 recommends dropping "never mid-candidate", because compaction (unlike
  rotation) keeps the seat, the children and the claims, and the issue's own
  acceptance number is unreachable otherwise.
