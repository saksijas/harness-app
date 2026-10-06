# INFRA-557 slice 1 — child-task mix and baseline

Scope: this is **slice 1 only** of INFRA-557 ("Token S5: evaluate and
roll out a model mix for child tasks"). It builds classification and a
measured baseline from real Claude Code transcripts. It does **not**
change what model any child task runs on, and it does **not** touch
seats — seats stay on Opus. A later slice builds the offline replay
harness (15-20 real briefs per class on Haiku/Sonnet vs Opus); a slice
after that adopts cheaper models per class where the replay data proves
it; a final slice does an online A/B rollout one class at a time.

Generated from a 14-day scan (2026-09-11 through 2026-09-25) of all
five `.claude-max-*` profiles under this host's real transcripts, via
`operator-tools/child-mix.py`. The measurement code lives in
`src/hermes_orchestrator/child_mix.py`, extending
`src/hermes_orchestrator/token_census.py` (INFRA-555) rather than
re-scanning transcripts a second way — it reuses that module's
`scan_transcript_turns`, `Turn.weighted_cost`, `_iter_profile_transcripts`,
and `percentile`, and adds one field (`Turn.model`) that census's own
callers don't need.

## Headline numbers (this scan)

- **2,164** child invocations found (parent `Agent` tool_use calls),
  of which **2,090 (96.6%)** have a measurable child transcript (the
  rest are calls whose child never produced a linked transcript in the
  window — most plausibly still-running or dropped async launches; see
  Caveats).
- **254 (11.7%)** invocations fell into `other` — did not match any
  subagent_type mapping or keyword rule. See "`other` residue" below.
- **776** total parent `SendMessage` resumes of a child agentId; 383
  distinct invocations (17.7%) were resumed at least once.
- Total measured weighted cost across all children in the window:
  **~5.33e9** weighted-input-token-equivalents (INFRA-552 units — output
  tokens 5x, 5m cache-write 1.25x, 1h cache-write 2x, cache-read 0.1x,
  relative to uncached input tokens; this is a cost proxy, not a dollar
  figure).

## Reading the baseline

Every cost figure in the table below is a **weighted-input-token-equivalent**
(INFRA-552 units — see "Headline numbers" above), **not a dollar amount**.
It's the right unit for comparing classes and models on THIS scan (it's
free — no pricing table needed, and it's already what `token_census.py`
computes), but it is not directly a price.

To read it as a relative dollar figure, apply `child_replay.py`'s
`MODEL_CATALOG` input-price ratios (haiku $1, sonnet $2, opus
$5/Mtok — output priced at exactly 5x input for all three, the same
ratio `WEIGHTS` already applies to output tokens, so the input-price
ratio scales a whole `weighted_cost` figure, not just its input share;
see `price_ratio` in `child_replay.py`). Scaling each class's actual
`claude-opus-5` median weighted cost (its current, mostly-Opus reality)
down by that ratio gives one relative-dollar table:

| class | opus (5x, actual median) | sonnet (2x) | haiku (1x) |
|---|---|---|---|
| implementation | 2,092,379 | 836,952 | 418,476 |
| correction | 1,432,399 | 572,960 | 286,480 |
| inspection | 937,372 | 374,949 | 187,474 |
| other | 1,061,029 | 424,412 | 212,206 |
| critique | 734,813 | 293,925 | 146,963 |
| planning | 1,369,778 (n=1) | 547,911 | 273,956 |

These are relative dollars (a ratio times the opus baseline), not
absolute prices — the same ratio the "Replay plan" section below uses
to estimate what actually replaying each class on a cheaper model
would cost.

## Class x model

