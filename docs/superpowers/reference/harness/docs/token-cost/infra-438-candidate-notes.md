# INFRA-438 candidate notes: name the subagent model tiers, close the haiku gap

Measured 2026-09-23 07:40Z, all local Claude Code transcripts
(`~/.claude-max-*/projects/**/*.jsonl`), read-only. Nothing touched the live
state database; no state-mutating command was run. Uses the corrected method
INFRA-435 found (`docs/infra-435-candidate-notes.md` on
`origin/feature/infra-435`): dedup by `(file, message.id, requestId)` — Claude
Code writes one JSONL line per content block, all carrying the same
`message.usage` — and filter each line by its own `timestamp`, not the file's
mtime. `operator-tools/token-cost.py` itself still double-counts and window-
leaks; fixing it is INFRA-435 follow-up 4, out of this repo and out of this
issue's scope. The measurement script used here is ad hoc
(`/private/tmp/.../scratchpad/measure_438.py`, not committed — it duplicates
`token-cost.py`'s shape with the correction applied plus a `subagent_type`
breakdown) and is not part of this candidate's diff.

## 1. Baseline: two windows, corrected method

Recent = last 6h (01:40Z–07:40Z today). Prior = the preceding 24h
(01:40Z 2026-09-22–01:40Z 2026-09-23), i.e. after the 2026-09-22 comment's
levers (children capped 6→4, Fable-only-for-plans policy, tiered subagent
types installed) but before today's INFRA-435 context-ceiling change.

| window | kind | cache_read | calls | ctx/call |
| --- | --- | --- | --- | --- |
| prior (24h) | lead | 1,990,239,341 | 4,372 | 455,224 |
| prior (24h) | subagent | 3,673,118,134 | 20,960 | 175,244 |
| recent (6h) | lead | 1,129,692,880 | 2,398 | 471,097 |
| recent (6h) | subagent | 1,714,970,252 | 9,659 | 177,551 |

Per-hour rate is higher in the recent window than the prior day (subagent
calls/h: 873 prior vs 1,610 recent) — this is workload volume, not a
regression signal; it is not adjusted for candidates submitted, so it is not
used below to argue anything got worse.

### By model

| window | kind | model | cache_read | calls | ctx/call |
| --- | --- | --- | --- | --- | --- |
| prior | subagent | claude-opus-5 | 2,840,190,718 | 15,318 | 185,415 |
| prior | subagent | claude-fable-5-1 | 433,279,850 | 2,258 | 191,886 |
| prior | subagent | claude-opus-5-5 | 259,806,372 | 1,974 | 131,614 |
| prior | subagent | claude-sonnet-5 | 139,841,194 | 1,385 | 100,968 |
| recent | subagent | claude-opus-5-5 | 996,679,242 | 5,692 | 175,101 |
| recent | subagent | claude-sonnet-5 | 718,291,010 | 3,966 | 181,112 |

**No subagent call in either window used a Haiku model.** Zero of 30,619
deduplicated subagent API calls. `claude-opus-5` alone carries 73% of the
prior day's subagent cache_read (2.84B of 3.67B).

### By `subagent_type` (the Agent tool's own launch parameter, tallied from
every lead's `tool_use` blocks named `Agent`/`Task`)

| window | subagent_type | launches |
| --- | --- | --- |
| prior | general-purpose | 105 |
| prior | (unspecified) | 67 |
| prior | claude | 31 |
| prior | Explore | 1 |
| recent | general-purpose | 54 |
| recent | (unspecified) | 41 |
| recent | critic-opus | 8 |
| recent | implementer-sonnet | 8 |
| recent | implementer-opus | 4 |

The tiered types are being adopted (0 named launches in the prior day →
critic-opus/implementer-sonnet/implementer-opus appear in the recent window),
but `general-purpose` is still the plurality choice in both windows (105/204
typed prior, 54/117 typed recent), and `inspector-haiku`/`planner-fable`
never appear at all. `general-purpose` carries no model-tier binding — it
runs whatever the harness's own default resolves to, observed above as
`claude-opus-5`/`claude-opus-5-5`, never Haiku.

