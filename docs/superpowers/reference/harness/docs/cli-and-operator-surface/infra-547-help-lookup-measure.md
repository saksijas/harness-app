# INFRA-547: `--help` lookup measurement

INFRA-547 (S5, typed role-filtered MCP tools) is conditional. Build it
only if the S3 command cards (INFRA-545) did not remove the `--help`
lookups. The acceptance target is under 20 lookups in 7 days. The
INFRA-542 baseline was 223.

**Verdict: do not build S5 now.** The cards have not reached any
Builder or Reviewer seat yet, so they cannot be measured. Even with
perfect coverage, the 12 candidate tools cover only 15% of the lookups.

## Window and method

- Window: 7 days, 2026-09-19T05:14Z to 2026-09-26T05:14Z. Each record
  is filtered by its own timestamp, not by the file mtime.
- Source: every `~/.claude-max-*/projects/**/*.jsonl`, read-only. The
  scan reuses the INFRA-555/557 scanner pieces:
  `token_census._iter_profile_transcripts`, `_parse_timestamp`,
  `classify_seat` and `child_mix._iter_records`. Bash `tool_use` blocks
  are deduped by tool-use id.
- A lookup is a Bash segment that runs the harness launcher with
  `--help` or `-h`. The launcher can appear directly
  (`hermes-orchestrator`, `hermes-command`, `ho.sh`, a scratchpad
  `ho` wrapper), through a shell variable (`$H`, `"${H[@]}"`,
  `${=L}`), or through a shell function (`L() { ... }`). The command
  name skips `--repo-root`, `--state-dir` and `--session`, and
  `for c in a b; do $H $c --help` loops are expanded.
- Roles: sessions are mapped from `worker_bindings` joined to
  `project_cells` (read-only). `reviewer-seat:*` cells are Reviewers,
  and development cells are Builders (AO or PR2). The unmanaged
  `max-e` sessions under `-Users-<operator>-hermes-orchestrator` are
  the Coordinator. `subagents/` transcripts are children.
- Cross-check: the INFRA-542 scan
  (`~/.local/share/hermes-orchestrator/operator-tools/capability-usage-scan.py 7`)
  reports **266** today, against 223 at the baseline. That scan uses
  file mtime, top-level transcripts only, and one count per Bash call.

## Totals (7 days)

| | Bash calls with a harness `--help` | Lookups (per command) |
|---|---:|---:|
| All transcripts | 442 | 632 |
| Seats only (no children) | 387 | 533 |
| Children | 55 | 99 |

Seat rate before the cards landed (5.5 days): 334 calls, about 61 a day.
After (21.3 h): 53 calls, about 60 a day. **There is no drop.**

## Per role (calls, before cards / after cards)

| Role | Total | Before | After |
|---|---:|---:|---:|
| Coordinator | 184 | 171 | 13 |
| Builder (PR2) | 80 | 66 | 14 |
| Builder (AO) | 63 | 46 | 17 |
| Children | 55 | 29 | 26 |
| Reviewer (PR2) | 31 | 25 | 6 |
| Reviewer (AO) | 26 | 26 | 0 |
| Other sessions | 3 | 0 | 3 |

## Per command (top lookups: total, before / after)

| Command | Total | Before / after | Mostly from |
|---|---:|---|---|
| (top-level `--help`) | 64 | 54 / 10 | Coordinator, Builders |
| scratch-worktree | 40 | 10 / 30 | children (PR2) |
| command-permit | 22 | 20 / 2 | children |
| work-graph | 19 | 18 / 1 | Coordinator |
| target-issue | 19 | 15 / 4 | Builders |
| reviewer-fix | 17 | 17 / 0 | Reviewers |
| completion-dispose | 14 | 9 / 5 | Coordinator |
| queue-complete | 13 | 11 / 2 | Coordinator |
| work-graph upsert-node | 11 | 10 / 1 | Coordinator |
| candidate-withdraw | 10 | 10 / 0 | Builders |
| account-switch | 10 | 10 / 0 | Coordinator |
| submit-review | 9 | 9 / 0 | Reviewers |
| ci-settle | 9 | 8 / 1 | Coordinator |

The lookups spread across 108 distinct commands for seats (120
including children).

## When the cards landed, and whether seats loaded them

- The cards merged as `838fd23f` (INFRA-545, #539) on
  2026-09-25T07:54Z. They are rendered into the launched prompt
  package, so a seat sees one only after a relaunch.
- Live packages (`~/.local/share/hermes-orchestrator/packages/<hash>/instructions.md`)
  were checked for `<!-- command-card:begin`:
  - Only the `orchestrator` package `168b9fea` (bound
    2026-09-25T19:52Z) carries a card.
  - The AO Builder `7dea3047`, the PR2 Builder `ffa9a4bd` and the
    Reviewer `158117f9` packages carry **no card**.
- The last Builder launches were at 2026-09-24T17:12Z, before the cards
  landed. The PR2 Reviewer relaunched at 2026-09-25T18:08Z, but on the
  pre-card package `158117f9`.

So the "after cards" window measures seats that never loaded a card.
The issue's precondition, "once S3's cards are measured", is not met.

## Would the 12 typed tools meet the target?

The candidates are explain, board, packet-fetch, review-context,
intake-fetch, intake-ack, submit-review, reviewer-fix, work-context,
target-issue, settle and tell. Together they account for **78 of 533**
seat lookups (15%).

If the tools removed every one of those, about 455 seat lookups a week
would remain. That is far above 20. Most of the remainder are
Coordinator operations (work-graph, account-switch, completion-dispose,
queue-*, channel recovery), top-level `--help` browsing, and children
calling `scratch-worktree` and `command-permit`. A 12-tool MCP surface
does not reach any of these.

## Recommendation

1. Relaunch the Builder and Reviewer seats on card-bearing packages.
2. About two days later, re-run this measurement (the Coordinator's
   parked note on INFRA-547 asks for the same).
3. If lookups are still high, target the long tail with the cards and
   with `explain` / `board` coverage rather than with typed tools.
   Covering more commands with typed tools does not scale to 108
   commands.