| class | model | count | median weighted cost | p90 weighted cost | median tokens | median turns | resumes (total) |
|---|---|---|---|---|---|---|---|
| correction | \<synthetic\> | 23 | 685,194 | 2,591,000 | 3,647,620 | 39.0 | 4 |
| correction | claude-fable-5-1 | 98 | 854,421 | 2,053,580 | 4,433,884 | 32.0 | 18 |
| correction | claude-haiku-4-5-20251001 | 9 | 324,012 | 665,095 | 2,085,746 | 34.0 | 0 |
| correction | claude-opus-5 | 227 | 1,432,399 | 4,327,441 | 9,497,700 | 83.0 | 53 |
| correction | claude-opus-5-5 | 38 | 1,076,493 | 17,010,301 | 6,972,783 | 66.0 | 19 |
| correction | claude-sonnet-5 | 336 | 1,441,363 | 5,254,360 | 9,452,166 | 78.5 | 95 |
| critique | \<synthetic\> | 4 | 1,036,679 | 2,134,519 | 6,453,534 | 52.5 | 0 |
| critique | claude-fable-5-1 | 16 | 624,519 | 1,178,219 | 3,852,500 | 47.5 | 1 |
| critique | claude-opus-5 | 33 | 734,813 | 1,579,100 | 4,376,043 | 43.0 | 2 |
| critique | claude-opus-5-5 | 180 | 430,448 | 870,461 | 2,279,892 | 32.0 | 1 |
| critique | claude-sonnet-5 | 18 | 548,434 | 1,052,473 | 2,800,424 | 31.0 | 1 |
| implementation | \<synthetic\> | 19 | 688,863 | 4,603,718 | 4,377,115 | 47.0 | 8 |
| implementation | claude-fable-5-1 | 58 | 1,284,306 | 4,955,034 | 6,879,137 | 50.0 | 24 |
| implementation | claude-haiku-4-5-20251001 | 2 | 415,227 | 699,438 | 2,837,632 | 43.5 | 0 |
| implementation | claude-opus-5 | 116 | 2,092,379 | 8,098,298 | 14,637,036 | 100.5 | 78 |
| implementation | claude-opus-5-5 | 165 | 1,994,540 | 7,865,668 | 10,951,707 | 104.0 | 196 |
| implementation | claude-sonnet-5 | 294 | 1,715,616 | 6,852,972 | 11,258,532 | 94.5 | 177 |
| inspection | \<synthetic\> | 8 | 767,776 | 1,637,697 | 4,742,856 | 49.5 | 1 |
| inspection | claude-fable-5-1 | 16 | 1,421,955 | 2,797,782 | 8,685,020 | 37.0 | 2 |
| inspection | claude-haiku-4-5-20251001 | 6 | 161,289 | 1,175,708 | 808,433 | 21.0 | 2 |
| inspection | claude-opus-5 | 60 | 937,372 | 3,849,632 | 5,575,084 | 56.0 | 13 |
| inspection | claude-opus-5-5 | 26 | 895,930 | 2,588,658 | 5,114,668 | 56.5 | 4 |
| inspection | claude-sonnet-5 | 71 | 1,126,675 | 7,255,576 | 7,349,707 | 68.0 | 44 |
| other | \<synthetic\> | 13 | 885,654 | 1,644,887 | 5,934,285 | 60.0 | 0 |
| other | claude-fable-5-1 | 27 | 676,096 | 1,107,753 | 4,565,422 | 35.0 | 1 |
| other | claude-haiku-4-5-20251001 | 9 | 509,469 | 1,092,262 | 2,881,250 | 37.0 | 0 |
| other | claude-opus-5 | 90 | 1,061,029 | 3,405,454 | 6,609,820 | 64.0 | 14 |
| other | claude-opus-5-5 | 34 | 726,641 | 1,382,976 | 4,199,084 | 45.0 | 2 |
| other | claude-sonnet-5 | 78 | 845,806 | 4,900,923 | 5,539,504 | 49.5 | 13 |
| planning | claude-fable-5-1 | 10 | 803,873 | 1,163,737 | 2,715,694 | 27.5 | 3 |
| planning | claude-opus-5 | 1 | 1,369,778 | 1,369,778 | 8,847,661 | 59.0 | 0 |
| planning | claude-sonnet-5 | 5 | 437,054 | 1,454,990 | 2,543,228 | 31.0 | 0 |

`<synthetic>` model rows are children whose own transcript reports no
`message.model` on any turn (empty string, grouped as `"unknown"` and
rendered here as `<synthetic>`); these are almost all single-turn,
tool-only children (see Caveats).

Model naming is exactly what each child's own transcript reports
(`message.model`), so distinct strings for the same nominal model
(`claude-opus-5` vs `claude-opus-5-5`) are kept separate rather than
merged — merging is a baseline-doc presentation choice for a later
pass, not something the measurement code should guess at.

## Class share of measured child cost

| class | share of measured child weighted cost |
|---|---|
| implementation | 49.8% |
| correction | 32.0% |
| inspection | 7.5% |
| other | 7.5% |
| critique | 2.9% |
| planning | 0.2% |

`implementation` and `correction` together are ~82% of measured child
cost. `planning` is a rounding error in cost terms (6 measured
invocations total) even though planning children (`planner-fable`,
`Plan`) clearly exist — there just aren't many of them in a 14-day
window on this host.

