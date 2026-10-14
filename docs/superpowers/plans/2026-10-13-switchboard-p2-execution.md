# Switchboard Phase 2a (PR watcher): execution record

Companion to the [Phase 2a plan](2026-10-13-switchboard-p2-pr-watcher.md) and the [roadmap](../followups/README.md). The plan says what was intended. This record says what was built, how the build ran, what the reviews and gates found, and what is still open. Where the plan and the code differ, this record describes the code.

Phase 2a is one correct PR watcher owned by Core: 017 with control-center's fix-watch design (CC1), plus the delta re-review (CC9). It ships as one PR from `switchboard-p2`, based on `a7fbe8c`, the commit that merged the plan.

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | `prwatch/gh_reads.py`: read-only `gh` allowlist, typed errors (`ReadError`, `RateLimited`), NDJSON pagination, `classify_checks`; fake_gh state under `pr_reads` | M | Real gh 2.74 checked: a repo with no CI exits 1 with "no checks reported on the '<branch>' branch", for both the plain and the `--required` forms |
| 2 | Migration 16 (`pr_watches`, `pr_watch_items`, `pr_watch_judgements`, `pr_watch_notices`), `PrWatchSettings`, `prwatch/store.py`, `P2World` | S | `P2World.notices()` reads `kind='notice'` rows |
| 3 | `prwatch/poller.py`, `notices.py`: the poll pass, backoff 5/10/20/40, parking after 5 errors, one notice per condition, auto-watch on delivery | L | Every read happens before any write; a pass that fails writes nothing |
| 4 | `prwatch/actions.py`, `cli.py`, `web/prwatch_api.py`, Telegram `/watch` `/watches`, `pw:*` buttons, snapshot and web `PrWatchList`, `e2e:p2` | L | One actions module under all three surfaces |
| 5 | `watch_pr` / `pr_watch_status` orchestrator tools; `reference/pr-watch-rule.md` | S | Ungated; refused in routine-question wakes |
| 6 | `prwatch/fixup.py`: Send to builder starts a fix delivery on the PR's own branch | L | Its trusted base is the original delivery's `start_sha`; the checkout head is in kv `workflow.checkout_sha.<task>`; a retargeted PR is refused |
| 7 | `prwatch/judge.py`, `prompts/judge-v1.md`: tool-less Haiku judge | M | The answer is bound to the head and the id set; `fixed` is sticky; with no usable account it waits and writes nothing |
| 8 | `prwatch/delta.py`: delta re-review, off by default | M | The draft, its kv entries, the cap, the event and the notice are written in one transaction |
| 9 | `prwatch/merge_next.py`: a merged docs-only PR drafts the plans it adds that aren't built | M | Plan names are checked against `NAME_RE`; the draft holds Core text only |
| 10 | `tools/pr_watcher_audit.py`, `switchboard audit pr-watchers` | M | Its heuristics are rough (see 021) |
| 11 | Docs: roadmap, HOW-IT-WORKS §4a, L-P2 | S | |

## Method

- **Subagents.** Implementers ran on Sonnet, with Opus for Tasks 3, 6 and 7. Every task had its own review: Opus for Tasks 6 and 7, Sonnet for the rest, and Haiku or Sonnet for scoped re-reviews. One final whole-branch review ran on Opus.
- **Parallel worktrees.** Each task had its own `p2-tN` branch, cut from `switchboard-p2`, with fenced edits to shared files.
- **Dependency-driven starts.** Waves overlapped: each task started as soon as the tasks it depended on had merged, not at a wave boundary. Tasks 5 and 6 started before Task 1 merged (R6), and Tasks 7, 8 and 9 started as soon as Task 3 merged.
- **Gate.** The controller ran the full suite in 8 groups (about 5 minutes; `tests/live` excluded), plus ruff, `pnpm test`, `pnpm build` and `pnpm e2e:p2`.

## Gates

| Gate | Head | Result |
| --- | --- | --- |
| Wave A | `62ab8e2` | 6,976 passed, 25 skipped, 0 failed |
| Waves B+C | `3cbbb34` | 3 failed: Task 5's tools were missing from three tool-set pins. Fixed in `dc2b16c` (R15) |
| All code | `88471d5` | 7,026 passed, 1 failed: the status reply now lists watched PRs, so `test_digest_after_silence`'s assumption broke. Fixed in `41306dc` (R16). pnpm test 779, build, e2e:p2 2/2 green |
| Final | `731d093` | 7,031 passed, 25 skipped, 0 failed; ruff clean; pnpm test, build, e2e:p2 2/2 green |

## What the reviews found

The reviews caught a real bug in 7 of the 11 tasks:

- **Task 1:** an empty or still-pending check set read as "passed".
- **Task 2:** the test world read notices in the wrong message direction, so notice tests would have passed without checking anything.
- **Task 3:** a re-park was silent, because the notice key collided at `never`.
- **Task 4:** "Start review" could never start Task 8's draft, because it expected a review id and got a task id.
- **Task 6:** the fix delivery used the PR head as the trusted base, so hooks committed on the PR branch would have been trusted (**Critical**). It also used the repo's default branch, so a retargeted PR would have opened a second PR.
- **Task 7:** with no usable account it wrote an event every 10 s, and its answer parser was strict enough to throw away valid Haiku answers.
- **Task 8:** the draft and the cap were written in separate transactions, so a crash between them left a hidden draft.

**The final review** found one Critical and four Important issues, all fixed in one wave:
- **Critical:** a malformed watch slug passed URL parsing, then raised inside the poll, which aborted every pass for every watch. The orchestrator's ungated `watch_pr` tool could create one.
- **Important:** the "open comments" count never reached 0, and Send to builder resent threads that were already fixed, plus approvals.
- **Important:** delivery watches treated comments that arrived before the first poll as baseline (R17).
- **Important:** `/status` lost its "Nothing running…" line.
- **Important:** this record was missing.

## Rulings

R1–R18 and the per-task rulings are listed in the PR description, each with what it costs if wrong. The ones that change behaviour:
- **R7:** a fix delivery's trusted base is the original delivery's base.
- **R8:** comments notices are keyed by a digest of their items, and Ignore applies to every open item.
- **R13:** the delta starts from the first head it sees.
- **R14:** judge failures show on the watch line.
- **R17:** delivery watches take no baseline.
- The plan checkout of a fix delivery stays at the PR head. Claude loads no project settings, and Codex treats the checkout as untrusted.

## Still open

- **Live checks (Phase 0, L-P2):**
  - a real delivery PR watched to merge;
  - a real review comment notified once;
  - Send to builder pushing to the same PR;
  - the live judge test (`tests/live/test_p2_judge_live.py`), including in server mode as `worker_cli`;
  - the first `switchboard audit pr-watchers` report.
- **Deferred minors** are collected as roadmap item 021.
- **Next:** the Phase 2b plan (010, GitHub Issues intake).