`prompts/claude-lead.md`, `config/model-tiers.yaml`, and `config/roles.yaml`
were checked (`grep -rn "inspector-haiku\|implementer-sonnet\|...\|
general-purpose" prompts/ config/ src/`): **none of them name the actual
`subagent_type` strings.** The lead prompt already said "smallest capable
model from `config/model-tiers.yaml`: Haiku-class for mechanical inspection
and one-file edits..." in prose, but never told the lead what string to pass
to the Agent tool to get that model — so a lead reaching for the smallest
capable tier had nothing to type and fell back to the unbound default.

### Other volume attributed and ruled out as the top lever

Tool-use mix in subagent transcripts (both windows): Bash dominates every
window (87–93% of all subagent tool_use calls) — consistent with the issue's
own framing that message count, not output length, is the lever, but not a
single fixable pattern on its own.

Two candidate "busy-wait" patterns, measured directly:

* Bash calls matching a pytest-lock poll (`pgrep`+`pytest`) or a `sleep`
  paired with `pytest`/`lock`/`until`: 184 of 22,790 subagent Bash calls
  prior (0.8%), 228 of 8,912 recent (2.6%).
* `Monitor` tool_use calls: 80 prior (0.3% of all subagent tool calls), 31
  recent (0.3%).

Combined, polling/Monitor is under 3% of subagent tool_use volume in both
windows — real, worth a follow-up, but not the largest remaining lever.

Duplicate `Read` calls (same `file_path` re-read by the same subagent within
the window): 135 of 426 Read calls prior (32%), 370 of 603 recent (61%) —
growing, but still only 0.5–3.7% of *all* subagent tool_use calls, so smaller
in absolute volume than the model-tier gap.

The subagent_type gap is the one with a clean, falsifiable before/after: it
already has a name in `config/model-tiers.yaml` and in the operator's own
installed agent roster, the prompt just never spelled out the string, and the
data shows the predictable result — the smallest tier gets 0% of the traffic
its own prompt tells leads to send it.

## 2. The lever: name the tiers by their `subagent_type` string