## `other` residue: 254 invocations (11.7%)

Sample of 10 `other` descriptions (see `sample_by_class` in
`child_mix.py`, used to spot-check the classifier):

- Find Claude Code compaction settings
- Review <project-repo> #98
- Review <project-repo> #98
- Review <project-repo> #3796 + contract
- Review <project-repo> #89
- Review <project-repo> #85
- 3149 lane: Bridge pricing binds
- 3149 lane: DSCR canonical assembly
- INFRA-352 task-edit safety lane
- PR2 target for Q1-Q3 from Linear/FG

Two visible patterns in the residue this classifier does not yet
catch, left as `other` deliberately rather than guessed at:

1. **Bare "Review jo-\* #N" PR reviews** — these read like `critique`
   (independent review of someone else's diff) but the description
   alone doesn't say so, and the prompt text would need to be pulled
   in to disambiguate from a `correction` "fix reviewer feedback"
   pass. Both patterns already appear correctly classified elsewhere
   (see the `critique` and `correction` samples above), so this is
   about a specific bare-description phrasing, not a missing rule
   class.
2. **Cross-repo/cross-lane engineering work** (`<project-repo>`, `<project-repo>`,
   `3149`, `INFRA-352`) that is real `implementation`/`inspection`/
   `correction` work by shape but uses a different repo's own naming
   convention than the `hermes-orchestrator` one the keyword rules
   were tuned against (`3149`, `INFRA-352`, `1ALL-\d+` etc. instead of
   `INFRA-\d+`).

Both are shape (add more keyword/description patterns), not a fourth
signal source; deliberately left alone in this slice rather than
overfit to the current 14-day sample. Follow-up: widen the keyword
rules once the replay harness (next slice) shows whether `other`'s
mix actually matters for the model-mix decision, or whether its low
7.5% cost share means it can stay unclassified.

## `subagent_type` distribution (raw counts, all classes)

| subagent_type | count |
|---|---|
| general-purpose | 1,559 |
| critic-opus | 195 |
| implementer-opus | 169 |
| implementer-sonnet | 124 |
| claude | 41 |
| fork | 32 |
| Explore | 25 |
| planner-fable | 8 |
| inspector-haiku | 5 |
| Plan | 4 |
| claude-code-guide | 2 |

`general-purpose` (the default when a subagent_type is absent) is 72%
of all invocations and falls through to the keyword classifier rather
than the `subagent_type` map — the keyword rules carry most of the
classification weight in practice, not the type map.

## Classifier rules

`classify(subagent_type, description, prompt) -> class` in
`src/hermes_orchestrator/child_mix.py` is deterministic and ordered:

1. **`subagent_type` map first** (lowercased; `explore`/
   `inspector-haiku` -> inspection, `critic-opus` -> critique,
   `plan`/`planner-fable` -> planning, `implementer-sonnet`/
   `implementer-opus` -> implementation, `claude-code-guide`/
   `statusline-setup` -> other). This only fires for the ~28% of
   invocations with a named, non-`general-purpose` subagent_type.
2. **Keyword rules** over `f"{description} {prompt[:1500]}".lower()`,
   checked in this fixed order — **correction, critique, planning,
   inspection, implementation** — chosen specifically so that:
   - a "fix child" or "critique fixes" prompt (`correction`) is not
     caught by the `critique` rule's own vocabulary first (a fix child
     often quotes or restates the critique it's fixing);
   - a "READ-ONLY pre-submission critique reviewer" prompt (`critique`)
     is not caught by `inspection`'s `read-only`/`inspect` keywords
     first, since critique prompts also describe themselves as
     read-only;
   - `implementation` (the broadest, most keyword-heavy bucket:
     "slice", "implement", "build", "port", "add tests") is checked
     last so it doesn't swallow more specific prompts that happen to
     also mention building or testing as part of a fix or review.
3. **`other`** if nothing matches.

The exact phrase lists are in `KEYWORD_RULES` in `child_mix.py`, each
with an inline comment explaining why it's ordered where it is. Every
`subagent_type` map entry and every keyword phrase group has a direct
unit test in `tests/test_child_mix.py`.

## Replay corpus

20 most recently *completed* briefs per class (fewer if a class has
fewer than 20 completed, measured children in the window) were written
to
`/private/tmp/claude-501/-Users-<operator>-hermes-orchestrator-live/<uuid>/scratchpad/infra557-corpus.jsonl`
(outside the repo, per the task's data-handling constraint — full
transcripts are never copied, only prompts/results/metrics).

Corpus size by class:

| class | records |
|---|---|
| implementation | 20 |
| correction | 20 |
| inspection | 20 |
| critique | 20 |
| other | 20 |
| planning | 12 |

`planning` has only 12 because that's every completed, measured
planning child in the 14-day window — there is no 20th one to take.

Each corpus record has: `class`, `subagent_type`, `model_used` (the
child's own *measured* model, from its transcript — never the parent's
requested override, which is a different field the corpus does not
carry), `prompt` (full text), `parent_cwd`, `worktree`/`branch` (parsed
out of the prompt when present), `base_sha`/`base_sha_source`
(resolved from a live `repo_root` checkout passed via `--repo-root` —
never the child's own, routinely-deleted worktree — as either the
named `branch`'s tip on `origin` strictly before the child's start time
(`base_sha_source="branch"`), or `origin/main`'s tip at that same time
(`"main_at_time"`) when no branch is named or it isn't on `origin`;
`base_sha=null`/`base_sha_source="none"` when resolution is skipped
(no `--repo-root`) or the record isn't a hermes-orchestrator/harness
child at all — see `resolve_base_sha` in `child_mix.py`), `result`
(the child's own `<result>` text, not the parent's later summary of
it), and a `metrics` object (turns, in/out/cache tokens, weighted
cost, duration, resume_count, follow_up_cost).

`base_sha` coverage on the 2026-09-25 regeneration (112 records, via
`--repo-root` pointed at this worktree):

| class | branch | main_at_time | none |
|---|---|---|---|
| correction | 4 | 5 | 11 |
| critique | 3 | 11 | 6 |
| implementation | 5 | 5 | 10 |
| inspection | 3 | 11 | 6 |
| other | 1 | 9 | 10 |
| planning | 5 | 2 | 5 |
| **total** | **21** | **43** | **48** |

64/112 (57%) records now resolve to a real `base_sha` (0/112 before
this fix). The remaining 48 `none` records are children whose
`worktree`/`parent_cwd` never looked like a hermes-orchestrator path
(cross-repo children — `<project-repo>`, `<project-repo>`, `harness-lab`, etc. — see
the `other` residue and cross-repo notes above) or whose branch/commit
is not resolvable on `origin` even via `main_at_time` — `base_sha`
resolution is scoped to this repo only, by design (see `resolve_base_sha`).

## Replay plan (not executed)

`operator-tools/child-replay.py --corpus <corpus> --models
haiku,sonnet,opus --class implementation,correction,inspection,critique`
in its default **plan-only** mode (never `--execute` — no replay in
this table actually ran, no tokens were spent) against the regenerated
112-record corpus: the 20-record corpus slice for each of these four
classes, at 3 target models each, is 240 `(record, model)` pairs, of
which **228 are planned** and **12 are skipped** with `skip_reason`
`side_effecting_brief` (regenerated 2026-09-25 after the offline-
isolation correction). Estimated weighted cost per pair scales each
record's own measured `weighted_cost` by `price_ratio(target_model,
source_model)` (see "Reading the baseline" above) — it is an
estimate of what replaying that SAME brief on a different model would
cost, not an actual measurement (that requires the real, still
un-run, `--execute`). Skipped pairs are listed in the plan output but
excluded from the cost totals and from `--max-replays`/`--budget`.

| class | model | replays planned | skipped (side_effecting_brief) | estimated weighted cost |
|---|---|---|---|---|
| implementation | haiku | 19 | 1 | 16,774,108 |
| implementation | sonnet | 19 | 1 | 33,548,216 |
| implementation | opus | 19 | 1 | 83,870,541 |
| correction | haiku | 20 | 0 | 23,140,752 |
| correction | sonnet | 20 | 0 | 46,281,504 |
| correction | opus | 20 | 0 | 115,703,760 |
| inspection | haiku | 18 | 2 | 11,573,817 |
| inspection | sonnet | 18 | 2 | 23,147,634 |
| inspection | opus | 18 | 2 | 57,869,084 |
| critique | haiku | 19 | 1 | 2,661,521 |
| critique | sonnet | 19 | 1 | 5,323,042 |
| critique | opus | 19 | 1 | 13,307,606 |
| **total (haiku)** | | **76** | **4** | **54,150,198** |
| **total (sonnet)** | | **76** | **4** | **108,300,396** |
| **total (opus)** | | **76** | **4** | **270,750,991** |
| **grand total** | | **228** | **12** | **433,201,586** |

`side_effecting_brief` marks a brief whose text names `git push`, a
mutating `gh` subcommand (`gh pr create/merge/comment/...`, `gh api`
with a non-GET method), a mutating `linear issue` subcommand, or
`hermes-orchestrator` followed by `submit`/`candidate`/`reviewer-fix`/
`intake-ack`/`hermes-command` (see `SIDE_EFFECT_PATTERNS` in
`child_replay.py`). Four of the 80 briefs in these classes match (one
implementation, two inspection, one critique; five of all 112 corpus
records, counting one `other`). The match is textual, so a brief that
only *forbids* `git push` is skipped too — deliberately erring offline.
Read-only commands (`linear issue view`, `gh pr view`/`checks`) do not
skip a brief.

An `--execute` run is offline by construction, not by brief content:
each replay runs in a disposable `git clone --shared` of the repo at
`base_sha` (never a `git worktree add`, so nothing registers in the
live checkout) whose remotes all have push URL `no-push`; the child
runs with an allowlisted environment (`PATH`, locale, `TERM`,
`TMPDIR`, user/shell, and `CLAUDE_CODE_OAUTH_TOKEN` for auth) with
`HOME`, `HERMES_HOME`, `XDG_*` and `CLAUDE_CONFIG_DIR` redirected to a
per-replay tmp dir, no MCP servers, no project settings/hooks, and
`--disallowedTools` for `git push`, `gh`, `linear`, `hermes-orchestrator`
(bare, `uv run`, and the installed launcher path).

Since every source brief's own measured cost was already close to an
Opus-tier run (see "Class x model" above — Sonnet/Opus dominate every
class's real usage), the opus-target column is close to the corpus's
own actual measured total rather than a hypothetical; the haiku/sonnet
columns are the estimate this replay is actually meant to validate —
whether a cheaper model's real (executed, judged) output holds up
against that estimate is exactly what the next slice's `--execute` run
answers, not this plan.

## Caveats — what's measured vs approximate

- **Linkage is via the async `Agent` tool_use -> `tool_result` ->
  `toolUseResult.agentId` -> `<session>/subagents/agent-<agentId>.jsonl`
  path**, confirmed against real transcripts across all 5 profiles.
  Invocations that never got a `tool_result` carrying an `agentId` in
  the scanned window (in-flight at scan time, or whose result never
  landed) have `agent_id = None` and contribute to the "child
  invocations found" count but not to "measurable" — they are not
  silently dropped, just unmeasured.
- **Child metrics are exact** for any invocation with a linked,
  present transcript: same `scan_transcript_turns`/`weighted_cost`
  code path as `token_census.py`, applied to the child's own file.
- **Resume count is exact**: every parent `SendMessage` tool_use whose
  `input.to` equals the child's agentId, occurring after the child's
  launch.
- **Parent follow-up cost is a time-window proxy, not per-child
  attribution.** It sums the parent's own weighted turn cost between
  the child's result *delivery* timestamp (the `type=="user"`
  `<task-notification>` record — deliberately not the earlier
  `type=="queue-operation"` enqueue record, which would overstate this
  by including unrelated parent work done in the gap between enqueue
  and delivery) and the parent's *next* Agent-launch-or-SendMessage
  call, whichever is sooner. If the parent does several small things
  before its next child-related action, all of that lands in this
  child's follow-up bucket; it is a proxy for "how much did the parent
  need to do right after this child came back", not a claim that every
  token in that window was about this specific child.
- **`other` (11.7%) is a real residue, not a bug** — see the dedicated
  section above. Its cost share (7.5%) suggests it's not distorting
  the class-level mix numbers much, but it should be tightened before
  any class-level model-mix decision leans on precise `other` sizing.
- **Model strings are taken verbatim** from each child's own
  transcript (`message.model` on its last usage-bearing turn);
  `claude-opus-5` and `claude-opus-5-5` are kept distinct rather than
  merged, since merging them is a judgment call this slice defers.
- **The 14-day window is host-local** to whatever `.claude-max-*`
  profiles exist under this operator's home directory at scan time; it
  is not a fleet-wide sample. Re-running `operator-tools/child-mix.py`
  on a different host or window will produce different counts.
- **This slice does not change model routing.** The corpus and this
  baseline exist so the next slice (offline replay) has real briefs
  and a real "what does Opus currently cost/take" comparison point.