`prompts/claude-lead.md`: the existing delegation paragraph ("Delegate safe
independent work to bounded subagents using the smallest capable model...")
now has a second paragraph immediately after it that names the exact
Agent-tool `subagent_type` for each tier and states the trigger:

* `inspector-haiku` — read-only inspection (grep/search, file or log/
  transcript reads, status checks, listing, counting) and a single-file
  mechanical edit; running one named test and reporting its result is named
  explicitly as `inspector-haiku` work, not a reason to escalate tier (this
  is exactly the shape of subagent work already observed in transcripts,
  e.g. a read-only credential inventory launched as `general-purpose` on
  `claude-opus-5-5`).
* `implementer-sonnet` — bounded multi-file implementation.
* `implementer-opus` — ambiguous/cross-cutting changes, tricky debugging,
  migrations/rehearsals.
* `critic-opus` — the one bounded pre-submission critique child the prompt
  already asks for on shared-lifecycle-state changes.
* `planner-fable` — an implementation plan only.
* `general-purpose` is named explicitly as carrying no model-tier binding
  and silently running at full price; leads are told to reserve it for work
  that fits none of the named tiers, never to launch it as the unnamed
  default.

This is a pure prompt-asset edit (`prompts/claude-lead.md`), no code path,
no shared lifecycle state, so `docs/review-contract.md` does not apply.
Pinned by a new test, `tests/test_lead_prompt.py::
test_delegation_names_subagent_type_tiers_by_name`, following the file's own
existing pattern of asserting normalized substrings are present.

### Estimated effect

This is a share-of-launches estimate, not a full replay like INFRA-435's
(that measurement had per-session growth-step data this one does not: the
`subagent_type` string is only visible on the lead's own `Agent` tool_use
call, and attributing a subagent's *entire* call volume back to that one
launch would need correlating the launch's `tool_use_id` through each lead's
`queue-operation` task-notification lines to the subagent's `agentId` — real
work, left as a follow-up, not done here).

Illustrative, not a token-count claim: Anthropic list pricing puts Opus
cache-read at roughly 19x Haiku's per-token cache-read price. If naming the
tier moves even a third of the `general-purpose` launches that fit the
`inspector-haiku` criterion (read-only inspection, single-file edit, one
named test) — 54 recent-window launches × 1/3 ≈ 18 launches — at the measured
subagent mean of ~177,551 ctx/call, that is about 3.2M cache-read tokens
moved off Opus/Sonnet pricing per 6h window, ~13M/day, at roughly a 4–19x
per-token cost cut depending on whether it was previously Sonnet or Opus.
This satisfies falsifiable prediction (b) directly ("a named cheap-tier
agent carries a measurable share of subagent volume") without needing a
dollar figure: the number to watch is `inspector-haiku` launch count and its
share of subagent cache_read, both zero today.

**How to verify:** re-run the corrected measurement a day after this lands
and compare `subagent_type` launch counts and per-type model/cache_read
share against this baseline (recent-window `general-purpose` 54/117 typed,
`inspector-haiku` 0). Falsified if `inspector-haiku` launches stay at zero,
or if `general-purpose`'s share of typed launches does not fall.

## 3. Tests

`tests/test_lead_prompt.py::test_delegation_names_subagent_type_tiers_by_name`
(new): asserts the prompt names the Agent tool's own `subagent_type`
mechanism, all five tier strings, the inspector-haiku-for-one-named-test
clause, and the general-purpose-carries-no-binding clause. Run alongside the
full existing prompt-contract suite and the operating-model prompt suite to
confirm nothing else in `prompts/claude-lead.md` regressed:

```
uv run pytest tests/test_lead_prompt.py tests/test_model_tiers.py -q   # 53 passed
uv run pytest tests/test_operating_model_prompts.py -q                 # 9 passed
```

`uv run ruff check tests/test_lead_prompt.py` — clean.

No source or config file changed, so no other suite is in scope for this
candidate.

## 4. Follow-ups, not done here

1. **Attribute subagent cache_read by `subagent_type`, not just launch
   count.** Correlate each lead's `Agent` `tool_use` block (carries
   `subagent_type` and a `tool_use_id`) through its `queue-operation`
   task-notification lines (`<task-id>` = the subagent's `agentId`) to the
   subagent transcript's own dedup cache_read total. Would turn the
   share-of-launches estimate in section 2 into a real before/after number,
   and is also most of what INFRA-435 follow-up 4 (fixing
   `operator-tools/token-cost.py`) would need anyway.
2. **Batching rules in the prompt packages, with concrete examples** (issue
   boundary item 1: "one shell call instead of five... never re-read a file
   already in context"). Not started — `grep -rn "never re-read\|batch.*tool
   call" prompts/ docs/ config/` finds nothing. Bash is 87–93% of all
   subagent tool_use calls in both measured windows, the single largest
   category by far; this is the highest-yield remaining lever after this
   one, but needs concrete before/after examples per the issue's own
   requirement, which is a larger, separate slice.
3. **Duplicate-file `Read` guidance for children.** 32% (prior) → 61%
   (recent) of subagent `Read` calls re-read a file already read earlier in
   the same subagent transcript. Small in absolute share of all tool calls
   (0.5–3.7%) but growing and easy to state as a rule once item 2's batching
   guidance exists — likely the same prompt edit.
4. **Pytest-lock/Monitor polling.** 0.8–2.6% of subagent Bash calls match a
   `pgrep`+`pytest` or `sleep`+lock pattern; `Monitor` tool_use is a further
   0.3% in both windows. Real but small; a harness-side rule ("poll with
   Monitor's until-loop, never a bare sleep loop across turns") is cheap to
   add once item 2 lands, not worth a separate prompt edit on its own.
5. **`operator-tools/token-cost.py` correction** (INFRA-435 follow-up 4,
   restated here because this candidate's baseline depends on it): dedup by
   `(message.id, requestId)` and filter by each line's own `timestamp`. Every
   INFRA-435/436/437/438 acceptance number quoted from the raw verifier
   overstates cache_read by roughly 2x and can leak stale sessions into the
   window; this candidate's numbers use the corrected method throughout, not
   the verifier as shipped.
